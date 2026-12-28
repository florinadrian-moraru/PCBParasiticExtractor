"""Operating-point GUI: place components and current terminals, and the dialog that turns a CSV of
current waveforms into harmonics, builds the PyPEEC case and reviews its cost."""
from __future__ import annotations

import math
import os

import numpy as np
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QRadioButton,
    QSizePolicy, QSpinBox, QSplitter, QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .components import ComponentError, describe, impedance
from .pypeec_gen import PeecBuildError, PeecSettings, build_case, estimate_cost, pick_n_jobs, suggest_settings
from .waveforms import (
    GEN_SAMPLES, GEN_SHAPES, WaveformError, choose_harmonics, coverage_curve, estimate_fundamental, gen_check, gen_describe,
    PWL_DEFAULT, envelope_harmonics, envelope_spectrum, format_pwl, generate, parse_pwl, reference_current_lines, harmonics_for_case, read_csv, spectrum, window_waveform,
)


# ------------------------------------------------------------------------------- component dialog

class ComponentDialog(QDialog):
    """Name, side and impedance model of a two-terminal part. Starts from the last values used, so a
    row of identical capacitors is one click pair + Enter each."""

    def __init__(self, name: str, side: str, sides: list, last_model: dict = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Component between the two pads")
        self._curves_shown = None
        outer = QHBoxLayout(self)
        lay = QVBoxLayout()
        outer.addLayout(lay)
        form = QFormLayout()
        self.name = QLineEdit(name)
        form.addRow("Name", self.name)
        self.side = QComboBox()
        self.side.addItems(sides)
        if side in sides:
            self.side.setCurrentText(side)
        form.addRow("Mounted on", self.side)
        lay.addLayout(form)

        box = QGroupBox("Impedance")
        bl = QVBoxLayout(box)
        self.rb_rlc = QRadioButton("Series C - ESR - ESL (C = 0: a resistor / inductor)")
        self.rb_spice = QRadioButton("SPICE model (R/L/C subcircuit, e.g. a Murata / TDK / KEMET capacitor .lib)")
        bl.addWidget(self.rb_rlc)
        rl = QFormLayout()
        m = last_model or {"type": "rlc", "C": 1e-6, "R": 5e-3, "L": 0.5e-9}
        self.c_nf = self._spin(0, 1e9, 4, m.get("C", 1e-6) * 1e9 if m.get("type") == "rlc" else 1000.0)
        self.r_mohm = self._spin(0, 1e9, 4, m.get("R", 5e-3) * 1e3 if m.get("type") == "rlc" else 5.0)
        self.l_nh = self._spin(0, 1e6, 4, m.get("L", 0.5e-9) * 1e9 if m.get("type") == "rlc" else 0.5)
        rl.addRow("C (nF)", self.c_nf)
        rl.addRow("ESR (mOhm)", self.r_mohm)
        rl.addRow("ESL (nH)", self.l_nh)
        bl.addLayout(rl)
        bl.addWidget(self.rb_spice)
        row = QHBoxLayout()
        self.path = QLineEdit(m.get("path", "") if m.get("type") == "spice" else "")
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        row.addWidget(self.path, 1)
        row.addWidget(browse)
        bl.addLayout(row)
        self.rb_curves = QRadioButton("Measured curves (.csv): ESR, |Z|, C over bias / temperature")
        self.rb_curves.setToolTip("CSV files of Murata SimSurfing, the TDK Product Center or your own table. ESR, C and "
                                  "ESL are then taken from the curves at every simulated frequency.")
        bl.addWidget(self.rb_curves)
        from .curve_panel import CurvePanel
        self.curves = CurvePanel(m if m.get("type") == "curves" else None)
        bl.addWidget(self.curves.controls)
        outer.addWidget(self.curves, 1)
        self.rb_short = QRadioButton("Short circuit: an ideal link between the two pads (no resistance, no inductance)")
        self.rb_short.setToolTip("Closes the current loop where a part is not modelled, e.g. across the two pins of a "
                                 "transformer winding, so the current has its return path through the board. Its "
                                 "loss (1 uOhm) is reported with the components, not with the copper.")
        bl.addWidget(self.rb_short)
        self.check = QLabel("")
        self.check.setWordWrap(True)
        bl.addWidget(self.check)
        lay.addWidget(box)
        {"spice": self.rb_spice, "short": self.rb_short, "curves": self.rb_curves}.get(m.get("type"), self.rb_rlc).setChecked(True)
        for w in (self.rb_rlc, self.rb_spice, self.rb_curves, self.rb_short):
            w.toggled.connect(self._update)
        self.curves.changed.connect(self._update)
        self.curves.changed.connect(lambda: QTimer.singleShot(0, self._fit))
        self.path.textChanged.connect(self._update)
        for w in (self.c_nf, self.r_mohm, self.l_nh):
            w.valueChanged.connect(self._update)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        # Enter = OK: the other buttons (Browse..., Add .csv files..., From a simulation...) must not take it
        for b in self.findChildren(QPushButton):
            b.setAutoDefault(False)
        self.buttons.button(QDialogButtonBox.Ok).setDefault(True)
        self._update()

    @staticmethod
    def _spin(lo, hi, dec, val):
        w = QDoubleSpinBox()
        w.setRange(lo, hi)
        w.setDecimals(dec)
        w.setValue(val)
        return w

    def _browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "SPICE model of the part", os.path.dirname(self.path.text()),
                                           "SPICE (*.lib *.sub *.mod *.cir *.txt);;All files (*)")
        if p:
            self.path.setText(p)

    def model(self) -> dict:
        if self.rb_short.isChecked():
            return {"type": "short"}
        if self.rb_spice.isChecked():
            return {"type": "spice", "path": self.path.text().strip()}
        if self.rb_curves.isChecked():
            return self.curves.model()
        return {"type": "rlc", "C": self.c_nf.value() * 1e-9, "R": self.r_mohm.value() * 1e-3,
                "L": self.l_nh.value() * 1e-9}

    def _fit(self):
        """Size to the content, with the height the wrapped texts need at the final width."""
        if not self._curves_shown:
            self.adjustSize()
            return
        w = max(self.width(), self.sizeHint().width())
        self.resize(w, max(self.sizeHint().height(), self.layout().totalHeightForWidth(w)))

    def _update(self, *_):
        ok = self.buttons.button(QDialogButtonBox.Ok)
        on = self.rb_curves.isChecked()
        if on != self._curves_shown:
            self._curves_shown = on
            self.curves.setVisible(on)
            self.curves.controls.setVisible(on)
            QTimer.singleShot(0, self._fit)
        try:
            m = self.model()
            zs = [impedance(m, f) for f in (1e5, 1e6, 1e7)]
            self.check.setText("|Z| at 100 kHz / 1 MHz / 10 MHz: " +
                               " / ".join(f"{abs(z) * 1e3:.4g} mOhm" for z in zs) + f"   ({describe(m)})")
            ok.setEnabled(bool(self.name.text().strip()))
        except (ComponentError, OSError, ValueError, KeyError) as exc:
            self.check.setText(f"Model not usable: {exc}")
            ok.setEnabled(False)


class DriveTerminalDialog(QDialog):
    """A new current terminal at the clicked pad, or this pad added to an existing terminal."""

    def __init__(self, default_name: str, existing: list, parent=None, on_hole: bool = False):
        super().__init__(parent)
        self.setWindowTitle("Current terminal at this pad")
        form = QFormLayout(self)
        self.target = QComboBox()
        self.target.addItem("(new terminal)")
        self.target.addItems(existing)
        form.addRow("Add the pad to", self.target)
        self.name = QLineEdit(default_name)
        form.addRow("New terminal name", self.name)
        self.ref = QCheckBox("0 V reference (takes whatever current balances the network; one per network)")
        form.addRow("", self.ref)
        self.through = QCheckBox("Pin through the hole: the pad on every layer and the plated hole between them\n"
                                 "carry the current together (a pin soldered in the hole)")
        self.through.setChecked(on_hole)
        self.through.setEnabled(on_hole)
        self.through.setToolTip("Off: the current enters/leaves the pad on the top (or first) copper layer only and "
                                "reaches the other layers through the hole's barrel." if on_hole else
                                "This pad is not on a plated hole.")
        form.addRow("", self.through)
        self.target.currentIndexChanged.connect(lambda i: (self.name.setEnabled(i == 0), self.ref.setEnabled(i == 0),
                                                           self.through.setEnabled(i == 0 and on_hole)))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)


# ------------------------------------------------------------------------- operating-point dialog


def _fmt_scale(c: str, s: float) -> str:
    return c if s == 1 else f"{c} x {s:g}".replace("x -", "x \u2212")


def paired_terminals(mp: dict) -> list:
    """The mapped terminals with each pair that carries one current with opposite signs (the two pins of a part:
    same column, scales s and -s) merged into one entry, for the plots: [(label, first terminal, column, scale)].
    The label reads 'J1_VIN = \u2212J1_GND: I(V1) x \u22121'; a terminal without a partner keeps 'L1_IN: I(L1)'."""
    items = list(mp.items())
    used, out = set(), []
    for i, (t, (c, s)) in enumerate(items):
        if t in used:
            continue
        mate = next((u for u, (cu, su) in items[i + 1:] if u not in used and cu == c and su == -s and s != 0), None)
        used.add(t)
        if mate is not None:
            used.add(mate)
            out.append((f"{t} = \u2212{mate}: {_fmt_scale(c, s)}", t, c, s))
        else:
            out.append((f"{t}: {_fmt_scale(c, s)}", t, c, s))
    return out


class SpectrumWindow(QDialog):
    """FFT of the current waveforms as bars over frequency (solved harmonics solid, the rest faded), and
    below it the share of the loss-weighted spectrum that the N strongest harmonics cover. Follows the
    operating-point dialog live."""

    COLORS = ("#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b", "#e377c2", "#17becf")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Spectrum of the terminal currents")
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.resize(900, 640)
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
        from matplotlib.figure import Figure
        lay = QVBoxLayout(self)
        opts = QHBoxLayout()
        self.log_f = QCheckBox("Logarithmic frequency axis")
        self.log_a = QCheckBox("Logarithmic amplitude axis")
        self.log_a.setChecked(True)
        self.upto = QSpinBox()
        self.upto.setRange(5, 2048)
        self.upto.setValue(60)
        self.upto.setPrefix("show up to harmonic ")
        self.amp = QComboBox()
        self.amp.addItems(["rms per harmonic (A)", "peak per harmonic (A)", "relative to the fundamental (dB)"])
        for w in (self.log_f, self.log_a):
            w.toggled.connect(self._draw)
        self.upto.valueChanged.connect(self._draw)
        self.amp.currentIndexChanged.connect(self._draw)
        for w in (self.amp, self.log_a, self.log_f, self.upto):
            opts.addWidget(w)
        opts.addStretch(1)
        lay.addLayout(opts)
        self.fig = Figure(figsize=(9, 6), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.fig)
        lay.addWidget(NavigationToolbar2QT(self.canvas, self))
        lay.addWidget(self.canvas, 1)
        self.note = QLabel("")
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        self._data = None
        self._user_upto = False
        self.upto.editingFinished.connect(lambda: setattr(self, "_user_upto", True))

    def set_data(self, sp, series: list, keep: list, dc: bool, keep_fraction: float, max_h: int, note: str = "",
                 env_series: list = None):
        """series = [(label, peak phasors indexed by harmonic number)]; keep = solved harmonic numbers;
        env_series (whole-record spectrum) = [(label, column, scale)] for the rms-per-period plot."""
        self._data = (sp, series, list(keep), dc, keep_fraction, max_h, env_series)
        if not self._user_upto:
            self.upto.blockSignals(True)
            self.upto.setValue(int(min(2048, max(40, 2 * max(keep or [1]) + 10))))
            self.upto.blockSignals(False)
        self.note.setText(note)
        self._draw()

    def clear(self, msg: str):
        self._data = None
        self.note.setText(msg)
        self.fig.clear()
        self.canvas.draw_idle()

    def _draw(self, *_):
        from matplotlib.ticker import EngFormatter
        self.fig.clear()
        if not self._data:
            self.canvas.draw_idle()
            return
        sp, series, keep, dc, keep_fraction, max_h, env_series = self._data
        if env_series and sp.envelope is not None:
            ax, ax2, ax3 = self.fig.subplots(3, 1, height_ratios=[3, 1.3, 1.5])
            e = sp.envelope
            tms = (e["t_start"] + (np.arange(e["n"]) + 0.5) * e["T"]) * 1e3
            for si, (label, col, sc) in enumerate(env_series):
                Xc = e["X"][col]
                r = np.sqrt(np.abs(Xc[:, 0]) ** 2 + 0.5 * (np.abs(Xc[:, 1:]) ** 2).sum(1)) * abs(sc)
                ax3.plot(tms, r, color=self.COLORS[si % len(self.COLORS)], lw=1.2, label=f"{label}: rms per period")
                ax3.plot([tms[e["crest"]]], [r[e["crest"]]], "o", color=self.COLORS[si % len(self.COLORS)])
            ax3.axvline(tms[e["crest"]], color="0.4", lw=0.8, ls=":")
            ax3.annotate(" crest period", (tms[e["crest"]], ax3.get_ylim()[1]), fontsize=8, va="top", color="0.3")
            ax3.set_xlabel("time in the record (ms)")
            ax3.set_ylabel("A rms\n(each period)", fontsize=8)
            ax3.grid(True, alpha=0.3)
            ax3.legend(fontsize=8, loc="upper left", bbox_to_anchor=(1.01, 1.0), borderaxespad=0.0)
        else:
            ax, ax2 = self.fig.subplots(2, 1, height_ratios=[3, 1.3])
        K = min(self.upto.value(), len(sp.harmonics) - 1)
        k = np.arange(1, K + 1)
        f = k * sp.f0
        mode = self.amp.currentIndex()
        keep_set = set(keep)
        solved = np.array([kk in keep_set for kk in k])
        n = len(series)
        width = 0.8 * sp.f0 / max(n, 1)
        floor = None
        tops = []
        for si, (label, ph) in enumerate(series):
            amp = np.abs(ph[1:K + 1])
            if mode == 0:
                y = amp / np.sqrt(2)
            elif mode == 1:
                y = amp
            else:
                y = 20 * np.log10(np.maximum(amp, 1e-30) / max(amp[0], 1e-30))
            tops.append(y)
            col = self.COLORS[si % len(self.COLORS)]
            off = (si - (n - 1) / 2) * width               # several series: bars side by side
            xs = f + (0 if self.log_f.isChecked() else off)
            if mode == 2:
                base = -120.0
            elif self.log_a.isChecked():
                base = max(np.max(y) * 1e-6, 1e-12)
            else:
                base = 0.0
            floor = base if floor is None else min(floor, base)
            yy = np.maximum(y, base)
            show_dc = dc and abs(ph[0]) > 0 and mode != 2 and not self.log_f.isChecked()
            lab = f"{label} (DC {ph[0].real:.4g} A)" if show_dc else label
            if self.log_f.isChecked():                      # on a log axis, equal-width stems instead of bars
                ax.vlines(xs[solved], base, yy[solved], colors=col, lw=3, label=lab)
                ax.vlines(xs[~solved], base, yy[~solved], colors=col, lw=3, alpha=0.25)
            else:
                ax.bar(xs[solved], (yy - base)[solved], bottom=base, width=width, color=col, label=lab)
                ax.bar(xs[~solved], (yy - base)[~solved], bottom=base, width=width, color=col, alpha=0.25)
            if show_dc:
                ax.bar([0.0 + off], [max(abs(ph[0].real), base) - base], bottom=base, width=width, color=col,
                       hatch="//", edgecolor="white")
        ax.set_xscale("log" if self.log_f.isChecked() else "linear")
        if mode != 2:
            ax.set_yscale("log" if self.log_a.isChecked() else "linear")
            if self.log_a.isChecked() and tops:
                top = max(float(np.max(t)) for t in tops)
                ax.set_ylim(max(top * 1e-5, 1e-12), top * 2.0)
        else:
            ax.set_ylim(-100, 5)
        ax.set_ylabel(["A rms", "A peak", "dB re. fundamental"][mode])
        ax.xaxis.set_major_formatter(EngFormatter(unit="Hz"))
        if not self.log_f.isChecked():
            ax.set_xlim(-0.8 * sp.f0, (K + 0.8) * sp.f0)
        ax.grid(True, which="both", alpha=0.3)
        from matplotlib.patches import Patch
        hs, ls = ax.get_legend_handles_labels()
        hs += [Patch(facecolor="0.35", label="solid: solved"), Patch(facecolor="0.35", alpha=0.25, label="faded: left out")]
        if dc and mode != 2 and not self.log_f.isChecked():
            hs.append(Patch(facecolor="0.35", hatch="//", edgecolor="white", label="hatched: DC"))
        ax.legend(handles=hs, fontsize=8, loc="upper left", bbox_to_anchor=(1.01, 1.0), borderaxespad=0.0)
        f0 = sp.f0
        top = ax.secondary_xaxis("top", functions=(lambda x: x / f0, lambda h: h * f0))
        top.set_xlabel("harmonic number", fontsize=8)
        top.tick_params(labelsize=8)
        kept_txt = ", ".join(str(x) for x in keep[:25]) + (" ..." if len(keep) > 25 else "")
        ax.set_title(f"f0 = {sp.f0:.6g} Hz; solved: {'DC + ' if dc else ''}{len(keep)} harmonic(s): {kept_txt}",
                     fontsize=9)
        # coverage of the loss-weighted spectrum vs number of harmonics
        cov = coverage_curve(sp, [s for s in sp.phasors]) if sp.phasors else np.ones(1)
        nn = np.arange(1, len(cov) + 1)
        ax2.plot(nn, 100 * cov, "-", color="0.3", lw=1.5)
        nk = len(keep)
        ax2.axvline(nk, color="#d62728", lw=1, ls="--")
        ax2.axhline(100 * keep_fraction, color="#2ca02c", lw=1, ls=":")
        if nk <= len(cov):
            ax2.plot([nk], [100 * cov[nk - 1]], "o", color="#d62728")
            ax2.annotate(f" {nk} harmonics: {100 * cov[nk - 1]:.2f} %", (nk, 100 * cov[nk - 1]), fontsize=8,
                         va="top")
        ax2.set_xlim(0.5, max(min(len(cov), max(3 * nk, 20)), 2) + 0.5)
        lo = 100 * cov[0]
        ax2.set_ylim(max(0.0, min(lo, 100 * keep_fraction) - 5), 100.5)
        from matplotlib.ticker import MaxNLocator
        ax2.xaxis.set_major_locator(MaxNLocator(integer=True))
        ax2.set_xlabel("number of harmonics solved (strongest first)")
        ax2.set_ylabel("% of loss-weighted\nspectrum covered", fontsize=8)
        ax2.grid(True, alpha=0.3)
        self.canvas.draw_idle()


class OperatingPointDialog(QDialog):
    """CSV of terminal currents -> fundamental, whole periods, FFT -> harmonics to solve -> case."""

    def __init__(self, model, parent=None, last_csv: str = "", last_gen: dict = None):
        super().__init__(parent)
        self.setWindowTitle("Operating point: copper loss, current density and voltage drop from waveforms")
        self.resize(900, 880)
        self._model = model
        self._w = None
        self._case = None
        self._harm = None
        self._sugg = None
        self._spec_win = None
        self._spec_args = None
        self._wave_win = None
        self._wave_args = None
        self._env_cache = (None, None)
        self._env = None
        root = QVBoxLayout(self)
        # the sections sit in a vertical splitter: drag the bars between them to give the terminal table or
        # the messages more room (the sizes are remembered)
        self.split = QSplitter(Qt.Vertical)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(7)
        root.addWidget(self.split, 1)

        top = QGroupBox("Current waveforms")
        tl = QVBoxLayout(top)
        srow = QHBoxLayout()
        self.rb_csv = QRadioButton("Waveform file (QSpice .qraw, LTspice / ngspice .raw, CSV, oscilloscope ...)")
        self.rb_gen = QRadioButton("Built-in waveform")
        grp = QButtonGroup(self)
        grp.addButton(self.rb_csv)
        grp.addButton(self.rb_gen)
        srow.addWidget(self.rb_csv)
        srow.addWidget(self.rb_gen)
        srow.addStretch(1)
        self.spec_btn = QPushButton("Show spectrum (FFT)...")
        self.spec_btn.setToolTip("Bar graph of the harmonics of the mapped currents: which ones are solved, and how much "
                                 "of the loss-weighted spectrum N harmonics cover. Follows the settings here live.")
        self.spec_btn.clicked.connect(self._show_spectrum)
        self.wave_btn = QPushButton("Show waveform...")
        self.wave_btn.setToolTip("The mapped currents in time (CSV or built-in): the whole record with the part that "
                                 "is analysed shaded, and one period with the current the field solve uses. Follows "
                                 "the settings here live.")
        self.wave_btn.clicked.connect(self._show_wave)
        srow.addWidget(self.wave_btn)
        srow.addWidget(self.spec_btn)
        tl.addLayout(srow)
        self.src_stack = QStackedWidget()
        # page 0: CSV
        p0 = QWidget()
        p0l = QVBoxLayout(p0)
        p0l.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.csv = QLineEdit(last_csv)
        self.csv.setPlaceholderText("time in s in the first column, currents in A in the others")
        b = QPushButton("Browse...")
        b.clicked.connect(self._browse)
        row.addWidget(self.csv, 1)
        row.addWidget(b)
        p0l.addLayout(row)
        self.csv_info = QLabel("")
        self.csv_info.setWordWrap(True)
        p0l.addWidget(self.csv_info)
        self.src_stack.addWidget(p0)
        # page 1: generator
        p1 = QWidget()
        self.gen_form = QFormLayout(p1)
        self.gen_form.setContentsMargins(0, 0, 0, 0)
        g = last_gen or {}
        self.g_shape = QComboBox()
        self.g_shape.addItems(["sine", "triangle", "trapezoid / rectangular", "sawtooth", "piecewise linear (PWL)"])
        self.g_shape.setCurrentIndex(GEN_SHAPES.index(g.get("shape", "triangle")))
        self.gen_form.addRow("Shape", self.g_shape)

        def spin(lo, hi, dec, val, suffix, tip=""):
            s = QDoubleSpinBox()
            s.setRange(lo, hi)
            s.setDecimals(dec)
            s.setValue(val)
            s.setSuffix(suffix)
            s.setToolTip(tip)
            s.valueChanged.connect(self._regen)
            return s
        self.g_f = spin(0.001, 1e9, 3, g.get("f", 125e3), " Hz")
        self.g_amp = spin(0, 1e6, 4, g.get("amplitude", 15.0), " A",
                          "Half of peak-to-peak: the waveform swings between offset - amplitude and offset + amplitude.")
        self.g_off = spin(-1e6, 1e6, 4, g.get("offset", 0.0), " A", "DC bias: the centre of the swing.")
        self.g_rise = spin(0, 1e6, 4, g.get("rise_s", 4e-6) * 1e6, " us",
                           "Triangle: time from the low to the high level (half the period = symmetric). "
                           "Trapezoid: edge time low -> high.")
        self.g_fall = spin(0, 1e6, 4, g.get("fall_s", 0.0) * 1e6, " us",
                           "Sawtooth: time of the falling edge (0 = ideal). Trapezoid: edge time high -> low.")
        self.g_on = spin(0, 1e6, 4, g.get("on_s", 4e-6) * 1e6, " us",
                         "Pulse width at the 50 % level (with zero edges: the time at the high level).")
        self.gen_form.addRow("Frequency", self.g_f)
        self.gen_form.addRow("Amplitude (half of peak-to-peak)", self.g_amp)
        self.gen_form.addRow("Offset (DC bias)", self.g_off)
        self.g_ac = QCheckBox("AC only: remove the mean (offset ignored) -- e.g. the current into a capacitor bank")
        self.g_ac.setChecked(bool(g.get("ac_only", False)))
        self.g_ac.toggled.connect(self._regen)
        self.gen_form.addRow("", self.g_ac)
        self.gen_form.addRow("Rise time", self.g_rise)
        self.gen_form.addRow("On-time (at 50 %)", self.g_on)
        self.gen_form.addRow("Fall time", self.g_fall)
        self.g_pwl_box = QWidget()
        pl = QVBoxLayout(self.g_pwl_box)
        pl.setContentsMargins(0, 0, 0, 0)
        self.g_pwl = QPlainTextEdit(format_pwl(g.get("pwl") or PWL_DEFAULT))
        self.g_pwl.setMaximumHeight(120)
        self.g_pwl.setToolTip("One point per line: time in us, current in A (e.g. '4.2, -15'). Separators: comma, "
                              "semicolon, tab or space; paste two columns from Excel. Times within one period "
                              "(0 ... 1/frequency), not decreasing; the same time twice = a vertical step. The "
                              "waveform is linear between the points and runs from the last point back to the "
                              "first one across the period boundary. Offset adds to all points.")
        self.g_pwl.textChanged.connect(self._regen)
        pl.addWidget(self.g_pwl)
        prow = QHBoxLayout()
        b_per = QPushButton("Period = last point")
        b_per.setToolTip("Set the frequency so that the period ends at the time of the last point.")
        b_per.clicked.connect(self._pwl_period_from_points)
        prow.addWidget(b_per)
        self.g_pwl_hint = QLabel("")
        prow.addWidget(self.g_pwl_hint, 1)
        pl.addLayout(prow)
        self.gen_form.addRow("Points (us, A)", self.g_pwl_box)
        erow = QHBoxLayout()
        self.g_env = QCheckBox("Half-sine envelope over")
        self.g_env.setChecked(bool(g.get("envelope_ms", 0.0)))
        self.g_env.setToolTip("Multiply the waveform by |sin(pi t / record)| over a record of this length: the envelope of "
                              "a rectified line (10 ms at 50 Hz). Amplitude and offset are the crest values. The record "
                              "is then analysed as a whole ('Whole record, averaged over the envelope').")
        self.g_env_ms = QDoubleSpinBox()
        self.g_env_ms.setRange(0.01, 1000)
        self.g_env_ms.setDecimals(3)
        self.g_env_ms.setValue(float(g.get("envelope_ms") or 10.0))
        self.g_env_ms.setSuffix(" ms")
        self.g_env.toggled.connect(self._regen)
        self.g_env_ms.valueChanged.connect(self._regen)
        erow.addWidget(self.g_env)
        erow.addWidget(self.g_env_ms)
        erow.addStretch(1)
        self.gen_form.addRow("Envelope", erow)
        self.g_info = QLabel("")
        self.g_info.setWordWrap(True)
        self.gen_form.addRow("", self.g_info)
        self.g_shape.currentIndexChanged.connect(self._shape_changed)
        self.src_stack.addWidget(p1)
        tl.addWidget(self.src_stack)
        form = QFormLayout()
        frow = QHBoxLayout()
        self.f0 = QDoubleSpinBox()
        self.f0.setRange(0.001, 1e9)
        self.f0.setDecimals(3)
        self.f0.setSuffix(" Hz")
        self.f0.setValue(100e3)
        self.det = QPushButton("Detect")
        self.det.clicked.connect(self._detect)
        frow.addWidget(self.f0, 1)
        frow.addWidget(self.det)
        form.addRow("Fundamental", frow)
        self.mode = QComboBox()
        self.mode.addItems(["Steady-state window: whole periods at the end of the record",
                            "Whole record, averaged over the envelope (modulated converters)"])
        self.mode.setToolTip(
            "Steady-state window: the current repeats from period to period; the last periods are analysed.\n"
            "Whole record: the current is modulated by a slow envelope (e.g. the line envelope of a PFC or a "
            "single-stage charger: record one half or one full line period). Every switching period is analysed; "
            "each harmonic is solved once at its rms amplitude over the record, so the loss is the time average "
            "(for the temperature), and the loss of every period, with its crest, follows from the same solves.")
        form.addRow("Analysis", self.mode)
        self.periods = QSpinBox()
        self.periods.setRange(1, 1000)
        self.periods.setValue(2)
        self._csv_periods = 2                       # the user's choice for CSV records (the generator uses 1)
        self.periods.valueChanged.connect(
            lambda v: setattr(self, "_csv_periods", v) if not self.rb_gen.isChecked() else None)
        self.periods.setToolTip("Whole periods at the END of the record (the steady state) used for the FFT. At most "
                                "the whole periods the record holds at the fundamental above.")
        form.addRow("Periods analysed", self.periods)
        self.keep = QDoubleSpinBox()
        self.keep.setRange(50, 99.999)
        self.keep.setDecimals(3)
        self.keep.setValue(99.5)
        self.keep.setSuffix(" %")
        self.keep.setToolTip("Harmonics are added, strongest first (weighted by sqrt(f) above the skin-effect "
                             "onset, as their copper loss), until this share of the total is covered.")
        form.addRow("Cover this share of the loss-weighted spectrum", self.keep)
        self.maxh = QSpinBox()
        self.maxh.setRange(1, 200)
        self.maxh.setValue(30)
        form.addRow("At most this many harmonics", self.maxh)
        tl.addLayout(form)
        tl.addStretch(1)
        self.split.addWidget(top)

        mapbox = QGroupBox("Which column feeds which terminal (current INTO the board is positive)")
        ml = QVBoxLayout(mapbox)
        self.map = QTableWidget(0, 3)
        self.map.setHorizontalHeaderLabels(["Terminal", "Column (CSV or I(gen))", "Sign / scale"])
        self.map.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.map.verticalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.map.setMinimumHeight(70)
        ml.addWidget(self.map)
        self.split.addWidget(mapbox)

        gb = QGroupBox("Grid")
        gl = QFormLayout(gb)
        self.cell = QDoubleSpinBox()
        self.cell.setRange(0.005, 5)
        self.cell.setDecimals(3)
        self.cell.setSingleStep(0.01)
        self.cell.setValue(0.2)
        self._cell_set_by_user = False
        self.cell.valueChanged.connect(lambda *_: setattr(self, "_cell_set_by_user", True))
        gl.addRow("Cell in the board plane (mm)", self.cell)
        self.nz = QSpinBox()
        self.nz.setRange(1, 12)
        gl.addRow("Voxels through the copper", self.nz)
        self.fastz = QCheckBox("Fast z grid (taller cells, scaled copper resistivity)")
        self.fastz.setChecked(True)
        self.fastz.setToolTip("One cell per copper layer, taller than the copper (up to the cell in the board plane), with the copper's "
                      "resistivity scaled per direction so that each layer keeps its real sheet resistance; the "
                      "spacing between the copper layers is kept. A 1.5 mm core takes ~10 cells instead of 43: "
                      "3-5 x faster, half the memory; copper loss within 0.02 % on the test board (harmonics up "
                      "to 300 kHz). Above ~1 MHz the resistance of a harmonic is a few % high (+2 % at 1 MHz). "
                      "Only with 1 voxel through the copper; untick for the uniform grid of the copper thickness.")
        self.nz.valueChanged.connect(lambda v: self.fastz.setEnabled(v <= 1))
        gl.addRow("", self.fastz)
        self.temp = QDoubleSpinBox()
        self.temp.setRange(-55, 250)
        self.temp.setDecimals(0)
        self.temp.setSingleStep(5)
        self.temp.setValue(20)
        self.temp.setToolTip("Copper temperature. Sets the resistivity of the copper, vias and terminal leads: "
                             "+0.393 % per K from 20 degC (100 degC = 1.31 x).")
        gl.addRow("Copper temperature (°C)", self.temp)
        self.sub_l = QCheckBox("Subtract the component blocks' own inductance (the part's ESL already has it)")
        self.sub_l.setChecked(True)
        gl.addRow("", self.sub_l)
        self.frames = QSpinBox()
        self.frames.setRange(0, 200)
        self.frames.setValue(24)
        self.frames.setToolTip("Time steps of one period written for the ParaView animation (0 = none). Each frame "
                               "is one map of the whole board on disk; the count can be changed later without "
                               "solving again (Extract > Remake Operating-Point Animation).")
        gl.addRow("Animation frames over one period", self.frames)
        self.max_gb = QDoubleSpinBox()
        self.max_gb.setRange(1, 512)
        self.max_gb.setDecimals(0)
        self.max_gb.setValue(16)
        gl.addRow("Stop above this memory (GB)", self.max_gb)
        self.split.addWidget(gb)

        self.info = QPlainTextEdit()
        self.info.setReadOnly(True)
        self.info.setMinimumHeight(50)
        self.split.addWidget(self.info)
        for i, st in enumerate((0, 3, 0, 2)):            # extra height goes to the table and the messages
            self.split.setStretchFactor(i, st)
        self._qs = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor")
        geo, spl = self._qs.value("op_dialog/geometry"), self._qs.value("op_dialog/splitter")
        if geo is not None:
            self.restoreGeometry(geo)
        if spl is not None:
            self.split.restoreState(spl)
        self.finished.connect(self._save_layout)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Run")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(400)
        self._timer.timeout.connect(self._review)
        for w in (self.f0, self.keep, self.cell):
            w.valueChanged.connect(self._changed)
        for w in (self.periods, self.maxh, self.nz, self.frames):
            w.valueChanged.connect(self._changed)
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self.sub_l.toggled.connect(self._changed)
        self.fastz.toggled.connect(self._changed)
        self.csv.editingFinished.connect(lambda: self._load())
        self.f0.valueChanged.connect(self._update_period_max)
        self._fill_map([])
        self._shape_rows()
        use_gen = bool(last_gen) and last_gen.get("active", False)
        (self.rb_gen if use_gen else self.rb_csv).setChecked(True)
        self.rb_csv.toggled.connect(self._source_changed)
        self._source_changed()

    # ---- waveform source
    def _save_layout(self, *_):
        self._qs.setValue("op_dialog/geometry", self.saveGeometry())
        self._qs.setValue("op_dialog/splitter", self.split.saveState())

    def _source_changed(self, *_):
        gen = self.rb_gen.isChecked()
        self.src_stack.setCurrentIndex(1 if gen else 0)
        # a stacked widget is as tall as its tallest page: let only the shown page count (the CSV page is
        # short, the generator page with the PWL editor tall), so no empty band under the CSV line
        for i in range(self.src_stack.count()):
            self.src_stack.widget(i).setSizePolicy(
                QSizePolicy.Preferred, QSizePolicy.Preferred if i == self.src_stack.currentIndex() else QSizePolicy.Ignored)
        self.src_stack.adjustSize()
        self.f0.setEnabled(not gen)
        self.det.setEnabled(not gen)
        self.mode.setEnabled(not gen)
        self.periods.setEnabled(not gen and not self._whole())
        if gen:
            self._regen()
        elif self.csv.text().strip() and os.path.isfile(self.csv.text().strip()):
            self._load()
        else:
            self._w = None
            self._fill_map([])
            self._review()

    def _whole(self) -> bool:
        return self.mode.currentIndex() == 1

    def _mode_changed(self, *_):
        self.periods.setEnabled(not self.rb_gen.isChecked() and not self._whole())
        self._changed()

    def _shape(self) -> str:
        return GEN_SHAPES[self.g_shape.currentIndex()]

    def _shape_rows(self):
        s = self._shape()
        vis = {self.g_rise: s in ("triangle", "trapezoid"), self.g_on: s == "trapezoid",
               self.g_fall: s in ("trapezoid", "sawtooth"), self.g_amp: s != "pwl", self.g_pwl_box: s == "pwl"}
        for w, v in vis.items():
            self.gen_form.setRowVisible(w, v)

    def _shape_changed(self, *_):
        """Show the parameters of this shape and start it from its usual form (the same fields mean different
        things per shape: a triangle's rise time is half the period, a trapezoid's an edge)."""
        s, T = self._shape(), 1.0 / self.g_f.value()
        self._shape_rows()
        widgets = (self.g_rise, self.g_fall, self.g_on)
        for w in widgets:
            w.blockSignals(True)
        if s == "triangle":
            self.g_rise.setValue(T / 2 * 1e6)
        elif s == "sawtooth":
            self.g_fall.setValue(0.0)
        elif s == "trapezoid":
            self.g_rise.setValue(T / 100 * 1e6)
            self.g_fall.setValue(T / 100 * 1e6)
            self.g_on.setValue(T / 2 * 1e6)
        for w in widgets:
            w.blockSignals(False)
        self._regen()

    def _pwl_points(self, strict: bool = False) -> list:
        try:
            return parse_pwl(self.g_pwl.toPlainText())
        except WaveformError:
            if strict:
                raise
            return []

    def _pwl_period_from_points(self):
        pts = self._pwl_points()
        if pts and pts[-1][0] > 0:
            self.g_f.setValue(1.0 / pts[-1][0])

    def generator_spec(self) -> dict:
        return dict(active=self.rb_gen.isChecked(), shape=self._shape(), f=self.g_f.value(),
                    pwl=[list(p) for p in self._pwl_points()],
                    amplitude=self.g_amp.value(), offset=self.g_off.value(), rise_s=self.g_rise.value() * 1e-6,
                    fall_s=self.g_fall.value() * 1e-6, on_s=self.g_on.value() * 1e-6, ac_only=self.g_ac.isChecked(),
                    envelope_ms=self.g_env_ms.value() if self.g_env.isChecked() else 0.0)

    def _regen(self, *_):
        if not self.rb_gen.isChecked():
            return
        spec = self.generator_spec()
        try:
            env_s = spec["envelope_ms"] * 1e-3
            if env_s and env_s * spec["f"] > 20000:
                raise WaveformError(f"{env_s * spec['f']:.0f} periods in the envelope: at most 20000.")
            if env_s and env_s * spec["f"] < 2:
                raise WaveformError("The envelope must be at least two periods long.")
            pwl = self._pwl_points(strict=True) if spec["shape"] == "pwl" else None
            if pwl:
                self.g_pwl_hint.setText(f"{len(pwl)} points, last at {pwl[-1][0] * 1e6:.4g} us; period "
                                        f"{1e6 / spec['f']:.4g} us")
            self._w = generate(spec["shape"], spec["f"], spec["amplitude"], spec["offset"], spec["rise_s"],
                               spec["fall_s"], spec["on_s"], periods=1, ac_only=spec["ac_only"],
                               envelope_s=env_s, samples=GEN_SAMPLES if not env_s else 512, pwl=pwl)
            self.g_off.setEnabled(not spec["ac_only"])
            self.g_env_ms.setEnabled(bool(env_s))
            self.mode.blockSignals(True)
            self.mode.setCurrentIndex(1 if env_s else 0)
            self.mode.blockSignals(False)
        except WaveformError as exc:
            self._w = None
            self.g_info.setText(f"<span style='color:#e05050'>{exc}</span>")
            self._review()
            return
        x = self._w.columns["I(gen)"][:-1]
        self.g_info.setText(f"Column I(gen): mean (DC) {x.mean():.4g} A, rms {np.sqrt((x ** 2).mean()):.4g} A, "
                            f"from {x.min():.4g} to {x.max():.4g} A"
                            + (f" over {len(x) // 512} periods" if env_s else "") +
                            ". Map it to the driven terminal(s) below (scale -1 for a terminal where it flows out).")
        self.f0.blockSignals(True)
        self.f0.setValue(spec["f"])
        self.f0.blockSignals(False)
        self.periods.blockSignals(True)
        self.periods.setMaximum(1000)
        self.periods.setValue(1)
        self.periods.setSuffix("")
        self.periods.blockSignals(False)
        if self._columns() != ["I(gen)"]:
            self._fill_map(["I(gen)"])
        self._changed()

    def _columns(self) -> list:
        if self.map.rowCount() == 0:
            return []
        cb = self.map.cellWidget(0, 1)
        return [cb.itemText(i) for i in range(1, cb.count())] if cb else []

    # ---- waveform window
    def _show_wave(self):
        if self._wave_win is None:
            try:
                from .waveform_window import WaveformWindow
                self._wave_win = WaveformWindow(self)
            except ImportError as exc:
                self.info.appendPlainText(f"\nThe waveform window needs matplotlib ({exc}).")
                return
        self._wave_win.show()
        self._wave_win.raise_()
        self._push_wave()

    def _push_wave(self):
        if self._wave_win is None or not self._wave_win.isVisible():
            return
        if self._wave_args is None:
            self._wave_win.clear("No waveform yet (choose a CSV or the built-in waveform).")
        else:
            self._wave_win.set_data(self._wave_args)

    def _set_wave(self, sp=None, mp=None, harm=None):
        """What the waveform window shows: the record, the mapped columns (all columns if none is mapped),
        the analysed part of the record and, once known, the solved harmonics."""
        if self._w is None:
            self._wave_args = None
            self._push_wave()
            return
        if mp:
            series = [(lab, c, s, t) for lab, t, c, s in paired_terminals(mp)]
        else:
            series = [(c, c, 1.0, None) for c in self._w.columns]
        window = crest = None
        whole = sp is not None and sp.envelope is not None
        if sp is not None:
            if whole:
                e = sp.envelope
                window = (e["t_start"], e["t_start"] + e["n"] * e["T"])
                crest = sp.t0
            else:
                window = (sp.t0, sp.t0 + sp.n_periods / sp.f0)
        src = ("Built-in waveform: " + gen_describe(self.generator_spec()) if self.rb_gen.isChecked()
               else os.path.basename(self.csv.text().strip()))
        self._wave_args = dict(w=self._w, series=series, f0=sp.f0 if sp is not None else None, window=window,
                               whole=whole, crest_t0=crest, harm=harm, source=src)
        self._push_wave()

    # ---- spectrum window
    def _show_spectrum(self):
        if self._spec_win is None:
            try:
                self._spec_win = SpectrumWindow(self)
            except ImportError as exc:
                self.info.appendPlainText(f"\nThe spectrum window needs matplotlib ({exc}).")
                return
        self._spec_win.show()
        self._spec_win.raise_()
        self._push_spectrum()

    def _push_spectrum(self):
        if self._spec_win is None or not self._spec_win.isVisible():
            return
        if self._spec_args is None:
            self._spec_win.clear("No waveform yet (choose a CSV or the built-in waveform, and map a column).")
        else:
            self._spec_win.set_data(*self._spec_args)

    # ---- CSV
    def _browse(self):
        p, _ = QFileDialog.getOpenFileName(self, "Current waveforms", os.path.dirname(self.csv.text()),
                                           "Waveforms (*.csv *.txt *.dat *.qraw *.raw);;QSpice (*.qraw);;"
                                           "LTspice / ngspice (*.raw);;CSV / text (*.csv *.txt *.dat);;"
                                           "All files (*)")
        if p:
            self.csv.setText(p)
            self._load(force=True)

    def _csv_key(self):
        path = self.csv.text().strip()
        try:
            st = os.stat(path)
            return (os.path.abspath(path), st.st_mtime_ns, st.st_size)
        except OSError:
            return (path, None, None)

    def _load(self, force: bool = False):
        # The file box emits editingFinished whenever it loses focus (e.g. a click into 'Periods analysed'):
        # read and detect again only if the file changed, or the user asked (Browse), or the record shown is
        # not this file (e.g. coming back from the built-in waveform). Reading again reset the user's settings.
        key = self._csv_key()
        if (not force and self._w is not None and key == getattr(self, "_csv_loaded", None)
                and self._w.source == self.csv.text().strip()):
            return
        try:
            path = self.csv.text().strip()
            if path.lower().endswith((".qraw", ".raw")):        # QSpice, LTspice, ngspice
                from .qraw import read_qraw
                self._w = read_qraw(path)
            else:
                self._w = read_csv(path)
            self._csv_loaded = key
        except (OSError, WaveformError, ValueError) as exc:
            self._w = None
            self.csv_info.setText(f"Cannot read: {exc}")
            self._fill_map([])
            self._review()
            return
        w = self._w
        dt = (w.t[-1] - w.t[0]) / max(1, len(w.t) - 1)
        dirs = {}
        if w.source.lower().endswith((".qraw", ".raw")):
            from .qraw import current_directions
            dirs = current_directions(w.source)
        cols_txt = ", ".join(c + (f" [{dirs[c.upper()]}]" if c.upper() in dirs else "") for c in w.columns)
        self.csv_info.setText(f"{len(w.t)} samples, {(w.t[-1] - w.t[0]) * 1e6:.4g} us, mean step {dt * 1e9:.4g} ns; "
                              f"columns: {cols_txt}"
                              + ("\n[a -> b]: the current flows from node a through the part to node b (the "
                                 "simulator's I(X)); give scale -1 where it flows OUT of the board's terminal."
                                 if dirs else ""))
        self._fill_map(list(w.columns))
        self._detect()

    def _detect(self):
        if self._w is None or self.rb_gen.isChecked():
            return
        cols = sorted({c for c, _ in self._mapping().values()}) or None   # the mapped currents, else all
        f = float(f"{estimate_fundamental(self._w, columns=cols):.5g}")
        self.f0.setValue(f)
        self._update_period_max()

    def _update_period_max(self, *_):
        """'Periods analysed' cannot exceed the whole periods in the record (at the current fundamental):
        the limit is shown in the box; the user's value is kept whenever it fits."""
        if self._w is None or self.rb_gen.isChecked():
            self.periods.setSuffix("")
            return
        span = self._w.t[-1] - self._w.t[0]
        mx = max(1, int(span * self.f0.value() * (1 + 1e-6)))
        self.periods.blockSignals(True)
        self.periods.setMaximum(mx)
        self.periods.setValue(max(1, min(self._csv_periods, mx)))
        self.periods.setSuffix(f"   (the record holds {mx} whole period{'s' if mx != 1 else ''})")
        self.periods.blockSignals(False)

    def _fill_map(self, cols):
        prev = {}                                           # keep what the user chose where it still applies
        for r in range(self.map.rowCount()):
            cb, sc = self.map.cellWidget(r, 1), self.map.cellWidget(r, 2)
            if cb is not None and self.map.item(r, 0) is not None:
                prev[self.map.item(r, 0).text()] = (cb.currentText(), sc.value())
            # Qt deletes a replaced cell widget with deleteLater(); when this runs before the dialog's own
            # exec() loop, that happens only after the dialog closes, so the old combo / spin box would sit
            # on top of the table at (0, 0). Take them out and hide them now.
            for c in (1, 2):
                old = self.map.cellWidget(r, c)
                if old is not None:
                    self.map.removeCellWidget(r, c)
                    old.hide()
        terms = [d for d in self._model.drive_terminals if not d.reference]
        self.map.setRowCount(len(terms))
        for r, d in enumerate(terms):
            it = QTableWidgetItem(d.name)
            self.map.setItem(r, 0, it)
            cb = QComboBox()
            cb.addItem("(none: 0 A)")
            cb.addItems(cols)
            old = prev.get(d.name, (None, 1.0))
            guess = next((c for c in cols if d.name.lower() in c.lower()), None)
            if old[0] in cols:
                cb.setCurrentText(old[0])
            elif guess:
                cb.setCurrentText(guess)
            elif cols == ["I(gen)"] and len(terms) == 1:   # one driven terminal: the generator feeds it
                cb.setCurrentText("I(gen)")
            cb.currentIndexChanged.connect(self._changed)
            self.map.setCellWidget(r, 1, cb)
            sc = QDoubleSpinBox()
            sc.setRange(-1e6, 1e6)
            sc.setDecimals(4)
            sc.setValue(old[1] if old[0] in cols else 1.0)
            sc.setToolTip("-1 if the column measures the current OUT of the board at this terminal; any factor "
                          "to scale (e.g. a probe ratio).")
            sc.valueChanged.connect(self._changed)
            self.map.setCellWidget(r, 2, sc)

    def _mapping(self):
        out = {}
        for r in range(self.map.rowCount()):
            col = self.map.cellWidget(r, 1).currentText()
            if col.startswith("("):
                continue
            out[self.map.item(r, 0).text()] = (col, self.map.cellWidget(r, 2).value())
        return out

    def _changed(self, *_):
        self._timer.start()

    # ---- review
    def settings(self) -> PeecSettings:
        return PeecSettings(cell_mm=self.cell.value(), nz_copper=self.nz.value(),
                            subtract_block_inductance=self.sub_l.isChecked(), copper_temp_c=self.temp.value(),
                            fast_z=self.fastz.isChecked())

    def case(self):
        return self._case

    def frames_value(self) -> int:
        return self.frames.value()

    def input_waveform(self) -> dict:
        """One period of the mapped input currents (for the waveform chart beside the animation)."""
        if self._w is None or getattr(self, "_sp", None) is None:
            return {}
        out = window_waveform(self._w, self._sp, self._mp)
        from .waveforms import omitted_harmonics
        out["omitted"] = omitted_harmonics(self._sp, [h["k"] for h in self._harm if not h.get("dc")], self._mp)
        if self._sp.envelope is not None and self._env:
            out["envelope"] = self._env               # whole record: the crest period above, and the envelope
        return out

    def max_gb_value(self) -> float:
        return self.max_gb.value()

    def n_jobs(self) -> int:
        return pick_n_jobs(self._case, self.max_gb.value()) if self._case else 1

    def _envelope_spectrum(self, cols):
        """Whole-record spectrum, cached (the FFT of every period of a long record takes a moment)."""
        spp = 512 if self.rb_gen.isChecked() else None
        key = (id(self._w), self.f0.value(), tuple(cols), spp)
        if self._env_cache[0] != key:
            from .waveforms import ENV_SAMPLES
            self._env_cache = (key, envelope_spectrum(self._w, self.f0.value(), spp or ENV_SAMPLES, columns=cols))
        return self._env_cache[1]

    def _review(self):
        ok = self.buttons.button(QDialogButtonBox.Ok)
        ok.setEnabled(False)
        self._case = None
        lines = []
        if not self._model.components:
            lines.append("No components placed (mode 'Place component'): only copper between the terminals.")
        if not self._model.drive_terminals:
            self.info.setPlainText("Place current terminals first (mode 'Place current terminal'), with one 0 V "
                                   "reference per network.")
            return
        self._spec_args = None
        if self._w is None:
            self.info.setPlainText("Fix the built-in waveform's timing (see above)." if self.rb_gen.isChecked()
                                   else "Choose the CSV with the terminal currents.")
            self._push_spectrum()
            self._set_wave()
            return
        mp = self._mapping()
        cols = sorted({c for c, _ in mp.values()}) or list(self._w.columns)
        whole = self._whole()
        try:
            sp = self._envelope_spectrum(cols) if whole else spectrum(self._w, self.f0.value(), self.periods.value(),
                                                                       columns=cols)
        except WaveformError as exc:
            self.info.setPlainText(str(exc))
            self._push_spectrum()
            self._set_wave(None, mp)
            return
        keep, rep = choose_harmonics(sp, self.keep.value() / 100.0, self.maxh.value())
        if mp:                                              # what each terminal gets (column x scale)
            series = [(lab, sp.phasors[c] * s) for lab, t, c, s in paired_terminals(mp)]
            note = ""
        else:
            series = [(c, sp.phasors[c]) for c in cols]
            note = "No column mapped to a terminal yet: all columns shown."
        note += (" Bars: harmonics of the currents (solid = solved, faded = left out). Lower plot: share of the "
                 "loss-weighted spectrum (|I|^2, weighted by sqrt(f) above ~3.5 MHz) covered by the N strongest "
                 "harmonics; the dotted line is the 'cover this share' setting, the dashed line the harmonics "
                 "actually solved (limited by 'at most this many').")
        if whole:
            note += (" Whole record: the bars are the rms of each harmonic over the record (the amplitudes solved); "
                     "the bottom plot is the rms current of every switching period over the record (crest marked).")
            env_series = [(lab, c, s) for lab, t, c, s in paired_terminals(mp)] if mp else \
                [(c, c, 1.0) for c in cols]
        else:
            env_series = None
        self._spec_args = (sp, series, keep, rep["dc"], self.keep.value() / 100.0, self.maxh.value(), note.strip(),
                           env_series)
        self._push_spectrum()
        if not mp:
            self._set_wave(sp, None)
            self.info.setPlainText("Map at least one column to a terminal.")
            return
        mapping = {t: (c, s) for t, (c, s) in mp.items()}
        if whole:
            self._harm, self._env = envelope_harmonics(sp, keep, rep["dc"], mapping)
        else:
            self._harm, self._env = harmonics_for_case(sp, keep, rep["dc"], mapping), None
        self._sp, self._mp = sp, mapping
        self._set_wave(sp, mapping, self._harm)
        if self.rb_gen.isChecked():
            lines.append("Built-in waveform I(gen): " + gen_describe(self.generator_spec()))
        if whole:
            e = self._env
            lines.append(f"Whole record: {e['n']} periods of {sp.f0:.6g} Hz = {e['n'] * e['T_s'] * 1e3:.4g} ms from "
                         f"t = {e['t_start_s'] * 1e3:.4g} ms"
                         + (f" ({e['leftover_s'] * 1e6:.3g} us at the end, not a whole period, left out)"
                            if e["leftover_s"] > 1e-3 * e["T_s"] else "") +
                         f". Crest period: #{e['crest'] + 1} at t = {e['crest_t_s'] * 1e3:.4g} ms. Each harmonic is "
                         f"solved at its rms amplitude over the record: the loss is the AVERAGE over the record; the "
                         f"loss of every period (and the crest) follows from the same solves.")
            lines.append(f"  Before the solve: the loss-weighted current of the crest period is {e['crest_to_mean']:.3g} x "
                         f"the average (the crest loss is about that much above the average loss).")
            if e["end_mismatch"] > 0.1:
                lines.append(f"  WARNING: the record starts and ends at different envelope levels ({100 * e['end_mismatch']:.0f} % "
                             f"of the crest): it does not seem to cover whole envelope periods, so the average depends "
                             f"on where it was cut. Export a whole number of envelope periods (e.g. 10 or 20 ms at 50 Hz).")
            if abs(e["f_drift_hz"]) > 0.005 * sp.f0:
                lines.append(f"  WARNING: the phase of the fundamental drifts from period to period as if the switching "
                             f"frequency were {sp.f0 + e['f_drift_hz']:.6g} Hz (or it varies over the record). The "
                             f"periods are cut at {sp.f0:.6g} Hz: set the fundamental right (Detect); a frequency that "
                             f"varies along the envelope is not modelled (the losses are taken at fixed harmonic "
                             f"frequencies).")
            if len(mapping) > 1 and e["coherence_min"] < 0.99:
                share = e.get("incoherent_share", 1 - e["coherence_min"])
                what = (f"the terminal currents do not keep the same ratio over the envelope (lowest coherence "
                        f"{e['coherence_min']:.3f} at harmonic {e['coherence_worst_k']}; 1 = same ratio in every "
                        f"period). Each harmonic is solved along its dominant pattern; weighted by each harmonic's "
                        f"expected loss, about {100 * share:.2g} % of the loss is left out")
                lines.append(("  WARNING: " + what + ".") if share > 0.02 else ("  Note: " + what + ": negligible."))
        lines.append(f"Fundamental {sp.f0:.6g} Hz, {sp.n_periods} period(s) analysed; solving "
                     f"{'DC + ' if rep['dc'] else ''}{len(keep)} harmonic(s): {', '.join(str(k) for k in keep)} "
                     f"(up to {rep['highest_hz'] / 1e6:.4g} MHz), covering {100 * rep['covered']:.3f} % of the "
                     f"loss-weighted spectrum.")
        for t, (c, s) in mp.items():
            mis = sp.period_mismatch.get(c, 0.0)
            lines.append(f"  {t}: column {c} x {s:g}: rms {rep['rms'][c] * abs(s):.4g} A, of which the solved "
                         f"harmonics {rep['rms_kept'][c] * abs(s):.4g} A"
                         + (f"  -- start/end of the window differ by {100 * mis:.1f} % of peak-to-peak: not a whole "
                            f"period or not steady state" if mis > 0.02 else ""))
        if not whole and sp.n_periods < self.periods.maximum() and not self.rb_gen.isChecked():
            try:                                            # does the record have an envelope the window misses?
                e = self._envelope_spectrum(cols).envelope
                if e["crest_to_mean"] > 1.15:
                    lines.append(f"  NOTE: the switching periods of this record differ: the loss-weighted current of the "
                                 f"strongest period is {e['crest_to_mean']:.3g} x the average over the record. The "
                                 f"window analyses only the last {sp.n_periods} period(s); for the average loss (the "
                                 f"temperature) choose 'Whole record, averaged over the envelope'.")
            except WaveformError:
                pass
        refs = [d.name for d in self._model.drive_terminals if d.reference]
        if len(mapping) > 1 and len(refs) == 1:
            lines += reference_current_lines(self._harm, refs[0], {t: c for t, (c, _s) in mapping.items()})
        dc_sum = sum(h["I"][t][0] for h in self._harm if h.get("dc") for t in h["I"])
        if rep["dc"]:
            lines.append(f"  DC into the board over the driven terminals: {dc_sum:.4g} A (the reference "
                         f"terminal(s) take {-dc_sum:.4g} A).")
        try:
            op = {"harmonics": self._harm}
            if self._sugg is None:
                self._sugg = suggest_settings(self._model, op=op)
                if not self._cell_set_by_user:            # a value the user typed always wins
                    self.cell.blockSignals(True)
                    self.cell.setValue(self._sugg.cell_mm)
                    self.cell.blockSignals(False)
            case = build_case(self._model, self.settings(), op=op)
        except (PeecBuildError, ComponentError, OSError) as exc:
            lines.append(f"\nCannot build the model: {exc}")
            self.info.setPlainText("\n".join(lines))
            return
        g = case.grid
        nj = pick_n_jobs(case, self.max_gb.value())
        t_s, gb = estimate_cost(case, nj)
        lines += ["",
                  f"Terminals: {', '.join(t['label'] + (' (0 V)' if t['reference'] else '') for t in case.terminals)};"
                  f" components: {len(case.components)}",
                  f"Grid: {g['nx']} x {g['ny']} x {g['nz']} = {g['cells'] / 1e6:.2f} million cells, voxel "
                  f"{g['dx_mm']:g} x {g['dy_mm']:g} x {g['dz_mm'] * 1000:.3g} um (suggested cell "
                  f"{self._sugg.cell_mm:g} mm)",
                  f"Solves: {len(case.harmonics)} (one per frequency, all currents at once), {nj} in parallel; "
                  f"rough cost {t_s / 60:.0f} min x ~2 with components (they need more solver passes), "
                  f"{gb:.1f} GB"]
        lines += [f"- {n}" for n in case.notes]
        from . import ref_check
        drv = {t["label"]: [(bool(h.get("dc")), complex(*h["I"][t["label"]])) for h in case.harmonics
                            if t["label"] in h["I"]] for t in case.terminals if not t["reference"]}
        rc = ref_check.check(case.terminals, case.components,
                             {**drv, **ref_check.estimated_currents(case.terminals, case.components, case.harmonics)})
        if rc:
            lines += ["", "0 V references (where the current no driven terminal gives enters the copper):"]
            lines += ref_check.lines(rc)
        # DC fed into a net that holds no 0 V reference must cross components to get back. Through
        # capacitors that is meaningless (the DC proxy at 1 Hz puts kV across them), so say so loudly.
        dc_term = {t: h["I"][t][0] for h in self._harm if h.get("dc") for t in h["I"]}
        for net in dict.fromkeys(t["net"] for t in case.terminals):
            on_net = [t for t in case.terminals if t["net"] == net]
            if any(t["reference"] for t in on_net):
                continue
            dc_net = sum(dc_term.get(t["label"], 0.0) for t in on_net)
            if abs(dc_net) > 1e-3:
                lines.append(f"\nWARNING: {dc_net:.4g} A DC goes into net {net} "
                             f"({', '.join(t['label'] for t in on_net)}), which has no 0 V reference: this DC "
                             f"can only return through the components. If those are capacitors the result is "
                             f"meaningless (DC cannot flow through them). Either put a reference terminal on "
                             f"this net (e.g. the load side), or map a column that carries no DC.")
        self._case = case
        self.info.setPlainText("\n".join(lines))
        ok.setEnabled(True)
