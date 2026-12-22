"""Capacitor model from measured curves (CSV): ESR(f) and |Z|(f), plus C vs DC bias and C vs temperature.

Reads the CSV files of Murata SimSurfing (graph window > CSV download) and of the TDK Product Center ("Download
data as CSV"; one table per condition below each other), and plain tables with a header line such as "Frequency [MHz], |Z| [mOhm], ESR [mOhm]". Several files can be combined, e.g. the same curves at
several DC bias voltages or temperatures.

Model spec (JSON-friendly, the curves are embedded so a project or case does not depend on the files):
  {"type": "curves", "part": str, "curves": [curve, ...], "dc_bias": V, "temp_c": degC, "temp_auto": bool}
  curve = {"kind": "R"|"Z"|"X"|"Cf"|"Lf"|"Cdc"|"Ct", "dc": V, "tc": degC, "x": [...], "y": [...], "src": file}
  (R, Z, X in ohm, Cf / Lf = apparent C / L over frequency, Cdc = C over bias, Ct = C over temperature)
temp_auto: the part is taken at the copper temperature of the run (filled in by pypeec_gen.build_case).

How Z(f) at the operating point is made:
  * |X| = sqrt(Z^2 - ESR^2); negative (capacitive) below the self-resonance, positive above it (also beyond a
    second, parallel resonance, where |Z| alone does not tell the sign).
  * X is split into C and ESL at every frequency: C comes from the low-frequency end (with its slow drop over
    log f), ESL(f) = (X + 1/(w C)) / w. Far below the resonance ESL is a tiny difference of two large numbers
    (0.1 % error of C is ~2 nH at 125 kHz for 0.8 uF), so below ESL_MIN_SHARE it is held and C takes the
    remainder. R + jX therefore equals the file's data at every frequency whatever the split.
  * Curves at several bias voltages / temperatures are interpolated linearly, clamped at the ends.
  * The Cdc and Ct curves move C from the condition of the f-curves to the operating point. A Ct curve measured
    at 0 V is used only where the bias has not changed C much: in class-II ceramics the bias suppresses the temperature dependence
    (Murata KC355WD7LP225MV01, 25 -> 105 degC: -20 % at 0 V but -1 % at 360 V), so the product of the two
    curves would be far off.
"""
from __future__ import annotations

import csv
import math
import os
import re

import numpy as np

ESL_MIN_SHARE = 0.03      # ESL is resolved from the data where w L >= 3 % of 1/(w C)
F_KEEP = (10.0, 1e9)      # frequency range kept from a file (Hz)
KIND_TEXT = {"R": "ESR over frequency", "Z": "|Z| over frequency", "X": "reactance over frequency",
             "Cf": "C over frequency", "Lf": "L over frequency", "Cdc": "C over DC bias", "Ct": "C over temperature"}


class CurveError(Exception):
    pass


# ------------------------------------------------------------------------------------------ reading

def _num(s: str, dec_comma: bool):
    s = s.strip()
    if dec_comma:
        s = s.replace(",", ".")
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


_UNIT = re.compile(r"(?:[\[\(_ ,/]|^)([pnuµμmkKMG]?)(hz|ohms?|Ω|Ω|f|h|v)\s*[\]\)]?\s*$", re.I)
_PREFIX = {"": 1.0, "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6,
           "G": 1e9, "P": 1e-12, "N": 1e-9, "U": 1e-6, "g": 1e9}


def _unit(head: str):
    """(SI factor, unit) of a column header; unit '' when none is given."""
    m = _UNIT.search(head.strip())
    if not m:
        return 1.0, ""
    pre, u = m.group(1), m.group(2).lower()
    if u == "hz" and pre == "m":
        pre = "M"                                          # nobody means millihertz
    return _PREFIX[pre], u


def _column(head: str):
    """Role of a column: 'f' / 'v' / 't' (x axes), 'R' / 'Z' / 'X' / 'C' / 'C%' / 'L', or None."""
    if _part_number(head):                                 # a series named after the part, e.g. "CKG57...(DC Bias = 225V)"
        return None
    h = head.lower()
    name = re.sub(r"[\[\(/].*", "", h).strip(" _|\"'")
    name = _UNIT.sub("", name).strip(" _|\"'") or name
    if "freq" in h or name == "f" or name in ("hz", "khz", "mhz"):
        return "f"
    if "rise" in h or "current" in h or "ripple" in h:
        return None
    if "cap" in h or name in ("c", "cs", "cp"):
        return "C%" if "change" in h or "%" in h else "C"
    if "esr" in h or "resistance" in h or name in ("r", "rs"):
        return "R"
    if "imped" in h or name == "z" or "|z|" in h:
        return "Z"
    if "reactance" in h or name in ("x", "xs"):
        return "X"
    if "induct" in h or "esl" in h or name in ("l", "ls"):
        return "L"
    if "bias" in h or "volt" in h or name in ("v", "vdc", "dc"):
        return "v"
    if "temp" in h or name == "t":
        return "t"
    return None


def _part_number(text: str) -> str:
    """The manufacturer's part number a cell starts with ('#KC355...', 'CKG57N...(No Bias)'), or ''."""
    m = re.match(r"#?\s*([A-Z0-9][A-Z0-9\-_/#]{7,})\s*(?:\(|$)", text.strip())
    ok = m and sum(ch.isdigit() for ch in m.group(1)) >= 2 and sum(ch.isalpha() for ch in m.group(1)) >= 2
    return m.group(1) if ok else ""


def _conditions(text: str, file_name: str):
    """(DC bias, temperature) named in a text like 'DC360V 25degC', else in the file name; None = not named."""
    dc = re.search(r"DC\s*(?:bias)?\s*[:=]?\s*(-?\d+(?:\.\d+)?)\s*V", text, re.I)
    if not dc and re.search(r"no\s*(?:dc\s*)?bias", text, re.I):
        dc = re.match(r"(0)", "0")
    tc = re.search(r"(-?\d+(?:\.\d+)?)\s*(?:deg\.?\s*C|°\s*C|℃)", text, re.I)
    if not dc:
        dc = re.search(r"(?:^|[_\s-])(?:DC)?(\d+(?:\.\d+)?)\s*V(?=[_\s.-]|$)", file_name, re.I)
    if not tc:
        tc = re.search(r"(?:^|[_\s])(-?\d+(?:\.\d+)?)\s*(?:deg)?C(?=[_\s.-]|$)", file_name, re.I)
    return (float(dc.group(1)) if dc else None), (float(tc.group(1)) if tc else None)


def _quantity_from_title(texts: list, axis: str):
    """Role of a column that only carries the part number, from the title lines or the file name."""
    for t in texts:
        h = t.lower()
        if axis != "f":
            if "rise" in h or "ripple" in h:
                return None
            if any(w in h for w in ("cap", "bias", "temperature char", "dc", "temp")):
                return "C%" if "change" in h or "%" in h else "C"
        for word, role in (("esr", "R"), ("imped", "Z"), ("reactance", "X"), ("induct", "L")):
            if word in h:
                return role
        if re.search(r"capacitance", h):
            return "C"
    return None


def read_curves(path: str):
    """(curves, part number or '', messages) of one CSV file."""
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if "ƒ¶" in text or "ƒÊ" in text:                       # Shift-JIS ohm / micro signs read as cp1252
        text = raw.decode("cp932", errors="replace")
    base = os.path.basename(path)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    data = [ln for ln in lines if re.match(r'\s*"?[-+]?[\d.]', ln)]
    if len(data) < 2:
        raise CurveError(f"{base}: no table of numbers found")
    probe = data[len(data) // 2]
    delim = "\t" if "\t" in probe else ";" if ";" in probe else ","
    dec_comma = delim != "," and "," in probe and "." not in probe
    rows = [[c.strip() for c in r] for r in csv.reader(lines, delimiter=delim)]
    # tables below each other (TDK: one per bias / ripple frequency) are read one by one
    blocks, text_rows, nums = [], [], []
    for row in rows:
        if row and _num(row[0], dec_comma) is not None:
            nums.append(row)
        else:
            if nums:
                blocks.append((text_rows, nums))
                text_rows, nums = [], []
            text_rows.append(row)
    if nums:
        blocks.append((text_rows, nums))
    if not blocks[0][0]:
        raise CurveError(f"{base}: no header line above the numbers (e.g. 'Frequency [Hz], |Z| [ohm], ESR [ohm]')")
    part, curves, msgs, head = "", [], [], None
    for meta, body in blocks:
        if head is None or any(_column(h) in ("f", "v", "t") for h in meta[-1]):
            head, meta = meta[-1], meta[:-1]
        got, part, m = _read_table(base, head, meta, body, dec_comma, part)
        curves += got
        msgs += [x for x in m if x not in msgs]
    if not curves:
        raise CurveError(f"{base}: nothing usable in the columns '{', '.join(h for h in head if h)}'"
                         + ("; " + "; ".join(msgs) if msgs else ""))
    return curves, part, msgs


def _read_table(base, head, meta, body, dec_comma, part):
    """(curves, part number, messages) of one table: header row, the text rows above it, the number rows."""
    roles = [_column(h) for h in head]
    xcols = [j for j, r in enumerate(roles) if r in ("f", "v", "t")]
    if not xcols:
        raise CurveError(f"{base}: no frequency, DC bias or temperature column in the header '{', '.join(head)}'")
    curves, msgs = [], []
    for r in meta:
        for c in r:
            part = part or _part_number(c)
    for h in head:
        part = part or _part_number(h)
    for j, role in enumerate(roles):
        before = [x for x in xcols if x < j]
        if role in ("f", "v", "t") or not before or not head[j]:
            continue
        jx = before[-1]
        if role is None:
            titles = [c for rw in meta for c in rw if c and not _part_number(c)] + [os.path.splitext(base)[0]]
            role = _quantity_from_title(titles, roles[jx]) if _part_number(head[j]) else None
        if role is None:
            msgs.append(f"{base}: column '{head[j]}' is not used")
            continue
        nxt = next((x for x in xcols if x > jx), len(head) + 1)
        own = []
        for r in meta:
            cells = [c for c in r[jx:nxt] if c]
            full = [c for c in r if c]
            own += cells or (full if len(full) == 1 else [])
        dc, tc = _conditions(" ; ".join(own + [head[j]]), os.path.splitext(base)[0])
        fx, _ = _unit(head[jx])
        fy, uy = _unit(head[j])
        if not uy:                                          # a title line may carry it: "Impedance/ohm"
            fy, uy = next((u for u in (_unit(c) for rw in meta for c in rw if _column(c) == role) if u[1]), (fy, uy))
        pts = {}
        for r in body:
            if len(r) > j:
                x, y = _num(r[jx], dec_comma), _num(r[j], dec_comma)
                if x is not None and y is not None:
                    pts[x * fx] = y * fy
        xs = sorted(pts)
        axis = roles[jx]
        kind = {"f": {"R": "R", "Z": "Z", "X": "X", "C": "Cf", "L": "Lf"}, "v": {"C": "Cdc", "C%": "Cdc"},
                "t": {"C": "Ct", "C%": "Ct"}}[axis].get(role)
        if kind is None:
            msgs.append(f"{base}: '{head[j]}' over '{head[jx]}' is not used")
            continue
        if axis == "f":
            xs = [x for x in xs if F_KEEP[0] <= x <= F_KEEP[1]]
            if kind in ("R", "Z", "Cf"):
                xs = [x for x in xs if pts[x] > 0]
        if len(xs) < 2:
            msgs.append(f"{base}: '{head[j]}' has fewer than two usable points")
            continue
        y = [pts[x] for x in xs]
        if role == "C%":
            y = [1 + v / 100 for v in y]                   # only ratios of this curve are used
        elif role == "C" and uy == "" and max(y) > 1e-2:
            raise CurveError(f"{base}: the capacitance column '{head[j]}' has no unit: write e.g. 'Capacitance [uF]'")
        missing = [n for n, v in (("DC bias", dc), ("temperature", tc))
                   if v is None and not (n == "DC bias" and axis == "v") and not (n == "temperature" and axis == "t")]
        if missing:
            msgs.append(f"{base}: {' and '.join(missing)} of '{head[j]}' not stated, taken as "
                        + " / ".join("0 V" if n == "DC bias" else "25 °C" for n in missing)
                        + " (the file name can state it: part_360V_65C.csv)")
        curves.append({"kind": kind, "dc": None if axis == "v" else (dc or 0.0),
                       "tc": None if axis == "t" else (25.0 if tc is None else tc),
                       "x": [float(f"{v:.6g}") for v in xs], "y": [float(f"{v:.6g}") for v in y], "src": base})
    return curves, part, msgs


def curve_text(c: dict) -> str:
    lo, hi = c["x"][0], c["x"][-1]
    if c["kind"] == "Cdc":
        return f"{KIND_TEXT['Cdc']}, {lo:g} to {hi:g} V, at {c['tc']:g} °C"
    if c["kind"] == "Ct":
        return f"{KIND_TEXT['Ct']}, {lo:g} to {hi:g} °C, at {c['dc']:g} V"

    def fr(v):
        return f"{v / 1e6:.3g} MHz" if v >= 1e6 else f"{v / 1e3:.3g} kHz" if v >= 1e3 else f"{v:.3g} Hz"
    return f"{KIND_TEXT[c['kind']]}, {fr(lo)} to {fr(hi)}, at {c['dc']:g} V, {c['tc']:g} °C"


# ---------------------------------------------------------------------------------------- the model

def _ilog(f, xs, ys):
    return float(np.interp(math.log(f), np.log(xs), ys))


def _weights(conds: list, v: float, t: float):
    """Weights of curves measured at conds = [(dc, tc)] for the point (v, t): linear in bias at each
    temperature, then linear in temperature; clamped at the ends."""
    w = [0.0] * len(conds)
    temps = sorted({c[1] for c in conds})

    def two(vals, x):
        if x <= vals[0]:
            return [(vals[0], 1.0)]
        if x >= vals[-1]:
            return [(vals[-1], 1.0)]
        k = next(i for i, a in enumerate(vals) if a >= x)
        q = (x - vals[k - 1]) / (vals[k] - vals[k - 1])
        return [(vals[k - 1], 1 - q), (vals[k], q)]
    for tc, wt in two(temps, t):
        for dc, wv in two(sorted({c[0] for c in conds if c[1] == tc}), v):
            idx = [i for i, c in enumerate(conds) if c == (dc, tc)]
            w[idx[-1]] += wt * wv                          # the same curve twice: the last file wins
    return w


class CapModel:
    """The curves of one part, prepared; `at(v, t)` gives the model at an operating point."""

    def __init__(self, curves: list):
        self.curves = curves
        self._srf = {}
        self.r = [c for c in curves if c["kind"] == "R"]
        self.cdc = [c for c in curves if c["kind"] == "Cdc"]
        self.ct = [c for c in curves if c["kind"] == "Ct"]
        if not self.r:
            raise CurveError("an ESR (resistance) over frequency curve is needed")
        conds = {}
        for c in curves:
            if c["kind"] in ("Z", "X", "Cf", "Lf"):
                conds.setdefault((c["dc"], c["tc"]), {})[c["kind"]] = c
        if not conds:
            raise CurveError("an impedance |Z| over frequency curve is needed next to the ESR")
        self.x = [self._split(cond, k) for cond, k in conds.items()]

    def _split(self, cond, k):
        """C(f) and ESL(f) of the reactance measured at one condition."""
        if "Z" in k:
            f = np.array(k["Z"]["x"])
            rc = min(self.r, key=lambda c: (abs(c["dc"] - cond[0]), abs(c["tc"] - cond[1])))
            r = np.exp(np.interp(np.log(f), np.log(rc["x"]), np.log(rc["y"])))
            mag, signed = np.sqrt(np.maximum(0.0, np.array(k["Z"]["y"]) ** 2 - r * r)), False
        elif "X" in k:
            f, mag = np.array(k["X"]["x"]), np.array(k["X"]["y"])
            signed = bool((mag < 0).any())
        else:
            p = {}
            if "Lf" in k:
                p.update({a: 2 * math.pi * a * b for a, b in zip(k["Lf"]["x"], k["Lf"]["y"]) if b > 0})
            if "Cf" in k:
                p.update({a: -1 / (2 * math.pi * a * b) for a, b in zip(k["Cf"]["x"], k["Cf"]["y"])})
            f = np.array(sorted(p))
            mag, signed = np.array([p[a] for a in f]), True
        w = 2 * math.pi * f
        c_lo = 1 / (w[0] * max(abs(mag[0]), 1e-30))        # C at the lowest frequency
        # self-resonance: the first local dip of |X| far below 1/(w C) (a later one is a parallel resonance)
        a = np.abs(mag)
        srf_i = next((i for i in range(1, len(f) - 1) if a[i] * w[i] * c_lo < 0.3
                      and a[i] <= a[max(0, i - 2):i + 3].min()), None)
        x = mag.copy() if signed else np.where(np.arange(len(f)) < (len(f) if srf_i is None else srf_i), -a, a)
        if srf_i is None:
            ca = -1 / (w * np.where(x < 0, x, -1e-30))
            return dict(cond=cond, f=f, C=ca, L=np.zeros(len(f)), srf=None, f_l=None)
        f0 = float(f[srf_i])
        lo = (f <= f0 / 5) & (x < 0)
        if lo.sum() < 1:
            raise CurveError(f"the impedance curve at {cond[0]:g} V, {cond[1]:g} °C starts too close to its "
                             f"self-resonance ({f0 / 1e6:.3g} MHz): it must start a factor 5 below it")
        ca = -1 / (w[lo] * x[lo]) * (1 - (f[lo] / f0) ** 2)     # ESL taken out
        lf = np.log10(f[lo])
        if lo.sum() >= 3 and np.ptp(lf) > 0.5:
            b, a0 = np.polyfit(lf, ca, 1)
        else:
            b, a0 = 0.0, float(np.mean(ca))
        c_fit = a0 + b * np.log10(np.minimum(f, f0))
        if not signed and 0 < srf_i:                       # which side of the resonance is the lowest point on
            ls = [(s * a[srf_i] + 1 / (w[srf_i] * c_fit[srf_i])) / w[srf_i] for s in (-1, 1)]
            near = [(x[i] + 1 / (w[i] * c_fit[i])) / w[i] for i in (srf_i - 1, srf_i + 1)]
            x[srf_i] = a[srf_i] * (-1 if abs(ls[0] - np.mean(near)) < abs(ls[1] - np.mean(near)) else 1)
        L = (x + 1 / (w * c_fit)) / w
        f_l = f0 * math.sqrt(ESL_MIN_SHARE)
        low = f < f_l
        C = c_fit.copy()
        if low.any():
            first = np.flatnonzero(~low)[:5]
            L[low] = float(np.median(L[first]))
            C[low] = 1 / (w[low] * (w[low] * L[low] - x[low]))
        return dict(cond=cond, f=f, C=C, L=L, srf=f0, f_l=f_l)

    # ---- capacitance over bias / temperature
    def _cdc(self, v, t):
        if not self.cdc:
            return 1.0
        c = min(self.cdc, key=lambda c: abs(c["tc"] - t))
        return float(np.interp(abs(v), c["x"], c["y"]))

    def _ct_ratio(self, v, t, t0):
        """C(t) / C(t0) at bias v from the C over temperature curves, or None when they do not tell: a curve
        measured at 0 V says nothing about a part under strong bias. Between two bias voltages the ratio is
        interpolated; above the highest one that curve is used (the dependence only gets flatter)."""
        if not self.ct:
            return None
        ct = sorted(self.ct, key=lambda c: c["dc"])

        def ratio(c):
            return float(np.interp(t, c["x"], c["y"]) / np.interp(t0, c["x"], c["y"]))

        def near(c):
            if self.cdc:
                return abs(self._cdc(v, t0) / self._cdc(c["dc"], t0) - 1) <= 0.1
            return abs(c["dc"] - v) <= 10
        if v <= ct[0]["dc"]:
            return ratio(ct[0]) if near(ct[0]) else None
        if v >= ct[-1]["dc"]:
            return ratio(ct[-1]) if ct[-1]["dc"] > 0 or near(ct[-1]) else None
        k = next(i for i, c in enumerate(ct) if c["dc"] >= v)
        q = (v - ct[k - 1]["dc"]) / (ct[k]["dc"] - ct[k - 1]["dc"])
        return (1 - q) * ratio(ct[k - 1]) + q * ratio(ct[k])

    def c_factor(self, cond, v, t):
        """C at (v, t) over C at the condition of a measured curve: to the temperature of the bias curve at the
        measured bias, along the bias curve, then to t at the new bias."""
        t0 = min(self.cdc, key=lambda c: abs(c["tc"] - t))["tc"] if self.cdc else cond[1]
        return (self._cdc(v, t) / self._cdc(cond[0], t) * (self._ct_ratio(v, t, t0) or 1.0)
                / (self._ct_ratio(cond[0], cond[1], t0) or 1.0))

    def point(self, f: float, v: float, t: float) -> dict:
        """ESR, C, ESL, reactance at frequency f, bias v, temperature t."""
        v, f = abs(v), max(float(f), 1e-3)
        r = 0.0
        for c, wt in zip(self.r, _weights([(c["dc"], c["tc"]) for c in self.r], v, t)):
            if wt:
                y = math.exp(_ilog(f, c["x"], np.log(c["y"])))
                r += wt * (y * c["x"][0] / f if f < c["x"][0] else y)     # below the data: constant loss tangent
        C = L = 0.0
        for g, wt in zip(self.x, _weights([g["cond"] for g in self.x], v, t)):
            if wt:
                C += wt * _ilog(f, g["f"], g["C"]) * self.c_factor(g["cond"], v, t)
                L += wt * _ilog(f, g["f"], g["L"])
        w = 2 * math.pi * f
        return dict(f=f, R=r, C=C, L=L, X=w * L - 1 / (w * C))

    def srf(self, v, t):
        """Self-resonance at the operating point (Hz), None if the curves do not reach it."""
        if (v, t) not in self._srf:
            self._srf[(v, t)] = self._find_srf(v, t)
        return self._srf[(v, t)]

    def _find_srf(self, v, t):
        f = np.geomspace(min(g["f"][0] for g in self.x), max(g["f"][-1] for g in self.x), 600)
        x = [self.point(a, v, t)["X"] for a in f]
        i = next((i for i in range(1, len(f)) if x[i - 1] < 0 <= x[i]), None)
        if i is None:
            return None
        return float(f[i - 1] + (f[i] - f[i - 1]) * -x[i - 1] / (x[i] - x[i - 1]))

    def f_range(self):
        return max(min(c["x"][0] for c in self.r), min(g["f"][0] for g in self.x)), \
            min(max(c["x"][-1] for c in self.r), max(g["f"][-1] for g in self.x))

    def notes(self, v: float, t: float, freqs=()) -> list:
        """What the user must know about the data behind this operating point."""
        v, out = abs(v), []
        for name, conds in (("ESR", [(c["dc"], c["tc"]) for c in self.r]), ("|Z|", [g["cond"] for g in self.x])):
            vs, ts = sorted({c[0] for c in conds}), sorted({c[1] for c in conds})
            miss = []
            if not vs[0] - 5 <= v <= vs[-1] + 5:
                miss.append(f"bias {v:g} V (data: {', '.join(f'{a:g}' for a in vs)} V)")
            if not ts[0] - 5 <= t <= ts[-1] + 5:
                miss.append(f"temperature {t:g} °C (data: {', '.join(f'{a:g}' for a in ts)} °C)")
            if miss:
                out.append(f"No {name} curve at {' and '.join(miss)}: the nearest curve is used"
                           + (", with C moved by the C curves where they apply." if name == "|Z|" else "."))
        vs = [g["cond"][0] for g in self.x]
        if not min(vs) - 5 <= v <= max(vs) + 5 and not self.cdc:
            out.append("No C over DC bias curve: the drop of C with bias is NOT included.")
        ts = [g["cond"][1] for g in self.x]
        if not min(ts) - 5 <= t <= max(ts) + 5:
            dcs = sorted(c["dc"] for c in self.ct)
            if not dcs:
                out.append("No C over temperature curve: the change of C with temperature is NOT included.")
            elif self._ct_ratio(v, t, 25.0) is None:
                out.append(f"The C over temperature curve was measured at {dcs[0]:g} V and is not applied at "
                           f"{v:g} V: the bias suppresses the temperature dependence of the ceramic. Add ESR and |Z| "
                           f"files exported at the working temperature and bias instead.")
            elif v > dcs[-1] + 5 and dcs[-1] > 0:
                out.append(f"The C over temperature curve at {dcs[-1]:g} V (the highest bias measured) is used at {v:g} V.")
        if all(g["srf"] is None for g in self.x):
            out.append("The |Z| curve does not reach the self-resonance: ESL cannot be found and is taken as 0.")
        lo, hi = self.f_range()
        if freqs and max(freqs) > hi * 1.001:
            out.append(f"Data end at {hi / 1e6:.4g} MHz: ESR and ESL are held constant above.")
        if freqs and min(freqs) < lo * 0.999:
            out.append(f"Data start at {lo:.4g} Hz: C and the loss tangent are held constant below.")
        return out


_CACHE: dict = {}
_BY_DATA: dict = {}


def prepared(spec: dict) -> CapModel:
    """CapModel of a spec, cached on the identity of its curve list."""
    cur = spec.get("curves")
    if not cur:
        raise CurveError("no CSV curves loaded")
    hit = _CACHE.get(id(cur))
    if hit and hit[0] is cur:
        return hit[1]
    if len(_CACHE) > 200:
        _CACHE.clear()
        _BY_DATA.clear()
    key = hash(tuple((c["kind"], c["dc"], c["tc"], tuple(c["x"]), tuple(c["y"])) for c in cur))
    if key not in _BY_DATA:                                # a loaded project holds one copy per part
        _BY_DATA[key] = CapModel(cur)
    _CACHE[id(cur)] = (cur, _BY_DATA[key])
    return _BY_DATA[key]


def point(spec: dict, f: float) -> dict:
    return prepared(spec).point(f, float(spec.get("dc_bias", 0.0)), float(spec.get("temp_c", 25.0)))


def describe(spec: dict) -> str:
    p = point(spec, 1e5)
    m = prepared(spec)
    f0 = m.srf(spec.get("dc_bias", 0.0), spec.get("temp_c", 25.0))
    esl = f", ESL {point(spec, f0)['L'] * 1e9:.3g} nH" if f0 else ""
    t = "copper temperature" if spec.get("temp_auto") and not spec.get("temp_set") else f"{spec.get('temp_c', 25.0):g} °C"
    return (f"{spec.get('part') or 'CSV curves'} at {spec.get('dc_bias', 0.0):g} V, {t}: C {p['C'] * 1e9:.4g} nF, "
            f"ESR {p['R'] * 1e3:.3g} mOhm at 100 kHz{esl}")


def model_tables(components: list, freqs: list) -> list:
    """For the reports: [{names, part, dc_bias, temp_c, srf, files, notes, rows: [[f, ESR, C, ESL, X, |Z|]]}], one
    entry per different curve model among the components of a case. Parts of the same model at different
    temperatures (electro-thermal: each at its own) give two entries, the coolest and the hottest, with every
    part's temperature in the notes."""
    out = []
    fs = [f for f in freqs if f > 10]
    groups = []                                     # [(model, [(name, temp)])] per curves + bias
    for c in components:
        m = c["model"]
        if m.get("type") != "curves":
            continue
        g = next((g for g in groups if g[0].get("dc_bias") == m.get("dc_bias") and g[0]["curves"] == m["curves"]), None)
        if g is None:
            g = (m, [])
            groups.append(g)
        g[1].append((c["name"], float(m.get("temp_c", 25.0))))
    for m, members in groups:
        v = float(m.get("dc_bias", 0.0))
        cm = prepared(m)
        srcs = []
        for k in m["curves"]:
            s_ = f"{k['src']}: {curve_text(k)}"
            if s_ not in srcs:
                srcs.append(s_)
        temps = sorted({t for _, t in members})
        if len(temps) == 1:
            picks = [(temps[0], [n for n, _ in members], [])]
        else:
            lo = min(members, key=lambda x: x[1])
            hi = max(members, key=lambda x: x[1])
            each = ", ".join(f"{n} {t:.1f}" for n, t in members)
            note = (f"Each part at its own temperature (electro-thermal), {lo[1]:.1f} .. {hi[1]:.1f} degC; shown: "
                    f"the coolest ({lo[0]}) and the hottest ({hi[0]}). Per part (degC): {each}.")
            picks = [(lo[1], [lo[0]], [note]), (hi[1], [hi[0]], [])]
        for t, names, extra in picks:
            rows = []
            for f in fs:
                p_ = cm.point(f, v, t)
                rows.append([f, p_["R"], p_["C"], p_["L"], p_["X"], math.hypot(p_["R"], p_["X"])])
            out.append(dict(names=names, part=m.get("part", ""), dc_bias=v, temp_c=t, srf=cm.srf(v, t),
                            esl_from=min((g["f_l"] for g in cm.x if g["f_l"]), default=None),
                            files=srcs, notes=extra + cm.notes(v, t, fs), rows=rows))
    return out


def loss_weighted_bias(t, v, i=None) -> dict:
    """The DC bias to use for a part whose voltage v(t) changes over the record (e.g. half the line voltage
    plus ripple): |v| weighted by the part's instantaneous loss i(t)^2 (ESR x i^2), so the bias is the one at
    which the part dissipates; without i, the time mean of |v|. Also the range of |v| over the record."""
    t = np.asarray(t, float)
    v = np.abs(np.asarray(v, float))
    dt = np.gradient(t)
    w = dt * (np.asarray(i, float) ** 2 if i is not None else 1.0)
    if not np.any(w > 0):
        w = dt
    return dict(v_eff=float((v * w).sum() / w.sum()), v_mean=float((v * dt).sum() / dt.sum()),
                v_min=float(v.min()), v_max=float(v.max()), weighted=i is not None)
