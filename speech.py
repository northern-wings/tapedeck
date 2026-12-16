"""Speech-to-text setup: finds, downloads and checks the whisper.cpp engine and its models."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path

import requests

from engine import SPAWN, WINDOWS, Pool

HOME = Path(__file__).parent / "whisper"
READY = "tapedeck-ready.txt"                 # written into an engine folder once it passes its test
EXE = "whisper-cli.exe" if WINDOWS else "whisper-cli"
RELEASES = "https://api.github.com/repos/ggml-org/whisper.cpp/releases?per_page=30"
MODEL_LIST = "https://huggingface.co/api/models/ggerganov/whisper.cpp/tree/main"
MODEL_FILE = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
VAD_LIST = "https://huggingface.co/api/models/ggml-org/whisper-vad/tree/main"
VAD_FILE = "https://huggingface.co/ggml-org/whisper-vad/resolve/main/"
VAD_NAME = "ggml-silero-v6.2.0.bin"          # tiny speech detector, under 1 MB
# Both the current and the older release naming.
CUDA_ZIP = re.compile(r"whisper-(bin-win-cuda-12[\d.]*-x64|cublas-12[\d.]*-bin-x64)\.zip")
CPU_ZIP = re.compile(r"whisper-bin-x64\.zip")
# Folders to search for models you already have, e.g. [Path(r"D:\Whisper")]. Subfolders are included.
EXISTING: list[Path] = []


@dataclass(frozen=True)
class Model:
    name: str
    mb: int
    about: str

    @property
    def file(self) -> str:
        return f"ggml-{self.name}.bin"


CATALOG = [
    Model("large-v3-turbo", 1549, "Recommended. Close to the best accuracy, much faster"),
    Model("large-v3-turbo-q5_0", 547, "Compressed turbo. Good for cards with less memory"),
    Model("large-v3", 2952, "Most accurate, slowest"),
    Model("medium", 1463, "Older and slower than turbo"),
    Model("medium.en", 1463, "English only"),
    Model("small", 465, "Quick, with more mistakes"),
    Model("small.en", 465, "English only, good without a GPU"),
    Model("base", 141, "Rough drafts"),
    Model("base.en", 141, "English only rough drafts"),
    Model("tiny", 74, "Fastest, least accurate"),
]


def size_text(mb: float) -> str:
    return f"{mb / 1024:.1f} GB" if mb >= 1000 else f"{mb:.0f} MB"


def list_models(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.glob("ggml-*.bin")
                      if "silero" not in p.name and p.stat().st_size > 10_000_000)
    except OSError:
        return []


def find_existing_models() -> Path | None:
    """Look in the EXISTING folders and their direct subfolders for models."""
    for root in EXISTING:
        try:
            folders = [root, *(p for p in root.iterdir() if p.is_dir())]
        except OSError:
            continue
        for folder in folders:
            if list_models(folder):
                return folder
    return None


def find_engine() -> str | None:
    for marker in sorted(HOME.glob(f"engine*/{READY}"), key=lambda p: p.stat().st_mtime, reverse=True):
        for p in marker.parent.rglob(EXE):
            return str(p)
    return shutil.which("whisper-cli")


class Stopped(Exception):
    pass


@dataclass
class Task:
    """One download. The dialog reads these fields while it runs."""
    key: str
    progress: float = 0.0
    note: str = "Waiting"
    error: str = ""
    result: str = ""
    finished: bool = False
    stop: threading.Event = field(default_factory=threading.Event)


class Speech:
    def __init__(self):
        self.models_dir = HOME / "models"
        self.engine = find_engine()
        self.tasks: dict[str, Task] = {}
        self.pool = Pool(2)
        self.changed = threading.Event()      # set when the models or engine on disk change

    def find_vad(self) -> str:
        """Path to the speech detector, fetching it the first time. Empty if unavailable."""
        path = HOME / VAD_NAME
        if not path.exists():
            try:
                self._from_hugging_face(Task("vad"), VAD_LIST, VAD_FILE, VAD_NAME, HOME)
            except Exception:
                return ""
        return str(path)

    def models(self) -> list[Path]:
        return list_models(self.models_dir)

    def busy(self) -> bool:
        return any(not t.finished for t in self.tasks.values())

    def install_model(self, model: Model):
        self._start(model.name, self._get_model, model, self.models_dir)

    def install_engine(self, nvidia: bool):
        self._start("engine", self._get_engine, nvidia)

    def stop(self, key: str):
        if task := self.tasks.get(key):
            task.stop.set()

    def stop_all(self):
        for task in self.tasks.values():
            task.stop.set()

    def _start(self, key, fn, *args):
        old = self.tasks.get(key)
        if old and not old.finished:
            return
        task = self.tasks[key] = Task(key)
        self.pool.submit(self._run, task, fn, *args)

    def _run(self, task: Task, fn, *args):
        try:
            fn(task, *args)
        except Stopped:
            pass
        except requests.RequestException as e:
            task.error = f"Download failed: {type(e).__name__}. Click Install to carry on where it stopped."
        except Exception as e:
            task.error = str(e)[:300] or type(e).__name__
        task.finished = True
        self.changed.set()

    # ---- downloads

    def _get_model(self, task: Task, model: Model, folder: Path):
        self._from_hugging_face(task, MODEL_LIST, MODEL_FILE, model.file, folder)

    def _from_hugging_face(self, task: Task, index: str, base: str, name: str, folder: Path):
        task.note = "Looking up the file"
        listing = requests.get(index, timeout=30)
        listing.raise_for_status()
        entry = next((f for f in listing.json() if f.get("path") == name), None)
        if not entry or not (entry.get("lfs") or {}).get("oid"):
            raise RuntimeError("Hugging Face no longer lists this model.")
        folder.mkdir(parents=True, exist_ok=True)
        self._fetch(task, base + name, folder / name,
                    entry["lfs"].get("size") or entry["size"], entry["lfs"]["oid"])

    def _get_engine(self, task: Task, nvidia: bool):
        task.note = "Finding the latest version"
        reply = requests.get(RELEASES, timeout=30, headers={"Accept": "application/vnd.github+json"})
        reply.raise_for_status()
        wanted = CUDA_ZIP if nvidia else CPU_ZIP
        # Numbered releases carry no files; builds are attached to the matching nightly tags.
        asset = next((a for r in reply.json() for a in r.get("assets", [])
                      if wanted.fullmatch(a["name"])), None)
        if not asset:
            raise RuntimeError("No Windows build was found in the recent whisper.cpp releases.")
        digest = (asset.get("digest") or "").removeprefix("sha256:")
        if not digest:
            raise RuntimeError("GitHub gave no checksum for this build, so it wasn't installed.")
        if self._is_current(asset):
            task.result = "You have the latest version"
            return
        HOME.mkdir(parents=True, exist_ok=True)
        archive = HOME / asset["name"]
        self._fetch(task, asset["browser_download_url"], archive, asset["size"], digest)
        task.note = "Unpacking"
        # Unpack straight into a new final folder. Renaming a folder whose .exe has just run fails
        # on Windows while antivirus still has the files open.
        old = [p for p in HOME.glob("engine*") if p.is_dir()]
        fresh = HOME / f"engine-{time.time_ns()}"
        try:
            with zipfile.ZipFile(archive) as z:
                z.extractall(fresh)
            exe = next(fresh.rglob(EXE), None)
            if not exe:
                raise RuntimeError(f"The download didn't contain {EXE}.")
            if not WINDOWS:
                exe.chmod(0o755)
            task.note = "Testing"
            self._test(exe)
            (fresh / READY).write_text(asset["name"], encoding="utf-8")
        except Exception:
            shutil.rmtree(fresh, ignore_errors=True)
            raise                                # the zip stays, so a retry skips the download
        self.engine = find_engine()
        task.result = "Installed the latest version"
        for folder in old:                       # anything still in use is cleared next time
            (folder / READY).unlink(missing_ok=True)
            shutil.rmtree(folder, ignore_errors=True)
        try:
            archive.unlink()
        except OSError:
            pass

    def _is_current(self, asset: dict) -> bool:
        """True if this same build was installed after it was published, and it still runs."""
        exe = find_engine()
        marker = next((p / READY for p in Path(exe).parents if (p / READY).is_file()), None) if exe else None
        published = asset.get("updated_at") or asset.get("created_at")
        if not marker or not published or marker.read_text(encoding="utf-8") != asset["name"]:
            return False
        if marker.stat().st_mtime < datetime.fromisoformat(published.replace("Z", "+00:00")).timestamp():
            return False
        try:
            self._test(Path(exe))
        except Exception:
            return False            # damaged install: download it again
        return True

    @staticmethod
    def _test(exe: Path):
        r = subprocess.run([str(exe), "-h"], capture_output=True, timeout=60,
                           stdin=subprocess.DEVNULL, cwd=exe.parent, **SPAWN)
        if r.returncode & 0xFFFFFFFF == 0xC0000135:
            raise RuntimeError("A Windows component is missing. Install the Microsoft Visual C++ "
                               "Redistributable (x64), then click Install again.")
        if b"--model" not in r.stdout + r.stderr:
            raise RuntimeError(f"The engine didn't start (code {r.returncode & 0xFFFFFFFF:#x}).")

    def _fetch(self, task: Task, url: str, target: Path, size: int, sha256: str):
        """Download with resume, then check it against the publisher's SHA-256 before using it."""
        if target.exists() and target.stat().st_size == size:
            task.note = "Checking the earlier download"
            with open(target, "rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() == sha256.lower():
                    return
        part = target.with_name(target.name + ".part")
        have = part.stat().st_size if part.exists() else 0
        if have > size:
            part.unlink()
            have = 0
        if shutil.disk_usage(target.parent).free < size - have + 200_000_000:
            raise RuntimeError(f"Not enough free space in {target.parent}.")
        digest = hashlib.sha256()
        if have:
            task.note = "Checking the earlier part"
            with open(part, "rb") as f:
                while chunk := f.read(1 << 20):
                    if task.stop.is_set():
                        raise Stopped
                    digest.update(chunk)
        if have < size:
            headers = {"Range": f"bytes={have}-"} if have else {}
            with requests.get(url, stream=True, timeout=30, headers=headers) as r:
                r.raise_for_status()
                if have and r.status_code != 206:      # server ignored the resume request
                    have, digest = 0, hashlib.sha256()
                with open(part, "ab" if have else "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        if task.stop.is_set():
                            raise Stopped
                        f.write(chunk)
                        digest.update(chunk)
                        have += len(chunk)
                        task.progress = min(1.0, have / size)
                        task.note = f"{size_text(have / 1048576)} of {size_text(size / 1048576)}"
        if have != size:
            raise requests.ConnectionError("incomplete")
        if digest.hexdigest() != sha256.lower():
            part.unlink(missing_ok=True)
            raise RuntimeError("The file didn't match its checksum, so it was deleted. Try again.")
        os.replace(part, target)
