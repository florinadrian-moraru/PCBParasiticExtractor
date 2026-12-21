"""Two-terminal components (capacitors, resistors, ...) placed on the board for an operating-point field
solve: their impedance Z(f) and the partial inductance of the voxel block that stands in for them.

A component is solved as a block of voxels between its two pads on a component layer just above the top
copper (or below the bottom copper), with an anisotropic complex resistivity: along the component axis
rho = Z(f) * A / l, across it copper-like. The solder over the pads is two voxels high and the block sits
on the upper voxel, with air below it, so it touches only the solder at its two ends.

Impedance models (`spec` dicts, JSON-friendly):
  {"type": "rlc", "R": ohm, "L": henry, "C": farad}   series R-L-C; C = 0 means no capacitor (R-L only)
  {"type": "spice", "path": ".../part.lib"}           R/L/C-only subcircuit, impedance between its first two
                                                       pins (Murata, TDK, KEMET, ... capacitor libraries)
  {"type": "curves", "curves": [...], "dc_bias": V, "temp_c": degC, ...}
                                                       measured ESR(f) and |Z|(f) from CSV files, with C over DC
                                                       bias / temperature (see app.cap_curves)
  {"type": "short"}                                    an ideal link: SHORT_R_OHM, no inductance (the block's own
                                                       partial inductance is always subtracted). Closes a current
                                                       loop where a part is not modelled, e.g. across the two pins
                                                       of a transformer winding to give the current its return path.
The block itself has a geometric partial inductance that PEEC adds to Z; `block_inductance` estimates it
so it can be subtracted (the data-sheet ESL already contains the part's own current path).
"""
from __future__ import annotations

import math
import os
from typing import Optional

import numpy as np

MU0 = 4e-7 * math.pi


SHORT_R_OHM = 1e-6        # an ideal link still needs a resistance: 1 uOhm, ~1/1000 of a typical power trace


class ComponentError(Exception):
    pass


def _parse_value(tok: str) -> float:
    t = tok.strip().lower()
    mult = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "n": 1e-9, "p": 1e-12,
            "f": 1e-15}
    for suf in ("meg", "t", "g", "k", "m", "u", "µ", "n", "p", "f"):
        i = t.find(suf)
        if i > 0:
            try:
                return float(t[:i]) * mult[suf]
            except ValueError:
                continue
    return float(t.rstrip("fhΩohm") or t)


_SPICE_CACHE: dict = {}


def load_spice(path: str) -> tuple[list, str, str]:
    """(elements [(kind, n1, n2, value)], pin1, pin2) of the first .SUBCKT in a SPICE file."""
    key = (os.path.abspath(path), os.path.getmtime(path))
    if key in _SPICE_CACHE:
        return _SPICE_CACHE[key]
    elems, pins = [], None
    with open(path, encoding="utf8", errors="replace") as fh:
        for raw in fh:
            t = raw.split()
            if not t or t[0].startswith("*"):
                continue
            if t[0].upper() == ".SUBCKT":
                if pins is None:
                    pins = t[2:4]
                continue
            if t[0].upper().startswith(".ENDS"):
                if pins is not None:
                    break
                continue
            if t[0][0].upper() in "RLC" and len(t) >= 4:
                elems.append((t[0][0].upper(), t[1], t[2], _parse_value(t[3])))
            elif t[0][0] not in ".+":
                raise ComponentError(f"{os.path.basename(path)}: element '{t[0]}' is not R, L or C; only "
                                     f"passive R/L/C subcircuits can be used as a component model")
    if pins is None or not elems:
        raise ComponentError(f"{os.path.basename(path)}: no .SUBCKT with R/L/C elements found")
    _SPICE_CACHE[key] = (elems, pins[0], pins[1])
    return _SPICE_CACHE[key]


def _spice_impedance(elems, p1: str, p2: str, f: float) -> complex:
    nodes = sorted({n for e in elems for n in e[1:3]} - {p2})
    ix = {n: i for i, n in enumerate(nodes)}
    w = 2 * math.pi * f
    Y = np.zeros((len(nodes), len(nodes)), complex)
    for k, a, b, v in elems:
        if k == "R":
            y = 1.0 / v
        elif k == "C":
            y = 1j * w * v
        else:
            y = 1.0 / (1j * w * v) if w > 0 else 1e12
        for n1, n2 in ((a, b), (b, a)):
            if n1 in ix:
                Y[ix[n1], ix[n1]] += y
                if n2 in ix:
                    Y[ix[n1], ix[n2]] -= y
    Y += np.eye(len(nodes)) * 1e-15                     # a floating node (DC through a C) stays solvable
    rhs = np.zeros(len(nodes), complex)
    rhs[ix[p1]] = 1.0
    return complex(np.linalg.solve(Y, rhs)[ix[p1]])


def part_freq(h: dict) -> float:
    """Frequency at which the parts are evaluated for one harmonic entry: its own, except for the 'DC' of a
    whole-record analysis, which is the parts' slow (line-frequency) current: 'f_parts'."""
    return float(h.get("f_parts") or h["f"])


def impedance(spec: dict, f: float) -> complex:
    """Z(f) of a component model spec."""
    kind = spec.get("type", "rlc")
    w = 2 * math.pi * f
    if kind == "rlc":
        z = complex(float(spec.get("R", 0.0)), w * float(spec.get("L", 0.0)))
        c = float(spec.get("C", 0.0))
        if c > 0:
            z += 1.0 / (1j * w * c) if w > 0 else 1e12
        return z
    if kind == "spice":
        elems, p1, p2 = load_spice(spec["path"])
        return _spice_impedance(elems, p1, p2, f)
    if kind == "curves":
        from . import cap_curves
        try:
            p = cap_curves.point(spec, f)
        except cap_curves.CurveError as exc:
            raise ComponentError(str(exc)) from exc
        return complex(p["R"], p["X"])
    if kind == "short":
        return complex(float(spec.get("R", SHORT_R_OHM)), 0.0)
    raise ComponentError(f"unknown component model type '{kind}'")


def describe(spec: dict) -> str:
    if spec.get("type") == "short":
        return "short (ideal link)"
    if spec.get("type") == "curves":
        from . import cap_curves
        try:
            return cap_curves.describe(spec)
        except cap_curves.CurveError as exc:
            return f"CSV curves: {exc}"
    if spec.get("type", "rlc") == "spice":
        return os.path.basename(spec.get("path", "?"))
    parts = []
    if spec.get("C"):
        parts.append(f"C {spec['C'] * 1e9:g} nF")
    if spec.get("R"):
        parts.append(f"ESR {spec['R'] * 1e3:g} mOhm")
    if spec.get("L"):
        parts.append(f"ESL {spec['L'] * 1e9:g} nH")
    return ", ".join(parts) or "0 ohm"


def _filament_mutual(l: float, d: float) -> float:
    """Mutual partial inductance of two parallel filaments of equal length l, side by side at distance d."""
    if d <= 0:
        raise ValueError
    a = l / d
    return MU0 * l / (2 * math.pi) * (math.log(a + math.sqrt(1 + a * a)) - math.sqrt(1 + 1 / (a * a)) + 1 / a)


def block_inductance(length: float, width: float, thickness: float, n: int = 60) -> float:
    """Partial self-inductance (H) of a rectangular bar carrying a uniform current along `length`
    (all in metres): the cross-section is cut into n strips across the width; each strip's self term
    uses its geometric mean distance 0.2235 (w_strip + t), the others the exact filament mutual."""
    ws = width / n
    gmd = 0.2235 * (ws + thickness)
    m_self = _filament_mutual(length, gmd)
    tot = n * m_self
    for k in range(1, n):
        tot += 2 * (n - k) * _filament_mutual(length, k * ws)
    return tot / (n * n)


RHO_TRANSVERSE = 1.0 / 5.8e7   # ohm*m across the block: copper-like, so every slice is an equipotential


def block_rho(z: complex, axis: int, k_geom: float, l_block: float, f: float) -> dict:
    """PyPEEC anisotropic material value of a component block at frequency f: along `axis` (0 = x,
    1 = y) rho = (Z - j w L_block) * A / l with k_geom = A / l (m); across it copper-like.

    Why copper-like across: the block sits one voxel above the board with air below (it touches only the
    solder at its two ends), so nothing can leak through it sideways; making it conductive across lets
    the current spread over the full width like the part's metal end terminations. A first version used
    1e3 ohm*m across (the PCB-FEM project's choice for a block lying ON the copper): then only the part
    of the end slice touching the solder conducted, and on C-par mirrored pads gave the capacitors up to
    7 % different impedance at 125 kHz."""
    zc = z - 1j * 2 * math.pi * f * l_block
    re = [RHO_TRANSVERSE] * 3
    im = [0.0] * 3
    re[axis], im[axis] = zc.real * k_geom, zc.imag * k_geom
    return {"rho_re": re, "rho_im": im}
