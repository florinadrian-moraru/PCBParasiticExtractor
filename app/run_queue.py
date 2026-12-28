"""Run queue: loss runs, thermal cases and electro-thermal loops one after the other (e.g. overnight), each
started only when enough memory is free, with one comparison summary at the end.

    python -m app.run_queue <queue.json>

queue.json (in the project folder; the application adds the jobs):
    {"jobs": [{"id": "...", "kind": "op" | "thermal" | "electrothermal", "label": "...",
               "dir": <loss run folder> (op) | "config": <thermal config.json> (thermal) |
               "thermal": <thermal case folder> (electrothermal), "steps": 2,
               "sweep": <Sweeps\\name folder> (a run of a parameter sweep: its summary is written at the end),
               "max_gb": 16, "need_gb": 8, "status": "queued" | "running" | "done" | "failed" | "skipped",
               "started": ..., "finished": ..., "result": {...}}]}
The file is read again before every job, so jobs added while the queue runs are taken too. Jobs run one at a
time (two big solves at once would only fight for memory). Before a job the runner waits (up to an hour) until
`need_gb` of memory is available. A job that fails is marked and the queue goes on. At the end:
Reports\\queue_<date>.txt and .csv with the main numbers of every finished job.
Progress lines start with 'QUEUE :'.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _log(msg: str) -> None:
    print(f"QUEUE : {time.strftime('%H:%M:%S')} {msg}", flush=True)


def load(path: str) -> dict:
    try:
        with open(path) as fh:
            q = json.load(fh)
    except (OSError, ValueError):
        q = {}
    q.setdefault("jobs", [])
    return q


def save(path: str, q: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(q, fh, indent=1)
    os.replace(tmp, path)


def add_job(path: str, kind: str, label: str, **kw) -> dict:
    """Append a job (from the application)."""
    q = load(path)
    job = dict(id=uuid.uuid4().hex[:8], kind=kind, label=label, status="queued", added=time.strftime("%Y-%m-%d %H:%M"),
               **kw)
    q["jobs"].append(job)
    save(path, q)
    return job


def _update(path: str, jid: str, **kw) -> None:
    q = load(path)                                    # read again: the application may have added jobs
    for j in q["jobs"]:
        if j["id"] == jid:
            j.update(kw)
    save(path, q)


def _available_gb() -> float:
    try:
        import psutil
        return psutil.virtual_memory().available / 2 ** 30
    except ImportError:
        return 1e9


def _wait_memory(need: float, max_wait_s: float = 3600) -> bool:
    t0 = time.time()
    said = False
    while _available_gb() < need:
        if not said:
            _log(f"waiting for {need:g} GB of free memory ({_available_gb():.1f} GB now)")
            said = True
        if time.time() - t0 > max_wait_s:
            return False
        time.sleep(30)
    return True


def _command(job: dict) -> tuple:
    """(argv after python -u, log file)."""
    k = job["kind"]
    if k == "op":
        return ["-m", "app.pypeec_run", job["dir"], "--max-gb", f"{job.get('max_gb', 16):g}"], \
            os.path.join(job["dir"], "run.log")
    if k == "thermal":
        return ["-m", "app.thermal", job["config"]], os.path.join(os.path.dirname(job["config"]), "run.log")
    if k == "electrothermal":
        return ["-m", "app.electrothermal", job["thermal"], "--steps", str(job.get("steps", 2)),
                "--max-gb", f"{job.get('max_gb', 16):g}"], os.path.join(job["thermal"], "electrothermal_run.log")
    raise ValueError(f"unknown job kind {k}")


def _result(job: dict) -> dict:
    """The main numbers of a finished job."""
    k = job["kind"]
    try:
        if k == "op":
            with open(os.path.join(job["dir"], "result.json")) as fh:
                r = json.load(fh)
            return dict(ok=r.get("status") == "finished", copper_W=r.get("copper_loss_W"),
                        parts_W=r.get("component_loss_W"), peak_gb=r.get("peak_gb"),
                        minutes=round((r.get("mesh_s", 0) + r.get("solve_s", 0) + r.get("post_s", 0)) / 60, 1),
                        message=r.get("message", ""))
        if k == "thermal":
            from .layout import thermal_results_dir
            with open(os.path.join(thermal_results_dir(os.path.dirname(job["config"])), "thermal_summary.json")) as fh:
                s = json.load(fh)
            hot = max(s.get("parts") or [{}], key=lambda p: p.get("t_body_c", -1e9))
            return dict(ok=True, t_max_c=s["t_max_c"], t_net_mean_c=s["t_net_mean_c"],
                        part_max_c=hot.get("t_body_c"), part_max=hot.get("name"))
        if k == "electrothermal":
            from .layout import thermal_results_dir
            # the last step's folder is named in the start case's electrothermal.json (written at the end)
            ej = os.path.join(thermal_results_dir(job["thermal"]), "electrothermal.json")
            with open(ej) as fh:
                e = json.load(fh)
            last = e["steps"][-1]
            return dict(ok=True, steps=len(e["steps"]) - 1, copper_W=last.get("copper_W"), t_max_c=last.get("t_max_c"),
                        part_max_c=last.get("part_max_c"), part_max=last.get("part_max"), message=e.get("status", ""))
    except (OSError, ValueError, KeyError, IndexError) as exc:
        return dict(ok=False, message=f"no result: {exc}")
    return {}


def summary(path: str, q: dict) -> str:
    """Reports\\queue_<date>.txt / .csv with every job of this queue that ran."""
    from .layout import find_project, kind_dir
    root = find_project(os.path.dirname(path)) or os.path.dirname(path)
    out_dir = kind_dir(root, "reports") if find_project(os.path.dirname(path)) else os.path.dirname(path)
    os.makedirs(out_dir, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d_%H%M")
    ran = [j for j in q["jobs"] if j.get("status") in ("done", "failed", "skipped")]
    cols = ["label", "kind", "status", "started", "finished", "copper_W", "parts_W", "t_max_c", "t_net_mean_c",
            "part_max", "part_max_c", "steps", "peak_gb", "minutes", "message"]
    with open(os.path.join(out_dir, f"queue_{stamp}.csv"), "w") as fh:
        fh.write(",".join(cols) + "\n")
        for j in ran:
            r = j.get("result") or {}
            vals = [j.get(c, r.get(c, "")) for c in cols]
            fh.write(",".join('"' + str(v).replace('"', "'") + '"' if isinstance(v, str) else
                              ("" if v is None else f"{v:.6g}") for v in vals) + "\n")
    L = [f"Run queue {os.path.basename(path)}: {len(ran)} job(s)", ""]
    for j in ran:
        r = j.get("result") or {}
        bits = []
        if r.get("copper_W") is not None:
            bits.append(f"copper {r['copper_W']:.3f} W")
        if r.get("parts_W") is not None:
            bits.append(f"parts {r['parts_W']:.3f} W")
        if r.get("t_max_c") is not None:
            bits.append(f"hottest {r['t_max_c']:.1f} degC")
        if r.get("part_max_c") is not None:
            bits.append(f"hottest part {r.get('part_max')} {r['part_max_c']:.1f} degC")
        if r.get("steps") is not None:
            bits.append(f"{r['steps']} electro-thermal step(s)")
        L.append(f"{j['status']:7s} {j['kind']:14s} {j['label']}: " + (", ".join(bits) or r.get("message", "")))
        L.append(f"        {j.get('started', '')} -> {j.get('finished', '')}"
                 + (f"; {r['message']}" if r.get("message") and bits else ""))
    txt = os.path.join(out_dir, f"queue_{stamp}.txt")
    with open(txt, "w") as fh:
        fh.write("\n".join(L) + "\n")
    return txt


def run(path: str) -> int:
    path = os.path.abspath(path)
    lock = path + ".running"
    if os.path.exists(lock):
        try:
            with open(lock) as fh:
                pid = int(fh.read().strip() or 0)
            import psutil
            if pid and psutil.pid_exists(pid):
                _log(f"this queue is already running (process {pid})")
                return 2
        except (OSError, ValueError, ImportError):
            pass
    with open(lock, "w") as fh:
        fh.write(str(os.getpid()))
    n = 0
    try:
        # a job left 'running' by a queue that was stopped: run it again (the loss runs resume)
        q = load(path)
        for j in q["jobs"]:
            if j.get("status") == "running":
                j["status"] = "queued"
        save(path, q)
        while True:
            q = load(path)
            job = next((j for j in q["jobs"] if j.get("status") == "queued"), None)
            if job is None:
                break
            n += 1
            _log(f"job {job['label']} ({job['kind']})")
            if not _wait_memory(float(job.get("need_gb", 4))):
                _update(path, job["id"], status="skipped", finished=time.strftime("%Y-%m-%d %H:%M"),
                        result=dict(ok=False, message=f"{job.get('need_gb')} GB of memory never became free"))
                continue
            _update(path, job["id"], status="running", started=time.strftime("%Y-%m-%d %H:%M"))
            argv, log_path = _command(job)
            env = dict(os.environ, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
            with open(log_path, "a", encoding="utf-8") as lf:
                rc = subprocess.call([sys.executable, "-u"] + argv, cwd=HERE, stdout=lf, stderr=subprocess.STDOUT,
                                     env=env)
            res = _result(job)
            ok = rc == 0 and res.get("ok", False)
            _update(path, job["id"], status="done" if ok else "failed", finished=time.strftime("%Y-%m-%d %H:%M"),
                    result=dict(res, exit=rc))
            _log(f"{'done' if ok else 'FAILED'}: {job['label']} {json.dumps(res)}")
        if n:
            q = load(path)
            txt = summary(path, q)
            _log(f"all done; summary: {txt}")
            for sd in dict.fromkeys(j["sweep"] for j in q["jobs"] if j.get("sweep")):
                if os.path.isfile(os.path.join(sd, "sweep.json")):
                    try:
                        from .sweep import summarize
                        r = summarize(sd)
                        _log(f"sweep summary ({r['n_done']} run(s) finished): {os.path.join(sd, 'sweep.txt')}")
                    except Exception as exc:                 # noqa: BLE001 - the runs themselves are kept
                        _log(f"sweep summary of {sd} failed: {exc}")
        else:
            _log("nothing queued")
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)
    sys.exit(run(sys.argv[1]))
