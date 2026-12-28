"""PyPEEC R/L extraction: settings dialog, and a run dialog that drives the solver in a separate
process (the window stays responsive, shows progress and the log, and can cancel)."""
from __future__ import annotations

import json
import math
import os
import sys

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QVBoxLayout,
)

from .model import BoardModel
from .pypeec_gen import (
    PeecBuildError, PeecSettings, build_case, estimate_cost, pick_n_jobs, suggest_settings,
)

_MHZ = 1e6


class PeecSettingsDialog(QDialog):
    """Every value starts at the suggestion for this board and can be changed; the review below
    is recomputed (after a short pause) whenever a value changes."""

    def __init__(self, model: BoardModel, parent=None):
        super().__init__(parent)
        self.setWindowTitle("PyPEEC extraction settings (R, L)")
        self.resize(760, 640)
        self._model = model
        self._sugg = suggest_settings(                       # raises PeecBuildError to the caller
            model, board={"group": self._group} if getattr(self, "_group", None) else None)
        self._case = None
        s = self._sugg
        root = QVBoxLayout(self)
        intro = QLabel("PyPEEC solves the copper on one uniform voxel grid and runs by itself (no clicking in another "
                       "program). Values start at the suggestion for this board. A smaller cell or more voxels "
                       "through the copper are more accurate and cost time and memory quickly.")
        intro.setWordWrap(True)
        root.addWidget(intro)

        box = QGroupBox("Frequency sweep")
        form = QFormLayout(box)
        self.fmin = self._dspin(0.000001, 10000, 6, 0.001, s.fmin / _MHZ,
                                "First point. The SPICE model takes its DC resistance from here: keep it at "
                                "1 kHz or below 10 kHz.")
        self.fmax = self._dspin(0.001, 100000, 3, 10, s.fmax / _MHZ,
                                "Last point (CISPR 25 reaches 108 MHz). The grid cannot resolve the skin depth "
                                "everywhere up to here; the review says where it stops.")
        self.ndec = self._dspin(0.25, 20, 2, 0.5, s.ndec, "Points per factor 10. Run time is proportional to "
                                                          "the number of points times the number of ports.")
        form.addRow("Lowest frequency (MHz)", self.fmin)
        form.addRow("Highest frequency (MHz)", self.fmax)
        form.addRow("Points per decade", self.ndec)
        root.addWidget(box)

        box = QGroupBox("Voxel grid")
        form = QFormLayout(box)
        self.cell = self._dspin(0.005, 5.0, 3, 0.01, s.cell_mm,
                                "Voxel size in the board plane. Rule: 5 voxels across the narrowest trace that "
                                "carries current (2-3 voxels gave +27 % resistance on the test board), and no "
                                "larger than the smallest clearance between two nets of the model.")
        self.nz = QSpinBox()
        self.nz.setRange(1, 12)
        self.nz.setValue(s.nz_copper)
        self.nz.setToolTip("Voxels through the copper thickness. 1 = uniform current through the thickness "
                           "(no skin effect in that direction). Each step multiplies the grid height.")
        self.nz.valueChanged.connect(self._changed)
        self.fastz = QCheckBox("Fast z grid (taller cells, scaled copper resistivity)")
        self.fastz.setChecked(bool(getattr(s, "fast_z", False)))
        self.fastz.setToolTip("One cell per copper layer, taller than the copper (up to the cell in the board plane), with the copper's "
                      "resistivity scaled per direction so that each layer keeps its real sheet resistance; the "
                      "spacing between the copper layers is kept. A 1.5 mm core takes ~10 cells instead of 43: "
                      "3-5 x faster, half the memory. At low frequency the median port R is unchanged and L ~2 % low; "
                      "above ~1 MHz the errors grow (test board: R +2 % / L -4.5 % at 1 MHz, R +16 % / L -7 % at "
                      "10 MHz), so it is off by default here. Only with 1 voxel through the copper.")
        self.fastz.toggled.connect(self._changed)
        self.nz.valueChanged.connect(lambda v: self.fastz.setEnabled(v <= 1))
        self.plating = self._dspin(5, 100, 1, 1, s.via_plating_um,
                                   "Copper on the wall of a drilled hole (not in the fab files; typically 20-25 um). "
                                   "Sets the resistance of the via columns.")
        self.max_gb = self._dspin(1, 512, 0, 1, 12, "The run is stopped if it needs more memory than this.")
        form.addRow("Cell in the board plane (mm)", self._with_hint(self.cell, f"suggested: {s.cell_mm:g}"))
        form.addRow("Voxels through the copper", self._with_hint(self.nz, f"suggested: {s.nz_copper}"))
        form.addRow("", self.fastz)
        form.addRow("Via barrel plating (um)", self.plating)
        self.temp = self._dspin(-55, 250, 0, 5, s.copper_temp_c,
                                "Copper temperature. Sets the resistivity of the copper and vias: +0.393 % per K "
                                "from 20 degC (100 degC = 1.31 x).")
        form.addRow("Copper temperature (°C)", self.temp)
        self.jobs = QSpinBox()
        self.jobs.setRange(0, 128)
        self.jobs.setSpecialValueText("automatic")
        self.jobs.setValue(0)
        self.jobs.setToolTip("How many sweeps (frequency x port) are solved at the same time. Automatic = half the "
                             "processor cores, fewer if the memory limit above would be passed. Each one needs its "
                             "own memory.")
        self.jobs.valueChanged.connect(self._changed)
        form.addRow("Stop above this memory (GB)", self.max_gb)
        form.addRow("Sweeps solved in parallel", self.jobs)
        self.fields = QCheckBox("Write current-density and voltage maps for ParaView")
        self.fields.setChecked(True)
        self.fields.setToolTip("After the solve, write per port and per frequency the current density, the potential "
                               "(voltage drop) and the loss density of every copper voxel (.vtu/.pvd in a 'fields' "
                               "folder, with a ParaView script). Costs disk space, no extra solving.")
        self.fields.toggled.connect(self._changed)
        form.addRow("", self.fields)
        self.drives = QLineEdit()
        self.drives.setPlaceholderText("optional, e.g.  LOOP: PORT_1=1, PORT_3=1")
        self.drives.setToolTip("Extra maps with several ports carrying current at once, in A rms (magnitude@phase in "
                               "degrees also accepted). Separate maps with ';'. Ports in series around a loop with "
                               "the same current show the loop: forward and return current together.")
        self.drives.textChanged.connect(self._changed)
        self.fields.toggled.connect(self.drives.setEnabled)
        form.addRow("Extra maps (port currents)", self.drives)
        root.addWidget(box)

        self.info = QPlainTextEdit()
        self.info.setReadOnly(True)
        root.addWidget(self.info, 1)

        row = QHBoxLayout()
        reset = QPushButton("Reset to suggested")
        reset.clicked.connect(self._reset)
        row.addWidget(reset)
        row.addStretch(1)
        root.addLayout(row)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Run extraction")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(350)
        self._timer.timeout.connect(self._review)
        self._review()

    def _dspin(self, lo, hi, dec, step, value, tip):
        w = QDoubleSpinBox()
        w.setRange(lo, hi)
        w.setDecimals(dec)
        w.setSingleStep(step)
        w.setValue(value)
        w.setToolTip(tip)
        w.valueChanged.connect(self._changed)
        return w

    @staticmethod
    def _with_hint(widget, text):
        line = QHBoxLayout()
        line.addWidget(widget)
        lab = QLabel(text)
        lab.setStyleSheet("color: gray;")
        line.addWidget(lab, 1)
        return line

    def _changed(self, *_):
        self._timer.start()

    def _reset(self):
        s = self._sugg
        for w, v in ((self.fmin, s.fmin / _MHZ), (self.fmax, s.fmax / _MHZ), (self.ndec, s.ndec),
                     (self.cell, s.cell_mm), (self.plating, s.via_plating_um)):
            w.setValue(v)
        self.nz.setValue(s.nz_copper)

    def settings(self) -> PeecSettings:
        return PeecSettings(fmin=self.fmin.value() * _MHZ, fmax=self.fmax.value() * _MHZ, ndec=self.ndec.value(),
                            cell_mm=self.cell.value(), nz_copper=self.nz.value(),
                            via_plating_um=self.plating.value(), copper_temp_c=self.temp.value(),
                            fast_z=self.fastz.isChecked())

    def export_fields(self) -> bool:
        return self.fields.isChecked()

    def field_drives(self) -> str:
        return self.drives.text().strip() if self.fields.isChecked() else ""

    def max_gb_value(self) -> float:
        return self.max_gb.value()

    def n_jobs(self) -> int:
        if self._case is None:
            return 1
        return self.jobs.value() or pick_n_jobs(self._case, self.max_gb.value())

    def case(self):
        """The case for the current settings (built by the last review)."""
        return self._case

    def _build(self, s: PeecSettings):
        return build_case(self._model, s)

    def _review(self):
        ok = self.buttons.button(QDialogButtonBox.Ok)
        try:
            s = self.settings()
            if s.fmax < s.fmin:
                raise PeecBuildError("The highest frequency is below the lowest.")
            case = self._build(s)
        except PeecBuildError as exc:
            self._case = None
            self.info.setPlainText(f"Cannot build the model:\n{exc}")
            ok.setEnabled(False)
            return
        self._case = case
        g = case.grid
        nj = self.jobs.value() or pick_n_jobs(case, self.max_gb.value())
        t_s, gb = estimate_cost(case, nj)
        lines = [
            f"Ports: {', '.join(case.port_names)}   ({len(case.terminals)} terminals on "
            f"{len(case.net_domains)} net(s))",
            f"Grid: {g['nx']} x {g['ny']} x {g['nz']} = {g['cells'] / 1e6:.2f} million cells, "
            f"voxel {g['dx_mm']:g} x {g['dy_mm']:g} x {g['dz_mm'] * 1000:.3g} um",
            "Stack on the grid: " + ", ".join(f"{tag} {n} voxel(s) = {real * 1000:.0f} um"
                                              + (f" (wanted {want * 1000:.0f})" if abs(real - want) > 1e-6 else "")
                                              for tag, n, real, want in g["layers"]),
            f"Sweeps: {len(case.freqs)} frequencies x {len(case.excitations)} excitations = {g['n_sweeps']}",
            f"Rough cost with {nj} sweep(s) in parallel: {_fmt_time(t_s)}, about {gb:.1f} GB of memory "
            f"(scaled from runs on one desktop; treat as an order of magnitude)",
        ]
        if self.fields.isChecked():
            from .peec_fields import estimate_copper_voxels, estimate_export_mb, parse_drives
            try:
                n_extra = len(parse_drives(self.drives.text(), case.port_names))
            except ValueError as exc:
                self.info.setPlainText(f"Extra maps: {exc}")
                ok.setEnabled(False)
                return
            n_maps = len(case.port_names) + n_extra
            lines.append(f"Maps for ParaView: about {estimate_copper_voxels(case) / 1e6:.2g} million copper voxels, "
                         f"{n_maps} map set(s) x {len(case.freqs)} frequencies, about "
                         f"{estimate_export_mb(case) * n_maps / len(case.port_names):.0f} MB on disk")
        lines.append("")
        notes = list(case.notes)
        if self._sugg.note and abs(s.cell_mm - self._sugg.cell_mm) < 1e-9:
            notes.insert(0, self._sugg.note)
        lines += [f"- {n}" for n in notes] or ["No notes."]
        if gb > self.max_gb.value():
            lines.append(f"- The estimated memory is above the {self.max_gb.value():.0f} GB limit set above: the run "
                         f"would be stopped. Use a larger cell or fewer voxels through the copper.")
        self.info.setPlainText("\n".join(lines))
        ok.setEnabled(True)


BOARD_CHOICE_TEXT = (
    "<b>Board model for QSpice</b>: the copper of the operating point as a subcircuit, with pins at the "
    "current terminals and at the parts' pads. The parts are left out: the schematic keeps its own models "
    "and connects them to the pins.<br><br>"
    "<b>One port per capacitor bank</b> (recommended to start): the parts across the same two nets are one "
    "bank; the bank's pads on each net are tied to one pin. In the schematic, one lumped capacitor per bank "
    "(all its parts in parallel) goes between the bank's two pins. Brings the loop inductance and resistance "
    "of the board into the simulation; the sharing of the current between the parts of a bank is not in it "
    "(the operating-point run gives that).<br>{bank}<br><br>"
    "<b>One port per capacitor</b>: every pad is its own pin, every part its own capacitor in the schematic "
    "(give it the board's designator). The simulation then shows how the parts share the current, but the "
    "extraction takes about as many times longer as there are more ports, and the subcircuit grows with the "
    "square of the ports (weak couplings are dropped).<br>{part}")


def ask_board_grouping(parent, model) -> str:
    """The message window with the two groupings; returns "bank", "part" or "" (cancelled)."""
    from PySide6.QtWidgets import QMessageBox
    from .pypeec_gen import board_port_counts
    k = board_port_counts(model)
    if not k["parts"]:
        QMessageBox.information(parent, "Board model", "Place the parts first (mode 'Place component'): the board "
                                "model has its pins at their pads.")
        return ""
    banks = "; ".join(f"{len(v)} part(s) across {' / '.join(n)}" for n, v in k["banks"])
    text = BOARD_CHOICE_TEXT.format(
        bank=f"Here: {len(k['banks'])} bank(s) ({banks}): <b>{k['bank']} port(s)</b>.",
        part=f"Here: {k['parts']} parts: <b>{k['part']} port(s)</b>, about {k['part'] / max(1, k['bank']):.0f} "
             f"times the solves of the bank model.")
    box = QMessageBox(parent)
    box.setWindowTitle("Board model: ports")
    box.setIcon(QMessageBox.Question)
    box.setText(text)
    b_bank = box.addButton("One port per bank", QMessageBox.AcceptRole)
    b_part = box.addButton("One port per capacitor", QMessageBox.AcceptRole)
    box.addButton(QMessageBox.Cancel)
    box.setDefaultButton(b_bank)
    box.exec()
    return "bank" if box.clickedButton() is b_bank else "part" if box.clickedButton() is b_part else ""


class BoardModelDialog(PeecSettingsDialog):
    """The PyPEEC settings for a board model (build_case(board=...)), started from an operating-point run's grid
    and copper temperature (or its temperature map) when one is given."""

    def __init__(self, model: BoardModel, group: str, op_case: dict = None, parent=None):
        self._group = group
        self._op = op_case or {}
        super().__init__(model, parent)
        self.setWindowTitle("Board model for QSpice: settings")
        self.buttons.button(QDialogButtonBox.Ok).setText("Run extraction")
        self.fields.setChecked(False)
        self.fmin.setValue(100 / _MHZ)
        self.fmax.setValue(10.0)
        self.ndec.setValue(3)
        g = self._op.get("grid") or {}
        if g:
            self.cell.setValue(float(g.get("dx_mm", self.cell.value())))
            try:
                dz, cu = float(g["dz_mm"]), [L for L in g["layers"] if L[0].startswith("cu")]
                self.nz.setValue(max(1, int(round(min(L[3] for L in cu) / dz))))
            except (KeyError, ValueError, TypeError):
                pass
            self.temp.setValue(float(self._op.get("copper_temp_c", self.temp.value())))
        lay = self.layout()
        what = QLabel(("<b>One port per bank</b>" if group == "bank" else "<b>One port per capacitor</b>")
                      + (f" &mdash; grid and copper temperature from the loss run <i>{self._op.get('_run', '')}</i>"
                         if g else "") + ". The fit of the subcircuit takes its DC resistance from the lowest "
                      "frequency: keep it at or below the lowest frequency of the simulation that matters.")
        what.setWordWrap(True)
        lay.insertWidget(1, what)
        self.tmap = QCheckBox("Copper at the board temperature of that run (electro-thermal temperature map)")
        tm = self._op.get("temp_map")
        self.tmap.setVisible(bool(tm))
        self.tmap.setChecked(bool(tm))
        self.tmap.toggled.connect(self._changed)
        lay.insertWidget(2, self.tmap)
        self.compact = QCheckBox("Compact model only (two frequencies: the lowest and the highest; no full model)")
        self.compact.setToolTip(
            "The compact model, the one for converter simulation, takes the DC resistance from the lowest frequency "
            "and the inductance from the highest: this solves those two frequencies instead of the whole sweep "
            "(several times faster) and writes <run>_compact.lib and its symbol only. Without the full model there "
            "is no skin and proximity effect between the two ends: for impedance or loss studies over frequency, "
            "leave this off.")
        self.compact.toggled.connect(self._compact_toggled)
        lay.insertWidget(3, self.compact)
        self._changed()

    def _compact_toggled(self, on: bool):
        self.ndec.setEnabled(not on)
        self._changed()

    def settings(self) -> PeecSettings:
        s = super().settings()
        s.compact_only = bool(getattr(self, "compact", None) is not None and self.compact.isChecked())
        return s

    def _build(self, s: PeecSettings):
        case = build_case(self._model, s, board={"group": getattr(self, "_group", "bank"),
                                                 "compact_only": getattr(s, "compact_only", False)})
        tm = (getattr(self, "_op", None) or {}).get("temp_map")
        if tm and getattr(self, "tmap", None) is not None and self.tmap.isChecked():
            case.temp_map = dict(tm)
            case.notes.insert(0, "Copper resistivity per voxel from the temperature map of the loss run (the "
                                 "copper temperature above is the report's reference only).")
        return case


def _fmt_time(t: float) -> str:
    if t < 90:
        return f"about {max(1, int(round(t)))} s"
    if t < 5400:
        return f"about {int(round(t / 60))} min"
    return f"about {t / 3600:.1f} h"


class PeecRunDialog(QDialog):
    """Runs `python -m app.pypeec_run <case_dir>` and follows it."""

    def __init__(self, case, case_dir: str, n_jobs: int = 0, max_gb: float = 12.0, export_fields: bool = False,
                 field_drives: str = "", parent=None, extra_meta: dict = None, resume: bool = False):
        """resume=True: the folder holds an interrupted run (case.json + checkpoint/): case.json is kept and
        the run goes on from the frequencies already solved."""
        super().__init__(parent)
        self.setWindowTitle("PyPEEC extraction running")
        self.resize(760, 480)
        self.case_dir = case_dir
        self.result = None
        self._n_sweeps = max(1, len(case.problem["sweep_solver"]))
        self._done = 0
        self._buffer = ""

        os.makedirs(case_dir, exist_ok=True)
        for old in ("result.json", "Zc.mat"):                 # a previous run in this folder
            p = os.path.join(case_dir, old)
            if os.path.exists(p):
                os.replace(p, os.path.join(case_dir, old + ".previous"))
        for sub in ("fields", "op", "Results"):                          # keep earlier maps: rename, never delete
            fdir = os.path.join(case_dir, sub)
            if os.path.isdir(fdir):
                k = 1
                while os.path.exists(f"{fdir}.previous{k}"):
                    k += 1
                os.replace(fdir, f"{fdir}.previous{k}")
        if not resume:
            with open(os.path.join(case_dir, "case.json"), "w") as fh:
                json.dump({"case": case.to_json(), "n_jobs": n_jobs, "export_fields": bool(export_fields),
                           "field_drives": field_drives, **(extra_meta or {})}, fh)

        root = QVBoxLayout(self)
        self.status = QLabel("Starting ...")
        root.addWidget(self.status)
        from .busy import ActivityStrip
        self.activity = ActivityStrip(self, "Running")
        self.activity.setToolTip("The gear turns while the solver runs. CPU and memory are those of the solver "
                                 "process and its parallel workers, read every second: CPU above zero means it is "
                                 "working, even when the log is quiet (one frequency can take minutes).")
        root.addWidget(self.activity)
        self.bar = QProgressBar()
        self.bar.setFormat(f"%v of {self._n_sweeps} frequencies solved")
        self.bar.setRange(0, self._n_sweeps)
        root.addWidget(self.bar)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(400)
        root.addWidget(self.log, 1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.buttons.rejected.connect(self._cancel)
        root.addWidget(self.buttons)

        self.proc = QProcess(self)
        self.proc.setProcessChannelMode(QProcess.MergedChannels)
        self.proc.setWorkingDirectory(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(lambda _e: self._finished(-1, None))
        self.proc.started.connect(lambda: self.activity.attach(self.proc.processId()))
        self.proc.start(sys.executable, ["-m", "app.pypeec_run", case_dir, "--max-gb", f"{max_gb:g}"])

    def _read(self):
        self._buffer += bytes(self.proc.readAllStandardOutput()).decode("utf-8", "replace")
        *lines, self._buffer = self._buffer.split("\n")
        for line in lines:
            line = line.rstrip()
            if not line or ": debug " in line:
                continue
            self.activity.output_seen()
            self.log.appendPlainText(line)
            if "sweep /" in line and ": exit" in line:
                self._done += 1
                self.bar.setValue(min(self._done, self._n_sweeps))
                self.status.setText(f"Solved {self._done} of {self._n_sweeps} frequencies"
                                    + (" - the others are still solving" if self._done < self._n_sweeps else ""))
            elif "sweep /" in line and ": enter" in line and self._done == 0:
                self.status.setText(f"Solving {self._n_sweeps} frequencies (in parallel where memory allows): "
                                    f"each can take minutes, with no output while it iterates")
            elif "PEEC-RUN" in line:
                self.status.setText(line.split("PEEC-RUN :", 1)[-1].strip())

    def _cancel(self):
        if self.proc.state() != QProcess.NotRunning:
            self.status.setText("Stopping ...")
            self.proc.kill()
        else:
            self.reject()

    def _finished(self, _code, _status):
        self._read()
        self.activity.stop("Ran")
        path = os.path.join(self.case_dir, "result.json")
        try:
            with open(path) as fh:
                self.result = json.load(fh)
        except (OSError, ValueError):
            self.result = {"status": "failed", "message": "the solver process ended without a result"}
        if self.result.get("status") == "running":            # killed
            self.result["status"] = "cancelled"
        self.buttons.clear()
        if self.result.get("status") == "finished":
            self.accept()
        else:
            self.status.setText(f"{self.result.get('status')}: {self.result.get('message', '')}"[:300])
            close = self.buttons.addButton(QDialogButtonBox.Close)
            close.clicked.connect(self.reject)


def summarize_zc(zc_path: str, port_names) -> str:
    """Small R / L table (first and last frequency) for the result message."""
    from .spice_gen import parse_zc_mat
    freqs, mats = parse_zc_mat(zc_path)
    lines = [f"{'port':16s} {'R (mOhm)':>24s}   {'L (nH)':>22s}",
             f"{'':16s} {'at %.3g Hz' % freqs[0]:>11s} {'at %.3g Hz' % freqs[-1]:>12s}   "
             f"{'at %.3g Hz' % freqs[0]:>10s} {'at %.3g Hz' % freqs[-1]:>11s}"]
    for i, name in enumerate(port_names):
        z0, z1 = mats[0][i, i], mats[-1][i, i]
        l0 = z0.imag / (2 * math.pi * freqs[0]) * 1e9 if freqs[0] > 0 else float("nan")
        l1 = z1.imag / (2 * math.pi * freqs[-1]) * 1e9 if freqs[-1] > 0 else float("nan")
        lines.append(f"{name:16s} {z0.real * 1e3:11.3f} {z1.real * 1e3:12.3f}   {l0:10.3f} {l1:11.3f}")
    return "\n".join(lines)
