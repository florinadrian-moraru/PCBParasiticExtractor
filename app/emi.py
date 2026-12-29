"""Conducted emissions, CISPR 25 voltage method (150 kHz - 108 MHz): a LISN test bench around a QSpice circuit,
the transient run and an EMI receiver in post-processing.

    netlist_text(qsch)                 -> QSpice's netlist of the schematic (QUX -Netlist -stdout)
    sources(netlist)                   -> [(name, node+, node-)] of the independent voltage sources
    build_testbench(netlist, opts)     -> (text, notes): the netlist with the LISNs between the supply source
                                          and the circuit, the supply wires, the capacitances to the table
    receiver(t, v, band)               -> (f, peak, average) in V rms: CISPR 16 time-domain receiver
    run(cfg, log)                      -> the run folder's files (main(): python -m app.emi config.json)

The test bench (the book's Fig. 2.24 / Ch. 10 setup, Hansen & Barchanski, EMC Simulation of Electronic Systems):
the supply source is cut from the circuit and feeds it through a LISN in each supply line (5 uH, 1 uF at the
supply side, 100 nF to the measurement port, 1 kOhm, and the receiver's 50 Ohm) whose ground is the metal
table. With "return grounded at the table" only the positive line has a LISN and the circuit's return is tied
to the table. The circuit's ground stays node 0; the table is a node of its own and the receiver voltages are
taken against it. The supply source's negative side is tied to the table by 1 MOhm (DC only).

The receiver (CISPR 16-1-1, time-domain): the record is detrended to join smoothly at its ends, transformed once,
and for each receiver frequency the spectrum is weighted by a Gaussian IF filter of the band's 6 dB bandwidth
(9 kHz below 30 MHz, 120 kHz above) and transformed back: the IF envelope over the record. The peak detector is
its maximum, the average detector its mean, over the part of the record not reached by the record's ends through
the filter. Calibrated so that a sine of amplitude A reads A / sqrt(2) (the rms value), as receivers do.
The quasi-peak detector (charge 1 ms, discharge 160 / 550 ms, meter 160 / 100 ms) runs on the same envelope, the
record taken as repeating (its periodic steady state is solved for).
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time

import numpy as np

MU0 = 4e-7 * math.pi
EPS0 = 8.8541878128e-12
QSPICE_DIR = r"C:\Program Files\QSPICE"

LISNS = {"5uH": {"L": 5e-6, "label": "5 \u00b5H (CISPR 25)"},
         "50uH": {"L": 50e-6, "label": "50 \u00b5H (CISPR 16-1-2)"}}
LISN_C_SUPPLY, LISN_C_OUT, LISN_R_DIS, R_RX = 1e-6, 100e-9, 1e3, 50.0

# CISPR 16 receiver bands used here: (name, f from, f to, 6 dB bandwidth, frequency step)
RX_BANDS = [("B", 150e3, 30e6, 9e3, 4.5e3), ("C", 30e6, 108e6, 120e3, 60e3)]
# quasi-peak detector (CISPR 16-1-1): charge and discharge time constants per band
QP_TAU = {"B": (1e-3, 160e-3, 160e-3), "C": (1e-3, 550e-3, 100e-3)}   # charge, discharge, meter

# CISPR 25 conducted emission limits, voltage method, average detector, classes 1-5, dBuV
# (Hansen & Barchanski Table 10.1, after Adamczyk 2018). The peak limits are 20 dB above (class 5 checked
# against the published peak table for LW, MW, CB and FM). Check against your copy of the standard: the file
# emi_limits.json in the run folder can be edited and the spectrum re-evaluated.
LIMIT_BANDS = [
    ("LW", 0.15e6, 0.30e6, (90, 80, 70, 60, 50)),
    ("MW", 0.53e6, 1.8e6, (66, 58, 50, 42, 34)),
    ("SW", 5.9e6, 6.2e6, (57, 51, 45, 39, 33)),
    ("CB", 26e6, 28e6, (48, 42, 36, 30, 24)),
    ("VHF I", 30e6, 54e6, (48, 42, 36, 30, 24)),
    ("TV I", 41e6, 88e6, (48, 42, 36, 30, 24)),
    ("VHF II", 68e6, 87e6, (42, 36, 30, 24, 18)),
    ("FM", 76e6, 108e6, (42, 36, 30, 24, 18)),
]
PEAK_ABOVE_AV = 20.0


class EmiError(Exception):
    pass


def progress(f: float, text: str):
    print(f"PROGRESS {f:.3f} {text}", flush=True)


def limits_table(cls: int) -> list:
    """[{band, f1, f2, av, pk, qp}] for class 1-5; qp None: enter the quasi-peak limits from the standard in the
    run's emi_limits.json to have them checked."""
    return [{"band": n, "f1": a, "f2": b, "av": float(v[cls - 1]), "pk": float(v[cls - 1]) + PEAK_ABOVE_AV,
             "qp": None} for n, a, b, v in LIMIT_BANDS]


DET_NAME = {"pk": "peak", "qp": "quasi-peak", "av": "average"}


# ---------------------------------------------------------------- the circuit's netlist
_SI = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "\u00b5": 1e-6, "m": 1e-3, "k": 1e3, "meg": 1e6, "g": 1e9,
       "t": 1e12}


def num(text: str) -> float:
    m = re.fullmatch(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)(meg|[fpnu\u00b5mkgt])?[a-z]*\s*", text, re.I)
    if not m:
        raise ValueError(text)
    return float(m.group(1)) * _SI.get((m.group(2) or "").lower(), 1.0)


def spice_num(x: float) -> str:
    return f"{x:.6g}"


def qux() -> str:
    for p in (os.environ.get("QSPICE_QUX", ""), os.path.join(QSPICE_DIR, "QUX.exe")):
        if p and os.path.isfile(p):
            return p
    raise EmiError("QSpice's QUX.exe was not found (C:\\Program Files\\QSPICE).")


def simulator() -> str:
    for n in ("QSPICE64.exe", "QSPICE80.exe"):
        p = os.path.join(QSPICE_DIR, n)
        if os.path.isfile(p):
            return p
    raise EmiError("QSpice (QSPICE64.exe) was not found in C:\\Program Files\\QSPICE.")


def netlist_text(qsch: str) -> str:
    """QSpice's netlist of the schematic, written to stdout: nothing is written beside the user's file."""
    r = subprocess.run([qux(), "-Netlist", qsch, "-stdout"], capture_output=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    text = r.stdout.decode("latin-1")
    if not re.search(r"^\.end\b", text, re.I | re.M):
        raise EmiError(f"QSpice did not netlist {os.path.basename(qsch)}: {r.stderr.decode('latin-1')[:300]}")
    return text


def _lines(text: str) -> list:
    return text.replace("\r", "").split("\n")


def sources(text: str) -> list:
    """[(name, node+, node-, value text)] of the independent voltage sources."""
    out = []
    for ln in _lines(text):
        t = ln.split()
        if t and t[0][0] in "Vv" and len(t) >= 3:
            out.append((t[0], t[1], t[2], " ".join(t[3:])))
    return out


def likely_supply(text: str, srcs: list) -> int:
    """Index of the source that most likely supplies the circuit: a DC source (no pulse / sine / PWL) with a
    series resistance or feeding a subcircuit pin (the board model), else the first DC source."""
    sub_nodes = set()
    for ln in _lines(text):
        t = ln.split()
        if t and t[0][0] in "Xx":
            sub_nodes.update(t[1:-1])
    best, score = 0, -1
    for i, (_nm, p, _n, val) in enumerate(srcs):
        low = val.lower()
        if any(k in low for k in ("pulse", "sin", "pwl", "exp(", "sffm", "ac ")):
            continue
        sc = 1 + (2 if p in sub_nodes else 0) + (1 if "rser" in low else 0)
        if sc > score:
            best, score = i, sc
    return best


def nodes(text: str) -> list:
    """The circuit's node names (from the two-terminal elements and the X lines), sorted."""
    from .qsch_board import parse_netlist
    found = set()
    for name, (nds, _rest) in parse_netlist(text).items():
        if nds:
            found.update(nds)
    return sorted(found, key=lambda n: (n != "0", n.upper()))


def tran_of(text: str):
    """(Tstop, Tstart, max step) of the netlist's .tran, None where missing."""
    for ln in _lines(text):
        t = ln.split()
        if t and t[0].lower() == ".tran":
            vals = []
            for x in t[1:]:
                try:
                    vals.append(num(x))
                except ValueError:
                    break
            if len(vals) == 1:
                return vals[0], None, None
            if len(vals) >= 2:
                return vals[1], (vals[2] if len(vals) > 2 else None), (vals[3] if len(vals) > 3 else None)
    return None, None, None


# ---------------------------------------------------------------- the supply wires (two wires over the table)
def wire_matrices(n: int, height: float, dia: float, spacing: float):
    """Per-metre inductance and Maxwell capacitance matrices of n (1 or 2) round wires at a height over a
    ground plane (images; air): L = mu0 / 2pi * [ln(2h/r), ln(sqrt(d^2 + 4h^2) / d)], C = mu0 eps0 L^-1."""
    r = dia / 2
    l11 = math.log(2 * height / r)
    if n == 1:
        lm = np.array([[l11]])
    else:
        l12 = math.log(math.sqrt(spacing ** 2 + 4 * height ** 2) / spacing)
        lm = np.array([[l11, l12], [l12, l11]])
    lm *= MU0 / (2 * math.pi)
    return lm, MU0 * EPS0 * np.linalg.inv(lm)


def wire_lines(ends: list, length: float, height: float, dia: float, spacing: float, sections: int = 2) -> tuple:
    """SPICE lines of the supply wires as `sections` pi sections: ends = [(name, from node, to node)]."""
    n = len(ends)
    lm, cm = wire_matrices(n, height, dia, spacing)
    lw, cg = lm * length / sections, cm * length / sections
    c_table = [cg[i, :].sum() for i in range(n)]          # each wire to the table
    c_mut = -cg[0, 1] if n == 2 else 0.0                  # wire to wire
    out = []
    for i, (nm, a, b) in enumerate(ends):
        pts = [a] + [f"EMI_W{nm}{k}" for k in range(1, sections)] + [b]
        for k in range(sections):
            out.append(f"LEMI_W{nm}{k + 1} {pts[k]} {pts[k + 1]} {spice_num(lw[i, i])}")
        for k, p in enumerate(pts):
            share = 0.5 if k in (0, sections) else 1.0
            out.append(f"CEMI_W{nm}{k} {p} EMI_TABLE {spice_num(c_table[i] * share)}")
    if n == 2:
        kk = lm[0, 1] / lm[0, 0]
        p0 = [ends[0][1]] + [f"EMI_W{ends[0][0]}{k}" for k in range(1, sections)] + [ends[0][2]]
        p1 = [ends[1][1]] + [f"EMI_W{ends[1][0]}{k}" for k in range(1, sections)] + [ends[1][2]]
        for k in range(sections):
            out.append(f"KEMI_W{k + 1} LEMI_W{ends[0][0]}{k + 1} LEMI_W{ends[1][0]}{k + 1} {kk:.6f}")
        for k in range(sections + 1):
            share = 0.5 if k in (0, sections) else 1.0
            out.append(f"CEMI_WM{k} {p0[k]} {p1[k]} {spice_num(c_mut * share)}")
    info = {"L_self_nH": lm[0, 0] * length * 1e9, "C_table_pF": c_table[0] * sections * 1e12}
    if n == 2:
        info["L_mutual_nH"] = lm[0, 1] * length * 1e9
        info["C_between_pF"] = c_mut * sections * 1e12
    return out, info


# ---------------------------------------------------------------- the test bench
def build_testbench(text: str, opts: dict, base_dir: str = "") -> tuple:
    """opts: source (name), lisn ("5uH" / "50uH"), two_lisn (bool), wires (None or {length, height, dia,
    spacing} in m), table_caps ([(node, F)]), tstop, tstart, maxstep. Returns (netlist, notes)."""
    src = opts["source"]
    lines, notes, found = _lines(text), [], None
    out = []
    for ln in lines:
        t = ln.split()
        low = t[0].lower() if t else ""
        if t and t[0].upper() == src.upper():
            found = (t[1], t[2])
            out.append(" ".join([t[0], "EMI_BAT_P", "EMI_BAT_N"] + t[3:]))
            continue
        if low in (".tran", ".ac", ".dc", ".op", ".noise", ".tf", ".step", ".four", ".save"):
            out.append("* (test bench) " + ln)
            if low != ".tran":
                notes.append(f"left out: {ln.strip()[:80]}")
            continue
        if low in (".lib", ".inc", ".include") and len(t) >= 2 and base_dir:
            p = " ".join(t[1:]).strip('"')
            if not os.path.isabs(p) and os.path.isfile(os.path.join(base_dir, p)):
                ln = f'{t[0]} "{os.path.normpath(os.path.join(base_dir, p))}"'
        if low == ".end":
            break
        out.append(ln)
    if found is None:
        raise EmiError(f"the supply source {src} is not in the netlist")
    p_node, n_node = found
    L = LISNS[opts.get("lisn", "5uH")]["L"]
    two = opts.get("two_lisn", True)
    wires = opts.get("wires")
    b = ["", "* ---- CISPR 25 conducted emission test bench (PCB Parasitic Extractor) ----",
         f"* supply {src}: + {p_node}, - {n_node}; table = EMI_TABLE; receivers: EMI_P_RX, EMI_N_RX (50 Ohm)"]

    def lisn(tag, bat, dut):
        return [f"LEMI_{tag}1 {bat} {dut} {spice_num(L)}",
                f"CEMI_{tag}1 {bat} EMI_TABLE {spice_num(LISN_C_SUPPLY)}",
                f"CEMI_{tag}2 {dut} EMI_{tag}_RX {spice_num(LISN_C_OUT)}",
                f"REMI_{tag}1 EMI_{tag}_RX EMI_TABLE {spice_num(LISN_R_DIS)}",
                f"REMI_{tag}2 EMI_{tag}_RX EMI_TABLE {spice_num(R_RX)}"]
    p_end = "EMI_P_DUT" if wires else p_node
    b += ["* LISN, positive line"] + lisn("P", "EMI_BAT_P", p_end)
    if two:
        n_end = "EMI_N_DUT" if wires else n_node
        b += ["* LISN, negative line"] + lisn("N", "EMI_BAT_N", n_end)
        b += [f"REMI_BAT EMI_BAT_N EMI_TABLE 1Meg"]
    else:
        b += ["* return grounded at the table: no LISN in the negative line",
              f"VEMI_GND {n_node} EMI_TABLE 0", "VEMI_BAT EMI_BAT_N EMI_TABLE 0"]
    if wires:
        ends = [("P", "EMI_P_DUT", p_node)] + ([("N", "EMI_N_DUT", n_node)] if two else [])
        wl, info = wire_lines(ends, wires["length"], wires["height"], wires["dia"], wires["spacing"])
        b += [f"* supply wires: {wires['length'] * 1e3:g} mm, {wires['height'] * 1e3:g} mm over the table, "
              f"{wires['dia'] * 1e3:g} mm diameter" + (f", {wires['spacing'] * 1e3:g} mm apart" if two else "")]
        b += wl
        notes.append("supply wires: " + ", ".join(f"{k} {v:.3g}" for k, v in info.items()))
    for i, (nd, c) in enumerate(opts.get("table_caps") or []):
        b.append(f"CEMI_T{i + 1} {nd} EMI_TABLE {spice_num(c)}")
    tstop, tstart, dt = opts["tstop"], opts["tstart"], opts["maxstep"]
    b += [f".tran 0 {spice_num(tstop)} {spice_num(tstart)} {spice_num(dt)}",
          ".save V(EMI_P_RX) V(EMI_N_RX) V(EMI_TABLE)" if two else ".save V(EMI_P_RX) V(EMI_TABLE)",
          ".end", ""]
    return "\n".join(out + b), notes


def local_dlls(text: str, base_dir: str) -> list:
    """DLL files of the schematic's folder that the netlist names (QSpice looks for them beside the netlist)."""
    if not base_dir or not os.path.isdir(base_dir):
        return []
    body = text.lower()
    return [os.path.join(base_dir, f) for f in os.listdir(base_dir)
            if f.lower().endswith(".dll") and re.search(r"\b" + re.escape(f[:-4].lower()) + r"\b", body)]


# ---------------------------------------------------------------- the receiver
def uniform(t: np.ndarray, v: np.ndarray, t0: float, t1: float, dt: float):
    """The record from t0 to t1 on a uniform grid, detrended so that its ends meet."""
    n = int(round((t1 - t0) / dt))
    tu = t0 + dt * np.arange(n)
    vu = np.interp(tu, t, v)
    vu = vu - vu.mean()
    ramp = (vu[-1] - vu[0]) * (np.arange(n) / max(n - 1, 1) - 0.5)
    return tu, vu - ramp


def quasi_peak(env: np.ndarray, ts: float, tau_c: float, tau_d: float, tau_m: float, iters: int = 12) -> np.ndarray:
    """Quasi-peak readings of envelopes (rows, sampled every ts) that repeat: the record is the steady state and
    is taken as repeating. The detector charges with tau_c while the envelope is above its output and discharges
    with tau_d otherwise; its periodic steady state is found as the fixed point of one pass over the record
    (secant iteration from the average and the peak). The meter, a critically damped instrument 1 / (1 + s tau_m)^2,
    is applied to that periodic output in the frequency domain; the reading is its maximum."""
    ac, ad = math.exp(-ts / tau_c), math.exp(-ts / tau_d)

    n = env.shape[1]

    def one_pass(y0, keep=False):
        y = y0.copy()
        out = np.empty_like(env) if keep else None
        for k in range(n):
            e = env[:, k]
            y = np.where(e > y, e + (y - e) * ac, y * ad)
            if keep:
                out[:, k] = y
        return y, out
    lo, hi = env.mean(axis=1), env.max(axis=1)
    glo, ghi = one_pass(lo)[0] - lo, one_pass(hi)[0] - hi
    x = hi
    for _ in range(iters):
        den = ghi - glo
        x = np.where(np.abs(den) > 1e-30, hi - ghi * (hi - lo) / np.where(den == 0, 1, den), hi)
        x = np.clip(x, 0, env.max(axis=1))
        g = one_pass(x)[0] - x
        if np.all(np.abs(g) <= 1e-6 * np.maximum(env.max(axis=1), 1e-30)):
            break
        lo, glo, hi, ghi = hi, ghi, x, g
    _y, ys = one_pass(x, keep=True)
    f = np.fft.rfftfreq(n, ts)
    meter = np.fft.irfft(np.fft.rfft(ys, axis=1) / (1 + 2j * math.pi * f * tau_m) ** 2, n, axis=1)
    return meter.max(axis=1)


def receiver(vu: np.ndarray, dt: float, band: tuple, spec: np.ndarray = None, qp: bool = True):
    """(f, peak, average, quasi-peak) in V rms for one receiver band (name, f1, f2, rbw, step). vu: uniform
    record; quasi-peak None when qp is False."""
    name, f1, f2, rbw, step = band
    n = len(vu)
    T = n * dt
    if spec is None:
        spec = np.fft.rfft(vu)
    df = 1.0 / T
    a = 4 * math.log(2) / rbw ** 2                      # H(f) = exp(-a f^2): 0.5 at rbw / 2
    sig_t = math.sqrt(a / 2) / math.pi                  # the filter's impulse response: Gaussian of this sigma
    edge = 4.5 * sig_t
    if T <= 2 * edge * 1.2:
        raise EmiError(f"the record ({T * 1e6:.0f} us) is too short for the {rbw / 1e3:g} kHz bandwidth: it needs "
                       f"at least {2.4 * edge * 1e6:.0f} us")
    half = int(math.ceil(2.5 * rbw / df))
    m = 2 * half + 1
    npad = 1 << max(6, int(math.ceil(math.log2(8 * m))))
    tt = np.arange(npad) * T / npad
    valid = (tt >= edge) & (tt <= T - edge)
    freqs = np.arange(f1, f2 + step / 2, step)
    pk, av, qv = np.zeros(len(freqs)), np.zeros(len(freqs)), np.zeros(len(freqs))
    tau_c, tau_d, tau_m = QP_TAU[name]
    offs = np.arange(-half, half + 1)
    chunk = max(1, int(4e6 // npad))
    for c0 in range(0, len(freqs), chunk):
        fs = freqs[c0:c0 + chunk]
        k0 = np.round(fs / df).astype(int)
        kk = k0[:, None] + offs[None, :]
        ok = (kk >= 1) & (kk < len(spec))
        x = np.where(ok, spec[np.clip(kk, 0, len(spec) - 1)], 0)
        h = np.exp(-a * (kk * df - fs[:, None]) ** 2)
        buf = np.zeros((len(fs), npad), complex)
        buf[:, offs % npad] = x * h
        env = np.abs(np.fft.ifft(buf, axis=1)) * npad * (2.0 / n) / math.sqrt(2)
        pk[c0:c0 + chunk] = env[:, valid].max(axis=1)
        av[c0:c0 + chunk] = env[:, valid].mean(axis=1)
        if qp:
            qv[c0:c0 + chunk] = quasi_peak(env[:, valid], T / npad, tau_c, tau_d, tau_m)
    return freqs, pk, av, (qv if qp else None)


def dbuv(v: np.ndarray) -> np.ndarray:
    return 20 * np.log10(np.maximum(v, 1e-12) / 1e-6)


def spectrum(t: np.ndarray, v: np.ndarray, t0: float, t1: float, dt: float = 1e-9, qp: bool = True) -> dict:
    """{f, pk, av, qp} (dBuV) over 150 kHz - 108 MHz."""
    _tu, vu = uniform(t, v, t0, t1, dt)
    spec = np.fft.rfft(vu)
    fs, pks, avs, qps = [], [], [], []
    for band in RX_BANDS:
        f, pk, av, qv = receiver(vu, dt, band, spec, qp=qp)
        if fs:                                          # the band edge: the lower band's point is kept
            f, pk, av, qv = f[1:], pk[1:], av[1:], (qv[1:] if qp else None)
        fs.append(f), pks.append(pk), avs.append(av), qps.append(qv)
    out = {"f": np.concatenate(fs), "pk": dbuv(np.concatenate(pks)), "av": dbuv(np.concatenate(avs))}
    if qp:
        out["qp"] = dbuv(np.concatenate(qps))
    return out


def steady_check(t: np.ndarray, v: np.ndarray, limits: list):
    """The highest difference (dB) between the band maxima of the record's first and second half, with its band,
    or None when the halves are too short for the 9 kHz filter (a record under 0.8 ms)."""
    t0, t1 = t[0], t[-1]
    if t1 - t0 < 0.8e-3:
        return None
    tm = (t0 + t1) / 2
    a, b = spectrum(t, v, t0, tm, qp=False), spectrum(t, v, tm, t1, qp=False)
    worst = (0.0, "")
    for ra, rb in zip(margins(a, limits), margins(b, limits)):
        for det in ("pk", "av"):
            la, lb_ = ra[det]["level"], rb[det]["level"]
            if max(la, lb_) < min(ra[det]["limit"], rb[det]["limit"]) - 40:
                continue                                # far under the limit: not of interest
            d = abs(la - lb_)
            if d > worst[0]:
                worst = (d, f"{ra['band']} {'peak' if det == 'pk' else 'average'}")
    return worst


def margins(sp: dict, limits: list) -> list:
    """Per limit band and detector: the highest level, its frequency, the limit and the margin (limit - level)."""
    out = []
    for lb in limits:
        sel = (sp["f"] >= lb["f1"] - 1) & (sp["f"] <= lb["f2"] + 1)
        if not sel.any():
            continue
        row = {"band": lb["band"], "f1": lb["f1"], "f2": lb["f2"]}
        for det in ("pk", "qp", "av"):
            if det not in sp:
                continue
            lim = lb.get(det)
            i = np.argmax(np.where(sel, sp[det], -1e9))
            row[det] = {"level": float(sp[det][i]), "f": float(sp["f"][i]), "limit": lim,
                        "margin": None if lim is None else lim - float(sp[det][i])}
        # CISPR 25: the average limit, and the peak or the quasi-peak limit
        av_ok = row["av"]["margin"] >= 0
        pk_ok = row["pk"]["margin"] >= 0
        qp_ok = "qp" in row and row["qp"]["margin"] is not None and row["qp"]["margin"] >= 0
        row["ok"] = av_ok and (pk_ok or qp_ok)
        out.append(row)
    return out


# ---------------------------------------------------------------- output
def plot(path: str, spectra: dict, limits: list, title: str):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker
    lines = list(spectra)
    fig, axs = plt.subplots(len(lines), 1, figsize=(10, 3.6 * len(lines) + 0.6), sharex=True, squeeze=False)
    for ax, ln in zip(axs[:, 0], lines):
        sp = spectra[ln]
        f = sp["f"] / 1e6
        ax.semilogx(f, sp["av"], color="#e8a33d", lw=0.9, label="average", zorder=2)
        if "qp" in sp:
            ax.semilogx(f, sp["qp"], color="#3a9e6f", lw=0.9, label="quasi-peak", zorder=3)
        ax.semilogx(f, sp["pk"], color="#2a5db0", lw=0.9, label="peak", zorder=4)
        for i, lb in enumerate(limits):
            x = [lb["f1"] / 1e6, lb["f2"] / 1e6]
            ax.plot(x, [lb["pk"]] * 2, color="#222222", lw=1.8, label="peak limit" if i == 0 else None, zorder=5)
            ax.plot(x, [lb["av"]] * 2, color="#222222", lw=1.8, ls="--", label="average limit" if i == 0 else None,
                    zorder=5)
            if lb.get("qp") is not None:
                ax.plot(x, [lb["qp"]] * 2, color="#222222", lw=1.8, ls=":",
                        label="quasi-peak limit" if "quasi-peak limit" not in ax.get_legend_handles_labels()[1]
                        else None, zorder=5)
        lo = min(np.min(sp["av"]), min(lb["av"] for lb in limits)) - 10
        hi = max(np.max(sp["pk"]), max(lb["pk"] for lb in limits)) + 10
        ax.set_ylim(max(lo, -20), hi)
        ax.set_ylabel(f"{ln} line (dB\u00b5V)")
        ax.grid(True, which="both", color="#dddddd", lw=0.5)
        hs, ls_ = ax.get_legend_handles_labels()
        order = [ls_.index(n) for n in ("peak", "quasi-peak", "average", "peak limit", "quasi-peak limit",
                                         "average limit") if n in ls_]
        ax.legend([hs[i] for i in order], [ls_[i] for i in order], loc="lower right", bbox_to_anchor=(1.0, 1.0),
                  fontsize=8, frameon=False, ncol=len(order), borderaxespad=0.2)
    axs[-1, 0].set_xlim(0.15, 108)
    ticks = [0.15, 0.2, 0.3, 0.5, 1, 2, 3, 5, 10, 20, 30, 50, 100]
    for ax in axs[:, 0]:                  # every panel gets its frequencies, not only the lowest
        ax.set_xlabel("frequency (MHz)")
        ax.set_xticks(ticks)
        ax.set_xticklabels([f"{x:g}" for x in ticks])
        ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
        ax.tick_params(axis="x", labelbottom=True)
    axs[0, 0].set_title(title, fontsize=10, loc="left")
    fig.tight_layout()
    fig.savefig(path, dpi=130)
    plt.close(fig)


def write_csv(path: str, spectra: dict):
    lines = list(spectra)
    f = spectra[lines[0]]["f"]
    dets = [d for d in ("pk", "qp", "av") if d in spectra[lines[0]]]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("f_Hz," + ",".join(f"{ln}_{DET_NAME[d]}_dBuV" for ln in lines for d in dets) + "\n")
        for i in range(len(f)):
            fh.write(f"{f[i]:.0f}," + ",".join(f"{spectra[ln][d][i]:.2f}" for ln in lines for d in dets) + "\n")


def summary_text(cfg: dict, spectra: dict, limits: list, notes: list, sim_s: float) -> str:
    o = cfg["options"]
    out = [f"Conducted emissions, CISPR 25 voltage method, class {cfg['class']}",
           f"Schematic: {cfg['qsch']}",
           f"Supply source {o['source']}; LISN {LISNS[o.get('lisn', '5uH')]['label']}, "
           + ("in both supply lines (return through its LISN)" if o.get("two_lisn", True)
              else "in the positive line (return grounded at the table)"),
           f"Record: {o['tstart'] * 1e3:g} to {o['tstop'] * 1e3:g} ms, max. step {o['maxstep'] * 1e9:g} ns; "
           f"QSpice {sim_s:.0f} s", ""]
    worst, all_ok, qp_missing = None, True, False
    for ln, sp in spectra.items():
        dets = [d for d in ("pk", "qp", "av") if d in sp]
        out.append(f"{ln} line (dBuV: level at MHz, limit, margin)")
        out.append(f"  {'band':<7} {'MHz':<13} " + "".join(f"{DET_NAME[d]:<32}" for d in dets) + "verdict")
        for r in margins(sp, limits):
            cells = []
            for det in dets:
                d = r[det]
                lim = "     -" if d["limit"] is None else f"{d['limit']:6.0f}"
                mar = "      -" if d["margin"] is None else f"{d['margin']:7.1f}"
                cells.append(f"{d['level']:7.1f} {d['f'] / 1e6:7.2f} {lim} {mar}  ")
                if d["margin"] is not None and det != "qp" and (worst is None or d["margin"] < worst[0]):
                    worst = (d["margin"], ln, r["band"], det, d["f"])
            if not r["ok"]:
                all_ok = False
                if r["av"]["margin"] >= 0 and r["pk"]["margin"] < 0 and r.get("qp", {}).get("limit") is None:
                    qp_missing = True
            out.append(f"  {r['band']:<7} {r['f1'] / 1e6:6.2f}-{r['f2'] / 1e6:<6.2f} " + "".join(cells)
                       + ("pass" if r["ok"] else "FAIL"))
        out.append("")
    if worst:
        out.append(f"The simulated circuit {'passes' if all_ok else 'fails'} class {cfg['class']} (CISPR 25: the "
                   f"average limit, and the peak or the quasi-peak limit). Smallest peak / average margin "
                   f"{worst[0]:.1f} dB ({worst[1]} line, {worst[2]}, {DET_NAME[worst[3]]} detector, "
                   f"{worst[4] / 1e6:.2f} MHz). Margin = limit - level: negative is over the limit.")
        if qp_missing:
            out.append("Over the peak limit but under the average limit somewhere: the quasi-peak limit decides "
                       "there. Enter the quasi-peak limits of the standard in emi_limits.json (\"qp\") and "
                       "evaluate again.")
    out += ["", "Notes:",
            "- Receiver: CISPR 16 time-domain, 9 kHz below 30 MHz, 120 kHz above; peak, quasi-peak (charge 1 ms, "
            "discharge 160 / 550 ms, meter 160 / 100 ms; the record taken as repeating) and average detectors.",
            "- Limits: CISPR 25 average limits after Hansen & Barchanski Table 10.1, peak = average + 20 dB; no "
            "quasi-peak limits unless entered. Check them against your copy of the standard (emi_limits.json).",
            "- The record must be the circuit's steady state: start it after the soft start has settled.",
            "- The common-mode path needs the circuit's capacitance to the table (heat sink, case, cable "
            "screens): without it only the differential-mode noise is seen."]
    out += [f"- {n}" for n in notes]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- the run
def run(cfg: dict, log=print) -> dict:
    d = cfg["run_dir"]
    os.makedirs(d, exist_ok=True)
    o = cfg["options"]
    progress(0.02, "Netlisting the schematic")
    text = netlist_text(cfg["qsch"])
    base = os.path.dirname(os.path.abspath(cfg["qsch"]))
    tb, notes = build_testbench(text, o, base)
    cir = os.path.join(d, "testbench.cir")
    with open(cir, "w", encoding="latin-1", errors="replace") as fh:
        fh.write(tb)
    import shutil
    for dll in local_dlls(text, base):
        shutil.copy2(dll, d)
        notes.append(f"copied {os.path.basename(dll)} beside the test bench")
    lim = limits_table(int(cfg["class"]))
    with open(os.path.join(d, "emi_limits.json"), "w", encoding="utf-8") as fh:
        json.dump({"class": cfg["class"], "limits": lim}, fh, indent=1)
    progress(0.05, "QSpice: transient run")
    t0 = time.time()
    exe = cfg.get("simulator") or simulator()
    p = subprocess.Popen([exe, "-o", "testbench.log", "-r", "testbench.qraw", "testbench.cir"], cwd=d,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    while p.poll() is None:
        time.sleep(2)
        el = time.time() - t0
        progress(0.05 + 0.8 * (1 - math.exp(-el / 600)), f"QSpice: transient run, {el / 60:.1f} min")
    sim_s = time.time() - t0
    raw = os.path.join(d, "testbench.qraw")
    if not os.path.isfile(raw):
        msg = open(os.path.join(d, "testbench.log"), encoding="latin-1", errors="replace").read() \
            if os.path.isfile(os.path.join(d, "testbench.log")) else ""
        raise EmiError("QSpice wrote no waveforms. Its log:\n" + msg[-1500:])
    progress(0.87, "Receiver")
    return evaluate(cfg, notes, sim_s)


def evaluate(cfg: dict, notes: list = (), sim_s: float = 0.0) -> dict:
    """The receiver and the limits on the run folder's testbench.qraw (also for a re-evaluation with edited
    limits)."""
    from .qraw import read_qraw
    d, o = cfg["run_dir"], cfg["options"]
    w = read_qraw(os.path.join(d, "testbench.qraw"), voltages=True)
    tab = w.columns.get("V(EMI_TABLE)", np.zeros(len(w.t)))
    t0, t1 = w.t[0], w.t[-1]                            # only the record is saved (QSpice counts it from 0)
    lim_path = os.path.join(d, "emi_limits.json")
    lim = json.load(open(lim_path, encoding="utf-8"))["limits"] if os.path.isfile(lim_path) else \
        limits_table(int(cfg["class"]))
    spectra, notes = {}, list(notes)
    for ln in ("P", "N"):
        v = w.columns.get(f"V(EMI_{ln}_RX)")
        if v is not None:
            spectra[ln] = spectrum(w.t, v - tab, t0, t1)
    v = w.columns.get("V(EMI_P_RX)")
    sc = steady_check(w.t, v - tab, lim) if v is not None else None
    if sc is None:
        notes.append("steady state not checked: the record is shorter than 0.8 ms")
    else:
        notes.append(f"steady state: the record's two halves differ by at most {sc[0]:.1f} dB in a band's highest "
                     f"level (P line{', ' + sc[1] if sc[1] else ''})"
                     + ("" if sc[0] <= 3 else ": NOT STEADY. Start the record later (a longer run)"))
    progress(0.95, "Plot")
    name = cfg.get("name", "emi")
    title = f"{os.path.basename(cfg['qsch'])}: CISPR 25 class {cfg['class']}"
    plot(os.path.join(d, "emi_spectrum.png"), spectra, lim, title)
    write_csv(os.path.join(d, "emi_spectrum.csv"), spectra)
    txt = summary_text(cfg, spectra, lim, notes, sim_s)
    with open(os.path.join(d, "emi.txt"), "w", encoding="utf-8") as fh:
        fh.write(txt)
    res = {"name": name, "class": cfg["class"], "sim_s": sim_s,
           "margins": {ln: margins(sp, lim) for ln, sp in spectra.items()}}
    with open(os.path.join(d, "emi_result.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, indent=1)
    return res


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    cfg = json.load(open(argv[0], encoding="utf-8"))
    cfg.setdefault("run_dir", os.path.dirname(os.path.abspath(argv[0])))
    try:
        if len(argv) > 1 and argv[1] == "--evaluate":
            evaluate(cfg)
        else:
            run(cfg)
    except Exception as exc:                            # reported to the window
        import traceback
        traceback.print_exc()
        print(f"EMI FAILED: {exc}", flush=True)
        sys.exit(1)
    print("EMI DONE", flush=True)


if __name__ == "__main__":
    main()
