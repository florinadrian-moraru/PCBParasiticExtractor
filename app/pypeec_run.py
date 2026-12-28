"""Run one PyPEEC extraction unattended:

    python -m app.pypeec_run <case_dir> [--max-gb 12]

Reads <case_dir>/case.json (written by the application: a PeecCase), meshes, solves every sweep and
writes next to it
    Zc.mat        port impedance matrix per frequency (FastHenry's text format; input of the SPICE step)
    result.json   status, timing, peak memory, grid, notes
    fields/       (when case.json has "export_fields": true) current density and voltage per port and
                  frequency for ParaView: <port>.pvd + .vtu files + open_in_paraview.py (app.peec_fields)
An operating-point case (case.mode == "op") writes Results/ (op/ in runs made before projects) instead of Zc.mat: combined losses and maps,
per-harmonic maps, optional one-period animation ("op_frames": N in case.json), op_report.txt
(app.peec_op).
Resuming: every solved frequency is kept in <case_dir>/checkpoint/ (with the mesh) until the run has
finished. Started again on the same folder with the same case.json, the run skips the mesh and the
frequencies already there (a run stopped by hand, by the memory limit, a crash or a reboot). A changed
case.json starts afresh (the checkpoint of the other case is removed); --fresh forces that.
PyPEEC's own log goes to stdout (lines 'sweep / fNNN_eK : exit' mark progress); the application shows
it and can stop the run by killing this process. A watchdog ends the run if it passes --max-gb of
memory (a fine grid can need more RAM than the machine has)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

from .layout import op_results_dir


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("case_dir")
    ap.add_argument("--max-gb", type=float, default=12.0)
    ap.add_argument("--post-only", action="store_true",
                    help="operating point: redo the combination / maps from the kept solution (no solve)")
    ap.add_argument("--fresh", action="store_true",
                    help="ignore (and remove) the checkpoint of an earlier, interrupted run of this case")
    ap.add_argument("--frames", type=int, default=None,
                    help="with --post-only: number of animation frames over one period (stored in case.json)")
    a = ap.parse_args()
    if a.post_only:
        return post_only(a.case_dir, a.frames)
    case_path = os.path.join(a.case_dir, "case.json")
    result_path = os.path.join(a.case_dir, "result.json")
    result = dict(status="running", started=time.strftime("%Y-%m-%d %H:%M:%S"))

    def save():
        with open(result_path, "w") as fh:
            json.dump(result, fh, indent=2)

    peak = [0.0]

    def watchdog():
        import psutil
        me = psutil.Process(os.getpid())
        while True:
            try:
                gb = (me.memory_info().rss + sum(c.memory_info().rss for c in me.children(recursive=True))) / 2 ** 30
            except Exception:                                             # noqa: BLE001
                gb = 0.0
            peak[0] = max(peak[0], gb)
            if gb > a.max_gb:
                result.update(status="memory_limit", peak_gb=round(peak[0], 2),
                              message=f"stopped: the run passed {a.max_gb:g} GB of memory. Use a larger cell, "
                                      f"fewer nz_copper, or fewer ports.")
                save()
                print(f"PEEC-RUN : memory limit {a.max_gb:g} GB passed, stopping", flush=True)
                # the parallel sweeps run in worker processes: end them too, or they keep their memory after
                # this process has gone (os._exit skips every cleanup)
                try:
                    for c in me.children(recursive=True):
                        c.kill()
                except Exception:                                         # noqa: BLE001
                    pass
                os._exit(3)
            time.sleep(0.5)

    try:
        import psutil                                                     # noqa: F401
        threading.Thread(target=watchdog, daemon=True).start()
    except ImportError:
        print("PEEC-RUN : psutil not installed, no memory watchdog", flush=True)

    from .pypeec_gen import PeecBuildError, PeecCase, impedance_matrices, mesh_case, solve_case, write_zc_mat
    try:
        with open(case_path) as fh:
            meta = json.load(fh)
        case = PeecCase.from_json(meta["case"])
        n_jobs = int(meta.get("n_jobs", 0))
        save()
        ck = checkpoint_dir(a.case_dir, meta["case"], fresh=a.fresh)
        t0 = time.time()
        vox = None
        mesh_ck = os.path.join(ck, "mesh.pkl.gz")
        if os.path.exists(mesh_ck):
            try:
                import gzip
                import pickle
                with gzip.open(mesh_ck, "rb") as fh:
                    k = pickle.load(fh)
                case, vox = PeecCase.from_json(k["case"]), k["vox"]
                print("PEEC-RUN : mesh from the checkpoint (an earlier run of this case was interrupted)", flush=True)
            except Exception:                                             # noqa: BLE001
                vox = None
        if vox is None:
            print("PEEC-RUN : meshing", flush=True)
            vox = mesh_case(case)
            _dump(mesh_ck, {"case": case.to_json(), "vox": vox})
        t_mesh = time.time() - t0
        result.update(grid=case.grid, notes=case.notes, mesh_s=round(t_mesh, 1))
        save()
        print(f"PEEC-RUN : grid {case.grid['nx']} x {case.grid['ny']} x {case.grid['nz']}, "
              f"{case.grid['used']} copper voxels, {len(case.problem['sweep_solver'])} sweeps", flush=True)
        if case.grid.get("cropped_from") and meta.get("n_jobs_auto"):
            # the dialog chose the parallel solves from the uncropped grid: a smaller grid fits more of them
            from .pypeec_gen import pick_n_jobs
            nj = pick_n_jobs(case, a.max_gb)
            if nj > n_jobs:
                print(f"PEEC-RUN : smaller grid after the crop: {nj} solves in parallel (was {max(1, n_jobs)})",
                      flush=True)
                n_jobs = nj
        t0 = time.time()
        sol = solve_case(case, vox, n_jobs, checkpoint_dir=ck, log=lambda m: print(m, flush=True))
        if case.mode == "op":
            from .peec_op import op_results
            if meta.get("keep_solution", True):
                _keep(a.case_dir, case, vox, sol)
            print("PEEC-RUN : combining the harmonics (losses, maps)", flush=True)
            t1 = time.time()
            summ = op_results(case, vox["domain_def"], sol, op_results_dir(a.case_dir),
                              frames=int(meta.get("op_frames", 0)), waveform=meta.get("op_waveform"))
            bad = [r["f"] for r in summ["harmonics"] if not r["ok"]]
            iters = [int(sw["solver_status"]["n_sys_eval"]) for sw in sol["data_sweep"].values()]
            _drop_checkpoint(ck)
            result.update(status="finished", solve_s=round(t1 - t0, 1), post_s=round(time.time() - t1, 1),
                          peak_gb=round(peak[0], 2), n_sweeps=len(iters), max_iterations=max(iters),
                          finished=time.strftime("%Y-%m-%d %H:%M:%S"), not_converged_hz=bad,
                          copper_loss_W=summ["copper_loss_W"], component_loss_W=summ["component_loss_W"],
                          input_power_W=summ["input_power_W"], op_dir=os.path.basename(op_results_dir(a.case_dir)))
            save()
            print("PEEC-RUN : finished", flush=True)
            return 0
        freqs, mats = impedance_matrices(case, sol)
        write_zc_mat(os.path.join(a.case_dir, "Zc.mat"), case.port_names, freqs, mats)
        if case.grid.get("board"):                                       # board model: the QSpice subcircuit
            from .board_model import write as write_board
            try:
                bm = write_board(case, freqs, mats, a.case_dir, os.path.basename(os.path.normpath(a.case_dir)))
                result.update(board_lib=os.path.basename(bm["lib"]), board_warnings=bm["warnings"])
                print(f"PEEC-RUN : board model {bm['lib']}", flush=True)
                try:                                                      # named loop inductances
                    from .loops import report_lines, write as write_loops
                    cj = case.to_json()
                    lr = write_loops(a.case_dir, cj, freqs, mats)
                    with open(os.path.join(a.case_dir, "board_pins.txt"), "a") as fh:
                        fh.write("\n" + "\n".join(report_lines(lr, cj)) + "\n")
                    result.update(loops_nH=[[x["name"], round(float(x["L"][-1]) * 1e9, 4)]
                                            for x in lr["loops"] + lr["parallel"]])
                except Exception as exc:                                  # noqa: BLE001 - the model is written
                    result.update(loops_error=f"{type(exc).__name__}: {exc}")
            except Exception as exc:                                      # noqa: BLE001 - Zc.mat is kept
                result.update(board_error=f"{type(exc).__name__}: {exc}")
                print(f"PEEC-RUN : board model not written: {exc}", flush=True)
        if meta.get("export_fields"):
            from .peec_fields import export_fields, parse_drives
            print("PEEC-RUN : writing current-density maps for ParaView", flush=True)
            t1 = time.time()
            drives = parse_drives(meta.get("field_drives", ""), case.port_names)
            pvd = export_fields(case, vox["domain_def"], sol, os.path.join(a.case_dir, "fields"), drives)
            result.update(fields=[os.path.relpath(p, a.case_dir) for p in pvd],
                          fields_s=round(time.time() - t1, 1))
        _drop_checkpoint(ck)
        iters = [int(sw["solver_status"]["n_iter"]) for sw in sol["data_sweep"].values()]
        result.update(status="finished", solve_s=round(time.time() - t0, 1), peak_gb=round(peak[0], 2),
                      n_sweeps=len(iters), max_iterations=max(iters),
                      finished=time.strftime("%Y-%m-%d %H:%M:%S"),
                      asymmetry=max((abs(m[i, j] - m[j, i]) / max(abs(m[i, i] * m[j, j]) ** 0.5, 1e-30)
                                     for m in mats for i in range(len(m)) for j in range(i)), default=0.0))
        save()
        print("PEEC-RUN : finished", flush=True)
        return 0
    except PeecBuildError as exc:
        result.update(status="failed", message=str(exc), peak_gb=round(peak[0], 2))
        save()
        print(f"PEEC-RUN : FAILED : {exc}", flush=True)
        return 2
    except Exception as exc:                                              # noqa: BLE001
        import traceback
        result.update(status="failed", message=f"{type(exc).__name__}: {exc}", peak_gb=round(peak[0], 2),
                      traceback=traceback.format_exc())
        save()
        print(f"PEEC-RUN : FAILED : {type(exc).__name__}: {exc}", flush=True)
        return 1


def _case_key(case_json) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(case_json, sort_keys=True, default=str).encode()).hexdigest()


def checkpoint_dir(case_dir: str, case_json, fresh: bool = False) -> str:
    """<case_dir>/checkpoint, emptied when it belongs to another case (or with fresh=True)."""
    import shutil
    ck = os.path.join(case_dir, "checkpoint")
    key = _case_key(case_json)
    key_path = os.path.join(ck, "case_key.txt")
    old = None
    try:
        with open(key_path) as fh:
            old = fh.read().strip()
    except OSError:
        pass
    if os.path.isdir(ck) and (fresh or old != key):
        shutil.rmtree(ck, ignore_errors=True)
    os.makedirs(ck, exist_ok=True)
    with open(key_path, "w") as fh:
        fh.write(key)
    return ck


def checkpoint_status(case_dir: str):
    """(frequencies kept, frequencies in the case, mesh kept) of an interrupted run, or None when its
    checkpoint does not match the folder's case.json."""
    ck = os.path.join(case_dir, "checkpoint")
    try:
        with open(os.path.join(case_dir, "case.json")) as fh:
            meta = json.load(fh)
        with open(os.path.join(ck, "case_key.txt")) as fh:
            if fh.read().strip() != _case_key(meta["case"]):
                return None
    except (OSError, ValueError, KeyError):
        return None
    tags = list(meta["case"]["problem"]["sweep_solver"])
    kept = sum(os.path.exists(os.path.join(ck, f"sweep_{t}.pkl.gz")) for t in tags)
    return kept, len(tags), os.path.exists(os.path.join(ck, "mesh.pkl.gz"))


def _dump(path, obj):
    import gzip
    import pickle
    tmp = path + ".part"
    with gzip.open(tmp, "wb", compresslevel=1) as fh:
        pickle.dump(obj, fh, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, path)


def _drop_checkpoint(ck):
    import shutil
    shutil.rmtree(ck, ignore_errors=True)


def _keep(case_dir, case, vox, sol):
    """The meshed case + domain map + solution, so the operating-point results can be redone (other
    frames, other post-processing) without solving again."""
    import gzip
    import pickle
    with gzip.open(os.path.join(case_dir, "solution.pkl.gz"), "wb", compresslevel=1) as fh:
        pickle.dump({"case": case.to_json(), "domain_def": vox["domain_def"], "solution": sol}, fh,
                    protocol=pickle.HIGHEST_PROTOCOL)


def post_only(case_dir: str, frames: int = None) -> int:
    import gzip
    import pickle
    from .peec_op import op_results
    from .pypeec_gen import PeecCase
    with gzip.open(os.path.join(case_dir, "solution.pkl.gz"), "rb") as fh:
        k = pickle.load(fh)
    meta = {}
    meta_path = os.path.join(case_dir, "case.json")
    try:
        with open(meta_path) as fh:
            meta = json.load(fh)
    except OSError:
        pass
    if frames is not None:
        meta["op_frames"] = int(frames)
        if meta.get("case"):
            with open(meta_path, "w") as fh:
                json.dump(meta, fh)
    # frames are overwritten; period.pvd / waveform_dot.pvd list only the current ones (extra old frame
    # files from a larger count stay unused)
    out = op_results_dir(case_dir)
    summ = op_results(PeecCase.from_json(k["case"]), k["domain_def"], k["solution"], out,
                      frames=int(meta.get("op_frames", 0)), waveform=meta.get("op_waveform"))
    print(f"PEEC-RUN : post-processing redone: copper {summ['copper_loss_W'] * 1e3:.3f} mW", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
