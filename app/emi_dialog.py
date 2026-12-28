"""Settings of SPICE > Conducted Emissions (CISPR 25) (app.emi), and the window with its result."""
from __future__ import annotations

import os

from PySide6.QtCore import QSettings, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFont, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QPlainTextEdit, QPushButton, QScrollArea, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

from . import emi
from .msgbox import MessageBox as QMessageBox


def _spin(lo, hi, val, suffix, dec=1, step=1.0, tip=""):
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(dec)
    s.setSingleStep(step)
    s.setSuffix(suffix)
    s.setValue(val)
    if tip:
        s.setToolTip(tip)
    return s


class EmiDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Conducted emissions (CISPR 25, voltage method)")
        self.resize(780, 760)
        self._qs = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        self._text = None
        lay = QVBoxLayout(self)
        intro = QLabel(
            "Simulates the CISPR 25 conducted emission test of a QSpice circuit: the supply source feeds the circuit "
            "through a LISN in each supply line (5 \u00b5H, 1 \u00b5F, 100 nF, 1 k\u03a9 and the receiver's 50 \u03a9, "
            "grounded to the metal table), QSpice runs the transient, and an EMI receiver (CISPR 16, 9 kHz / "
            "120 kHz, peak, quasi-peak and average detectors) reads the LISN voltages from 150 kHz to 108 MHz against the "
            "limits. Use the board-ready schematic (with the copper capacitance) to see what the board adds. "
            "Your schematic is not changed: the test bench is a netlist in a new run folder.")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        form = QFormLayout()
        self.qsch = QLineEdit()
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self.qsch, 1)
        b = QPushButton("Browse...")
        b.setAutoDefault(False)
        b.clicked.connect(self._browse)
        h.addWidget(b)
        form.addRow("QSpice schematic:", row)
        self.source = QComboBox()
        self.source.setToolTip("The independent voltage source that supplies the circuit (the battery): it is cut "
                               "from the circuit and feeds it through the LISNs.")
        form.addRow("Supply source:", self.source)
        self.lisn = QComboBox()
        for k, v in emi.LISNS.items():
            self.lisn.addItem(v["label"], k)
        form.addRow("LISN:", self.lisn)
        self.ret = QComboBox()
        self.ret.addItem("through its own LISN (two LISNs: return not grounded at the table)", True)
        self.ret.addItem("grounded at the table (one LISN, in the positive line)", False)
        self.ret.setToolTip("CISPR 25: a circuit whose return is grounded close by (200 mm or less) in the vehicle "
                            "is tested with one LISN; a remotely grounded one with a LISN in each line.")
        form.addRow("Supply return:", self.ret)
        self.cls = QComboBox()
        for c in range(1, 6):
            self.cls.addItem(f"class {c}" + ("  (the strictest)" if c == 5 else ""), c)
        self.cls.setCurrentIndex(4)
        form.addRow("Limits:", self.cls)
        lay.addLayout(form)

        wbox = QGroupBox("Supply wires between the LISNs and the circuit")
        wbox.setCheckable(True)
        wbox.setChecked(True)
        self.wbox = wbox
        wf = QFormLayout(wbox)
        self.w_len = _spin(10, 2000, 200, " mm", 0, 10, "CISPR 25: 200 mm (+200 / -0) from the LISNs to the circuit")
        self.w_h = _spin(5, 500, 50, " mm", 0, 5, "CISPR 25: 50 mm over the ground plane (table)")
        self.w_d = _spin(0.2, 10, 1.5, " mm", 2, 0.1, "the conductor's diameter (1.5 mm: about 1.5 mm\u00b2)")
        self.w_s = _spin(1, 200, 5, " mm", 1, 1, "centre to centre of the two wires (side by side: about the "
                                                "insulation's diameter)")
        wf.addRow("Length:", self.w_len)
        wf.addRow("Height over the table:", self.w_h)
        wf.addRow("Conductor diameter:", self.w_d)
        wf.addRow("Spacing of the two wires:", self.w_s)
        lay.addWidget(wbox)

        cbox = QGroupBox("Capacitance from the circuit to the table (the common-mode path)")
        cl = QVBoxLayout(cbox)
        cn = QLabel("Heat sinks, the case, a grounded enclosure: e.g. the switch node through the MOSFET's tab "
                    "insulation (tens of pF), the circuit's ground through the case. Without any, the test sees "
                    "only the differential-mode noise. A board 50 mm over the table: \u03b5\u2080 A / 50 mm, about "
                    "0.2 pF per 10 cm\u00b2.")
        cn.setWordWrap(True)
        cl.addWidget(cn)
        self.caps = QTableWidget(0, 2)
        self.caps.setHorizontalHeaderLabels(["Circuit node", "Capacitance (pF)"])
        self.caps.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.caps.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.caps.setMaximumHeight(110)
        cl.addWidget(self.caps)
        hb = QHBoxLayout()
        ba = QPushButton("Add")
        ba.setAutoDefault(False)
        ba.clicked.connect(lambda: self._add_cap())
        br = QPushButton("Remove")
        br.setAutoDefault(False)
        br.clicked.connect(self._remove_cap)
        hb.addWidget(ba)
        hb.addWidget(br)
        hb.addStretch(1)
        cl.addLayout(hb)
        lay.addWidget(cbox)

        sbox = QGroupBox("Transient run")
        sf = QFormLayout(sbox)
        self.tstop = _spin(0.1, 10000, 5, " ms", 3, 0.5, "the end of the run")
        self.rec = _spin(0.4, 100, 1.0, " ms", 3, 0.1,
                         "the last part of the run that the receiver reads: the steady state after the soft start. "
                         "At least 0.4 ms (the 9 kHz filter); longer resolves the slower changes")
        self.dt = _spin(0.2, 4.0, 2.0, " ns", 1, 0.5, "QSpice's largest time step (the whole run): 4.6 ns at most "
                                                       "for 108 MHz; smaller is more accurate and slower")
        self.sim = QComboBox()
        for n in ("QSPICE64.exe", "QSPICE80.exe"):
            p = os.path.join(emi.QSPICE_DIR, n)
            if os.path.isfile(p):
                self.sim.addItem(n + ("  (faster)" if "64" in n else "  (80-bit)"), p)
        sf.addRow("Stop time:", self.tstop)
        sf.addRow("Record (the end of the run):", self.rec)
        sf.addRow("Max. time step:", self.dt)
        sf.addRow("Simulator:", self.sim)
        lay.addWidget(sbox)
        note = QLabel("A run takes minutes: the demo buck on its board model with the copper capacitance (5 ms at 2 ns) takes 6 to 10 minutes with QSPICE64. "
                      "Start the record after the circuit has settled (its soft start).")
        note.setWordWrap(True)
        lay.addWidget(note)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Run")
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        last = (self._qs.value("emi/last", "") or self._qs.value("board_qsch/written", "")
                or self._qs.value("board_qsch/last", "") or "")
        if last and os.path.isfile(last):
            self.qsch.setText(os.path.normpath(last))
            self._read()
        self.qsch.editingFinished.connect(self._read)

    # ---------------------------------------------------------------- schematic
    def _browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "QSpice schematic", self.qsch.text() or "", "QSpice schematic (*.qsch)")
        if p:
            self.qsch.setText(os.path.normpath(p))
            self._read()

    def _read(self):
        path = self.qsch.text().strip()
        if not path or (self._text is not None and getattr(self, "_read_path", "") == path):
            return
        self._text, self._read_path = None, path
        self.source.clear()
        if not os.path.isfile(path):
            return
        try:
            text = emi.netlist_text(path)
        except (emi.EmiError, OSError, Exception) as exc:   # noqa: BLE001 -- QUX missing / timeout
            QMessageBox.critical(self, "Cannot read", str(exc))
            return
        self._text = text
        srcs = emi.sources(text)
        for nm, p, n, val in srcs:
            self.source.addItem(f"{nm}   (+ {p}, - {n})   {val[:40]}", nm)
        if srcs:
            self.source.setCurrentIndex(emi.likely_supply(text, srcs))
        tstop, _ts, _dt = emi.tran_of(text)
        if tstop:
            self.tstop.setValue(min(tstop * 1e3, self.tstop.maximum()))
        self._nodes = emi.nodes(text)
        for r in range(self.caps.rowCount()):
            self._node_box(r, self.caps.cellWidget(r, 0).currentText())

    def _node_box(self, r, val=""):
        cb = QComboBox()
        cb.setEditable(True)
        cb.addItems(getattr(self, "_nodes", []))
        cb.setCurrentText(val)
        self.caps.setCellWidget(r, 0, cb)

    def _add_cap(self, node="", pf=10.0):
        r = self.caps.rowCount()
        self.caps.insertRow(r)
        self._node_box(r, node)
        self.caps.setItem(r, 1, QTableWidgetItem(f"{pf:g}"))

    def _remove_cap(self):
        r = self.caps.currentRow()
        if r >= 0:
            self.caps.removeRow(r)

    # ---------------------------------------------------------------- result
    def _ok(self):
        self._read()
        if self._text is None or self.source.count() == 0:
            QMessageBox.information(self, "No circuit", "Choose a QSpice schematic with an independent voltage "
                                                        "source as the supply.")
            return
        if self.rec.value() >= self.tstop.value():
            QMessageBox.information(self, "Record", "The record is the end of the run: make it shorter than the "
                                                    "stop time.")
            return
        try:
            self.table_caps()
        except ValueError as exc:
            QMessageBox.information(self, "Capacitance to the table", str(exc))
            return
        self._qs.setValue("emi/last", self.qsch.text().strip())
        self.accept()

    def table_caps(self) -> list:
        out = []
        nodes = set(getattr(self, "_nodes", []))
        for r in range(self.caps.rowCount()):
            nd = self.caps.cellWidget(r, 0).currentText().strip()
            it = self.caps.item(r, 1)
            if not nd:
                continue
            if nd not in nodes:
                raise ValueError(f"The circuit has no node {nd}.")
            try:
                pf = float((it.text() if it else "").replace(",", "."))
            except ValueError:
                raise ValueError(f"{nd}: the capacitance is not a number.") from None
            if pf > 0:
                out.append((nd, pf * 1e-12))
        return out

    def config(self) -> dict:
        tstop = self.tstop.value() * 1e-3
        opts = {"source": self.source.currentData(), "lisn": self.lisn.currentData(),
                "two_lisn": bool(self.ret.currentData()), "table_caps": self.table_caps(),
                "tstop": tstop, "tstart": tstop - self.rec.value() * 1e-3, "maxstep": self.dt.value() * 1e-9,
                "wires": ({"length": self.w_len.value() * 1e-3, "height": self.w_h.value() * 1e-3,
                           "dia": self.w_d.value() * 1e-3, "spacing": self.w_s.value() * 1e-3}
                          if self.wbox.isChecked() else None)}
        return {"qsch": os.path.normpath(self.qsch.text().strip()), "class": self.cls.currentData(),
                "simulator": self.sim.currentData() or "", "options": opts}


class EmiResultDialog(QDialog):
    def __init__(self, run_dir: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Conducted emissions")
        self.resize(1100, 900)
        lay = QVBoxLayout(self)
        png = os.path.join(run_dir, "emi_spectrum.png")
        if os.path.isfile(png):
            pic = QLabel()
            pic.setPixmap(QPixmap(png).scaledToWidth(1040, Qt.SmoothTransformation))
            sa = QScrollArea()
            sa.setWidget(pic)
            sa.setWidgetResizable(True)
            lay.addWidget(sa, 3)
        txt = QPlainTextEdit()
        txt.setReadOnly(True)
        txt.setFont(QFont("Consolas", 9))
        try:
            with open(os.path.join(run_dir, "emi.txt"), encoding="utf-8") as fh:
                txt.setPlainText(fh.read() + f"\nRun folder: {run_dir}")
        except OSError:
            txt.setPlainText(f"Run folder: {run_dir}")
        lay.addWidget(txt, 2)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bo = bb.addButton("Open the run folder", QDialogButtonBox.ActionRole)
        bo.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(run_dir)))
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
