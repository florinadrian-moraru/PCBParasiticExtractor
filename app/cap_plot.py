"""The four plots of a capacitor's curves at an operating point: |Z| and ESR over frequency, ESL over frequency,
C over DC bias and C over temperature. Used by the component dialog and the PDF report."""
import math

import numpy as np

BLUE, RED, GREY = "#1f77b4", "#d62728", "#7f7f7f"


def draw_model(fig, cm, curves: list, v: float, t: float, marks=None, fontsize: int = 8):
    """Draw on `fig` (cleared). cm: the prepared model (cap_curves.CapModel) or None; curves: the model's curve
    list; v, t: the operating point (V, degC); marks: frequencies (Hz) to mark on |Z| and ESR (the harmonics
    solved). Returns the two frequency axes (for hover readouts)."""
    fig.clear()
    (a1, a2), (a3, a4) = fig.subplots(2, 2)
    for a, title, xl, yl in ((a1, "Impedance and ESR", "Frequency (Hz)", "mOhm"), (a2, "ESL", "Frequency (Hz)", "nH"),
                             (a3, "Capacitance over DC bias", "DC bias (V)", "nF"),
                             (a4, "Capacitance over temperature", "Temperature (°C)", "nF")):
        a.set_title(title, fontsize=fontsize + 1, loc="left")
        a.set_xlabel(xl, fontsize=fontsize)
        a.set_ylabel(yl, fontsize=fontsize)
        a.tick_params(labelsize=fontsize)
        a.grid(True, color="#dddddd", lw=0.6)
        a.spines[["top", "right"]].set_visible(False)
    c_op = None
    if cm is not None:
        lo, hi = cm.f_range()
        f = np.geomspace(lo, hi, 500)
        p = [cm.point(x, v, t) for x in f]
        a1.loglog(f, [math.hypot(q["R"], q["X"]) * 1e3 for q in p], color=BLUE, lw=1.8, label="|Z|")
        a1.loglog(f, [q["R"] * 1e3 for q in p], color=RED, lw=1.8, label="ESR")
        fm = [x for x in (marks or []) if lo <= x <= hi]
        if fm:
            pm = [cm.point(x, v, t) for x in fm]
            a1.plot(fm, [math.hypot(q["R"], q["X"]) * 1e3 for q in pm], "o", ms=4, color=BLUE, mec="white", mew=0.8)
            a1.plot(fm, [q["R"] * 1e3 for q in pm], "o", ms=4, color=RED, mec="white", mew=0.8,
                    label="harmonics solved")
        a1.legend(fontsize=fontsize, frameon=False)
        f_l = min((g["f_l"] for g in cm.x if g["f_l"]), default=None)
        if f_l:
            L = np.array([q["L"] for q in p]) * 1e9
            a2.semilogx(f[f >= f_l], L[f >= f_l], color=BLUE, lw=1.8, label="from the data")
            a2.semilogx(f[f < f_l], L[f < f_l], color=BLUE, lw=1.4, ls=(0, (3, 3)), label="held (not resolvable)")
            a2.legend(fontsize=fontsize, frameon=False, loc="lower left")
            top = float(np.percentile(L[f >= f_l], 97))
            a2.set_ylim(0, max(1.35 * top, 0.1))
        else:
            a2.text(0.5, 0.5, "the data do not reach\nthe self-resonance", ha="center", va="center",
                    fontsize=fontsize, color=GREY, transform=a2.transAxes)
        c_op = cm.point(1e5, v, t)["C"] * 1e9

    def scaled(c, x):                                      # curves given as a change in % have no absolute value
        y = np.array(c["y"])
        return y / np.interp(x, c["x"], y) * (c_op or 1.0) if max(y) > 1e-2 else y * 1e9
    for a, kind, x, u in ((a3, "Cdc", v, "°C"), (a4, "Ct", t, "V")):
        cs = [c for c in curves if c["kind"] == kind]
        for c, ls in zip(cs, ("-", (0, (5, 2)), (0, (1, 1.5)), "-.")):
            cond = c["tc"] if kind == "Cdc" else c["dc"]
            a.plot(c["x"], scaled(c, x), color=BLUE, lw=1.8, ls=ls, label=f"file, at {cond:g} {u}")
        if c_op:
            a.plot([x], [c_op], "o", ms=8, color=RED, mec="white", mew=1.2,
                   label=f"used (at {v:.4g} V, {t:.4g} °C): {c_op:.4g} nF")
        if cs or c_op:
            a.legend(fontsize=fontsize, frameon=False)
        a.set_ylim(bottom=0)
    return a1, a2
