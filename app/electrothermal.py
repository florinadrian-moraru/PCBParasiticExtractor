"""Electro-thermal loop: the losses solved again with the copper at the board temperature, until it settles.

    python -m app.electrothermal <thermal case folder> [--steps 2] [--tol-k 1.0] [--max-gb 16]

Start: a finished thermal case (app.thermal) of a finished operating point (app.pypeec_run). One step:
  1. The operating point again, in a new folder <Losses>\\<run>_ET<k>: the copper and via resistivity of every
     voxel from the last thermal result (app.temp_map); capacitors with measured curves set to "use its copper
     temperature" take their body temperature (thermal case with part bodies) or their pads' temperature.
     Same geometry, grid, currents and harmonics as the start.
  2. The thermal case again with the same settings, in <Thermal>\\<run>_ET<k>__<case>.
It stops after --steps steps, or earlier when the hottest point moved less than --tol-k and the copper loss
changed less than 1 % in the last step. The start folders are only read. Each new thermal folder gets
electrothermal.json / electrothermal.txt with the steps so far.

Why: a loss solved at one copper temperature (e.g. 65 degC) under-estimates the loss of copper that runs at
120 degC by ~20 %. The thermal case already scales the copper loss with its local temperature (same currents);
this loop also lets the current re-distribute (hot paths carry less), puts the capacitors' ESR at their own
temperature and checks that the result has settled.
Progress lines start with 'ET :' (the window follows them); the solvers' own output is passed through."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time


def _log(msg: str) -> None:
    print(f"ET : {msg}", flush=True)


def _load_thermal(tdir: str) -> dict:
    with open(os.path.join(tdir, "thermal_settings.json")) as fh:
        cfg = json.load(fh)
    from .layout import thermal_dirs
    _, res = thermal_dirs(cfg.get("out_dir") or tdir, int(cfg.get("layout", 1)))
    if not os.path.isdir(res):
        res = tdir
    with open(os.path.join(res, "thermal_summary.json")) as fh:
        summ = json.load(fh)
    return dict(cfg=cfg, res=res, summary=summ, dir=tdir)


def _unique(path: str) -> str:
    if not os.path.exists(path):
        return path
    k = 2
    while os.path.exists(f"{path}_{k}"):
        k += 1
    return f"{path}_{k}"


W_LOSS = 0.8                     # share of one step's time: losses (PyPEEC) / board temperature (Elmer)


def _progress(x: float, text: str) -> None:
    print(f"PROGRESS {min(max(x, 0.0), 1.0):.4f} {text}", flush=True)


def _run(args: list, log_path: str, span=None, n_sweeps: int = 1) -> int:
    """Run a solver step, passing its output through and into log_path; span = (start, end, label) of the
    overall progress: the thermal run's PROGRESS lines and the PEEC run's solved sweeps are mapped into it."""
    env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(log_path, "w", encoding="utf-8") as lf:
        p = subprocess.Popen([sys.executable, "-u"] + args, cwd=here, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace", env=env)
        done = 0
        for line in p.stdout:
            lf.write(line)
            if span and line.startswith("PROGRESS "):
                parts = line.rstrip().split(" ", 2)
                try:
                    _progress(span[0] + (span[1] - span[0]) * float(parts[1]),
                              f"{span[2]}: {parts[2] if len(parts) > 2 else ''}")
                except ValueError:
                    pass
                continue
            if span and "sweep /" in line and ": exit" in line:
                done += 1
                _progress(span[0] + (span[1] - span[0]) * (0.1 + 0.85 * done / max(n_sweeps, 1)),
                          f"{span[2]}: {done} of {n_sweeps} frequencies solved")
            if ": debug " not in line:
                print(line.rstrip(), flush=True)
        return p.wait()


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a or "")) == os.path.normcase(os.path.abspath(b or ""))


def _existing(parent: str, stem: str, key: str, value: str, cfg_name: str):
    """A folder <stem> or <stem>_<n> in parent made by an earlier, interrupted loop from the same input
    (its cfg_name file has key == value): the loop goes on in it instead of starting a new one."""
    if not os.path.isdir(parent):
        return None
    for nm in sorted(os.listdir(parent)):
        if nm == stem or re.fullmatch(re.escape(stem) + r"_\d+", nm):
            try:
                with open(os.path.join(parent, nm, cfg_name)) as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                continue
            v = meta.get("electrothermal", {}).get(key) if key == "thermal" else meta.get(key)
            if _same(v, value):
                return os.path.join(parent, nm)
    return None


def step_case(start_op: str, th: dict, new_op: str) -> dict:
    """case.json of the next operating point: the start case with the temperature map of thermal case th."""
    with open(os.path.join(start_op, "case.json")) as fh:
        meta = json.load(fh)
    case = meta["case"]
    layers = case["grid"]["layers"]
    os.makedirs(new_op)
    npz = os.path.join(new_op, "T_board.npz")
    src = os.path.join(th["res"], "T_stack.npz")
    if os.path.exists(src):
        shutil.copyfile(src, npz)
    else:                                                     # a case made before T_stack.npz existed
        from .temp_map import stack_from_vtr
        st = th["summary"]["settings"]
        stack_from_vtr(os.path.join(th["res"], "thermal_grid.vtr"), layers, float(st.get("dielectric_cell_mm", 0.4)), npz)
    # parts: body temperature (part bodies) else the outer copper under the part
    from .temp_map import outer_layer_temperature
    bodies = {r["name"]: r["t_body_c"] for r in th["summary"].get("parts") or []}
    parts_c, changed = {}, []
    for c in case.get("components", []):
        if c["name"] in bodies:
            t = float(bodies[c["name"]])
        else:
            x = sum(p[0] for p in c["pads"]) / len(c["pads"])
            y = sum(p[1] for p in c["pads"]) / len(c["pads"])
            t = outer_layer_temperature(npz, layers, x, y, c.get("side", "top"))
        parts_c[c["name"]] = round(t, 2)
        m = c.get("model") or {}
        if m.get("type") == "curves" and m.get("temp_auto", True):
            m["temp_c"] = round(t, 2)
            m["temp_set"] = True
            changed.append(c["name"])
    case["temp_map"] = {"npz": npz, "thermal": th["dir"], "parts_c": parts_c}
    case["notes"] = [n for n in case.get("notes", []) if not n.startswith("Copper at the board temperature")]
    if changed:
        lo, hi = min(parts_c[n] for n in changed), max(parts_c[n] for n in changed)
        case["notes"].append(f"Electro-thermal: {len(changed)} part(s) from measured curves at their own temperature "
                             f"from {os.path.basename(th['dir'])}: {lo:.1f} .. {hi:.1f} degC.")
    meta["case"] = case
    meta["electrothermal"] = {"start_op": start_op, "thermal": th["dir"]}
    for sub in ("capacitor_data",):
        if os.path.isdir(os.path.join(start_op, sub)):
            shutil.copytree(os.path.join(start_op, sub), os.path.join(new_op, sub))
    with open(os.path.join(new_op, "case.json"), "w") as fh:
        json.dump(meta, fh)
    return parts_c


def _numbers(th: dict, op_dir: str) -> dict:
    r = {}
    try:
        with open(os.path.join(op_dir, "result.json")) as fh:
            res = json.load(fh)
        r.update(copper_W=res.get("copper_loss_W"), parts_W=res.get("component_loss_W"))
    except (OSError, ValueError):
        pass
    s = th["summary"]
    hot = max(s.get("parts") or [{}], key=lambda p: p.get("t_body_c", -1e9))
    r.update(t_max_c=s["t_max_c"], t_net_mean_c=s["t_net_mean_c"], t_board_mean_c=s["t_board_mean_c"],
             part_max_c=hot.get("t_body_c"), part_max=hot.get("name"), op=op_dir, thermal=th["dir"])
    return r


def _write_summary(tdir: str, rows: list, done: str, show: bool = False) -> None:
    from .layout import thermal_dirs
    with open(os.path.join(tdir, "thermal_settings.json")) as fh:
        cfg = json.load(fh)
    _, res = thermal_dirs(cfg.get("out_dir") or tdir, int(cfg.get("layout", 1)))
    with open(os.path.join(res, "electrothermal.json"), "w") as fh:
        json.dump({"steps": rows, "status": done}, fh, indent=1)
    lines = ["Electro-thermal steps (losses at the board temperature of the previous step)", "",
             f"{'step':>4s} {'copper W':>9s} {'parts W':>8s} {'hottest C':>10s} {'copper mean C':>14s} "
             f"{'hottest part C':>15s}  folders"]
    for k, r in enumerate(rows):
        lines.append(f"{k:4d} {r.get('copper_W') or 0:9.3f} {r.get('parts_W') or 0:8.3f} {r['t_max_c']:10.1f} "
                     f"{r['t_net_mean_c']:14.1f} "
                     + (f"{r['part_max_c']:10.1f} {r['part_max']:<4s}" if r.get("part_max_c") is not None else f"{'-':>15s}")
                     + f"  {os.path.basename(r['op'])} / {os.path.basename(r['thermal'])}")
    lines += ["", done]
    with open(os.path.join(res, "electrothermal.txt"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    if show:
        for ln in lines:
            _log(ln)


def run(tdir: str, steps: int = 2, tol_k: float = 1.0, max_gb: float = 16.0) -> list:
    th = _load_thermal(os.path.abspath(tdir))
    start_dir = th["dir"]
    cfg = th["cfg"]
    start_op = os.path.abspath(cfg["op_dir"])
    if not os.path.exists(os.path.join(start_op, "case.json")):
        raise SystemExit(f"{start_op}: no case.json (the thermal case's operating point)")
    base = re.sub(r"_ET\d+(_\d+)?$", "", os.path.basename(os.path.normpath(start_op)))
    k0 = int(m.group(1)) if (m := re.search(r"_ET(\d+)", os.path.basename(start_op))) else 0
    losses_parent = os.path.dirname(os.path.normpath(start_op))
    rows = [_numbers(th, start_op)]
    _log(f"start: {os.path.basename(start_op)} / {os.path.basename(th['dir'])}: hottest {rows[0]['t_max_c']:.1f} degC, "
         f"copper {rows[0].get('copper_W') or 0:.3f} W")
    status = f"stopped after {steps} step(s) (not settled within {tol_k:g} K)"
    for k in range(k0 + 1, k0 + steps + 1):
        new_op = _existing(losses_parent, f"{base}_ET{k}", "thermal", th["dir"], "case.json")
        if new_op:
            _log(f"step {k - k0} of {steps}: going on in {os.path.basename(new_op)} (from an earlier, interrupted loop)")
        else:
            new_op = _unique(os.path.join(losses_parent, f"{base}_ET{k}"))
            _log(f"step {k - k0} of {steps}: losses at the board temperature of {os.path.basename(th['dir'])} -> "
                 f"{os.path.basename(new_op)}")
            step_case(start_op, th, new_op)
        t0 = time.time()
        a0 = (k - k0 - 1) / steps
        lab = f"step {k - k0} of {steps}, losses"
        _progress(a0, f"{lab}: meshing")
        with open(os.path.join(new_op, "case.json")) as fh:
            n_sw = len(json.load(fh)["case"]["problem"]["sweep_solver"])
        def result():
            try:
                with open(os.path.join(new_op, "result.json")) as fh:
                    return json.load(fh)
            except (OSError, ValueError):
                return {}
        res = result()
        rc = 0
        if res.get("status") != "finished":
            rc = _run(["-m", "app.pypeec_run", new_op, "--max-gb", f"{max_gb:g}"], os.path.join(new_op, "run.log"),
                      span=(a0, a0 + W_LOSS / steps, lab), n_sweeps=n_sw)
            res = result()
        if rc != 0 or res.get("status") != "finished":
            status = (f"the loss run of step {k - k0} did not finish: {res.get('status')} {res.get('message', '')}. "
                      f"Start the loop again from the same thermal case: it goes on where it stopped (the frequencies "
                      f"already solved are kept).")
            _log(status)
            break
        _log(f"losses done in {(time.time() - t0) / 60:.0f} min: copper {res['copper_loss_W']:.3f} W, parts "
             f"{res['component_loss_W']:.3f} W")
        # thermal with the same settings
        from .layout import find_project, kind_dir, safe_name
        name = cfg.get("name") or "case"
        root = find_project(new_op)
        if root:
            tparent, stem, lay = kind_dir(root, "thermal"), f"{os.path.basename(new_op)}__{safe_name(name, 'case')}", 2
        else:
            tparent, stem, lay = new_op, f"thermal_{safe_name(name, 'case')}", 1
        tnew = _existing(tparent, stem, "op_dir", new_op, "config.json") or _unique(os.path.join(tparent, stem))
        os.makedirs(tnew, exist_ok=True)
        c2 = dict(cfg, op_dir=new_op, out_dir=tnew, layout=lay, name=name)
        with open(os.path.join(tnew, "config.json"), "w") as fh:
            json.dump(c2, fh, indent=1)
        t0 = time.time()
        _log(f"step {k - k0} of {steps}: board temperature -> {os.path.basename(tnew)}")
        prev = os.path.join(tnew, "run.log")
        if os.path.exists(prev) and "THERMAL DONE" in open(prev, encoding="utf-8", errors="replace").read():
            rc = 0
            _log(f"{os.path.basename(tnew)} finished already (earlier loop): taken as it is")
        else:
            rc = _run(["-m", "app.thermal", os.path.join(tnew, "config.json")], prev,
                      span=(a0 + W_LOSS / steps, a0 + 1.0 / steps, f"step {k - k0} of {steps}, board temperature"))
        if rc != 0:
            status = f"the thermal run of step {k - k0} failed (see {os.path.join(tnew, 'run.log')})"
            _log(status)
            break
        th = _load_thermal(tnew)
        rows.append(_numbers(th, new_op))
        a, b = rows[-2], rows[-1]
        dt = b["t_max_c"] - a["t_max_c"]
        dl = ((b.get("copper_W") or 0) / (a.get("copper_W") or 1) - 1) * 100
        _log(f"step {k - k0} done in {(time.time() - t0) / 60:.0f} min: hottest {b['t_max_c']:.1f} degC ({dt:+.1f} K), "
             f"copper {b.get('copper_W') or 0:.3f} W ({dl:+.1f} %)")
        _write_summary(tnew, rows, "running")
        start_op = new_op
        if abs(dt) < tol_k and abs(dl) < 1.0 and k > k0 + 1:
            status = f"settled: the hottest point moved {dt:+.2f} K and the copper loss {dl:+.2f} % in the last step"
            break
        if abs(dt) < tol_k and abs(dl) < 1.0:
            status = f"settled after one step: the hottest point moved {dt:+.2f} K, the copper loss {dl:+.2f} %"
            break
    if len(rows) > 1:
        _write_summary(th["dir"], rows, status, show=True)
        if not _same(th["dir"], start_dir):               # the start case keeps the record of its loop too
            _write_summary(start_dir, rows, status)
    _log(f"DONE : {status}")
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("thermal_case")
    ap.add_argument("--steps", type=int, default=2)
    ap.add_argument("--tol-k", type=float, default=1.0)
    ap.add_argument("--max-gb", type=float, default=16.0)
    a = ap.parse_args(argv)
    rows = run(a.thermal_case, a.steps, a.tol_k, a.max_gb)
    return 0 if len(rows) > 1 else 1


if __name__ == "__main__":
    sys.exit(main())
