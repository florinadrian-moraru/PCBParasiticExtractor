"""Settings of SPICE > Copper Capacitance for a Board Model (app.board_cap)."""
from __future__ import annotations

import os

from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget)

from . import board_cap
from .msgbox import MessageBox as QMessageBox


class BoardCapDialog(QDialog):
    def __init__(self, run_dir: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Copper capacitance for a board model (Elmer)")
        self.resize(720, 360)
        lay = QVBoxLayout(self)
        intro = QLabel(
            "Adds the capacitance between the nets' copper to a finished board model: Elmer solves the "
            "electrostatics of all nets of the board, each net pair's capacitance is split over the two nets' pins "
            "where their copper meets, and the board model is written again with the capacitors between its pins "
            "(<run>_C.lib, <run>_compact_C.lib, same pins, subcircuit <NAME>_C). The board model itself is not "
            "changed. With the capacitance the model holds up to the board's first resonances (about 200 MHz on "
            "a board of a few centimetres), if the board model was extracted up to such a frequency.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self.run = QLineEdit(run_dir)
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self.run, 1)
        b = QPushButton("Browse...")
        b.setAutoDefault(False)
        b.clicked.connect(self._browse)
        h.addWidget(b)
        form.addRow("Board model run:", row)
        self.h = QDoubleSpinBox()
        self.h.setRange(0.05, 2.0)
        self.h.setSingleStep(0.05)
        self.h.setDecimals(2)
        self.h.setSuffix(" mm")
        self.h.setValue(board_cap.H_DEFAULT_MM)
        self.h.setToolTip("Size of the elements next to the copper (quadratic tetrahedra); the mesh grows slowly away "
                          "from it. Finer is more accurate (finite elements overestimate capacitance) and slower: "
                          "half the size takes about four to five times the memory and time.")
        form.addRow("Mesh cell next to the copper:", self.h)
        self.check = QCheckBox("Check the mesh: a first solve at twice the cell size (about a third more time); "
                               "the report says how much the figures changed")
        self.check.setChecked(True)
        form.addRow("", self.check)
        lay.addLayout(form)
        note = QLabel("The board must be the one open in the application (its copper is meshed). Elmer: the folder "
                      "set with Extract > Set Elmer Bin Directory, or C:\\Program Files\\Elmer 9.0-Release.")
        note.setWordWrap(True)
        lay.addWidget(note)
        lay.addStretch(1)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Run")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _browse(self):
        d = QFileDialog.getExistingDirectory(self, "Board model run folder", self.run.text() or "")
        if d:
            self.run.setText(os.path.normpath(d))

    def _ok(self):
        try:
            board_cap.load_case(self.run.text().strip())
        except (board_cap.BoardCapError, OSError, ValueError, KeyError) as exc:
            QMessageBox.information(self, "Not a board model run", str(exc))
            return
        self.accept()

    def config(self) -> dict:
        return {"board_run": os.path.normpath(self.run.text().strip()), "h_mm": self.h.value(),
                "check": self.check.isChecked(), "model": "model.pkl"}
