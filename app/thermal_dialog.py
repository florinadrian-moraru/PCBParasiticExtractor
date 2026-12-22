"""Dialog: board temperature from the losses of an operating-point run (app.thermal, Elmer HeatSolver)."""
from __future__ import annotations

import json
import os

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from .thermal import ThermalSettings, max_cores

_KEY = "thermal/last"
DEFAULT_CORES = 8


def _dspin(lo, hi, dec, step, val, tip=""):
    w = QDoubleSpinBox()
    w.setRange(lo, hi)
    w.setDecimals(dec)
    w.setSingleStep(step)
    w.setValue(val)
    if tip:
        w.setToolTip(tip)
    return w


class ThermalDialog(QDialog):
    def __init__(self, op_dir: str = "", fab_dir: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Board temperature from the losses (Elmer)")
        self.resize(640, 900)
        st = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        try:
            last = json.loads(st.value(_KEY, "") or "{}")
        except ValueError:
            last = {}
        d = ThermalSettings(**{k: v for k, v in last.items() if k in ThermalSettings.__dataclass_fields__})
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        inner = QWidget()
        lay = QVBoxLayout(inner)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        form = QFormLayout()
        self.op_dir = self._path_row(form, "Operating-point result", op_dir, folder=True,
                                     tip="The folder of a finished operating-point run: Losses\\<run> in a project.")
        self.fab_dir = self._path_row(form, "Fab-output folder", fab_dir, folder=True,
                                      tip="The board's Gerbers and drill files: copper of every net, holes, outline.")
        self.name = QLineEdit("still_air")
        self.name.setToolTip("In a project the case goes to Thermal\\<loss run>__<name>; outside a project to "
                             "<result folder>\\thermal_<name>.")
        form.addRow("Case name", self.name)
        lay.addLayout(form)

        g = QGroupBox("Ambient and air")
        f = QFormLayout(g)
        self.t_amb = _dspin(-55, 200, 1, 5, d.t_amb_c)
        f.addRow("Ambient temperature (°C)", self.t_amb)
        self.orient = QComboBox()
        self.orient.addItems(["horizontal", "vertical"])
        self.orient.setCurrentText(d.orientation)
        self.orient.setToolTip("Board orientation for the natural-convection correlations (vertical: the board's y "
                               "axis points up).")
        f.addRow("Board orientation", self.orient)
        self.eps = _dspin(0, 1, 2, 0.05, d.emissivity, "Radiation to the surroundings at ambient temperature; "
                                                       "solder mask ~0.9, bare copper ~0.05.")
        f.addRow("Emissivity", self.eps)
        row = QHBoxLayout()
        self.c_top, self.c_bot, self.c_edge = (QCheckBox("top"), QCheckBox("bottom"), QCheckBox("edges"))
        for w, v in ((self.c_top, d.cool_top), (self.c_bot, d.cool_bottom), (self.c_edge, d.cool_edges)):
            w.setChecked(v)
            row.addWidget(w)
        row.addStretch(1)
        f.addRow("Cooled by air", row)
        arow = QHBoxLayout()
        self.air_u = _dspin(0, 30, 2, 0.5, getattr(d, "air_speed_m_s", 0.0),
                            "0 = still air (natural convection only). Above 0: a uniform stream along the board "
                            "(fan, duct) over the cooled sides; the local coefficient falls with the distance from "
                            "the board's leading edge (laminar / turbulent flat plate) and is combined with natural "
                            "convection. Typical: 0.5-1 m/s for a gently ventilated box, 2-5 m/s in front of a fan.")
        self.air_dir = QComboBox()
        self.air_dir.addItems(["+x", "-x", "+y", "-y"])
        self.air_dir.setCurrentText(getattr(d, "air_dir", "+x"))
        self.air_dir.setToolTip("The direction the air flows in, in board coordinates (+x: it enters at the left "
                                "edge, the smallest x).")
        arow.addWidget(self.air_u)
        arow.addWidget(QLabel("towards"))
        arow.addWidget(self.air_dir)
        arow.addStretch(1)
        f.addRow("Forced air (m/s)", arow)
        lay.addWidget(g)

        self.hs = QGroupBox("Heatsink (thermal resistance to a heatsink at a fixed temperature)")
        self.hs.setCheckable(True)
        self.hs.setChecked(d.heatsink)
        f = QFormLayout(self.hs)
        self.hs_side = QComboBox()
        self.hs_side.addItems(["bottom", "top"])
        self.hs_side.setCurrentText(d.hs_side)
        f.addRow("Contact on the", self.hs_side)
        self.hs_region = QLineEdit(", ".join(f"{v:g}" for v in d.hs_region_mm))
        self.hs_region.setPlaceholderText("x0, y0, x1, y1 in mm; empty = the whole side")
        f.addRow("Contact region", self.hs_region)
        rrow = QHBoxLayout()
        self.hs_r = _dspin(0.0001, 1e6, 4, 0.1, d.hs_r_value)
        self.hs_mode = QComboBox()
        self.hs_mode.addItems(["K·cm²/W (per area)", "K/W (whole region)"])
        self.hs_mode.setCurrentIndex(1 if d.hs_r_mode == "total" else 0)
        self.hs_mode.setToolTip("Per area: e.g. a 1 mm gap pad of 3 W/m/K is 3.3 K cm2/W. Whole region: the total "
                                "resistance from the board surface in the region to the heatsink.")
        rrow.addWidget(self.hs_r)
        rrow.addWidget(self.hs_mode)
        f.addRow("Thermal resistance", rrow)
        self.hs_temp = _dspin(-55, 250, 1, 5, d.hs_temp_c if d.hs_temp_c is not None else d.t_amb_c)
        f.addRow("Heatsink temperature (°C)", self.hs_temp)
        lay.addWidget(self.hs)

        g = QGroupBox("Materials and grid")
        f = QFormLayout(g)
        self.k_cu = _dspin(1, 1000, 0, 10, d.k_cu)
        f.addRow("Copper k (W/m/K)", self.k_cu)
        self.k_xy = _dspin(0.05, 50, 2, 0.1, d.k_fr4_xy)
        f.addRow("Dielectric k in-plane (W/m/K)", self.k_xy)
        self.k_z = _dspin(0.05, 50, 2, 0.05, d.k_fr4_z)
        f.addRow("Dielectric k through (W/m/K)", self.k_z)
        self.plating = _dspin(1, 100, 0, 1, d.via_plating_um)
        f.addRow("Via plating (µm)", self.plating)
        self.cell = _dspin(0.05, 5, 3, 0.05, d.cell_fine_mm, "Cell size around the net carrying the loss.")
        f.addRow("Fine cell (mm)", self.cell)
        self.cmax = _dspin(0.2, 20, 2, 0.5, d.cell_max_mm, "Largest cell, towards the board edge.")
        f.addRow("Largest cell (mm)", self.cmax)
        self.scale_t = QCheckBox("Scale the loss with the local copper temperature (+0.393 %/K)")
        self.scale_t.setChecked(d.scale_loss_with_t)
        f.addRow("", self.scale_t)
        self.cores = QSpinBox()
        self.cores.setRange(1, max_cores())
        # not saved yet: a default that pays off on most machines (memory hardly grows with the parts)
        self.cores.setValue(min(d.n_cores, max_cores()) if "n_cores" in last else min(DEFAULT_CORES, max_cores()))
        self.cores.setSuffix(f"  of {max_cores()}")
        self.cores.setToolTip(
            "ElmerSolver's cores: more than 1 splits the mesh into that many parts (ElmerGrid) and solves them in "
            "parallel (ElmerSolver_mpi under Microsoft MPI's mpiexec). Same result; the time falls with the cores "
            "up to a point (fine meshes: ~16-32 cores). 1 = the serial ElmerSolver.")
        f.addRow("CPU cores (Elmer)", self.cores)
        lay.addWidget(g)

        g = QGroupBox("Parts placed in the operating point (e.g. capacitors with their ESR)")
        f = QFormLayout(g)
        self.parts = QComboBox()
        self.parts.addItems(["bodies on their pads (temperature of each part)", "loss into the board under their leads",
                             "left out"])
        self.parts.setCurrentIndex({"bodies": 0, "pads": 1, "none": 2}.get(d.parts_heat, 0))
        self.parts.setToolTip(
            "Bodies: each part is a box on its pads. Its own loss heats it; it passes heat to the pads through its "
            "body and terminations and loses heat to the air from its top and exposed sides (a side facing a "
            "neighbour closer than the part's height counts in proportion); the board under it does not see the "
            "air. Every part's body and pad temperature is reported and checked against its limit.\n"
            "Into the board: the loss enters the outer copper under the leads (no body).\nLeft out: the board "
            "copper's loss only. Runs without parts: no effect.")
        self.parts.currentIndexChanged.connect(self._parts_mode)
        f.addRow("Parts", self.parts)
        self.part_sizes = QLineEdit(d.part_sizes)
        self.part_sizes.setPlaceholderText("e.g. C*=6.1x5.3x3.0; U1=10x10x2   (empty: from the pads)")
        self.part_sizes.setToolTip("Length (along the pads) x width x height in mm per part name (wildcards * ?, "
                                   "first match wins). Parts not named: length and width from the extent of their "
                                   "pads and block in the operating point, height below.")
        f.addRow("Body sizes (mm)", self.part_sizes)
        self.part_h = _dspin(0.1, 50, 2, 0.1, d.part_h_mm, "Height of the parts not named above.")
        f.addRow("Default height (mm)", self.part_h)
        self.part_k = _dspin(0.1, 400, 1, 1, d.part_k,
                             "Effective conductivity of the body along its length: MLCC ~3-10 (ceramic with nickel "
                             "electrodes), plastic packages ~0.5-1, with a copper frame more.")
        f.addRow("Body k (W/m/K)", self.part_k)
        self.part_rl = _dspin(0, 1000, 2, 1, d.part_r_lead,
                              "Thermal resistance of each termination between body and pad: 0 for a chip soldered "
                              "directly; a metal-frame lead or a leg a few K/W to tens of K/W.")
        f.addRow("Each lead (K/W)", self.part_rl)
        self.part_eps = _dspin(0, 1, 2, 0.05, d.part_emissivity, "Ceramic and plastic bodies ~0.9.")
        f.addRow("Body emissivity", self.part_eps)
        self.part_lim = QLineEdit(d.part_limits if "part_limits" in last else "C*=125")
        self.part_lim.setPlaceholderText("e.g. C*=125; U1=150")
        self.part_lim.setToolTip("Highest allowed body temperature (degC) per part name; the report flags the parts "
                                 "above it. 125 degC is the upper limit of X7R / X7S / X7T ceramics: check each "
                                 "part's datasheet (C0G 125, X8R/X8L 150, Y5V 85).")
        f.addRow("Limits (°C)", self.part_lim)
        self._part_widgets = (self.part_sizes, self.part_h, self.part_k, self.part_rl, self.part_eps, self.part_lim)
        self._parts_mode()
        lay.addWidget(g)

        g = QGroupBox("Other heat sources (switches, magnetics, ... not in the operating point)")
        f = QFormLayout(g)
        self.others = QLineEdit(getattr(d, "other_sources", ""))
        self.others.setPlaceholderText("e.g. Q1=5.2; Q2=5.2; TR15*=0.8  (W per reference designator)")
        self.others.setToolTip("Power (W) of each part, by its reference designator in the netlist; a pattern gives "
                               "every matching part that power. Each one sits on its own pads (positions and sizes "
                               "from the IPC-356 netlist) as a body like the parts above (Body sizes, Limits), or "
                               "its heat goes into its pads when the parts' mode is 'into the board under the leads'.")
        f.addRow("Power (W)", self.others)
        self.other_nl = QLineEdit(getattr(d, "other_netlist", ""))
        self.other_nl.setPlaceholderText("empty = the project's IPC-356 netlist")
        bt = QPushButton("Browse...")
        bt.clicked.connect(lambda: self.other_nl.setText(
            QFileDialog.getOpenFileName(self, "IPC-356 netlist", self.other_nl.text(), "IPC-356 (*.ipc *.d356 *.356 *.txt);;All files (*)")[0]
            or self.other_nl.text()))
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.other_nl, 1)
        row.addWidget(bt)
        f.addRow("Netlist", w)
        lay.addWidget(g)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Run")
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        self.msg = QLabel("")
        self.msg.setStyleSheet("color: #b00;")
        self.msg.setWordWrap(True)
        outer.addWidget(self.msg)
        outer.addWidget(self.buttons)
        from PySide6.QtGui import QGuiApplication
        scr = QGuiApplication.primaryScreen()
        if scr is not None:                                  # fit the screen; the rest scrolls
            self.resize(min(700, scr.availableGeometry().width() - 40),
                        min(inner.sizeHint().height() + 90, scr.availableGeometry().height() - 60))

    def _path_row(self, form, label, value, folder=True, tip=""):
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        e = QLineEdit(value)
        e.setToolTip(tip)
        b = QPushButton("Browse...")
        b.clicked.connect(lambda: e.setText(QFileDialog.getExistingDirectory(self, label, e.text()) or e.text()))
        row.addWidget(e, 1)
        row.addWidget(b)
        form.addRow(label, w)
        return e

    def settings(self) -> ThermalSettings:
        reg = []
        if self.hs_region.text().strip():
            reg = [float(v) for v in self.hs_region.text().replace(";", ",").split(",") if v.strip()]
        return ThermalSettings(
            t_amb_c=self.t_amb.value(), orientation=self.orient.currentText(), emissivity=self.eps.value(),
            cool_top=self.c_top.isChecked(), cool_bottom=self.c_bot.isChecked(), cool_edges=self.c_edge.isChecked(),
            air_speed_m_s=self.air_u.value(), air_dir=self.air_dir.currentText(),
            heatsink=self.hs.isChecked(), hs_side=self.hs_side.currentText(), hs_region_mm=reg,
            hs_r_mode="total" if self.hs_mode.currentIndex() == 1 else "specific", hs_r_value=self.hs_r.value(),
            hs_temp_c=self.hs_temp.value(), k_cu=self.k_cu.value(), k_fr4_xy=self.k_xy.value(),
            k_fr4_z=self.k_z.value(), via_plating_um=self.plating.value(), cell_fine_mm=self.cell.value(),
            cell_max_mm=self.cmax.value(), scale_loss_with_t=self.scale_t.isChecked(), n_cores=self.cores.value(),
            parts_heat=("bodies", "pads", "none")[self.parts.currentIndex()], part_sizes=self.part_sizes.text().strip(),
            part_h_mm=self.part_h.value(), part_k=self.part_k.value(), part_r_lead=self.part_rl.value(),
            part_emissivity=self.part_eps.value(), part_limits=self.part_lim.text().strip(),
            other_sources=self.others.text().strip(), other_netlist=self.other_nl.text().strip())

    def _parts_mode(self):
        on = self.parts.currentIndex() == 0
        for w in self._part_widgets:
            w.setEnabled(on)

    def _accept(self):
        from .layout import op_results_dir
        if not os.path.isfile(os.path.join(op_results_dir(self.op_dir.text().strip()), "combined.vtu")):
            self.msg.setText("That folder has no Results\\combined.vtu: choose a finished operating-point run "
                             "(Losses\\<run> in a project).")
            return
        if not os.path.isdir(self.fab_dir.text().strip()):
            self.msg.setText("Choose the board's fab-output folder.")
            return
        try:
            s = self.settings()
        except ValueError:
            self.msg.setText("Contact region: four numbers x0, y0, x1, y1 (mm), or empty.")
            return
        from .thermal import ThermalError, _size, parse_patterns
        try:
            parse_patterns(s.part_sizes, _size)
            parse_patterns(s.part_limits)
            parse_patterns(s.other_sources)
        except (ThermalError, ValueError) as exc:
            self.msg.setText(f"Parts: {exc}" if isinstance(exc, ThermalError) else
                             "Parts: limits as name=temperature, e.g. C*=125; U1=150.")
            return
        if s.heatsink and s.hs_region_mm and len(s.hs_region_mm) != 4:
            self.msg.setText("Contact region: four numbers x0, y0, x1, y1 (mm), or empty.")
            return
        from dataclasses import asdict
        QSettings("PCBParasiticExtractor", "PCBParasiticExtractor").setValue(_KEY, json.dumps(asdict(s)))
        self.accept()

    def config(self) -> dict:
        from dataclasses import asdict
        return {"op_dir": self.op_dir.text().strip(), "fab_dir": self.fab_dir.text().strip(),
                "name": self.name.text().strip() or "case", "settings": asdict(self.settings())}
