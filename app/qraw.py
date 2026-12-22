"""QSpice waveform files (.qraw) read directly, for the operating point's current waveforms.

    read_qraw(path)            -> Waveforms with every current of the file (A), time in s
    current_directions(path)   -> {"I(C29)": "UHB -> O", ...} from the netlist beside the .qraw (.net / .cir)

The file: a text header (ASCII, or UTF-16 in some versions) with Variables, No. Points, Flags and the
.alias lines, then "Binary:" and the data, one record per time point (time, then every variable) as
doubles -- floats in some files: the size of the data decides -- or variable after variable with the
"fastaccess" flag. Currents that QSpice computes from other traces are given as aliases, e.g. a resistor
    .alias I(RS1) (1000mho*V(m,c1))
these are evaluated here (a conductance times a node voltage or a voltage difference), so the current of a
series sense resistor is available although the file holds only the node voltages. Stepped runs: the first
step only. AC (complex) files are refused: the operating point needs a time record.
"""
from __future__ import annotations

import os
import re

import numpy as np

from .waveforms import WaveformError, Waveforms

_SI = {"f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "m": 1e-3, "k": 1e3, "meg": 1e6, "g": 1e9, "t": 1e12}


def _num(text: str) -> float:
    m = re.fullmatch(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)(meg|[fpnuµmkgt])?\s*", text, re.I)
    if not m:
        raise ValueError(text)
    return float(m.group(1)) * _SI.get((m.group(2) or "").lower(), 1.0)


def _header(raw: bytes):
    """(header text, offset of the data, encoding)."""
    for enc, mark in (("utf-16-le", "Binary:".encode("utf-16-le")), ("latin-1", b"Binary:")):
        i = raw.find(mark)
        if i >= 0:
            j = i + len(mark)
            step = 2 if enc.startswith("utf-16") else 1
            while raw[j:j + step] in ("\r".encode(enc), "\n".encode(enc)):
                j += step
            return raw[:i].decode(enc, "replace"), j, enc
    if raw.find(b"Values:") >= 0 or raw.find("Values:".encode("utf-16-le")) >= 0:
        raise WaveformError("this .qraw is written as text (Values:); save it as binary or export a CSV")
    raise WaveformError("not a QSpice / SPICE raw file (no 'Binary:' section)")


def read_qraw(path: str, max_bytes: int = 8 << 30, voltages: bool = False) -> Waveforms:
    if os.path.getsize(path) > max_bytes:
        raise WaveformError(f"{path} is larger than {max_bytes >> 30} GB")
    with open(path, "rb") as fh:
        raw = fh.read()
    head, off, _enc = _header(raw)
    lines = head.replace("\r", "").split("\n")

    def field(name):
        for ln in lines:
            if ln.lower().startswith(name.lower()):
                return ln.split(":", 1)[1].strip()
        return ""
    flags = set(field("Flags").lower().split())
    if "complex" in flags:
        raise WaveformError("this .qraw holds an AC (complex) analysis: the operating point needs a transient record")
    nv = int(field("No. Variables"))
    npt = int(field("No. Points").split()[0])
    names = []
    k = next(i for i, ln in enumerate(lines) if ln.strip().lower().startswith("variables:")) + 1
    while len(names) < nv and k < len(lines):
        parts = lines[k].strip().split()
        if len(parts) >= 2 and parts[0].isdigit():
            names.append(parts[1])
        k += 1
    if len(names) != nv:
        raise WaveformError(f"{path}: {nv} variables declared, {len(names)} found in the header")
    payload = memoryview(raw)[off:]
    per = len(payload) / max(npt, 1)
    size = 8 if per >= 8 * nv - 1e-9 else 4
    if "fastaccess" in flags:
        t = np.frombuffer(payload, "<f8", npt)
        cols, pos = [], npt * 8
        for _ in range(nv - 1):
            cols.append(np.frombuffer(payload, f"<f{size}", npt, pos).astype(float))
            pos += npt * size
        data = np.column_stack([t] + cols) if cols else t[:, None]
    else:
        rec = np.dtype([("t", "<f8"), ("v", f"<f{size}", (nv - 1,))])
        if len(payload) < npt * rec.itemsize:
            raise WaveformError(f"{path}: the data is shorter than the header says ({npt} points)")
        r = np.frombuffer(payload, rec, npt)
        data = np.column_stack([r["t"].astype(float), r["v"].astype(float)])
    t = np.abs(data[:, 0])                                # some writers flag points with a negative time
    # stepped: keep the first step (time starts again)
    back = np.where(np.diff(t) < 0)[0]
    if len(back):
        data, t = data[:back[0] + 1], t[:back[0] + 1]
    volt = {"V(0)": np.zeros(len(t))}
    cols = {}
    for i, nm in enumerate(names[1:], start=1):
        if nm.upper().startswith("V("):
            volt[nm.upper()] = data[:, i]
        if nm.upper().startswith("I("):
            cols[nm] = data[:, i]
    # aliases: I(X) (g mho * V(a[,b]))
    for ln in lines:
        m = re.match(r"\s*\.alias\s+(I\([^)]+\))\s+\((.+)\)\s*$", ln, re.I)
        if not m or m.group(1) in cols:
            continue
        g = re.fullmatch(r"\s*\(?\s*([-+0-9.eE]+(?:meg|[fpnuµmkgt])?)mho\s*\*\s*V\(([^,)]+)(?:,([^)]+))?\)\s*\)?\s*",
                         m.group(2), re.I)
        if not g:
            continue
        try:
            gm = _num(g.group(1))
        except ValueError:
            continue
        a = volt.get(f"V({g.group(2).strip().upper()})")
        b = volt.get(f"V({g.group(3).strip().upper()})") if g.group(3) else volt["V(0)"]
        if a is not None and b is not None:
            cols[m.group(1)] = gm * (a - b)
    if voltages:
        cols.update({k: v for k, v in volt.items() if k != "V(0)"})
    if not cols:
        raise WaveformError(f"{path}: no currents in the file (save the currents, e.g. .save I(*), or add sense "
                            f"resistors)")
    return Waveforms(t=t, columns=cols, source=path)


def current_directions(qraw_path: str) -> dict:
    """{"I(C29)": "UHB -> O"} for two-terminal elements of the netlist beside the .qraw: QSpice's I(X) is the
    current entering X at its first node and leaving at its second. Empty when no netlist is found."""
    base = os.path.splitext(qraw_path)[0]
    for ext in (".net", ".cir", ".sp", ".spi"):
        if os.path.exists(base + ext):
            path = base + ext
            break
    else:
        return {}
    out = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            p = ln.split()
            if len(p) >= 3 and p[0][0].upper() in "RCLVIBDE" and not ln.lstrip().startswith(("*", ".")):
                out[f"I({p[0]})".upper()] = f"{p[1]} -> {p[2]}"
    return out
