"""Compare two runs of the same kind: what changed between two layouts, two settings or two operating points.

Kinds (found from the files in the run folder):
  op       a Losses run (operating point): losses, by net, layer and part; currents; J; voltage drop
  thermal  a board-temperature case: temperatures, per layer, per part; where the heat goes
  rl       an R, L extraction (PyPEEC, also a board model): port R and L per frequency; named loop inductances
  emi      a conducted-emissions run: highest level and margin per band, line and detector; spectra

Writes compare.txt, compare.csv, compare.png and compare.json in a new folder (Compare\\<A>_vs_<B> in a
project). Nothing in the two runs is changed. Usable without Qt:  python -m app.compare <run A> <run B> [out]
"""
from __future__ import annotations

import json
import math
import os
import sys

import numpy as np

from . import layout

KIND_NAME = {"op": "operating point (losses)", "thermal": "board temperature", "rl": "R, L extraction",
             "emi": "conducted emissions"}
COL_A, COL_B = "#2a5db0", "#e8a33d"
SKIP_KEYS = {"n_jobs", "n_jobs_auto", "n_cores", "notes", "started", "finished", "export_fields", "field_drives"}


class CompareError(Exception):
    pass


# ---------------------------------------------------------------- finding a run's result
def _first(paths):
    for p in paths:
        if os.path.isfile(p):
            return p
    return ""


def detect(path: str) -> tuple:
    """(kind, run folder, label) of a result folder: the run folder or its Results folder. kind '' if none."""
    path = os.path.normpath(path)
    run = os.path.dirname(path) if os.path.basename(path).lower() in ("results", "op") else path
    label = os.path.basename(run)
    if _first([os.path.join(path, "op_summary.json"), os.path.join(layout.op_results_dir(run), "op_summary.json")]):
        return "op", run, label
    if _first([os.path.join(path, "thermal_summary.json"),
               os.path.join(layout.thermal_results_dir(run), "thermal_summary.json")]):
        return "thermal", run, label
    if os.path.isfile(os.path.join(run, "emi_result.json")):
        return "emi", run, label
    if os.path.isfile(os.path.join(run, "Zc.mat")) and os.path.isfile(os.path.join(run, "case.json")):
        return "rl", run, label
    return "", run, label


def project_runs(root: str) -> list:
    """Every finished run of a project that can be compared: [(kind, folder, 'Folder\\run')], newest first."""
    out = []
    if not root:
        return out
    for key in ("losses", "thermal", "rl_pypeec", "spice", "emi"):
        d = os.path.join(root, layout.FOLDERS[key])
        if not os.path.isdir(d):
            continue
        for e in os.listdir(d):
            p = os.path.join(d, e)
            if os.path.isdir(p):
                kind, run, _ = detect(p)
                if kind:
                    out.append((kind, run, f"{layout.FOLDERS[key]}\\{e}", os.path.getmtime(p)))
    out.sort(key=lambda r: -r[3])
    return [r[:3] for r in out]


# ---------------------------------------------------------------- rows
def _row(rows, section, name, unit, a, b, rel=True):
    """rel: a relative change (%) means something (losses, R, L, currents); not for temperatures and dB."""
    rows.append({"section": section, "name": name, "unit": unit,
                 "a": None if a is None else float(a), "b": None if b is None else float(b), "rel": rel})


def _pairs(rows, section, unit, da: dict, db: dict, scale=1.0, rel=True, order_by_max=True):
    names = list(dict.fromkeys(list(da) + list(db)))
    if order_by_max:
        names.sort(key=lambda n: -max(abs(da.get(n) or 0), abs(db.get(n) or 0)))
    for n in names:
        a, b = da.get(n), db.get(n)
        _row(rows, section, n, unit, None if a is None else a * scale, None if b is None else b * scale, rel)


def _flat(d, prefix="", out=None, depth=0):
    """Settings as {'a.b.c': value} for showing what differs between two runs."""
    out = {} if out is None else out
    if isinstance(d, dict) and depth < 4:
        for k, v in d.items():
            if k not in SKIP_KEYS:
                _flat(v, f"{prefix}{k}.", out, depth + 1)
        return out
    key = prefix.rstrip(".")
    if isinstance(d, list) and (len(d) > 6 or any(isinstance(x, (dict, list)) for x in d)):
        out[key] = ("list", len(d), json.dumps(d, sort_keys=True, default=str))
    else:
        out[key] = d
    return out


class _Digest:
    """A long setting (a waveform) compared by its content and shown as 'differs'."""

    def __init__(self, text: str):
        import hashlib
        self.h = hashlib.sha1(text.encode()).hexdigest()

    def __eq__(self, other):
        return isinstance(other, _Digest) and other.h == self.h


def setting_diffs(sa: dict, sb: dict, limit: int = 40) -> list:
    fa, fb = _flat(sa), _flat(sb)
    out = []
    for k in sorted(set(fa) | set(fb)):
        va, vb = fa.get(k, "(none)"), fb.get(k, "(none)")
        if va == vb:
            continue
        if isinstance(va, _Digest) or isinstance(vb, _Digest):
            out.append(f"{k}: differs")
        elif isinstance(va, tuple) or isinstance(vb, tuple):
            na = va[1] if isinstance(va, tuple) else va
            nb = vb[1] if isinstance(vb, tuple) else vb
            out.append(f"{k}: differs (A: {na} values, B: {nb} values)" if isinstance(va, tuple) and
                       isinstance(vb, tuple) else f"{k}: {str(na)[:40]} -> {str(nb)[:40]}")
        else:
            out.append(f"{k}: {str(va)[:70]} -> {str(vb)[:70]}")
    if len(out) > limit:
        out = out[:limit] + [f"... and {len(out) - limit} more"]
    return out


def _load(p):
    with open(p, encoding="utf-8") as fh:
        return json.load(fh)


# ---------------------------------------------------------------- operating point
def _op(run):
    res = layout.op_results_dir(run)
    s = _load(os.path.join(res, "op_summary.json"))
    case = {}
    cp = os.path.join(run, "case.json")
    if os.path.isfile(cp):
        c = _load(cp)
        wf = c.get("op_waveform") or {}
        case = {"case": {k: v for k, v in c.get("case", {}).items() if k in
                         ("grid", "freqs", "mode", "copper_temp_c", "harmonics", "port_names", "components")},
                "op_frames": c.get("op_frames"),
                "current waveforms": {"terminals": ", ".join(sorted(wf.get("terminals", {}))),
                                      "samples": len(wf.get("t_us", [])),
                                      "data": _Digest(json.dumps(wf, sort_keys=True, default=str))}}
    return s, case


def rows_op(A, B):
    (sa, ca), (sb, cb) = A, B
    rows = []
    sec = "Totals"
    for key, name, unit, k in (("input_power_W", "losses, total (copper + parts' ESR)", "mW", 1e3),
                               ("copper_loss_W", "copper loss", "mW", 1e3),
                               ("component_loss_W", "parts' ESR loss", "mW", 1e3),
                               ("J_rms_max_A_per_mm2", "J rms, highest", "A/mm2", 1),
                               ("J_peak_max_A_per_mm2", "J peak, highest", "A/mm2", 1),
                               ("J_rms_max_barrel_A_per_mm2", "J rms in a via barrel, highest", "A/mm2", 1),
                               ("Vdrop_rms_max_mV", "voltage drop rms, highest", "mV", 1),
                               ("Vdrop_peak_max_mV", "voltage drop peak, highest", "mV", 1)):
        if key in sa or key in sb:
            _row(rows, sec, name, unit, sa.get(key) and sa[key] * k, sb.get(key) and sb[key] * k)
    _row(rows, sec, "copper temperature", "degC", sa.get("copper_temp_c"), sb.get("copper_temp_c"), rel=False)
    _row(rows, sec, "fundamental", "kHz", (sa.get("f0") or 0) / 1e3, (sb.get("f0") or 0) / 1e3)
    _pairs(rows, "Copper loss by net", "mW", sa.get("loss_by_net_W", {}), sb.get("loss_by_net_W", {}), 1e3)
    la = (sa.get("loss_maps") or {}).get("loss_by_layer_mW")
    lb = (sb.get("loss_maps") or {}).get("loss_by_layer_mW")
    if la and lb:
        _pairs(rows, "Copper loss by layer", "mW", la, lb, order_by_max=False)
    else:
        _pairs(rows, "Copper loss by layer", "mW", sa.get("loss_by_layer_W", {}), sb.get("loss_by_layer_W", {}),
               1e3, order_by_max=False)
    pa = {c["name"]: c for c in sa.get("components", [])}
    pb = {c["name"]: c for c in sb.get("components", [])}
    _pairs(rows, "Parts: ESR loss", "mW", {n: c.get("loss_W", 0) for n, c in pa.items()},
           {n: c.get("loss_W", 0) for n, c in pb.items()}, 1e3)
    _pairs(rows, "Parts: rms current", "A", {n: c.get("rms_A", 0) for n, c in pa.items()},
           {n: c.get("rms_A", 0) for n, c in pb.items()})
    _pairs(rows, "Current terminals: rms current", "A", {t["name"]: t.get("I_rms", 0) for t in sa.get("terminals", [])},
           {t["name"]: t.get("I_rms", 0) for t in sb.get("terminals", [])})
    return rows, setting_diffs(ca, cb), []


def plot_op(ax_pair, rows, la, lb):
    _bars(ax_pair[0], [r for r in rows if r["section"] == "Copper loss by net"][:12], la, lb, "copper loss by net (mW)")
    _bars(ax_pair[1], [r for r in rows if r["section"] == "Parts: ESR loss"][:12], la, lb, "parts' ESR loss (mW)")


# ---------------------------------------------------------------- thermal
def _thermal(run):
    s = _load(os.path.join(layout.thermal_results_dir(run), "thermal_summary.json"))
    cfg = dict(s.get("settings", {}))
    cfg["loss run"] = os.path.basename(os.path.normpath(s.get("op_dir", ""))) if s.get("op_dir") else ""
    return s, cfg


def rows_thermal(A, B):
    (sa, ca), (sb, cb) = A, B
    rows = []
    sec = "Temperatures"
    for key, name in (("t_amb_c", "ambient"), ("t_max_c", "highest, anywhere"),
                      ("t_net_max_c", "copper, highest"), ("t_net_mean_c", "copper, mean"),
                      ("t_board_mean_c", "board, mean")):
        _row(rows, sec, name, "degC", sa.get(key), sb.get(key), rel=False)
    for ly in dict.fromkeys(list(sa.get("per_layer", {})) + list(sb.get("per_layer", {}))):
        a, b = sa.get("per_layer", {}).get(ly, {}), sb.get("per_layer", {}).get(ly, {})
        _row(rows, "Per layer", f"{ly} highest", "degC", a.get("max"), b.get("max"), rel=False)
        _row(rows, "Per layer", f"{ly} mean", "degC", a.get("mean"), b.get("mean"), rel=False)
    sec = "Heat"
    _row(rows, sec, "generated, total", "W", sa.get("q_gen_W"), sb.get("q_gen_W"))
    _row(rows, sec, "copper and parts' ESR (from the loss run)", "W", sa.get("loss_op_W"), sb.get("loss_op_W"))
    _row(rows, sec, "other sources (switches, magnetics ...)", "W", sa.get("other_sources_W"), sb.get("other_sources_W"))
    for k in dict.fromkeys(list(sa.get("q_out_by", {})) + list(sb.get("q_out_by", {}))):
        _row(rows, sec, f"leaves by: {k}", "W", sa.get("q_out_by", {}).get(k), sb.get("q_out_by", {}).get(k))
    pa = {p["name"]: p for p in sa.get("parts", [])}
    pb = {p["name"]: p for p in sb.get("parts", [])}
    _pairs(rows, "Parts: body temperature", "degC", {n: p.get("t_body_c") for n, p in pa.items()},
           {n: p.get("t_body_c") for n, p in pb.items()}, rel=False)
    _pairs(rows, "Parts: margin to the temperature limit", "K",
           {n: p.get("margin_k") for n, p in pa.items() if p.get("margin_k") is not None},
           {n: p.get("margin_k") for n, p in pb.items() if p.get("margin_k") is not None}, rel=False,
           order_by_max=False)
    marg = [r for r in rows if r["section"] == "Parts: margin to the temperature limit"]
    marg.sort(key=lambda r: min(x for x in (r["a"], r["b"], 1e9) if x is not None))
    rows = [r for r in rows if r["section"] != "Parts: margin to the temperature limit"] + marg
    return rows, setting_diffs(ca, cb), []


def plot_thermal(ax_pair, rows, la, lb):
    """Temperatures differ by a few kelvin on top of 100 degC: the chart shows B - A."""
    top = [r for r in rows if r["section"] in ("Temperatures", "Per layer") and r["name"] != "ambient"]
    _diffbars(ax_pair[0], top, "temperature, B - A (K)")
    parts = [r for r in rows if r["section"] == "Parts: body temperature" and r["a"] is not None
             and r["b"] is not None]
    parts.sort(key=lambda r: -abs(r["b"] - r["a"]))
    _diffbars(ax_pair[1], parts[:16], "part body temperature, B - A (K), the largest changes")


# ---------------------------------------------------------------- R, L
def _rl(run):
    from .spice_gen import parse_zc_mat
    c = _load(os.path.join(run, "case.json"))
    case = c.get("case", c)
    freqs, mats = parse_zc_mat(os.path.join(run, "Zc.mat"))
    names = case.get("port_names") or [f"port{i + 1}" for i in range(mats[0].shape[0])]
    loops = None
    lp = os.path.join(run, "loops.json")
    if os.path.isfile(lp):
        loops = _load(lp)
    g = dict(case.get("grid", {}))
    board = g.pop("board", None) or {}
    g.pop("layers", None)
    cfg = {"frequencies": ", ".join(_fmt_f(f) for f in freqs), "ports": len(names),
           "copper_temp_c": case.get("copper_temp_c"), "grid": g}
    if board:
        cfg["board model"] = {"grouping": board.get("group"), "banks": len(board.get("banks", [])),
                              "compact only": bool(board.get("compact_only"))}
    return {"freqs": list(freqs), "mats": mats, "names": names, "loops": loops}, cfg


def _fmt_f(f):
    return f"{f / 1e6:g} MHz" if f >= 1e6 else f"{f / 1e3:g} kHz" if f >= 1e3 else f"{f:g} Hz"


def _common(fa, fb):
    out = []
    for i, f in enumerate(fa):
        for j, g in enumerate(fb):
            if abs(f - g) <= 1e-3 * max(abs(f), abs(g), 1e-9):
                out.append((f, i, j))
                break
    return out


def rows_rl(A, B):
    (ra, ca), (rb, cb) = A, B
    rows = []
    notes = []
    common = _common(ra["freqs"], rb["freqs"])
    if not common:
        notes.append("The two runs have no frequency in common: port R and L are not compared.")
    la, lb = ra.get("loops"), rb.get("loops")
    if la and lb:
        for f, _i, _j in common:
            ia = _common(la["freqs"], [f])
            ib = _common(lb["freqs"], [f])
            if not (ia and ib):
                continue
            ia, ib = ia[0][1], ib[0][1]
            sec = f"Loops at {_fmt_f(f)}"
            da = {lp["name"]: lp["L"][ia] for lp in la["loops"]}
            db = {lp["name"]: lp["L"][ib] for lp in lb["loops"]}
            _pairs(rows, sec + ": L", "nH", da, db, 1e9, order_by_max=False)
            _pairs(rows, sec + ": R", "mOhm", {lp["name"]: lp["R"][ia] for lp in la["loops"]},
                   {lp["name"]: lp["R"][ib] for lp in lb["loops"]}, 1e3, order_by_max=False)
            ma = {f"{c['switch']}: {c['gate']} / power loop": c["M"][ia] for c in la.get("common_source", [])}
            mb = {f"{c['switch']}: {c['gate']} / power loop": c["M"][ib] for c in lb.get("common_source", [])}
            if ma or mb:
                _pairs(rows, sec + ": common-source M", "nH", ma, mb, 1e9, order_by_max=False)
    elif la or lb:
        notes.append("Only run " + ("A" if la else "B") + " has named loop inductances (SPICE > Loop Inductances): "
                     "loops are not compared.")
    for f, i, j in common:
        za = {n: ra["mats"][i][k, k] for k, n in enumerate(ra["names"])}
        zb = {n: rb["mats"][j][k, k] for k, n in enumerate(rb["names"])}
        _pairs(rows, f"Ports at {_fmt_f(f)}: R", "mOhm", {n: z.real for n, z in za.items()},
               {n: z.real for n, z in zb.items()}, 1e3, order_by_max=False)
        if f > 0:
            w = 2 * math.pi * f
            _pairs(rows, f"Ports at {_fmt_f(f)}: L", "nH", {n: z.imag / w for n, z in za.items()},
                   {n: z.imag / w for n, z in zb.items()}, 1e9, order_by_max=False)
    only = sorted(set(ra["names"]) ^ set(rb["names"]))
    if only:
        notes.append(f"{len(only)} port(s) only in one run: " + ", ".join(only[:12]) + (" ..." if len(only) > 12 else ""))
    return rows, setting_diffs(ca, cb), notes


def plot_rl(ax_pair, rows, la, lb):
    loopL = [r for r in rows if r["section"].startswith("Loops") and r["section"].endswith(": L")]
    if loopL:
        last = loopL[-1]["section"]
        _bars(ax_pair[0], [r for r in loopL if r["section"] == last], la, lb,
              f"loop inductance at {last[9:-3]} (nH)")
        cs = [r for r in rows if r["section"] == last.replace(": L", ": common-source M")]
        if cs:
            _bars(ax_pair[1], cs, la, lb, f"common-source mutual inductance at {last[9:-3]} (nH)")
            return
        _bars(ax_pair[1], [r for r in rows if r["section"] == last.replace(": L", ": R")], la, lb,
              f"loop resistance at {last[9:-3]} (m\u03a9)")
        return
    secL = [r for r in rows if r["section"].endswith(": L")]
    secR = [r for r in rows if r["section"].endswith(": R")]
    if secL:
        last = secL[-1]["section"]
        sel = sorted([r for r in secL if r["section"] == last], key=lambda r: -_absdiff(r))[:14]
        _bars(ax_pair[0], sel, la, lb, f"port inductance at {last[9:-3]}, largest changes (nH)")
    if secR:
        first = secR[0]["section"]
        sel = sorted([r for r in secR if r["section"] == first], key=lambda r: -_absdiff(r))[:14]
        _bars(ax_pair[1], sel, la, lb, f"port resistance at {first[9:-3]}, largest changes (m\u03a9)")


def _absdiff(r):
    if r["a"] is None or r["b"] is None:
        return 1e30
    return abs(r["b"] - r["a"]) / max(abs(r["a"]), abs(r["b"]), 1e-30)


# ---------------------------------------------------------------- emissions
def _emi(run):
    res = _load(os.path.join(run, "emi_result.json"))
    cfg = {}
    cp = os.path.join(run, "config.json")
    if os.path.isfile(cp):
        c = _load(cp)
        cfg = {"class": c.get("class"), "schematic": os.path.basename(c.get("qsch", "")),
               "options": c.get("options", {})}
    if os.path.isfile(os.path.join(run, "emi_limits.json")):
        cfg["limits"] = {lb["band"]: " / ".join(f"{d} {lb[d]:g}" for d in ("pk", "qp", "av") if lb.get(d) is not None)
                         for lb in _load(os.path.join(run, "emi_limits.json")).get("limits", [])}
    spec = None
    sp = os.path.join(run, "emi_spectrum.csv")
    if os.path.isfile(sp):
        with open(sp, encoding="utf-8") as fh:
            head = fh.readline().strip().split(",")
        data = np.loadtxt(sp, delimiter=",", skiprows=1, ndmin=2)
        spec = {h: data[:, i] for i, h in enumerate(head)}
    limits = None
    lp = os.path.join(run, "emi_limits.json")
    if os.path.isfile(lp):
        limits = _load(lp).get("limits")
    return {"margins": res.get("margins", {}), "spec": spec, "limits": limits, "class": res.get("class")}, cfg


DET = {"pk": "peak", "qp": "quasi-peak", "av": "average"}


def rows_emi(A, B):
    (ea, ca), (eb, cb) = A, B
    rows = []
    for ln in dict.fromkeys(list(ea["margins"]) + list(eb["margins"])):
        ma = {r["band"]: r for r in ea["margins"].get(ln, [])}
        mb = {r["band"]: r for r in eb["margins"].get(ln, [])}
        for det in ("pk", "qp", "av"):
            da = {b: r[det]["level"] for b, r in ma.items() if det in r}
            db = {b: r[det]["level"] for b, r in mb.items() if det in r}
            if da or db:
                _pairs(rows, f"{ln} line, {DET[det]}: highest level in the band", "dBuV", da, db, rel=False,
                       order_by_max=False)
        for det in ("pk", "qp", "av"):
            da = {b: r[det]["margin"] for b, r in ma.items() if det in r and r[det].get("margin") is not None}
            db = {b: r[det]["margin"] for b, r in mb.items() if det in r and r[det].get("margin") is not None}
            if da or db:
                _pairs(rows, f"{ln} line, {DET[det]}: margin to the limit", "dB", da, db, rel=False,
                       order_by_max=False)
    notes = []
    if ea.get("class") != eb.get("class"):
        notes.append(f"The runs use different limit classes ({ea.get('class')} and {eb.get('class')}): the margins "
                     "are not comparable, the levels are.")
    return rows, setting_diffs(ca, cb), notes


def _envelope(f, v, nb=260):
    edges = np.geomspace(f[0], f[-1] * 1.0001, nb + 1)
    idx = np.clip(np.searchsorted(edges, f, side="right") - 1, 0, nb - 1)
    out = np.full(nb, np.nan)
    for k in range(nb):
        sel = idx == k
        if sel.any():
            out[k] = v[sel].max()
    fc = np.sqrt(edges[:-1] * edges[1:])
    ok = ~np.isnan(out)
    return fc[ok], out[ok]


# ---------------------------------------------------------------- shared output
def _bars(ax, rows, la, lb, title):
    rows = [r for r in rows if r["a"] is not None or r["b"] is not None]
    ax.set_title(title, fontsize=9, loc="left")
    if not rows:
        ax.text(0.5, 0.5, "nothing to compare", ha="center", va="center", transform=ax.transAxes, color="#666666")
        ax.set_axis_off()
        return
    rows = rows[::-1]
    y = np.arange(len(rows))
    h = 0.38
    va = [r["a"] if r["a"] is not None else np.nan for r in rows]
    vb = [r["b"] if r["b"] is not None else np.nan for r in rows]
    ax.barh(y + h / 2, va, h, color=COL_A, label=la)
    ax.barh(y - h / 2, vb, h, color=COL_B, label=lb)
    ax.set_yticks(y)
    ax.set_yticklabels([r["name"][:34] for r in rows], fontsize=8)
    ax.tick_params(axis="x", labelsize=8)
    ax.grid(axis="x", color="#dddddd", lw=0.6)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)


def _diffbars(ax, rows, title):
    rows = [r for r in rows if r["a"] is not None and r["b"] is not None][::-1]
    ax.set_title(title, fontsize=9, loc="left")
    if not rows:
        ax.text(0.5, 0.5, "nothing to compare", ha="center", va="center", transform=ax.transAxes, color="#666666")
        ax.set_axis_off()
        return
    d = np.array([r["b"] - r["a"] for r in rows])
    y = np.arange(len(rows))
    ax.barh(y, d, 0.6, color=[COL_B if v >= 0 else COL_A for v in d])
    ax.axvline(0, color="#444444", lw=0.8)
    ax.set_yticks(y)
    ax.set_yticklabels([f"{r['name'][:30]}  ({r['b']:.1f})" for r in rows], fontsize=8)
    ax.tick_params(axis="x", labelsize=8)
    ax.grid(axis="x", color="#dddddd", lw=0.6)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)


def plot(path, kind, rows, data_a, data_b, la, lb):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker
    if kind == "emi":
        lines = [ln for ln in ("P", "N") if data_a["spec"] and f"{ln}_peak_dBuV" in data_a["spec"]
                 and data_b["spec"] and f"{ln}_peak_dBuV" in data_b["spec"]]
        if not lines:
            return False
        fig, axs = plt.subplots(len(lines), 1, figsize=(12, 4.2 * len(lines)), sharex=True, squeeze=False)
        for ax, ln in zip(axs[:, 0], lines):
            for d, col, lab in ((data_a, COL_A, la), (data_b, COL_B, lb)):
                f = d["spec"]["f_Hz"]
                for det, ls in (("peak", "-"), ("average", "--")):
                    fe, ve = _envelope(f, d["spec"][f"{ln}_{det}_dBuV"])
                    ax.semilogx(fe / 1e6, ve, color=col, ls=ls, lw=1.3, label=f"{lab}, {det}")
            if data_a.get("limits"):
                for i, lim in enumerate(data_a["limits"]):
                    x = [lim["f1"] / 1e6, lim["f2"] / 1e6]
                    ax.plot(x, [lim["pk"]] * 2, color="#222222", lw=1.6, label="limits of A" if i == 0 else None)
                    ax.plot(x, [lim["av"]] * 2, color="#222222", lw=1.6, ls="--")
            ax.set_ylabel(f"{ln} line (dB\u00b5V)")
            ax.grid(True, which="both", color="#e3e3e3", lw=0.6)
            ax.legend(fontsize=8, frameon=False, ncol=5, loc="lower right", bbox_to_anchor=(1.0, 1.0))
        ticks = [0.15, 0.2, 0.3, 0.5, 1, 2, 3, 5, 10, 20, 30, 50, 100]
        for ax in axs[:, 0]:              # every panel gets its frequencies (the dialog shows one at a time)
            ax.set_xlabel("frequency (MHz), the highest level within each 1/60 decade")
            ax.set_xticks(ticks)
            ax.set_xticklabels([f"{t:g}" for t in ticks])
            ax.xaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
            ax.tick_params(axis="x", labelbottom=True)
        axs[-1, 0].set_xlim(0.15, 108)
        fig.tight_layout()
        fig.savefig(path, dpi=110)
        plt.close(fig)
        return True
    fig, axs = plt.subplots(1, 2, figsize=(13, 6.2))
    {"op": plot_op, "thermal": plot_thermal, "rl": plot_rl}[kind](axs, rows, la, lb)
    h, lab = [], []
    for ax in axs:
        hh, ll = ax.get_legend_handles_labels()
        if hh:
            h, lab = hh, ll
            break
    if h:
        fig.legend(h, lab, loc="upper right", ncol=2, fontsize=9, frameon=False)
    else:
        fig.text(0.99, 0.985, f"A: {la}    B: {lb}    (in brackets: the value of B, \u00b0C; orange: B is "
                 "hotter)", ha="right", va="top", fontsize=9)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return True


def _num(v, unit):
    if v is None:
        return "-"
    a = abs(v)
    if unit in ("degC", "K", "dBuV", "dB"):
        return f"{v:.1f}"
    if a == 0:
        return "0"
    if a >= 100:
        return f"{v:.1f}"
    if a >= 1:
        return f"{v:.3g}" if a < 10 else f"{v:.2f}"
    return f"{v:.3g}"


def text(kind, rows, la, lb, diffs, notes, ra, rb) -> str:
    out = [f"Comparison of two {KIND_NAME[kind]} runs", f"A: {la}   ({ra})", f"B: {lb}   ({rb})", ""]
    out.append("What differs in the settings (A -> B):")
    out += [f"  {d}" for d in diffs] if diffs else ["  nothing found in the saved settings"]
    out.append("")
    sec = None
    for r in rows:
        if r["section"] != sec:
            sec = r["section"]
            out += ["", f"{sec}", f"  {'':44s} {'A':>11s} {'B':>11s} {'B - A':>11s} {'change':>8s}  unit"]
        d = None if r["a"] is None or r["b"] is None else r["b"] - r["a"]
        pct = ""
        if d is not None and r["rel"] and r["a"]:
            pct = f"{100 * d / abs(r['a']):+.1f} %"
        out.append(f"  {r['name'][:44]:44s} {_num(r['a'], r['unit']):>11s} {_num(r['b'], r['unit']):>11s} "
                   f"{('-' if d is None else ('+' if d > 0 else '') + _num(d, r['unit'])):>11s} {pct:>8s}  {r['unit']}")
    if notes:
        out += ["", "Notes:"] + [f"- {n}" for n in notes]
    out += ["", "- A value missing in one run (a part or net only in one board) is shown as -.",
            "- Changes in % only for losses, currents, R and L; temperatures and dB levels as differences."]
    return "\n".join(out) + "\n"


def write_csv(path, rows):
    import csv
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["section", "quantity", "unit", "A", "B", "B-A", "change_%"])
        for r in rows:
            d = None if r["a"] is None or r["b"] is None else r["b"] - r["a"]
            pct = "" if d is None or not r["rel"] or not r["a"] else f"{100 * d / abs(r['a']):.3f}"
            w.writerow([r["section"], r["name"], r["unit"], "" if r["a"] is None else f"{r['a']:.6g}",
                        "" if r["b"] is None else f"{r['b']:.6g}", "" if d is None else f"{d:.6g}", pct])


LOADERS = {"op": _op, "thermal": _thermal, "rl": _rl, "emi": _emi}


def out_dir_for(run_a: str, run_b: str, name: str = "") -> str:
    """A new folder for the comparison: <project>\\Compare\\<name> (or Compare beside run A's folder)."""
    root = layout.find_project(run_a) or layout.find_project(run_b)
    parent = layout.kind_dir(root, "compare") if root else os.path.join(os.path.dirname(os.path.normpath(run_a)),
                                                                      "Compare")
    os.makedirs(parent, exist_ok=True)
    base = name or f"{os.path.basename(os.path.normpath(run_a))}_vs_{os.path.basename(os.path.normpath(run_b))}"
    return os.path.join(parent, layout.unique_name(parent, base))


def compare(path_a: str, path_b: str, out_dir: str = "", name: str = "") -> dict:
    ka, ra, la = detect(path_a)
    kb, rb, lb = detect(path_b)
    if not ka:
        raise CompareError(f"No result found in {path_a}")
    if not kb:
        raise CompareError(f"No result found in {path_b}")
    if ka != kb:
        raise CompareError(f"The runs are of different kinds: A is {KIND_NAME[ka]}, B is {KIND_NAME[kb]}.")
    if os.path.normcase(os.path.abspath(ra)) == os.path.normcase(os.path.abspath(rb)):
        raise CompareError("A and B are the same run.")
    if la == lb:
        la, lb = f"A: {la}", f"B: {lb}"
    A, B = LOADERS[ka](ra), LOADERS[ka](rb)
    rows, diffs, notes = {"op": rows_op, "thermal": rows_thermal, "rl": rows_rl, "emi": rows_emi}[ka](A, B)
    out_dir = out_dir or out_dir_for(ra, rb, name)
    os.makedirs(out_dir, exist_ok=True)
    png = os.path.join(out_dir, "compare.png")
    has_png = plot(png, ka, rows, A[0], B[0], la, lb)
    txt = text(ka, rows, la, lb, diffs, notes, ra, rb)
    with open(os.path.join(out_dir, "compare.txt"), "w", encoding="utf-8") as fh:
        fh.write(txt)
    write_csv(os.path.join(out_dir, "compare.csv"), rows)
    with open(os.path.join(out_dir, "compare.json"), "w", encoding="utf-8") as fh:
        json.dump({"kind": ka, "a": ra, "b": rb, "label_a": la, "label_b": lb, "settings_differ": diffs,
                   "notes": notes, "rows": rows}, fh, indent=1)
    return {"kind": ka, "out_dir": out_dir, "png": png if has_png else "", "text": txt, "rows": rows}


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    try:
        r = compare(argv[0], argv[1], argv[2] if len(argv) > 2 else "")
    except CompareError as e:
        print(f"COMPARE FAILED: {e}")
        return 1
    print(r["text"])
    print(f"Written to {r['out_dir']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
