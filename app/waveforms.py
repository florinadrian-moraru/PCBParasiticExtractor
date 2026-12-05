"""Current waveforms for the operating-point solve: read a CSV (QSpice export, oscilloscope, anything with
a time column and current columns), cut whole periods of the steady state, FFT, and choose the harmonics
worth a field solve.

Conventions
  * Phasors are PEAK amplitudes with the phase of cos(k w t + phi) at t = start of the analysed window
    (PyPEEC's convention: its losses are 1/2 Re(V I*)). DC is a separate entry with "dc": True.
  * A terminal current is positive INTO the board.
  * Harmonic choice: the copper loss of harmonic k is ~ R(f_k) |I_k|^2 with R rising ~ sqrt(f) once the
    skin depth is below the copper thickness, so harmonics are ranked by |I_k|^2 * max(1, sqrt(f_k / f_skin))
    summed over all terminals, and the strongest are kept until `keep_fraction` of that total is covered
    (always the fundamental; never more than `max_harmonics`). The rest is reported as left out.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field

import numpy as np


class WaveformError(Exception):
    pass


@dataclass
class Waveforms:
    t: np.ndarray                     # s
    columns: dict                     # name -> np.ndarray (A)
    source: str = ""


def read_csv(path: str) -> Waveforms:
    """First column = time (s), other columns = signals. Separator , ; or tab; header lines (text) are
    skipped, the last text line before the numbers gives the column names. Decimal comma accepted when
    the separator is ';' or tab."""
    with open(path, encoding="utf8", errors="replace") as fh:
        lines = [l.rstrip("\r\n") for l in fh if l.strip()]
    if not lines:
        raise WaveformError(f"{path} is empty")
    sample = "\n".join(lines[:50])
    sep = "\t" if sample.count("\t") >= sample.count(",") and sample.count("\t") >= sample.count(";") else \
        (";" if sample.count(";") > sample.count(",") else ",")
    header, rows = None, []
    for l in lines:
        cells = [c.strip().strip('"') for c in (next(csv.reader([l], delimiter=sep)))]
        try:
            vals = [float(c.replace(",", ".") if sep != "," else c) for c in cells if c != ""]
        except ValueError:
            if rows:
                continue                                  # trailing text: ignore
            header = cells
            continue
        if len(vals) >= 2:
            rows.append(vals)
    if not rows:
        raise WaveformError(f"{path}: no numeric rows (time + at least one signal)")
    n = min(len(r) for r in rows)
    a = np.array([r[:n] for r in rows], float)
    names = (header or [])[:n]
    names = [nm or f"col{i}" for i, nm in enumerate(names)] + [f"col{i}" for i in range(len(names), n)]
    order = np.argsort(a[:, 0], kind="stable")
    a = a[order]
    keep = np.concatenate([[True], np.diff(a[:, 0]) > 0])     # drop repeated time stamps (QSpice step points)
    a = a[keep]
    return Waveforms(t=a[:, 0], columns={names[i]: a[:, i] for i in range(1, n)}, source=path)


def estimate_fundamental(w: Waveforms, column: str = None) -> float:
    """Fundamental frequency from the strongest non-DC line of the uniformly resampled record."""
    col = column or max(w.columns, key=lambda c: np.ptp(w.columns[c]))
    n = 1 << 16
    t = np.linspace(w.t[0], w.t[-1], n, endpoint=False)
    x = np.interp(t, w.t, w.columns[col])
    x = (x - x.mean()) * np.hanning(n)
    spec = np.abs(np.fft.rfft(x))
    spec[:3] = 0
    k = int(np.argmax(spec))
    if 0 < k < len(spec) - 1:                            # parabolic refinement
        a, b, c = np.log(spec[k - 1] + 1e-30), np.log(spec[k] + 1e-30), np.log(spec[k + 1] + 1e-30)
        k = k + 0.5 * (a - c) / (a - 2 * b + c)
    return k / (t[-1] + (t[1] - t[0]) - t[0])


@dataclass
class Spectrum:
    f0: float
    n_periods: int
    t0: float                         # start of the analysed window (s)
    harmonics: np.ndarray             # harmonic numbers 0..K
    phasors: dict                     # column -> complex peak phasors, index = harmonic number (0 = DC value)
    period_mismatch: dict = field(default_factory=dict)   # column -> |x(end) - x(start)| / peak-to-peak


def spectrum(w: Waveforms, f0: float, n_periods: int = 1, samples_per_period: int = 4096,
             columns=None) -> Spectrum:
    """FFT over the LAST n_periods whole periods of the record (the steady state)."""
    T = 1.0 / f0
    span = n_periods * T
    if w.t[-1] - w.t[0] < span * (1 - 1e-9):
        raise WaveformError(f"The record is {(w.t[-1] - w.t[0]) * 1e6:.4g} us long, shorter than {n_periods} "
                            f"period(s) of {f0:g} Hz.")
    t1 = w.t[-1]
    t0 = t1 - span
    n = n_periods * samples_per_period
    tt = t0 + np.arange(n) * (span / n)
    out, mism = {}, {}
    for c in (columns or list(w.columns)):
        x = np.interp(tt, w.t, w.columns[c])
        X = np.fft.rfft(x) / n
        ph = np.zeros(samples_per_period // 2 + 1, complex)
        ph[0] = X[0].real
        idx = np.arange(1, len(ph)) * n_periods             # lines at multiples of f0 only
        idx = idx[idx < len(X)]
        ph[1:1 + len(idx)] = 2 * X[idx]
        out[c] = ph
        pp = np.ptp(x) or 1.0
        mism[c] = abs(np.interp(t1, w.t, w.columns[c]) - np.interp(t0, w.t, w.columns[c])) / pp
    return Spectrum(f0=f0, n_periods=n_periods, t0=t0, harmonics=np.arange(samples_per_period // 2 + 1),
                    phasors=out, period_mismatch=mism)


def choose_harmonics(sp: Spectrum, keep_fraction: float = 0.995, max_harmonics: int = 40,
                     f_skin: float = 3.5e6, f_max: float = None) -> tuple[list, dict]:
    """(list of harmonic numbers to solve, report). DC (0) is kept if any column has a DC part above
    1e-6 of its peak. Ranking weight |I_k|^2 * max(1, sqrt(f_k / f_skin))."""
    cols = list(sp.phasors)
    K = len(sp.harmonics) - 1
    w = np.zeros(K + 1)
    for c in cols:
        w += np.abs(sp.phasors[c]) ** 2 * np.r_[2.0, np.ones(K)]   # DC power = I0^2 (a peak phasor carries 1/2)
    fk = sp.harmonics * sp.f0
    weight = w * np.maximum(1.0, np.sqrt(np.maximum(fk, 1.0) / f_skin))
    if f_max:
        weight[fk > f_max] = 0.0
    ac = np.arange(1, K + 1)
    order = ac[np.argsort(-weight[1:])]
    total_ac = weight[1:].sum()
    keep, acc = [1], weight[1]
    for k in order:
        if len(keep) >= max_harmonics or (total_ac > 0 and acc / total_ac >= keep_fraction):
            break
        if k != 1:
            keep.append(int(k))
            acc += weight[k]
    peak = max((np.abs(sp.phasors[c]).max() for c in cols), default=1.0) or 1.0
    has_dc = any(abs(sp.phasors[c][0]) > 1e-6 * peak for c in cols)
    keep = sorted(set(keep))
    rep = dict(f0=sp.f0, kept=keep, dc=has_dc,
               covered=float(acc / total_ac) if total_ac > 0 else 1.0,
               highest_hz=float(max(keep) * sp.f0),
               rms={c: float(math.sqrt(abs(sp.phasors[c][0]) ** 2 + 0.5 * (np.abs(sp.phasors[c][1:]) ** 2).sum()))
                    for c in cols},
               rms_kept={c: float(math.sqrt((abs(sp.phasors[c][0]) ** 2 if has_dc else 0.0)
                                            + 0.5 * sum(abs(sp.phasors[c][k]) ** 2 for k in keep))) for c in cols})
    return keep, rep


DC_PROXY_HZ = 1.0     # the DC term is solved at 1 Hz: inductive voltages ~1e-6 of resistive ones


def harmonics_for_case(sp: Spectrum, keep: list, dc: bool, mapping: dict, scale: dict = None) -> list:
    """op["harmonics"] entries: mapping = {drive terminal name: (csv column, sign)} -- sign -1 if the
    column measures current OUT of the board; scale = optional {terminal: factor}."""
    out = []
    ks = ([0] if dc else []) + [k for k in keep if k > 0]
    for k in ks:
        cur = {}
        for term, (col, sign) in mapping.items():
            z = complex(sp.phasors[col][k]) * sign * (scale or {}).get(term, 1.0)
            cur[term] = [z.real, z.imag]
        out.append({"f": DC_PROXY_HZ if k == 0 else k * sp.f0, "k": int(k), "dc": k == 0, "I": cur})
    return out


def synth_csv(path: str, f0: float = 125e3, i_dc: float = 20.0, i_pp: float = 30.0, periods: int = 6,
              n_per: int = 2000) -> None:
    """Test file: a converter port carrying DC + a triangular ripple (QSpice-like export with a header),
    and a load port carrying the DC back out."""
    t = np.arange(periods * n_per) / (n_per * f0)
    ph = (t * f0) % 1.0
    tri = i_pp * (np.where(ph < 0.5, 2 * ph, 2 - 2 * ph) - 0.5)
    with open(path, "w") as fh:
        fh.write("Time\tI(J1)\tI(J2)\tI(J3)\n")
        for a, b in zip(t, tri):
            fh.write(f"{a:.9e}\t{i_dc + b:.6e}\t{-i_dc:.6e}\t{-(i_dc + b):.6e}\n")


GEN_SHAPES = ("sine", "triangle", "trapezoid", "sawtooth")
GEN_SAMPLES = 4096                    # per period; = spectrum()'s default, so the FFT sees the samples as made


def gen_check(shape: str, f: float, rise_s: float = 0.0, fall_s: float = 0.0, on_s: float = 0.0) -> str:
    """'' if the timing fits in one period, else what is wrong."""
    T = 1.0 / f
    if shape == "triangle" and not (0.0 <= rise_s <= T):
        return f"rise time must be between 0 and the period ({T * 1e6:.4g} us)"
    if shape == "sawtooth" and not (0.0 <= fall_s < T):
        return f"fall time must be shorter than the period ({T * 1e6:.4g} us)"
    if shape == "trapezoid":
        if on_s < 0.5 * (rise_s + fall_s):
            return "on-time (at the 50 % level) must be at least half of rise + fall time"
        if on_s + 0.5 * (rise_s + fall_s) > T:
            return f"on-time + half of rise + fall exceed the period ({T * 1e6:.4g} us)"
    return ""


def generate(shape: str, f: float, amplitude: float, offset: float = 0.0, rise_s: float = 0.0,
             fall_s: float = 0.0, on_s: float = 0.0, periods: int = 1, name: str = "I(gen)",
             ac_only: bool = False) -> Waveforms:
    """A test waveform swinging between offset - amplitude and offset + amplitude, starting at t = 0:
      sine       offset + A sin(2 pi f t)
      triangle   rises from the low to the high level in rise_s, falls back in the rest of the period
                 (rise_s = T/2: symmetric; rise_s = T or 0: a sawtooth)
      sawtooth   rises over T - fall_s, falls back in fall_s (0 = ideal edge, one sample)
      trapezoid  rise_s, then high, fall_s, then low; on_s is the width at the 50 % level
                 (rise = fall = 0: rectangular)
    Edges shorter than one sample (T / 4096) are one sample long. ac_only: the mean is removed (offset
    ignored), e.g. for a current into a capacitor bank, which cannot carry DC."""
    err = gen_check(shape, f, rise_s, fall_s, on_s)
    if err:
        raise WaveformError(err)
    T = 1.0 / f
    n = GEN_SAMPLES
    dt = T / n
    i = np.arange(periods * n + 1)                         # whole periods, end point included
    t = i * dt
    ph = (i % n) * dt                                      # time within the period, exact
    if shape == "sine":
        u = np.sin(2 * np.pi * f * t)
    elif shape in ("triangle", "sawtooth"):
        tr = rise_s if shape == "triangle" else T - fall_s
        tr = min(max(tr, dt), T - dt)
        u = np.where(ph < tr, -1.0 + 2.0 * ph / tr, 1.0 - 2.0 * (ph - tr) / (T - tr))
    elif shape == "trapezoid":
        tr, tf = max(rise_s, dt), max(fall_s, dt)
        t_top = on_s - 0.5 * (rise_s + fall_s)             # flat top
        a, b, c = tr, tr + max(t_top, 0.0), tr + max(t_top, 0.0) + tf
        u = np.select([ph < a, ph < b, ph < c], [-1.0 + 2.0 * ph / tr, 1.0, 1.0 - 2.0 * (ph - b) / tf], -1.0)
    else:
        raise WaveformError(f"unknown shape {shape}")
    x = amplitude * u
    x = x - x[:-1].mean() if ac_only else x + offset
    return Waveforms(t=t, columns={name: x}, source=f"generated {shape}")


def gen_describe(spec: dict) -> str:
    s = spec["shape"]
    txt = (f"{s}, {spec['f']:g} Hz, amplitude {spec['amplitude']:g} A, "
           + ("AC only (mean removed)" if spec.get("ac_only") else f"offset {spec['offset']:g} A"))
    if s == "triangle":
        txt += f", rise {spec['rise_s'] * 1e6:g} us"
    elif s == "sawtooth":
        txt += f", fall {spec['fall_s'] * 1e6:g} us"
    elif s == "trapezoid":
        txt += (f", rise {spec['rise_s'] * 1e6:g} us, on {spec['on_s'] * 1e6:g} us (50 %), "
                f"fall {spec['fall_s'] * 1e6:g} us")
    return txt


def write_csv(path: str, w: Waveforms) -> None:
    cols = list(w.columns)
    with open(path, "w") as fh:
        fh.write("Time\t" + "\t".join(cols) + "\n")
        for i in range(len(w.t)):
            fh.write(f"{w.t[i]:.12e}\t" + "\t".join(f"{w.columns[c][i]:.9e}" for c in cols) + "\n")


def coverage_curve(sp: Spectrum, columns=None, f_skin: float = 3.5e6, n_max: int = 200) -> np.ndarray:
    """Share of the loss-weighted AC spectrum covered by the N strongest harmonics, N = 1..n_max (the same
    ranking choose_harmonics uses, fundamental always first)."""
    cols = list(columns or sp.phasors)
    K = len(sp.harmonics) - 1
    w = np.zeros(K + 1)
    for c in cols:
        w += np.abs(sp.phasors[c]) ** 2
    fk = sp.harmonics * sp.f0
    weight = (w * np.maximum(1.0, np.sqrt(np.maximum(fk, 1.0) / f_skin)))[1:]
    tot = weight.sum()
    if tot <= 0:
        return np.ones(1)
    order = [0] + [int(i) for i in np.argsort(-weight) if i != 0]
    return np.cumsum(weight[order])[:n_max] / tot


def window_waveform(w: Waveforms, sp: Spectrum, mapping: dict, n_points: int = 600) -> dict:
    """One period of the input currents, as the field solve sees them: the first period of the analysed
    window (phasors are referenced to its start), mapped and scaled per terminal ({terminal: (column,
    factor)}). For the waveform chart next to the animation: {"t_us": [...], "terminals": {name: [...]}}."""
    T = 1.0 / sp.f0
    tt = np.linspace(0.0, T, n_points + 1)
    out = {"t_us": [float(x) for x in tt * 1e6], "terminals": {}}
    for term, (col, factor) in mapping.items():
        y = np.interp(sp.t0 + tt, w.t, w.columns[col]) * factor
        out["terminals"][term] = [float(v) for v in y]
    return out
