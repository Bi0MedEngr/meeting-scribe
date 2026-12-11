#!/usr/bin/env python3
"""Meeting Scribe: one-button meeting recorder for macOS.

Records your microphone ("You") and everything the Mac plays ("Them") as two aligned tracks,
transcribes live on this Mac with whisper.cpp, and summarizes with Claude Code (`claude -p`).
"""
from __future__ import annotations

import io
import json
import math
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import tarfile
import uuid
import wave
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QGuiApplication, QIcon,
                           QKeySequence, QPainter, QPainterPath, QPalette, QPen, QPixmap,
                           QTextCursor)
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QMenu, QMenuBar, QMessageBox, QPlainTextEdit, QProgressDialog,
                               QPushButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter, QSystemTrayIcon, QTabWidget,
                               QTextBrowser, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

APP_NAME = "Meeting Scribe"
VERSION = "1.12.1"
SR = 16000

_HERE = Path(sys.argv[0]).resolve().parent
RESOURCES = _HERE if _HERE.name == "Resources" else Path(f"/Applications/{APP_NAME}.app/Contents/Resources")
SUPPORT = Path.home() / "Library" / "Application Support" / APP_NAME
MODELS = SUPPORT / "models"
CONFIG_PATH = SUPPORT / "config.json"

WHISPER_MODEL = "ggml-large-v3-turbo-q5_0.bin"
WHISPER_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/" + WHISPER_MODEL
VAD_MODEL = "ggml-silero-v5.1.2.bin"
VAD_URL = "https://huggingface.co/ggml-org/whisper-vad/resolve/main/" + VAD_MODEL

AUDIO_EXTS = (".m4a", ".mp3", ".wav", ".aif", ".aiff", ".caf", ".flac", ".ogg", ".opus", ".webm", ".mp4", ".mov", ".qta")
EXTRA_PATH = [str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin"]
os.environ["PATH"] = os.pathsep.join(EXTRA_PATH + [os.environ.get("PATH", "/usr/bin:/bin")])

YOU_COLOR = "#0072BD"
THEM_COLOR = "#D95319"
NOTE_COLOR = "#77AC30"
FLAG_COLOR = "#A2142F"
PERSON_COLORS = ["#D95319", "#7E2F8E", "#0F8A8A", "#B8860B", "#C2185B", "#5D4037", "#3F51B5", "#558B2F"]

DEFAULTS = {
    "save_dir": str(Path.home() / "Documents" / "Meeting Notes"),
    "mic_uid": "",
    "keep_audio": True,
    "summary_model": "",
    "catchup_model": "sonnet",
    "catchup_minutes": 5,
    "vocabulary": "",
    "always_on_top": False,
    "your_name": "Kris",
    "start_muted": False,
    "open_at_login": True,
    "inperson_mic_uid": "auto",
    "mode": "online",
    "desk_recorder_url": "http://claude-ring.local:8080",   # the round ring-meter board's mic recorder
    "desk_notify": True,
}
LOGIN_PLIST = Path.home() / "Library" / "LaunchAgents" / "com.krishoffman.meetingscribe.plist"
IN_BUNDLE = _HERE.name == "Resources"


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text()))
        for k in ("engine", "ollama_model"):   # left over from the Ollama option (removed in 1.5)
            cfg.pop(k, None)
    except Exception:
        pass
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))


def helper_path(name: str = "meeting-capture") -> str | None:
    dev = Path(__file__).resolve().parent / "build" / name
    for p in ((RESOURCES / name,) if IN_BUNDLE else (dev, RESOURCES / name)):
        if p.exists():
            return str(p)
    return None


def fmt_clock(sec: float) -> str:
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", s).strip()
    return re.sub(r"\s+", " ", s)[:80]


# ---------------------------------------------------------------- icons (flat single-weight line)

def line_icon(name: str, color: QColor | str | None = None, size: int = 18) -> QIcon:
    dpr = 2
    pm = QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    c = QColor(color) if color else QApplication.palette().color(QPalette.WindowText)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    pen = QPen(c, 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    s = float(size)
    if name == "record":
        p.setBrush(c)
        p.drawEllipse(QPointF(s / 2, s / 2), s * 0.30, s * 0.30)
    elif name == "stop":
        p.setBrush(c)
        p.drawRoundedRect(QRectF(s * 0.24, s * 0.24, s * 0.52, s * 0.52), 2, 2)
    elif name == "flag":
        p.drawLine(QPointF(s * 0.28, s * 0.15), QPointF(s * 0.28, s * 0.88))
        path = QPainterPath(QPointF(s * 0.28, s * 0.18))
        path.lineTo(s * 0.78, s * 0.30)
        path.lineTo(s * 0.28, s * 0.52)
        p.drawPath(path)
    elif name == "catchup":   # counter-clockwise arrow around a clock hand
        p.drawArc(QRectF(s * 0.16, s * 0.16, s * 0.68, s * 0.68), 100 * 16, 290 * 16)
        p.drawLine(QPointF(s * 0.18, s * 0.22), QPointF(s * 0.20, s * 0.40))
        p.drawLine(QPointF(s * 0.20, s * 0.40), QPointF(s * 0.37, s * 0.36))
        p.drawLine(QPointF(s * 0.5, s * 0.33), QPointF(s * 0.5, s * 0.52))
        p.drawLine(QPointF(s * 0.5, s * 0.52), QPointF(s * 0.63, s * 0.60))
    elif name == "folder":
        path = QPainterPath(QPointF(s * 0.12, s * 0.28))
        path.lineTo(s * 0.40, s * 0.28)
        path.lineTo(s * 0.48, s * 0.36)
        path.lineTo(s * 0.88, s * 0.36)
        path.lineTo(s * 0.88, s * 0.78)
        path.lineTo(s * 0.12, s * 0.78)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "copy":
        p.drawRoundedRect(QRectF(s * 0.32, s * 0.30, s * 0.50, s * 0.56), 2, 2)
        p.drawPolyline([QPointF(s * 0.18, s * 0.66), QPointF(s * 0.18, s * 0.14), QPointF(s * 0.62, s * 0.14)])
    elif name == "redo":
        p.drawArc(QRectF(s * 0.18, s * 0.18, s * 0.64, s * 0.64), 60 * 16, 290 * 16)
        p.drawLine(QPointF(s * 0.70, s * 0.12), QPointF(s * 0.68, s * 0.30))
        p.drawLine(QPointF(s * 0.68, s * 0.30), QPointF(s * 0.50, s * 0.26))
    elif name == "gear":
        p.drawEllipse(QPointF(s / 2, s / 2), s * 0.13, s * 0.13)
        for i in range(8):
            a = i * math.pi / 4
            p.drawLine(QPointF(s / 2 + math.cos(a) * s * 0.26, s / 2 + math.sin(a) * s * 0.26),
                       QPointF(s / 2 + math.cos(a) * s * 0.38, s / 2 + math.sin(a) * s * 0.38))
        p.drawEllipse(QPointF(s / 2, s / 2), s * 0.26, s * 0.26)
    elif name == "pin":
        p.drawLine(QPointF(s * 0.5, s * 0.62), QPointF(s * 0.5, s * 0.90))
        p.drawLine(QPointF(s * 0.26, s * 0.62), QPointF(s * 0.74, s * 0.62))
        path = QPainterPath(QPointF(s * 0.36, s * 0.12))
        path.lineTo(s * 0.64, s * 0.12)
        path.lineTo(s * 0.60, s * 0.40)
        path.lineTo(s * 0.70, s * 0.62)
        path.lineTo(s * 0.30, s * 0.62)
        path.lineTo(s * 0.40, s * 0.40)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "close":
        p.drawLine(QPointF(s * 0.28, s * 0.28), QPointF(s * 0.72, s * 0.72))
        p.drawLine(QPointF(s * 0.72, s * 0.28), QPointF(s * 0.28, s * 0.72))
    elif name in ("mic", "micoff"):
        p.drawRoundedRect(QRectF(s * 0.38, s * 0.10, s * 0.24, s * 0.46), s * 0.12, s * 0.12)
        p.drawArc(QRectF(s * 0.26, s * 0.30, s * 0.48, s * 0.40), 180 * 16, 180 * 16)
        p.drawLine(QPointF(s * 0.5, s * 0.70), QPointF(s * 0.5, s * 0.86))
        p.drawLine(QPointF(s * 0.36, s * 0.86), QPointF(s * 0.64, s * 0.86))
        if name == "micoff":
            p.drawLine(QPointF(s * 0.18, s * 0.12), QPointF(s * 0.82, s * 0.88))
    elif name == "people":
        p.drawEllipse(QPointF(s * 0.38, s * 0.34), s * 0.13, s * 0.13)
        p.drawArc(QRectF(s * 0.14, s * 0.52, s * 0.48, s * 0.44), 0, 180 * 16)
        p.drawEllipse(QPointF(s * 0.68, s * 0.30), s * 0.10, s * 0.10)
        p.drawArc(QRectF(s * 0.54, s * 0.46, s * 0.34, s * 0.36), 0, 150 * 16)
    elif name == "play":
        path = QPainterPath(QPointF(s * 0.32, s * 0.20))
        path.lineTo(s * 0.80, s * 0.50)
        path.lineTo(s * 0.32, s * 0.80)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "wave":
        heights = [0.18, 0.40, 0.62, 0.34, 0.50, 0.22]
        for i, h in enumerate(heights):
            x = s * (0.18 + i * 0.128)
            p.drawLine(QPointF(x, s * (0.5 - h / 2)), QPointF(x, s * (0.5 + h / 2)))
    elif name == "import":   # arrow dropping into a tray
        p.drawLine(QPointF(s * 0.5, s * 0.12), QPointF(s * 0.5, s * 0.56))
        p.drawPolyline([QPointF(s * 0.34, s * 0.40), QPointF(s * 0.5, s * 0.58), QPointF(s * 0.66, s * 0.40)])
        p.drawPolyline([QPointF(s * 0.18, s * 0.62), QPointF(s * 0.18, s * 0.85),
                        QPointF(s * 0.82, s * 0.85), QPointF(s * 0.82, s * 0.62)])
    elif name == "mail":   # envelope
        p.drawRoundedRect(QRectF(s * 0.12, s * 0.24, s * 0.76, s * 0.52), 2, 2)
        p.drawPolyline([QPointF(s * 0.14, s * 0.27), QPointF(s * 0.5, s * 0.54), QPointF(s * 0.86, s * 0.27)])
    elif name == "paste":   # clipboard
        p.drawRoundedRect(QRectF(s * 0.20, s * 0.18, s * 0.60, s * 0.70), 2, 2)
        p.drawRoundedRect(QRectF(s * 0.36, s * 0.10, s * 0.28, s * 0.14), 1.5, 1.5)
        for y in (0.44, 0.58, 0.72):
            p.drawLine(QPointF(s * 0.32, s * y), QPointF(s * 0.68, s * y))
    p.end()
    return QIcon(pm)


def tray_icon(recording: bool) -> QIcon:
    size, dpr = 22, 2
    pm = QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(QPen(QColor("black"), 1.8, Qt.SolidLine, Qt.RoundCap))
    heights = [0.20, 0.46, 0.70, 0.38, 0.56, 0.24]
    for i, h in enumerate(heights):
        x = size * (0.14 + i * 0.13)
        p.drawLine(QPointF(x, size * (0.5 - h / 2)), QPointF(x, size * (0.5 + h / 2)))
    if recording:
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#E0302A"))
        p.drawEllipse(QPointF(size * 0.82, size * 0.20), size * 0.16, size * 0.16)
    p.end()
    icon = QIcon(pm)
    icon.setIsMask(not recording)
    return icon


# ---------------------------------------------------------------- whisper.cpp server

class WhisperServer:
    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.port = 0

    @staticmethod
    def binary() -> str | None:
        return shutil.which("whisper-server")

    def start(self, timeout: float = 90) -> None:
        exe = self.binary()
        if not exe:
            raise RuntimeError("whisper-server not found. Install it with:  brew install whisper-cpp")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        cmd = [exe, "-m", str(MODELS / WHISPER_MODEL), "--host", "127.0.0.1", "--port", str(self.port),
               "-l", "en", "-sns", "-t", str(max(4, (os.cpu_count() or 8) // 2)),
               "-ml", "60", "-sow"]   # short segments: each one falls inside a single speaker's turn
        if (MODELS / VAD_MODEL).exists():
            cmd += ["--vad", "-vm", str(MODELS / VAD_MODEL)]
        self.log = open(SUPPORT / "whisper-server.log", "w")
        self.proc = subprocess.Popen(cmd, stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        t_end = time.time() + timeout
        while time.time() < t_end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"whisper-server exited (code {self.proc.returncode}); see {SUPPORT / 'whisper-server.log'}")
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=1).read(64)
                return
            except Exception:
                time.sleep(0.3)
        self.stop()
        raise RuntimeError("whisper-server did not come up within 90 s")

    def transcribe(self, wav_bytes: bytes, prompt: str = "", timeout: float = 120) -> list[dict]:
        boundary = "----scribe" + uuid.uuid4().hex
        fields = {"temperature": "0.0", "temperature_inc": "0.2", "response_format": "verbose_json"}
        if prompt:
            fields["prompt"] = prompt
        body = io.BytesIO()
        for k, v in fields.items():
            body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        body.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"chunk.wav\"\r\n"
                   f"Content-Type: audio/wav\r\n\r\n".encode())
        body.write(wav_bytes)
        body.write(f"\r\n--{boundary}--\r\n".encode())
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/inference", data=body.getvalue(),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        if isinstance(data, dict) and "error" in data:
            raise RuntimeError(str(data["error"]))
        return [{"start": float(s.get("start", 0)), "end": float(s.get("end", 0)), "text": s.get("text", "")}
                for s in data.get("segments", [])]

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


# ---------------------------------------------------------------- live transcriber

HALLUCINATIONS = {"thank you.", "thank you", "thanks for watching!", "thanks for watching.", "you", "bye.",
                  "bye", ".", "thank you very much.", "so", "okay.", "i'm sorry.", "um", "uh"}
NONSPEECH = re.compile(r"^\s*[\[\(\*][^\]\)\*]*[\]\)\*]\s*$")


def wav_bytes(samples: np.ndarray) -> bytes:
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class Transcriber(QThread):
    """Follows mic.raw / system.raw as they grow, cuts chunks at pauses and transcribes them."""
    segment = Signal(dict)
    status = Signal(str)
    lag = Signal(float)
    failed = Signal(str)

    FRAME = SR // 10            # 100 ms analysis frames
    MIN_CHUNK = 6.0
    MAX_CHUNK = 22.0

    def __init__(self, session: Path, vocabulary: str, live: bool = True, in_person: bool = False):
        super().__init__()
        self.in_person = in_person
        self.session = session
        self.vocabulary = vocabulary.strip()
        self.live = live
        self._finishing = threading.Event()
        self.server = WhisperServer()
        self.pos = 0
        self.mic_floor = 0.003
        self.prev_text = ""
        self.segments: list[dict] = []

    def finish(self) -> None:
        """Capture has stopped: transcribe whatever is left, then exit."""
        self._finishing.set()

    def _sizes(self) -> tuple[int, int]:
        def n(name):
            try:
                return (self.session / name).stat().st_size // 2
            except OSError:
                return 0
        return n("mic.raw"), n("system.raw")

    def _read(self, name: str, start: int, end: int) -> np.ndarray:
        out = np.zeros(end - start, dtype=np.float32)
        try:
            with open(self.session / name, "rb") as f:
                f.seek(start * 2)
                a = np.frombuffer(f.read((end - start) * 2), dtype="<i2")
            out[: len(a)] = a.astype(np.float32) / 32768.0
        except OSError:
            pass
        return out

    def _frames(self, x: np.ndarray) -> np.ndarray:
        n = len(x) // self.FRAME
        if n == 0:
            return np.zeros(0, dtype=np.float32)
        return np.sqrt(np.mean(x[: n * self.FRAME].reshape(n, self.FRAME) ** 2, axis=1) + 1e-12)

    def _quiet(self, mic_f: np.ndarray, sys_f: np.ndarray) -> np.ndarray:
        return (sys_f < 0.004) & (mic_f < max(0.006, self.mic_floor * 2.5))

    def run(self) -> None:
        try:
            self.status.emit("Loading speech model…")
            self.server.start()
            self.status.emit("Transcribing live")
            self._loop()
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))
        finally:
            self.server.stop()

    def _available(self) -> int:
        m, s = self._sizes()
        hi, lo = max(m, s), min(m, s)
        # one stream missing or stalled (mic unplugged, no mic permission): don't wait on it
        return hi if (hi - lo) > 3 * SR or lo == 0 else lo

    def _loop(self) -> None:
        while True:
            finishing = self._finishing.is_set() or not self.live
            true_avail = self._available()
            self.lag.emit((true_avail - self.pos) / SR)
            avail = min(true_avail, self.pos + int(self.MAX_CHUNK * SR))
            pending = avail - self.pos
            if pending <= 0 and finishing:
                return
            if pending < self.MIN_CHUNK * SR and not (finishing and pending > 0):
                time.sleep(0.4)
                continue
            mic = self._read("mic.raw", self.pos, avail)
            sysa = self._read("system.raw", self.pos, avail)
            mic_f, sys_f = self._frames(mic), self._frames(sysa)
            if len(mic_f):
                self.mic_floor = 0.9 * self.mic_floor + 0.1 * float(np.percentile(mic_f, 10))
            quiet = self._quiet(mic_f, sys_f)
            cut = None
            nf = len(quiet)
            if pending >= self.MAX_CHUNK * SR:
                lo = int(8 * 10)
                combo = np.convolve(mic_f + sys_f, np.ones(3) / 3, mode="same")
                idx = lo + int(np.argmin(combo[lo:nf])) if nf > lo else nf
                cut = idx * self.FRAME
            elif nf >= 5 and quiet[-5:].all():
                cut = (nf - 2) * self.FRAME
            elif finishing:
                cut = pending
            if cut is None:
                time.sleep(0.4)
                continue
            cut = max(self.FRAME, min(cut, pending))
            self._transcribe(self.pos, mic[:cut], sysa[:cut], mic_f[: cut // self.FRAME],
                             sys_f[: cut // self.FRAME], quiet[: cut // self.FRAME])
            self.pos += cut

    def _transcribe(self, start: int, mic: np.ndarray, sysa: np.ndarray, mic_f, sys_f, quiet) -> None:
        if len(quiet) == 0 or quiet.all():
            return

        def gain(frames):
            loud = frames[frames > 0.01]
            return 1.0 if len(loud) == 0 else float(min(8.0, max(1.0, 0.08 / np.percentile(loud, 90))))

        mix = mic * gain(mic_f) + sysa * gain(sys_f)
        peak = float(np.max(np.abs(mix))) if len(mix) else 0
        if peak > 0.95:
            mix *= 0.95 / peak
        # a capitalized, punctuated prompt keeps whisper writing in that style (bare word lists can tip it
        # into lowercase without punctuation)
        vocab = f"Names and terms: {self.vocabulary.rstrip('.')}." if self.vocabulary else ""
        prompt = " ".join(x for x in (vocab, self.prev_text[-200:].strip()) if x)
        try:
            segs = self.server.transcribe(wav_bytes(mix), prompt)
        except Exception as e:  # noqa: BLE001
            if self.server.proc:
                try:
                    self.server.proc.wait(3)
                except subprocess.TimeoutExpired:
                    pass
            if self.server.proc is None or self.server.proc.poll() is not None:
                # whisper-server (whisper.cpp) crashes when its VAD finds no speech in a chunk ("offset 0ms is
                # past the end of the audio"). Room audio with a steady background passes our quiet test but
                # not the VAD, so restart the server and move on: the chunk had nothing to transcribe.
                self.status.emit("Restarting the speech model…")
                self.server.stop()
                self.server.start()
                return
            self.status.emit(f"Chunk at {fmt_clock(start / SR)} failed: {e}")
            return
        t0 = start / SR
        for sg in segs:
            text = re.sub(r"\[BLANK_AUDIO\]|\[MUSIC\]|\(.*?music.*?\)", "", sg["text"], flags=re.I).strip()
            if not re.search(r"\w", text) or NONSPEECH.match(text):
                continue
            a = max(0, int(sg["start"] * 10))
            b = max(a + 1, int(math.ceil(sg["end"] * 10)))
            m_lvl = float(np.sqrt(np.mean(mic_f[a:b] ** 2))) if b <= len(mic_f) and a < b else float(np.mean(mic_f))
            s_lvl = float(np.sqrt(np.mean(sys_f[a:b] ** 2))) if b <= len(sys_f) and a < b else float(np.mean(sys_f))
            if text.lower() in HALLUCINATIONS and max(m_lvl, s_lvl) < 0.02:
                continue
            speaker = "Room" if self.in_person else ("You" if m_lvl > 1.5 * s_lvl else "Them")
            seg = {"start": round(t0 + sg["start"], 2), "end": round(t0 + sg["end"], 2),
                   "speaker": speaker, "text": text}
            self.segments.append(seg)
            with open(self.session / "transcript.jsonl", "a") as f:
                f.write(json.dumps(seg) + "\n")
            self.segment.emit(seg)
            self.prev_text = (self.prev_text + " " + text)[-400:]


# ---------------------------------------------------------------- capture helper wrapper

class Capture(QObject):
    level = Signal(float, float)
    event = Signal(dict)
    ended = Signal()

    def __init__(self):
        super().__init__()
        self.proc: subprocess.Popen | None = None

    def start(self, session: Path, mic_uid: str, muted: bool = False, in_person: bool = False) -> None:
        exe = helper_path()
        if not exe:
            raise RuntimeError("meeting-capture helper is missing from the app bundle")
        cmd = [exe, str(session)]
        if mic_uid:
            cmd += ["--mic-uid", mic_uid]
        if muted:
            cmd += ["--start-muted"]
        if in_person:
            cmd += ["--no-system"]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, bufsize=1)
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        assert self.proc and self.proc.stdout
        for line in self.proc.stdout:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if "level" in d:
                self.level.emit(d["level"].get("mic", -100), d["level"].get("system", -100))
            else:
                self.event.emit(d)
        self.ended.emit()

    def send(self, command: str) -> None:
        try:
            if self.proc and self.proc.stdin and self.proc.poll() is None:
                self.proc.stdin.write(command + "\n")
                self.proc.stdin.flush()
        except Exception:
            pass

    def stop(self) -> None:
        if not self.proc:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.write("stop\n")
                self.proc.stdin.flush()
        except Exception:
            pass
        try:
            self.proc.wait(6)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def list_input_devices() -> list[dict]:
    exe = helper_path()
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "--list-devices"], capture_output=True, text=True, timeout=10).stdout
        return json.loads(out.strip().splitlines()[-1]).get("devices", [])
    except Exception:
        return []


# ---------------------------------------------------------------- transcript + Claude

def person_key(p: str) -> int:
    try:
        return int(p.split()[-1])
    except ValueError:
        return 999


def label_of(seg: dict, you: str, names: dict) -> str:
    if seg["speaker"] == "You":
        return you
    p = seg.get("person")
    if p:
        return names.get(p) or p
    return "Room" if seg["speaker"] == "Room" else "Them"


def merged_lines(segments: list[dict], marks: list[dict], you: str, names: dict | None = None) -> list[str]:
    names = names or {}
    items = [("seg", s["start"], s) for s in segments] + [("mark", m["t"], m) for m in marks]
    items.sort(key=lambda x: x[1])
    lines: list[str] = []
    cur = None
    for kind, t, d in items:
        if kind == "mark":
            cur = None
            k = d["kind"]
            if k == "flag":
                lines.append(f"[{fmt_clock(t)}] *** FLAGGED by {you} ***")
            elif k == "note":
                lines.append(f"[{fmt_clock(t)}] NOTE from {you}: {d['text']}")
            elif k == "mute":
                lines.append(f"[{fmt_clock(t)}] ({you}'s mic muted: {you}'s side not recorded)")
            elif k == "unmute":
                lines.append(f"[{fmt_clock(t)}] ({you}'s mic unmuted)")
            continue
        who = label_of(d, you, names)
        if cur and cur["who"] == who and d["start"] - cur["end"] < 4:
            lines[-1] += " " + d["text"]
            cur["end"] = d["end"]
        else:
            lines.append(f"[{fmt_clock(d['start'])}] {who}: {d['text']}")
            cur = {"who": who, "end": d["end"]}
    return lines


SYSTEM_PROMPT = (
    "You turn raw meeting transcripts into notes for one person, {you}, who recorded the meeting. "
    "Write in American English, concise and specific. The transcript was made automatically. Lines "
    "labeled '{you}' come from {you}'s own microphone. Everyone else is labeled one of three ways: a real "
    "name ({you} assigned it, so it is reliable); 'Person N' (automatic grouping by voice: usually right, "
    "but it can merge two similar voices or split one person in two); or 'Them' (everyone else mixed "
    "together, several different people). When the transcript makes clear who a Person N is (someone "
    "addresses them by name and they answer, they introduce themselves), write 'Person 2 (Mike?)'. "
    "Otherwise use the label as given, or 'someone'. In an in-person meeting one microphone records the "
    "whole room: everyone, {you} included, is labeled by name, 'Person N', or 'Room' (speaker unknown). "
    "Never invent names, numbers, dates or commitments. "
    "A line like '({you}'s mic muted)' means {you}'s side was not recorded until it is unmuted. Speech "
    "recognition garbles jargon, part numbers and names: interpret obvious mis-hearings from context, "
    "and mark anything you are unsure of with (?). Output GitHub-flavored Markdown only, no preamble."
)

SUMMARY_PROMPT = """Summarize this meeting.

Use exactly these sections (omit a section only if it would be empty):

## For {you}
Questions asked of {you}, requests made to {you}, and anything {you} committed to. Most important section.

## Decisions

## Action items
A table: | Owner | Action | Due |. Due = only if stated.

## Open questions
Unresolved issues, disagreements, things waiting on someone.

## Discussion
Short bullets grouped under bold topic labels, in meeting order, with the key facts, numbers and reasoning.

## Flagged moments
For every *** FLAGGED *** marker and NOTE from {you}: the timestamp and what was being said around it, and how it relates to {you}'s note.

Meeting title: {title}
Date: {date}
Duration: {duration}

Transcript:
{transcript}
"""

CATCHUP_PROMPT = """{you} lost track of this meeting and needs to catch up in 15 seconds. Below is the last {minutes} minutes of the transcript.

Reply with:
- 3 to 6 short bullets: what is being discussed right now and where it stands
- a line starting "**For {you}:**" if anyone asked {you} something or is waiting on {you} (omit if not)
- a line starting "**Decided:**" for anything just decided (omit if nothing)

Transcript (most recent at the bottom):
{transcript}
"""


def claude_binary() -> str | None:
    return shutil.which("claude")


def run_claude(prompt: str, you: str, model: str = "", timeout: int = 300, system: str | None = None) -> str:
    exe = claude_binary()
    if not exe:
        raise RuntimeError("Claude Code (claude) not found on PATH")
    cmd = [exe, "-p", "--tools", "", "--no-session-persistence", "--output-format", "text",
           "--system-prompt", system or SYSTEM_PROMPT.format(you=you)]
    if model:
        cmd += ["--model", model]
    cwd = SUPPORT / "claude-cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=str(cwd))
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Claude did not answer within {timeout} s")
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError((r.stderr or r.stdout or f"claude exited {r.returncode}").strip()[:600])
    return r.stdout.strip()


class Job(QThread):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, fn, *args):
        super().__init__()
        self.fn, self.args = fn, args

    def run(self) -> None:
        try:
            self.done.emit(self.fn(self.progress.emit, *self.args))
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))


# ---------------------------------------------------------------- session finalize

# ---------------------------------------------------------------- speaker separation (sherpa-onnx, on this Mac)

SEG_MODEL = "sherpa-onnx-pyannote-segmentation-3-0/model.onnx"
SEG_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/"
           "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2")
EMB_MODEL = "wespeaker_en_voxceleb_resnet34_LM.onnx"
EMB_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/" + EMB_MODEL
DIAR_THRESHOLD = 0.5        # automatic: errs toward splitting; two rows given one name merge
DIAR_FINE_THRESHOLD = 0.4   # with a head count: over-split first, then merge down (merge_clusters)


def sherpa_installed() -> bool:
    try:
        import sherpa_onnx  # noqa: F401
        return True
    except Exception:
        return False


def diarization_unavailable() -> str | None:
    """None when speaker separation can run, else the reason it can't."""
    if not sherpa_installed():
        return "sherpa-onnx is not installed (pip3 install sherpa-onnx)"
    for m in (SEG_MODEL, EMB_MODEL):
        if not (MODELS / m).exists():
            return f"speaker model missing: {MODELS / m}"
    return None


def _diarize_cli(f32_path: str, people: int) -> None:
    """Runs in a child process (so a hang can be killed): prints [[start, end, cluster], ...]."""
    import sherpa_onnx as so
    x = np.fromfile(f32_path, dtype=np.float32)
    threads = max(4, min(8, (os.cpu_count() or 8) - 2))

    def run(threshold: float) -> list:
        cfg = so.OfflineSpeakerDiarizationConfig(
            segmentation=so.OfflineSpeakerSegmentationModelConfig(
                pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(MODELS / SEG_MODEL)),
                num_threads=threads),
            embedding=so.SpeakerEmbeddingExtractorConfig(model=str(MODELS / EMB_MODEL), num_threads=threads),
            clustering=so.FastClusteringConfig(num_clusters=-1, threshold=threshold),
            min_duration_on=0.3, min_duration_off=0.5)
        if not cfg.validate():
            raise SystemExit("invalid speaker-separation configuration")
        return [[round(t.start, 2), round(t.end, 2), int(t.speaker)]
                for t in so.OfflineSpeakerDiarization(cfg).process(x).sort_by_start_time()]

    if people <= 0:
        turns = run(DIAR_THRESHOLD)
    else:
        # sherpa's own fixed-count clustering lumps most of a room into one group, so over-split and merge down
        turns = run(DIAR_FINE_THRESHOLD)
        if len({k for _, _, k in turns}) > people:
            turns = merge_clusters(turns, x, so, threads, people)
    print(json.dumps(turns))


def merge_clusters(turns: list, x: np.ndarray, so, threads: int, n: int) -> list:
    """Merge voice clusters down to n. Each cluster's voice print is averaged over its speech, the meeting-wide
    average is subtracted (in a room every voice print shares the room's sound), and the pair whose merge adds
    the least spread is joined first (Ward's rule), so small fragments join their nearest voice before two real
    voices are lumped together. Nothing is dropped."""
    ext = so.SpeakerEmbeddingExtractor(so.SpeakerEmbeddingExtractorConfig(model=str(MODELS / EMB_MODEL),
                                                                         num_threads=threads))

    def unit(v: np.ndarray) -> np.ndarray:
        return v / (np.linalg.norm(v) or 1.0)

    def emb(a: float, b: float) -> np.ndarray:
        st = ext.create_stream()
        st.accept_waveform(SR, x[int(a * SR):int(b * SR)])
        st.input_finished()
        return unit(np.array(ext.compute(st)))

    talk: dict[int, float] = defaultdict(float)
    for a, b, k in turns:
        talk[k] += b - a
    prints = {}
    for k in talk:
        parts = [(emb(c0, min(b, c0 + 6.0)), min(b, c0 + 6.0) - c0)
                 for a, b, kk in turns if kk == k for c0 in np.arange(a, b, 6.0) if min(b, c0 + 6.0) - c0 >= 0.5]
        if not parts:
            a, b, _ = max((t for t in turns if t[2] == k), key=lambda t: t[1] - t[0])
            parts = [(emb(a, max(b, a + 0.5)), 1.0)]
        prints[k] = unit(sum(v * d for v, d in parts))
    mean = sum(prints[k] * talk[k] for k in prints) / sum(talk.values())
    cen = {k: unit(v - mean) for k, v in prints.items()}
    owner = {k: k for k in cen}
    while len(cen) > n:
        ks = list(cen)
        i, j = min(((i, j) for m, i in enumerate(ks) for j in ks[m + 1:]),
                   key=lambda p: talk[p[0]] * talk[p[1]] / (talk[p[0]] + talk[p[1]]) * (1 - cen[p[0]] @ cen[p[1]]))
        cen[i] = unit(cen[i] * talk[i] + cen[j] * talk[j])
        talk[i] += talk.pop(j)
        cen.pop(j)
        owner = {k: (i if o == j else o) for k, o in owner.items()}
    return [[a, b, owner[k]] for a, b, k in turns]


def number_people(segments: list[dict], turns: list) -> list:
    """Name the clusters that got transcript lines Person 1, 2, … by talk time, most first. Every voice is kept,
    however little it says."""
    talk: dict = defaultdict(float)
    for sg in segments:
        if "person" in sg:
            talk[sg["person"]] += sg["end"] - sg["start"]
    name = {k: f"Person {i}" for i, k in enumerate(sorted(talk, key=lambda k: -talk[k]), start=1)}
    for sg in segments:
        if "person" in sg:
            sg["person"] = name[sg["person"]]
    return [[a, b, name[k]] for a, b, k in turns if k in name]


def voice_samples(segments: list[dict], turns: list, person: str, k: int = 3) -> list[dict]:
    """Up to k lines that are clearly this one voice (well inside one of the person's own turns, not at a
    hand-over), spread through the meeting."""
    mine = [(a, b) for a, b, p in turns if p == person]

    def key(sg):
        d = max(sg["end"] - sg["start"], 1e-3)
        pure = margin = 0.0
        for a, b in mine:
            ov = min(b, sg["end"]) - max(a, sg["start"])
            if ov / d > pure:
                pure, margin = ov / d, max(0.0, min(sg["start"] - a, b - sg["end"]))
        return pure >= 0.9, d >= 1.5, min(margin, 3.0) + min(d, 6.0) / 2

    ranked = sorted((sg for sg in segments if sg.get("person") == person), key=key, reverse=True)
    out: list[dict] = []
    for gap in (60.0, 0.0):
        for sg in ranked:
            if len(out) < k and sg not in out and all(abs(sg["start"] - o["start"]) >= gap for o in out):
                out.append(sg)
    return out


def assign_people(segments: list[dict], turns: list) -> None:
    for sg in segments:
        sg.pop("person", None)
        if sg["speaker"] == "You" or not turns:
            continue
        overlap: dict[str, float] = defaultdict(float)
        for a, b, who in turns:
            if a > sg["end"]:
                break
            ov = min(b, sg["end"]) - max(a, sg["start"])
            if ov > 0:
                overlap[who] += ov
        if overlap:
            sg["person"] = max(overlap, key=overlap.get)
        else:
            a, b, who = min(turns, key=lambda t: max(0.0, t[0] - sg["end"], sg["start"] - t[1]))
            if max(0.0, a - sg["end"], sg["start"] - b) < 1.5:
                sg["person"] = who


def find_audio(session: Path) -> Path | None:
    return next(iter(sorted(session.glob("audio*.m4a"))), None)


def load_track(session: Path, track: str) -> np.ndarray:
    """track = "system" (everyone else on a call) or "mic" (you; the whole room when in person)."""
    raw = session / f"{track}.raw"
    if raw.exists() and raw.stat().st_size > 0:
        return np.fromfile(raw, dtype="<i2").astype(np.float32) / 32768.0
    audio = find_audio(session)
    if audio:
        ch = "c0" if track == "mic" else "c1"
        r = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(audio), "-af", f"pan=mono|c0={ch}",
                            "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, timeout=600)
        if r.returncode == 0:
            return np.frombuffer(r.stdout, dtype=np.float32).copy()
    raise RuntimeError("This meeting's audio was not kept, so voices can't be grouped")


def identify_speakers(progress, session: Path, segments: list[dict], people: int = 0, in_person: bool = False) -> list:
    why = diarization_unavailable()
    if why:
        raise RuntimeError(why)
    progress("Telling voices apart…")
    x = load_track(session, "mic" if in_person else "system")
    if len(x) < SR * 2:
        assign_people(segments, [])
        return []
    tmp = session / ".them.f32"
    x.astype(np.float32).tofile(tmp)
    timeout = max(180, int(len(x) / SR * 0.5))
    try:
        r = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--diarize", str(tmp), str(people)],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"speaker separation took longer than {timeout} s and was stopped")
    finally:
        tmp.unlink(missing_ok=True)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError((r.stderr or "speaker separation failed").strip()[-400:])
    turns = [tuple(t) for t in json.loads(r.stdout.strip().splitlines()[-1])]
    assign_people(segments, turns)
    return number_people(segments, turns)


def people_in(segments: list[dict]) -> list[str]:
    return sorted({sg["person"] for sg in segments if sg.get("person")}, key=person_key)


def person_color(p: str) -> str:
    return PERSON_COLORS[(person_key(p) - 1) % len(PERSON_COLORS)]


# ---------------------------------------------------------------- session files

def write_transcript(session: Path, data: dict, you: str) -> list[str]:
    names = data.get("speakers") or {}
    meta = data["meta"]
    lines = merged_lines(data["segments"], data["marks"], you, names)
    people = people_in(data["segments"])
    listed = ", ".join(f"{p} = {names[p]}" if names.get(p) else p for p in people)
    if meta.get("mode") == "in_person":
        legend = "in person, one microphone for the room" + (f" · voices grouped: {listed}" if people else "")
    elif people:
        legend = f"{you} = microphone · others grouped by voice: {listed}"
    else:
        legend = f"{you} = microphone · Them = meeting audio (everyone else)"
    header = f"# {meta.get('title') or 'Meeting'}\n\n{meta.get('date', '')} · {meta.get('duration', '')} · {legend}\n\n"
    (session / "transcript.md").write_text(header + "\n\n".join(lines) + "\n")
    (session / "transcript.json").write_text(json.dumps(data, indent=1))
    return lines


def finalize_session(progress, session: Path, meta: dict, segments: list[dict], marks: list[dict],
                     cfg: dict, summarize: bool = True) -> dict:
    you = cfg.get("your_name") or "Me"
    data = {"meta": meta, "segments": segments, "marks": marks, "speakers": {}, "people": 0}
    result = {"session": str(session), "summary": None, "summary_error": None, "speaker_error": None}
    in_person = meta.get("mode") == "in_person"
    if any(sg["speaker"] != "You" for sg in segments):
        try:
            data["turns"] = identify_speakers(progress, session, segments, 0, in_person)
        except Exception as e:  # noqa: BLE001
            result["speaker_error"] = str(e)
    lines = write_transcript(session, data, you)
    (session / "transcript.jsonl").unlink(missing_ok=True)

    mic, sysf = session / "mic.raw", session / "system.raw"
    if mic.exists() or sysf.exists():
        if cfg.get("keep_audio", True) and shutil.which("ffmpeg"):
            progress("Saving audio…")
            for f in (mic, sysf):
                if not f.exists():
                    f.write_bytes(b"")
            if in_person:
                cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(SR), "-ac", "1",
                       "-i", str(mic), "-c:a", "aac", "-b:a", "64k", str(session / "audio (room).m4a")]
            else:
                # amerge stops at the shorter input: pad so a missing or stalled track can't truncate the audio
                n = max(mic.stat().st_size, sysf.stat().st_size)
                for f in (mic, sysf):
                    short = n - f.stat().st_size
                    if short > 0:
                        with open(f, "ab") as fh:
                            fh.write(b"\0" * short)
                cmd = ["ffmpeg", "-y", "-loglevel", "error",
                       "-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", str(mic),
                       "-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", str(sysf),
                       "-filter_complex", "[0:a][1:a]amerge=inputs=2[a]", "-map", "[a]",
                       "-c:a", "aac", "-b:a", "64k", str(session / "audio (L=you, R=them).m4a")]
            try:
                ok = subprocess.run(cmd, capture_output=True, text=True, timeout=600).returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
            if ok:
                mic.unlink(missing_ok=True)
                sysf.unlink(missing_ok=True)
        elif not cfg.get("keep_audio", True):
            mic.unlink(missing_ok=True)
            sysf.unlink(missing_ok=True)

    result["data"] = data
    if summarize:
        try:
            result.update(write_summary(progress, session, meta, lines, cfg))
        except Exception as e:  # noqa: BLE001
            result["summary_error"] = str(e)
    return result


def write_summary(progress, session: Path, meta: dict, lines: list[str], cfg: dict) -> dict:
    you = cfg.get("your_name") or "Me"
    if not lines:
        raise RuntimeError("The transcript is empty: nothing to summarize")
    progress("Summarizing with Claude…")
    text = run_claude(SUMMARY_PROMPT.format(you=you, title=meta.get("title") or "(untitled)", date=meta.get("date", ""),
                                            duration=meta.get("duration", ""), transcript="\n".join(lines)),
                      you, cfg.get("summary_model", ""), timeout=600)
    md_path, docx = session / "summary.md", session / "summary.docx"
    # never overwrite a summary.docx Kris has open or has edited since we wrote it
    if docx.exists() and (any(session.glob("~$*.docx")) or not md_path.exists()
                          or docx.stat().st_mtime > md_path.stat().st_mtime + 5):
        docx = session / f"summary (updated {datetime.now():%Y-%m-%d %H%M}).docx"
    md = f"# {meta.get('title') or 'Meeting'}: summary\n\n{meta.get('date', '')} · {meta.get('duration', '')} · summarized by Claude\n\n{text}\n"
    save_md_docx(md_path, docx, md)
    return {"summary": md}


def save_md_docx(md_path: Path, docx: Path, md: str) -> None:
    md_path.write_text(md)
    if shutil.which("pandoc"):
        try:
            subprocess.run(["pandoc", "-f", "gfm", "-o", str(docx), str(md_path)], capture_output=True, timeout=60)
            os.utime(md_path)   # keep summary.md newer than our own docx
        except subprocess.TimeoutExpired:
            pass


# ---------------------------------------------------------------- email threads

EMAIL_SYSTEM = (
    "You summarize email threads for one person, {you}, who may appear in the thread by first name, full "
    "name, 'Last, First' or email address. The thread was copied and pasted from an email client, so it may "
    "run newest-first, repeat earlier messages as quoted text, and include signatures, legal disclaimers, "
    "'external email' banners and reply-header blocks (From/Sent/To/Subject). Read it as a whole, count each "
    "message once, and ignore the boilerplate. Write in American English, concise and specific. Never invent "
    "names, numbers, dates or commitments; keep part numbers, quantities, prices and dates exactly as written. "
    "If a message's sender or date is not shown, say so rather than guessing. Output GitHub-flavored Markdown "
    "only, no preamble."
)

EMAIL_PROMPT = """Summarize this email thread for {you}.

First line, exactly: Subject: <the thread's subject without RE:/FW:, or a 3 to 8 word topic if none is shown>

Then use exactly these sections (omit a section only if it would be empty):

## Bottom line
Two or three sentences: what the thread is about and where it stands now.
{focus}
## For {you}
Questions asked of {you}, requests made to {you}, and anything {you} committed to or is expected to answer. Most important section. If nothing is waiting on {you}, say so in one line.

## Decisions

## Action items
A table: | Owner | Action | Due |. Due = only if stated.

## Open questions
Unresolved issues, disagreements, things still waiting on someone.

## Timeline
Oldest first, one bullet per message: **date · sender**: what they said or asked, with the key numbers.

## Key details
Part numbers, quantities, prices, dates, file names and links mentioned, exactly as written.

Email thread:
{thread}
"""

EMAIL_FOCUS = """
## Your question
{you} asked: "{q}". Answer it directly from the thread, quoting who said what. If the thread doesn't answer it, say so.
"""

_SUBJ_PREFIX = re.compile(r"^\s*((re|fw|fwd|aw|wg|sv)\s*(\[\d+\])?\s*:\s*)+", re.I)


def write_email_summary(progress, thread: str, focus: str, cfg: dict, folder: str | None = None) -> dict:
    you = cfg.get("your_name") or "Me"
    progress("Summarizing the email thread with Claude…")
    text = run_claude(EMAIL_PROMPT.format(you=you, thread=thread,
                                          focus=EMAIL_FOCUS.format(you=you, q=focus) if focus else ""),
                      you, cfg.get("summary_model", ""), timeout=600, system=EMAIL_SYSTEM.format(you=you))
    subject = ""
    lines = text.splitlines()
    for i, ln in enumerate(lines[:3]):
        m = re.match(r"^\W*subject\W*:\s*(.+?)[`*\s]*$", ln, re.I)
        if m:
            subject = m.group(1).strip()
            text = "\n".join(lines[i + 1:]).strip()
            break
    if not subject:
        m = re.search(r"^\s*subject\s*:\s*(.+)$", thread, re.I | re.M)
        subject = m.group(1).strip() if m else ""
    subject = _SUBJ_PREFIX.sub("", subject).strip() or "Email thread"
    now = datetime.now()
    if folder and Path(folder).is_dir():
        out = Path(folder)
    else:
        root = Path(cfg["save_dir"]).expanduser() / "Email Summaries"
        base = f"{now:%Y-%m-%d %H%M} {safe_name(subject) or 'Email thread'}"
        out, n = root / base, 2
        while out.exists():
            out, n = root / f"{base} ({n})", n + 1
        out.mkdir(parents=True)
        (out / "email.txt").write_text(thread.rstrip() + "\n")
    md_path, docx = out / "summary.md", out / "summary.docx"
    # never overwrite a summary.docx Kris has open or has edited since we wrote it
    if docx.exists() and (any(out.glob("~$*.docx")) or not md_path.exists()
                          or docx.stat().st_mtime > md_path.stat().st_mtime + 5):
        docx = out / f"summary (updated {now:%Y-%m-%d %H%M}).docx"
    asked = f" · asked: {focus}" if focus else ""
    md = f"# {subject}: email summary\n\nSummarized {now:%A, %B %-d, %Y %-I:%M %p} by Claude{asked}\n\n{text}\n"
    save_md_docx(md_path, docx, md)
    return {"folder": str(out), "summary": md, "subject": subject}


NAMES_SYSTEM = "You identify meeting participants from transcripts. Reply with JSON only."
NAMES_PROMPT = """{who_line}

For each Person label, give their name only if the transcript makes it clear: someone addresses them by name and that Person answers, they introduce themselves, or someone thanks them by name right after they spoke. Otherwise use null. Reply with JSON only, no code fence, in this shape:
{{"Person 1": {{"name": "Mike", "evidence": "short quote"}}, "Person 2": {{"name": null, "evidence": ""}}}}

Transcript:
{transcript}
"""


def suggest_names(_progress, lines: list[str], you: str, model: str, in_person: bool = False) -> dict:
    who_line = (f"This in-person meeting was recorded by one microphone, so everyone, {you} included, is labeled "
                "Person 1, Person 2, … by automatic voice grouping." if in_person else
                f"People other than {you} in this meeting transcript are labeled Person 1, Person 2, … by "
                "automatic voice grouping.")
    out = run_claude(NAMES_PROMPT.format(who_line=who_line, transcript="\n".join(lines)), you, model, timeout=180,
                     system=NAMES_SYSTEM)
    m = re.search(r"\{.*\}", out, re.S)
    try:
        return json.loads(m.group(0)) if m else {}
    except ValueError:
        return {}


# ---------------------------------------------------------------- UI pieces

class LevelBar(QWidget):
    def __init__(self, label: str, color: str):
        super().__init__()
        self.label, self.color, self.db = label, QColor(color), -100.0
        self.muted = False
        self.setFixedSize(108, 22)

    def set_db(self, db: float) -> None:
        self.db = db
        self.update()

    def set_muted(self, m: bool) -> None:
        self.muted = m
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pal = self.palette()
        p.setPen(pal.color(QPalette.WindowText))
        f = p.font()
        f.setPointSize(11)
        p.setFont(f)
        p.drawText(QRectF(0, 0, 42, 22), Qt.AlignVCenter | Qt.AlignLeft, self.label)
        if self.muted:
            p.setPen(QColor(FLAG_COLOR))
            p.drawText(QRectF(44, 0, 64, 22), Qt.AlignVCenter | Qt.AlignLeft, "muted")
            return
        track = QRectF(44, 8, 60, 6)
        p.setPen(Qt.NoPen)
        p.setBrush(pal.color(QPalette.Mid))
        p.drawRoundedRect(track, 3, 3)
        frac = min(1.0, max(0.0, (self.db + 60) / 60))
        if frac > 0:
            p.setBrush(self.color)
            p.drawRoundedRect(QRectF(track.x(), track.y(), track.width() * frac, track.height()), 3, 3)


class SettingsDialog(QDialog):
    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.cfg = dict(cfg)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        self.name = QLineEdit(cfg["your_name"])
        form.addRow("Your name", self.name)

        row = QHBoxLayout()
        self.save_dir = QLineEdit(cfg["save_dir"])
        b = QPushButton("Choose…")
        b.clicked.connect(self._pick_dir)
        row.addWidget(self.save_dir, 1)
        row.addWidget(b)
        form.addRow("Save meetings to", row)

        self.mic = QComboBox()
        self.mic.addItem("System default input", "")
        devices = [d for d in list_input_devices() if d["uid"] not in ("BlackHole2ch_UID", "MSLoopbackDriverDevice_UID")]
        for d in devices:
            self.mic.addItem(d["name"], d["uid"])
        i = self.mic.findData(cfg["mic_uid"])
        self.mic.setCurrentIndex(max(0, i))
        form.addRow("Microphone", self.mic)

        self.keep = QCheckBox("Keep the audio recording (.m4a) with the transcript")
        self.keep.setChecked(cfg["keep_audio"])
        form.addRow("", self.keep)

        self.start_muted = QCheckBox("Start recordings with my mic muted (listen-only meetings)")
        self.start_muted.setChecked(bool(cfg.get("start_muted")))
        form.addRow("", self.start_muted)

        self.inperson_mic = QComboBox()
        self.inperson_mic.addItem("Automatic (built-in mic if this Mac has one)", "auto")
        self.inperson_mic.addItem("System default input", "")
        for d in devices:
            self.inperson_mic.addItem(d["name"], d["uid"])
        self.inperson_mic.setCurrentIndex(max(0, self.inperson_mic.findData(cfg.get("inperson_mic_uid", "auto"))))
        form.addRow("In-person microphone", self.inperson_mic)

        self.login = QCheckBox("Open at login, in the menu bar")
        self.login.setChecked(bool(cfg.get("open_at_login", True)))
        form.addRow("", self.login)
        keys = QLabel("Shortcuts that work from any app: ⌃⌥⌘R record / stop · ⌃⌥⌘P record in person · "
                      "⌃⌥⌘M mute · ⌃⌥⌘K flag · ⌃⌥⌘J catch me up")
        keys.setWordWrap(True)
        form.addRow("", keys)

        self.sum_model = QComboBox()
        for label, val in (("Your Claude Code default", ""), ("Opus", "opus"), ("Sonnet", "sonnet"), ("Haiku", "haiku")):
            self.sum_model.addItem(label, val)
        self.sum_model.setCurrentIndex(max(0, self.sum_model.findData(cfg["summary_model"])))
        form.addRow("Claude summary model", self.sum_model)

        self.cu_model = QComboBox()
        for label, val in (("Sonnet (balanced)", "sonnet"), ("Haiku (fastest)", "haiku"), ("Opus", "opus"),
                           ("Your Claude Code default", "")):
            self.cu_model.addItem(label, val)
        self.cu_model.setCurrentIndex(max(0, self.cu_model.findData(cfg["catchup_model"])))
        form.addRow("Claude catch-up model", self.cu_model)

        self.cu_min = QSpinBox()
        self.cu_min.setRange(1, 30)
        self.cu_min.setSuffix(" min")
        self.cu_min.setValue(int(cfg["catchup_minutes"]))
        form.addRow("Catch-up covers last", self.cu_min)

        self.vocab = QLineEdit(cfg["vocabulary"])
        self.vocab.setPlaceholderText("Names, acronyms, part numbers: helps the transcriber spell them")
        form.addRow("Vocabulary", self.vocab)

        self.desk_url = QLineEdit(cfg.get("desk_recorder_url", ""))
        self.desk_url.setPlaceholderText("http://claude-ring.local:8080  (leave empty to turn off)")
        form.addRow("Desk recorder", self.desk_url)
        self.desk_notify = QCheckBox("Notify me when the desk recorder hears a conversation")
        self.desk_notify.setChecked(bool(cfg.get("desk_notify", True)))
        form.addRow("", self.desk_notify)

        btns = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        note = QLabel(f"Speech model: {MODELS / WHISPER_MODEL}")
        note.setWordWrap(True)
        note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(note)
        lay.addWidget(btns)
        self.resize(560, self.sizeHint().height())

    def _pick_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Save meetings to", self.save_dir.text())
        if d:
            self.save_dir.setText(d)

    def result_config(self) -> dict:
        c = dict(self.cfg)
        c.update(your_name=self.name.text().strip() or "Me", save_dir=self.save_dir.text().strip(),
                 mic_uid=self.mic.currentData() or "", keep_audio=self.keep.isChecked(),
                 summary_model=self.sum_model.currentData() or "", catchup_model=self.cu_model.currentData() or "",
                 catchup_minutes=self.cu_min.value(), vocabulary=self.vocab.text().strip(),
                 start_muted=self.start_muted.isChecked(), open_at_login=self.login.isChecked(),
                 inperson_mic_uid=self.inperson_mic.currentData(),
                 desk_recorder_url=self.desk_url.text().strip(), desk_notify=self.desk_notify.isChecked())
        return c


class SpeakersDialog(QDialog):
    """Name the automatically grouped voices; regroup with a known head count; play a sample clip."""

    def __init__(self, session: Path, cfg: dict, parent):
        super().__init__(parent)
        self.session, self.cfg, self.win = session, cfg, parent
        self.you = cfg.get("your_name") or "Me"
        self.data = json.loads((session / "transcript.json").read_text())
        self.data.setdefault("speakers", {})
        self.data.setdefault("marks", [])
        self.in_person = self.data.get("meta", {}).get("mode") == "in_person"
        self.changed = False
        self.busy = False
        self.player: subprocess.Popen | None = None
        self.edits: dict[str, QLineEdit] = {}
        self.suggested: dict[str, str] = {}
        self.samples: dict[str, dict] = {}
        self.last_played: str | None = None
        self.setWindowTitle("Speakers")

        v = QVBoxLayout(self)
        who = "Everyone in the room, you included," if self.in_person else f"Everyone other than {self.you}"
        intro = QLabel(f"{who} is grouped by voice automatically. Type a name for anyone "
                       "you recognize, or play a clip if you're not sure. Give two rows the same name if they're the same "
                       "person. Names go into the transcript and summary.")
        intro.setWordWrap(True)
        v.addWidget(intro)
        top = QHBoxLayout()
        top.addWidget(QLabel("People in the room:" if self.in_person else f"People other than {self.you}:"))
        self.count = QComboBox()
        self.count.addItem("Automatic", 0)
        for n in range(1, 13):
            self.count.addItem(str(n), n)
        self.count.setCurrentIndex(max(0, self.count.findData(int(self.data.get("people") or 0))))
        top.addWidget(self.count)
        self.regroup_btn = QPushButton(line_icon("redo"), "Regroup voices")
        self.regroup_btn.setToolTip("Run the voice grouping again, using the number of people chosen at left")
        self.regroup_btn.clicked.connect(self.regroup)
        top.addWidget(self.regroup_btn)
        top.addStretch(1)
        self.accept_btn = QPushButton("Use suggested names")
        self.accept_btn.clicked.connect(self.use_suggestions)
        self.accept_btn.hide()
        top.addWidget(self.accept_btn)
        v.addLayout(top)

        self.grid_host = QWidget()
        self.grid = QGridLayout(self.grid_host)
        self.grid.setHorizontalSpacing(12)
        self.grid.setAlignment(Qt.AlignTop)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.grid_host)
        v.addWidget(scroll, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        v.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Save).setText("Save names")
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        v.addWidget(self.buttons)
        self.resize(780, 480)

        if people_in(self.data["segments"]):
            self.populate()
            self.suggest()
        else:
            QTimer.singleShot(50, self.regroup)

    def set_busy(self, busy: bool, msg: str = ""):
        self.busy = busy
        for w in (self.regroup_btn, self.count, self.buttons, self.grid_host):
            w.setEnabled(not busy)
        if msg:
            self.status.setText(msg)

    def populate(self):
        while self.grid.count():
            w = self.grid.takeAt(0).widget()
            if w:
                w.deleteLater()
        self.edits = {}
        self.samples = {}
        self.last_played = None
        people = people_in(self.data["segments"])
        if not people:
            self.status.setText("No other voices were found in this meeting.")
            return
        for c, h in enumerate(("Voice", "Talk time", "", "Sample", "Name")):
            lbl = QLabel(f"<b>{h}</b>")
            self.grid.addWidget(lbl, 0, c)
        names = self.data.get("speakers") or {}
        for r, person in enumerate(people, start=1):
            segs = [sg for sg in self.data["segments"] if sg.get("person") == person]
            talk = sum(sg["end"] - sg["start"] for sg in segs)
            self.grid.addWidget(QLabel(f'<b style="color:{person_color(person)}">{person}</b>'), r, 0)
            self.grid.addWidget(QLabel(f"{int(talk // 60)}m {int(talk % 60):02d}s"), r, 1)
            play = QToolButton()
            play.setIcon(line_icon("play"))
            play.clicked.connect(lambda _=False, p=person: self.play_next(p))
            self.grid.addWidget(play, r, 2)
            q = QLabel()
            q.setWordWrap(True)
            self.grid.addWidget(q, r, 3)
            self.samples[person] = {"clips": voice_samples(segs, self.data.get("turns") or [], person) or segs[:1],
                                    "i": 0, "label": q, "button": play}
            self._show_sample(person)
            e = QLineEdit(names.get(person, ""))
            e.setPlaceholderText("Name")
            e.setMinimumWidth(170)
            self.grid.addWidget(e, r, 4)
            self.edits[person] = e
        self.grid.setColumnStretch(3, 1)
        other = "" if self.in_person else "other "
        self.status.setText(f"{len(people)} {other}voice{'s' if len(people) != 1 else ''} found. Small groups are often "
                            "someone from a bigger row: give them the same name. If one row mixes two people, set the "
                            "number of people and regroup.")

    def regroup(self):
        people = int(self.count.currentData() or 0)
        mins = max(1, int(self.data["segments"][-1]["end"] // 600) if self.data["segments"] else 1)
        self.set_busy(True, f"Grouping voices… about {mins * 30} s on this Mac.")
        self.accept_btn.hide()
        job = Job(identify_speakers, self.session, self.data["segments"], people, self.in_person)
        job.done.connect(lambda turns, n=people: self._regrouped(n, turns))
        job.failed.connect(lambda e: (self.set_busy(False), self.status.setText(f"Couldn't group voices: {e}")))
        self.win._keep(job)
        job.start()

    def _regrouped(self, people: int, turns: list):
        self.data["people"] = people
        self.data["turns"] = turns
        self.data["speakers"] = {}
        self.changed = True
        self.set_busy(False)
        self.populate()
        self.suggest()

    def suggest(self):
        people = people_in(self.data["segments"])
        if not people:
            return
        lines = merged_lines(self.data["segments"], self.data["marks"], self.you, {})
        base = self.status.text()
        self.status.setText(base + "  Asking Claude who's who…")
        job = Job(suggest_names, lines, self.you, self.cfg.get("catchup_model", ""), self.in_person)
        job.done.connect(lambda d, b=base: self._suggested(d, b))
        job.failed.connect(lambda _e, b=base: self.status.setText(b))
        self.win._keep(job)
        job.start()

    def _suggested(self, d: dict, base: str):
        self.status.setText(base)
        self.suggested = {}
        for person, e in self.edits.items():
            info = d.get(person) or {}
            name = (info.get("name") or "").strip() if isinstance(info, dict) else ""
            if name:
                self.suggested[person] = name
                e.setPlaceholderText(f"Suggested: {name}?")
                e.setToolTip(f"Claude's guess from the transcript: {info.get('evidence', '')}")
        self.accept_btn.setVisible(bool(self.suggested))

    def use_suggestions(self):
        for person, name in self.suggested.items():
            e = self.edits.get(person)
            if e and not e.text().strip():
                e.setText(name)

    def _show_sample(self, person: str):
        s = self.samples[person]
        quote = s["clips"][s["i"]]["text"]
        s["label"].setText("“" + (quote[:80] + "…" if len(quote) > 80 else quote) + "”")
        s["label"].setToolTip(quote)
        n = len(s["clips"])
        s["button"].setToolTip(f"Play this clip ({s['i'] + 1} of {n})" + ("; click again for another" if n > 1 else ""))

    def play_next(self, person: str):
        s = self.samples[person]
        if self.last_played == person:
            s["i"] = (s["i"] + 1) % len(s["clips"])
        self.last_played = person
        self._show_sample(person)
        self.play(s["clips"][s["i"]])

    def play(self, sg: dict):
        self.stop_audio()
        clip = SUPPORT / "clip.wav"
        start, dur = max(0.0, sg["start"] - 0.2), min(8.0, sg["end"] - sg["start"] + 0.4)
        track = "mic" if self.in_person else "system"
        raw = self.session / f"{track}.raw"
        try:
            if raw.exists():
                with open(raw, "rb") as f:
                    f.seek(int(start * SR) * 2)
                    a = np.frombuffer(f.read(int(dur * SR) * 2), dtype="<i2").astype(np.float32) / 32768
                clip.write_bytes(wav_bytes(a))
            else:
                audio = find_audio(self.session)
                if not audio:
                    self.status.setText("The audio for this meeting was not kept.")
                    return
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
                                "-i", str(audio), "-af", f"pan=mono|c0={'c0' if track == 'mic' else 'c1'}", str(clip)],
                               timeout=30, check=True)
            self.player = subprocess.Popen(["afplay", str(clip)])
        except Exception as e:  # noqa: BLE001
            self.status.setText(f"Couldn't play the clip: {e}")

    def stop_audio(self):
        if self.player and self.player.poll() is None:
            self.player.terminate()
        self.player = None

    def save(self):
        names = {p: e.text().strip() for p, e in self.edits.items() if e.text().strip()}
        if names != (self.data.get("speakers") or {}):
            self.changed = True
        self.data["speakers"] = names
        write_transcript(self.session, self.data, self.you)
        self.stop_audio()
        self.accept()

    def reject(self):
        if self.busy:
            return
        self.stop_audio()
        super().reject()


class Downloader(QThread):
    progress = Signal(int, int)
    done = Signal()
    failed = Signal(str)

    def __init__(self, items: list[tuple[str, Path]]):
        super().__init__()
        self.items = items
        self.cancelled = False

    def run(self):
        try:
            for url, dest in self.items:
                dest.parent.mkdir(parents=True, exist_ok=True)
                part = dest.with_suffix(dest.suffix + ".part")
                with urllib.request.urlopen(url, timeout=30) as r, open(part, "wb") as f:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while chunk := r.read(1 << 20):
                        if self.cancelled:
                            raise RuntimeError("cancelled")
                        f.write(chunk)
                        got += len(chunk)
                        self.progress.emit(got >> 20, total >> 20)
                part.rename(dest)
            self.done.emit()
        except Exception as e:  # noqa: BLE001
            self.failed.emit(str(e))


class HotkeyBridge(QObject):
    pressed = Signal(str)


# ---------------------------------------------------------------- main window

# ---------------------------------------------------------------- desk recorder sessions

DESK_GAP_S = 120          # parts closer than this are one meeting, unless the earlier part was ended by a swipe
DESK_CACHE = SUPPORT / "desk"
DESK_DONE = SUPPORT / "desk_transcribed.json"
_DESK_NAME = re.compile(r"(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)(\d\d)")


def desk_start(name: str) -> datetime | None:
    m = _DESK_NAME.match(name)
    return datetime(*map(int, m.groups())) if m else None


def desk_group(parts: list[dict]) -> list[list[dict]]:
    """Groups the board's session files into meetings, newest first. A part joins the previous one
    when it starts within DESK_GAP_S of that part's end and that part wasn't ended by a swipe.
    Files without a clock time (untimed_*) each stand alone."""
    timed = sorted((p for p in parts if desk_start(p["name"])), key=lambda p: p["name"])
    groups: list[list[dict]] = []
    for p in timed:
        if groups:
            prev = groups[-1][-1]
            gap = (desk_start(p["name"]) - desk_start(prev["name"])).total_seconds() - prev["secs"]
            if not prev.get("swiped") and gap <= DESK_GAP_S:
                groups[-1].append(p)
                continue
        groups.append([p])
    groups += [[p] for p in parts if not desk_start(p["name"])]
    return sorted(groups, key=lambda g: g[0]["name"] if desk_start(g[0]["name"]) else "", reverse=True)


DESK_DISMISSED = SUPPORT / "desk_dismissed.json"
DESK_MIN_QUEUE_S = 60     # shorter meetings are listed but not ticked for transcription


def _desk_set(path: Path) -> set[str]:
    try:
        return set(json.loads(path.read_text()))
    except Exception:
        return set()


def desk_done() -> set[str]:
    return _desk_set(DESK_DONE)


def desk_dismissed() -> set[str]:
    return _desk_set(DESK_DISMISSED)


def desk_mark(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(_desk_set(path) | {key})))


def desk_pending(groups: list[list[dict]]) -> list[list[dict]]:
    """Meetings waiting to be transcribed: finished, long enough (or ended by a swipe), not done or dismissed."""
    done, dismissed = desk_done(), desk_dismissed()
    return [g for g in groups if not any(p.get("live") for p in g) and g[0]["name"] not in done | dismissed
            and (sum(p["secs"] for p in g) >= DESK_MIN_QUEUE_S or g[-1].get("swiped"))]


class DeskDialog(QDialog):
    """The desk recorder's sessions grouped into meetings. Only meetings ended by a swipe on the board
    start ticked; Transcribe queues the ticked ones, which run one after another."""

    def __init__(self, mw: "MainWindow"):
        super().__init__(mw)
        self.mw = mw
        self.setWindowTitle("Desk Recordings")
        self.resize(640, 440)
        self.groups: list[list[dict]] = []
        self.ticks: dict[str, bool] = {}     # the user's own tick changes survive refreshes
        self.filling = False
        lay = QVBoxLayout(self)
        self.status = QLabel("Loading…")
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Meeting", "Length", "Parts", "Status"])
        self.tree.setColumnWidth(0, 260)
        self.tree.setColumnWidth(1, 70)
        self.tree.setColumnWidth(2, 50)
        self.tree.itemChanged.connect(self._ticked)
        lay.addWidget(self.tree)
        note = QLabel(f"Ticked meetings are transcribed one after another. Parts less than {DESK_GAP_S // 60} min "
                      "apart count as one meeting. A swipe down on the board ends a meeting, and meetings ended "
                      "that way are ticked for you. The board keeps recordings for 4 days.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        lay.addWidget(note)
        row = QHBoxLayout()
        self.go = QPushButton("Transcribe")
        self.go.setDefault(True)
        self.go.clicked.connect(self.transcribe)
        self.dismiss = QPushButton("Dismiss")
        self.dismiss.setToolTip("Take the ticked meetings off the to-do list without transcribing them")
        self.dismiss.clicked.connect(self.dismiss_ticked)
        self.delete = QPushButton("Delete…")
        self.delete.setToolTip("Delete the ticked meetings' audio from the desk recorder's SD card")
        self.delete.clicked.connect(self.delete_ticked)
        page = QPushButton("Open Recorder Page")
        page.clicked.connect(mw.open_desk_page)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        row.addWidget(self.go)
        row.addWidget(self.dismiss)
        row.addWidget(self.delete)
        row.addStretch(1)
        row.addWidget(page)
        row.addWidget(close)
        lay.addLayout(row)
        self.timer = QTimer(self, interval=10000, timeout=self.refresh)
        self._sync_buttons()

    def showEvent(self, e):
        super().showEvent(e)
        self.refresh()
        self.timer.start()

    def hideEvent(self, e):
        self.timer.stop()
        super().hideEvent(e)

    def refresh(self):
        if self.mw.desk_downloading:   # the board serves one request at a time; a list request would wait and time out
            return
        self.mw.desk_list(self.show_parts)

    def show_parts(self, parts: list[dict] | None, err: str = ""):
        if parts is None:
            if self.groups:   # keep what we have; the board is probably busy sending a recording
                return
            self.status.setText(err)
            return
        self.groups = desk_group(parts)
        self.mw.desk_set_waiting(parts)
        done, dismissed = desk_done(), desk_dismissed()
        pending = {g[0]["name"] for g in desk_pending(self.groups)}
        # a swipe says "that was a meeting": tick those (any length); the rest wait for a tick from the user
        swiped = {g[0]["name"] for g in self.groups if g[-1].get("swiped") and not any(p.get("live") for p in g)
                  and g[0]["name"] not in done | dismissed}
        queued = {q[0]["name"] for q in self.mw.desk_queue}
        self.filling = True
        self.tree.clear()
        for g in self.groups:
            key = g[0]["name"]
            start = desk_start(key)
            live = any(p.get("live") for p in g)
            label = start.strftime("%a %b %-d  %-I:%M %p") if start else key
            if live:
                state = "recording…"
            elif key == self.mw.desk_current:
                state = "transcribing…"
            elif key in queued:
                state = "queued"
            elif key in done:
                state = "transcribed"
            elif key in dismissed:
                state = "dismissed"
            else:
                state = ""
            if not live and g[-1].get("swiped"):
                state = (state + " · " if state else "") + "ended by swipe"
            it = QTreeWidgetItem([label, fmt_clock(sum(p["secs"] for p in g)), str(len(g)), state])
            it.setData(0, Qt.UserRole, key)
            if not live and key not in queued and key != self.mw.desk_current:
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                on = self.ticks.get(key, key in swiped)
                it.setCheckState(0, Qt.Checked if on else Qt.Unchecked)
            for p in g:
                ps = desk_start(p["name"])
                QTreeWidgetItem(it, [ps.strftime("%-I:%M:%S %p") if ps else p["name"], fmt_clock(p["secs"]), "",
                                     "recording" if p.get("live") else ("swiped" if p.get("swiped") else "")])
            self.tree.addTopLevelItem(it)
        self.filling = False
        n = len(pending)
        if self.mw.desk_current or self.mw.desk_queue:
            left = len(self.mw.desk_queue)
            self.status.setText("Transcribing desk meetings" + (f" · {left} more queued" if left else "") + "…")
        else:
            self.status.setText(f"{n} meeting{'s' if n != 1 else ''} waiting to be transcribed." if n
                                else "Nothing waiting: every desk meeting is transcribed or dismissed.")
        self._sync_buttons()

    def _ticked(self, it: QTreeWidgetItem, col: int):
        if self.filling or col != 0 or it.parent():
            return
        self.ticks[it.data(0, Qt.UserRole)] = it.checkState(0) == Qt.Checked
        self._sync_buttons()

    def _ticked_groups(self) -> list[list[dict]]:
        keys = {self.tree.topLevelItem(i).data(0, Qt.UserRole) for i in range(self.tree.topLevelItemCount())
                if self.tree.topLevelItem(i).checkState(0) == Qt.Checked
                and self.tree.topLevelItem(i).flags() & Qt.ItemIsUserCheckable}
        return sorted((g for g in self.groups if g[0]["name"] in keys), key=lambda g: g[0]["name"])  # oldest first

    def _sync_buttons(self):
        n = len(self._ticked_groups())
        self.go.setEnabled(n > 0)
        self.go.setText(f"Transcribe {n}" if n > 1 else "Transcribe")
        self.dismiss.setEnabled(n > 0)
        self.delete.setEnabled(n > 0 and not self.mw.desk_downloading)

    def transcribe(self):
        groups = self._ticked_groups()
        if groups:
            for g in groups:
                self.ticks.pop(g[0]["name"], None)
            self.mw.desk_enqueue(groups)
            self.refresh()

    def delete_ticked(self):
        groups = self._ticked_groups()
        if not groups:
            return
        done = desk_done()
        names = [p["name"] for g in groups for p in g]
        n = len(groups)
        what = f"{n} meeting{'s' if n != 1 else ''} ({fmt_clock(sum(p['secs'] for g in groups for p in g))})"
        untranscribed = sum(g[0]["name"] not in done for g in groups)
        warn = (f"\n\n{untranscribed} of them {'has' if untranscribed == 1 else 'have'} not been transcribed."
                if untranscribed else "")
        if QMessageBox.question(self, APP_NAME, f"Delete {what} from the desk recorder?{warn}\n\n"
                                "Transcripts already in Meeting Notes are kept. This can't be undone.",
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        self.delete.setEnabled(False)
        self.status.setText(f"Deleting {what}…")

        def finished(failed: list[str]):
            for g in groups:
                self.ticks.pop(g[0]["name"], None)
            if failed:
                self.status.setText(f"Couldn't delete {len(failed)} part{'s' if len(failed) != 1 else ''}: "
                                    + "; ".join(failed[:3]))
            self.refresh()
        self.mw.desk_delete(names, finished)

    def dismiss_ticked(self):
        for g in self._ticked_groups():
            desk_mark(DESK_DISMISSED, g[0]["name"])
            self.ticks.pop(g[0]["name"], None)
        self.refresh()


class MainWindow(QMainWindow):
    IDLE, STARTING, RECORDING, FINISHING = range(4)

    def __init__(self, app_icon: QIcon):
        super().__init__()
        self.cfg = load_config()
        self.state = self.IDLE
        self.session: Path | None = None
        self.capture: Capture | None = None
        self.transcriber: Transcriber | None = None
        self.marks: list[dict] = []
        self.t_start = 0.0
        self.jobs: list[QThread] = []
        self.last_result: dict | None = None
        self.quit_after_finish = False
        self.muted = bool(self.cfg.get("start_muted"))
        self.really_quit = False
        self.hide_tip_shown = False
        self.hotkeys: subprocess.Popen | None = None
        self.email_job: QThread | None = None
        self.email_last: dict | None = None

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon)
        self.resize(760, 640)
        self._build_ui()
        self.setAcceptDrops(True)
        QApplication.instance().installEventFilter(self)   # file drops land on child widgets too
        self._build_menus()
        self._build_tray()
        self._desk_init()
        self._start_hotkeys()
        self._sync_login_item()
        self.apply_on_top(self.cfg["always_on_top"])
        self.clock = QTimer(self, interval=500, timeout=self._tick)
        self._set_state(self.IDLE)
        QTimer.singleShot(300, self._check_unfinished)

    # ---- layout
    def _build_ui(self):
        root = QWidget()
        v = QVBoxLayout(root)
        v.setContentsMargins(14, 12, 14, 10)
        v.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.rec_btn = QPushButton("Record")
        self.rec_btn.setIconSize(QSize(18, 18))
        self.rec_btn.setMinimumSize(118, 36)
        f = self.rec_btn.font()
        f.setPointSize(14)
        f.setBold(True)
        self.rec_btn.setFont(f)
        self.rec_btn.clicked.connect(self.toggle_record)
        top.addWidget(self.rec_btn)
        self.mute_btn = QPushButton("Mute mic")
        self.mute_btn.setCheckable(True)
        self.mute_btn.setIconSize(QSize(18, 18))
        self.mute_btn.setMinimumSize(118, 36)
        self.mute_btn.setToolTip("Stop recording your side, e.g. when you're only listening (⌘M). "
                                 "This does not mute you in Teams or Zoom.")
        self.mute_btn.clicked.connect(self.toggle_mute)
        top.addWidget(self.mute_btn)
        self.mode_box = QComboBox()
        self.mode_box.addItem("Online call", "online")
        self.mode_box.addItem("In person", "in_person")
        self.mode_box.setToolTip("Online call: your mic plus the meeting audio playing on this Mac.\n"
                                 "In person: one microphone records the whole room (nothing from the Mac).")
        self.mode_box.setMinimumHeight(30)
        self.mode_box.setCurrentIndex(max(0, self.mode_box.findData(self.cfg.get("mode", "online"))))
        self.mode_box.currentIndexChanged.connect(self._mode_changed)
        top.addWidget(self.mode_box)
        self.clock_lbl = QLabel("00:00")
        cf = QFont("Menlo")
        cf.setPointSize(15)
        self.clock_lbl.setFont(cf)
        self.clock_lbl.setMinimumWidth(70)
        top.addWidget(self.clock_lbl)
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Meeting title (optional)")
        self.title_edit.setMinimumHeight(30)
        top.addStretch(1)
        lv = QVBoxLayout()
        lv.setSpacing(0)
        self.you_bar = LevelBar(self.cfg["your_name"][:6] or "You", YOU_COLOR)
        self.them_bar = LevelBar("Them", THEM_COLOR)
        lv.addWidget(self.you_bar)
        lv.addWidget(self.them_bar)
        top.addLayout(lv)
        self.pin_btn = QToolButton()
        self.pin_btn.setIcon(line_icon("pin"))
        self.pin_btn.setCheckable(True)
        self.pin_btn.setToolTip("Keep window on top of other apps")
        self.pin_btn.toggled.connect(self.apply_on_top)
        top.addWidget(self.pin_btn)
        gear = QToolButton()
        gear.setIcon(line_icon("gear"))
        gear.setToolTip("Settings")
        gear.clicked.connect(self.open_settings)
        top.addWidget(gear)
        v.addLayout(top)
        trow = QHBoxLayout()
        trow.setSpacing(8)
        trow.addWidget(self.title_edit, 1)
        self.import_btn = QPushButton(line_icon("import"), "Transcribe a file…")
        self.import_btn.setMinimumHeight(30)
        self.import_btn.setToolTip("Transcribe an audio or video file you already have, instead of "
                                   "recording now.\nThe title above is used to name it; the meeting date "
                                   "comes from the file itself.\nYou can also drop the file on the window.")
        self.import_btn.clicked.connect(self.import_audio)
        trow.addWidget(self.import_btn)
        self.desk_btn = QPushButton(line_icon("wave"), "Desk recordings")
        self.desk_btn.setMinimumHeight(30)
        self.desk_btn.setToolTip("Conversations the desk recorder picked up: transcribe them here")
        self.desk_btn.clicked.connect(lambda: self.open_desk_recordings())
        trow.addWidget(self.desk_btn)
        v.addLayout(trow)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        live = QWidget()
        lv2 = QVBoxLayout(live)
        lv2.setContentsMargins(0, 6, 0, 0)
        self.catchup_box = QFrame()
        self.catchup_box.setFrameShape(QFrame.StyledPanel)
        cb = QVBoxLayout(self.catchup_box)
        cb.setContentsMargins(10, 6, 6, 8)
        ch = QHBoxLayout()
        self.catchup_title = QLabel("<b>Catch-up</b>")
        ch.addWidget(self.catchup_title)
        ch.addStretch(1)
        x = QToolButton()
        x.setIcon(line_icon("close"))
        x.setAutoRaise(True)
        x.clicked.connect(self.catchup_box.hide)
        ch.addWidget(x)
        cb.addLayout(ch)
        self.catchup_text = QTextBrowser()
        self.catchup_text.setFrameShape(QFrame.NoFrame)
        cb.addWidget(self.catchup_text)
        self.catchup_box.hide()
        lv2.addWidget(self.catchup_box)
        self.live = QTextBrowser()
        self.live.setOpenLinks(False)
        lf = self.live.font()
        lf.setPointSize(14)
        self.live.setFont(lf)
        lv2.addWidget(self.live, 1)
        self.tabs.addTab(live, "Live transcript")

        summ = QWidget()
        sv = QVBoxLayout(summ)
        sv.setContentsMargins(0, 6, 0, 0)
        self.summary = QTextBrowser()
        self.summary.setOpenExternalLinks(True)
        sf = self.summary.font()
        sf.setPointSize(14)
        self.summary.setFont(sf)
        sv.addWidget(self.summary, 1)
        sb = QHBoxLayout()
        self.open_btn = QPushButton(line_icon("folder"), "Open folder")
        self.open_btn.clicked.connect(self.open_folder)
        self.copy_btn = QPushButton(line_icon("copy"), "Copy summary")
        self.copy_btn.clicked.connect(self.copy_summary)
        self.resum_btn = QPushButton(line_icon("redo"), "Summarize again")
        self.resum_btn.clicked.connect(self.resummarize)
        self.speakers_btn = QPushButton(line_icon("people"), "Name speakers")
        self.speakers_btn.clicked.connect(self.open_speakers)
        for b in (self.open_btn, self.speakers_btn, self.copy_btn, self.resum_btn):
            sb.addWidget(b)
        sb.addStretch(1)
        sv.addLayout(sb)
        self.tabs.addTab(summ, "Summary")
        self._build_email_tab()
        v.addWidget(self.tabs, 1)

        bottom = QHBoxLayout()
        self.flag_btn = QPushButton(line_icon("flag", FLAG_COLOR), "Flag")
        self.flag_btn.setToolTip("Mark this moment as important (⌘K)")
        self.flag_btn.clicked.connect(self.flag)
        bottom.addWidget(self.flag_btn)
        self.catchup_btn = QPushButton(line_icon("catchup"), "Catch me up")
        self.catchup_btn.setToolTip("Summarizes the last few minutes (⌘J)")
        self.catchup_btn.clicked.connect(self.catch_up)
        bottom.addWidget(self.catchup_btn)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Type a note and press Return: it is timestamped into the transcript")
        self.note_edit.setMinimumHeight(30)
        self.note_edit.returnPressed.connect(self.add_note)
        bottom.addWidget(self.note_edit, 1)
        v.addLayout(bottom)

        self.status_lbl = QLabel()
        self.statusBar().addWidget(self.status_lbl, 1)
        self.setCentralWidget(root)

    def _build_email_tab(self):
        self.email_tab = QWidget()
        ev = QVBoxLayout(self.email_tab)
        ev.setContentsMargins(0, 6, 0, 0)
        split = QSplitter(Qt.Vertical)
        split.setChildrenCollapsible(False)

        top = QWidget()
        tv = QVBoxLayout(top)
        tv.setContentsMargins(0, 0, 0, 6)
        self.email_in = QPlainTextEdit()
        self.email_in.setPlaceholderText(
            "Paste an email thread here.\n\nIn Outlook or Mail, open the latest message in the thread, ⌘A then ⌘C, "
            "and paste it here (or just use Paste below). Quoted replies, signatures and disclaimers are fine: "
            "they are filtered out.\n\n⌘Return summarizes.")
        ef = self.email_in.font()
        ef.setPointSize(13)
        self.email_in.setFont(ef)
        self.email_in.textChanged.connect(self._email_sync)
        go = QAction(self.email_in, shortcut=QKeySequence("Ctrl+Return"), triggered=self.summarize_email)
        go.setShortcutContext(Qt.WidgetWithChildrenShortcut)
        self.email_in.addAction(go)
        tv.addWidget(self.email_in, 1)
        row = QHBoxLayout()
        self.email_paste_btn = QPushButton(line_icon("paste"), "Paste")
        self.email_paste_btn.setToolTip("Replace the box with what is on the clipboard")
        self.email_paste_btn.clicked.connect(self.paste_email)
        row.addWidget(self.email_paste_btn)
        self.email_clear_btn = QPushButton(line_icon("close"), "Clear")
        self.email_clear_btn.clicked.connect(self.clear_email)
        row.addWidget(self.email_clear_btn)
        self.email_focus = QLineEdit()
        self.email_focus.setPlaceholderText("Ask something specific about the thread (optional)")
        self.email_focus.setMinimumHeight(28)
        self.email_focus.returnPressed.connect(self.summarize_email)
        row.addWidget(self.email_focus, 1)
        self.email_go_btn = QPushButton(line_icon("mail"), "Summarize")
        self.email_go_btn.setToolTip("Summarize the thread (⌘Return)")
        self.email_go_btn.clicked.connect(self.summarize_email)
        row.addWidget(self.email_go_btn)
        tv.addLayout(row)
        split.addWidget(top)

        bot = QWidget()
        bv = QVBoxLayout(bot)
        bv.setContentsMargins(0, 6, 0, 0)
        self.email_out = QTextBrowser()
        self.email_out.setOpenExternalLinks(True)
        of = self.email_out.font()
        of.setPointSize(14)
        self.email_out.setFont(of)
        self.email_out.setPlaceholderText("The summary appears here. It is also saved in Email Summaries.")
        bv.addWidget(self.email_out, 1)
        brow = QHBoxLayout()
        self.email_open_btn = QPushButton(line_icon("folder"), "Open folder")
        self.email_open_btn.clicked.connect(
            lambda: self.email_last and QDesktopServices.openUrl(QUrl.fromLocalFile(self.email_last["folder"])))
        self.email_copy_btn = QPushButton(line_icon("copy"), "Copy summary")
        self.email_copy_btn.clicked.connect(self.copy_email_summary)
        brow.addWidget(self.email_open_btn)
        brow.addWidget(self.email_copy_btn)
        brow.addStretch(1)
        bv.addLayout(brow)
        split.addWidget(bot)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 3)
        ev.addWidget(split, 1)
        self.tabs.addTab(self.email_tab, "Email thread")
        self._email_sync()

    def _build_menus(self):
        self.menubar = QMenuBar(None)
        m = QMenu("Meeting", self.menubar)
        self.menubar.addMenu(m)
        self.act_record = QAction("Start Recording", self, shortcut=QKeySequence("Ctrl+R"), triggered=self.toggle_record)
        self.act_flag = QAction("Flag This Moment", self, shortcut=QKeySequence("Ctrl+K"), triggered=self.flag)
        self.act_catch = QAction("Catch Me Up", self, shortcut=QKeySequence("Ctrl+J"), triggered=self.catch_up)
        self.act_mute = QAction("Mute My Mic", self, shortcut=QKeySequence("Ctrl+M"), triggered=self.toggle_mute)
        act_past = QAction("Open Past Meeting…", self, shortcut=QKeySequence("Ctrl+O"), triggered=self.open_past)
        act_open = QAction("Open Meetings Folder", self, triggered=self.open_root)
        self.act_import = QAction("Transcribe Audio File…", self, triggered=self.import_audio)
        act_desk = QAction("Desk Recordings…", self, shortcut=QKeySequence("Ctrl+Shift+D"),
                           triggered=lambda: self.open_desk_recordings())
        act_email = QAction("Summarize Email Thread…", self, shortcut=QKeySequence("Ctrl+E"),
                            triggered=self.show_email_tab)
        act_email_clip = QAction("Summarize Copied Email", self, triggered=self.summarize_clipboard_email)
        act_quit = QAction(f"Quit {APP_NAME}", self, shortcut=QKeySequence("Ctrl+Q"), triggered=self.quit_app)
        act_quit.setMenuRole(QAction.QuitRole)
        act_settings = QAction("Settings…", self, shortcut=QKeySequence("Ctrl+,"), triggered=self.open_settings)
        act_settings.setMenuRole(QAction.PreferencesRole)
        for a in (self.act_record, self.act_mute, self.act_flag, self.act_catch):
            m.addAction(a)
            self.addAction(a)
        m.addSeparator()
        m.addAction(act_past)
        self.addAction(act_past)
        m.addAction(self.act_import)
        m.addAction(act_desk)
        self.addAction(act_desk)
        m.addAction(act_email)
        self.addAction(act_email)
        m.addAction(act_email_clip)
        m.addAction(act_open)
        m.addAction(act_settings)
        about = QAction(f"About {APP_NAME}", self, triggered=self.about)
        about.setMenuRole(QAction.AboutRole)
        m.addAction(about)
        m.addAction(act_quit)

    def _build_tray(self):
        self.tray = QSystemTrayIcon(tray_icon(False), self)
        menu = QMenu()
        self.tray_record = menu.addAction("Start Recording", self.toggle_record)
        self.tray_inperson = menu.addAction("Start In-Person Meeting", lambda: self.start_recording(in_person=True))
        self.tray_mute = menu.addAction("Mute My Mic", self.toggle_mute)
        self.tray_flag = menu.addAction("Flag This Moment", self.flag)
        self.tray_catch = menu.addAction("Catch Me Up", self.catch_up)
        menu.addSeparator()
        self.tray_desk = menu.addAction("Desk Recordings…", lambda: self.open_desk_recordings())
        self.desk_dialog: DeskDialog | None = None
        menu.addSeparator()
        menu.addAction("Show Window", self.show_window)
        menu.addAction("Open Meetings Folder", self.open_root)
        menu.addSeparator()
        menu.addAction("Transcribe Audio File…", self.import_audio)
        menu.addAction("Summarize Copied Email", self.summarize_clipboard_email)
        menu.addSeparator()
        menu.addAction(f"Quit {APP_NAME}", self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip(APP_NAME)
        self.tray.show()

    # ---- state
    def _set_state(self, st: int):
        self.state = st
        rec = st == self.RECORDING
        if st == self.IDLE:
            self.rec_btn.setText("Record")
            self.rec_btn.setIcon(line_icon("record", "#E0302A"))
        elif st == self.RECORDING:
            self.rec_btn.setText("Stop")
            self.rec_btn.setIcon(line_icon("stop"))
        else:
            self.rec_btn.setText("Starting…" if st == self.STARTING else "Finishing…")
        self.rec_btn.setEnabled(st in (self.IDLE, self.RECORDING))
        for w in (self.flag_btn, self.catchup_btn, self.note_edit, self.act_flag, self.act_catch,
                  self.tray_flag, self.tray_catch):
            w.setEnabled(rec)
        self.act_record.setText("Stop Recording" if rec else "Start Recording")
        self.tray_record.setText("Stop Recording" if rec else "Start Recording")
        self.act_record.setEnabled(st in (self.IDLE, self.RECORDING))
        self.tray_record.setEnabled(st in (self.IDLE, self.RECORDING))
        self.tray.setIcon(tray_icon(rec))
        for w in (self.mute_btn, self.act_mute, self.tray_mute):
            w.setEnabled(st in (self.IDLE, self.RECORDING))
        for w in (self.mode_box, self.tray_inperson, self.act_import, self.import_btn):
            w.setEnabled(st == self.IDLE)
        if rec:
            mode = "in person" if self.meta.get("mode") == "in_person" else "online"
            self.tray_record.setText(f"Stop Recording ({mode})")
        self._sync_mute_ui()
        for b in (self.open_btn, self.speakers_btn, self.copy_btn, self.resum_btn):
            b.setEnabled(st == self.IDLE and bool(self.last_result))
        if st == self.IDLE:
            self.you_bar.label = self.cfg["your_name"][:6] or "You"
            self.them_bar.setVisible(True)
            self.you_bar.set_db(-100)
            self.them_bar.set_db(-100)
            muted = " · your mic will start muted" if self.muted else ""
            self.set_status(f"Ready{muted} · saving to {self.cfg['save_dir']}")
            if getattr(self, "desk_queue", None):
                QTimer.singleShot(1500, self._desk_next)

    def set_status(self, s: str):
        self.status_lbl.setText(s)

    def elapsed(self) -> float:
        return time.time() - self.t_start if self.t_start else 0.0

    def _tick(self):
        self.clock_lbl.setText(fmt_clock(self.elapsed()))

    # ---- recording
    def toggle_record(self):
        if self.state == self.IDLE:
            self.start_recording()
        elif self.state == self.RECORDING:
            self.stop_recording()

    def _models_ready(self) -> bool:
        missing = [(u, MODELS / n) for u, n in ((WHISPER_URL, WHISPER_MODEL), (VAD_URL, VAD_MODEL))
                   if not (MODELS / n).exists()]
        if sherpa_installed():
            if not (MODELS / EMB_MODEL).exists():
                missing.append((EMB_URL, MODELS / EMB_MODEL))
            if not (MODELS / SEG_MODEL).exists():
                missing.append((SEG_URL, MODELS / "segmentation.tar.bz2"))
        if not missing:
            return True
        if QMessageBox.question(self, APP_NAME, "The speech model (about 600 MB) needs to be downloaded once. "
                                "Download it now?") != QMessageBox.Yes:
            return False
        dlg = QProgressDialog("Downloading speech model…", "Cancel", 0, 100, self)
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dl = Downloader(missing)
        result = {"ok": False}
        dl.progress.connect(lambda g, t: (dlg.setMaximum(max(t, 1)), dlg.setValue(min(g, max(t, 1))),
                                          dlg.setLabelText(f"Downloading speech model… {g} of {t} MB")))
        dl.done.connect(lambda: (result.update(ok=True), dlg.reset()))
        dl.failed.connect(lambda e: (result.update(err=e), dlg.reset()))
        dlg.canceled.connect(lambda: setattr(dl, "cancelled", True))
        dl.start()
        dlg.exec()
        dl.wait()
        if not result["ok"]:
            QMessageBox.warning(self, APP_NAME, f"Download failed: {result.get('err', 'cancelled')}")
        tarball = MODELS / "segmentation.tar.bz2"
        if result["ok"] and tarball.exists():
            with tarfile.open(tarball) as t:
                t.extractall(MODELS, filter="data")
            tarball.unlink()
        return result["ok"]

    def _mode_changed(self, _i=None):
        self.cfg["mode"] = self.mode_box.currentData()
        save_config(self.cfg)

    def inperson_mic(self) -> str:
        uid = self.cfg.get("inperson_mic_uid", "auto")
        if uid != "auto":
            return uid or ""
        for d in list_input_devices():
            if "BuiltIn" in d["uid"] or "MacBook" in d["name"] or "Built-in" in d["name"]:
                return d["uid"]
        return self.cfg.get("mic_uid", "")

    def start_recording(self, in_person: bool | None = None):
        if self.state != self.IDLE:
            return
        if in_person is not None:
            self.mode_box.setCurrentIndex(self.mode_box.findData("in_person" if in_person else "online"))
        in_person = self.mode_box.currentData() == "in_person"
        if not helper_path():
            QMessageBox.critical(self, APP_NAME, "The audio capture helper is missing. Rebuild the app.")
            return
        if not WhisperServer.binary():
            QMessageBox.critical(self, APP_NAME, "whisper-server was not found.\n\nInstall it with:  brew install whisper-cpp")
            return
        if not self._models_ready():
            return
        root = Path(self.cfg["save_dir"]).expanduser()
        stamp = datetime.now()
        name = stamp.strftime("%Y-%m-%d %H%M")
        if self.title_edit.text().strip():
            name += " " + safe_name(self.title_edit.text())
        elif in_person:
            name += " In person"
        try:
            root.mkdir(parents=True, exist_ok=True)
            self.session = root / name
            n = 2
            while self.session.exists():
                self.session = root / f"{name} ({n})"
                n += 1
            self.session.mkdir()
        except OSError as e:
            QMessageBox.critical(self, APP_NAME, f"Cannot create the meeting folder:\n{e}")
            return
        self.meta = {"title": self.title_edit.text().strip(), "date": stamp.strftime("%A, %B %-d, %Y %-I:%M %p"),
                     "started": stamp.isoformat(timespec="seconds"), "duration": "",
                     "mode": "in_person" if in_person else "online"}
        (self.session / "session.json").write_text(json.dumps(self.meta, indent=1))
        self.marks = []
        self.live.clear()
        self.summary.clear()
        self.catchup_box.hide()
        self.last_result = None
        self.tabs.setCurrentIndex(0)
        self._set_state(self.STARTING)

        self._mic_warned = False
        self.capture = Capture()
        self.capture.level.connect(self._levels)
        self.capture.event.connect(self._capture_event)
        try:
            mic_uid = self.inperson_mic() if in_person else self.cfg["mic_uid"]
            if in_person:
                self.you_bar.label = "Room"
                self.them_bar.setVisible(False)
            self.capture.start(self.session, mic_uid, self.muted, in_person)
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, APP_NAME, f"Could not start recording:\n{e}")
            self._set_state(self.IDLE)
            return
        self.t_start = time.time()
        self.clock.start()
        self.transcriber = Transcriber(self.session, self._vocab(), in_person=in_person)
        self.transcriber.segment.connect(self._add_segment)
        self.transcriber.status.connect(self._transcriber_status)
        self.transcriber.lag.connect(self._lag)
        self.transcriber.failed.connect(self._transcriber_failed)
        self.transcriber.finished.connect(self._transcriber_done)
        self.transcriber.start()
        self._set_state(self.RECORDING)
        if self.muted:
            self.marks.append({"t": 0.0, "kind": "mute"})
            self._append_mark_html(0.0, "mute")
        self._tstatus = "Loading speech model…"
        self.set_status(self._tstatus)
        if not self.isVisible():
            what = "in-person meeting" if in_person else "meeting"
            self._notify(APP_NAME, f"Recording {what}", QSystemTrayIcon.NoIcon, 2500)

    def _levels(self, mic: float, sysdb: float):
        self.you_bar.set_db(mic)
        self.them_bar.set_db(sysdb)

    def _capture_event(self, d: dict):
        ev = d.get("event")
        if ev == "error":
            msg = d.get("msg", "")
            hint = ("\n\nIf this is the first run, allow Meeting Scribe in System Settings → Privacy & Security → "
                    "Screen & System Audio Recording (System Audio Recording Only) and Microphone.")
            QMessageBox.critical(self, APP_NAME, f"Audio capture failed: {msg}{hint}")
            if self.state == self.RECORDING:
                self.stop_recording()
        elif ev == "warning":
            self.set_status(f"Warning: {d.get('msg')}")
        elif ev in ("mic_denied", "mic_silent"):
            self._mic_blocked(ev)
        elif ev == "mic_ok":
            self.set_status("Microphone is picking up sound again")

    MIC_SETTINGS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"

    def _mic_blocked(self, ev: str):
        """macOS is withholding the mic (after a rebuild the ad-hoc signature changes and the old
        grant no longer applies). Say so loudly; the recording keeps going for the other side."""
        if getattr(self, "_mic_warned", False):
            return
        self._mic_warned = True
        why = ("macOS has denied Meeting Scribe the microphone." if ev == "mic_denied" else
               "Your microphone is recording pure silence, so macOS is probably blocking Meeting Scribe.")
        self.set_status("Warning: your microphone is not being recorded")
        self._notify(APP_NAME, "Your microphone is NOT being recorded", QSystemTrayIcon.Warning, 8000)
        box = QMessageBox(QMessageBox.Warning, APP_NAME,
                          f"{why}\n\nYour side of this meeting is not being captured (the other side still is).\n\n"
                          "Turn Meeting Scribe on in System Settings → Privacy & Security → Microphone, "
                          "then stop and restart the recording.", QMessageBox.Ok, self)
        open_btn = box.addButton("Open Microphone Settings", QMessageBox.ActionRole)
        box.setWindowModality(Qt.NonModal)
        box.buttonClicked.connect(lambda b: b is open_btn and QDesktopServices.openUrl(QUrl(self.MIC_SETTINGS_URL)))
        box.show()
        box.raise_()

    def _transcriber_status(self, s: str):
        self._tstatus = s
        self.set_status(s)

    def _lag(self, sec: float):
        if self.state == self.RECORDING and self._tstatus == "Transcribing live":
            behind = f" · {int(sec)} s behind" if sec > 30 else ""
            self.set_status(f"Recording · transcribing live{behind} · {self.session.name}")
        elif self.state == self.FINISHING and sec > 0:
            self.set_status(f"Transcribing the last {int(sec)} s…")

    def _transcriber_failed(self, msg: str):
        QMessageBox.critical(self, APP_NAME, f"Transcription stopped:\n{msg}\n\nAudio is still being recorded.")

    def _append_html(self, html: str):
        sb = self.live.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - 30
        cur = self.live.textCursor()
        cur.movePosition(QTextCursor.End)
        cur.insertHtml(html)
        cur.insertBlock()
        if at_bottom:
            sb.setValue(sb.maximum())

    def _seg_html(self, seg: dict, names: dict) -> str:
        name = label_of(seg, self.cfg["your_name"], names)
        if seg["speaker"] == "You":
            color = YOU_COLOR
        elif seg.get("person"):
            p = seg["person"]
            if names.get(p):   # people given the same name share the first one's color
                p = min((q for q, n in names.items() if n == names[p]), key=person_key)
            color = person_color(p)
        else:
            color = THEM_COLOR
        txt = seg["text"].replace("&", "&amp;").replace("<", "&lt;")
        return (f'<span style="color:gray">{fmt_clock(seg["start"])}</span>&nbsp; '
                f'<b style="color:{color}">{name.replace("<", "&lt;")}</b>&nbsp; {txt}')

    def _mark_html(self, t: float, kind: str, text: str = "") -> str:
        label = {"flag": ("Flagged", FLAG_COLOR), "note": ("Note", NOTE_COLOR),
                 "mute": ("Mic muted", FLAG_COLOR), "unmute": ("Mic on", YOU_COLOR)}[kind]
        extra = "&nbsp; <i>" + text.replace("&", "&amp;").replace("<", "&lt;") + "</i>" if text else ""
        return f'<span style="color:gray">{fmt_clock(t)}</span>&nbsp; <b style="color:{label[1]}">{label[0]}</b>{extra}'

    def _append_mark_html(self, t: float, kind: str, text: str = ""):
        self._append_html(self._mark_html(t, kind, text))

    def _add_segment(self, seg: dict):
        self._append_html(self._seg_html(seg, {}))

    def render_live(self, data: dict):
        names = data.get("speakers") or {}
        items = [(sg["start"], 0, sg) for sg in data["segments"]] + [(m["t"], 1, m) for m in data.get("marks", [])]
        items.sort(key=lambda x: (x[0], x[1]))
        parts = []
        for t, kind, d in items:
            parts.append(self._seg_html(d, names) if kind == 0 else self._mark_html(t, d["kind"], d.get("text", "")))
        self.live.setHtml("<br>".join(parts))

    def flag(self):
        if self.state != self.RECORDING:
            return
        t = self.elapsed()
        self.marks.append({"t": round(t, 1), "kind": "flag"})
        self._append_mark_html(t, "flag")
        self._notify(APP_NAME, f"Flagged {fmt_clock(t)}", QSystemTrayIcon.NoIcon, 1500)

    def add_note(self):
        text = self.note_edit.text().strip()
        if not text or self.state != self.RECORDING:
            return
        t = self.elapsed()
        self.marks.append({"t": round(t, 1), "kind": "note", "text": text})
        self._append_mark_html(t, "note", text)
        self.note_edit.clear()

    def catch_up(self):
        if self.state != self.RECORDING or not self.transcriber:
            return
        minutes = int(self.cfg["catchup_minutes"])
        cutoff = self.elapsed() - minutes * 60
        segs = [s for s in list(self.transcriber.segments) if s["end"] >= cutoff]
        marks = [m for m in self.marks if m["t"] >= cutoff]
        if not segs:
            self._show_catchup("Nothing has been transcribed in that window yet.")
            return
        lines = merged_lines(segs, marks, self.cfg["your_name"])
        prompt = CATCHUP_PROMPT.format(you=self.cfg["your_name"], minutes=minutes, transcript="\n".join(lines))
        self.catchup_btn.setEnabled(False)
        self._show_catchup("<i>Asking Claude…</i>", html=True)
        job = Job(lambda _p: run_claude(prompt, self.cfg["your_name"], self.cfg["catchup_model"], timeout=120))
        job.done.connect(lambda txt: self._show_catchup(txt, md=True))
        job.failed.connect(lambda e: self._show_catchup(f"Catch-up failed: {e}"))
        job.finished.connect(lambda: self.catchup_btn.setEnabled(self.state == self.RECORDING))
        self._keep(job)
        job.start()

    def _show_catchup(self, text: str, md=False, html=False):
        self.catchup_title.setText(f"<b>Catch-up</b> <span style='color:gray'>· last "
                                   f"{self.cfg['catchup_minutes']} min · {datetime.now():%-I:%M %p}</span>")
        if md:
            self.catchup_text.setMarkdown(text)
        elif html:
            self.catchup_text.setHtml(text)
        else:
            self.catchup_text.setPlainText(text)
        doc = self.catchup_text.document()
        doc.setTextWidth(max(200, self.catchup_text.viewport().width() or self.width() - 60))
        self.catchup_text.setFixedHeight(int(min(220, max(40, doc.size().height() + 8))))
        self.catchup_box.show()

    def stop_recording(self):
        if self.state != self.RECORDING:
            return
        self._set_state(self.FINISHING)
        self.clock.stop()
        self.meta["duration"] = fmt_clock(self.elapsed())
        self.meta["title"] = self.title_edit.text().strip() or self.meta["title"]
        self.set_status("Stopping capture…")
        cap = self.capture
        job = Job(lambda _p: cap.stop())
        job.finished.connect(self._capture_stopped)
        self._keep(job)
        job.start()

    def _capture_stopped(self):
        if self.transcriber and self.transcriber.isRunning():
            self.transcriber.finish()
        else:
            self._transcriber_done()

    def _transcriber_done(self):
        if self.state == self.RECORDING:   # crashed mid-meeting; capture keeps going
            return
        segs = list(self.transcriber.segments) if self.transcriber else []
        self.set_status("Writing transcript…")
        session, meta, marks, cfg = self.session, dict(self.meta), list(self.marks), dict(self.cfg)
        job = Job(finalize_session, session, meta, segs, marks, cfg)
        job.progress.connect(self.set_status)
        job.done.connect(self._finalized)
        job.failed.connect(lambda e: (QMessageBox.critical(self, APP_NAME, f"Saving failed:\n{e}"),
                                      self._set_state(self.IDLE)))
        self._keep(job)
        job.start()

    def _finalized(self, result: dict):
        session = Path(result["session"])
        title = safe_name(self.meta.get("title", ""))
        if title and title not in session.name:
            target = session.with_name(f"{session.name} {title}")
            try:
                session.rename(target)
                session = target
            except OSError:
                pass
        result["session"] = str(session)
        self.session = session
        self.last_result = result
        self.t_start = 0
        if result.get("data"):
            self.render_live(result["data"])
        self.muted = bool(self.cfg.get("start_muted"))
        self._set_state(self.IDLE)
        self._show_result(result)
        if self.quit_after_finish:
            self.really_quit = True
            self.tray.hide()
            QApplication.quit()

    def _show_result(self, result: dict, notify: bool = True):
        if result.get("summary"):
            self.summary.setMarkdown(result["summary"])
            self.tabs.setCurrentIndex(1)
            note = f" · voices not separated: {result['speaker_error']}" if result.get("speaker_error") else ""
            self.set_status(f"Saved · {result['session']}{note}")
            if notify:
                self._notify(APP_NAME, "Meeting summary is ready", QSystemTrayIcon.NoIcon, 4000)
        else:
            err = result.get("summary_error") or "unknown error"
            self.summary.setPlainText(f"The transcript was saved, but the summary failed:\n\n{err}\n\n"
                                      "Use “Summarize again” to retry.")
            self.tabs.setCurrentIndex(1)
            self.set_status(f"Transcript saved · {result['session']}")
        self.show_window()

    def resummarize(self):
        if not self.last_result or self.state != self.IDLE:
            return
        session = Path(self.last_result["session"])
        try:
            data = json.loads((session / "transcript.json").read_text())
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, APP_NAME, f"Cannot read the transcript: {e}")
            return
        lines = merged_lines(data["segments"], data["marks"], self.cfg["your_name"], data.get("speakers") or {})
        for b in (self.resum_btn, self.rec_btn):
            b.setEnabled(False)
        job = Job(write_summary, session, data["meta"], lines, dict(self.cfg))
        job.progress.connect(self.set_status)

        def ok(r):
            self.last_result.update(r, summary_error=None)
            self._set_state(self.IDLE)
            self._show_result(self.last_result)

        def bad(e):
            self.last_result.update(summary=None, summary_error=e)
            self._set_state(self.IDLE)
            self._show_result(self.last_result)

        job.done.connect(ok)
        job.failed.connect(bad)
        self._keep(job)
        job.start()

    # ---- recovery of a recording that never finished (app crash, power loss)
    def _check_unfinished(self):
        root = Path(self.cfg["save_dir"]).expanduser()
        if not root.is_dir():
            return
        pending = [d for d in sorted(root.iterdir()) if d.is_dir() and (d / "session.json").exists()
                   and ((d / "mic.raw").exists() or (d / "system.raw").exists()) and not (d / "transcript.md").exists()]
        if not pending:
            return
        d = pending[-1]
        if QMessageBox.question(self, APP_NAME, f"“{d.name}” was recorded but never finished (the app quit while "
                                "recording).\n\nTranscribe and summarize it now?") != QMessageBox.Yes:
            return
        try:
            meta = json.loads((d / "session.json").read_text())
        except Exception:
            meta = {"title": "", "date": d.name, "duration": ""}
        sizes = [(d / n).stat().st_size for n in ("mic.raw", "system.raw") if (d / n).exists()]
        meta["duration"] = fmt_clock(max(sizes) / 2 / SR)
        self.process_offline(d, meta)

    def process_offline(self, session: Path, meta: dict):
        """Transcribe + finish a recording that is already on disk (recovered or imported)."""
        self.session, self.meta = session, meta
        (session / "transcript.jsonl").unlink(missing_ok=True)
        self.marks = []
        self.live.clear()
        self.summary.clear()
        self.last_result = None
        self.title_edit.setText(meta.get("title", ""))
        self.tabs.setCurrentIndex(0)
        self._set_state(self.FINISHING)
        self.transcriber = Transcriber(session, self._vocab(), live=False, in_person=meta.get("mode") == "in_person")
        self.transcriber.segment.connect(self._add_segment)
        self.transcriber.status.connect(self.set_status)
        self.transcriber.lag.connect(lambda sec: self.set_status(f"Transcribing… {fmt_clock(sec)} of audio left"))
        self.transcriber.failed.connect(lambda e: QMessageBox.critical(self, APP_NAME, f"Transcription failed:\n{e}"))
        self.transcriber.finished.connect(self._transcriber_done)
        self.transcriber.start()

    def import_audio(self):
        if self.state != self.IDLE:
            return
        f, _ = QFileDialog.getOpenFileName(
            self, "Transcribe an audio file", str(Path.home() / "Downloads"),
            "Audio or video (" + " ".join("*" + e for e in AUDIO_EXTS) + ");;All files (*)")
        if f:
            self.transcribe_file(Path(f))

    def transcribe_file(self, src: Path, title: str | None = None) -> bool:
        if self.state != self.IDLE or not self._models_ready():
            return False
        stamp = datetime.fromtimestamp(src.stat().st_mtime)
        title = title or self.title_edit.text().strip() or src.stem
        root = Path(self.cfg["save_dir"]).expanduser()
        session = root / f"{stamp:%Y-%m-%d %H%M} {safe_name(title)}"
        n = 2
        while session.exists():
            session = root / f"{stamp:%Y-%m-%d %H%M} {safe_name(title)} ({n})"
            n += 1
        session.mkdir(parents=True)
        meta = {"title": title, "date": stamp.strftime("%A, %B %-d, %Y %-I:%M %p"), "started": stamp.isoformat(timespec="seconds"),
                "duration": "", "mode": "in_person", "source": src.name}
        self._set_state(self.FINISHING)
        self.set_status(f"Reading {src.name}…")

        def decode(_p):
            r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "1", "-ar", str(SR),
                                "-f", "s16le", str(session / "mic.raw")], capture_output=True, text=True, timeout=900)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.strip()[-400:] or "ffmpeg could not read the file")
            (session / "system.raw").write_bytes(b"")
            return (session / "mic.raw").stat().st_size / 2 / SR

        def decoded(sec):
            meta["duration"] = fmt_clock(sec)
            (session / "session.json").write_text(json.dumps(meta, indent=1))
            self.process_offline(session, meta)

        def failed(e):
            shutil.rmtree(session, ignore_errors=True)
            self._set_state(self.IDLE)
            QMessageBox.warning(self, APP_NAME, f"Couldn't read that file:\n{e}")

        job = Job(decode)
        job.done.connect(decoded)
        job.failed.connect(failed)
        self._keep(job)
        job.start()
        return True

    # ---- email threads
    def show_email_tab(self):
        self.show_window()
        self.tabs.setCurrentWidget(self.email_tab)
        if not self.email_in.toPlainText().strip():
            self.email_in.setFocus()

    def paste_email(self):
        t = QGuiApplication.clipboard().text().strip()
        if not t:
            self.set_status("The clipboard has no text to paste")
            return
        self.email_in.setPlainText(t)
        self.email_focus.clear()

    def clear_email(self):
        self.email_in.clear()
        self.email_focus.clear()
        self.email_out.clear()
        self.email_last = None
        self._email_sync()
        self.email_in.setFocus()

    def summarize_clipboard_email(self):
        if self.email_job:
            self.show_email_tab()
            return
        t = QGuiApplication.clipboard().text().strip()
        self.show_email_tab()
        if not t:
            self.set_status("Copy an email thread first: the clipboard has no text")
            return
        self.email_in.setPlainText(t)
        self.email_focus.clear()
        self.summarize_email()

    def _email_sync(self):
        busy = self.email_job is not None
        has = bool(self.email_in.toPlainText().strip())
        self.email_go_btn.setEnabled(has and not busy)
        self.email_go_btn.setText("Summarizing…" if busy else "Summarize")
        for w in (self.email_paste_btn, self.email_clear_btn, self.email_focus):
            w.setEnabled(not busy)
        self.email_in.setReadOnly(busy)
        for b in (self.email_open_btn, self.email_copy_btn):
            b.setEnabled(bool(self.email_last) and not busy)

    def summarize_email(self):
        thread = self.email_in.toPlainText().strip()
        if self.email_job or not thread:
            return
        focus = self.email_focus.text().strip()
        # same thread again (e.g. a new question about it): update its folder instead of making another
        folder = self.email_last["folder"] if self.email_last and self.email_last["thread"] == thread else None
        self.email_out.setHtml("<i>Asking Claude…</i>")
        job = Job(write_email_summary, thread, focus, dict(self.cfg), folder)
        self.email_job = job
        self._email_sync()
        job.progress.connect(self.set_status)

        def ok(r):
            self.email_last = {"thread": thread, **r}
            self.email_out.setMarkdown(re.sub(r"^# ", "### ", r["summary"], count=1))   # small title in the pane
            self.set_status(f"Email summary saved · {r['folder']}")
            if not self.isVisible() or self.tabs.currentWidget() is not self.email_tab:
                self._notify(APP_NAME, f"Email summary is ready: {r['subject']}", QSystemTrayIcon.NoIcon, 4000)

        def bad(e):
            self.email_out.setPlainText(f"The summary failed:\n\n{e}\n\nPress Summarize to try again.")
            self.set_status("Email summary failed")

        def finished():
            self.email_job = None
            self._email_sync()

        job.done.connect(ok)
        job.failed.connect(bad)
        job.finished.connect(finished)
        self._keep(job)
        job.start()

    def copy_email_summary(self):
        if self.email_last:
            QGuiApplication.clipboard().setText(self.email_last["summary"])
            self.set_status("Email summary copied as Markdown")

    # ---- hotkeys, login item, quitting
    def _start_hotkeys(self):
        exe = helper_path("meeting-hotkeys")
        if not exe:
            return
        try:
            self.hotkeys = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        except OSError:
            return
        self.hk_bridge = HotkeyBridge()
        self.hk_bridge.pressed.connect(self._hotkey)

        def reader(proc=self.hotkeys, bridge=self.hk_bridge):
            for line in proc.stdout:
                bridge.pressed.emit(line.strip())
        threading.Thread(target=reader, daemon=True).start()

    def _hotkey(self, action: str):
        if action == "record":
            self.toggle_record()
        elif action == "inperson":
            if self.state == self.IDLE:
                self.start_recording(in_person=True)
            elif self.state == self.RECORDING:
                self.stop_recording()
        elif action == "mute":
            self.toggle_mute()
            if self.state == self.RECORDING:
                self._notify(APP_NAME, "Mic muted" if self.muted else "Mic on", QSystemTrayIcon.NoIcon, 1200)
        elif action == "flag":
            self.flag()
        elif action == "catchup" and self.state == self.RECORDING:
            self.show_window()
            self.catch_up()
        elif action.startswith("unavailable"):
            self.set_status(f"A global shortcut is taken by another app: {action}")

    def _sync_login_item(self):
        if not IN_BUNDLE:
            return
        try:
            if self.cfg.get("open_at_login", True):
                plist = {"Label": "com.krishoffman.meetingscribe", "RunAtLoad": True,
                         "ProgramArguments": ["/usr/bin/open", "-g", "-a", str(RESOURCES.parent.parent),
                                              "--args", "--background"]}
                LOGIN_PLIST.parent.mkdir(parents=True, exist_ok=True)
                if not LOGIN_PLIST.exists() or plistlib.loads(LOGIN_PLIST.read_bytes()) != plist:
                    LOGIN_PLIST.write_bytes(plistlib.dumps(plist))
            else:
                LOGIN_PLIST.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def quit_app(self):
        if self.state in (self.RECORDING, self.STARTING):
            self.show_window()
            if QMessageBox.question(self, APP_NAME, "A meeting is being recorded. Stop, save it, and quit?") == QMessageBox.Yes:
                self.quit_after_finish = True
                self.stop_recording()
            return
        if self.state == self.FINISHING:
            self.quit_after_finish = True
            self.set_status("Saving the last meeting; Meeting Scribe will quit when it's done.")
            return
        self.really_quit = True
        self.tray.hide()
        QApplication.quit()

    # ---- mute
    def toggle_mute(self):
        if self.state in (self.IDLE, self.RECORDING):
            self.set_muted(not self.muted)

    def set_muted(self, m: bool):
        self.muted = m
        if self.state == self.RECORDING and self.capture:
            self.capture.send("mute" if m else "unmute")
            t = self.elapsed()
            self.marks.append({"t": round(t, 1), "kind": "mute" if m else "unmute"})
            self._append_mark_html(t, "mute" if m else "unmute")
        elif self.state == self.IDLE:
            self._set_state(self.IDLE)
        self._sync_mute_ui()

    def _sync_mute_ui(self):
        m = self.muted
        self.mute_btn.setChecked(m)
        self.mute_btn.setText("Mic muted" if m else "Mute mic")
        self.mute_btn.setIcon(line_icon("micoff", FLAG_COLOR) if m else line_icon("mic"))
        self.act_mute.setText("Unmute My Mic" if m else "Mute My Mic")
        self.tray_mute.setText("Unmute My Mic" if m else "Mute My Mic")
        self.you_bar.set_muted(m)

    # ---- speakers / past meetings
    def open_speakers(self):
        if not self.last_result or self.state != self.IDLE:
            return
        session = Path(self.last_result["session"])
        if not (session / "transcript.json").exists():
            QMessageBox.warning(self, APP_NAME, "This meeting has no transcript.json.")
            return
        dlg = SpeakersDialog(session, self.cfg, self)
        if dlg.exec() == QDialog.Accepted:
            self.render_live(dlg.data)
            self.last_result["speaker_error"] = None
            if dlg.changed:
                self.resummarize()

    def open_past(self):
        if self.state != self.IDLE:
            return
        d = QFileDialog.getExistingDirectory(self, "Open a past meeting", str(Path(self.cfg["save_dir"]).expanduser()))
        if d:
            self.load_meeting(Path(d))

    # ---- drag and drop: a past meeting (its folder or any file in it) opens it; an audio/video file is transcribed
    def _drop_target(self, mime) -> tuple[str, Path] | None:
        if not mime.hasUrls():
            return None
        for u in mime.urls():
            if not u.isLocalFile():
                continue
            p = Path(u.toLocalFile())
            for d in (p, p.parent):
                if d.is_dir() and (d / "transcript.json").exists():
                    return "open", d
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                return "transcribe", p
        return None

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t in (QEvent.DragEnter, QEvent.DragMove, QEvent.Drop) and isinstance(obj, QWidget) and obj.window() is self:
            target = self._drop_target(ev.mimeData())
            if target:
                if self.state != self.IDLE:
                    ev.ignore()
                    if t == QEvent.DragEnter:
                        self.set_status("Finish the current meeting before opening another")
                    return True
                ev.setDropAction(Qt.CopyAction)
                ev.accept()
                if t == QEvent.DragEnter:
                    kind, p = target
                    self.set_status(f"Drop to open “{p.name}”" if kind == "open" else f"Drop to transcribe {p.name}")
                elif t == QEvent.Drop:
                    kind, p = target
                    self.raise_()
                    self.activateWindow()
                    QTimer.singleShot(0, lambda: self.load_meeting(p) if kind == "open" else self.transcribe_file(p))
                return True
        return super().eventFilter(obj, ev)

    def load_meeting(self, session: Path):
        try:
            data = json.loads((session / "transcript.json").read_text())
        except Exception as e:  # noqa: BLE001
            QMessageBox.warning(self, APP_NAME, f"That folder has no readable transcript.json:\n{e}")
            return
        summ = (session / "summary.md").read_text() if (session / "summary.md").exists() else None
        self.session = session
        self.meta = data.get("meta", {})
        self.last_result = {"session": str(session), "summary": summ, "summary_error": None if summ else "No summary yet."}
        self.title_edit.setText(self.meta.get("title", ""))
        self.clock_lbl.setText(self.meta.get("duration") or "00:00")
        self.render_live(data)
        self._set_state(self.IDLE)
        self._show_result(self.last_result, notify=False)

    # ---- misc
    def _vocab(self) -> str:
        return ", ".join(x for x in (self.cfg["your_name"], self.cfg["vocabulary"]) if x)

    def _keep(self, job: QThread):
        self.jobs.append(job)
        job.finished.connect(lambda: self.jobs.remove(job) if job in self.jobs else None)

    def apply_on_top(self, on: bool):
        self.cfg["always_on_top"] = bool(on)
        save_config(self.cfg)
        if self.pin_btn.isChecked() != bool(on):
            self.pin_btn.setChecked(bool(on))
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, bool(on))
        if visible:
            self.show()

    # ---- notifications
    def _notify(self, title: str, text: str, icon=QSystemTrayIcon.NoIcon, ms: int = 4000, kind: str = ""):
        self.last_notice = kind
        self.tray.showMessage(title, text, icon, ms)

    def _tray_message_clicked(self):
        if getattr(self, "last_notice", "") == "desk":
            self.open_desk_recordings()

    # ---- desk recorder: the round ring-meter board records conversations at the desk to its SD card
    # (port 8080). Poll its /status and announce each new session.
    def _desk_init(self):
        self.desk_net = QNetworkAccessManager(self)
        self.desk_seen = ""          # session name already announced
        self.desk_busy = False
        self.desk_fails = 0
        self.desk_ip, self.desk_ip_for, self.desk_resolving = "", "", False
        self.desk_kept: int | None = None   # board's count of saved sessions (resets when it reboots)
        self.desk_queue: list[list[dict]] = []   # meetings waiting their turn to be transcribed
        self.desk_current = ""                    # meeting being downloaded / transcribed
        self.desk_downloading = False
        self.desk_state = "checking…"
        self.desk_fault: bool | None = None       # board can't record (SD card missing or failing)
        self.desk_waiting = 0                     # meetings waiting to be transcribed
        self.desk_count_timer = QTimer(self, interval=60000, timeout=self._desk_count)
        self.desk_count_timer.start()
        QTimer.singleShot(3000, self._desk_count)
        self.desk_secs = 0
        self.tray.messageClicked.connect(self._tray_message_clicked)
        self.desk_timer = QTimer(self, interval=5000, timeout=self._desk_poll)
        self.desk_timer.start()
        QTimer.singleShot(1500, self._desk_poll)

    def _desk_url(self) -> str:
        return (self.cfg.get("desk_recorder_url") or "").strip().rstrip("/")

    def _desk_target(self) -> str:
        """The base URL, with a .local host swapped for its IPv4 address. The Mac's resolver also
        asks for an IPv6 address the board never answers and waits ~5 s for it, so name lookups
        through Qt (or curl) time out; a plain IPv4 lookup comes back at once."""
        url = self._desk_url()
        q = QUrl(url)
        host = q.host()
        if not host.endswith(".local"):
            return url
        if host != self.desk_ip_for:
            self.desk_ip, self.desk_ip_for = "", host
        if not self.desk_ip:
            if not self.desk_resolving:
                self.desk_resolving = True

                def resolve():
                    try:
                        self.desk_ip = socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
                    except OSError:
                        pass
                    self.desk_resolving = False
                threading.Thread(target=resolve, daemon=True).start()
            return ""
        q.setHost(self.desk_ip)
        return q.toString().rstrip("/")

    def _desk_poll(self):
        if not self._desk_url():
            self.tray_desk.setVisible(False)
            return
        self.tray_desk.setVisible(True)
        url = self._desk_target()
        if self.desk_busy or not url:
            return
        req = QNetworkRequest(QUrl(url + "/status"))
        req.setTransferTimeout(4000)
        self.desk_busy = True
        reply = self.desk_net.get(req)
        reply.finished.connect(lambda r=reply: self._desk_reply(r))

    def _desk_reply(self, reply):
        self.desk_busy = False
        reply.deleteLater()
        try:
            if reply.error() != QNetworkReply.NetworkError.NoError:
                raise OSError(reply.errorString())
            st = json.loads(bytes(reply.readAll().data()).decode())
        except Exception:
            self.desk_fails += 1
            if self.desk_fails >= 3:
                self.desk_state = "not reachable"
                self._desk_labels()
                self.desk_ip = ""   # look the name up again (the board may have a new address)
            return
        self.desk_fails = 0
        # older firmware has no "fault": a bad card while enabled counts as one
        fault = bool(st.get("fault", st.get("card") != "ok" and st.get("enabled")))
        if fault != bool(self.desk_fault) and (self.desk_fault is not None or fault):
            if fault:
                self._notify("Desk recorder is NOT recording",
                             f"SD card {st.get('card')}. Conversations at the desk won't be saved "
                             "until the card is replaced. The board checks it again every 10 min.",
                             QSystemTrayIcon.Warning, ms=15000, kind="desk")
            else:
                self._notify("Desk recorder is listening again", "The SD card checks out.", ms=6000, kind="desk")
        self.desk_fault = fault
        if st.get("card") != "ok":
            self.desk_state = f"SD card {st.get('card')}"
        elif st.get("recording"):
            self.desk_state = f"recording {fmt_clock(st.get('current_s', 0))}"
        elif st.get("armed"):
            self.desk_state = "listening" + (" (fail-safe)" if str(st.get("mode", "")).startswith("fail-safe") else "")
        else:
            self.desk_state = "off hours" if st.get("enabled") else "off"
        self._desk_labels()
        cur = st.get("current") or ""
        if st.get("recording"):
            self.desk_secs = int(st.get("current_s", 0))
        kept = st.get("kept")
        if isinstance(kept, int):
            if self.desk_kept is not None and kept != self.desk_kept:
                QTimer.singleShot(500, self._desk_count)
            if (self.desk_kept is not None and kept > self.desk_kept and self.desk_seen
                    and self.cfg.get("desk_notify", True) and self.state == self.IDLE):
                self._notify("Desk conversation saved",
                             f"{fmt_clock(self.desk_secs)} on the desk recorder. Click to transcribe it.",
                             ms=8000, kind="desk")
            self.desk_kept = kept
        if st.get("recording") and cur and cur != self.desk_seen:
            self.desk_seen = cur
            # not while Meeting Scribe itself is recording: that conversation is already captured
            if self.cfg.get("desk_notify", True) and self.state == self.IDLE:
                self._notify("Desk conversation detected",
                             "The desk recorder is recording. Click to open the recordings.",
                             ms=8000, kind="desk")

    def desk_list(self, cb):
        """GET the board's /list; cb(parts) or cb(None, error)."""
        url = self._desk_target()
        if not url:
            cb(None, "Looking for the desk recorder…" if self._desk_url() else "No desk recorder set (Settings).")
            return
        req = QNetworkRequest(QUrl(url + "/list"))
        req.setTransferTimeout(15000)
        reply = self.desk_net.get(req)

        def done():
            reply.deleteLater()
            if reply.error() != QNetworkReply.NetworkError.NoError:
                cb(None, f"Desk recorder not reachable ({reply.errorString()}). "
                         "The Mac must be on the same network as the board.")
                return
            try:
                cb(json.loads(bytes(reply.readAll().data()).decode()))
            except ValueError:
                cb(None, "The desk recorder sent a bad list.")
        reply.finished.connect(done)

    def desk_delete(self, names: list[str], cb):
        """POST the board's /delete for each file, one at a time (it serves one request at a time);
        cb(failures) at the end. Also drops cached downloads of those files."""
        url = self._desk_target()
        if not url:
            cb([f"{n}: desk recorder not found" for n in names])
            return
        todo, failed = list(names), []

        def step():
            if not todo:
                cb(failed)
                return
            name = todo.pop(0)
            (DESK_CACHE / name).unlink(missing_ok=True)
            req = QNetworkRequest(QUrl(f"{url}/delete?name={name}"))
            req.setTransferTimeout(15000)
            req.setHeader(QNetworkRequest.ContentTypeHeader, "text/plain")
            reply = self.desk_net.post(req, b"")

            def done():
                reply.deleteLater()
                if reply.error() != QNetworkReply.NetworkError.NoError:
                    body = bytes(reply.readAll().data()).decode(errors="replace").strip()
                    failed.append(f"{name}: {body or reply.errorString()}")
                step()
            reply.finished.connect(done)
        step()

    def _desk_labels(self):
        n = self.desk_waiting
        self.tray_desk.setText(f"Desk Recordings: {n} to transcribe · {self.desk_state}" if n
                               else f"Desk Recordings: {self.desk_state}")
        label = f"Desk recordings ({n})" if n else "Desk recordings"
        if self.desk_fault:
            label += " · NOT RECORDING"
        self.desk_btn.setText(label)
        self.desk_btn.setStyleSheet("color: #d93025; font-weight: 600;" if self.desk_fault else "")
        self.desk_btn.setToolTip(f"Desk recorder: {self.desk_state}")

    def desk_set_waiting(self, parts: list[dict]):
        self.desk_waiting = len(desk_pending(desk_group(parts)))
        self._desk_labels()

    def _desk_count(self):
        if self._desk_url():
            self.desk_list(lambda parts, err="": parts is not None and self.desk_set_waiting(parts))

    def _desk_check_pending(self, tries: int = 6):
        """When the window opens, bring up Desk Recordings if meetings are waiting. Retries while the
        board doesn't answer (it may be rebooting, or the name still resolving)."""
        if (self.desk_dialog and self.desk_dialog.isVisible()) or not self.isVisible() or not self._desk_url():
            return

        def got(parts, err=""):
            if parts is None:
                if tries > 1:
                    QTimer.singleShot(5000, lambda: self._desk_check_pending(tries - 1))
                return
            self.desk_set_waiting(parts)
            if self.desk_waiting:
                self.open_desk_recordings()
        self.desk_list(got)

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(400, self._desk_check_pending)

    def desk_enqueue(self, groups: list[list[dict]]):
        have = {g[0]["name"] for g in self.desk_queue} | {self.desk_current}
        self.desk_queue += [g for g in groups if g[0]["name"] not in have]
        self._desk_next()

    def _desk_next(self):
        """Start the next queued desk meeting when Meeting Scribe is free."""
        if self.desk_current or not self.desk_queue or self.state != self.IDLE:
            return
        g = self.desk_queue.pop(0)
        base = self._desk_target()
        if not base:
            self.desk_queue.insert(0, g)
            return
        key = g[0]["name"]
        start = desk_start(key)
        names = [p["name"] for p in g]
        self.desk_current = key
        self.desk_downloading = True
        self.set_status(f"Downloading desk meeting ({len(names)} part{'s' if len(names) > 1 else ''})…")

        def fetch(progress):
            DESK_CACHE.mkdir(parents=True, exist_ok=True)
            for old in DESK_CACHE.glob("*.wav"):      # joined files are only needed until they are decoded
                if time.time() - old.stat().st_ctime > 86400:
                    old.unlink(missing_ok=True)
            dst = DESK_CACHE / f"{key[:-4]}.wav"
            with wave.open(str(dst), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(SR)
                for i, n in enumerate(names, 1):
                    progress(f"Downloading desk meeting, part {i} of {len(names)}…")
                    data = urllib.request.urlopen(f"{base}/file/{n}?dl", timeout=60).read()
                    with wave.open(io.BytesIO(data)) as w:
                        if w.getframerate() != SR or w.getnchannels() != 1:
                            raise RuntimeError(f"{n}: unexpected format")
                        out.writeframes(w.readframes(w.getnframes()))
            if start:
                os.utime(dst, (start.timestamp(), start.timestamp()))
            return dst

        def fetched(dst):
            self.desk_downloading = False
            if self.state != self.IDLE:   # a live recording started meanwhile: wait for it to finish
                self.desk_queue.insert(0, g)
                self.desk_current = ""
                self._desk_refresh_dialog()
                return
            ok = self.transcribe_file(dst, title="Desk meeting")
            if ok:
                desk_mark(DESK_DONE, key)
            else:
                self.set_status("Couldn't start transcribing the desk meeting (models missing?)")
                self.desk_queue.clear()
            self.desk_current = ""
            self._desk_refresh_dialog()

        def failed(e):
            self.desk_current = ""
            self.desk_downloading = False
            self.set_status(f"Desk meeting download failed: {e}")
            self._desk_refresh_dialog()
            QTimer.singleShot(1000, self._desk_next)

        job = Job(fetch)
        job.progress.connect(self.set_status)
        job.done.connect(fetched)
        job.failed.connect(failed)
        self._keep(job)
        job.start()
        self._desk_refresh_dialog()

    def _desk_refresh_dialog(self):
        if self.desk_dialog and self.desk_dialog.isVisible():
            self.desk_dialog.refresh()

    def open_desk_recordings(self):
        if not self.desk_dialog:
            self.desk_dialog = DeskDialog(self)
        self.desk_dialog.show()
        self.desk_dialog.raise_()
        self.desk_dialog.activateWindow()

    def open_desk_page(self):
        url = self._desk_target() or self._desk_url()
        if url:
            QDesktopServices.openUrl(QUrl(url + "/"))

    def open_settings(self):
        dlg = SettingsDialog(self.cfg, self)
        if dlg.exec() == QDialog.Accepted:
            self.cfg = dlg.result_config()
            save_config(self.cfg)
            self._sync_login_item()
            self.you_bar.label = self.cfg["your_name"][:6] or "You"
            self.you_bar.update()
            if self.state == self.IDLE:
                self._set_state(self.IDLE)

    def open_root(self):
        root = Path(self.cfg["save_dir"]).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(root)))

    def open_folder(self):
        if self.last_result:
            QDesktopServices.openUrl(QUrl.fromLocalFile(self.last_result["session"]))

    def copy_summary(self):
        if self.last_result and self.last_result.get("summary"):
            QGuiApplication.clipboard().setText(self.last_result["summary"])
            self.set_status("Summary copied as Markdown")

    def show_window(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def about(self):
        QMessageBox.about(self, APP_NAME, f"<b>{APP_NAME}</b> {VERSION}<br><br>Records your microphone and the "
                          "Mac's audio, transcribes on this Mac with whisper.cpp, and summarizes with Claude Code. It also "
                          "summarizes email threads you paste in.")

    def closeEvent(self, e):
        if self.really_quit:
            e.accept()
            return
        e.ignore()
        self.hide()
        if not self.hide_tip_shown:
            self.hide_tip_shown = True
            self._notify(APP_NAME, "Still running in the menu bar. ⌃⌥⌘R records, ⌃⌥⌘P records in person.",
                                  QSystemTrayIcon.NoIcon, 4000)


def make_app_icon() -> QIcon:
    p = RESOURCES / "AppIcon.png"
    if p.exists():
        return QIcon(str(p))
    local = Path(__file__).resolve().parent / "AppIcon.png"
    return QIcon(str(local)) if local.exists() else QIcon()


def main():
    if len(sys.argv) >= 4 and sys.argv[1] == "--diarize":
        _diarize_cli(sys.argv[2], int(sys.argv[3]))
        return
    try:
        from AppKit import NSBundle
        NSBundle.mainBundle().infoDictionary()["CFBundleName"] = APP_NAME
    except Exception:
        pass
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    icon = make_app_icon()
    app.setWindowIcon(icon)
    SUPPORT.mkdir(parents=True, exist_ok=True)
    win = MainWindow(icon)
    if "--background" not in sys.argv:
        win.show()

    def activated(state):   # Dock icon / Finder open while the window is hidden → show it
        if state == Qt.ApplicationActive and not win.isVisible() and not QApplication.activeModalWidget():
            win.show_window()
    app.applicationStateChanged.connect(activated)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
