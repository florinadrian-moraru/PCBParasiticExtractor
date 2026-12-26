"""Window: the current waveforms of the operating-point dialog in time, whatever their source (CSV or the
built-in generator). Follows the dialog live, like the spectrum window.

  top     the whole record of every mapped column (x its scale), the part that is analysed shaded:
          the last N periods (steady-state window) or the whole record with the crest period marked
  bottom  one period of the analysed part (steady state: the first period of the window; whole record: the
          crest period), the input and, dashed, the current the field solve uses (the sum of the solved
          harmonics; whole record: scaled to the crest period)
A long record is drawn as its min / max per screen column, recomputed for the visible range when zooming
(toolbar), so no peak is lost and zooming shows the full detail."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QLabel, QVBoxLayout

COLORS = ("#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b", "#e377c2", "#17becf")
BUCKETS = 2000                       # min / max pairs drawn over the visible range


def minmax_decimate(t: np.ndarray, x: np.ndarray, t0: float, t1: float, buckets: int = BUCKETS):
    """(t, x) of the samples in [t0, t1]; above 2 x buckets samples, each bucket's min and max in time order."""
    a = max(0, int(np.searchsorted(t, t0)) - 1)
    b = min(len(t), int(np.searchsorted(t, t1)) + 1)
    tt, xx = t[a:b], x[a:b]
    if len(tt) <= 2 * buckets:
        return tt, xx
    n = -(-len(tt) // buckets)                         # samples per bucket, rounded up: no sample is dropped
    pad = n * buckets - len(tt)                        # the last bucket is filled with copies of the last sample
    tb = np.concatenate([tt, np.full(pad, tt[-1])]).reshape(buckets, n)
    xb = np.concatenate([xx, np.full(pad, xx[-1])]).reshape(buckets, n)
    imn, imx = xb.argmin(1), xb.argmax(1)
    r = np.arange(buckets)
    first = np.minimum(imn, imx)
    second = np.maximum(imn, imx)
    t_out = np.empty(2 * buckets)
    x_out = np.empty(2 * buckets)
    t_out[0::2], t_out[1::2] = tb[r, first], tb[r, second]
    x_out[0::2], x_out[1::2] = xb[r, first], xb[r, second]
    return t_out, x_out


class WaveformWindow(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Current waveforms (time)")
        self.setWindowFlag(Qt.WindowMaximizeButtonHint, True)
        self.resize(1000, 720)
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg, NavigationToolbar2QT
        from matplotlib.figure import Figure
        lay = QVBoxLayout(self)
        opts = QHBoxLayout()
        self.show_solved = QCheckBox("Show the current the field solve uses (sum of the solved harmonics)")
        self.show_solved.setChecked(True)
        self.show_solved.toggled.connect(self._draw)
        opts.addWidget(self.show_solved)
        opts.addStretch(1)
        lay.addLayout(opts)
        self.fig = Figure(figsize=(10, 7), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.fig)
        lay.addWidget(NavigationToolbar2QT(self.canvas, self))
        lay.addWidget(self.canvas, 1)
        self.note = QLabel("")
        self.note.setWordWrap(True)
        self.note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.note)
        self._data = None
        self._lines = []
        self._busy = False

    # data: dict(w=Waveforms, series=[(label, column, scale, terminal or None)], f0, window=(t0, t1) or None, whole=bool,
    #            crest_t0=float or None, harm=list or None, mapping={terminal: (column, scale)}, source=str)
    def set_data(self, data: dict):
        self._data = data
        self._draw()

    def clear(self, msg: str):
        self._data = None
        self.note.setText(msg)
        self.fig.clear()
        self.canvas.draw_idle()

    def _units(self, span: float):
        if span >= 2e-3:
            return 1e3, "ms"
        if span >= 2e-6:
            return 1e6, "µs"
        return 1e9, "ns"

    def _draw(self, *_):
        self.fig.clear()
        self._lines = []
        d = self._data
        if not d:
            self.canvas.draw_idle()
            return
        w = d["w"]
        t = np.asarray(w.t, float)
        span = float(t[-1] - t[0]) if len(t) > 1 else 1.0
        f0 = d.get("f0")
        T = 1.0 / f0 if f0 else None
        one = T is not None and d.get("window") is not None
        if one:
            ax, ax2 = self.fig.subplots(2, 1, height_ratios=[1.2, 1])
        else:
            ax, ax2 = self.fig.subplots(1, 1), None
        sc, unit = self._units(span)
        self._sc = sc
        notes = []
        for i, (label, col, k, _term) in enumerate(d["series"]):
            x = np.asarray(w.columns[col], float) * k
            tt, xx = minmax_decimate(t, x, t[0], t[-1])
            ln, = ax.plot(tt * sc, xx, color=COLORS[i % len(COLORS)], lw=1.0, label=label)
            self._lines.append((ln, t, x))
            notes.append(f"{label}: min {x.min():.4g} A, max {x.max():.4g} A, mean {x.mean():.4g} A, "
                         f"rms {np.sqrt(np.mean(x ** 2)):.4g} A over the record")
        if d.get("window"):
            a, b = d["window"]
            if d.get("whole"):
                ax.axvspan(a * sc, b * sc, color="#2ca02c", alpha=0.06, lw=0)
                if d.get("crest_t0") is not None and T:
                    c = d["crest_t0"]
                    ax.axvspan(c * sc, (c + T) * sc, color="#d62728", alpha=0.35, lw=0)
                    ax.axvline(c * sc, color="#d62728", lw=0.8, ls=":")
                    ax.annotate(" crest period", (c * sc, 1.0), xycoords=("data", "axes fraction"), va="top",
                                fontsize=8, color="#a02020")
                title = "Whole record analysed (averaged over the envelope); red: the crest period"
            else:
                ax.axvspan(a * sc, b * sc, color="#2ca02c", alpha=0.18, lw=0)
                title = f"Shaded: the {round((b - a) * f0) if f0 else ''} period(s) analysed (steady-state window)"
        else:
            title = "Record (no analysis window: fundamental or record length not usable)"
        import textwrap
        src = textwrap.shorten(d.get("source", ""), 160, placeholder=" ...")
        ax.set_title(f"{src}\n{title}" if src else title, fontsize=9, loc="left")
        ax.set_xlabel(f"time ({unit})")
        ax.set_ylabel("current (A)")
        ax.grid(True, alpha=0.3)
        ax.axhline(0, color="0.6", lw=0.6)
        if d["series"]:                                # the colours are named once, outside the plot
            ax.legend(fontsize=8, loc="upper left", bbox_to_anchor=(1.01, 1.0), borderaxespad=0.0)
        ax.callbacks.connect("xlim_changed", self._rezoom)

        if one:
            t0 = d["crest_t0"] if d.get("whole") and d.get("crest_t0") is not None else d["window"][0]
            s2, u2 = self._units(T)
            tp = np.linspace(0.0, T, 1001)
            for i, (label, col, k, _term) in enumerate(d["series"]):
                col_c = COLORS[i % len(COLORS)]
                xin = np.interp(t0 + tp, t, np.asarray(w.columns[col], float)) * k
                ax2.plot(tp * s2, xin, color=col_c, lw=1.6)
            harm = d.get("harm")
            solved_drawn = False
            if harm and self.show_solved.isChecked():
                rms_txt = []
                for i, (label, col, k, term) in enumerate(d["series"]):
                    if term is None or term not in (harm[0].get("I") or {}):
                        continue
                    rec = np.zeros_like(tp)
                    for h in harm:
                        z = complex(*h["I"][term]) * (float(h.get("crest", 1.0)) if d.get("whole") else 1.0)
                        rec += z.real if h.get("dc") else (z * np.exp(2j * np.pi * h["f"] * tp)).real
                    ax2.plot(tp * s2, rec, color=COLORS[i % len(COLORS)], lw=1.4, ls="--")
                    solved_drawn = True
                    xin = np.interp(t0 + tp, t, np.asarray(w.columns[col], float)) * k
                    rms_txt.append(f"{term}: this period {np.sqrt(np.mean(xin[:-1] ** 2)):.4g} A rms input, "
                                   f"{np.sqrt(np.mean(rec[:-1] ** 2)):.4g} A rms solved")
                notes += rms_txt
            which = "the crest period" if d.get("whole") else "the first period of the analysed window"
            ax2.set_title(f"One period: {which} (t = {t0 * sc:.6g} {unit})", fontsize=9, loc="left")
            ax2.set_xlim(0, T * s2)
            ax2.set_xlabel(f"time in the period ({u2})")
            ax2.set_ylabel("current (A)")
            ax2.grid(True, alpha=0.3)
            ax2.axhline(0, color="0.6", lw=0.6)
            from matplotlib.lines import Line2D
            hs = [Line2D([], [], color="0.35", lw=1.6, label="solid: the input current")]
            if solved_drawn:
                hs.append(Line2D([], [], color="0.35", lw=1.4, ls="--", label="dashed: the sum of the solved harmonics"
                                 + (" (x crest factors)" if d.get("whole") else "")))
            ax2.legend(handles=hs, fontsize=8, loc="upper left", bbox_to_anchor=(1.01, 1.0), borderaxespad=0.0)
        self.note.setText("\n".join(notes) + ("\nZoom with the toolbar (magnifier): the record is redrawn at full "
                                             "detail for the visible range." if len(t) > 2 * BUCKETS else ""))
        self.canvas.draw_idle()

    def _rezoom(self, ax):
        if self._busy or not self._lines:
            return
        self._busy = True
        try:
            lo, hi = ax.get_xlim()
            for ln, t, x in self._lines:
                tt, xx = minmax_decimate(t, x, lo / self._sc, hi / self._sc)
                ln.set_data(tt * self._sc, xx)
            self.canvas.draw_idle()
        finally:
            self._busy = False
