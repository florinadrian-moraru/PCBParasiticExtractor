"""PDF report of an operating-point result folder.

    python -m app.op_report_pdf <result folder> [--sections a,b,...] [--compare <folder> ...]
                                [--title "..."] [--notes "..."] [--out report.pdf]

The result folder is the one an operating-point run wrote (case.json, Results\\op_summary.json and
Results\\*.csv/png; op\\ instead of Results\\ in runs made before projects). Every
number is read from those files. The report is HTML with the figures embedded, printed to PDF by Microsoft
Edge or Google Chrome in headless mode; if neither is found, the HTML is kept and its path is reported.
In a project the report goes to <project>\\Reports\\<run>.pdf, its HTML and figures to Reports\\<run>_files;
otherwise report.pdf and report_build\\ in the result folder.

Sections (SECTIONS, in this order; the dialog shows them as check boxes):
"""
from __future__ import annotations

import argparse
import base64
import csv
import html
import json
import math
import os
import shutil
import tempfile
import subprocess
import sys
import time

import numpy as np

from .layout import op_results_dir, report_paths

SECTIONS = [
    ("summary", "Summary (key numbers)"),
    ("setup", "Setup: nets, terminals, grid, copper temperature, stackup"),
    ("excitation", "Excitation current: waveform and spectrum"),
    ("harmonics", "Loss per harmonic (R, L, power balance)"),
    ("layers", "Loss by layer (table)"),
    ("loss_map", "Loss map on every layer (figure)"),
    ("profile", "Loss along the current path (figure)"),
    ("current_density", "Current density hot spots"),
    ("voltage", "Terminal voltages and resistive drop"),
    ("components", "Components (currents, losses)"),
    ("loops", "Loop inductances: hot loop, gate loops, common source (the project's newest board model run)"),
    ("thermal", "Board temperature (thermal cases found in the folder)"),
    ("comparison", "Comparison with other result folders"),
    ("checks", "Accuracy checks and solver notes"),
    ("limitations", "Limitations of the model"),
    ("files", "Files of the result folder"),
]
__doc__ += "\n".join(f"  {k:16s} {t}" for k, t in SECTIONS) + "\n"

INK, INK2, GRID, SURFACE = "#191919", "#666666", "#e7e7e7", "#ffffff"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
MUTED = "#b8b8b8"
BROWSERS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"]
RHO20 = 1.0 / 58e6


class ReportError(Exception):
    pass


# ------------------------------------------------------------------ data
def load_result(folder: str) -> dict:
    op = op_results_dir(folder)
    sp = os.path.join(op, "op_summary.json")
    if not os.path.exists(sp):
        raise ReportError(f"{folder}: no op\\op_summary.json (not an operating-point result, or not finished)")
    s = json.load(open(sp))
    c = json.load(open(os.path.join(folder, "case.json")))
    case = c["case"]
    terms = {t["name"]: t for t in case["terminals"]}
    label = {t["name"]: t.get("label", t["name"]) for t in case["terminals"]}
    driven = [t for t in case["terminals"] if not t.get("reference")]
    refs = [t for t in case["terminals"] if t.get("reference")]
    by_f = {round(h["f"]): h for h in case["harmonics"]}
    rows = []
    for h in s["harmonics"]:
        cur = by_f[round(h["f"])]["I"]
        ipk = {k: abs(complex(*v)) for k, v in cur.items()}
        rows.append(dict(f=h["f"], k=h["k"], dc=h["dc"], ipk=ipk, cu=h["copper_W"] * 1e3,
                         comp=h.get("components_W", 0.0) * 1e3, fed=h["input_W"] * 1e3,
                         blk=h.get("components_block_W", h.get("components_W", 0.0)) * 1e3,
                         bal=100 * h["balance"], ok=h.get("ok", True), cond_warn=h.get("cond_warn", False)))
    single = len(driven) == 1
    i_rms = None
    if single:
        dn = driven[0]["label"] if driven[0]["label"] in rows[0]["ipk"] else driven[0]["name"]
        i_rms = math.sqrt(sum(r["ipk"].get(dn, 0) ** 2 * (1 if r["dc"] else 0.5) for r in rows))
        st = next((t for t in s["terminals"] if t["name"] in (dn, driven[0]["name"])), None)
        drop2 = 0.0
        for r in rows:
            ip = r["ipk"].get(dn, 0.0)
            if ip <= 0:
                r["R"] = r["L"] = None
                continue
            r["R"] = (r["cu"] + r["comp"]) * 1e-3 * (1 if r["dc"] else 2) / ip ** 2 * 1e3
            r["L"] = None
            if st and not r["dc"]:
                ph = next((p for p in st["per_harmonic"] if abs(p[0] - r["f"]) < 1e-6 * r["f"] + 1e-9), None)
                if ph and complex(ph[3], ph[4]) != 0:
                    z = complex(ph[1], ph[2]) / complex(ph[3], ph[4])
                    r["L"] = z.imag / (2 * math.pi * r["f"]) * 1e9
            drop2 += (r["R"] * 1e-3 * ip) ** 2 * (1 if r["dc"] else 0.5)
        ir_drop = math.sqrt(drop2) * 1e3
    else:
        ir_drop = None
    layers = {}
    lp = os.path.join(op, "loss_by_layer.csv")
    if os.path.exists(lp):
        for row in csv.DictReader(open(lp)):
            if row["layer"]:
                layers[row["name"]] = float(row["loss_mW"])
    prof = None
    pp = os.path.join(op, "loss_profile.csv")
    if os.path.exists(pp):
        pr = list(csv.DictReader(open(pp)))
        if pr:
            sv = np.array([float(p["s_mm"]) for p in pr])
            tv = np.array([float(p["total_mW_per_mm"]) for p in pr])
            cv = np.array([float(p["cumulative_mW"]) for p in pr])
            prof = dict(peak=float(tv.max()), peak_s=float(sv[tv.argmax()]),
                        half_s=float(sv[min(len(sv) - 1, np.searchsorted(cv, cv[-1] / 2))]))
    comps = []
    cp = os.path.join(op, "components.csv")
    if os.path.exists(cp):
        comps = [dict(r) for r in csv.DictReader(open(cp))]
    cu_layers = [L for L in case["grid"]["layers"] if L[0].startswith("cu")]
    total = s["copper_loss_W"] * 1e3
    refcheck = []
    try:
        from . import ref_check
        rterms = [dict(t) for t in case["terminals"]]
        root = os.path.dirname(os.path.dirname(os.path.abspath(folder)))      # <project>\Losses\<run>
        if os.path.isfile(os.path.join(root, "project.json")):
            from .layout import load_project
            ref_check.fill_pad_refs(rterms, load_project(root).get("netlist"))
        refcheck = ref_check.check(rterms, case.get("components", []), ref_check.solved_currents(s), solved=True)
    except Exception:                                   # noqa: BLE001 - the report goes on without it
        refcheck = [tuple(it) for it in s.get("reference_check", [])]
    loops_d = None
    try:
        from . import loops
        root = os.path.dirname(os.path.dirname(os.path.abspath(folder)))
        brun = loops.newest_board_run(root) if os.path.isfile(os.path.join(root, "project.json")) else ""
        if brun:
            bcase, bf, bm = loops.from_run(brun)
            loops_d = dict(run=os.path.basename(os.path.normpath(brun)), case=bcase,
                           r=loops.compute(bcase, bf, bm, loops.suggest(bcase)),
                           when=time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(os.path.join(brun, "Zc.mat")))))
    except Exception as exc:                            # noqa: BLE001 - the report goes on without it
        loops_d = dict(error=f"{type(exc).__name__}: {exc}")
    return dict(
        folder=folder, name=os.path.basename(os.path.normpath(folder)), s=s, case=case, meta=c, rows=rows,
        total=total, comp_total=s.get("component_loss_W", 0.0) * 1e3, fed=s["input_power_W"] * 1e3,
        comp_block=s.get("component_block_loss_W", s.get("component_loss_W", 0.0)) * 1e3,
        bal_solver="component_block_loss_W" in s,
        driven=driven, refs=refs, label=label, terms=terms, refcheck=refcheck, loops=loops_d, single=single, i_rms=i_rms, ir_drop=ir_drop,
        R_eff=(total / i_rms ** 2) if (single and i_rms) else None, layers=layers, prof=prof, comps=comps,
        temp=float(s.get("copper_temp_c", case.get("copper_temp_c", 20.0))),
        rho=float(s.get("rho_cu", case.get("rho_cu", RHO20))), cell=case["grid"]["dx_mm"],
        dz=case["grid"]["dz_mm"], cells=case["grid"]["cells"], stack=case["grid"]["layers"],
        cu_thick={f"L{i + 1}": L[3] for i, L in enumerate(cu_layers)}, n_cu=len(cu_layers),
        nets=list(case["net_domains"]), notes=s.get("notes", []),
        thermal=load_thermal(folder),
        thermal_stale=load_thermal(folder, stale=True),
        bal_max=max((abs(r["bal"]) for r in rows if not r["dc"]), default=0.0),
        f0=s.get("f0") or min((r["f"] for r in rows if not r["dc"]), default=0.0))


def load_thermal(folder: str, stale: bool = False) -> list:
    """Thermal cases (app.thermal) computed from this run: in the project's Thermal folder, or thermal_*
    inside the run (earlier layout); still air first, then by age. stale=True: the names of the cases left
    out because they were computed before the parts' loss was handled (a run with component blocks whose
    summary has no parts_loss_W: their loss sat as point sources in FR-4 above / below the board)."""
    from .layout import thermal_cases_for
    try:
        layers = json.load(open(os.path.join(folder, "case.json")))["case"]["grid"]["layers"]
        has_parts = any(L[0].startswith("cmp") for L in layers)
    except (OSError, ValueError, KeyError):
        has_parts = False
    out, old = [], []
    for case, res in thermal_cases_for(folder):
        try:
            t = json.load(open(os.path.join(res, "thermal_summary.json")))
        except (OSError, ValueError):
            continue
        if has_parts and "parts_loss_W" not in t:
            old.append(case)
            continue
        t["dir"] = res
        t["case"] = case
        try:                                          # an electro-thermal loop ran through this case
            t["electrothermal"] = json.load(open(os.path.join(res, "electrothermal.json")))
        except (OSError, ValueError):
            pass
        out.append(t)
    if stale:
        return old
    return sorted(out, key=lambda x: (bool(x["settings"].get("heatsink")), os.path.getmtime(x["dir"])))


# ------------------------------------------------------------------ figures
def _style(plt):
    plt.rcParams.update({"font.size": 9, "text.color": INK, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2, "axes.edgecolor": "#c2c2c2"})


def _clean(ax):
    ax.grid(True, color=GRID, lw=0.6)
    ax.set_axisbelow(True)
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)


def excitation_figures(d: dict, out_dir: str) -> dict:
    """excitation_waveform.png (one period: input and the solved harmonics) and excitation_spectrum.png."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    _style(plt)
    harm = d["case"]["harmonics"]
    f0 = d["f0"]
    if not f0:
        return {}
    wav = d["meta"].get("op_waveform") or {}
    names = [t["label"] for t in d["driven"]]
    keyname = {t["label"]: (t["label"] if t["label"] in harm[0]["I"] else t["name"]) for t in d["driven"]}
    T = 1.0 / f0
    t_us = np.asarray(wav.get("t_us") or np.linspace(0, T * 1e6, 601))
    tt = t_us * 1e-6
    info, recs, inps = {}, {}, {}
    for nm in names:
        rec = np.zeros_like(tt)
        solved, dc = {}, 0.0
        for h in harm:
            z = complex(*h["I"].get(keyname[nm], (0.0, 0.0)))
            if wav.get("envelope"):                    # whole record: show the crest period
                z *= float(h.get("crest", 1.0))
            if h.get("dc"):
                rec += z.real
                dc = z.real
            else:
                k = int(round(h["f"] / f0))
                rec += (z * np.exp(1j * 2 * math.pi * h["f"] * tt)).real
                solved[k] = abs(z)
        inp = (wav.get("terminals") or {}).get(nm)
        x = np.asarray(inp[:-1]) if inp is not None else rec[:-1]
        X = np.fft.rfft(x) / len(x)
        amp = np.abs(X) * 2
        recs[nm], inps[nm] = rec, inp
        info[nm] = dict(solved=solved, dc=dc, amp=amp, rms_in=float(np.sqrt(np.mean(x ** 2))),
                        peak_in=float(np.abs(x).max()), peak_solved=float(np.abs(rec).max()),
                        rms_solved=math.sqrt(dc ** 2 + 0.5 * sum(v ** 2 for v in solved.values())),
                        ac_solved=math.sqrt(0.5 * sum(v ** 2 for v in solved.values())),
                        has_input=inp is not None)
    # Terminals that carry the same current, or its negative (the two ends of one part), are drawn once.
    groups = []                                    # [(shown name, [(name, sign), ...]), ...]
    for nm in names:
        r = recs[nm]
        scale = max(float(np.abs(r).max()), 1e-12)
        for g in groups:
            r0 = recs[g[0]]
            if np.abs(r - r0).max() < 1e-3 * scale:
                g[1].append((nm, 1)); break
            if np.abs(r + r0).max() < 1e-3 * scale:
                g[1].append((nm, -1)); break
        else:
            groups.append((nm, [(nm, 1)]))

    def glabel(g):
        same = [n for n, s in g[1][1:] if s > 0]
        neg = [n for n, s in g[1][1:] if s < 0]
        return g[0] + "".join(f" = {n}" for n in same) + "".join(f" = \u2212{n}" for n in neg)

    fig, ax = plt.subplots(figsize=(9, 3.4), facecolor=SURFACE)
    multi = len(groups) > 1
    for i, g in enumerate(groups[:len(SERIES)]):
        nm = g[0]
        if inps[nm] is not None:
            ax.plot(t_us, inps[nm], lw=2, color=MUTED, label="input waveforms (grey)" if i == 0 and multi else
                    None if multi else "input waveform (one period, as imported)")
        ax.plot(t_us, recs[nm], lw=2, color=SERIES[i], label=glabel(g) if multi else
                "solved harmonics" + (" (x crest factors)" if wav.get("envelope") else ""))
    ax.axhline(0, color="#c2c2c2", lw=0.8)
    ax.set_xlim(0, T * 1e6)
    ax.set_xlabel("time (\u00b5s)")
    ax.set_ylabel("current into the board (A)")
    ax.set_title(f"Excitation current, one period at {f0 / 1e3:.4g} kHz"
                 + (" (the crest period of the record)" if wav.get("envelope") else ""), loc="left", fontsize=10,
                 color=INK)
    _clean(ax)
    if multi:
        ax.legend(frameon=False, fontsize=8, loc="upper left", bbox_to_anchor=(1.01, 1.0))
    else:
        ax.legend(frameon=False, fontsize=8, loc="lower left")
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "excitation_waveform.png"), dpi=150, facecolor=SURFACE)
    plt.close(fig)

    kmax = 25
    ks = np.arange(1, kmax + 1)
    fig, ax = plt.subplots(figsize=(9, 3.4), facecolor=SURFACE)
    # the (up to) four distinct currents with the most AC content, in their legend colours
    shown = sorted(range(min(len(groups), len(SERIES))), key=lambda i: -info[groups[i][0]]["ac_solved"])[:4]
    shown.sort()
    nn = max(len(shown), 1)
    w = 0.7 / nn
    for j, i in enumerate(shown):
        nm = groups[i][0]
        e = info[nm]
        off = (j - (nn - 1) / 2) * w
        amp = np.array([e["solved"].get(k, e["amp"][k] if k < len(e["amp"]) else 0.0) for k in ks])
        sol = np.array([k in e["solved"] for k in ks])
        ax.bar(ks[~sol] + off, amp[~sol], width=w * 0.9, color=MUTED, label="not solved" if j == 0 else None)
        ax.bar(ks[sol] + off, amp[sol], width=w * 0.9, color=SERIES[i],
               label=glabel(groups[i]) + ": solved" if nn > 1 else "solved (amplitude used in the field solve)")
        if nn == 1:
            for k in ks[sol]:
                ax.annotate(f"{e['solved'][k]:.3g} A", (k, e["solved"][k]), textcoords="offset points",
                            xytext=(0, 3), ha="center", fontsize=8, color=INK)
    top = max((max(info[groups[i][0]]["solved"].values(), default=1.0) for i in shown), default=1.0)
    ax.set_yscale("log")
    ax.set_ylim(top * 3e-4, top * 2.5)
    ax.set_xlim(0.3, kmax + 0.7)
    ax.set_xticks(ks)
    ax.set_xticklabels([str(k) if k % 2 else "" for k in ks])
    ax.set_xlabel(f"harmonic number (\u00d7 {f0 / 1e3:.4g} kHz)")
    ax.set_ylabel("amplitude (A peak)")
    ax.set_title("Spectrum of the excitation current (log scale)", loc="left", fontsize=10, color=INK)
    _clean(ax)
    ax.grid(False, axis="x")
    if nn > 1:
        ax.legend(frameon=False, fontsize=8, loc="upper left", bbox_to_anchor=(1.01, 1.0))
    else:
        ax.legend(frameon=False, fontsize=8, loc="upper right")
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "excitation_spectrum.png"), dpi=150, facecolor=SURFACE)
    plt.close(fig)
    # the caption lists each distinct current once, under its merged label
    return {glabel(g): info[g[0]] for g in groups}


# ------------------------------------------------------------------ html
def cap_figure(d: dict, t: dict, out: str) -> str:
    """The four capacitor plots (app.cap_plot) of one model_tables entry, from the curves stored in case.json."""
    try:
        spec = next(c["model"] for c in d["case"].get("components", []) if c["name"] == t["names"][0])
        if spec.get("type") != "curves":
            return ""
        spec = dict(spec, temp_c=t["temp_c"])
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from .cap_curves import prepared
        from .cap_plot import draw_model
        fig = plt.figure(figsize=(9, 5.6), facecolor="white")
        draw_model(fig, prepared(spec), spec["curves"], float(spec.get("dc_bias", 0.0)), float(t["temp_c"]),
                   marks=[r[0] for r in t["rows"]])
        fig.tight_layout()
        fig.savefig(out, dpi=150)
        plt.close(fig)
        return out
    except Exception:                                          # noqa: BLE001 - the figure is optional
        return ""


def _img(path):
    with open(path, "rb") as fh:
        return "data:image/png;base64," + base64.b64encode(fh.read()).decode()


def _e(t) -> str:
    return html.escape(str(t))


def _ord(k):
    if 10 <= k % 100 <= 13:
        return f"{k}th"
    return f"{k}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(k % 10, 'th')}"


def _hname(r):
    return "DC" if r["dc"] else f"{_ord(r['k'])}, {r['f'] / 1e3:.4g} kHz"


def _fname(r):
    return "DC" if r["dc"] else f"{r['f'] / 1e3:.4g} kHz"


def _lname(n):
    return "via barrels between layers" if n == "via columns" else n


def _cu_text(d: dict) -> str:
    """The copper temperature line of the setup table: one temperature, or the board's (electro-thermal)."""
    tm = d["s"].get("temp_map")
    if tm:
        return (f"at the board temperature of an earlier thermal result, per voxel: {tm['t_min_c']:.0f} .. "
                f"{tm['t_max_c']:.0f} &deg;C, mean {tm['t_mean_c']:.0f} &deg;C (&rho; = &rho;<sub>20</sub> "
                f"(1 + 0.00393 (T &minus; 20)))")
    return (f"{d['temp']:g} &deg;C: &rho; = {d['rho'] * 1e8:.4g}&times;10<sup>&minus;8</sup> &Omega;m "
            f"({d['rho'] / RHO20:.3f} &times; the 20 &deg;C value)")


def _cu_short(d: dict) -> str:
    tm = d["s"].get("temp_map")
    if tm:
        return f"copper at the board temperature ({tm['t_min_c']:.0f} .. {tm['t_max_c']:.0f} &deg;C)"
    return f"copper at {d['temp']:g} &deg;C"


def _pct(a, b):
    return f"{100 * (a / b - 1):+.1f} %" if b else ""


CSS = """
@page { size: A4; margin: 16mm 15mm 16mm 15mm; }
body { font-family: 'Segoe UI', Arial, sans-serif; font-size: 9.6pt; color: #191919; line-height: 1.38; }
h1 { font-size: 18pt; margin: 0 0 2pt 0; font-weight: 600; }
.sub { color: #555; font-size: 10pt; margin-bottom: 12pt; }
h2 { font-size: 12.5pt; margin: 16pt 0 5pt 0; padding-bottom: 2pt; border-bottom: 1px solid #c8c8c8; font-weight: 600; }
h3 { font-size: 10.5pt; margin: 10pt 0 3pt 0; font-weight: 600; }
p { margin: 4pt 0; }
ul { margin: 3pt 0 3pt 16pt; padding: 0; } li { margin: 2pt 0; }
table { border-collapse: collapse; margin: 5pt 0 6pt 0; font-size: 9pt; page-break-inside: avoid; }
th, td { padding: 2.5pt 8pt; text-align: left; border-bottom: 1px solid #e3e3e3; vertical-align: top; }
th { border-bottom: 1.5px solid #9a9a9a; font-weight: 600; }
td.n, th.n { text-align: right; font-variant-numeric: tabular-nums; }
tr.tot td { border-top: 1.5px solid #9a9a9a; font-weight: 600; }
.kpis { display: flex; gap: 8pt; margin: 8pt 0 6pt 0; }
.kpi { flex: 1; border: 1px solid #d6d6d6; border-radius: 4px; padding: 6pt 8pt; }
.kpi .v { font-size: 16pt; font-weight: 600; }
.kpi .l { color: #555; font-size: 8.5pt; }
.box { border-left: 3px solid #257de0; background: #f4f8fd; padding: 5pt 9pt; margin: 6pt 0; }
.warn { border-left: 3px solid #f2a600; background: #fdf8ec; padding: 5pt 9pt; margin: 6pt 0; }
figure { margin: 6pt 0 4pt 0; text-align: center; page-break-inside: avoid; }
figure img { max-width: 100%; }
figcaption { font-size: 8.6pt; color: #444; text-align: left; margin-top: 3pt; }
.small { font-size: 8.6pt; color: #444; }
code { font-family: Consolas, monospace; font-size: 8.6pt; }
section.big { page-break-before: always; }
h2, h3 { break-after: avoid; page-break-after: avoid; }
.keep { break-inside: avoid; page-break-inside: avoid; }
"""


def build_html(d: dict, sections: list, compare: list, title: str, notes: str, build: str) -> str:
    on = set(sections)
    op = op_results_dir(d["folder"])
    out = []
    nets = ", ".join(d["nets"])
    title = title or f"{nets}: copper loss at the operating point"
    out.append(f"<h1>{_e(title)}</h1><div class='sub'>PCB Parasitic Extractor, PyPEEC operating-point mode &middot; "
               f"result folder <code>{_e(d['name'])}</code> &middot; {_cu_short(d)} &middot; "
               f"report {time.strftime('%Y-%m-%d %H:%M')}</div>")
    if notes.strip():
        out.append("<div class='box'>" + "<br>".join(_e(x) for x in notes.strip().splitlines()) + "</div>")
    rows = d["rows"]
    sx = sum(r["cu"] for r in rows) or 1.0
    lay = d["layers"]
    order = [n for n in lay if n != "via columns"] + (["via columns"] if "via columns" in lay else [])
    fig_no = [0]

    def fig(path, caption):
        if not os.path.exists(path):
            return ""
        fig_no[0] += 1
        return (f"<figure><img src='{_img(path)}'><figcaption><b>Figure {fig_no[0]}.</b> {caption}"
                f"</figcaption></figure>")

    s = d["s"]
    # ---- summary
    if "summary" in on:
        kp = [(f"{d['total'] / 1e3:.3g} W", f"copper loss, {d['cell']:g} mm grid")]
        if d["comp_total"] > 1e-6:
            kp.append((f"{d['comp_total'] / 1e3:.3g} W", "loss in the components"))
        if lay:
            cu = [n for n in lay if n != "via columns"]
            top2 = sorted(cu, key=lambda n: -lay[n])[:1 if len(cu) <= 2 else 2]
            kp.append((f"{100 * sum(lay[n] for n in top2) / d['total']:.0f} %", f"of the loss in {' + '.join(top2)}"))
        env = s.get("envelope")
        if env:
            kp.insert(1, (f"{env['copper_loss_max_W']:.3g} W", f"copper loss in the crest period "
                                                                f"({env['crest_to_avg']:.2f} x the average)"))
            kp[0] = (kp[0][0], f"copper loss, average over the {env['record_ms']:.3g} ms record, {d['cell']:g} mm grid")
        kp.append((f"{d['bal_max']:.2f} %", "worst power balance (fed in vs losses)"))
        out.append("<h2>Summary</h2><div class='kpis'>" + "".join(
            f"<div class='kpi'><div class='v'>{v}</div><div class='l'>{_e(l)}</div></div>" for v, l in kp) + "</div><ul>")
        if d["single"]:
            out.append(f"<li>Current {d['i_rms']:.4g} A rms into <code>{_e(d['driven'][0]['label'])}</code>, fundamental "
                       f"{d['f0'] / 1e3:.4g} kHz, {sum(1 for r in rows if not r['dc'])} harmonic(s) solved"
                       f"{' plus DC' if any(r['dc'] for r in rows) else ''}.</li>")
        if env:
            out.append(f"<li>Whole-record analysis: {env['n_periods']} switching periods ({env['record_ms']:.4g} ms). Each "
                       f"harmonic was solved at its rms amplitude over the record, so the copper loss, the rms currents "
                       f"and J rms are <b>averages over the record</b> (what heats the board); the loss of every "
                       f"period follows from the same solves (crest {env['copper_loss_max_W'] * 1e3:.1f} mW at "
                       f"t = {env['copper_loss_max_t_ms']:.3g} ms). Peaks and the waveform are those of the crest period."
                       f"</li>")
        out.append(f"<li>Copper loss <b>{d['total']:.1f} mW</b>" + (" (average)" if env else "")
                   + (f"; effective resistance {d['R_eff']:.4g} m&Omega;" if d["R_eff"] else "") + ".</li>")
        if any(not r["dc"] for r in rows):
            out.append("<li>Share of the loss: " + ", ".join(
                f"{_hname(r)} {100 * r['cu'] / sx:.0f} %" for r in rows if not r["dc"] and r["cu"] / sx > 0.005) + ".</li>")
        out.append(f"<li>Highest current density in the board copper {s['J_rms_max_A_per_mm2']:.0f} A/mm&sup2; rms at "
                   f"({s['J_rms_max_at_mm'][0]:.1f}, {s['J_rms_max_at_mm'][1]:.1f}) mm.</li>")
        if d["ir_drop"] is not None:
            out.append(f"<li>Resistive voltage drop {d['ir_drop']:.3g} mV rms.</li>")
        out.append("</ul>")
    # ---- setup
    if "setup" in on:
        case = d["case"]
        t_rows = "".join(
            f"<tr><td><code>{_e(t.get('label', t['name']))}</code></td><td>{'0 V reference' if t.get('reference') else 'driven'}</td>"
            f"<td>{_e(t['net'])}</td><td>{', '.join(f'({p[0]:.3f}, {p[1]:.3f})' for p in t.get('points', [[t['x'], t['y']]]))}</td>"
            f"<td>{'pin through the hole (all layers)' if t.get('through') else _e(t.get('layer') or '')}</td></tr>"
            for t in case["terminals"])
        out.append("<h2>Setup</h2><table><tr><th>Item</th><th>Value</th></tr>"
                   f"<tr><td>Nets meshed</td><td>{_e(nets)}</td></tr>"
                   f"<tr><td>Solver</td><td>PyPEEC magneto-quasi-static PEEC (resistance and partial inductance), one solve "
                   f"per frequency, losses summed over the harmonics</td></tr>"
                   f"<tr><td>Grid</td><td>{d['cell']:g} &times; {d['cell']:g} mm in the board plane, {d['dz'] * 1e3:.3g} &micro;m "
                   f"through the thickness ({d['cells'] / 1e6:.2f} million cells)"
                   + (" &mdash; fast z grid: each copper layer is one cell taller than the copper, its resistivity "
                      "scaled per direction so that it keeps the real copper's sheet resistance; current densities "
                      "are those of the real copper" if case.get("grid", {}).get("fast_z") else "")
                   + "</td></tr>"
                   f"<tr><td>Copper</td><td>{_cu_text(d)}</td></tr>"
                   f"<tr><td>Frequencies</td><td>{', '.join(_fname(r) for r in rows)}</td></tr>"
                   "</table>"
                   "<h3>Terminals</h3><table><tr><th>Name</th><th>Role</th><th>Net</th><th>Points (mm)</th><th>Pad</th></tr>"
                   f"{t_rows}</table>")
        st = d["stack"]
        out.append("<h3>Stackup (as meshed)</h3><table><tr><th></th>"
                   + "".join(f"<th>{_e(L[0].replace('cu', 'Cu').replace('di', 'D'))}</th>" for L in st) + "</tr><tr><td>&micro;m</td>"
                   + "".join(f"<td>{L[3] * 1e3:.0f}</td>" for L in st) + "</tr></table>"
                   "<p class='small'>Cu0 is the top copper (L1). Dielectric layers are meshed in whole cells; the meshed "
                   "thickness can differ slightly from the value shown."
                   + (" cmpT / cmpT2 (above the top copper) and cmpB / cmpB2 (below the bottom copper) are not board "
                      "layers: they hold the parts. The solder on each pad fills both (two cells high); the "
                      "part's body (a block carrying its impedance) sits in cmpT2 / cmpB2 between the pads, with "
                      "air in cmpT / cmpB beneath it, so the part touches the board only through its pads."
                      if any(L[0].startswith("cmp") for L in st) else "")
                   + "</p>")
        if case.get("components"):
            from .components import describe
            out.append("<h3>Components</h3><table><tr><th>Name</th><th>Model</th><th>Nets</th><th>Side</th></tr>"
                       + "".join(f"<tr><td>{_e(c['name'])}</td><td>{_e(describe(c['model']))}</td>"
                                 f"<td>{_e(' / '.join(c.get('nets', [])))}</td><td>{_e(c.get('side', ''))}</td></tr>"
                                 for c in case["components"]) + "</table>")
    # ---- excitation
    if "excitation" in on and d["f0"]:
        info = excitation_figures(d, build)
        if info:
            out.append("<section class='big'></section><h2>Excitation current</h2>")
            cap = ("One period of the imported current (grey, the first period of the window the app analysed) and the "
                   "current the field solve uses: the sum of the solved harmonics.")
            for nm, e in info.items():
                if e["has_input"]:
                    cap += (f" {_e(nm)}: input {e['rms_in']:.4g} A rms, {e['peak_in']:.4g} A peak; solved "
                            f"{e['rms_solved']:.4g} A rms, {e['peak_solved']:.4g} A peak.")
            env = s.get("envelope")
            if env:
                cap += (" Whole record: the period shown is the crest period; the field solve used every harmonic at "
                        "its rms over the record (the crest amplitude divided by its crest factor, about 1.41 for a "
                        "half-sine envelope).")
            out.append(fig(os.path.join(build, "excitation_waveform.png"), cap))
            if env and os.path.exists(os.path.join(op, "envelope_loss.png")):
                ratio = env["crest_to_avg"]
                out.append(fig(os.path.join(op, "envelope_loss.png"),
                               f"Loss of every switching period over the record (top) and the rms of the input current "
                               f"per period (bottom). Average {env['copper_loss_avg_W'] * 1e3:.4g} mW, crest "
                               f"{env['copper_loss_max_W'] * 1e3:.4g} mW ({ratio:.3g} x). Analysing only the crest "
                               f"periods would overstate the average loss, and the temperature rise, by that factor. "
                               f"Numbers in envelope_loss.csv."
                               + coherence_note(env)))
            out.append(fig(os.path.join(build, "excitation_spectrum.png"),
                           "Harmonic amplitudes, log scale. Coloured: the harmonics solved, "
                           + ("in the crest period (the solve used each one divided by its crest factor: its rms over "
                              "the record). " if env else "at the amplitudes used. ")
                           + "Grey: the FFT of the period shown above (harmonics not solved). DC is not shown."))
    # ---- harmonics
    if "harmonics" in on:
        single = d["single"]
        hdr = ("<tr><th>Frequency</th>" + (f"<th class='n'>I {_e(d['driven'][0]['label'])} (A pk)</th>" if single else "")
               + "<th class='n'>Copper (mW)</th><th class='n'>Components (mW)</th><th class='n'>Share</th>"
               + ("<th class='n'>R (m&Omega;)</th><th class='n'>L (nH)</th>" if single else "")
               + "<th class='n'>Power balance</th><th>Solver</th></tr>")
        body = ""
        for r in rows:
            ip = r["ipk"].get(d["driven"][0]["label"], r["ipk"].get(d["driven"][0]["name"], 0.0)) if single else 0
            body += (f"<tr><td>{_hname(r)}</td>" + (f"<td class='n'>{ip:.4g}</td>" if single else "")
                     + f"<td class='n'>{r['cu']:.4g}</td><td class='n'>{r['comp']:.4g}</td>"
                     f"<td class='n'>{100 * r['cu'] / sx:.1f} %</td>"
                     + ((f"<td class='n'>{r['R']:.4g}</td>" if r.get("R") is not None else "<td></td>")
                        + (f"<td class='n'>{r['L']:.4g}</td>" if r.get("L") is not None else "<td></td>") if single else "")
                     + f"<td class='n'>{r['bal']:.3f} %</td><td>{'ill-conditioned' if r['cond_warn'] else ('ok' if r['ok'] else 'NOT CONVERGED')}</td></tr>")
        body += (f"<tr class='tot'><td>Total</td>" + (f"<td class='n'>{d['i_rms']:.4g} rms</td>" if single else "")
                 + f"<td class='n'>{d['total']:.4g}</td><td class='n'>{d['comp_total']:.4g}</td><td class='n'>100 %</td>"
                 + (f"<td class='n'>{d['R_eff']:.4g} eff.</td><td></td>" if single else "")
                 + f"<td class='n'>{100 * (d['fed'] / (d['total'] + d['comp_block']) - 1):.3f} %</td><td></td></tr>")
        out.append("<h2>Loss per harmonic</h2><table>" + hdr + body + "</table>"
                   "<p class='small'>Power balance = (power fed in &minus; everything dissipated in the solve) / power fed "
                   "in; it should be about 0 %. "
                   + ("Components: each part's ESR &times; its current." if d["comp_total"] > 1e-6 else "")
                   + (" (Earlier runs: the balance used that ESR loss, not what the component blocks dissipate.) "
                      if d["comp_total"] > 1e-6 and not d["bal_solver"] else " ")
                   + ("R = 2P / I<sub>pk</sub><sup>2</sup> (copper + components); L = the partial inductance seen between "
                      "the terminals, which depends on the return path." if single else "") + "</p>")
    # ---- layers
    if "layers" in on and lay:
        def thick(n):
            key = n.split()[0]
            return f"{d['cu_thick'][key] * 1e3:.0f} &micro;m" if key in d["cu_thick"] else ""
        out.append("<h2>Loss by layer</h2><table><tr><th>Layer</th><th class='n'>Copper</th><th class='n'>Loss (mW)</th>"
                   "<th class='n'>Share</th></tr>" + "".join(
                       f"<tr><td>{_lname(n)}</td><td class='n'>{thick(n)}</td><td class='n'>{lay[n]:.1f}</td>"
                       f"<td class='n'>{100 * lay[n] / d['total']:.1f} %</td></tr>" for n in order)
                   + f"<tr class='tot'><td>Total</td><td></td><td class='n'>{d['total']:.1f}</td>"
                   "<td class='n'>100 %</td></tr></table>")
    if "loss_map" in on:
        out.append(fig(os.path.join(op, "loss_map_layers.png"),
                       "Loss per board area on each copper layer (mW/mm&sup2;, summed over the layer thickness), one shared "
                       "colour scale clipped at the 99.5th percentile; near-white copper carries little loss."))
    if "profile" in on:
        extra = (f" Half of the loss lies beyond s = {d['prof']['half_s']:.0f} mm; the peak is {d['prof']['peak']:.3g} mW/mm "
                 f"at s &asymp; {d['prof']['peak_s']:.0f} mm.") if d["prof"] else ""
        out.append(fig(os.path.join(op, "loss_profile.png"),
                       "Right: loss per mm along the straight line from the driven terminal (s = 0) to the reference "
                       "terminal, in 0.5 mm bins, per layer and in total. Every cell is projected onto that line, so s is "
                       "not the length along a bent trace. Left: where each s lies on the board; the dashed lines join "
                       "points of equal s, and the shaded strip (also shaded on the right) is the bin with the peak."
                       + extra))
    # ---- current density
    if "current_density" in on:
        out.append("<h2>Current density</h2><table><tr><th>Where</th><th class='n'>rms</th><th class='n'>peak</th><th>At (mm)</th></tr>"
                   f"<tr><td>Board copper (not in via barrels or terminal pads)</td><td class='n'>{s['J_rms_max_A_per_mm2']:.0f} A/mm&sup2;</td>"
                   f"<td class='n'>{(s.get('J_peak_max_A_per_mm2') or float('nan')):.0f} A/mm&sup2;</td>"
                   f"<td>({s['J_rms_max_at_mm'][0]:.2f}, {s['J_rms_max_at_mm'][1]:.2f})</td></tr>"
                   + (f"<tr><td>Via barrel plating</td><td class='n'>{s['J_rms_max_barrel_A_per_mm2']:.0f} A/mm&sup2;</td><td></td>"
                      f"<td>({s['J_rms_max_barrel_at_mm'][0]:.2f}, {s['J_rms_max_barrel_at_mm'][1]:.2f})</td></tr>"
                      if s.get("J_rms_max_barrel_A_per_mm2") is not None else "")
                   + "</table><p class='small'>At a sharp inner corner the current density has no converged value: it rises "
                   "as the grid is refined. Read the maximum as where the hottest spot is.</p>")
    # ---- voltage
    if "voltage" in on:
        out.append("<h2>Voltages</h2><table><tr><th>Terminal</th><th class='n'>V rms (mV)</th><th class='n'>I rms (A)</th>"
                   "<th class='n'>I peak (A)</th></tr>" + "".join(
                       f"<tr><td>{_e(d['label'].get(t['name'], t['name']))}</td><td class='n'>{t['V_rms'] * 1e3:.4g}</td>"
                       f"<td class='n'>{t['I_rms']:.4g}</td><td class='n'>{t['I_peak']:.4g}</td></tr>" for t in s["terminals"])
                   + "</table><p class='small'>Voltages are relative to the 0 V reference and include the partial "
                   "inductance of the copper, which depends on the return path"
                   + (f". The resistive part is {d['ir_drop']:.3g} mV rms" if d["ir_drop"] is not None else "") + ".</p>")
    # ---- loop inductances (board model run of the project)
    if "loops" in on:
        out.append(loops_html(d.get("loops")))
    # ---- components
    if "components" in on and d["comps"]:
        keys = list(d["comps"][0].keys())
        out.append("<h2>Components</h2><table><tr>" + "".join(f"<th>{_e(k.replace('_', ' '))}</th>" for k in keys) + "</tr>"
                   + "".join("<tr>" + "".join(f"<td>{_e(r[k])}</td>" for k in keys) + "</tr>" for r in d["comps"])
                   + "</table>")
        for k, t in enumerate(s.get("component_curves") or []):
            png = cap_figure(d, t, os.path.join(build, f"capacitor_{k}.png"))
            out.append(f"<h3>Capacitor data used: {_e(t['part'] or 'CSV curves')}</h3><p>Parts {_e(', '.join(t['names']))}, at a "
                       f"DC bias of {t['dc_bias']:g} V and {t['temp_c']:g} &deg;C"
                       + (f"; self-resonance {t['srf'] / 1e6:.3g} MHz" if t["srf"] else "") + ".</p>"
                       + (fig(png, f"Capacitor {_e(t['part'] or '')} at {t['dc_bias']:g} V and {t['temp_c']:g} &deg;C "
                                   f"(part {_e(t['names'][0])}): |Z| and ESR from the measured curves, the dots at the "
                                   "harmonics solved; ESL derived from them (dashed where |Z| is too capacitive to read "
                                   "it); C over DC bias and temperature from the files, the red dot is the value used.")
                          if png else "")
                       + "<table><tr><th class='n'>Harmonic</th><th class='n'>f (kHz)</th><th class='n'>ESR (m&Omega;)</th>"
                       "<th class='n'>C (nF)</th><th class='n'>ESL (nH)</th><th class='n'>X (m&Omega;)</th>"
                       "<th class='n'>|Z| (m&Omega;)</th></tr>"
                       + "".join(f"<tr><td class='n'>{format(f / d['f0'], '.0f') if d['f0'] else ''}</td><td class='n'>{f / 1e3:.5g}</td>"
                                 f"<td class='n'>{r * 1e3:.3f}</td><td class='n'>{c * 1e9:.1f}</td><td class='n'>{l * 1e9:.2f}</td>"
                                 f"<td class='n'>{x * 1e3:.2f}</td><td class='n'>{z * 1e3:.2f}</td></tr>"
                                 for f, r, c, l, x, z in t["rows"]) + "</table><p class='small'>"
                       + (f"ESL is resolved from the data above {t['esl_from'] / 1e3:.0f} kHz and held constant below, where it is too "
                          f"small a part of |Z| to be read; ESR and X are the data's at every frequency. " if t.get("esl_from") else "")
                       + " ".join(_e(n) for n in t["notes"]) + " Data: " + _e("; ".join(t["files"])) + ".</p>")
    # ---- comparison
    if "comparison" in on and compare:
        runs = [d] + compare
        def lab(x):
            return f"{_e(x['name'])}<br><span class='small'>{x['cell']:g} mm, {x['temp']:g} &deg;C</span>"
        def row(name, f, fmt="{:.1f}", cls=""):
            vals = []
            for x in runs:
                try:
                    v = f(x)
                    vals.append("" if v is None else fmt.format(v))
                except (KeyError, StopIteration, TypeError, IndexError):
                    vals.append("")
            return f"<tr{cls}><td>{name}</td>" + "".join(f"<td class='n'>{v}</td>" for v in vals) + "</tr>"
        names = list(dict.fromkeys(n for x in runs for n in x["layers"]))
        names = [n for n in names if n != "via columns"] + (["via columns"] if "via columns" in names else [])
        ks = sorted({r["k"] for x in runs for r in x["rows"] if not r["dc"]})
        out.append("<section class='big'></section><h2>Comparison</h2><table><tr><th></th>"
                   + "".join(f"<th class='n'>{lab(x)}</th>" for x in runs) + "</tr>"
                   + row("Copper loss (mW)", lambda x: x["total"], cls=" class='tot'")
                   + row("Change vs this run", lambda x: None if x is d else 100 * (x["total"] / d["total"] - 1), "{:+.1f} %")
                   + "".join(row(f"{_ord(k)} harmonic (mW)", lambda x, k=k: next(r["cu"] for r in x["rows"] if r["k"] == k and not r["dc"]))
                             for k in ks)
                   + "".join(row(f"{_lname(n)} (mW)", lambda x, n=n: x["layers"].get(n)) for n in names)
                   + row("Effective R (m&Omega;)", lambda x: x["R_eff"], "{:.4g}")
                   + row("Max J board copper (A/mm&sup2; rms)", lambda x: x["s"]["J_rms_max_A_per_mm2"], "{:.0f}")
                   + row("Resistive drop (mV rms)", lambda x: x["ir_drop"], "{:.3g}")
                   + row("Copper thickness (&micro;m): " + ", ".join(f"L{i + 1}" for i in range(d["n_cu"])),
                         lambda x: ", ".join(f"{v * 1e3:.0f}" for v in x["cu_thick"].values()), "{}")
                   + "</table><p class='small'>The runs are compared as they are: check that the currents, terminals and "
                   "nets are the same before reading a difference as the effect of one change.</p>")
    # ---- thermal
    if "thermal" in on and d.get("thermal_stale"):
        out.append("<p class='small'>Thermal case(s) " + ", ".join(f"<code>{_e(c)}</code>" for c in d["thermal_stale"])
                   + " left out: computed before the parts' own loss was handled (it was placed as point sources in "
                   "the dielectric above and below the board); run them again.</p>")
    if "thermal" in on and d.get("thermal"):
        def cooling(t):
            st = t["settings"]
            sides = [n for n, k in (("top", "cool_top"), ("bottom", "cool_bottom"), ("edges", "cool_edges")) if st.get(k)]
            air = (f"air {st['air_speed_m_s']:g} m/s towards {st.get('air_dir', '+x')}" if st.get("air_speed_m_s")
                   else "still air")
            c = f"{air} ({', '.join(sides) or 'none'}), {st['orientation']}, &epsilon; {st['emissivity']:g}"
            if st.get("heatsink"):
                reg = st.get("hs_region_mm") or []
                c += (f"; heatsink on the {st['hs_side']}"
                      + (f" under {reg[2] - reg[0]:.0f} &times; {reg[3] - reg[1]:.0f} mm" if len(reg) == 4 else " (whole side)")
                      + f", {st['hs_r_value']:g} {'K/W' if st['hs_r_mode'] == 'total' else 'K&middot;cm&sup2;/W'}"
                      + f" to {st['hs_temp_c'] if st['hs_temp_c'] is not None else st['t_amb_c']:g} &deg;C")
            return c

        def _w(x):
            return f"{x * 1e3:.3g} mW" if x < 1.0 else f"{x:.3g} W"

        def parts(t):
            p_op, p_other = t.get("parts_loss_W") or 0.0, t.get("other_sources_W") or 0.0
            if not p_op and not p_other:
                return "&mdash;"
            if t.get("parts"):
                n_other = sum(1 for p in t["parts"] if p.get("source") == "given")
                bits = []
                if p_op:
                    bits.append(f"{_w(p_op)} of the operating point in {len(t['parts']) - n_other} part bodies")
                if p_other:
                    bits.append(f"{_w(p_other)} of other heat sources in {n_other} bodies")
                return (" + ".join(bits) + f" on their pads ({t['q_out_by'].get('bodies', 0) * 1e3:.0f} mW from "
                        f"the bodies to the air)")
            return (_w(p_op + p_other) + ", " + ("into the board under the leads" if t.get("parts_heat_W")
                                                 else "left out"))

        def scope(th):
            other = [t for t in th if t.get("other_sources_W")]
            if not other:
                return ("from this operating point's loss alone (Elmer HeatSolver over the whole board: copper of "
                        "all nets, plated holes, natural convection and radiation on the surfaces). Other heat "
                        "sources on the board are not included.")
            src = "; ".join(f"<code>{_e(t['case'])}</code>: {_e(t['settings'].get('other_sources', ''))} (W)"
                            for t in other)
            return ("from this operating point's loss plus the other heat sources given in the thermal settings ("
                    + src + ": e.g. switches and magnetics, each placed as a body on its pads from the netlist), "
                    "with Elmer HeatSolver over the whole board: copper of all nets, plated holes, natural "
                    "convection and radiation on the surfaces.")
        th = d["thermal"]
        out.append("<div class='keep'><h2>Board temperature</h2><p>Steady state, " + scope(th) + " <i>Parts</i>: the loss of the "
                   "parts placed in the operating point (component blocks with their leads, e.g. capacitor ESR), the "
                   "other heat sources, and where it went in the thermal model.</p>"
                   "<table><tr><th>Case</th><th>Cooling</th><th>Parts</th><th>Ambient</th><th>Hottest</th><th>Net copper mean</th>"
                   "<th>Board mean</th><th>Heat out: air / heatsink</th><th>Balance</th></tr>"
                   + "".join(
                       f"<tr><td><code>{_e(t['case'])}</code></td><td>{cooling(t)}</td><td>{parts(t)}</td><td>{t['t_amb_c']:g} &deg;C</td>"
                       f"<td><b>{t['t_max_c']:.1f} &deg;C</b>" + (f" (L{t['t_max_layer']})" if t.get("t_max_layer") else "")
                       + f"</td><td>{t['t_net_mean_c']:.1f} &deg;C</td><td>{t['t_board_mean_c']:.1f} &deg;C</td>"
                       f"<td>{(t['q_out_W'] - t['q_out_by']['heatsink']) * 1e3:.0f} / {t['q_out_by']['heatsink'] * 1e3:.0f} mW</td>"
                       f"<td>{100 * (t['q_out_W'] / t['q_gen_W'] - 1):+.1f} %</td></tr>" for t in th)
                   + "</table></div>")
        for t in th:
            if abs(t["t_net_mean_c"] - t["t_op_c"]) > 10:
                out.append(f"<p class='small'><b>{_e(t['case'])}:</b> the copper runs at about {t['t_net_mean_c']:.0f} &deg;C, "
                           f"the losses were solved at {t['t_op_c']:g} &deg;C. Solve the operating point again at about "
                           f"{t['t_net_mean_c']:.0f} &deg;C for a consistent loss.</p>")
            out.append(fig(os.path.join(t["dir"], "temperature_layers.png"),
                           f"Temperature of every copper layer around the net, case <code>{_e(t['case'])}</code>."))
            if t.get("parts"):
                out.append(part_table(t))
            if t.get("electrothermal"):
                out.append(et_table(t))
    # ---- checks
    if "checks" in on:
        bad = [r for r in rows if not r["ok"]]
        cw = [r for r in rows if r["cond_warn"]]
        out.append("<h2>Accuracy checks</h2><ul>"
                   f"<li>Power balance (power fed in against everything dissipated in the solve): worst "
                   f"{d['bal_max']:.3f} % over the AC harmonics"
                   + (" &mdash; fine." if d["bal_max"] < 0.5 else " &mdash; <b>more than 0.5 %: check the terminals.</b>")
                   + ("" if d["bal_solver"] or d["comp_total"] <= 1e-6 else
                      " (This run's summary compares with each part's ESR loss instead of the blocks' dissipation, so "
                      "with components the figure can be high although the solve is fine; post-process it again.)")
                   + "</li>"
                   + (f"<li>Components: {d['comp_total'] / 1e3:.3f} W from each part's ESR and current (the figure "
                      f"reported), {d['comp_block'] / 1e3:.3f} W dissipated by the component blocks in the solve "
                      f"({100 * (d['comp_block'] / d['comp_total'] - 1):+.1f} %). The difference is current circulating "
                      f"across the wide blocks at high frequency (op_report.txt lists both per harmonic).</li>"
                      if d["bal_solver"] and d["comp_total"] > 1e-6
                      and abs(d["comp_block"] / d["comp_total"] - 1) > 0.01 else "")
                   + (f"<li><b>Not converged:</b> {', '.join(_hname(r) for r in bad)}.</li>" if bad else "")
                   + (f"<li>Ill-conditioned matrix (converged; trust it if the balance is about 0 %): "
                      f"{', '.join(_hname(r) for r in cw)}.</li>" if cw else "")
                   + omitted_note(d["s"])
                   + "".join(f"<li>{ {'warning': '<b>Warning:</b> ', 'check': '<b>Check:</b> '}.get(lv, '')}{_e(tx)}</li>"
                             for lv, tx in sorted(d.get("refcheck") or [], key=lambda it: it[0] != "warning"))
                   + "".join(f"<li>{_e(n)}</li>" for n in d["notes"])
                   + "<li>A finer grid (smaller cell) is the check on the grid: run it and compare (Comparison section).</li></ul>")
    # ---- limitations
    if "limitations" in on:
        out.append("<h2>Limitations</h2><ul>"
                   f"<li>Only the nets {_e(nets)} are meshed. Eddy currents in other copper and the field of a return "
                   "conductor that is not meshed are not included.</li>"
                   + (f"<li>The losses are solved with every copper voxel at the board temperature of an earlier "
                      f"thermal result ({d['s']['temp_map']['t_min_c']:.0f} .. {d['s']['temp_map']['t_max_c']:.0f} "
                      f"&deg;C, electro-thermal step).</li>" if d["s"].get("temp_map") else
                      f"<li>The losses are solved with all copper at one temperature ({d['temp']:g} &deg;C)"
                      + ("; the thermal cases scale them with the local copper temperature (Extract &gt; "
                         "Electro-thermal solves them again at the board temperature).</li>" if d.get("thermal")
                         else "; the loss is not coupled to a thermal solution.</li>"))
                   + "<li>Inductance is partial inductance: voltages depend on the return path.</li>"
                   "<li>Current crowding at copper edges is resolved only up to the frequency given in the solver notes; "
                   "above it the loss is underestimated.</li>"
                   "<li>A driven terminal on several pads imposes its split between the pads; only the 0 V reference "
                   "solves its split.</li></ul>")
    # ---- files
    if "files" in on:
        rd = os.path.basename(op_results_dir(d["folder"]))
        files = [(f"{rd}\\op_report.txt", "the solver report"), (f"{rd}\\loss_by_layer.csv", "loss per layer"),
                 (f"{rd}\\loss_map_layers.png / .csv", "loss map per layer"),
                 (f"{rd}\\loss_profile.png / .csv", "loss along the path, with the cumulative loss"),
                 (f"{rd}\\combined.vtu", "ParaView: loss_W_per_mm3, J_rms_A_per_mm2, J_rms_real_A_per_mm2, Vdrop_rms_mV"),
                 (f"{rd}\\components.csv", "component currents and losses")]
        files += [(os.path.relpath(os.path.join(x["dir"], "thermal_report.txt"), d["folder"]),
                   f"board temperature, case {x['case']}: report, maps, thermal_grid.vtr for ParaView")
                  for x in d.get("thermal", [])]
        out.append(f"<div class='keep'><h2>Files</h2><p>Folder <code>{_e(d['folder'])}</code>:</p><table><tr><th>File</th><th>Content</th></tr>"
                   + "".join(f"<tr><td><code>{_e(f)}</code></td><td>{_e(t)}</td></tr>" for f, t in files
                             if os.path.exists(os.path.join(d["folder"], f.split(" ")[0])))
                   + "</table></div>")
    return ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>" + _e(title) + "</title><style>" + CSS
            + "</style></head><body>" + "\n".join(out) + "</body></html>")


def loops_html(ld) -> str:
    """The 'Loop inductances' section from app.loops (the project's newest board model run)."""
    from . import loops
    h = "<div class='keep'><h2>Loop inductances</h2>"
    if not ld:
        return (h + "<p>No board model run in the project. <i>SPICE &gt; Board Model for QSpice</i> gives the hot loop, "
                "the gate loops and the common-source inductance ('Compact model only' is enough for them).</p></div>")
    if "error" in ld:
        return h + f"<p>Not computed: {_e(ld['error'])}</p></div>"
    r, f = ld["r"], ld["r"]["freqs"]
    fh, fl = max(f), min(f)
    rows = r["loops"] + r["parallel"]
    body = "".join(
        f"<tr><td>{_e(x['name'])}</td><td class='n'>{loops._at(x['L'], f, fh) * 1e9:.3f}</td>"
        f"<td class='n'>{loops._at(x['L'], f, fl) * 1e9:.3f}</td><td class='n'>{loops._at(x['R'], f, fl) * 1e3:.3f}</td>"
        f"<td class='small'>{_e(x.get('about', ''))}</td></tr>" for x in rows)
    body += "".join(
        f"<tr><td>Common-source inductance {_e(c['switch'])}</td><td class='n'>{loops._at(c['M'], f, fh) * 1e9:.3f}</td>"
        f"<td class='n'>{loops._at(c['M'], f, fl) * 1e9:.3f}</td><td></td><td class='small'>mutual of "
        f"{_e(c['gate'])} and {_e(c['power'])}</td></tr>" for c in r["common_source"])
    miss = "" if any(x["kind"] == "gate" for x in r["loops"]) else f"<p class='small'>{_e(loops.missing_text(ld['case']))}</p>"
    return (h + f"<p>From the board model run <code>{_e(ld['run'])}</code> ({ld['when']}; its own grid and settings, not "
            f"necessarily this run's). Copper only: the parts' own inductance (a capacitor's ESL, a switch package) is "
            f"not in them. L at {fh:.3g} Hz is what a switching edge sees.</p>"
            + (f"<table><tr><th>Loop</th><th class='n'>L (nH) at {fh:.3g} Hz</th><th class='n'>L (nH) at {fl:.3g} Hz</th>"
               f"<th class='n'>R (m&Omega;) at {fl:.3g} Hz</th><th>Path (copper from &rarr; to | ...)</th></tr>{body}</table>"
               if rows else "<p>No half bridge (two switches with the source of one on the drain net of the other, and "
               "capacitors across them) was found among the board model's pins.</p>")
            + miss + "<p class='small'>Common-source inductance: the mutual inductance of a switch's commutation loop and "
            "its gate loop, both in the conducting direction; positive when they share the source copper. "
            "L<sub>cs</sub>&middot;di/dt is the voltage the power loop induces in the gate loop against the drive.</p></div>")


def omitted_note(s: dict) -> str:
    """<li> with the estimated loss of the harmonics that were not solved (runs from this version on)."""
    om = s.get("omitted_harmonics")
    if not om:
        return ""
    tot = s["copper_loss_W"] + s["component_loss_W"]
    ins = om.get("copper_inside_W", 0.0) + om.get("components_inside_W", 0.0)
    abv = om.get("copper_above_W", 0.0) + om.get("components_above_W", 0.0)
    return (f"<li>Harmonics not solved: {om['n']} ({om['f_min'] / 1e3:.4g} kHz to {om['f_max'] / 1e6:.4g} MHz). "
            f"From the loss per A&sup2; of the solved harmonics: about {ins * 1e3:.3g} mW between the solved ones"
            + (f" and {abv * 1e3:.3g} mW above the highest solved ({om['f_solved_max'] / 1e6:.4g} MHz; rough, "
               f"resonances there are not known)" if om.get("n_above") else "")
            + f", together {100 * (ins + abv) / tot if tot > 0 else 0:.2g} % of the loss, not included in it.</li>")


def coherence_note(env: dict) -> str:
    """One sentence on the currents that do not keep one ratio over the envelope (loss-weighted)."""
    if env.get("coherence_min", 1) >= 0.99:
        return ""
    sh = env.get("incoherent_share")
    if sh is None:
        return (f" The terminal currents do not keep one ratio over the envelope (coherence "
                f"{env['coherence_min']:.3f}): approximate.")
    return (f" The terminal currents do not keep one ratio over the envelope (lowest coherence "
            f"{env['coherence_min']:.3f}, harmonic {env.get('coherence_worst_k')}); weighted by each harmonic's loss "
            f"the part left out is about {env['incoherent_loss_W'] * 1e3:.3g} mW ({100 * sh:.2g} %)"
            + (": approximate." if sh > 0.02 else ", negligible."))


def et_table(t: dict) -> str:
    """The steps of the electro-thermal loop recorded in a thermal case."""
    e = t["electrothermal"]
    rows = "".join(
        f"<tr><td>{k}</td><td><code>{_e(os.path.basename(r.get('op', '')))}</code></td>"
        f"<td>{(r.get('copper_W') or 0):.3f}</td><td>{(r.get('parts_W') or 0):.3f}</td><td>{r['t_max_c']:.1f}</td>"
        f"<td>{r['t_net_mean_c']:.1f}</td><td>"
        + (f"{_e(r.get('part_max') or '')} {r['part_max_c']:.1f}" if r.get("part_max_c") is not None else "&mdash;")
        + "</td></tr>" for k, r in enumerate(e["steps"]))
    return ("<div class='keep'><p><b>Electro-thermal steps</b> (step 0: the losses at one copper temperature; each "
            "next step: the losses solved again with every copper voxel at the board temperature of the step "
            "before, the parts at their own temperature). " + _e(e.get("status", "")) + "</p>"
            "<table><tr><th>Step</th><th>Loss run</th><th>Copper (W)</th><th>Parts (W)</th><th>Hottest (&deg;C)</th>"
            "<th>Copper mean (&deg;C)</th><th>Hottest part (&deg;C)</th></tr>" + rows + "</table></div>")


def part_table(t: dict) -> str:
    """Temperatures of the part bodies of one thermal case, hottest first, with their limits."""
    rows = sorted(t["parts"], key=lambda r: -r["t_body_c"])
    over = [r for r in rows if r.get("limit_c") is not None and r["margin_k"] < 0]
    lims = [r for r in rows if r.get("limit_c") is not None]
    st = t["settings"]
    head = (f"<p><b>Part temperatures, case <code>{_e(t['case'])}</code>.</b> "
            + (f"<b style='color:#b00'>{len(over)} of {len(rows)} parts are above their limit</b> (hottest "
               f"{rows[0]['name']} {rows[0]['t_body_c']:.1f} &deg;C)." if over else
               (f"All {len(rows)} parts are within their limits." if lims else "No limits were given."))
            + "</p>")
    cells = []
    for r in rows:
        lim = f"{r['limit_c']:g}" if r.get("limit_c") is not None else "&mdash;"
        if r.get("margin_k") is None:
            mar = "<td>&mdash;</td>"
        elif r["margin_k"] < 0:
            mar = f"<td style='color:#b00'><b>{r['margin_k']:+.1f}</b></td>"
        else:
            mar = f"<td>{r['margin_k']:+.1f}</td>"
        size = f"{r['size_mm'][0]:.1f} &times; {r['size_mm'][1]:.1f} &times; {r['size_mm'][2]:.1f}"
        if r.get("size_from") == "pads":
            size += " (from the pads)"
        nm = r["name"] + (f" ({r['designator']})" if r.get("designator") and r["designator"] != r["name"] else "")
        if r.get("source") == "given":
            nm += " *"
        cells.append(f"<tr><td>{_e(nm)}</td><td>{r['side']}</td><td>{r['loss_mW']:.0f}</td>"
                     f"<td>{r['t_pads_c']:.1f}</td><td><b>{r['t_body_c']:.1f}</b></td><td>{lim}</td>{mar}"
                     f"<td>{r['to_board_mW']:.0f} / {r['to_air_mW']:.0f}</td><td>{size}</td></tr>")
    body = "".join(cells)
    note = (f"<p class='small'>Each part is a box on its pads: its own loss (ESR) heats it; heat flows to the pads "
            f"through the body (k = {st.get('part_k', 0):g} W/m/K along its length"
            + (f", {st.get('part_r_lead'):g} K/W per lead" if st.get("part_r_lead") else "")
            + f": {rows[0]['r_body_k_w']:.1f} K/W for {_e(rows[0]['name'])}) and to the air from its top and exposed "
            f"sides (a side facing a neighbour closer than the part's height counts in proportion; convection with "
            f"the board's correlations, radiation with &epsilon; {st.get('part_emissivity', 0.9):g}). The board under "
            f"a body does not see the air. Body = the body's mean temperature; the core of a part with a large loss "
            f"is a little hotter (a uniformly heated body: centre rise 1.5 &times; the mean rise). <i>To board / "
            f"to air</i>: where the part's heat goes; a negative value to the board means that the body cools "
            f"the pads (hot board, cold part). Sizes taken from the pads cover the pads' outer edges: give the "
            f"real sizes in the thermal settings for a better estimate.</p>")
    if any(r.get("source") == "given" for r in rows):
        note += ("<p class='small'>* other heat source: its power given in the thermal settings (not from the "
                 "operating point), placed on its pads from the netlist.</p>")
    return (head + "<table><tr><th>Part</th><th>Side</th><th>Loss (mW)</th><th>Pads (&deg;C)</th><th>Body (&deg;C)</th>"
            "<th>Limit (&deg;C)</th><th>Margin (K)</th><th>To board / to air (mW)</th><th>Size L &times; W &times; H (mm)</th>"
            "</tr>" + body + "</table>" + note)


def find_browsers() -> list:
    """Every Chromium browser found (Edge first); printing tries them in turn."""
    out = [p for p in BROWSERS if os.path.exists(p)]
    for n in ("msedge", "chrome", "google-chrome", "chromium"):
        p = shutil.which(n)
        if p and p not in out:
            out.append(p)
    return out


def find_browser() -> str | None:
    b = find_browsers()
    return b[0] if b else None


def print_pdf(hp: str, out_pdf: str) -> bool:
    """HTML -> PDF with a headless browser. Each browser runs in its own profile folder (otherwise, with the
    user's browser open, the call is handed to it and nothing is printed); if one writes no PDF (e.g. Edge
    half-way through an update returns at once), the next one is tried."""
    for br in find_browsers():
        prof = tempfile.mkdtemp(prefix="pcbx_print_")
        try:
            subprocess.run([br, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                            f"--user-data-dir={prof}", "--no-pdf-header-footer", "--print-to-pdf-no-header",
                            f"--print-to-pdf={out_pdf}", "file:///" + hp.replace("\\", "/")],
                           capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            shutil.rmtree(prof, ignore_errors=True)
        if os.path.exists(out_pdf) and os.path.getsize(out_pdf) > 0:
            return True
    return False


def make_report(folder: str, sections=None, compare_folders=(), title: str = "", notes: str = "",
                out_pdf: str = None) -> str:
    """Write the report; returns the PDF path (or the HTML path when no browser can print it)."""
    folder = os.path.abspath(folder)
    d = load_result(folder)
    comp = [load_result(os.path.abspath(f)) for f in compare_folders if os.path.abspath(f) != folder]
    sections = list(sections) if sections else [k for k, _ in SECTIONS]
    default_pdf, build = report_paths(folder)
    os.makedirs(build, exist_ok=True)
    page = build_html(d, sections, comp, title, notes, build)
    hp = os.path.join(build, "report.html")
    with open(hp, "w", encoding="utf-8") as fh:
        fh.write(page)
    out_pdf = os.path.abspath(out_pdf or default_pdf)
    br = find_browser()
    if not br:
        return hp
    if os.path.exists(out_pdf):
        os.remove(out_pdf)
    print_pdf(hp, out_pdf)
    if not os.path.exists(out_pdf):
        raise ReportError(f"the browser did not write the PDF; the HTML is {hp}")
    return out_pdf


def main(argv=None):
    ap = argparse.ArgumentParser(description="PDF report of an operating-point result folder")
    ap.add_argument("folder")
    ap.add_argument("--sections", default="", help="comma-separated: " + ",".join(k for k, _ in SECTIONS))
    ap.add_argument("--compare", nargs="*", default=[])
    ap.add_argument("--title", default="")
    ap.add_argument("--notes", default="")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    secs = [x.strip() for x in a.sections.split(",") if x.strip()] or None
    try:
        p = make_report(a.folder, secs, a.compare, a.title, a.notes, a.out)
    except ReportError as exc:
        print(f"REPORT ERROR: {exc}", flush=True)
        return 2
    print(f"REPORT: {p}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
