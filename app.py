"""Tapedeck: paste YouTube links, get MP3 or MP4 files."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from pathlib import Path

from PySide6.QtCore import QAbstractListModel, QModelIndex, QRectF, QSettings, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QButtonGroup, QFileDialog, QHBoxLayout, QLabel, QListView,
    QMainWindow, QMessageBox, QPlainTextEdit, QStyle, QStyledItemDelegate, QSystemTrayIcon,
    QVBoxLayout, QWidget)

import engine as eng
import theme as th
import updater as up
from engine import Engine, Hardware, Options, clean_links, clock, is_youtube_link
from speech import Speech, find_existing_models
from speech_dialog import SpeechDialog
from updater import VERSION, Updater
from theme import Deck, Key, KeyCombo, Meter, Stepper, legend

ICON = Path(__file__).parent / "assets" / "tapedeck.ico"


LANGUAGES = [("Detect language", "auto"), ("English", "en"), ("Spanish", "es"), ("French", "fr"),
             ("German", "de"), ("Italian", "it"), ("Portuguese", "pt"), ("Russian", "ru"),
             ("Ukrainian", "uk"), ("Polish", "pl"), ("Japanese", "ja"), ("Korean", "ko"),
             ("Chinese", "zh"), ("Arabic", "ar"), ("Hindi", "hi")]
MEDIA = "Audio and video (*.mp3 *.mp4 *.m4a *.wav *.flac *.ogg *.opus *.webm *.mkv *.mov *.avi *.wma *.aac)"


class QueueModel(QAbstractListModel):
    def __init__(self, engine: Engine):
        super().__init__()
        self.engine, self.rows = engine, []

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or index.row() >= len(self.rows):
            return None
        job = self.rows[index.row()]
        if role == Qt.UserRole:
            return job
        if role in (Qt.DisplayRole, Qt.AccessibleTextRole):
            return f"{job.title}, {job.state}"
        if role == Qt.ToolTipRole:
            return job.error or job.path or job.url
        return None

    def sync(self):
        with self.engine.lock:
            latest = list(self.engine.jobs)
        old = len(self.rows)
        if latest[:old] == self.rows and len(latest) > old:
            self.beginInsertRows(QModelIndex(), old, len(latest) - 1)
            self.rows = latest
            self.endInsertRows()
        elif latest != self.rows:
            self.beginResetModel()
            self.rows = latest
            self.endResetModel()


class QueueDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(200, 58)

    def paint(self, p: QPainter, option, index):
        job = index.data(Qt.UserRole)
        if job is None:
            return
        r = option.rect
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        if option.state & QStyle.State_Selected:
            p.fillRect(r, QColor(th.SCREEN_PICK))
        p.fillRect(r.left(), r.bottom(), r.width(), 1, QColor(th.SCREEN_LINE))

        box = r.adjusted(14, 8, -14, -7)
        left, status_w = box.left() + 48, 210
        p.setFont(th.mono(13, bold=True))
        p.setPen(QColor(th.AMBER_DIM))
        p.drawText(QRectF(box.left(), box.top(), 44, 21), Qt.AlignVCenter, job.opts.fmt.upper())

        p.setFont(th.mono(15))
        p.setPen(QColor(th.AMBER))
        title = QRectF(left, box.top(), box.right() - left - status_w - 12, 21)
        p.drawText(title, Qt.AlignVCenter,
                   p.fontMetrics().elidedText(job.title, Qt.ElideRight, int(title.width())))

        busy = job.state in (eng.DOWNLOADING, eng.CONVERTING, eng.TRANSCRIBING)
        color = {eng.DONE: th.GREEN, eng.FAILED: th.RED, eng.DOWNLOADING: th.AMBER,
                 eng.CONVERTING: th.AMBER, eng.TRANSCRIBING: th.AMBER}.get(job.state, th.AMBER_DIM)
        status = f"{job.state} {job.progress:.0%}" if busy and job.progress else job.state
        p.setFont(th.mono(13, bold=True))
        p.setPen(QColor(color))
        p.drawText(QRectF(box.right() - status_w, box.top(), status_w, 21),
                   Qt.AlignVCenter | Qt.AlignRight, status)

        line = QRectF(left, box.top() + 23, box.right() - left, 19)
        p.setFont(th.mono(13))
        metrics = p.fontMetrics()
        if job.state == eng.FAILED:
            p.drawText(line, Qt.AlignVCenter,
                       metrics.elidedText(job.error, Qt.ElideRight, int(line.width())))
        elif job.state == eng.DONE:
            waited = job.total_s - job.download_s - job.convert_s - job.transcribe_s
            times = "   ".join([f"download {clock(job.download_s)}",
                                *([f"wait {clock(waited)}"] if waited >= 0.5 else []),
                                *([f"convert {clock(job.convert_s)}"] if job.convert_s else []),
                                *([f"transcribe {clock(job.transcribe_s)}"] if job.transcribe_s else []),
                                f"total {clock(job.total_s)}"])
            p.setPen(QColor(th.AMBER))
            p.drawText(line, Qt.AlignVCenter | Qt.AlignRight, times)
            stuck = job.detail.startswith("got stuck")
            note = job.detail if stuck else f"{Path(job.path).name}  ({job.detail})"
            p.setPen(QColor(th.RED if stuck else th.AMBER_DIM))
            room = int(line.width() - metrics.horizontalAdvance(times) - 24)
            p.drawText(line, Qt.AlignVCenter,
                       metrics.elidedText(note, Qt.ElideRight if stuck else Qt.ElideMiddle, room))
        else:
            p.setPen(QColor(th.AMBER_DIM))
            detail = metrics.elidedText(job.detail, Qt.ElideRight, int(line.width() * 0.55))
            p.drawText(line, Qt.AlignVCenter | Qt.AlignRight, detail)
            if busy:
                room = line.width() - metrics.horizontalAdvance(detail) - 24
                th.segments(p, QRectF(left, line.center().y() - 4, min(room, line.width() - 300), 8),
                            job.progress, th.AMBER)
        p.restore()


class Window(QMainWindow):
    def __init__(self, settings: QSettings | None = None, live: bool = True):
        """live=False builds the window without touching the GPU, clipboard, tray or network."""
        super().__init__()
        self.settings = settings or QSettings("Tapedeck", "Tapedeck")
        self.hw = Hardware()
        self.engine = Engine(self.hw)
        self.speech = Speech()
        self.engine.find_vad = self.speech.find_vad
        self.found_models: Path | None = None
        self.hw_ready = threading.Event()
        self.hw_shown = False
        self.update_result: str | None = None
        self.updater = Updater()
        self.counted: set[int] = set()       # finished jobs already included in an alert
        self.batch: Counter = Counter()      # results since the queue was last empty
        self.last_title = ""
        self.tray: QSystemTrayIcon | None = None
        self._refresh_title = lambda n: self.setWindowTitle(
            f"({n} ready) Tapedeck {VERSION}" if n else f"Tapedeck {VERSION}")
        self._refresh_title(0)
        self.resize(1160, 860)
        self.setMinimumSize(1160, 720)
        self._build()
        self._load()
        self._refresh_options()
        self.links.setFocus()

        if not live:
            return
        threading.Thread(target=self._detect, daemon=True).start()
        QApplication.clipboard().dataChanged.connect(self._clipboard_changed)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(QIcon(str(ICON)), self)
            self.tray.setToolTip("Tapedeck")
            self.tray.activated.connect(lambda _: self._bring_up())
            self.tray.messageClicked.connect(self._bring_up)
            self.tray.show()
        self.updater.check(manual=False)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(120)

    # ---- layout

    def _build(self):
        root = QWidget()
        self.setCentralWidget(root)
        page = QVBoxLayout(root)
        page.setContentsMargins(22, 18, 22, 14)
        page.setSpacing(14)

        # Deck window on the left, link input and meters on the right.
        top = QHBoxLayout()
        top.setSpacing(18)
        self.deck = Deck()
        top.addWidget(self.deck)
        panel = QWidget()
        panel.setFixedHeight(self.deck.height())
        side = QVBoxLayout(panel)
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(8)
        head = QHBoxLayout()
        head.addWidget(legend("YouTube links"))
        head.addStretch()
        self.catch = Key("Catch copied links", latch=True, small=True)
        self.catch.setToolTip("While this is on, any YouTube link you copy is added to the list below.\n"
                              "Everything else you copy is ignored.")
        self.catch.clicked.connect(self._catch_toggled)
        head.addWidget(self.catch)
        side.addLayout(head)
        self.links = QPlainTextEdit()
        self.links.setPlaceholderText("Paste links here, one per line")
        self.links.setAccessibleName("YouTube links")
        self.links.setTabChangesFocus(True)
        self.links.textChanged.connect(self._refresh_options)
        side.addWidget(self.links, 1)
        meters = QHBoxLayout()
        meters.setSpacing(14)
        self.m_down = Meter("Download", " MB/s", 100)
        self.m_conv = Meter("Processing", "x speed", 1000)
        meters.addWidget(self.m_down)
        meters.addWidget(self.m_conv)
        side.addLayout(meters)
        top.addWidget(panel, 1)
        page.addLayout(top)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.mp3, self.mp4 = Key("MP3", latch=True), Key("MP4", latch=True)
        self.text = Key("Text only", latch=True)
        self.text.setToolTip("Just the transcript, without keeping the audio or video.")
        self.group = QButtonGroup(self)
        for b in (self.mp3, self.mp4, self.text):
            self.group.addButton(b)
            row.addWidget(b)
        self.mp3.setChecked(True)
        self.group.buttonClicked.connect(self._refresh_options)
        row.addSpacing(6)
        self.mp3_quality = KeyCombo([("Best (V0)", "v0"), ("320 kbps", "320"), ("192 kbps", "192"),
                                     ("128 kbps", "128")],
                                    "V0 keeps everything YouTube's audio has. 320 only makes bigger files.")
        self.height_box = KeyCombo([("Best resolution", 0), ("Up to 4K", 2160), ("Up to 1440p", 1440),
                                    ("Up to 1080p", 1080), ("Up to 720p", 720), ("Up to 480p", 480)])
        self.mode = KeyCombo([("H.264, plays everywhere", "h264"), ("HEVC, smaller files", "hevc"),
                              ("Original, no re-encode", "original")],
                             "Original is the fastest and has no quality loss, but 4K files are usually\n"
                             "VP9 or AV1, which some editors and older devices can't open.")
        for w in (self.mp3_quality, self.height_box, self.mode):
            row.addWidget(w)
        row.addSpacing(6)
        self.playlist = Key("Whole playlist", latch=True)
        self.playlist.setToolTip("For a video link that's part of a playlist. "
                                 "Plain playlist and channel links always download in full.")
        row.addWidget(self.playlist)
        row.addStretch()
        self.go = Key("Download", primary=True)
        self.go.clicked.connect(self._start)
        row.addWidget(self.go)
        page.addLayout(row)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.transcript = Key("Add transcript", latch=True)
        self.transcript.setToolTip("Also write down what's said, next to the MP3 or MP4.")
        self.transcript.clicked.connect(self._refresh_options)
        self.whisper_model = KeyCombo([], "Bigger models are more accurate and slower.")
        self.whisper_model.setAccessibleName("Speech model")
        self.language = KeyCombo(LANGUAGES, "Picking the language helps when a video opens with music.")
        self.text_files = KeyCombo([("Timed text + .srt", "txt,srt,stamps"),
                                    ("Plain text + .srt", "txt,srt"),
                                    ("Timed text (.txt)", "txt,stamps"), ("Plain text (.txt)", "txt"),
                                    ("Subtitles (.srt)", "srt")],
                                   "Timed text starts each line with when it was said, like [02:30].")
        for w in (self.transcript, self.whisper_model, self.language, self.text_files):
            row.addWidget(w)
        row.addStretch()
        self.b_files = Key("Transcribe files")
        self.b_files.setToolTip("Transcribe audio or video already on this PC.")
        self.b_files.clicked.connect(self._transcribe_files)
        self.b_speech = Key("Speech models")
        self.b_speech.clicked.connect(self._speech_dialog)
        row.addWidget(self.b_files)
        row.addWidget(self.b_speech)
        page.addLayout(row)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.folder = Key("")
        self.folder.setToolTip("Change where files are saved")
        self.folder.clicked.connect(self._pick_folder)
        row.addWidget(legend("Save to"))
        row.addWidget(self.folder)
        row.addStretch()
        self.downloads = Stepper(1, 12)
        self.downloads.setValue(4)
        self.downloads.setToolTip("Higher is faster for big lists, but YouTube may start blocking you.")
        self.downloads.valueChanged.connect(self.engine.download_pool.resize)
        self.encodes = Stepper(1, 8)
        self.encodes.setToolTip("How many videos to convert at the same time.")
        self.encodes.valueChanged.connect(self.engine.video_pool.resize)
        self.encoder = KeyCombo([("Detecting...", "auto")], "What converts video. GPU is much faster.")
        self.browser = KeyCombo([("None", ""), ("Firefox", "firefox")],
                                "Uses your Firefox YouTube login for age-restricted videos\n"
                                "or when YouTube asks you to prove you're not a bot.")
        for label, w in (("Downloads", self.downloads), ("Encodes", self.encodes),
                         ("Encoder", self.encoder), ("Sign-in", self.browser)):
            row.addSpacing(4)
            row.addWidget(legend(label))
            row.addWidget(w)
        page.addLayout(row)

        self.model = QueueModel(self.engine)
        self.view = QListView()
        self.view.setModel(self.model)
        self.view.setItemDelegate(QueueDelegate(self.view))
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.view.setUniformItemSizes(True)
        self.view.doubleClicked.connect(lambda _: self._open_file())
        page.addWidget(self.view, 1)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.b_open, self.b_folder = Key("Open file"), Key("Open folder")
        self.b_cancel, self.b_retry = Key("Cancel all"), Key("Retry failed")
        self.b_clear, self.b_update = Key("Clear finished"), Key("Update yt-dlp")
        self.b_update.setToolTip("YouTube changes often. If downloads start failing, update this first.")
        self.b_open.clicked.connect(self._open_file)
        self.b_folder.clicked.connect(self._open_folder)
        self.b_cancel.clicked.connect(lambda: [self.engine.cancel(j) for j in self._targets(eng.ACTIVE)])
        self.b_retry.clicked.connect(
            lambda: [self.engine.retry(j) for j in self._targets({eng.FAILED, eng.CANCELED})])
        self.b_clear.clicked.connect(self.engine.clear_finished)
        self.b_update.clicked.connect(self._update)
        self.alerts = Key("Alert when done", latch=True)
        self.alerts.setToolTip("Show a Windows notification when everything in the list has finished.")
        self.b_app = Key("Check for updates")
        self.b_app.setToolTip("Look for a newer version of Tapedeck.")
        self.b_app.clicked.connect(self._app_update)
        for b in (self.b_open, self.b_folder, self.b_cancel, self.b_retry, self.b_clear):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(self.alerts)
        row.addWidget(self.b_app)
        row.addWidget(self.b_update)
        page.addLayout(row)
        self.status = QLabel("Checking your GPU...")
        self.status.setMinimumWidth(1)       # long messages never force the window wider
        page.addWidget(self.status)

    # ---- settings

    def _load(self):
        s = self.settings
        home = Path.home() / "Downloads"
        self._set_folder(s.value("folder", str(home if home.is_dir() else Path.home())))
        {"mp4": self.mp4, "text": self.text}.get(s.value("fmt"), self.mp3).setChecked(True)
        self.transcript.setChecked(s.value("transcript", "") == "yes")
        self.catch.setChecked(s.value("catch", "") == "yes")          # off until asked for
        self.alerts.setChecked(s.value("alerts", "yes") == "yes")
        if saved := s.value("models_dir", ""):
            self.speech.models_dir = Path(saved)
        self._fill_models()
        self.downloads.setValue(int(s.value("downloads", 4)))
        for box, key, default in ((self.mp3_quality, "mp3_quality", "v0"), (self.mode, "mode", "h264"),
                                  (self.browser, "browser", ""), (self.language, "language", "auto"),
                                  (self.text_files, "transcript_files", "txt,srt,stamps")):
            box.setCurrentIndex(max(0, box.findData(s.value(key, default))))
        self.height_box.setCurrentIndex(max(0, self.height_box.findData(int(s.value("height", 1080)))))

    def _save(self):
        s = self.settings
        for key, value in (("folder", self.save_to), ("fmt", self._fmt()),
                           ("downloads", self.downloads.value()),
                           ("mp3_quality", self.mp3_quality.currentData()),
                           ("mode", self.mode.currentData()), ("browser", self.browser.currentData()),
                           ("height", self.height_box.currentData()),
                           ("catch", "yes" if self.catch.isChecked() else ""),
                           ("alerts", "yes" if self.alerts.isChecked() else "no"),
                           ("transcript", "yes" if self.transcript.isChecked() else ""),
                           ("models_dir", str(self.speech.models_dir)),
                           ("whisper_model", self.whisper_model.currentText()),
                           ("language", self.language.currentData()),
                           ("transcript_files", self.text_files.currentData())):
            s.setValue(key, value)
        if self.hw_shown and self.hw.encoders:
            s.setValue("encoder", self.encoder.currentData())

    def _set_folder(self, path: str):
        self.save_to = path
        self.folder.setText(self.fontMetrics().elidedText(path, Qt.ElideMiddle, 210))

    def _pick_folder(self):
        if path := QFileDialog.getExistingDirectory(self, "Save files to", self.save_to):
            self._set_folder(os.path.normpath(path))

    def _fmt(self) -> str:
        return "mp4" if self.mp4.isChecked() else "text" if self.text.isChecked() else "mp3"

    def _refresh_options(self, *_):
        video = self.mp4.isChecked()
        self.mp3_quality.setVisible(self.mp3.isChecked())
        self.transcript.setVisible(not self.text.isChecked())
        for w in (self.whisper_model, self.language, self.text_files):
            w.setVisible(self.text.isChecked() or self.transcript.isChecked())
        self.height_box.setVisible(video)
        self.mode.setVisible(video)
        links = clean_links(self.links.toPlainText())
        self.go.setEnabled(bool(self.hw_shown and self.hw.ffmpeg and self.hw.ffprobe and links
                                and self.updater.state != up.INSTALLING))
        self._refresh_title(len(links))

    # ---- hardware

    def _detect(self):
        if not self.speech.models():
            self.found_models = find_existing_models()
        self.hw.detect()
        self.hw_ready.set()

    def _show_hardware(self):
        self.hw_shown = True
        if self.found_models:
            self.speech.models_dir = self.found_models
            self._fill_models()
        self.encoder.clear()
        if not (self.hw.ffmpeg and self.hw.ffprobe):
            self.encoder.addItem("None", "auto")
            self._base_status = ("FFmpeg wasn't found. Run Tapedeck.bat again, or put ffmpeg.exe and "
                                 "ffprobe.exe in the Tapedeck folder.")
            return
        for enc in self.hw.encoders:
            self.encoder.addItem(enc.label, enc.key)
        saved = self.encoder.findData(self.settings.value("encoder", ""))
        self.encoder.setCurrentIndex(max(0, saved))
        self.encoder.currentIndexChanged.connect(self._encoder_changed)
        self._encoder_changed()
        best = self.hw.encoders[0]
        if best.key == "cpu":
            self._base_status = "No working GPU encoder found, so video will convert on the CPU. Hover for details."
        else:
            self._base_status = f"{best.label} ready. MP3s use up to {eng.THREADS} CPU threads, one per file."
        self.status.setToolTip("\n".join(f"{k}: {v}" for k, v in self.hw.failures.items()))
        self._refresh_options()

    def _encoder_changed(self, *_):
        self.encodes.setValue(self.hw.get(self.encoder.currentData()).parallel)
        self.engine.video_pool.resize(self.encodes.value())

    # ---- actions

    def _fill_models(self):
        """List installed models, keeping the current choice if it's still there."""
        rank = ["large-v3-turbo", "large-v3", "medium", "small", "base"]
        keep = self.whisper_model.currentText() or self.settings.value("whisper_model", "")
        self.whisper_model.clear()
        for path in self.speech.models():
            self.whisper_model.addItem(path.name[5:-4], str(path))
        if not self.whisper_model.count():
            self.whisper_model.addItem("No model installed", "")
        for name in [keep, *rank]:
            if (i := self.whisper_model.findText(name)) >= 0:
                self.whisper_model.setCurrentIndex(i)
                break

    def _speech_dialog(self):
        nvidia = any(e.key == "nvenc" for e in self.hw.encoders) or bool(eng.shutil.which("nvidia-smi"))
        SpeechDialog(self, self.speech, nvidia).exec()

    def _speech_ready(self) -> bool:
        if self.speech.engine and self.whisper_model.currentData():
            return True
        self._speech_dialog()
        self._fill_models()
        return False

    def _folder_ready(self) -> bool:
        try:
            os.makedirs(self.save_to, exist_ok=True)
            return True
        except OSError as e:
            QMessageBox.warning(self, "Tapedeck", f"Can't save to {self.save_to}\n{e}")
            return False

    def _speech_options(self) -> dict:
        model = self.whisper_model.currentData()
        files = self.text_files.currentData().split(",")
        english_only = ".en" in Path(model or "").name
        return dict(whisper=self.speech.engine or "", model=model or "",
                    language="en" if english_only else self.language.currentData(),
                    text_files=tuple(f for f in files if f != "stamps"), stamps="stamps" in files)

    def _transcribe_files(self):
        if not self._speech_ready() or not self._folder_ready():
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "Transcribe files", self.save_to, MEDIA)
        self.engine.add_files([os.path.normpath(p) for p in paths],
                              Options(fmt="text", folder=self.save_to, **self._speech_options()))
        self._save()

    def _start(self):
        links = clean_links(self.links.toPlainText())
        wants_text = self.text.isChecked() or self.transcript.isChecked()
        if (wants_text and not self._speech_ready()) or not self._folder_ready():
            return
        self.engine.add(links, Options(
            fmt=self._fmt(), transcript=wants_text, **self._speech_options(), mp3_quality=self.mp3_quality.currentData(),
            max_height=self.height_box.currentData(), video_mode=self.mode.currentData(),
            folder=self.save_to, playlist=self.playlist.isChecked(),
            encoder=self.encoder.currentData(), browser=self.browser.currentData()))
        self.links.clear()
        self._save()

    # ---- copied links

    def _catch_toggled(self):
        if self.catch.isChecked():
            self._catch_text(QApplication.clipboard().text())

    def _clipboard_changed(self):
        # Ignore our own copies, so cutting a link out of the box doesn't put it straight back.
        if self.catch.isChecked() and not QApplication.clipboard().ownsClipboard():
            self._catch_text(QApplication.clipboard().text())

    def _catch_text(self, text: str):
        """Add copied text to the list, but only if it's nothing except YouTube links."""
        if not text or len(text) > 20_000:
            return
        links = clean_links(text)
        if not links or len(links) < len(set(text.split())) or not all(map(is_youtube_link, links)):
            return
        have = set(clean_links(self.links.toPlainText())) | {j.url for j in self.model.rows}
        if new := [x for x in links if x not in have]:
            self.links.appendPlainText("\n".join(new))

    # ---- alerts

    def _bring_up(self):
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def _alert_when_done(self, active: int):
        """Once the queue has emptied, sum up what finished. Stays quiet if you're already looking."""
        for job in self.model.rows:
            if job.state in (eng.DONE, eng.FAILED) and job.id not in self.counted:
                self.counted.add(job.id)
                self.batch[job.state] += 1
                self.last_title = job.title
        if active or self.engine.expanding or not self.batch:
            return
        done, failed = self.batch[eng.DONE], self.batch[eng.FAILED]
        self.batch.clear()
        if not self.alerts.isChecked() or self.isActiveWindow():
            return
        if done + failed == 1:
            title, text = "Finished" if done else "Failed", self.last_title
        else:
            title = "All done" if not failed else "Finished with problems"
            text = f"{done} ready" + (f", {failed} failed" if failed else "")
        QApplication.alert(self)
        if self.tray:
            self.tray.showMessage(title, text[:200], QIcon(str(ICON)))

    # ---- app updates

    def _busy(self) -> bool:
        return bool(self.engine.expanding or self.speech.busy()
                    or any(j.state in eng.ACTIVE for j in self.engine.jobs))

    def _app_update(self):
        u = self.updater
        if u.state == up.IDLE:
            u.check(manual=True)
        elif u.state == up.AVAILABLE:
            if self._busy():
                QMessageBox.information(self, "Tapedeck", "Let the current jobs finish, or cancel them, "
                                                          "then install the update.")
                return
            box = QMessageBox(QMessageBox.Question, "Update Tapedeck",
                              f"Install Tapedeck {u.version}? You have {VERSION}. "
                              "Tapedeck restarts when it's done.",
                              QMessageBox.Yes | QMessageBox.No, self)
            box.setTextFormat(Qt.PlainText)
            if u.notes:
                box.setInformativeText(u.notes[:700])
                box.findChild(QLabel, "qt_msgbox_informativelabel").setTextFormat(Qt.PlainText)
            if box.exec() == QMessageBox.Yes:
                u.install()
        elif u.state == up.READY:
            self._restart()

    def _restart(self):
        if self._busy():
            return
        self._save()
        self.settings.sync()
        up.restart()
        self.close()

    def _show_update_state(self):
        u = self.updater
        label = {up.CHECKING: "Checking...", up.AVAILABLE: f"Install v{u.version}",
                 up.INSTALLING: u.note, up.READY: "Restart to update"}.get(u.state, "Check for updates")
        working = u.state in (up.CHECKING, up.INSTALLING)
        if (label, working) != (self.b_app.text(), not self.b_app.isEnabled()):
            self.b_app.set_text(label)
            self.b_app.setEnabled(not working)
            self.b_app.accent = u.state in (up.AVAILABLE, up.READY)
            self.b_app.update()
            self._refresh_options()
        if u.message:
            text, u.message = u.message, ""
            QMessageBox.information(self, "Tapedeck", text)
        elif u.state == up.READY and not self._busy():
            self._restart()

    def _selected(self) -> list:
        return [i.data(Qt.UserRole) for i in self.view.selectionModel().selectedIndexes()]

    def _targets(self, states) -> list:
        """Selected jobs in these states, or every such job if nothing is selected."""
        return [j for j in (self._selected() or self.model.rows) if j.state in states]

    def _open_file(self):
        for job in self._selected()[:1]:
            if job.path and os.path.exists(job.path):
                QDesktopServices.openUrl(QUrl.fromLocalFile(job.path))

    def _open_folder(self):
        job = next(iter(self._selected()), None)
        if job and os.path.exists(job.path) and eng.WINDOWS:
            subprocess.Popen(f'explorer /select,"{os.path.normpath(job.path)}"')
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.save_to))

    def _update(self):
        self.b_update.setEnabled(False)
        self.b_update.setText("Updating...")

        def run():
            python = sys.executable.replace("pythonw.exe", "python.exe")
            try:
                r = subprocess.run([python, "-m", "pip", "install", "-U", "yt-dlp[default,deno]"],
                                   capture_output=True, text=True, errors="replace", **eng.SPAWN)
                ok, out = r.returncode == 0, r.stdout + r.stderr
            except OSError as e:
                ok, out = False, str(e)
            if not ok:
                self.update_result = "Update failed.\n\n" + out.strip()[-600:]
            elif "Successfully installed" in out:
                self.update_result = "Updated. Close and reopen Tapedeck to use the new version."
            else:
                self.update_result = "You already have the latest version."
        threading.Thread(target=run, daemon=True).start()

    # ---- refresh

    def _tick(self):
        if not self.hw_shown and self.hw_ready.is_set():
            self._show_hardware()
        if self.speech.changed.is_set():
            self.speech.changed.clear()
            self._fill_models()
        free = self.updater.state != up.INSTALLING
        self.b_files.setEnabled(bool(self.hw_shown and self.hw.ffmpeg and free))
        self.b_speech.setEnabled(self.hw_shown and free)
        self.b_update.setEnabled(self.b_update.text() == "Update yt-dlp" and free)
        self.model.sync()
        self.view.viewport().update()
        self._show_activity()
        rows, picked = self.model.rows, self._selected()
        pick = bool(picked)
        active = sum(j.state in eng.ACTIVE for j in rows)
        bad = sum(j.state in (eng.FAILED, eng.CANCELED) for j in rows)
        self.b_open.setEnabled(any(j.path for j in picked[:1]))
        self.b_cancel.setEnabled(bool(self._targets(eng.ACTIVE)))
        self.b_retry.setEnabled(free and bool(self._targets({eng.FAILED, eng.CANCELED})))
        self.b_cancel.setText("Cancel selected" if pick else "Cancel all")
        self.b_retry.setText("Retry selected" if pick else "Retry failed")
        self.b_clear.setEnabled(len(rows) > active)
        if self.hw_shown:
            parts = []
            if self.engine.expanding:
                parts.append("Reading playlist...")
            if rows:
                done = sum(j.state == eng.DONE for j in rows)
                parts.append(f"{active} active, {done} done" + (f", {bad} failed or canceled" if bad else ""))
            self.status.setText("   ".join([*parts, self._base_status]))
        if self.engine.messages:
            QMessageBox.information(self, "Tapedeck", self.engine.messages.popleft())
        if self.update_result:
            text, self.update_result = self.update_result, None
            self.b_update.setText("Update yt-dlp")
            QMessageBox.information(self, "Tapedeck", text)
        self._alert_when_done(active)
        self._show_update_state()

    def _show_activity(self):
        """Drive the cassette and meters from what the queue is really doing."""
        rows = self.model.rows
        live = [j for j in rows if j.state in (eng.TRANSCRIBING, eng.CONVERTING, eng.DOWNLOADING)]
        live.sort(key=lambda j: (eng.TRANSCRIBING, eng.CONVERTING, eng.DOWNLOADING).index(j.state))
        self.m_down.set_value(sum(j.bytes_per_s for j in live) / 1e6)
        self.m_conv.set_value(sum(j.encode_x for j in live))
        if live:
            job, more = live[0], len(live) - 1
            note = job.state + (f", {more} more running" if more else "")
            self.deck.show_job(job.title, note, job.opts.fmt.upper(), job.progress, True)
        elif done := [j for j in rows if j.state == eng.DONE]:
            self.deck.show_job(done[-1].title, "Done", done[-1].opts.fmt.upper(), 1.0, False)
        else:
            self.deck.show_job("", "Ready", self._fmt().upper(), 0.0, False)

    def closeEvent(self, event):
        if self.updater.state == up.INSTALLING:
            QMessageBox.information(self, "Tapedeck", "An update is being installed. Tapedeck will restart "
                                                      "by itself in a moment.")
            event.ignore()
            return
        if any(j.state in eng.ACTIVE for j in self.engine.jobs):
            answer = QMessageBox.question(self, "Tapedeck", "Jobs are still running. Quit and cancel them?")
            if answer != QMessageBox.Yes:
                event.ignore()
                return
        self.timer.stop()
        self._save()
        if self.tray:
            self.tray.hide()
        self.speech.stop_all()
        self.engine.shutdown()
        event.accept()


def selftest() -> int:
    """Build the whole window without showing it. The updater runs this on a new version first."""
    app = QApplication(sys.argv)
    th.apply(app)
    with tempfile.TemporaryDirectory() as folder:
        window = Window(QSettings(os.path.join(folder, "test.ini"), QSettings.IniFormat), live=False)
        window._show_activity()
        window.grab()
        del window
    print("selftest ok", VERSION, flush=True)
    return 0


def main():
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if sys.stderr is None:       # started by pythonw: there's no console, so log errors to a file
        sys.stdout = sys.stderr = open(Path(__file__).with_name("tapedeck.log"), "w",
                                       encoding="utf-8", buffering=1)
    if eng.WINDOWS:              # taskbar shows Tapedeck's icon instead of Python's
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Tapedeck.App")
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(str(ICON)))
    th.apply(app)
    window = Window()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
