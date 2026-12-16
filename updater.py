"""Self-update: finds a newer Tapedeck release on GitHub, tests it, then swaps the files in.

Nothing in the app folder changes until the download has matched GitHub's checksum and the new
version has started up on this PC. If the swap itself fails, the old files are put back.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import requests

from engine import SPAWN

VERSION = "1.2"
REPO = "northern-wings/tapedeck"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
APP = Path(__file__).resolve().parent
WORK = APP / "update"
ZIP_NAME = re.compile(r"tapedeck.*\.zip", re.I)
MAX_SIZE = 100_000_000
NEEDED = {"app.py", "engine.py", "updater.py", "requirements.txt"}
# Never taken from a release, so an update can't touch these folders.
PRIVATE = {".git", ".venv", "whisper", "update", "__pycache__"}

IDLE, CHECKING, AVAILABLE, INSTALLING, READY = "idle", "checking", "available", "installing", "ready"


class UpdateError(Exception):
    """Carries a message that's fit to show to the user."""


def parse_version(text: str) -> tuple[int, ...] | None:
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", text.strip(), re.I)
    if not m:
        return None
    parts = [int(x) for x in m[1].split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


class Updater:
    """Runs checks and installs on a background thread. The window reads `state` and `message`."""

    def __init__(self):
        self.state = IDLE
        self.version = ""          # the newer version, once found
        self.notes = ""
        self.note = ""             # progress while installing
        self.message = ""          # something to tell the user; the window clears it
        self.asset: dict = {}

    def check(self, manual: bool):
        if self.state == IDLE:
            self.state = CHECKING
            threading.Thread(target=self._check, args=(manual,), daemon=True).start()

    def install(self):
        if self.state == AVAILABLE:
            self.note, self.state = "Starting", INSTALLING
            threading.Thread(target=self._install, daemon=True).start()

    # ---- checking

    def _check(self, manual: bool):
        found, message = False, ""
        try:
            found = self._look()
            if not found:
                message = f"You have the latest version, Tapedeck {VERSION}."
        except UpdateError as e:
            message = str(e)
        except requests.RequestException:
            message = "Couldn't reach GitHub. Check your connection and try again."
        except Exception as e:
            message = f"The update check failed: {e}"
        if manual and message:
            self.message = message          # automatic checks stay quiet
        self.state = AVAILABLE if found else IDLE

    def _look(self) -> bool:
        reply = requests.get(API, timeout=20, headers={"Accept": "application/vnd.github+json"})
        if reply.status_code == 404:
            raise UpdateError("No public Tapedeck release was found on GitHub.")
        if reply.status_code in (403, 429):
            raise UpdateError("GitHub is limiting update checks right now. Try again in an hour.")
        reply.raise_for_status()
        release = reply.json()
        tag = release.get("tag_name") or ""
        newest = parse_version(tag)
        if not newest:
            raise UpdateError(f"The latest release has a tag Tapedeck can't read: {tag}")
        if newest <= parse_version(VERSION):
            return False
        asset = next((a for a in release.get("assets", []) if ZIP_NAME.fullmatch(a.get("name", ""))), None)
        if not asset:
            raise UpdateError(f"Release {tag} has no Tapedeck zip attached yet.")
        self.asset = asset
        self.version = tag.strip().lstrip("vV")
        self.notes = (release.get("body") or "").strip()
        return True

    # ---- installing

    def _install(self):
        try:
            self._do_install()
            self.state = READY
        except Exception as e:
            reason = str(e) if isinstance(e, UpdateError) else f"{type(e).__name__}: {e}"
            self.message = f"The update wasn't installed, and Tapedeck {VERSION} is unchanged.\n\n{reason}"
            self.state = AVAILABLE

    def _do_install(self):
        if (APP / ".git").exists():
            raise UpdateError("This copy is a Git repository. Update it with GitHub Desktop instead.")
        WORK.mkdir(exist_ok=True)
        staging = WORK / "staging"
        shutil.rmtree(staging, ignore_errors=True)
        archive = WORK / "download.zip"
        try:
            self._download(archive)
            self.note = "Unpacking"
            source, files = self._unpack(archive, staging)
            self._install_requirements(source)
            self.note = "Testing"
            self._test(source)
            self.note = "Replacing files"
            swap(source, files, APP, WORK / "previous")
        finally:
            archive.unlink(missing_ok=True)
            shutil.rmtree(staging, ignore_errors=True)

    def _download(self, archive: Path):
        digest = (self.asset.get("digest") or "").removeprefix("sha256:").lower()
        size = self.asset.get("size") or 0
        if not digest:
            raise UpdateError("GitHub gave no checksum for the download.")
        if not 0 < size <= MAX_SIZE:
            raise UpdateError("The release zip is an unexpected size.")
        have, sha = 0, hashlib.sha256()
        with requests.get(self.asset["browser_download_url"], stream=True, timeout=30) as r:
            r.raise_for_status()
            with open(archive, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    have += len(chunk)
                    if have > size:
                        break
                    f.write(chunk)
                    sha.update(chunk)
                    self.note = f"Downloading {have / size:.0%}"
        if have != size or sha.hexdigest() != digest:
            raise UpdateError("The download didn't match GitHub's checksum.")

    def _unpack(self, archive: Path, staging: Path) -> tuple[Path, list[str]]:
        with zipfile.ZipFile(archive) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_SIZE * 3:
                raise UpdateError("The release zip is an unexpected size.")
            z.extractall(staging)
        source = next((p for p in [staging, *sorted(staging.iterdir())] if (p / "app.py").is_file()), None)
        if not source:
            raise UpdateError("The release zip doesn't contain Tapedeck.")
        files = [p.relative_to(source).as_posix() for p in sorted(source.rglob("*"))
                 if p.is_file() and not PRIVATE & set(p.relative_to(source).parts)]
        if missing := NEEDED - set(files):
            raise UpdateError(f"The release zip is missing {', '.join(sorted(missing))}.")
        inside = re.search(r'^VERSION = "([^"]+)"', (source / "updater.py").read_text(encoding="utf-8"), re.M)
        if not inside or parse_version(inside[1]) != parse_version(self.version):
            raise UpdateError(f"The release is tagged {self.version}, but its zip holds version "
                              f"{inside[1] if inside else 'unknown'}.")
        return source, files

    def _install_requirements(self, source: Path):
        new, old = source / "requirements.txt", APP / "requirements.txt"
        if old.exists() and new.read_text(encoding="utf-8").split() == old.read_text(encoding="utf-8").split():
            return
        self.note = "Installing components"
        code, out = run_python(["-m", "pip", "install", "-r", str(new)], APP, 900)
        if code:
            raise UpdateError("A component couldn't be installed.\n" + out[-400:])

    @staticmethod
    def _test(source: Path):
        code, out = run_python(["app.py", "--selftest"], source, 90)
        if code or "selftest ok" not in out:
            raise UpdateError("The new version didn't start on this PC.\n" + out.strip()[-400:])


def run_python(args: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    python = re.sub(r"pythonw(\.exe)?$", r"python\1", sys.executable)
    try:
        r = subprocess.run([python, *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, stdin=subprocess.DEVNULL, **SPAWN)
    except subprocess.TimeoutExpired:
        return 1, "It took too long."
    return r.returncode, r.stdout + r.stderr


def move(source: Path, target: Path):
    """os.replace, with patience: antivirus can hold a new file open for a moment on Windows."""
    for wait in (0.1, 0.3, 0.6, 1, 2, 0):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if not wait:
                raise
            time.sleep(wait)


def swap(source: Path, files: list[str], app: Path, previous: Path):
    """Replace changed files in `app`, keeping the old ones in `previous`. All or nothing."""
    changed = [f for f in files if not (app / f).is_file()
               or (app / f).read_bytes() != (source / f).read_bytes()]
    shutil.rmtree(previous, ignore_errors=True)
    for f in changed:
        if (app / f).is_file():
            (previous / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(app / f, previous / f)
    done = []
    try:
        for f in changed:
            (app / f).parent.mkdir(parents=True, exist_ok=True)
            move(source / f, app / f)
            done.append(f)
    except OSError as e:
        for f in done:
            if (previous / f).is_file():
                spare = app / (f + ".restore")
                shutil.copy2(previous / f, spare)
                move(spare, app / f)
            else:
                (app / f).unlink(missing_ok=True)
        raise UpdateError(f"Windows wouldn't let a file be replaced, so the old ones were put back.\n{e}")


def restart():
    subprocess.Popen([sys.executable, str(APP / "app.py")], cwd=APP, stdin=subprocess.DEVNULL, **SPAWN)
