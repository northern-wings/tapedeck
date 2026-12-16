"""Tapedeck engine: download queue, hardware detection and conversion. No UI code here."""
from __future__ import annotations

import glob
import itertools
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp
from yt_dlp.utils import DownloadCancelled

WINDOWS = os.name == "nt"
THREADS = os.cpu_count() or 4
# No console pop-ups, and slightly below normal priority so the PC stays usable at 100% load.
SPAWN = {"creationflags": 0x08000000 | 0x00004000} if WINDOWS else {}
TEMP_NAME = ".tapedeck-tmp"

QUEUED, DOWNLOADING, WAITING, CONVERTING, WAITING_TEXT, TRANSCRIBING, DONE, FAILED, CANCELED = (
    "Queued", "Downloading", "Waiting to convert", "Converting", "Waiting to transcribe",
    "Transcribing", "Done", "Failed", "Canceled")
ACTIVE = {QUEUED, DOWNLOADING, WAITING, CONVERTING, WAITING_TEXT, TRANSCRIBING}


class Canceled(Exception):
    pass


# ---------------------------------------------------------------- hardware

@dataclass(frozen=True)
class Encoder:
    key: str
    label: str
    suffix: str            # ffmpeg encoder suffix, e.g. h264_<suffix>
    parallel: int          # sensible number of simultaneous encodes
    hwaccel: tuple = ()    # decode flags that keep frames on the GPU
    gpu_filter: tuple = ()  # converts 10-bit frames to 8-bit on the GPU

    def codec(self, kind: str) -> str:
        if self.key == "cpu":
            return {"h264": "libx264", "hevc": "libx265"}[kind]
        return f"{kind}_{self.suffix}"

    def quality(self, kind: str) -> list[str]:
        h264 = kind == "h264"
        if self.key == "nvenc":
            return ["-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "20" if h264 else "23",
                    "-b:v", "0", "-multipass", "qres", "-rc-lookahead", "20",
                    "-spatial-aq", "1", "-temporal-aq", "1"]
        if self.key == "amf":
            qp = 20 if h264 else 22
            return ["-usage", "transcoding", "-quality", "quality", "-rc", "cqp",
                    "-qp_i", str(qp), "-qp_p", str(qp + 2)]
        if self.key == "qsv":
            return ["-preset", "slower", "-global_quality", "21" if h264 else "23"]
        if self.key == "videotoolbox":
            return ["-q:v", "65"]
        return ["-preset", "fast" if h264 else "medium", "-crf", "19" if h264 else "22"]


ENCODERS = [
    Encoder("nvenc", "NVIDIA NVENC", "nvenc", 3,
            ("-hwaccel", "cuda", "-hwaccel_output_format", "cuda"),
            ("-vf", "scale_cuda=format=yuv420p")),
    Encoder("amf", "AMD AMF", "amf", 2, ("-hwaccel", "d3d11va")),
    Encoder("qsv", "Intel Quick Sync", "qsv", 2, ("-hwaccel", "d3d11va")),
    Encoder("videotoolbox", "Apple VideoToolbox", "videotoolbox", 2, ("-hwaccel", "videotoolbox")),
]
CPU = Encoder("cpu", f"CPU ({THREADS} threads)", "", 1)


def find_tool(name: str) -> str | None:
    """Find ffmpeg/ffprobe, including a winget install this process's PATH predates."""
    exe = name + (".exe" if WINDOWS else "")
    here = Path(__file__).parent / exe
    if here.is_file():
        return str(here)
    if found := shutil.which(name):
        return found
    local = os.environ.get("LOCALAPPDATA")
    if WINDOWS and local:
        link = Path(local, "Microsoft", "WinGet", "Links", exe)
        if link.is_file():
            return str(link)
        pattern = os.path.join(local, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "**", exe)
        if hits := glob.glob(pattern, recursive=True):
            return hits[0]
    return None


class Hardware:
    """Tests each GPU encoder with a real encode, since being listed doesn't mean it works."""

    def __init__(self):
        self.ffmpeg = find_tool("ffmpeg")
        self.ffprobe = find_tool("ffprobe")
        self.encoders: list[Encoder] = []
        self.failures: dict[str, str] = {}

    def detect(self):
        if not self.ffmpeg:
            return
        for enc in ENCODERS:
            error = self._try(enc)
            if error is None:
                self.encoders.append(enc)
            else:
                self.failures[enc.label] = error
        self.encoders.append(CPU)

    def _try(self, enc: Encoder) -> str | None:
        for kind in ("h264", "hevc"):
            cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                   "testsrc2=size=640x360:rate=30", "-frames:v", "10", "-pix_fmt", "yuv420p",
                   "-c:v", enc.codec(kind), *enc.quality(kind), "-f", "null", "-"]
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                                   timeout=20, stdin=subprocess.DEVNULL, **SPAWN)
            except (OSError, subprocess.TimeoutExpired) as e:
                return str(e)
            if r.returncode:
                lines = r.stderr.strip().splitlines()
                return lines[0] if lines else "test encode failed"
        return None

    def get(self, key: str) -> Encoder:
        for enc in self.encoders:
            if enc.key == key:
                return enc
        return self.encoders[0] if self.encoders else CPU


# ---------------------------------------------------------------- jobs

@dataclass(frozen=True)
class Options:
    fmt: str = "mp3"              # mp3 | mp4 | text
    mp3_quality: str = "v0"       # v0 | 320 | 192 | 128
    max_height: int = 1080        # 0 = best available
    video_mode: str = "h264"      # original | h264 | hevc
    folder: str = ""
    playlist: bool = False
    encoder: str = "auto"
    browser: str = ""             # browser to read cookies from
    transcript: bool = False      # also write a transcript (always on for fmt "text")
    whisper: str = ""             # path to whisper-cli
    model: str = ""               # path to a ggml model
    language: str = "auto"
    text_files: tuple = ("txt", "srt")
    stamps: bool = True           # put [mm:ss] before each line of the .txt

    @property
    def wants_text(self) -> bool:
        return self.transcript or self.fmt == "text"

    @property
    def extensions(self) -> list[str]:
        media = [] if self.fmt == "text" else [self.fmt]
        return media + (list(self.text_files) if self.wants_text else [])


_ids = itertools.count(1)


@dataclass
class Job:
    url: str
    opts: Options
    title: str = ""
    state: str = QUEUED
    progress: float = 0.0
    detail: str = ""
    path: str = ""
    error: str = ""
    bytes_per_s: float = 0.0      # live download speed
    encode_x: float = 0.0         # live conversion speed, as a multiple of playback speed
    started: float = 0.0
    download_s: float = 0.0       # reading the page + downloading + merging
    convert_s: float = 0.0
    transcribe_s: float = 0.0
    total_s: float = 0.0          # start of download to finished file, waiting included
    id: int = field(default_factory=lambda: next(_ids))
    cancel: threading.Event = field(default_factory=threading.Event)
    proc: subprocess.Popen | None = None


def clock(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02}m" if hours else f"{minutes}m {secs:02}s"


def read_srt(text: str) -> list[tuple[str, str, str]]:
    """Parse whisper's .srt into (start, end, text)."""
    found = re.findall(r"(\d+:\d\d:\d\d,\d+) --> (\d+:\d\d:\d\d,\d+)\r?\n(.*?)(?:\r?\n\r?\n|\Z)", text, re.S)
    return [(a, b, " ".join(t.split())) for a, b, t in found if t.strip()]


def drop_loops(lines: list[tuple[str, str, str]], most: int = 5):
    """Cut runs where Whisper got stuck repeating one line. Returns (lines, start of each run)."""
    kept, loops = [], []
    for _, group in itertools.groupby(lines, key=lambda x: x[2]):
        run = list(group)
        if len(run) > most:
            loops.append(short_time(run[0][0]))
            run = run[:1]
        kept += run
    return kept, loops


def short_time(stamp: str) -> str:
    stamp = stamp.split(",")[0]
    return stamp[3:] if stamp.startswith("00:") else stamp


class Pool:
    """FIFO worker pool whose size can change while it's running."""

    def __init__(self, limit: int):
        self.limit, self.workers = limit, 0
        self.items: deque = deque()
        self.lock = threading.Lock()

    def submit(self, fn, *args):
        with self.lock:
            self.items.append((fn, args))
            self._grow()

    def resize(self, limit: int):
        with self.lock:
            self.limit = max(1, limit)
            self._grow()

    def _grow(self):
        for _ in range(min(self.limit - self.workers, len(self.items))):
            self.workers += 1
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            with self.lock:
                if not self.items or self.workers > self.limit:
                    self.workers -= 1
                    return
                fn, args = self.items.popleft()
            fn(*args)


class QuietLogger:
    def __init__(self):
        self.lines: deque = deque(maxlen=200)

    def debug(self, msg):
        pass

    info = debug

    def warning(self, msg):
        self.lines.append(f"WARNING {msg}")

    def error(self, msg):
        self.lines.append(f"ERROR {msg}")


def explain(err: Exception | str) -> str:
    """Turn yt-dlp/ffmpeg errors into something a person can act on."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(err)).replace("ERROR: ", "").strip()
    low = text.lower()
    if "not a bot" in low or "confirm your age" in low:
        return "YouTube wants a sign-in. Sign in to YouTube in Firefox, then set Sign-in to Firefox."
    if "private video" in low:
        return "This video is private."
    if "http error 403" in low or "requested format is not available" in low:
        return "YouTube refused the download. Click Update yt-dlp, restart and try again."
    if "no space left" in low:
        return "The disk is full."
    return (text.splitlines() or ["Unknown error"])[0][:300]


def is_single_video(url: str) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").removeprefix("www.").removeprefix("m.").removeprefix("music.")
    if host == "youtu.be":
        return True
    return host == "youtube.com" and (
        (u.path == "/watch" and "v" in parse_qs(u.query)) or u.path.startswith("/shorts/"))


def is_youtube_link(url: str) -> bool:
    """A video, short, live stream or playlist on YouTube. Channels don't count."""
    u = urlparse(url)
    host = (u.hostname or "").removeprefix("www.").removeprefix("m.").removeprefix("music.")
    if host == "youtu.be":
        return len(u.path) > 1
    query = parse_qs(u.query)
    return host == "youtube.com" and (
        (u.path == "/watch" and "v" in query) or (u.path == "/playlist" and "list" in query)
        or re.match(r"/(shorts|live)/\w", u.path) is not None)


def clean_links(text: str) -> list[str]:
    """Pull unique http(s) links out of pasted text. Bare youtube.com/... links work too."""
    found = []
    for token in re.split(r"[\s<>\"]+", text):
        token = token.strip(",;")
        if re.match(r"(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/", token, re.I):
            token = "https://" + token
        if re.match(r"https?://[^/]+", token, re.I) and token not in found:
            found.append(token)
    return found


class Engine:
    def __init__(self, hardware: Hardware, downloads: int = 4, encodes: int = 0):
        self.hw = hardware
        self.log = QuietLogger()
        self.jobs: list[Job] = []
        self.lock = threading.Lock()
        self.expanding = 0
        self.messages: deque = deque()
        self.reserved: set[str] = set()
        self.expand_pool = Pool(2)
        self.download_pool = Pool(downloads)
        self.audio_pool = Pool(THREADS)        # MP3 encoding is one thread per file
        self.video_pool = Pool(encodes or 1)
        self.copy_pool = Pool(4)
        self.find_vad = lambda: ""             # set by the app: returns the speech detector's path
        self.text_pool = Pool(1)               # one at a time: a big model nearly fills a GPU's memory

    # ---- queue

    def add(self, links: list[str], opts: Options):
        for url in links:
            if is_single_video(url) and not (opts.playlist and "list=" in url):
                self._enqueue(Job(url, opts, title=url))
            else:
                with self.lock:
                    self.expanding += 1
                self.expand_pool.submit(self._expand, url, opts)

    def add_files(self, paths: list[str], opts: Options):
        """Transcribe audio or video files already on this computer."""
        for path in paths:
            self._enqueue(Job(path, opts, title=Path(path).stem))

    def _enqueue(self, job: Job):
        with self.lock:
            self.jobs.append(job)
        self._submit(job)

    def _submit(self, job: Job):
        if os.path.isabs(job.url):
            self.copy_pool.submit(self._open_local, job)
        else:
            self.download_pool.submit(self._download, job)

    def cancel(self, job: Job):
        if job.state not in ACTIVE:
            return
        job.cancel.set()
        if job.state in (QUEUED, WAITING, WAITING_TEXT):
            job.state = CANCELED
        if (proc := job.proc) and proc.poll() is None:
            proc.kill()

    def retry(self, job: Job):
        if job.state in (FAILED, CANCELED):
            with self.lock:
                if job in self.jobs:
                    url, opts = job.url, job.opts
                    if job.path and opts.fmt != "text" and os.path.exists(job.path):
                        # The media file is already saved, so only the transcript needs redoing.
                        url, opts = job.path, replace(opts, fmt="text")
                    self.jobs[self.jobs.index(job)] = new = Job(url, opts, title=job.title)
                    self._submit(new)

    def clear_finished(self):
        with self.lock:
            self.jobs = [j for j in self.jobs if j.state in ACTIVE]

    def shutdown(self):
        """Cancel everything, wait briefly for workers to stop, then remove partial files."""
        for job in list(self.jobs):
            self.cancel(job)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and any(j.state in ACTIVE for j in self.jobs):
            time.sleep(0.05)
        for folder in {j.opts.folder for j in self.jobs}:
            root = Path(folder, TEMP_NAME)
            for leftover in root.glob(f"{os.getpid()}-*"):
                shutil.rmtree(leftover, ignore_errors=True)
            self._drop_temp_root(root / "x")

    # ---- yt-dlp

    def _ydl_params(self, opts: Options) -> dict:
        params = {
            "quiet": True, "no_warnings": True, "noprogress": True, "logger": self.log,
            "noplaylist": not opts.playlist, "windowsfilenames": True,
            "js_runtimes": {"deno": {}, "node": {}},
            "retries": 10, "fragment_retries": 10, "socket_timeout": 30,
        }
        if self.hw.ffmpeg:
            params["ffmpeg_location"] = os.path.dirname(self.hw.ffmpeg)
        if opts.browser:
            params["cookiesfrombrowser"] = (opts.browser,)
        return params

    def _expand(self, url: str, opts: Options):
        """Turn a playlist or channel link into one job per video."""
        try:
            params = {**self._ydl_params(opts), "extract_flat": "in_playlist"}
            with yt_dlp.YoutubeDL(params) as ydl:
                self._walk(ydl, ydl.extract_info(url, download=False), url, opts)
        except Exception as e:
            job = Job(url, opts, title=url, state=FAILED, error=explain(e))
            with self.lock:
                self.jobs.append(job)
        finally:
            with self.lock:
                self.expanding -= 1

    def _walk(self, ydl, info: dict, url: str, opts: Options, depth: int = 0):
        if "entries" not in info:
            self._enqueue(Job(info.get("webpage_url") or url, opts, title=info.get("title") or url))
            return
        count = 0
        for entry in info["entries"]:
            if not entry:
                continue
            count += 1
            link = entry.get("url") or entry.get("webpage_url")
            if "entries" in entry:                       # channel tab, already expanded
                self._walk(ydl, entry, link or url, opts, depth + 1)
            elif entry.get("ie_key") == "YoutubeTab" and depth < 2:
                self._walk(ydl, ydl.extract_info(link, download=False), link, opts, depth + 1)
            elif link:
                self._enqueue(Job(link, opts, title=entry.get("title") or link))
        if not count:
            self.messages.append(f"No videos found at {url}")

    def _download(self, job: Job):
        if job.cancel.is_set():
            job.state = CANCELED
            return
        temp = Path(job.opts.folder, TEMP_NAME, f"{os.getpid()}-{job.id}")
        try:
            with self.lock:
                temp.mkdir(parents=True, exist_ok=True)
            job.started = time.monotonic()
            job.state, job.detail = DOWNLOADING, "Reading video info"
            params = self._ydl_params(job.opts)
            params.update({
                "outtmpl": {"default": str(temp / "source.%(ext)s")},
                "progress_hooks": [self._download_hook(job)],
                "postprocessor_hooks": [lambda d: self._check(job)],
                "concurrent_fragment_downloads": 8,
                "playlist_items": "1",
                "match_filter": lambda i, incomplete=False: "live" if i.get("is_live") else None,
            })
            if job.opts.fmt != "mp4":
                params.update({"format": "ba/b", "format_sort": ["lang"],
                               "writethumbnail": job.opts.fmt == "mp3"})
            else:
                params.update(self._video_format(job.opts))
            with yt_dlp.YoutubeDL(params) as ydl:
                info = ydl.extract_info(job.url, download=True)
            self._check(job)
            if info and "entries" in info:
                info = next(iter(info["entries"]), None)
            if not info:
                raise RuntimeError("No video found at this link.")
            if info.get("is_live"):
                raise RuntimeError("This is a live stream. Try again once it has ended.")
            done = info.get("requested_downloads") or []
            source = done[0].get("filepath") if done else None
            if not source or not os.path.exists(source):
                raise RuntimeError("The download finished without producing a file.")
            job.title = info.get("title") or job.title
            meta = {k: info[k] for k in ("title", "artist", "uploader", "channel", "album",
                                         "upload_date", "duration", "webpage_url") if info.get(k)}
            self._queue_convert(job, source, temp, meta)
        except Exception as e:
            self._finish_bad(job, e, temp)

    def _open_local(self, job: Job):
        temp = Path(job.opts.folder, TEMP_NAME, f"{os.getpid()}-{job.id}")
        try:
            self._check(job)
            if not os.path.exists(job.url):
                raise RuntimeError("This file no longer exists.")
            with self.lock:
                temp.mkdir(parents=True, exist_ok=True)
            job.started = time.monotonic()
            self._queue_convert(job, job.url, temp, {})
        except Exception as e:
            self._finish_bad(job, e, temp)

    @staticmethod
    def _video_format(opts: Options) -> dict:
        height = opts.max_height
        if opts.video_mode == "h264":
            height = min(height or 2160, 2160)          # H.264 hardware tops out at 4K
        res = f"res:{height}" if height else "res"
        sort = ["lang", res, "fps"]
        if opts.video_mode != "original":
            sort.append("hdr:sdr")                      # avoids washed-out colour
        if opts.video_mode == "h264":
            sort.append("vcodec:h264")                  # already H.264? then no re-encode needed
        sort.append("acodec:aac")
        return {"format": "bv*+ba/b", "format_sort": sort, "merge_output_format": "mkv"}

    def _check(self, job: Job):
        if job.cancel.is_set():
            raise DownloadCancelled

    def _download_hook(self, job: Job):
        parts: dict[str, tuple[int, int]] = {}

        def hook(d):
            self._check(job)
            info = d.get("info_dict") or {}
            if info.get("title"):
                job.title = info["title"]
            got = d.get("downloaded_bytes") or 0
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            parts[d.get("filename", "")] = (got, total)
            wanted = sum(f.get("filesize") or f.get("filesize_approx") or 0
                         for f in info.get("requested_formats") or [])
            everything = max(wanted, sum(t for _, t in parts.values()))
            if everything:
                job.progress = min(1.0, sum(g for g, _ in parts.values()) / everything)
            if speed := d.get("speed"):
                job.bytes_per_s = speed
                job.detail = f"{speed / 1e6:.1f} MB/s"
        return hook

    # ---- conversion

    def _queue_convert(self, job: Job, source: str, temp: Path, meta: dict):
        job.download_s = time.monotonic() - job.started
        job.state, job.progress, job.detail, job.bytes_per_s = WAITING, 0.0, "", 0.0
        if not meta.get("duration"):
            try:
                meta["duration"] = float(self._probe(source, "format=duration"))
            except ValueError:
                pass
        if job.opts.fmt == "text":
            self._queue_text(job, source, temp, meta, self._reserve(job))
            return
        if job.opts.fmt == "mp3":
            pool, kind = self.audio_pool, "mp3"
        else:
            codec = self._probe(source, "stream=codec_name", "-select_streams", "v:0")
            mode = job.opts.video_mode
            kind = "copy" if mode == "original" or codec == mode else mode
            pool = self.copy_pool if kind == "copy" else self.video_pool
        if job.cancel.is_set():
            raise Canceled
        pool.submit(self._convert, job, source, temp, meta, kind)

    def _probe(self, source: str, entry: str, *extra: str) -> str:
        r = subprocess.run([self.hw.ffprobe, "-v", "error", *extra, "-show_entries", entry,
                            "-of", "default=nw=1:nk=1", source],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, **SPAWN)
        return r.stdout.strip()

    def _convert(self, job: Job, source: str, temp: Path, meta: dict, kind: str):
        stem = None
        try:
            if job.cancel.is_set():
                raise Canceled
            job.state = CONVERTING
            out = temp / f"output.{job.opts.fmt}"
            started = time.monotonic()
            errors = []
            for label, cmd in self._commands(job, source, temp, meta, kind, out):
                error = self._ffmpeg(job, cmd, meta.get("duration") or 0, label)
                if error is None:
                    break
                errors.append(f"{label}: {error}")
                self.log.warning(f"{job.title}: {label} failed: {error}")
            else:
                raise RuntimeError("Conversion failed. " + errors[-1])
            stem = self._reserve(job)
            target = Path(f"{stem}.{job.opts.fmt}")
            os.replace(out, target)
            job.path = str(target)
            job.convert_s, job.encode_x = time.monotonic() - started, 0.0
            job.detail = label
            if job.opts.wants_text:
                self._queue_text(job, source, temp, meta, stem)
            else:
                self._complete(job, temp, stem)
        except Exception as e:
            self._finish_bad(job, e, temp, stem)

    def _complete(self, job: Job, temp: Path, stem: str):
        shutil.rmtree(temp, ignore_errors=True)
        self._drop_temp_root(temp)
        self._release(stem)
        job.total_s, job.encode_x, job.progress = time.monotonic() - job.started, 0.0, 1.0
        job.state = DONE

    # ---- transcription

    def _queue_text(self, job: Job, source: str, temp: Path, meta: dict, stem: str):
        job.state, job.progress = WAITING_TEXT, 0.0
        self.text_pool.submit(self._transcribe, job, source, temp, meta, stem)

    def _transcribe(self, job: Job, source: str, temp: Path, meta: dict, stem: str):
        made = job.detail            # how the media file was made, shown again at the end
        try:
            if job.cancel.is_set():
                raise Canceled
            job.state = TRANSCRIBING
            started = time.monotonic()
            duration = meta.get("duration") or 0
            error = self._ffmpeg(job, [self.hw.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats",
                                       "-y", "-progress", "pipe:1", "-i", source, "-map", "0:a:0",
                                       "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                                       str(temp / "audio.wav")], duration, "Preparing audio")
            if error:
                raise RuntimeError(f"Couldn't read the audio: {error}")
            job.detail = "Preparing the speech detector"
            vad = self.find_vad()
            # Only send speech to Whisper: over music or silence it invents lines.
            detect = ["--vad", "-vm", vad, "-vt", "0.4", "-vp", "200"] if vad else []
            for extra in (detect, [*detect, "-ng"]):          # GPU first, then CPU
                error, device = self._whisper(job, temp, duration, extra)
                if error is None:
                    break
                self.log.warning(f"{job.title}: transcription failed: {error}")
            else:
                raise RuntimeError(f"Transcription failed: {error}")
            lines, loops = drop_loops(read_srt(
                (temp / "transcript.srt").read_text(encoding="utf-8", errors="replace")))
            if not lines:
                raise RuntimeError("No speech was found.")
            for ext in job.opts.text_files:
                if ext == "srt":
                    body = "\n".join(f"{i}\n{a} --> {b}\n{t}\n" for i, (a, b, t) in enumerate(lines, 1))
                else:
                    body = "".join(f"[{short_time(a)}] {t}\n" if job.opts.stamps else f"{t}\n"
                                   for a, _, t in lines)
                Path(f"{stem}.{ext}").write_text(body, encoding="utf-8")
            job.path = job.path or f"{stem}.{job.opts.text_files[0]}"
            job.transcribe_s = time.monotonic() - started
            job.detail = ", ".join(x for x in (
                f"got stuck at {', '.join(loops[:3])}" if loops else "", made,
                f"transcribed on {device}", "" if vad else "no speech detector") if x)
            self._complete(job, temp, stem)
        except Exception as e:
            if job.path and not job.cancel.is_set():
                e = RuntimeError(f"The {job.opts.fmt.upper()} is saved, but there's no transcript. {explain(e)}")
            self._finish_bad(job, e, temp, stem)

    def _whisper(self, job: Job, temp: Path, duration: float, extra: list[str]):
        """Run whisper-cli, streaming its text. Returns (error or None, device)."""
        # Fixed names inside the temp folder keep odd characters in titles away from whisper-cli.
        cmd = [job.opts.whisper, "-m", job.opts.model, "-f", "audio.wav", "-of", "transcript",
               "-l", job.opts.language, "-t", str(max(1, min(8, THREADS // 2))), "-sns",
               "-mc", "0",        # don't feed earlier text back in: that's what makes loops snowball
               "-osrt", *extra]
        job.progress, job.encode_x, job.detail = 0.0, 0.0, "Loading the model"
        device, started, errors = "CPU", 0.0, []
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=temp,
                                stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                errors="replace", **SPAWN)
        job.proc = proc
        if job.cancel.is_set():
            proc.kill()
        for line in proc.stdout:
            line = line.strip()
            if m := re.match(r"\[[\d:.]+ --> (\d+):(\d+):([\d.]+)\]\s*(.*)", line):
                at = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
                if duration:
                    job.progress = min(1.0, at / duration)
                job.encode_x = at / max(0.1, time.monotonic() - started)
                job.detail = m[4]
            elif m := re.search(r"using (\w+?)\d* backend", line):
                if m[1].upper() not in ("CPU", "BLAS"):
                    device = "GPU"
            elif line.startswith("main: processing"):
                started = time.monotonic()
                job.detail = "Listening"
            elif re.search(r"error|failed", line, re.I):
                errors.append(line)
        code = proc.wait()
        job.proc = None
        if job.cancel.is_set():
            raise Canceled
        if code == 0 and (temp / "transcript.srt").exists():
            return None, device
        return (errors[-1] if errors else f"whisper exit code {code & 0xFFFFFFFF:#x}"), device

    def _commands(self, job, source, temp, meta, kind, out):
        """Yield (label, command) attempts, fastest first."""
        head = [self.hw.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats", "-y",
                "-progress", "pipe:1"]
        tags = self._tags(meta)
        if kind == "mp3":
            quality = (["-q:a", "0"] if job.opts.mp3_quality == "v0"
                       else ["-b:a", f"{job.opts.mp3_quality}k"])
            audio = ["-c:a", "libmp3lame", *quality, "-id3v2_version", "3", *tags, str(out)]
            cover = next((p for p in temp.iterdir()
                          if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")), None)
            if cover:
                yield "MP3", [*head, "-i", source, "-i", str(cover), "-map", "0:a:0", "-map", "1:v:0",
                              "-c:v", "mjpeg", "-q:v", "3", "-pix_fmt", "yuvj420p",
                              "-disposition:v", "attached_pic", *audio]
            yield "MP3", [*head, "-i", source, "-map", "0:a:0", *audio]
            return

        streams = ["-map", "0:v:0", "-map", "0:a:0?"]
        tail = ["-movflags", "+faststart", *tags, str(out)]
        if kind == "copy":
            yield "No re-encode", [*head, "-i", source, *streams, "-c", "copy", *tail]
            yield "Audio re-encode", [*head, "-i", source, *streams, "-c:v", "copy",
                                      "-c:a", "aac", "-b:a", "192k", *tail]
            return

        hvc1 = ["-tag:v", "hvc1"] if kind == "hevc" else []
        enc = self.hw.get(job.opts.encoder)
        for e in dict.fromkeys((enc, CPU)):
            video = ["-c:v", e.codec(kind), *e.quality(kind), *hvc1]
            audio = ["-c:a", "aac", "-b:a", "192k"]
            if e.hwaccel:
                pixels = e.gpu_filter or ("-pix_fmt", "nv12")
                yield e.label, [*head, *e.hwaccel, "-i", source, *streams, *pixels,
                                *video, *audio, *tail]
            yield e.label, [*head, "-i", source, *streams, "-pix_fmt", "yuv420p",
                            *video, *audio, *tail]

    @staticmethod
    def _tags(meta: dict) -> list[str]:
        artist = meta.get("artist") or meta.get("uploader") or meta.get("channel")
        tags = {"title": meta.get("title"), "artist": artist, "album": meta.get("album"),
                "date": (meta.get("upload_date") or "")[:4], "comment": meta.get("webpage_url")}
        return [x for k, v in tags.items() if v for x in ("-metadata", f"{k}={v}")]

    def _ffmpeg(self, job: Job, cmd: list[str], duration: float, label: str) -> str | None:
        """Run ffmpeg with live progress. Returns None on success, else the error text."""
        job.progress, job.detail = 0.0, label
        tail: deque = deque(maxlen=5)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                errors="replace", **SPAWN)
        job.proc = proc
        if job.cancel.is_set():
            proc.kill()
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.lstrip("-").isdigit() and duration:
                job.progress = max(0.0, min(1.0, int(value) / 1e6 / duration))
            elif key == "speed" and value.strip().endswith("x"):
                try:
                    job.encode_x = float(value.strip()[:-1])
                except ValueError:
                    continue
                job.detail = f"{label}, {job.encode_x:.3g}x speed"
            elif not re.fullmatch(r"[a-z_0-9]+", key) and line.strip():
                tail.append(line.strip())
        code = proc.wait()
        job.proc = None
        if job.cancel.is_set():
            raise Canceled
        return None if code == 0 else (tail[0] if tail else f"ffmpeg exit code {code}")

    # ---- files

    def _reserve(self, job: Job) -> str:
        """Pick a path (without extension) that overwrites nothing, even with parallel jobs.

        A job's media and transcript share one name, so players find the subtitles."""
        name = yt_dlp.utils.sanitize_filename(job.title, restricted=False)
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
        name = name.encode()[:180].decode(errors="ignore").strip(" .") or "video"
        if re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", name, re.I):
            name = "_" + name
        with self.lock:
            for n in itertools.count(1):
                suffix = "" if n == 1 else f" ({n})"
                stem = str(Path(job.opts.folder, name + suffix))
                files = {f"{stem}.{ext}".lower() for ext in job.opts.extensions}
                if files & self.reserved or any(os.path.exists(f"{stem}.{ext}")
                                                for ext in job.opts.extensions):
                    continue
                self.reserved |= files
                return stem

    def _release(self, stem: str | None):
        if stem:
            with self.lock:
                self.reserved = {f for f in self.reserved if f.rpartition(".")[0] != stem.lower()}

    def _finish_bad(self, job: Job, err: Exception, temp: Path, stem: str | None = None):
        self._release(stem)
        shutil.rmtree(temp, ignore_errors=True)
        self._drop_temp_root(temp)
        job.detail, job.progress, job.bytes_per_s, job.encode_x = "", 0.0, 0.0, 0.0
        if job.cancel.is_set() or isinstance(err, (Canceled, DownloadCancelled)):
            job.state = CANCELED
        else:
            job.error = explain(err)
            job.state = FAILED

    def _drop_temp_root(self, temp: Path):
        with self.lock:
            try:
                temp.parent.rmdir()      # only succeeds once the last job is done
            except OSError:
                pass
