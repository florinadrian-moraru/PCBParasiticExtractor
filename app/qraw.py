"""Simulator waveform files read directly, for the operating point's current waveforms: QSpice (.qraw),
LTspice (.raw) and ngspice (.raw), all of them the SPICE "raw file" format.

    read_qraw(path)            -> Waveforms with every current of the file (A), time in s (any of the three)
    read_raw(path)             the same
    current_directions(path)   -> {"I(C29)": "UHB -> O", ...} from the netlist beside the file (.net / .cir ...)

The file: a text header (ASCII / UTF-8, or UTF-16 as LTspice writes it) with Plotname, Flags, No. Variables,
No. Points and the variables, then "Binary:" and the data -- one record per time point (time as a double, then
every variable as a double, or as a float in LTspice files), or variable after variable with the "fastaccess"
flag -- or "Values:" and the same as text. A file can hold several plots one after the other (ngspice -b -r
with .op and .tran): the transient one is read. Stepped runs: the first step only. AC (complex) plots are
refused: the operating point needs a time record.

Names: QSpice and LTspice give I(R1), I(L1), V(n001) as in the netlist. ngspice gives i(l1), i(v1) (older
versions v1#branch) and, with .options savecurrents or .save @r1[i], i(@r1[i]) / @r1[i]: these become I(R1),
I(L1), V(A) (ngspice keeps no case). LTspice's subcircuit pin currents Ix(u1:a) are kept as they are.
Currents that QSpice computes from other traces are given as aliases, e.g. a resistor
    .alias I(RS1) (1000mho*V(m,c1))
these are evaluated here (a conductance times a node voltage or a voltage difference), so the current of a
series sense resistor is available although the file holds only the node voltages.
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


def _enc_of(raw: bytes) -> str:
    """LTspice writes the header in UTF-16 (every second byte 0 in 'Title:'); the others in ASCII / UTF-8."""
    return "utf-16-le" if len(raw) > 3 and raw[1] == 0 and raw[3] == 0 else "latin-1"


def _skip_eol(raw: bytes, j: int, enc: str) -> int:
    """After 'Binary:' exactly one line end (more could be data bytes 0x0a / 0x0d)."""
    for e in ("\r\n", "\n"):
        b = e.encode(enc)
        if raw[j:j + len(b)] == b:
            return j + len(b)
    return j


def _plots(raw: bytes) -> list:
    """Every plot of the file: [{head (lines), flags, names, types, nv, npt, data (2-D array) or None, binary}]."""
    enc = _enc_of(raw)
    m_bin, m_val, m_title = ("Binary:".encode(enc), "Values:".encode(enc), "Title:".encode(enc))
    out, pos = [], 0
    while pos < len(raw):
        ib, iv = raw.find(m_bin, pos), raw.find(m_val, pos)
        cands = [i for i in (ib, iv) if i >= 0]
        if not cands:
            break
        i = min(cands)
        binary = i == ib
        head = raw[pos:i].decode(enc, "replace").replace("\r", "").split("\n")

        def field(name, lines=head):
            for ln in lines:
                if ln.strip().lower().startswith(name.lower()):
                    return ln.split(":", 1)[1].strip()
            return ""
        try:
            nv = int(field("No. Variables"))
            npt = int(field("No. Points").split()[0])
        except (ValueError, IndexError):
            raise WaveformError("not a QSpice / LTspice / ngspice raw file (no 'No. Variables' / 'No. Points')")
        flags = set(field("Flags").lower().split())
        names, types = [], []
        k = next((n for n, ln in enumerate(head) if ln.strip().lower().startswith("variables:")), None)
        if k is None:
            raise WaveformError("raw file without a 'Variables:' list")
        rest = head[k].split(":", 1)[1].split()               # some writers put the first variable on that line
        lines = ([" ".join(rest)] if rest else []) + head[k + 1:]
        for ln in lines:
            parts = ln.strip().split()
            if len(names) < nv and len(parts) >= 2 and parts[0].isdigit():
                names.append(parts[1])
                types.append(parts[2] if len(parts) > 2 else "")
        if len(names) != nv:
            raise WaveformError(f"{nv} variables declared, {len(names)} found in the header")
        j = _skip_eol(raw, i + len(m_bin if binary else m_val), enc)
        complex_ = "complex" in flags
        plot = {"head": head, "flags": flags, "names": names, "types": types, "nv": nv, "npt": npt,
                "plotname": field("Plotname"), "command": field("Command"), "offset": field("Offset"),
                "binary": binary, "data": None, "complex": complex_}
        if binary:
            if "fastaccess" in flags:
                sizes = [8, 4]
                ends = {s: j + npt * (8 + (nv - 1) * s) for s in sizes}
            elif complex_:
                sizes = [16]
                ends = {16: j + npt * nv * 16}
            else:
                sizes = [8, 4]
                ends = {s: j + npt * (8 + (nv - 1) * s) for s in sizes}

            def fits(e):
                if e > len(raw):
                    return False
                tail = raw[e:e + 64].lstrip(b"\r\n\x00 ")
                return e == len(raw) or not raw[e:].strip(b"\r\n\x00 ") or tail.startswith(m_title) or \
                    tail.startswith(b"Title:")
            size = next((s for s in sizes if fits(ends[s])), None)
            if size is None:                                  # a single plot whose end is not where expected
                per = (len(raw) - j) / max(npt, 1)
                size = 8 if per >= 8 * nv - 1e-9 else 4
                if complex_:
                    size = 16
                end = min(len(raw), ends.get(size, len(raw)))
            else:
                end = ends[size]
            payload = memoryview(raw)[j:end]
            if not complex_:
                if "fastaccess" in flags:
                    t = np.frombuffer(payload, "<f8", npt)
                    cols, p0 = [], npt * 8
                    for _ in range(nv - 1):
                        cols.append(np.frombuffer(payload, f"<f{size}", npt, p0).astype(float))
                        p0 += npt * size
                    plot["data"] = np.column_stack([t] + cols) if cols else t[:, None]
                else:
                    rec = np.dtype([("t", "<f8"), ("v", f"<f{size}", (nv - 1,))])
                    if len(payload) < npt * rec.itemsize:
                        raise WaveformError(f"the data is shorter than the header says ({npt} points)")
                    r = np.frombuffer(payload, rec, npt)
                    plot["data"] = np.column_stack([r["t"].astype(float), r["v"].reshape(npt, nv - 1).astype(float)])
            pos = end
        else:
            nxt = raw.find(m_title, j)
            end = nxt if nxt >= 0 else len(raw)
            if not complex_:
                toks = raw[j:end].decode(enc, "replace").split()
                vals, q = [], 0
                try:
                    for _ in range(npt):
                        q += 1                                    # the point's index
                        vals.append([float(x) for x in toks[q:q + nv]])
                        q += nv
                except ValueError as exc:
                    raise WaveformError(f"cannot read the text values: {exc}")
                if len(vals) != npt or any(len(v) != nv for v in vals):
                    raise WaveformError(f"the text data is shorter than the header says ({npt} points)")
                plot["data"] = np.array(vals, float)
            pos = end
        out.append(plot)
        nxt = raw.find(m_title, pos)
        if nxt < 0:
            break
        pos = nxt
    if not out:
        raise WaveformError("not a QSpice / LTspice / ngspice raw file (no 'Binary:' or 'Values:' section)")
    return out


def _canon(name: str, ngspice: bool) -> str:
    """I(R1) / V(N) from the simulators' names; '' for what is neither (time, L1:flux ...)."""
    n = name.strip()
    m = re.fullmatch(r"i\(@([^\[\])]+)\[i\]\)|@([^\[\]]+)\[i\]", n, re.I)
    if m:
        return f"I({(m.group(1) or m.group(2)).upper()})"
    m = re.fullmatch(r"([^#\s()]+)#branch", n, re.I)
    if m:
        return f"I({m.group(1).upper()})"
    m = re.fullmatch(r"([iv])\((.+)\)", n, re.I)
    if m:
        inner = m.group(2).upper() if ngspice else m.group(2)
        return f"{m.group(1).upper()}({inner})"
    if re.fullmatch(r"ix\(.+\)", n, re.I):                     # LTspice subcircuit pin current
        return n
    return ""


def read_raw(path: str, max_bytes: int = 8 << 30, voltages: bool = False) -> Waveforms:
    return read_qraw(path, max_bytes, voltages)


def read_qraw(path: str, max_bytes: int = 8 << 30, voltages: bool = False) -> Waveforms:
    if os.path.getsize(path) > max_bytes:
        raise WaveformError(f"{path} is larger than {max_bytes >> 30} GB")
    with open(path, "rb") as fh:
        raw = fh.read()
    plots = _plots(raw)
    timed = [p for p in plots if p["names"] and p["names"][0].lower() == "time"]
    real = [p for p in timed if not p["complex"] and p["data"] is not None]
    if not real:
        if any(p["complex"] for p in plots):
            raise WaveformError("this file holds an AC (complex) analysis: the operating point needs a transient "
                                "record")
        raise WaveformError("no transient analysis (time record) in the file")
    plot = next((p for p in real if "transient" in p["plotname"].lower()), real[0])
    data, lines, names = plot["data"], plot["head"], plot["names"]
    ngspice = "ngspice" in plot["command"].lower() or all(n == n.lower() for n in names)
    t = np.abs(data[:, 0])                                # some writers flag points with a negative time
    try:
        t = t + float(plot["offset"] or 0.0)
    except ValueError:
        pass
    # stepped: keep the first step (time starts again)
    back = np.where(np.diff(t) < 0)[0]
    if len(back):
        data, t = data[:back[0] + 1], t[:back[0] + 1]
    volt = {"V(0)": np.zeros(len(t))}
    cols = {}
    for i, nm in enumerate(names[1:], start=1):
        c = _canon(nm, ngspice)
        if not c:
            continue
        if c.upper().startswith("V("):
            volt.setdefault(c.upper(), data[:, i])
        elif c not in cols:                               # ngspice: i(@l1[i]) and i(l1) are the same current
            cols[c] = data[:, i]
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
    """{"I(C29)": "UHB -> O"} for two-terminal elements of the netlist beside the .qraw / .raw: the simulators'
    I(X) (QSpice, LTspice, ngspice alike) is the current entering X at its first node and leaving at its second.
    Empty when no netlist is found."""
    base = os.path.splitext(qraw_path)[0]
    for ext in (".net", ".cir", ".sp", ".spi"):
        if os.path.exists(base + ext):
            path = base + ext
            break
    else:
        return {}
    out = {}
    with open(path, "rb") as fh:
        raw = fh.read()
    utf16 = raw.startswith(b"\xff\xfe") or _enc_of(raw) == "utf-16-le"      # LTspice may write UTF-16
    text = raw.decode("utf-16" if utf16 else "utf-8", errors="replace")
    for ln in text.splitlines():
        p = ln.split()
        if len(p) >= 3 and p[0][0].upper() in "RCLVIBDE" and not ln.lstrip().startswith(("*", ".")):
            out[f"I({p[0]})".upper()] = f"{p[1]} -> {p[2]}"
    return out
