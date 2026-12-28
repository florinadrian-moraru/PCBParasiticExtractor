"""SPICE > Board-Ready QSpice Schematic: the dialog around app.qsch_board.

The user picks the board model (its .lib) and the circuit's schematic; the dialog reads both, proposes the
schematic pin of every terminal of the board (from the currents the loss run gave the terminals, else by
name), lets the user change any of them, and writes the new schematic next to the original, after QSpice's
netlist of it has passed the check."""
import glob
import json
import os

from PySide6.QtCore import QSettings, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from . import board_cap, board_compact, layout, qsch_board
from .msgbox import MessageBox as QMessageBox


def newest_board_lib(project_root: str) -> str:
    """The .lib of the newest board model run in the project's SPICE folder ('' if none)."""
    if not project_root:
        return ""
    base = os.path.join(project_root, layout.FOLDERS["spice"])
    for r in layout.list_runs(project_root, "spice"):
        if not os.path.isfile(os.path.join(base, r, "board_pins.txt")):
            continue
        libs = [p for p in glob.glob(os.path.join(base, r, "*.lib")) if not board_cap.is_c_lib(p)]
        full = [p for p in libs if not p.endswith("_compact.lib")]
        if full or libs:                                   # a compact-only run has its _compact.lib alone
            return (full or libs)[0]
    return ""


def saved_mapping(project_root: str) -> tuple:
    """({terminal: (column, sign)}, waveform file) from the newest loss run that kept them ({}, '' if none)."""
    if not project_root:
        return {}, ""
    base = os.path.join(project_root, layout.FOLDERS["losses"])
    for r in layout.list_runs(project_root, "losses"):
        try:
            with open(os.path.join(base, r, "case.json")) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if meta.get("op_mapping"):
            return {t: (c, s) for t, (c, s) in meta["op_mapping"].items()}, meta.get("op_source", "")
    return {}, ""


class BoardSchematicDialog(QDialog):
    def __init__(self, project_root: str, last_source: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Board-ready QSpice schematic")
        self.resize(900, 720)
        self._qs = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        self._prep = None
        self._mapping, src = saved_mapping(project_root)
        src = src or last_source
        lay = QVBoxLayout(self)
        intro = QLabel(
            "A copy of the circuit's schematic with the board model in it: every connection the board's copper "
            "carries goes through the board's pins, with net labels named like them. The schematic itself is "
            "not changed; the copy is written next to it.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        form = QFormLayout()
        self.lib = QLineEdit(newest_board_lib(project_root))
        self.qsch = QLineEdit(self._guess_qsch(src))
        for w, filt, cap in ((self.lib, "Board model (*.lib)", "Board model"),
                             (self.qsch, "QSpice schematic (*.qsch)", "Circuit schematic")):
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.addWidget(w, 1)
            b = QPushButton("Browse...")
            b.setAutoDefault(False)
            b.clicked.connect(lambda _=False, w=w, f=filt: self._browse(w, f))
            h.addWidget(b)
            form.addRow(cap + ":", row)
        self.kind = QComboBox()
        self.kind.addItems(["Compact (fast: DC resistance + high-frequency inductance)",
                            "Full (follows the extracted impedance over the sweep; many times slower)"])
        self.kind.setToolTip("Both have the same pins. The compact one runs a converter simulation one to two orders "
                             "faster with the same switching behaviour, ripple and efficiency; the full one also "
                             "has the skin and proximity effect between the ends of the sweep. A finished run without "
                             "the compact version gets it now, from its Zc.mat.")
        self.kind.currentIndexChanged.connect(lambda *_: self._invalidate())
        form.addRow("Board model version:", self.kind)
        self.with_c = QCheckBox("With the copper capacitance (the _C version from SPICE > Copper Capacitance for a "
                                "Board Model)")
        self.with_c.setToolTip("The same board model with the capacitance between the nets' copper (Elmer) between "
                               "its pins: for switching edges, ringing and EMI up to the board's first resonances.")
        self.with_c.toggled.connect(lambda *_: self._invalidate())
        form.addRow("", self.with_c)
        self.lib.textChanged.connect(lambda *_: self._c_available())
        self.kind.currentIndexChanged.connect(lambda *_: self._c_available())
        self._c_available()
        lay.addLayout(form)
        self.read_btn = QPushButton("Read the schematic and the board model")
        self.read_btn.setAutoDefault(False)
        self.read_btn.clicked.connect(self._read)
        lay.addWidget(self.read_btn)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Board terminal", "Board net", "Connects to the schematic pin"])
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table, 2)
        self.info = QPlainTextEdit()
        self.info.setReadOnly(True)
        lay.addWidget(self.info, 1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Close)
        self.write_btn = self.buttons.addButton("Write the schematic", QDialogButtonBox.AcceptRole)
        self.write_btn.setEnabled(False)
        self.write_btn.clicked.connect(self._write)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        if self.lib.text() and self.qsch.text():
            self._read()

    def _guess_qsch(self, src: str) -> str:
        last = self._qs.value("board_qsch/last", "") or ""
        if src:
            cand = os.path.splitext(src)[0] + ".qsch"          # the schematic the waveforms came from
            if os.path.isfile(cand):
                return cand
        return last if os.path.isfile(last) else ""

    def _c_available(self):
        """The capacitance option is offered when the run has a _C version of the board model."""
        lib = self.lib.text().strip()
        run = os.path.dirname(lib) if lib else ""
        has = bool(run) and any(os.path.isfile(board_cap.c_path(p)) for p in board_cap.board_libs(run))
        self.with_c.setEnabled(has)
        if not has:
            self.with_c.setChecked(False)

    def _invalidate(self):
        self._prep = None
        self.write_btn.setEnabled(False)

    def _browse(self, w: QLineEdit, filt: str):
        p, _ = QFileDialog.getOpenFileName(self, "Choose", os.path.dirname(w.text()) or "", filt)
        if p:
            p = os.path.normpath(p)
            if w is self.lib and board_cap.is_c_lib(p):             # a _C version: its board model, ticked
                p = board_cap.base_path(p)
                w.setText(p)
                self.with_c.setChecked(True)
            if w is self.lib and p.endswith("_compact.lib"):
                self.kind.setCurrentIndex(0)
                if os.path.isfile(board_compact.full_path(p)):      # else a compact-only run: keep it
                    p = board_compact.full_path(p)
            w.setText(p)
            self._invalidate()

    def _lib_to_use(self, lib: str) -> str:
        """The chosen version's .lib (with the capacitance: its _C version)."""
        x = self._base_lib(lib)
        if not self.with_c.isChecked():
            return x
        c = board_cap.c_path(x)
        if not os.path.isfile(c):
            raise board_compact.CompactError(
                f"{os.path.basename(c)} is not there: the copper capacitance was added before this version of the "
                f"board model existed. Run SPICE > Copper Capacitance for a Board Model again, or choose the "
                f"other version.")
        return c

    def _base_lib(self, lib: str) -> str:
        """The chosen version's .lib; the compact one is made from the run's Zc.mat when it is missing."""
        if lib.endswith("_compact.lib") and not os.path.isfile(board_compact.full_path(lib)):
            if self.kind.currentIndex() == 1:
                raise board_compact.CompactError(
                    "This board model run made the compact version only (two frequencies): there is no full "
                    "model. Choose Compact, or run the board model again without 'Compact model only'.")
            return lib
        if self.kind.currentIndex() == 1:
            return lib
        c = board_compact.compact_path(lib)
        if not os.path.isfile(c):
            board_compact.write_from_lib(lib)
        return c

    def _read(self):
        lib, qsch = self.lib.text().strip(), self.qsch.text().strip()
        if not os.path.isfile(lib) or not os.path.isfile(qsch):
            QMessageBox.information(self, "Choose the files", "Choose the board model (.lib) and the schematic (.qsch).")
            return
        try:
            self._prep = qsch_board.prepare(qsch, self._lib_to_use(lib))
        except (qsch_board.SchematicError, board_compact.CompactError, OSError, ValueError) as exc:
            self._prep = None
            self.write_btn.setEnabled(False)
            QMessageBox.critical(self, "Cannot read", str(exc))
            return
        self._qs.setValue("board_qsch/last", qsch)
        p = self._prep
        sugg = qsch_board.suggest(p["d"], p["conn"], p["pins"], self._mapping)
        choices = [""] + qsch_board.pin_choices(p["d"])
        terms = [q for q in p["pins"] if not q["parts"]]
        for r in range(self.table.rowCount()):           # a replaced cell widget would linger at (0, 0)
            old = self.table.cellWidget(r, 2)
            if old is not None:
                self.table.removeCellWidget(r, 2)
                old.hide()
        self.table.setRowCount(len(terms))
        for r, q in enumerate(terms):
            self.table.setItem(r, 0, QTableWidgetItem(q["name"]))
            self.table.setItem(r, 1, QTableWidgetItem(q["net"]))
            cb = QComboBox()
            cb.setEditable(True)
            cb.addItems(choices)
            cb.setCurrentText(sugg.get(q["name"], ""))
            cb.setToolTip("The circuit pin this terminal of the board stands for (Part.pin). For a terminal "
                          "given the current I(X): pin 1 of X when the current into the board is -I(X), "
                          "pin 2 when it is +I(X); a series 0 V sense source leads on to the part it measures.")
            self.table.setCellWidget(r, 2, cb)
        n_parts = sum(len(q["parts"]) for q in p["pins"])
        stem = os.path.splitext(board_cap.base_path(p["lib"]))[0]
        which = (f"{os.path.basename(p['lib'])} ({'compact' if stem.endswith('_compact') else 'full'}"
                 f"{', with the copper capacitance' if board_cap.is_c_lib(p['lib']) else ''})")
        how = ("from the currents the loss run gave the terminals" if self._mapping
               else "by name (no loss run kept its current mapping): check every row")
        self.info.setPlainText(
            f"Board model {p['subckt']}, {which}: {len(p['pins'])} pins, {len(terms)} terminals and {n_parts} part pins.\n"
            f"Schematic: {len(p['d']['comps'])} parts; its drawing reads as QSpice's netlist does.\n"
            f"The part pins go to the schematic parts of the same name (pad 1 = pin 1). "
            f"The terminals' pins are proposed {how}.")
        self.write_btn.setEnabled(True)

    def refs(self) -> dict:
        out = {}
        for r in range(self.table.rowCount()):
            out[self.table.item(r, 0).text()] = self.table.cellWidget(r, 2).currentText().strip()
        return out

    def _write(self):
        if self._prep is None:
            return
        qsch = self._prep["qsch"]
        stem = os.path.splitext(board_cap.base_path(self._prep["lib"]))[0]
        tag = ("_on_board_compact" if stem.endswith("_compact") else "_on_board") + (
            "_C" if board_cap.is_c_lib(self._prep["lib"]) else "")
        default = qsch_board.free_name(os.path.splitext(qsch)[0] + tag + ".qsch")
        out, _ = QFileDialog.getSaveFileName(self, "Write the board-ready schematic", default,
                                             "QSpice schematic (*.qsch)")
        if not out:
            return
        out = os.path.normpath(out)
        if os.path.normcase(out) == os.path.normcase(os.path.normpath(qsch)) or os.path.exists(out):
            QMessageBox.information(self, "Choose a new file", "The schematic is written to a new file only: "
                                    "choose a name that does not exist yet.")
            return
        try:
            res = qsch_board.write(self._prep, self.refs(), out)
        except (qsch_board.SchematicError, OSError) as exc:
            QMessageBox.critical(self, "Not written", str(exc))
            return
        notes = "\n".join("  " + n for n in res["notes"])
        if not res["ok"]:
            self.info.setPlainText("Not written:\n" + "\n".join("  " + q for q in res["problems"])
                                   + ("\n\nOn the way:\n" + notes if notes else ""))
            QMessageBox.warning(self, "Not written", "The schematic was not written:\n\n"
                                + "\n".join(res["problems"][:12]))
            return
        self._qs.setValue("board_qsch/written", out)
        self.info.setPlainText(f"Written: {out}\n\nQSpice's netlist of it was checked: with the board's pins of "
                               f"each net shorted it is the original circuit, and every pin sits on its board "
                               f"pin.\n\nConnections chosen:\n{notes}")
        box = QMessageBox(self)
        box.setWindowTitle("Board-ready schematic written")
        box.setText(f"{out}\n\nChecked against QSpice's netlist. Open it in QSpice now?")
        box.setStandardButtons(QMessageBox.Open | QMessageBox.Close)
        if box.exec() == QMessageBox.Open:
            QDesktopServices.openUrl(QUrl.fromLocalFile(out))
