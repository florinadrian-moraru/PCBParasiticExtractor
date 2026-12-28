"""Where every analysis writes its files: the board project folder and its fixed sub-folders.

A project is one folder per board (File > New Project):

    <project>\\
      project.json          the board: Gerber folder, layer mapping, netlist, stackup, ports, nets, parts
      README.txt            this layout, for whoever opens the folder
      RL_PyPEEC\\<run>\\      R, L extraction with PyPEEC: case.json, result.json, Zc.mat, fields\\
      RL_FastHenry\\<run>\\   FastHenry deck <run>.inp and its Zc.mat
      C_Elmer\\<run>\\        capacitance: board.msh, case.sif, cmatrix.txt, cmatrix_labeled.txt
      Losses\\<run>\\         operating point: case.json, solution.pkl.gz, waveform, Results\\ (losses, maps)
      Thermal\\<loss run>__<case>\\   board temperature: config.json, run.log, Elmer\\, Results\\
      SPICE\\                subcircuits (.sub)
      Compare\\<A>_vs_<B>\\   comparison of two runs: compare.txt, .csv, .png
      Sweeps\\<name>\\      parameter sweep: sweep.json (its runs), sweep.txt, .csv, .png
      Reports\\              PDF reports (<run>.pdf) and their figures (<run>_files\\)

Results written before projects existed (an operating-point folder with op\\ and thermal_<case>\\ inside)
are still read: every function here accepts both layouts. Nothing here needs Qt.
"""
from __future__ import annotations

import json
import os
import re
import time

PROJECT_FILE = "project.json"
FORMAT = 1

FOLDERS = {                       # kind -> folder name in the project
    "rl_pypeec": "RL_PyPEEC",
    "rl_fasthenry": "RL_FastHenry",
    "c_elmer": "C_Elmer",
    "losses": "Losses",
    "thermal": "Thermal",
    "spice": "SPICE",
    "emi": "EMI",
    "compare": "Compare",
    "sweeps": "Sweeps",
    "reports": "Reports",
}
RESULTS = "Results"               # inside a Losses run and a Thermal case
SOLVER = "Elmer"                  # inside a Thermal case: the solver's own files
LEGACY_OP = "op"                  # results of an operating-point run before projects

README = """This folder is a PCB Parasitic Extractor project (open project.json with File > Open Project).

project.json      the board: Gerber/drill folder, layer mapping, netlist, stackup, ports, nets, components,
                  current terminals. The geometry itself is read again from the Gerber folder.
RL_PyPEEC\\        R, L extraction with PyPEEC, one folder per run: case.json (the problem), result.json,
                  Zc.mat (impedance matrix per frequency, used by the SPICE step), fields\\ (ParaView maps)
RL_FastHenry\\     FastHenry cross-check, one folder per run: <run>.inp and the Zc.mat FastHenry writes
C_Elmer\\          capacitance with Elmer, one folder per run: board.msh, case.sif, cmatrix.txt,
                  cmatrix_labeled.txt, board\\ (ElmerGrid mesh)
Losses\\           operating point from current waveforms, one folder per run: case.json, solution.pkl.gz
                  (kept solution: maps can be redone without solving), the waveform, run.log, and
                  Results\\ (op_report.txt, op_summary.json, loss maps, combined.vtu, animation for ParaView)
Thermal\\          board temperature from the losses of a Losses run, one folder per case, named
                  <loss run>__<case>: config.json (settings, and which Losses run), run.log,
                  Elmer\\ (mesh, case.sif, elmer.log) and Results\\ (thermal_report.txt, temperature maps,
                  thermal_grid.vtr, open_in_paraview.py)
SPICE\\            subcircuits for QSpice/LTspice (.sub)
EMI\\              conducted emissions (CISPR 25), one folder per run: testbench.cir (the circuit with the
                  LISNs), testbench.qraw, emi.txt, emi_spectrum.png / .csv, emi_limits.json
Sweeps\\           parameter sweeps, one folder per sweep: sweep.json (its runs, which are in Losses\\ or
                  SPICE\\), sweep.txt, sweep.csv, sweep.png (all runs side by side)
Compare\\          comparisons of two runs of the same kind, one folder per comparison (<A>_vs_<B>):
                  compare.txt, compare.csv, compare.png, compare.json
Reports\\          PDF reports of Losses runs (<run>.pdf) and the files they are made of (<run>_files\\)

Runs are never overwritten: every run gets its own folder.
"""


# ------------------------------------------------------------------ names
def safe_name(text: str, fallback: str = "run") -> str:
    """A folder name: letters, digits, - _ . and + only; spaces become _."""
    s = re.sub(r"[^A-Za-z0-9_.+-]+", "_", (text or "").strip()).strip("._")
    return s[:80] or fallback


def unique_name(parent: str, base: str) -> str:
    """base, or base_2, base_3 ... whichever does not exist in parent yet."""
    base = safe_name(base)
    name, k = base, 1
    while os.path.exists(os.path.join(parent, name)):
        k += 1
        name = f"{base}_{k}"
    return name


def stamp() -> str:
    return time.strftime("%Y%m%d_%H%M")


# ------------------------------------------------------------------ project
def create_project(root: str, name: str = "") -> dict:
    """Create the project folder, its sub-folders, README.txt and a project.json (kept if present)."""
    os.makedirs(root, exist_ok=True)
    for sub in FOLDERS.values():
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    with open(os.path.join(root, "README.txt"), "w", encoding="utf-8") as fh:
        fh.write(README)
    path = os.path.join(root, PROJECT_FILE)
    if os.path.isfile(path):
        return load_project(root)
    data = {"format": FORMAT, "name": name or os.path.basename(os.path.normpath(root)),
            "created": time.strftime("%Y-%m-%d %H:%M")}
    save_project(root, data)
    return data


def load_project(root: str) -> dict:
    with open(os.path.join(root, PROJECT_FILE), encoding="utf-8") as fh:
        return json.load(fh)


def save_project(root: str, data: dict) -> str:
    data = dict(data, format=FORMAT, saved=time.strftime("%Y-%m-%d %H:%M"))
    path = os.path.join(root, PROJECT_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)
    return path


def find_project(path: str, levels: int = 4):
    """The project folder that holds `path` (a run folder, a file in it ...), or None."""
    p = os.path.abspath(path)
    for _ in range(levels + 1):
        if os.path.isfile(os.path.join(p, PROJECT_FILE)):
            return p
        up = os.path.dirname(p)
        if up == p:
            break
        p = up
    return None


def kind_dir(root: str, kind: str) -> str:
    d = os.path.join(root, FOLDERS[kind])
    os.makedirs(d, exist_ok=True)
    return d


def list_runs(root: str, kind: str) -> list:
    d = os.path.join(root, FOLDERS[kind])
    if not os.path.isdir(d):
        return []
    return sorted((e for e in os.listdir(d) if os.path.isdir(os.path.join(d, e))),
                  key=lambda e: os.path.getmtime(os.path.join(d, e)), reverse=True)


# ------------------------------------------------------------------ operating point (Losses)
def op_results_dir(run_dir: str) -> str:
    """Results folder of an operating-point run: Results\\ (projects) or op\\ (earlier runs).
    For a run not solved yet: Results\\."""
    for sub in (RESULTS, LEGACY_OP):
        d = os.path.join(run_dir, sub)
        if os.path.isdir(d):
            return d
    return os.path.join(run_dir, RESULTS)


def is_op_run(run_dir: str) -> bool:
    return os.path.isfile(os.path.join(op_results_dir(run_dir), "op_summary.json"))


# ------------------------------------------------------------------ thermal
def thermal_case_dir(op_dir: str, case: str) -> tuple:
    """(folder of a new thermal case, layout): in a project <project>\\Thermal\\<loss run>__<case>
    (layout 2: Elmer\\ and Results\\ inside); otherwise <op_dir>\\thermal_<case> (layout 1, flat)."""
    root = find_project(op_dir)
    if root:
        name = f"{os.path.basename(os.path.normpath(op_dir))}__{safe_name(case, 'case')}"
        return os.path.join(kind_dir(root, "thermal"), name), 2
    return os.path.join(op_dir, f"thermal_{safe_name(case, 'case')}"), 1


def thermal_dirs(case_dir: str, layout: int) -> tuple:
    """(solver folder, results folder) of a thermal case."""
    if layout >= 2:
        return os.path.join(case_dir, SOLVER), os.path.join(case_dir, RESULTS)
    return os.path.join(case_dir, "elmer"), case_dir


def thermal_results_dir(case_dir: str) -> str:
    """The folder holding thermal_report.txt of a thermal case (either layout)."""
    r = os.path.join(case_dir, RESULTS)
    return r if os.path.isfile(os.path.join(r, "thermal_report.txt")) else case_dir


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def thermal_cases_for(op_dir: str) -> list:
    """Finished thermal cases computed from this operating-point run: [(case name, results folder)],
    from the project's Thermal\\ folder and from thermal_* folders inside the run (earlier layout)."""
    out = []
    root = find_project(op_dir)
    if root and os.path.isdir(os.path.join(root, FOLDERS["thermal"])):
        tdir = os.path.join(root, FOLDERS["thermal"])
        for e in sorted(os.listdir(tdir)):
            cdir = os.path.join(tdir, e)
            res = thermal_results_dir(cdir)
            try:
                with open(os.path.join(cdir, "config.json"), encoding="utf-8") as fh:
                    used = json.load(fh).get("op_dir", "")
            except (OSError, ValueError):
                continue
            if used and _same(used, op_dir) and os.path.isfile(os.path.join(res, "thermal_summary.json")):
                out.append((e.split("__", 1)[-1], res))
    if os.path.isdir(op_dir):
        for e in sorted(os.listdir(op_dir)):
            cdir = os.path.join(op_dir, e)
            if e.startswith("thermal_") and os.path.isfile(os.path.join(cdir, "thermal_summary.json")):
                out.append((e[len("thermal_"):], cdir))
    return out


def find_thermal_cases(folder: str) -> list:
    """Thermal case folders under `folder`: the folder itself, a project, its Thermal\\ folder, or an
    operating-point run (earlier layout). [(label, case folder)]"""
    if os.path.isfile(os.path.join(thermal_results_dir(folder), "thermal_report.txt")):
        return [(os.path.basename(os.path.normpath(folder)), folder)]
    cands = []
    for base in (folder, os.path.join(folder, FOLDERS["thermal"])):
        if os.path.isdir(base):
            for e in sorted(os.listdir(base)):
                c = os.path.join(base, e)
                if os.path.isdir(c) and os.path.isfile(os.path.join(thermal_results_dir(c), "thermal_report.txt")):
                    cands.append((e, c))
    return cands


# ------------------------------------------------------------------ reports
def report_paths(op_dir: str) -> tuple:
    """(PDF, folder for its HTML and figures) of a report on an operating-point run:
    <project>\\Reports\\<run>.pdf in a project, <run>\\report.pdf otherwise."""
    root = find_project(op_dir)
    run = os.path.basename(os.path.normpath(op_dir))
    if root:
        rdir = kind_dir(root, "reports")
        return os.path.join(rdir, f"{run}.pdf"), os.path.join(rdir, f"{run}_files")
    return os.path.join(op_dir, "report.pdf"), os.path.join(op_dir, "report_build")
