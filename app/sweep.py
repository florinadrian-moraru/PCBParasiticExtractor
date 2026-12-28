"""Parameter sweeps: the same operating point or board model on variants of the board, without redrawing it.

One parameter per sweep, one run per value:
  copper      copper thickness (um) of one copper layer, the outer layers, the inner layers or all of them
  dielectric  thickness (mm) of one dielectric layer or of all of them
  remove      parts left out: each checked part on its own (one run per part) or all of them together
  temp        copper temperature (degC)

Every run is built with the settings chosen in the operating-point or board-model dialog (grid, harmonics,
frequencies), on a copy of the board with the parameter changed; the board itself is not changed. The runs go
to the project's run queue (one after the other); the sweep is recorded in Sweeps\\<name>\\sweep.json, and
when the queue has run them, summarize() writes sweep.txt, sweep.csv and sweep.png there: every run side by
side, with the change against the first. Nothing here needs Qt.

    python -m app.sweep <Sweeps\\name folder>        (the summary again, e.g. after more runs finished)
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
import time

from . import layout

PARAMS = {"copper": "Copper thickness", "dielectric": "Dielectric thickness", "remove": "Parts left out",
          "temp": "Copper temperature"}
UNITS = {"copper": "um", "dielectric": "mm", "remove": "", "temp": "degC"}
OZ_UM = 34.79                      # 1 oz/ft^2 of copper


class SweepError(Exception):
    pass


@dataclasses.dataclass
class Variant:
    tag: str                       # folder suffix
    label: str                     # shown in tables
    value: object = None           # the parameter's value (number, or text for parts)
    layers: tuple = ()             # stackup indices changed
    thickness_mm: float = None     # new thickness of those layers
    remove: tuple = ()             # part names left out
    temp_c: float = None
    base: bool = False


# ---------------------------------------------------------------- what can be changed
def copper_targets(model) -> list:
    """[(key, label, [stackup indices])] for the copper thickness."""
    cu = [i for i, l in enumerate(model.stackup) if l.kind == "copper"]
    out = [("all", "all copper layers", cu)]
    if len(cu) > 2:
        out += [("outer", "outer layers (top and bottom)", [cu[0], cu[-1]]), ("inner", "inner layers", cu[1:-1])]
    out += [(f"L{i}", f"{model.stackup[i].name} only", [i]) for i in cu]
    return out


def dielectric_targets(model) -> list:
    di = [i for i, l in enumerate(model.stackup) if l.kind != "copper"]
    out = [(f"L{i}", f"{model.stackup[i].name} only", [i]) for i in di]
    if len(di) > 1:
        out.append(("all", "all dielectric layers", di))
    return out


def parse_values(text: str) -> list:
    vals = []
    for tok in text.replace(";", ",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            vals.append(float(tok))
        except ValueError:
            raise SweepError(f"'{tok}' is not a number")
    if not vals:
        raise SweepError("Enter the values, e.g. 35, 70, 105")
    return vals


def _num(v):
    return f"{v:g}"


def make_variants(model, param: str, target: str = "", values=(), parts=(), together: bool = False,
                  include_base: bool = True, temp_c: float = 20.0) -> list:
    """The runs of a sweep (the unchanged board first, when include_base)."""
    out = []
    b = base_value(model, param, target, temp_c)
    if include_base:
        out.append(Variant("base", "as drawn", value=b, base=True))
        if isinstance(b, (int, float)):                   # the run as drawn is there already
            values = [v for v in values if abs(v - b) > 1e-9 * max(1.0, abs(b))]
    if param in ("copper", "dielectric"):
        tg = {k: (lab, idx) for k, lab, idx in (copper_targets(model) if param == "copper" else
                                                 dielectric_targets(model))}
        if target not in tg:
            raise SweepError(f"Unknown layer choice '{target}'")
        lab, idx = tg[target]
        if not idx:
            raise SweepError(f"The board has no {lab}")
        for v in values:
            if v <= 0:
                raise SweepError("A thickness must be above zero")
            mm = v / 1000 if param == "copper" else v
            unit = "um" if param == "copper" else "mm"
            name = "cu" if param == "copper" else "di"
            out.append(Variant(f"{name}_{target}_{_num(v)}{unit}".replace(".", "p"), f"{lab}: {_num(v)} {unit}",
                               value=v, layers=tuple(idx), thickness_mm=mm))
    elif param == "remove":
        names = {c.name for c in model.components}
        parts = [p for p in parts if p in names]
        if not parts:
            raise SweepError("Check the parts to leave out")
        if together:
            out.append(Variant("without_" + "_".join(parts)[:40], "without " + ", ".join(parts),
                               value="-" + ",".join(parts), remove=tuple(parts)))
        else:
            out += [Variant(f"without_{p}", f"without {p}", value=f"-{p}", remove=(p,)) for p in parts]
    elif param == "temp":
        out += [Variant(f"cu_{_num(v)}C".replace(".", "p").replace("-", "m"), f"copper at {_num(v)} degC", value=v,
                        temp_c=v) for v in values]
    else:
        raise SweepError(f"Unknown parameter '{param}'")
    tags = [v.tag for v in out]
    if len(set(tags)) != len(tags):
        raise SweepError("Two runs of the sweep are the same: remove the repeated value")
    return out


def base_value(model, param, target, temp_c):
    if param == "copper":
        idx = dict((k, i) for k, _l, i in copper_targets(model)).get(target) or []
        return round(model.stackup[idx[0]].thickness_mm * 1000, 3) if idx else None
    if param == "dielectric":
        idx = dict((k, i) for k, _l, i in dielectric_targets(model)).get(target) or []
        return round(model.stackup[idx[0]].thickness_mm, 4) if idx else None
    if param == "temp":
        return temp_c
    return "as drawn"


def same_layers_note(model, param, target) -> str:
    """A thickness sweep of several layers that are not all equal now: they all get the same value."""
    if param not in ("copper", "dielectric"):
        return ""
    tg = copper_targets(model) if param == "copper" else dielectric_targets(model)
    idx = dict((k, i) for k, _l, i in tg).get(target) or []
    th = {round(model.stackup[i].thickness_mm, 6) for i in idx}
    return ("The chosen layers are not all the same thickness now; every run gives them all the value of the run."
            if len(th) > 1 else "")


# ---------------------------------------------------------------- building the runs
def variant_model(model, v: Variant):
    """A copy of the board with the variant's change (the imported copper is shared, not copied)."""
    stack = [dataclasses.replace(l) for l in model.stackup]
    for i in v.layers:
        stack[i].thickness_mm = v.thickness_mm
        if stack[i].kind == "copper":
            stack[i].copper_weight_oz = round(v.thickness_mm * 1000 / OZ_UM, 3)
    comps = [c for c in model.components if c.name not in set(v.remove)]
    m = dataclasses.replace(model, stackup=stack, components=comps)
    cache = getattr(model, "_peec_geom_cache", None)        # the copper shapes do not change: keep them
    if cache is not None:
        try:
            m._peec_geom_cache = cache
        except AttributeError:
            pass
    m.resolve_stackup_z()
    return m


def variant_settings(s, v: Variant):
    return dataclasses.replace(s, copper_temp_c=v.temp_c) if v.temp_c is not None else s


def build(model, settings, v: Variant, op=None, board=None):
    from .pypeec_gen import build_case
    return build_case(variant_model(model, v), variant_settings(settings, v), op=op, board=board)


def sweep_dir(project_root: str, name: str) -> str:
    parent = layout.kind_dir(project_root, "sweeps")
    return os.path.join(parent, layout.unique_name(parent, name))


def new_record(name: str, kind: str, param: str, target: str = "", target_label: str = "") -> dict:
    return {"name": name, "kind": kind, "param": param, "target": target, "target_label": target_label,
            "created": time.strftime("%Y-%m-%d %H:%M"), "runs": []}


def write_record(folder: str, rec: dict) -> str:
    os.makedirs(folder, exist_ok=True)
    p = os.path.join(folder, "sweep.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, indent=1)
    return p


def list_sweeps(project_root: str) -> list:
    d = os.path.join(project_root or "", layout.FOLDERS["sweeps"])
    if not project_root or not os.path.isdir(d):
        return []
    out = [os.path.join(d, e) for e in os.listdir(d) if os.path.isfile(os.path.join(d, e, "sweep.json"))]
    return sorted(out, key=os.path.getmtime, reverse=True)


# ---------------------------------------------------------------- the summary
def _key(r):
    return r["section"], r["name"], r["unit"]


def summarize(folder: str) -> dict:
    """sweep.txt / .csv / .png from the runs of a sweep that have finished. {text, png, out_dir, n_done}"""
    from . import compare
    with open(os.path.join(folder, "sweep.json"), encoding="utf-8") as fh:
        rec = json.load(fh)
    kind = rec["kind"]
    done, missing = [], []
    for r in rec["runs"]:
        k = compare.detect(r["run"])[0] if os.path.isdir(r["run"]) else ""
        (done if k == kind else missing).append(r)
    head = [f"Parameter sweep {rec['name']}: {PARAMS.get(rec['param'], rec['param'])}"
            + (f", {rec['target_label']}" if rec.get("target_label") else ""),
            f"{compare.KIND_NAME[kind]}, built from the settings of the dialog; created {rec.get('created', '')}", ""]
    cols = [f"R{i + 1}" for i in range(len(done))]
    for c, r in zip(cols, done):
        head.append(f"  {c:4s} {r['label']:40s} {os.path.basename(r['run'])}")
    for r in missing:
        head.append(f"  --   {r['label']:40s} {os.path.basename(r['run'])}: not finished (yet)")
    head.append("")
    if not done:
        txt = "\n".join(head + ["No run of the sweep has finished yet: start the run queue (Extract > Run Queue)."])
        _write(folder, "sweep.txt", txt + "\n")
        return {"text": txt + "\n", "png": "", "out_dir": folder, "n_done": 0}
    load = compare.LOADERS[kind]
    rows_fn = {"op": compare.rows_op, "rl": compare.rows_rl}[kind]
    data = [load(r["run"]) for r in done]
    table, order = {}, []
    notes = []
    for i, d in enumerate(data):
        rows, _diffs, nt = rows_fn(data[0], d)
        notes += [n for n in nt if n not in notes]
        for row in rows:
            k = _key(row)
            if k not in table:
                table[k] = {"rel": row["rel"], "v": [None] * len(data)}
                order.append(k)
            table[k]["v"][0] = row["a"]
            table[k]["v"][i] = row["b"]
    out = list(head)
    sec = None
    for k in order:
        t = table[k]
        if k[0] != sec:
            sec = k[0]
            out += ["", sec, f"  {'':40s}" + "".join(f"{c:>19s}" for c in cols) + "  unit"]
        cells = []
        for i, v in enumerate(t["v"]):
            s = compare._num(v, k[2])
            if i and t["rel"] and v is not None and t["v"][0]:
                s += f" ({100 * (v - t['v'][0]) / abs(t['v'][0]):+.0f}%)"
            cells.append(f"{s:>19s}")
        out.append(f"  {k[1][:40]:40s}" + "".join(cells) + f"  {k[2]}")
    if notes:
        out += ["", "Notes:"] + [f"- {n}" for n in notes]
    out += ["", f"- In brackets: the change against {cols[0]} ({done[0]['label']}).",
            "- Each run is a full solve with the same settings; the copper of the board is the same in all of them, "
            "only the swept parameter differs."]
    txt = "\n".join(out) + "\n"
    _write(folder, "sweep.txt", txt)
    import csv
    with open(os.path.join(folder, "sweep.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["section", "quantity", "unit"] + [f"{c} {r['label']}" for c, r in zip(cols, done)])
        w.writerow(["parameter", PARAMS.get(rec["param"], rec["param"]), UNITS.get(rec["param"], "")]
                   + [r.get("value", "") for r in done])
        for k in order:
            w.writerow(list(k) + ["" if v is None else f"{v:.6g}" for v in table[k]["v"]])
    png = os.path.join(folder, "sweep.png")
    ok = _plot(png, kind, rec, done, table, order)
    return {"text": txt, "png": png if ok else "", "out_dir": folder, "n_done": len(done)}


def _write(folder, name, text):
    with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
        fh.write(text)


def _plot(path, kind, rec, done, table, order) -> bool:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    vals = [r.get("value") for r in done]
    numeric = rec["param"] != "remove" and all(isinstance(v, (int, float)) for v in vals)
    x = np.array(vals, float) if numeric else np.arange(len(done))
    if kind == "op":
        picks = [("Totals", "losses, total (copper + parts' ESR)"), ("Totals", "copper loss"),
                 ("Totals", "J rms, highest"), ("Totals", "voltage drop peak, highest")]
        series = [[k for k in order if k[0] == s and k[1] == n] for s, n in picks]
        series = [[k] for s in series for k in s]
    else:
        loopsec = [k for k in order if k[0].startswith("Loops") and k[0].endswith(": L")]
        if loopsec:
            last = loopsec[-1][0]
            series = [[k for k in order if k[0] == last],
                      [k for k in order if k[0] == last.replace(": L", ": common-source M")] or
                      [k for k in order if k[0] == last.replace(": L", ": R")]]
        else:
            ls = [k for k in order if k[0].endswith(": L")]
            last = ls[-1][0] if ls else ""
            series = [[k for k in order if k[0] == last][:6]]
        series = [s for s in series if s]
    if not series:
        return False
    fig, axs = plt.subplots(1, len(series), figsize=(4.2 * len(series) + 1, 4.4), squeeze=False)
    colors = ["#2a5db0", "#e8a33d", "#3a9e6f", "#b0413e", "#7a5cb0", "#5f6b7a"]
    for ax, keys in zip(axs[0], series):
        for j, k in enumerate(keys):
            y = np.array([np.nan if v is None else v for v in table[k]["v"]], float)
            ax.plot(x, y, "o-", color=colors[j % len(colors)], lw=1.8, ms=6,
                    label=k[1] if len(keys) > 1 else None)
        k0 = keys[0]
        ax.set_title((k0[0] + "\n" if len(keys) > 1 else f"{k0[1]}\n") + f"({k0[2]})", fontsize=9, loc="left")
        if len(keys) > 1:
            ax.legend(fontsize=7, frameon=False)
        ax.grid(True, color="#e3e3e3", lw=0.6)
        allv = [v for k in keys for v in table[k]["v"] if v is not None]
        if allv and min(allv) >= 0:                    # from zero: a 1 % change must not look like a cliff
            ax.set_ylim(bottom=0, top=max(allv) * 1.12 or 1)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        if numeric:
            ax.set_xlabel(f"{PARAMS[rec['param']].lower()} ({UNITS[rec['param']]})", fontsize=8)
        else:
            ax.set_xticks(x)
            ax.set_xticklabels([r["label"].replace("without ", "-") for r in done], fontsize=7, rotation=30,
                               ha="right")
        ax.tick_params(labelsize=8)
    fig.suptitle(f"Sweep {rec['name']}: {PARAMS[rec['param']]}"
                 + (f", {rec['target_label']}" if rec.get("target_label") else ""), fontsize=10, x=0.01, ha="left")
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)
    return True


def main(argv):
    if len(argv) != 1:
        print(__doc__)
        return 2
    r = summarize(argv[0])
    print(r["text"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
