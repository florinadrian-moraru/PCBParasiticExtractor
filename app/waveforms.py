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
  * Two ways to turn a record into harmonics:
      spectrum()           the LAST n whole periods (a steady state that repeats)
      envelope_spectrum()  EVERY switching period of the record (a converter whose current is modulated by a
                           slow envelope, e.g. the line-frequency envelope of a PFC or single-stage OBC). Each
                           period n is FFT'd on its own: I_k(n). The loss of harmonic k averaged over the record
                           is R_k mean_n |I_k(n)|^2 / 2, so ONE solve per harmonic at the amplitude
                           sqrt(mean_n |I_k(n)|^2) (the rms of that harmonic over the envelope) gives the exact
                           time-averaged loss of a single driven terminal (R taken at k f0: the sidebands of a slow
                           envelope sit within a few % of the line). The loss of period n is then
                           sum_k P_k |I_k(n)|^2 / mean|I_k|^2: the loss over time and its crest. The phases are
                           those of the crest period (the period with the most loss), so the crest period can be
                           rebuilt by scaling each harmonic (envelope_harmonics()). Several driven terminals: each
                           harmonic is solved along the dominant direction of the terminals' currents over the
                           record; exact if their ratio is the same in every period (coherence 1), else the
                           incoherent rest is reported.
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


def _period_by_correlation(w: Waveforms, cols: list, n: int = 1 << 16, min_overlap: float = 0.2):
    """Period from the normalised autocorrelation of the record (all columns together): the first lag, after
    the central lobe, where the waveform matches itself again. Works from ~1.25 periods on (the record must
    overlap itself by min_overlap of its length). None if no repetition is found."""
    tt = np.linspace(w.t[0], w.t[-1], n)
    dt = tt[1] - tt[0]
    lag = np.arange(n)
    num = np.zeros(n)
    e1 = np.zeros(n)
    e2 = np.zeros(n)
    for c in cols:
        x = np.interp(tt, w.t, w.columns[c])
        x = x - x.mean()
        X = np.fft.rfft(x, 2 * n)
        num += np.fft.irfft(np.abs(X) ** 2, 2 * n)[:n]           # sum_i x_i x_(i+lag)
        cs = np.concatenate([[0.0], np.cumsum(x * x)])
        e1 += cs[n - lag]                                         # energy of x_0 .. x_(n-lag-1)
        e2 += cs[n] - cs[lag]                                     # energy of x_lag .. x_(n-1)
    r = num / np.sqrt(np.maximum(e1 * e2, 1e-300))               # 1 = the shifted record matches exactly
    m = int(n * (1 - min_overlap))
    r = r[:m]
    neg = np.flatnonzero(r < 0)                                   # end of the central lobe
    if not len(neg):
        return None
    k0 = int(neg[0])
    if k0 >= m - 2:
        return None
    seg = r[k0:m]
    pk = np.flatnonzero((seg[1:-1] >= seg[:-2]) & (seg[1:-1] >= seg[2:])) + 1 + k0    # local maxima
    if not len(pk):
        return None
    best = r[pk].max()
    if best < 0.5:                                                # nothing repeats convincingly
        return None
    k = int(pk[np.flatnonzero(r[pk] >= 0.8 * best)[0]])           # the first lag that matches nearly as well
    if 0 < k < m - 1:                                             # parabolic refinement
        a, b, c = r[k - 1], r[k], r[k + 1]
        den = a - 2 * b + c
        k = k + (0.5 * (a - c) / den if den != 0 else 0.0)
    return k * dt


def estimate_fundamental(w: Waveforms, column: str = None, columns: list = None) -> float:
    """Fundamental (switching) frequency of the record. The period comes from where the waveform repeats
    itself (autocorrelation of all the given columns together), which works from about 1.25 periods on and
    is not fooled by strong harmonics; with 8 or more periods in the record it is refined on the FFT line
    nearest to it. Records that do not repeat within the record: the strongest FFT line (old method)."""
    cols = [column] if column else (list(columns) if columns else list(w.columns))
    span = float(w.t[-1] - w.t[0])
    T = _period_by_correlation(w, cols) if span > 0 else None
    if T:
        f = 1.0 / T
        if span * f < 8:
            return f
        n = 1 << 20                                               # refine on the spectrum: +-15 % around f
        t = np.linspace(w.t[0], w.t[-1], n, endpoint=False)
        df = 1.0 / (t[-1] + (t[1] - t[0]) - t[0])
        p = np.zeros(n // 2 + 1)
        win = np.hanning(n)
        for c in cols:
            x = np.interp(t, w.t, w.columns[c])
            p += np.abs(np.fft.rfft((x - x.mean()) * win)) ** 2
        lo, hi = int(0.85 * f / df), min(len(p) - 2, int(1.15 * f / df) + 1)
        if hi > lo + 2:
            k = lo + int(np.argmax(p[lo:hi + 1]))
            a, b, c = np.log(p[k - 1] + 1e-300), np.log(p[k] + 1e-300), np.log(p[k + 1] + 1e-300)
            den = a - 2 * b + c
            return (k + (0.5 * (a - c) / den if den != 0 else 0.0)) * df
        return f
    col = max(cols, key=lambda c: np.ptp(w.columns[c]))
    n = 1 << 16
    t = np.linspace(w.t[0], w.t[-1], n, endpoint=False)
    x = np.interp(t, w.t, w.columns[col])
    x = (x - x.mean()) * np.hanning(n)
    spec = np.abs(np.fft.rfft(x))
    spec[0] = 0                                          # DC only: a 1-period record has its fundamental in bin 1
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
    envelope: dict = None             # envelope_spectrum() only: per-period phasors and checks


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
    column measures current OUT of the board; scale = optional {terminal: factor}. A whole-record spectrum
    (envelope_spectrum) goes through envelope_harmonics."""
    if sp.envelope is not None and not scale:
        return envelope_harmonics(sp, keep, dc, mapping)[0]
    out = []
    ks = ([0] if dc else []) + [k for k in keep if k > 0]
    for k in ks:
        cur = {}
        for term, (col, sign) in mapping.items():
            z = complex(sp.phasors[col][k]) * sign * (scale or {}).get(term, 1.0)
            cur[term] = [z.real, z.imag]
        out.append({"f": DC_PROXY_HZ if k == 0 else k * sp.f0, "k": int(k), "dc": k == 0, "I": cur})
    return out


def omitted_harmonics(sp: Spectrum, keep: list, mapping: dict, rel: float = 1e-9) -> list:
    """The AC harmonics NOT solved: [[f, sum over the drive terminals of |I_k|^2 (A^2, peak; whole record: the
    rms over the record)]], those above rel x the largest. For the estimate of their loss after the solve
    (peec_op: from the resistance the solved harmonics see at their frequencies)."""
    if not mapping:
        return []
    K = min(len(sp.phasors[c]) for c, _ in mapping.values()) - 1
    i2 = np.zeros(K + 1)
    for col, sign in mapping.values():
        i2 += np.abs(np.asarray(sp.phasors[col][:K + 1]) * sign) ** 2
    i2[0] = 0.0
    kept = set(int(k) for k in keep)
    top = float(i2[1:].max()) if K >= 1 else 0.0
    return [[_sig(k * sp.f0, 7), _sig(float(i2[k]), 5)] for k in range(1, K + 1)
            if k not in kept and i2[k] > rel * top]


ENV_SAMPLES = 1024                    # samples per switching period for the whole-record analysis
ENV_MAX_SAMPLES = 1 << 25             # whole record: fewer samples per period above this


def _loss_weight(K: int, f0: float, f_skin: float = 3.5e6) -> np.ndarray:
    """The ranking weight of choose_harmonics per harmonic 0..K (DC x 2: a peak phasor carries 1/2)."""
    fk = np.arange(K + 1) * f0
    w = np.maximum(1.0, np.sqrt(np.maximum(fk, 1.0) / f_skin))
    w[0] = 2.0
    return w


def envelope_spectrum(w: Waveforms, f0: float, samples_per_period: int = ENV_SAMPLES, columns=None,
                      f_skin: float = 3.5e6) -> Spectrum:
    """Whole-record analysis: every whole switching period from the start of the record, FFT'd on its own.
    Spectrum.phasors holds, per column and harmonic, the rms over the record of the per-period phasor
    (sqrt(mean_n |I_k(n)|^2)) with the phase of the crest period; Spectrum.envelope the per-period phasors
    and the checks:
      X            column -> (N, K+1) complex peak phasors of every period
      crest        index of the period with the largest loss-weighted current (sum_k w_k |I_k(n)|^2)
      proxy        that loss-weighted current per period (relative loss over time, before the solve)
      end_mismatch |proxy(first) - proxy(last)| / max: large = the record does not cover whole envelope
                   periods (the average then depends on where the record starts and ends)
      f_drift_hz   frequency error estimated from the phase drift of the fundamental from period to
                   period (the true switching frequency is f0 + f_drift_hz, if it is constant)
      leftover_s   the part at the end of the record that is not a whole period (not used)"""
    T = 1.0 / f0
    span = w.t[-1] - w.t[0]
    N = int(math.floor(span * f0 * (1 + 1e-9)))
    if N < 2:
        raise WaveformError(f"The record is {span * 1e6:.4g} us long: the whole-record analysis needs at least two "
                            f"periods of {f0:g} Hz.")
    spp = int(samples_per_period)
    while N * spp > ENV_MAX_SAMPLES and spp > 128:
        spp //= 2
    t_start = w.t[0]
    tt = t_start + np.arange(N * spp) * (T / spp)
    X, proxy = {}, np.zeros(N)
    K = spp // 2
    wk = _loss_weight(K, f0, f_skin)
    for c in (columns or list(w.columns)):
        x = np.interp(tt, w.t, w.columns[c]).reshape(N, spp)
        Xc = np.fft.rfft(x, axis=1) / spp
        Xc[:, 1:] *= 2.0
        Xc[:, 0] = Xc[:, 0].real
        X[c] = Xc
        proxy += (np.abs(Xc) ** 2 * wk).sum(1)
    crest = int(np.argmax(proxy))
    out = {}
    for c, Xc in X.items():
        mag = np.sqrt((np.abs(Xc) ** 2).mean(0))
        ph = np.angle(Xc[crest])
        out[c] = mag * np.exp(1j * ph)
        out[c][0] = mag[0] * (1.0 if Xc[crest, 0].real >= 0 else -1.0)
    z = sum((Xc[1:, 1] * np.conj(Xc[:-1, 1])).sum() for Xc in X.values())
    dphi = float(np.angle(z)) if abs(z) > 0 else 0.0
    pmax = float(proxy.max()) or 1.0
    env = dict(X=X, crest=crest, proxy=proxy, T=T, t_start=float(t_start), n=N, spp=spp,
               end_mismatch=float(abs(proxy[0] - proxy[-1]) / pmax), crest_to_mean=float(pmax / max(proxy.mean(), 1e-300)),
               f_drift_hz=dphi / (2 * math.pi) * f0, leftover_s=float(span - N * T))
    return Spectrum(f0=f0, n_periods=N, t0=float(t_start + crest * T), harmonics=np.arange(K + 1), phasors=out,
                    period_mismatch={}, envelope=env)


def slow_frequency(x, T: float, f0: float):
    """Frequency of the slow current hidden in the 'DC' of a whole-record analysis: x = the mean of every
    switching period (one value per period T). A single sine (no constant) is fitted at trial frequencies
    from a quarter cycle over the record up to f0/20; the best fit wins. None when x is ~0.
    Used for the parts: a capacitor carries no DC, the period means of its current are its line-frequency
    current, and its ESR there (falling about as 1/f) must be taken at that frequency, not at the 1 Hz proxy."""
    x = np.asarray(x, float)
    n = len(x)
    if n < 4 or float(np.sqrt((x ** 2).mean())) < 1e-9:
        return None
    t = (np.arange(n) + 0.5) * T
    e0 = float((x ** 2).sum())

    def resid(f):
        A = np.stack([np.cos(2 * math.pi * f * t), np.sin(2 * math.pi * f * t)], axis=1)
        c, *_ = np.linalg.lstsq(A, x, rcond=None)
        return float(((A @ c - x) ** 2).sum())
    fs = np.geomspace(0.25 / (n * T), f0 / 20.0, 400)
    r = np.array([resid(f) for f in fs])
    i = int(np.argmin(r))
    fine = np.linspace(fs[max(i - 1, 0)], fs[min(i + 1, len(fs) - 1)], 81)
    rf = np.array([resid(f) for f in fine])
    f = float(fine[int(np.argmin(rf))])
    return {"f": f, "explained": max(0.0, 1.0 - float(rf.min()) / e0)}


def _sig(v, n=5):
    return float(f"{v:.{n}g}")


def envelope_harmonics(sp: Spectrum, keep: list, dc: bool, mapping: dict) -> tuple[list, dict]:
    """op["harmonics"] entries for a whole-record spectrum, and the envelope data the results need.
    Per harmonic k, with I(n) the vector of the mapped terminal currents in period n:
        M = mean_n I(n) I(n)^H,  lambda, v = its largest eigenvalue and eigenvector
        solved current      sqrt(lambda) v   (phase: the crest period's projection is real and positive)
        a(n) = v^H I(n)     the projection of period n:  g(n) = |a(n)|^2 / lambda  (mean 1)
        loss of period n    P_k g(n);  crest period: currents x crest = |a(crest)| / sqrt(lambda)
        coherence           lambda / trace(M): 1 when the terminals keep the same ratio in every period
    One terminal: the solved amplitude is the rms of I_k(n) over the record and the coherence is 1.
    The entries carry "crest" and "coherence"; the dict: n, T_s, t_start_s, crest (index), crest_t_s,
    t_ms (period centres), g {k: [...]}, rms_in {terminal: [... A rms per period]}, coherence_min,
    end_mismatch, f_drift_hz, crest_to_mean (loss-weighted current, before the solve), spp."""
    env = sp.envelope
    X, N, crest = env["X"], env["n"], env["crest"]
    terms = list(mapping)
    out, g, cohs, wts = [], {}, {}, {}
    ks = ([0] if dc else []) + [k for k in keep if k > 0]
    wk = _loss_weight(max(ks) if ks else 1, sp.f0)
    for k in ks:
        A = np.stack([X[col][:, k] * sign for col, sign in (mapping[t] for t in terms)], axis=1)   # (N, m)
        M = (A.T @ A.conj()) / N
        lam, V = np.linalg.eigh(M)
        lam1, v = float(max(lam[-1], 0.0)), V[:, -1]
        a = A @ v.conj()
        if abs(a[crest]) > 0:
            v = v * np.exp(1j * np.angle(a[crest]))
            a = A @ v.conj()
        tr = float(np.trace(M).real)
        if lam1 > 0:
            Is = math.sqrt(lam1) * v
            gk = np.abs(a) ** 2 / lam1
            s = float(abs(a[crest]) / math.sqrt(lam1))
        else:
            Is, gk, s = np.zeros(len(terms), complex), np.zeros(N), 1.0
        coh = lam1 / tr if tr > 0 else 1.0
        cur = {}
        for t, z in zip(terms, Is):
            z = complex(z)
            cur[t] = [z.real, 0.0] if k == 0 else [z.real, z.imag]
        e = {"f": DC_PROXY_HZ if k == 0 else k * sp.f0, "k": int(k), "dc": k == 0, "I": cur,
             "crest": s, "coherence": float(coh)}
        if k == 0 and lam1 > 0:                    # parts see the period means as a slow AC current
            sf = slow_frequency((a * np.exp(-1j * np.angle(a[crest]))).real if abs(a[crest]) > 0 else a.real,
                                env["T"], sp.f0)
            if sf and sf["f"] > DC_PROXY_HZ:
                e["f_parts"] = _sig(sf["f"], 4)
                e["f_parts_fit"] = _sig(sf["explained"], 3)
        out.append(e)
        g[str(k)] = [_sig(x, 4) for x in gk]
        cohs[k] = coh
        wts[k] = float(wk[k]) * tr                  # loss weight of the harmonic: ~ R(f_k) x its current power
    rms_in = {}
    for t in terms:
        col, sign = mapping[t]
        Xc = X[col]
        r2 = np.abs(Xc[:, 0]) ** 2 + 0.5 * (np.abs(Xc[:, 1:]) ** 2).sum(1)
        rms_in[t] = [_sig(x, 4) for x in np.sqrt(r2) * abs(sign)]
    T = env["T"]
    info = dict(n=N, T_s=T, t_start_s=env["t_start"], crest=crest, crest_t_s=env["t_start"] + crest * T,
                t_ms=[_sig((env["t_start"] + (n + 0.5) * T) * 1e3, 7) for n in range(N)], g=g, rms_in=rms_in,
                coherence_min=float(min(cohs.values())) if cohs else 1.0,
                coherence_worst_k=int(min(cohs, key=cohs.get)) if cohs else 1,
                # share of the loss-weighted current left out by solving each harmonic along its dominant pattern
                incoherent_share=(float(sum(wts[k] * (1 - cohs[k]) for k in cohs) / sum(wts.values()))
                                  if cohs and sum(wts.values()) > 0 else 0.0),
                end_mismatch=env["end_mismatch"], f_drift_hz=env["f_drift_hz"], crest_to_mean=env["crest_to_mean"],
                spp=env["spp"], leftover_s=env["leftover_s"])
    return out, info


def reference_current_lines(harmonics: list, ref: str, columns: dict) -> list:
    """Review text: the current the 0 V reference takes (minus the sum of the driven terminals), and a warning
    when the driven currents cancel at the fundamental: the usual sign of a column that counts current OUT of
    the board (e.g. the lower capacitor of a half bridge, I(C) from the midpoint to the return) used at + 1."""
    def rms(sel, signs=None):
        return math.sqrt(sum((1.0 if h.get("dc") else 0.5) * abs(sum((signs or {}).get(t, 1) * complex(*z)
                                                                      for t, z in h["I"].items())) ** 2 for h in sel))
    ac = [h for h in harmonics if not h.get("dc")]
    out = [f"  {ref} (0 V reference) takes back the sum of the driven terminals: {rms(harmonics):.4g} A rms."]
    h1 = next((h for h in ac if h["k"] == 1), None)
    if h1 and len(h1["I"]) == 2:
        a, b = h1["I"]
        each = min(abs(complex(*h1["I"][a])), abs(complex(*h1["I"][b])))
        if each > 0 and abs(complex(*h1["I"][a]) + complex(*h1["I"][b])) < 0.1 * each:
            out.append(f"  CHECK THE SIGNS: at the fundamental the currents of {a} and {b} cancel, so {ref} carries none of it. "
                       f"That is right if the current only passes from {a} to {b}. If {ref} is the midpoint that feeds both "
                       f"(a capacitive half-bridge leg), one column counts current out of the board: set the scale of {b} "
                       f"({columns.get(b, '')}) to the opposite sign; {ref} then takes {rms(harmonics, {b: -1}):.4g} A rms.")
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


GEN_SHAPES = ("sine", "triangle", "trapezoid", "sawtooth", "pwl")
PWL_DEFAULT = [(0.0, -20.0), (0.2e-6, 15.0), (4.0e-6, 20.0), (4.2e-6, -15.0), (8.0e-6, -20.0)]


def parse_pwl(text: str, t_unit: float = 1e-6) -> list:
    """Points of a piecewise-linear waveform from text: one 'time, current' pair per line (time in t_unit,
    default us; current in A). Separators: comma, semicolon, tab or spaces (with ';' or tab, a decimal comma
    is accepted). Empty lines and lines starting with # are skipped. Returns [(t_s, I_A), ...]."""
    import re
    pts = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ";" in line or "\t" in line:
            cells = [c.replace(",", ".") for c in re.split(r"[;\t]+", line) if c.strip()]
        else:
            cells = [c for c in re.split(r"[,\s]+", line) if c]
        if len(cells) < 2:
            raise WaveformError(f"PWL line {n}: two numbers expected (time, current): '{line}'")
        try:
            pts.append((float(cells[0]) * t_unit, float(cells[1])))
        except ValueError:
            raise WaveformError(f"PWL line {n}: not a number: '{line}'") from None
    return pts


def format_pwl(points: list, t_unit: float = 1e-6) -> str:
    return "\n".join(f"{t / t_unit:g}, {i:g}" for t, i in points)


def _pwl_check(points, T: float) -> str:
    if not points or len(points) < 2:
        return "a PWL waveform needs at least two points (time, current)"
    ts = [t for t, _ in points]
    if any(b < a for a, b in zip(ts, ts[1:])):
        return "PWL times must not decrease (equal times = a vertical step)"
    if ts[0] < 0 or ts[-1] > T * (1 + 1e-9):
        return (f"PWL times must lie within one period, 0 ... {T * 1e6:.4g} us (the last point is at "
                f"{ts[-1] * 1e6:.4g} us: lower the frequency or use 'Period = last point')")
    return ""


def pwl_values(points, ph: np.ndarray, T: float) -> np.ndarray:
    """The periodic piecewise-linear waveform at the times ph (within one period, 0 <= ph < T): linear between
    the points, and from the last point back to the first one across the period boundary."""
    t = [p[0] for p in points]
    v = [p[1] for p in points]
    if t[0] > 0:                                       # wrap: from the last point of the previous period
        t, v = [t[-1] - T] + t, [v[-1]] + v
    if t[-1] < T:                                      # ... to the first point of the next one
        t, v = t + [points[0][0] + T], v + [points[0][1]]
    return np.interp(ph, np.asarray(t, float), np.asarray(v, float))
GEN_SAMPLES = 4096                    # per period; = spectrum()'s default, so the FFT sees the samples as made


def gen_check(shape: str, f: float, rise_s: float = 0.0, fall_s: float = 0.0, on_s: float = 0.0,
              pwl: list = None) -> str:
    """'' if the timing fits in one period, else what is wrong."""
    T = 1.0 / f
    if shape == "pwl":
        return _pwl_check(pwl, T)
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
             ac_only: bool = False, envelope_s: float = 0.0, samples: int = GEN_SAMPLES,
             pwl: list = None) -> Waveforms:
    """A test waveform swinging between offset - amplitude and offset + amplitude, starting at t = 0:
      sine       offset + A sin(2 pi f t)
      triangle   rises from the low to the high level in rise_s, falls back in the rest of the period
                 (rise_s = T/2: symmetric; rise_s = T or 0: a sawtooth)
      sawtooth   rises over T - fall_s, falls back in fall_s (0 = ideal edge, one sample)
      trapezoid  rise_s, then high, fall_s, then low; on_s is the width at the 50 % level
                 (rise = fall = 0: rectangular)
      pwl        piecewise linear through `pwl` = [(t_s, I_A), ...] within one period (0 ... 1/f), linear
                 between the points and from the last point back to the first one; equal times = a step.
                 The currents are used as given (amplitude ignored); offset adds to them.
    Edges shorter than one sample (T / 4096) are one sample long. ac_only: the mean is removed (offset
    ignored), e.g. for a current into a capacitor bank, which cannot carry DC.
    envelope_s > 0: a record of that length (rounded to whole periods) multiplied by the half-sine envelope
    |sin(pi t / envelope_s)| -- e.g. 10 ms: the envelope of a 50 Hz line, rectified; `periods` is ignored."""
    err = gen_check(shape, f, rise_s, fall_s, on_s, pwl)
    if err:
        raise WaveformError(err)
    T = 1.0 / f
    n = int(samples)
    dt = T / n
    if envelope_s > 0:
        periods = max(1, int(round(envelope_s * f)))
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
    elif shape == "pwl":
        u = pwl_values(pwl, ph, T)
    else:
        raise WaveformError(f"unknown shape {shape}")
    x = u if shape == "pwl" else amplitude * u
    x = x - x[:n].mean() if ac_only else x + offset
    if envelope_s > 0:
        x = x * np.abs(np.sin(np.pi * t / (periods * T)))
    return Waveforms(t=t, columns={name: x}, source=f"generated {shape}" + (" with an envelope" if envelope_s > 0 else ""))


def gen_describe(spec: dict) -> str:
    s = spec["shape"]
    if s == "pwl":
        pts = spec.get("pwl") or []
        txt = (f"piecewise linear, {len(pts)} points, {spec['f']:g} Hz (period {1e6 / spec['f']:.4g} us), "
               + ("AC only (mean removed)" if spec.get("ac_only") else f"offset {spec['offset']:g} A"))
    else:
        txt = (f"{s}, {spec['f']:g} Hz, amplitude {spec['amplitude']:g} A, "
               + ("AC only (mean removed)" if spec.get("ac_only") else f"offset {spec['offset']:g} A"))
    if s == "triangle":
        txt += f", rise {spec['rise_s'] * 1e6:g} us"
    elif s == "sawtooth":
        txt += f", fall {spec['fall_s'] * 1e6:g} us"
    elif s == "trapezoid":
        txt += (f", rise {spec['rise_s'] * 1e6:g} us, on {spec['on_s'] * 1e6:g} us (50 %), "
                f"fall {spec['fall_s'] * 1e6:g} us")
    if spec.get("envelope_ms"):
        txt += f"; half-sine envelope over {spec['envelope_ms']:g} ms (the waveform above is the crest period)"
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
