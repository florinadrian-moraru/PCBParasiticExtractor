"""Dialog: board temperature from the losses of an operating-point run (app.thermal, Elmer HeatSolver)."""
from __future__ import annotations

import json
import os

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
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
        self.resize(620, 720)
        st = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        try:
            last = json.loads(st.value(_KEY, "") or "{}")
        except ValueError:
            last = {}
        d = ThermalSettings(**{k: v for k, v in last.items() if k in ThermalSettings.__dataclass_fields__})
        lay = QVBoxLayout(self)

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

        g = QGroupBox("Ambient and still air")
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
        self.parts = QComboBox()
        self.parts.addItems(["into the board under their leads", "left out"])
        self.parts.setCurrentIndex(1 if d.parts_heat == "none" else 0)
        self.parts.setToolTip(
            "Parts placed in the operating point (component blocks, e.g. capacitors with their ESR) have their own "
            "loss, in the blocks above / below the board. Into the board: it enters the outer copper under the "
            "part's leads (an SMD part sends most of its heat through its pads; a little pessimistic, as the part's "
            "body also cools itself). Left out: the board copper's loss only. Runs without parts: no effect.")
        f.addRow("Parts' own loss", self.parts)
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

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Run")
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.msg = QLabel("")
        self.msg.setStyleSheet("color: #b00;")
        self.msg.setWordWrap(True)
        lay.addWidget(self.msg)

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
            heatsink=self.hs.isChecked(), hs_side=self.hs_side.currentText(), hs_region_mm=reg,
            hs_r_mode="total" if self.hs_mode.currentIndex() == 1 else "specific", hs_r_value=self.hs_r.value(),
            hs_temp_c=self.hs_temp.value(), k_cu=self.k_cu.value(), k_fr4_xy=self.k_xy.value(),
            k_fr4_z=self.k_z.value(), via_plating_um=self.plating.value(), cell_fine_mm=self.cell.value(),
            cell_max_mm=self.cmax.value(), scale_loss_with_t=self.scale_t.isChecked(), n_cores=self.cores.value(),
            parts_heat="none" if self.parts.currentIndex() == 1 else "pads")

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
