"""Extract > Compare Two Runs (app.compare): pick run A and run B, and the window with the comparison."""
from __future__ import annotations

import os

from PySide6.QtCore import QSettings, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFont, QPixmap
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from . import compare


class CompareDialog(QDialog):
    def __init__(self, project_root: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Compare two runs")
        self.resize(820, 330)
        self._qs = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        self._runs = compare.project_runs(project_root)
        lay = QVBoxLayout(self)
        intro = QLabel(
            "Compares two runs of the same kind, e.g. two layouts of a board, the board before and after a change, "
            "two operating points or two cooling cases. It reads only their saved results; nothing is computed "
            "again and nothing in the runs is changed.\n"
            "Kinds: operating point (losses, per net, layer and part; currents; J; voltage drop), board temperature "
            "(per layer and part; where the heat goes), R, L extraction or board model (port R and L; named loop "
            "inductances) and conducted emissions (per band, line and detector).")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self.cb_a, self.cb_b = QComboBox(), QComboBox()
        for cb in (self.cb_a, self.cb_b):
            cb.setMinimumWidth(560)
            for kind, run, label in self._runs:
                cb.addItem(f"{label}   [{compare.KIND_NAME[kind]}]", run)
        for cb, key, title in ((self.cb_a, "compare/a", "A"), (self.cb_b, "compare/b", "B")):
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.addWidget(cb, 1)
            bt = QPushButton("Browse...")
            bt.clicked.connect(lambda _=False, c=cb: self._browse(c))
            h.addWidget(bt)
            form.addRow(f"Run {title}:", row)
            last = self._qs.value(key, "")
            if last and os.path.isdir(last):
                self._select(cb, last)
        if not self._qs.value("compare/a", "") and len(self._runs) >= 2:
            # B the newest run, A the newest other run of the same kind
            kb, rb, _ = self._runs[0]
            self._select(self.cb_b, rb)
            other = [r for k, r, _ in self._runs[1:] if k == kb]
            if other:
                self._select(self.cb_a, other[0])
        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText("<A>_vs_<B>")
        self.ed_name.setToolTip("Name of the comparison's folder (Compare\\<name> in the project)")
        form.addRow("Name:", self.ed_name)
        lay.addLayout(form)
        self.lb_state = QLabel()
        self.lb_state.setWordWrap(True)
        lay.addWidget(self.lb_state)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self._ok = bb.button(QDialogButtonBox.Ok)
        self._ok.setText("Compare")
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.cb_a.currentIndexChanged.connect(self._check)
        self.cb_b.currentIndexChanged.connect(self._check)
        self._check()

    def _select(self, cb, run):
        for i in range(cb.count()):
            if os.path.normcase(os.path.normpath(cb.itemData(i))) == os.path.normcase(os.path.normpath(run)):
                cb.setCurrentIndex(i)
                return
        kind, run, label = compare.detect(run)
        if kind:
            cb.addItem(f"{run}   [{compare.KIND_NAME[kind]}]", run)
            cb.setCurrentIndex(cb.count() - 1)

    def _browse(self, cb):
        start = cb.currentData() or ""
        d = QFileDialog.getExistingDirectory(self, "Run folder (or its Results folder)", start)
        if not d:
            return
        kind, run, _ = compare.detect(d)
        if not kind:
            self.lb_state.setText(f"<span style='color:#b00020'>No result found in {d}: choose the folder of a "
                                  "Losses run, a Thermal case, an R, L or board model run, or an EMI run.</span>")
            return
        self._select(cb, run)
        self._check()

    def _check(self):
        a, b = self.cb_a.currentData(), self.cb_b.currentData()
        ok = False
        if not a or not b:
            msg = "Choose two runs (Browse... for runs outside the project)."
        else:
            ka, kb = compare.detect(a)[0], compare.detect(b)[0]
            if os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)):
                msg = "<span style='color:#b00020'>A and B are the same run.</span>"
            elif ka != kb:
                msg = (f"<span style='color:#b00020'>A is {compare.KIND_NAME.get(ka, '?')}, B is "
                       f"{compare.KIND_NAME.get(kb, '?')}: only runs of the same kind can be compared.</span>")
            else:
                ok = True
                msg = f"Both are {compare.KIND_NAME[ka]} runs. The table gives A, B, B - A and the change in %."
        self.lb_state.setText(msg)
        self._ok.setEnabled(ok)

    def _accept(self):
        self._qs.setValue("compare/a", self.cb_a.currentData())
        self._qs.setValue("compare/b", self.cb_b.currentData())
        self.accept()

    def runs(self) -> tuple:
        return self.cb_a.currentData(), self.cb_b.currentData(), self.ed_name.text().strip()


class CompareResultDialog(QDialog):
    def __init__(self, result: dict, parent=None):
        super().__init__(parent)
        out = result["out_dir"]
        self.setWindowTitle(f"Comparison: {os.path.basename(out)}")
        self.resize(1200, 920)
        lay = QVBoxLayout(self)
        if result.get("png") and os.path.isfile(result["png"]):
            pic = QLabel()
            pic.setPixmap(QPixmap(result["png"]).scaledToWidth(1140, Qt.SmoothTransformation))
            sa = QScrollArea()
            sa.setWidget(pic)
            sa.setWidgetResizable(True)
            lay.addWidget(sa, 3)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setFont(QFont("Consolas", 9))
        txt.setLineWrapMode(QPlainTextEdit.NoWrap)
        txt.setPlainText(result["text"] + f"\nWritten to {out} (compare.txt, compare.csv, compare.png)")
        lay.addWidget(txt, 3)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bo = bb.addButton("Open the folder", QDialogButtonBox.ActionRole)
        bo.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(out)))
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
