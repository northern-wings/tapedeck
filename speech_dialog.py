"""The Speech models window: install the engine, and install or remove models."""
from __future__ import annotations

import os

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox,
                               QScrollArea, QVBoxLayout, QWidget)

import theme as th
from speech import CATALOG, Model, Speech, size_text
from theme import Key, legend


class Bar(QWidget):
    def __init__(self):
        super().__init__()
        self.level = 0.0
        self.setFixedHeight(10)

    def paintEvent(self, e):
        th.segments(QPainter(self), QRectF(self.rect()), self.level, th.AMBER)


class Row(QFrame):
    """One installable thing: name, description, status, progress and a key."""

    def __init__(self, title: str, about: str, act):
        super().__init__()
        self.setStyleSheet(f"Row {{ background: {th.SCREEN}; border: 0; border-bottom: 1px solid "
                           f"{th.SCREEN_LINE}; }} Row QLabel {{ color: {th.AMBER_DIM}; }}")
        box = QHBoxLayout(self)
        box.setContentsMargins(14, 8, 12, 8)
        text = QVBoxLayout()
        text.setSpacing(3)
        name = QLabel(title)
        name.setFont(th.mono(15, bold=True))
        name.setStyleSheet(f"color: {th.AMBER};")
        self.about, self.line = about, QLabel(about)
        self.line.setFont(th.mono(13))
        self.line.setWordWrap(True)
        self.bar = Bar()
        for w in (name, self.line, self.bar):
            text.addWidget(w)
        box.addLayout(text, 1)
        self.key = Key("Install")
        self.key.clicked.connect(act)
        box.addWidget(self.key)

    def show_state(self, task, installed: bool, label: str):
        running = bool(task and not task.finished)
        error = task.error if task else ""
        self.bar.setVisible(running)
        if running:
            self.bar.level = task.progress
            self.bar.update()
            self.line.setText(task.note)
        else:
            self.line.setText(error or (task.result if task else "") or self.about)
        self.line.setStyleSheet(f"color: {th.RED if error and not running else th.AMBER_DIM};")
        self.key.set_text("Stop" if running else label)


class SpeechDialog(QDialog):
    def __init__(self, parent, speech: Speech, nvidia: bool):
        super().__init__(parent)
        self.speech, self.nvidia = speech, nvidia
        self.setWindowTitle("Speech models")
        self.resize(760, 640)
        page = QVBoxLayout(self)
        page.setContentsMargins(20, 16, 20, 16)
        page.setSpacing(10)

        page.addWidget(legend("Engine"))
        size = "about 740 MB, uses your NVIDIA GPU" if nvidia else "about 10 MB, runs on the CPU"
        self.engine_row = Row("whisper.cpp", f"From the project's GitHub releases, {size}", self._engine)
        page.addWidget(self.engine_row)

        bar = QHBoxLayout()
        bar.addWidget(legend("Models"))
        bar.addStretch()
        self.folder = Key("")
        self.folder.setToolTip("Change the models folder. New models are saved here.")
        self.folder.clicked.connect(self._pick)
        bar.addWidget(self.folder)
        page.addLayout(bar)

        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setStyleSheet(f"QScrollArea, QScrollArea > QWidget > QWidget {{ background: {th.SCREEN}; "
                                f"border: 0; }}")
        page.addWidget(self.area, 1)
        close = Key("Close")
        close.clicked.connect(self.accept)
        page.addWidget(close, 0, Qt.AlignRight)

        self._rebuild()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(150)

    def _rebuild(self):
        path = str(self.speech.models_dir)
        self.folder.set_text(self.folder.fontMetrics().elidedText(path, Qt.ElideMiddle, 420))
        known = {m.file for m in CATALOG}
        extra = [Model(p.name[5:-4], round(p.stat().st_size / 1048576), "Already in your folder")
                 for p in self.speech.models() if p.name not in known]
        body = QWidget()
        col = QVBoxLayout(body)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        self.rows = []
        for model in [*CATALOG, *extra]:
            row = Row(model.name, f"{size_text(model.mb)}. {model.about}",
                      lambda _=False, m=model: self._model(m))
            col.addWidget(row)
            self.rows.append((model, row))
        col.addStretch()
        self.area.setWidget(body)
        self._tick()

    def _tick(self):
        s = self.speech
        self.engine_row.show_state(s.tasks.get("engine"), bool(s.engine),
                                   "Check for update" if s.engine else "Install")
        have = {p.name for p in s.models()}
        self.folder.setEnabled(not s.busy())
        for model, row in self.rows:
            row.show_state(s.tasks.get(model.name), model.file in have,
                           "Remove" if model.file in have else "Install")

    def _running(self, key: str) -> bool:
        task = self.speech.tasks.get(key)
        return bool(task and not task.finished)

    def _engine(self):
        if self._running("engine"):
            self.speech.stop("engine")
        else:
            self.speech.install_engine(self.nvidia)

    def _model(self, model: Model):
        path = self.speech.models_dir / model.file
        if self._running(model.name):
            self.speech.stop(model.name)
        elif not path.exists():
            self.speech.install_model(model)
        elif QMessageBox.question(self, "Remove model",
                                  f"Permanently delete this file?\n{path}") == QMessageBox.Yes:
            try:
                path.unlink()
            except OSError as e:
                QMessageBox.warning(self, "Remove model", f"Couldn't delete it: {e.strerror}")
            self.speech.changed.set()

    def _pick(self):
        start = str(self.speech.models_dir)
        if path := QFileDialog.getExistingDirectory(self, "Models folder", start):
            self.speech.models_dir = type(self.speech.models_dir)(os.path.normpath(path))
            self.speech.changed.set()
            self._rebuild()
