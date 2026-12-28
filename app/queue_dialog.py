"""Extract > Run Queue...: the queued runs of the project (app.run_queue), start / remove, and the summary."""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout,
)

from . import run_queue as rq


def queue_path(project_root: str) -> str:
    return os.path.join(project_root, "queue.json")


def ask_queue(parent, what: str, project_root: str) -> bool:
    """True when the user wants to add the run to the queue instead of running it now."""
    return ask_run_mode(parent, what, project_root) == "queue"


def ask_run_mode(parent, what: str, project_root: str, sweep: bool = False) -> str:
    """'now', 'queue' or (sweep True) 'sweep': the run once per value of a parameter (app.sweep), queued.
    Cancel raises KeyboardInterrupt."""
    if not project_root:
        return "now"
    from .msgbox import MessageBox
    box = MessageBox(parent)
    box.setWindowTitle(what)
    n = sum(1 for j in rq.load(queue_path(project_root))["jobs"] if j.get("status") == "queued")
    box.setText(f"Run it now, or add it to the project's run queue ({n} queued)?")
    box.setInformativeText("The queue runs its jobs one after the other, each when enough memory is free, and "
                           "writes one summary of all of them (Extract > Run Queue...)."
                           + ("\n\nParameter sweep: the same run once per value of one parameter (copper or "
                              "dielectric thickness, parts left out, copper temperature), all queued." if sweep
                              else ""))
    now = box.addButton("Run now", MessageBox.AcceptRole)
    later = box.addButton("Add to the queue", MessageBox.ActionRole)
    sw = box.addButton("Parameter sweep...", MessageBox.ActionRole) if sweep else None
    box.addButton(MessageBox.Cancel)
    box.exec()
    if box.clickedButton() is later:
        return "queue"
    if box.clickedButton() is now:
        return "now"
    if sw is not None and box.clickedButton() is sw:
        return "sweep"
    raise KeyboardInterrupt                                # cancelled: the caller stops


class QueueDialog(QDialog):
    def __init__(self, project_root: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Run queue")
        self.resize(980, 420)
        self.path = queue_path(project_root)
        lay = QVBoxLayout(self)
        self.info = QLabel("")
        self.info.setWordWrap(True)
        lay.addWidget(self.info)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Job", "Kind", "Status", "Memory (GB)", "Started / finished", "Result"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.b_start = QPushButton("Start the queue")
        self.b_start.setToolTip("Runs in its own process: it goes on when this window or the application is closed.")
        self.b_start.clicked.connect(self._start)
        b_rem = QPushButton("Remove selected (queued only)")
        b_rem.clicked.connect(self._remove)
        b_clear = QPushButton("Clear finished")
        b_clear.clicked.connect(self._clear)
        b_sum = QPushButton("Open the last summary")
        b_sum.clicked.connect(self._open_summary)
        b_close = QPushButton("Close")
        b_close.clicked.connect(self.accept)
        for b in (self.b_start, b_rem, b_clear, b_sum):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(b_close)
        lay.addLayout(row)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(5000)
        self._refresh()

    def _running(self) -> bool:
        lock = self.path + ".running"
        if not os.path.exists(lock):
            return False
        try:
            import psutil
            with open(lock) as fh:
                return psutil.pid_exists(int(fh.read().strip() or 0))
        except (OSError, ValueError, ImportError):
            return True

    def _refresh(self):
        q = rq.load(self.path)
        jobs = q["jobs"]
        self.table.setRowCount(len(jobs))
        for r, j in enumerate(jobs):
            res = j.get("result") or {}
            bits = []
            for key, fmt in (("copper_W", "copper {:.3f} W"), ("parts_W", "parts {:.3f} W"),
                             ("t_max_c", "hottest {:.1f} °C"), ("part_max_c", "hottest part {:.1f} °C")):
                if res.get(key) is not None:
                    bits.append(fmt.format(res[key]))
            if res.get("message") and not bits:
                bits.append(res["message"])
            vals = [j.get("label", ""), j["kind"], j.get("status", ""), f"{j.get('need_gb', '')}",
                    f"{j.get('started', '')} / {j.get('finished', '')}".strip(" /"), ", ".join(bits)]
            for c, v in enumerate(vals):
                self.table.setItem(r, c, QTableWidgetItem(str(v)))
        self.table.resizeColumnsToContents()
        run = self._running()
        nq = sum(1 for j in jobs if j.get("status") == "queued")
        self.b_start.setEnabled(not run and nq > 0)
        self.info.setText(f"{self.path}: {len(jobs)} job(s), {nq} queued. "
                          + ("The queue is RUNNING (its log: queue.log in the project folder)." if run else
                             "Not running.")
                          + " Jobs run one at a time; each waits until its memory is free.")

    def _start(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        log = os.path.join(os.path.dirname(self.path), "queue.log")
        # detached, so that it survives this window and the application; output to queue.log
        py = sys.executable
        cmd = f'"{py}" -u -m app.run_queue "{self.path}" >> "{log}" 2>&1'
        ok = QProcess.startDetached("cmd.exe", ["/c", cmd], here)
        ok = ok[0] if isinstance(ok, tuple) else ok
        self.info.setText("Started." if ok else "Could not start the queue process.")
        QTimer.singleShot(1500, self._refresh)

    def _selected_ids(self):
        jobs = rq.load(self.path)["jobs"]
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [jobs[r]["id"] for r in rows if r < len(jobs)]

    def _remove(self):
        ids = set(self._selected_ids())
        q = rq.load(self.path)
        q["jobs"] = [j for j in q["jobs"] if not (j["id"] in ids and j.get("status") == "queued")]
        rq.save(self.path, q)
        self._refresh()

    def _clear(self):
        q = rq.load(self.path)
        q["jobs"] = [j for j in q["jobs"] if j.get("status") in ("queued", "running")]
        rq.save(self.path, q)
        self._refresh()

    def _open_summary(self):
        from .layout import kind_dir
        d = kind_dir(os.path.dirname(self.path), "reports")
        files = sorted((f for f in os.listdir(d) if f.startswith("queue_") and f.endswith(".txt")),
                       key=lambda f: os.path.getmtime(os.path.join(d, f))) if os.path.isdir(d) else []
        if files:
            os.startfile(os.path.join(d, files[-1]))
        else:
            self.info.setText("No queue summary yet (written when the queue has finished).")
