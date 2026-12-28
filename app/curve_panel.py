"""Capacitor curves in the component dialog: load CSV files, set the DC bias and temperature, see the result
(|Z|, ESR and ESL over frequency, C over bias and temperature) at that operating point."""
from __future__ import annotations

import math
import os

import numpy as np
from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QPushButton, QVBoxLayout, QWidget,
)

from . import cap_curves as cc

BLUE, RED, GREY = "#1f77b4", "#d62728", "#7f7f7f"


class CurvePanel(QWidget):
    """The plots; `controls` is the widget with the files and the operating point (placed by the dialog)."""
    changed = Signal()

    def __init__(self, model: dict = None, parent=None):
        super().__init__(parent)
        m = model or {}
        self._curves = list(m.get("curves") or [])
        self._messages: list = []
        self._qs = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")

        self.controls = QWidget()
        cl = QVBoxLayout(self.controls)
        cl.setContentsMargins(18, 0, 0, 0)
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setFixedHeight(104)
        self.list.setMinimumWidth(430)
        cl.addWidget(self.list)
        row = QHBoxLayout()
        add = QPushButton("Add .csv files...")
        add.setToolTip("Needed: ESR and |Z| over frequency, best exported at the working DC bias and temperature.\n"
                       "Optional: C over DC bias, C over temperature. The same curves at several bias voltages or\n"
                       "temperatures are interpolated.\n\n"
                       "Murata SimSurfing: plot |Z| and R at your bias and temperature, then CSV in the graph window.\n"
                       "TDK Product Center: 'Download data as CSV' at each characteristic graph.\n"
                       "Own table: a header line such as   Frequency [MHz], |Z| [mOhm], ESR [mOhm]\n"
                       "and the condition in the file name, e.g. part_360V_65C.csv")
        add.clicked.connect(self._add)
        rem = QPushButton("Remove selected")
        rem.clicked.connect(self._remove)
        row.addWidget(add)
        row.addWidget(rem)
        row.addStretch(1)
        cl.addLayout(row)
        form = QFormLayout()
        self.part = QLineEdit(m.get("part", ""))
        form.addRow("Part", self.part)
        self.bias = QDoubleSpinBox()
        self.bias.setRange(0, 10000)
        self.bias.setDecimals(1)
        self.bias.setSuffix(" V")
        self.bias.setValue(float(m.get("dc_bias", 0.0)))
        self.bias.setToolTip("DC voltage across the capacitor in the application.")
        brow = QHBoxLayout()
        brow.addWidget(self.bias, 1)
        bsim = QPushButton("From a simulation...")
        bsim.setToolTip("The bias from the part's voltage in a QSpice .qraw, an LTspice / ngspice .raw or a CSV: "
                        "|v(t)| weighted by the part's loss i(t)^2, i.e. the bias at which it dissipates (for a voltage that changes over the "
                        "record, e.g. half the line voltage).")
        bsim.clicked.connect(self._bias_from_sim)
        brow.addWidget(bsim)
        form.addRow("DC bias", brow)
        self.temp = QDoubleSpinBox()
        self.temp.setRange(-55, 250)
        self.temp.setDecimals(0)
        self.temp.setSuffix(" °C")
        self.temp.setValue(float(m.get("temp_c", 25.0)))
        form.addRow("Temperature", self.temp)
        self.auto = QCheckBox("In the run, use its copper temperature")
        self.auto.setToolTip("The temperature above is then only for the preview here.")
        self.auto.setChecked(bool(m.get("temp_auto", True)))
        form.addRow("", self.auto)
        cl.addLayout(form)
        self.msg = QLabel("")
        self.msg.setWordWrap(True)
        cl.addWidget(self.msg)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.canvas = None
        try:
            from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
            from matplotlib.figure import Figure
            self.fig = Figure(figsize=(7.4, 5.6), layout="constrained")
            self.canvas = FigureCanvasQTAgg(self.fig)
            self.canvas.setMinimumSize(620, 460)
            lay.addWidget(self.canvas, 1)
            self.canvas.mpl_connect("motion_notify_event", self._hover)
        except ImportError as exc:
            lay.addWidget(QLabel(f"The curve plots need matplotlib ({exc})."))
        self.read = QLabel(" ")
        self.read.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.read)
        for w in (self.bias, self.temp):
            w.valueChanged.connect(self._refresh)
        self.auto.toggled.connect(self._refresh)
        self.part.textChanged.connect(lambda *_: self.changed.emit())
        self._refresh()

    def _bias_from_sim(self):
        from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox
        path, _ = QFileDialog.getOpenFileName(self, "Simulation with the part's voltage",
                                              self._qs.value("curves/last_sim", ""),
                                              "Waveforms (*.qraw *.raw *.csv *.txt *.dat);;All files (*)")
        if not path:
            return
        self._qs.setValue("curves/last_sim", path)
        try:
            if path.lower().endswith((".qraw", ".raw")):
                from .qraw import read_qraw
                w = read_qraw(path, voltages=True)
            else:
                from .waveforms import read_csv
                w = read_csv(path)
        except Exception as exc:                          # any reader error: say it, keep the bias
            self.msg.setText(f"Cannot read {os.path.basename(path)}: {exc}")
            return
        cols = list(w.columns)
        vcols = [c for c in cols if c.upper().startswith("V(")] or cols
        icols = [c for c in cols if c.upper().startswith("I(")] or cols
        d = QDialog(self)
        d.setWindowTitle("DC bias from a simulation")
        f = QFormLayout(d)
        va, vb, ic = QComboBox(), QComboBox(), QComboBox()
        va.addItems(vcols)
        vb.addItems(["0 (ground)"] + vcols)
        ic.addItems(["none: plain time mean of |v|"] + icols)
        f.addRow("Voltage at", va)
        f.addRow("minus", vb)
        f.addRow("Weighted by the current", ic)
        res = QLabel(" ")
        res.setWordWrap(True)
        f.addRow(res)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        f.addRow(bb)
        out = {}

        def calc(*_):
            v = w.columns[va.currentText()]
            if vb.currentIndex() > 0:
                v = v - w.columns[vb.currentText()]
            i = w.columns[ic.currentText()] if ic.currentIndex() > 0 else None
            r = cc.loss_weighted_bias(w.t, v, i)
            out.update(r)
            res.setText(f"Bias {r['v_eff']:.1f} V ({'loss-weighted' if r['weighted'] else 'time mean'}); |v| "
                        f"{r['v_min']:.1f} .. {r['v_max']:.1f} V over {(w.t[-1] - w.t[0]) * 1e3:.4g} ms, time mean "
                        f"{r['v_mean']:.1f} V.")
        for cb in (va, vb, ic):
            cb.currentIndexChanged.connect(calc)
        calc()
        if d.exec() == QDialog.Accepted and out:
            self.bias.setValue(round(out["v_eff"], 1))
            self.msg.setText(f"DC bias {out['v_eff']:.1f} V from {os.path.basename(path)} "
                             f"(|v| {out['v_min']:.0f} .. {out['v_max']:.0f} V over the record).")

    def model(self) -> dict:
        return {"type": "curves", "part": self.part.text().strip(), "curves": self._curves,
                "dc_bias": self.bias.value(), "temp_c": self.temp.value(), "temp_auto": self.auto.isChecked()}

    # ---- files
    def _add(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Capacitor curves", self._qs.value("curves/last_dir", ""),
                                                "CSV tables (*.csv *.txt *.tsv);;All files (*)")
        if files:
            self._qs.setValue("curves/last_dir", os.path.dirname(files[0]))
            self.load_files(files)

    def load_files(self, files: list):
        """Add the curves of CSV files; a curve of the same kind and condition is replaced."""
        self._messages = []
        part_set = False
        curves, first = list(self._curves), not self._curves
        for p in files:
            try:
                new, part, msgs = cc.read_curves(p)
            except (cc.CurveError, OSError) as exc:
                self._messages.append(f"<b>Not loaded:</b> {exc}")
                continue
            self._messages += msgs
            if part and first and not part_set:
                self.part.setText(part)                    # a fresh list: the part is the files' part
                part_set = True
            elif part and self.part.text().strip() not in ("", part):
                self._messages.append(f"<b>Check:</b> {os.path.basename(p)} is for {part}, the part here is "
                                      f"{self.part.text().strip()}")
            elif part:
                self.part.setText(part)
            for c in new:
                curves = [o for o in curves if (o["kind"], o["dc"], o["tc"]) != (c["kind"], c["dc"], c["tc"])] + [c]
        self._curves = curves                              # a new list: prepared models are cached by its identity
        if first:
            z = [c for c in curves if c["kind"] in ("Z", "X", "Cf")]
            if z and self.bias.value() == 0:
                self.bias.setValue(max(c["dc"] for c in z))
        self._refresh()

    def _remove(self):
        rows = {i.row() for i in self.list.selectedIndexes()}
        self._curves = [c for i, c in enumerate(self._curves) if i not in rows]
        if not self._curves:
            self.part.clear()                              # all curves gone: the next files name the part
        self._messages = []
        self._refresh()

    # ---- display
    def _refresh(self, *_):
        self.list.clear()
        for c in self._curves:
            self.list.addItem(f"{cc.curve_text(c)}   [{c['src']}]")
        text = list(self._messages)
        self._cm = None
        try:
            self._cm = cc.prepared(self.model())
            text += self._cm.notes(self.bias.value(), self.temp.value())
        except cc.CurveError as exc:
            text.insert(0, f"Still missing: {exc}." if self._curves else
                        "Add at least ESR and |Z| over frequency, best at the working DC bias and temperature.")
        self.msg.setText("<br>".join(text))
        self._draw()
        self.changed.emit()

    def _draw(self):
        if self.canvas is None:
            return
        from .cap_plot import draw_model
        self._freq_axes = draw_model(self.fig, self._cm, self._curves, self.bias.value(), self.temp.value())
        self.canvas.draw_idle()

    def _hover(self, ev):
        if self._cm is None or ev.inaxes not in getattr(self, "_freq_axes", ()) or not ev.xdata or ev.xdata <= 0:
            self.read.setText(" ")
            return
        p = self._cm.point(ev.xdata, self.bias.value(), self.temp.value())
        self.read.setText(f"{ev.xdata / 1e3:.5g} kHz:  |Z| {math.hypot(p['R'], p['X']) * 1e3:.4g} mOhm,  ESR {p['R'] * 1e3:.4g} "
                          f"mOhm,  C {p['C'] * 1e9:.4g} nF,  ESL {p['L'] * 1e9:.3g} nH")
