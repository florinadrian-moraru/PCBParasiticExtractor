"""Dialog: PDF report of an operating-point result folder (app.op_report_pdf), with a check box per section,
optional result folders to compare with, a title and free notes."""
from __future__ import annotations

import os

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QPlainTextEdit, QPushButton, QVBoxLayout,
)

from .op_report_pdf import SECTIONS

_DEFAULT_OFF = {"comparison"}          # only meaningful with folders to compare


class ReportDialog(QDialog):
    def __init__(self, folder: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Operating-point report (PDF)")
        self.resize(640, 640)
        st = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        saved = st.value("report/sections", None)
        saved = set(saved.split(",")) if isinstance(saved, str) and saved else None
        lay = QVBoxLayout(self)

        form = QFormLayout()
        row = QHBoxLayout()
        self.folder = QLineEdit(folder)
        self.folder.setToolTip("The folder of an operating-point run: Losses\\<run> in a project (case.json, Results\\).")
        b = QPushButton("Browse...")
        b.clicked.connect(self._browse)
        row.addWidget(self.folder, 1)
        row.addWidget(b)
        form.addRow("Result folder", row)
        self.title = QLineEdit()
        self.title.setPlaceholderText("default: <nets>: copper loss at the operating point")
        form.addRow("Title", self.title)
        lay.addLayout(form)

        box = QGroupBox("Include")
        g = QGridLayout(box)
        self.checks = {}
        for i, (key, text) in enumerate(SECTIONS):
            cb = QCheckBox(text)
            cb.setChecked((key in saved) if saved is not None else key not in _DEFAULT_OFF)
            self.checks[key] = cb
            g.addWidget(cb, i // 2, i % 2)
        allrow = QHBoxLayout()
        for txt, val in (("All", True), ("None", False)):
            bb = QPushButton(txt)
            bb.clicked.connect(lambda _=False, v=val: [c.setChecked(v) for c in self.checks.values()])
            allrow.addWidget(bb)
        allrow.addStretch(1)
        g.addLayout(allrow, (len(SECTIONS) + 1) // 2, 0, 1, 2)
        lay.addWidget(box)

        cbox = QGroupBox("Compare with other result folders (for the 'Comparison' section)")
        cl = QVBoxLayout(cbox)
        self.compare = QListWidget()
        self.compare.setMaximumHeight(90)
        cl.addWidget(self.compare)
        crow = QHBoxLayout()
        add = QPushButton("Add folder...")
        add.clicked.connect(self._add_compare)
        rem = QPushButton("Remove")
        rem.clicked.connect(lambda: [self.compare.takeItem(self.compare.row(it)) for it in self.compare.selectedItems()])
        crow.addWidget(add)
        crow.addWidget(rem)
        crow.addStretch(1)
        cl.addLayout(crow)
        lay.addWidget(cbox)

        lay.addWidget(QLabel("Notes (printed under the title):"))
        self.notes = QPlainTextEdit()
        self.notes.setMaximumHeight(70)
        lay.addWidget(self.notes)
        orow = QHBoxLayout()
        self.out = QLineEdit()
        self.out.setPlaceholderText("default: Reports\\<run>.pdf in the project (report.pdf in the run folder otherwise)")
        ob = QPushButton("Save as...")
        ob.clicked.connect(self._browse_out)
        orow.addWidget(QLabel("PDF"))
        orow.addWidget(self.out, 1)
        orow.addWidget(ob)
        lay.addLayout(orow)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Generate")
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.msg = QLabel("")
        self.msg.setStyleSheet("color: #b00;")
        lay.addWidget(self.msg)

    def _browse(self):
        p = QFileDialog.getExistingDirectory(self, "Operating-point result folder", self.folder.text())
        if p:
            self.folder.setText(p)

    def _add_compare(self):
        p = QFileDialog.getExistingDirectory(self, "Result folder to compare with",
                                             os.path.dirname(self.folder.text()))
        if p:
            self.compare.addItem(p)
            self.checks["comparison"].setChecked(True)

    def _browse_out(self):
        from .layout import report_paths
        p, _ = QFileDialog.getSaveFileName(self, "Report PDF", self.out.text() or
                                           report_paths(self.folder.text())[0], "PDF (*.pdf)")
        if p:
            self.out.setText(p)

    def _accept(self):
        f = self.folder.text().strip()
        from .layout import is_op_run
        if not is_op_run(f):
            self.msg.setText("That folder has no Results\\op_summary.json: choose the folder of a finished "
                             "operating-point run (Losses\\<run> in a project).")
            return
        if not self.sections():
            self.msg.setText("Tick at least one section.")
            return
        QSettings("PCBParasiticExtractor", "PCBParasiticExtractor").setValue("report/sections", ",".join(self.sections()))
        self.accept()

    def sections(self) -> list:
        return [k for k, _ in SECTIONS if self.checks[k].isChecked()]

    def args(self) -> list:
        a = [self.folder.text().strip(), "--sections", ",".join(self.sections())]
        comp = [self.compare.item(i).text() for i in range(self.compare.count())]
        if comp:
            a += ["--compare"] + comp
        if self.title.text().strip():
            a += ["--title", self.title.text().strip()]
        if self.notes.toPlainText().strip():
            a += ["--notes", self.notes.toPlainText().strip()]
        if self.out.text().strip():
            a += ["--out", self.out.text().strip()]
        return a
