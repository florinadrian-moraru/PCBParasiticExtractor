"""Signs of life while a solver runs in another process: a spinning gear, the elapsed time, the CPU and memory
the solver process (and its workers) use right now, and how long ago it last printed something.

  ActivityStrip(parent)       a row to put in any dialog; .attach(pid) to follow a process, .stop() at the end
  BusyDialog(text, cancel)    a small window with the strip, used where a QProgressDialog(0, 0) was used before
                              (same calls: setLabelText, wasCanceled, show, close)

The gear turns from a QTimer, so it keeps turning as long as the GUI's event loop runs (a dialog's exec(), or
a loop calling QApplication.processEvents()). CPU / memory come from psutil (the whole process tree: PyPEEC's
parallel sweeps and ElmerSolver run as child processes); without psutil only the time is shown."""
from __future__ import annotations

import math
import time

from PySide6.QtCore import QElapsedTimer, QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QProgressBar, QSizePolicy,
                               QVBoxLayout, QWidget)

try:
    import psutil
except ImportError:                                    # optional: then only the elapsed time is shown
    psutil = None


def _gear_path(r_out: float, r_in: float, r_hole: float, teeth: int = 8) -> QPainterPath:
    p = QPainterPath()
    n = teeth * 4
    for i in range(n):
        a0 = 2 * math.pi * i / n
        r = r_out if i % 4 in (1, 2) else r_in
        pt = QPointF(r * math.cos(a0), r * math.sin(a0))
        if i == 0:
            p.moveTo(pt)
        else:
            p.lineTo(pt)
    p.closeSubpath()
    hole = QPainterPath()
    hole.addEllipse(QPointF(0, 0), r_hole, r_hole)
    return p.subtracted(hole)


class GearSpinner(QWidget):
    """A gear that turns while running; grey and still when stopped."""

    def __init__(self, size: int = 28, parent=None):
        super().__init__(parent)
        self._size = size
        self._angle = 0.0
        self._running = False
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)
        self._clock = QElapsedTimer()

    def sizeHint(self):
        return QSize(self._size, self._size)

    def start(self):
        self._running = True
        self._clock.start()
        self._timer.start()
        self.update()

    def stop(self):
        self._running = False
        self._timer.stop()
        self.update()

    def _tick(self):
        # angle from the clock, not from the tick count: when the event loop is busy for a moment the gear
        # jumps to where it should be instead of slowing down
        self._angle = (self._clock.elapsed() * 0.18) % 360.0
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = min(self.width(), self.height())
        p.translate(self.width() / 2, self.height() / 2)
        p.scale(s / 2 / 12.0, s / 2 / 12.0)           # draw in a +-12 box
        col = self.palette().color(QPalette.Highlight) if self._running else QColor("#8a8a8a")
        p.rotate(self._angle)
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        p.drawPath(_gear_path(11.5, 8.6, 3.4, 8))
        p.end()


def _fmt_time(s: float) -> str:
    s = int(s)
    return f"{s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:d}:{s % 60:02d}"


class ActivityStrip(QWidget):
    """Gear + 'running 3:12 · CPU 640 % (16 cores) · 4.2 GB · last output 5 s ago'."""

    def __init__(self, parent=None, text: str = "Running"):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.gear = GearSpinner(26, self)
        self.label = QLabel("")
        self.label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.gear)
        lay.addWidget(self.label, 1)
        self._text = text
        self._t0 = time.monotonic()
        self._last_out = None
        self._pid = None
        self._procs = {}
        self._ncpu = (psutil.cpu_count() if psutil else None) or 1
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh)
        self.gear.start()
        self._timer.start()
        self._refresh()

    def attach(self, pid: int):
        """Follow this process and its children (CPU, memory)."""
        self._pid = int(pid) if pid else None
        self._procs = {}

    def output_seen(self):
        """Call when the process printed something."""
        self._last_out = time.monotonic()

    def set_text(self, text: str):
        self._text = text
        self._refresh()

    def stop(self, text: str = None):
        self._timer.stop()
        self.gear.stop()
        if text is not None:
            self._text = text
        self._refresh(final=True)

    def _usage(self):
        if psutil is None or not self._pid:
            return None
        try:
            root = psutil.Process(self._pid)
            tree = [root] + root.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None
        cpu = rss = 0.0
        alive = {}
        for pr in tree:
            try:
                old = self._procs.get(pr.pid)
                pr = old or pr
                c = pr.cpu_percent(None)                # 0.0 on the first call: primes the counter
                rss += pr.memory_info().rss
                cpu += c
                alive[pr.pid] = pr
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        self._procs = alive
        return cpu, rss / 1e9, len(alive)

    def _refresh(self, final: bool = False):
        el = time.monotonic() - self._t0
        parts = [f"{self._text} {_fmt_time(el)}"]
        if not final:
            u = self._usage()
            if u is not None:
                cpu, gb, n = u
                parts.append(f"CPU {cpu / self._ncpu:.0f} % of {self._ncpu} cores")
                parts.append(f"{gb:.1f} GB in {n} process{'es' if n != 1 else ''}")
            if self._last_out is not None:
                q = time.monotonic() - self._last_out
                if q >= 5:
                    parts.append(f"last output {_fmt_time(q)} ago")
        self.label.setText("  ·  ".join(parts))


class BusyDialog(QDialog):
    """Stand-in for QProgressDialog(text, cancel, 0, 0): a label, the activity strip and an optional
    Stop / Cancel button."""

    def __init__(self, text: str, cancel_text: str = None, parent=None, title: str = "Working"):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModal)
        self.setMinimumWidth(560)
        self._canceled = False
        self._finished = False
        lay = QVBoxLayout(self)
        self.text = QLabel(text)
        self.text.setWordWrap(True)
        lay.addWidget(self.text)
        self.bar = QProgressBar(self)                  # shown once the job reports progress (set_progress)
        self.bar.setRange(0, 1000)
        self.bar.setFormat("%p %")
        self.bar.hide()
        lay.addWidget(self.bar)
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.hide()
        lay.addWidget(self.detail)
        self.strip = ActivityStrip(self)
        lay.addWidget(self.strip)
        if cancel_text:
            bb = QDialogButtonBox()
            b = bb.addButton(cancel_text, QDialogButtonBox.RejectRole)
            b.clicked.connect(self._cancel)
            lay.addWidget(bb)

    def _cancel(self):
        self._canceled = True

    def reject(self):
        # Esc / the window's X while the job runs: the same as the Stop button (the caller stops the job and
        # closes this window). Once close() was called, really close: QDialog routes close() through reject(),
        # and a reject() that only set the flag kept the finished window on screen, blocking the main window.
        if self._finished:
            super().reject()
        else:
            self._canceled = True

    def wasCanceled(self) -> bool:
        return self._canceled

    def setLabelText(self, text: str):
        self.text.setText(text)

    def set_progress(self, frac: float, detail: str = None):
        """Overall progress 0..1 (never goes back) and an optional line of detail under the bar."""
        self.bar.show()
        self.bar.setValue(max(self.bar.value(), int(round(1000 * min(max(frac, 0.0), 1.0)))))
        if detail is not None:
            self.detail.setText(detail)
            self.detail.show()

    def attach(self, pid: int):
        self.strip.attach(pid)

    def output_seen(self):
        self.strip.output_seen()

    def close(self):
        self._finished = True
        self.strip.stop()
        super().reject()                               # hide + end the modal state
        return super().close()
