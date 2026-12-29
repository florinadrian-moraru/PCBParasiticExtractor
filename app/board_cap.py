"""Copper capacitance of a board model (Elmer electrostatics), placed between the board model's pins.

    python -m app.board_cap <case folder>\\config.json

The board model (app.board_model) has the copper's resistance and inductance between its pins; this adds the
capacitance between the nets' copper, so the model holds up to the frequencies where the board's own
resonances begin (about 200 MHz on a board of a few centimetres, see the guide). Steps:

1. Mesh (gmsh): the dielectric stack and air around every net of the board, with the copper cut out. Each net's
   surface is taken from the boundary of its own copper solids (gmsh fragment), so nets whose bounding boxes
   overlap (a ground pour around everything) keep their own surfaces. Quadratic tetrahedra, about h_mm next to
   the copper, growing slowly away from it.
2. Elmer StatElecSolve: the capacitance matrix between all nets (CG with ILU1: the direct solver runs out of
   memory beyond about a million nodes). With "check", a second solve at twice the cell size shows how far the
   figures have converged (finite elements overestimate capacitance; the finer mesh is the lower, better one).
3. Nets without a pin in the board model are floating copper: eliminated from the matrix (no charge on them),
   their coupling goes to the nets around them.
4. Each net pair's capacitance is split over the two nets' pins: the region where the nets come within reach
   of each other is sampled, every sample goes to its nearest pin of each net (app.cap_alloc.split_between).
5. <run>_C.lib (and <run>_compact_C.lib) next to the board model: the same subcircuit with the capacitors
   between its pins, named <SUBCKT>_C, with QSpice symbols, and board_cap.txt with the figures.

config.json: {"board_run": folder, "model": "model.pkl" (the pickled BoardModel), "h_mm": 0.2, "check": true,
"replace": false}."""
from __future__ import annotations

import json
import os
import pickle
import re
import subprocess
import sys
import time

import numpy as np

from .model import StackupLayer

MM = 1e-3
H_DEFAULT_MM = 0.2
GROW_FROM_MM = 0.3          # the mesh stays at h_mm up to this distance from the copper ...
GROW_TO_MM = 3.0            # ... and grows to H_MAX_MM at this distance
H_MAX_MM = 1.5
MIN_C = 1e-16               # capacitors below 0.1 fF are left out (their sum is reported)


class BoardCapError(Exception):
    pass


def progress(frac: float, text: str):
    print(f"PROGRESS {frac:.3f} {text}", flush=True)


def c_path(lib: str) -> str:
    """<run>.lib -> <run>_C.lib, <run>_compact.lib -> <run>_compact_C.lib."""
    stem, ext = os.path.splitext(lib)
    return lib if stem.endswith("_C") else stem + "_C" + ext


def base_path(lib: str) -> str:
    stem, ext = os.path.splitext(lib)
    return stem[:-2] + ext if stem.endswith("_C") else lib


def is_c_lib(lib: str) -> bool:
    return os.path.splitext(lib)[0].endswith("_C")


def board_libs(run_dir: str) -> list:
    """The board model's own .lib files in a run folder (full and/or compact, not the _C versions)."""
    name = os.path.basename(os.path.normpath(run_dir))
    return [p for p in (os.path.join(run_dir, name + ".lib"), os.path.join(run_dir, name + "_compact.lib"))
            if os.path.isfile(p)]


def load_case(run_dir: str) -> dict:
    p = os.path.join(run_dir, "case.json")
    if not os.path.isfile(p):
        raise BoardCapError(f"{run_dir}: no case.json, not a board model run")
    case = json.load(open(p))["case"]
    if not case["grid"].get("board"):
        raise BoardCapError(f"{run_dir}: not a board model run")
    if not board_libs(run_dir):
        raise BoardCapError(f"{run_dir}: the board model (.lib) is not there; the run has not finished")
    return case


def pin_points(case: dict) -> dict:
    """{pin label: (net, [(x, y), ...])}: where each pin of the board model touches the copper (every pad of a
    bank pin, every point of a drive terminal)."""
    out = {}
    for t in case["terminals"]:
        pts = [tuple(p[:2]) for p in (t.get("points") or [])] or [(t["x"], t["y"])]
        out[t["label"]] = (t["net"], pts)
    return out


# ---------------------------------------------------------------------------------------------------- mesh
def build_mesh(model, nets: list, out_dir: str, h_mm: float, log=print):
    """board.msh (MSH 2.2, quadratic tetrahedra) of the given nets; returns (msh path, {net: boundary tag},
    {region: body tag}, {region: StackupLayer or None}, [warnings])."""
    import gmsh
    from . import elmer_gen as E
    coppers = E._copper_layers(model)
    diel = [l for l in model.stackup if l.kind == "dielectric"]
    x0b, y0b, x1b, y1b = model.bounds()
    x0, y0, x1, y1 = x0b - E.XY_MARGIN_MM, y0b - E.XY_MARGIN_MM, x1b + E.XY_MARGIN_MM, y1b + E.XY_MARGIN_MM
    top, bot = coppers[0].z1, coppers[-1].z0
    core = max((d.thickness_mm for d in diel), default=top - bot)
    air = min(max(core * E.AIR_Z_MARGIN_FACTOR, E.AIR_Z_MARGIN_MIN_MM), E.AIR_Z_MARGIN_MAX_MM)
    warnings = []
    gmsh.initialize()
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("board")
        occ = gmsh.model.occ
        dx, dy = (x1 - x0) * MM, (y1 - y0) * MM
        regions = [("air_above", occ.addBox(x0 * MM, y0 * MM, top * MM, dx, dy, air * MM), None),
                   ("air_below", occ.addBox(x0 * MM, y0 * MM, (bot - air) * MM, dx, dy, air * MM), None)]
        for i, d in enumerate(diel):
            regions.append((f"dielectric_{i}", occ.addBox(x0 * MM, y0 * MM, d.z0 * MM, dx, dy, d.thickness_mm * MM), d))
        # The copper layers' own slabs, around the copper: without them nothing was meshed there, so the air and
        # every dielectric were separate pieces of mesh touching only through the conductors -- no field through
        # a copper layer's plane beside the copper (no sidewall fringing), and on a multilayer board CG stalled.
        # Outer layers: air (the solder mask is not modelled). Inner layers: the resin that fills them, taken
        # as the mean permittivity of the dielectrics above and below.
        for i, c in enumerate(coppers):
            dk = None
            if 0 < i < len(coppers) - 1:
                near = [d.dk for d in diel if d.dk and (abs(d.z0 - c.z1) < 1e-6 or abs(d.z1 - c.z0) < 1e-6)]
                dk = sum(near) / len(near) if near else None
            slab = StackupLayer(f"{c.name} (between the copper)", "dielectric", c.thickness_mm, dk=dk)
            regions.append((f"copper_layer_{i}", occ.addBox(x0 * MM, y0 * MM, c.z0 * MM, dx, dy,
                                                            c.thickness_mm * MM), slab))
        occ.synchronize()
        rbox = {lab: occ.getBoundingBox(3, t) for lab, t, _d in regions}
        net_in = {}
        for net in nets:
            sol = []
            for f in model.features:
                if f.net_name == net:
                    z0, z1 = E._layer_z(model, f.layer, coppers)
                    tags = E._feature_solid(occ, f, z0, z1) or []
                    if not tags:
                        warnings.append(f"Net '{net}': a {f.kind} on {f.layer} could not be built and was left out.")
                    sol += [t for t in tags if t is not None]
            for v in model.vias:
                if v.net_name == net:
                    vz0, vz1 = E._via_z(v, coppers)              # blind/buried: its own layer pair
                    sol.append(occ.addCylinder(v.x * MM, v.y * MM, vz0 * MM, 0, 0, (vz1 - vz0) * MM,
                                               v.drill_dia / 2 * MM))
            if not sol:
                warnings.append(f"Net '{net}' has no copper: not in the capacitance matrix.")
                continue
            net_in[net] = occ.fuse([(3, sol[0])], [(3, t) for t in sol[1:]])[0] if len(sol) > 1 else [(3, sol[0])]
        occ.synchronize()
        log(f"copper of {len(net_in)} nets built; cutting it out of the dielectric")
        obj = [(3, t) for _l, t, _d in regions]
        tools = [dt for n in net_in for dt in net_in[n]]
        _out, omap = occ.fragment(obj, tools)
        occ.synchronize()
        k = len(obj)
        net_vols = {}
        for n in net_in:
            vs = []
            for _ in net_in[n]:
                vs += [t for d, t in omap[k] if d == 3]
                k += 1
            net_vols[n] = sorted(set(vs))
        net_surf = {}
        for n, vs in net_vols.items():
            b = gmsh.model.getBoundary([(3, t) for t in vs], combined=True, oriented=False, recursive=False)
            net_surf[n] = sorted({abs(t) for _d, t in b})
        owners = {}
        for n, ss in net_surf.items():
            for s in ss:
                owners.setdefault(s, []).append(n)
        touch = sorted({tuple(sorted(v)) for v in owners.values() if len(v) > 1})
        for pair in touch:
            warnings.append(f"Nets {pair[0]} and {pair[1]} touch in the copper (shared surface): check the Gerbers.")
        occ.remove([(3, t) for vs in net_vols.values() for t in vs], recursive=False)
        occ.synchronize()
        tags = {}
        for i, (n, ss) in enumerate(net_surf.items(), 1):
            gmsh.model.addPhysicalGroup(2, ss, tag=i, name=n)
            tags[n] = i
        eps = 1e-6
        reg = {lab: [] for lab in rbox}
        for _d, t in gmsh.model.getEntities(3):
            vb = occ.getBoundingBox(3, t)
            for lab, rb in rbox.items():
                if all(vb[i] >= rb[i] - eps for i in range(3)) and all(vb[i] <= rb[i] + eps for i in range(3, 6)):
                    reg[lab].append(t)
                    break
        bodies = {}
        for j, (lab, ts) in enumerate(((lab, ts) for lab, ts in reg.items() if ts), 1):
            gmsh.model.addPhysicalGroup(3, ts, tag=j, name=lab)
            bodies[lab] = j
        surfs = [t for ss in net_surf.values() for t in ss]
        fld = gmsh.model.mesh.field
        fld.add("Distance", 1)
        fld.setNumbers(1, "SurfacesList", surfs)
        fld.add("Threshold", 2)
        fld.setNumber(2, "InField", 1)
        fld.setNumber(2, "SizeMin", h_mm * MM)
        fld.setNumber(2, "SizeMax", max(H_MAX_MM, h_mm) * MM)
        fld.setNumber(2, "DistMin", GROW_FROM_MM * MM)
        fld.setNumber(2, "DistMax", GROW_TO_MM * MM)
        fld.setAsBackgroundMesh(2)
        for opt in ("Mesh.MeshSizeExtendFromBoundary", "Mesh.MeshSizeFromPoints", "Mesh.MeshSizeFromCurvature"):
            gmsh.option.setNumber(opt, 0)
        log(f"meshing (cell {h_mm:g} mm next to the copper)")
        gmsh.model.mesh.generate(3)
        # Near-flat slivers (where thin copper-layer slabs meet the via cylinders: scaled Jacobian down to 2e-6)
        # hurt the conditioning; Netgen's optimizer improves them before going quadratic. (It did not by itself
        # cure the stalled ILU(1) solves on a 4-layer board: that took the diagonal preconditioner, see solve.)
        gmsh.model.mesh.optimize("Netgen")
        gmsh.model.mesh.setOrder(2)
        n_tet = sum(len(x) for x in gmsh.model.mesh.getElements(3)[1])
        # Curving the mid-side nodes onto the geometry (via cylinders, arcs) can fold a quadratic tetrahedron
        # where thin layers meet a curved face (seen on a 4-layer board: 5 of 641,000 elements inverted). An
        # inverted element makes the matrix indefinite, which CG cannot solve. Then the mid-side nodes go on
        # the straight edges instead, valid wherever the linear mesh is.
        bad = sum(int((np.asarray(gmsh.model.mesh.getElementQualities(t, "minSICN")) <= 0).sum())
                  for t in gmsh.model.mesh.getElements(3)[1])
        if bad:
            gmsh.model.mesh.setOrder(1)
            gmsh.option.setNumber("Mesh.SecondOrderLinear", 1)
            gmsh.model.mesh.setOrder(2)
            log(f"{bad} curved element(s) came out inverted: mid-side nodes put on the straight edges")
        worst = min(float(np.min(gmsh.model.mesh.getElementQualities(t, "minSICN")))
                    for t in gmsh.model.mesh.getElements(3)[1])
        log(f"mesh: {n_tet} quadratic tetrahedra (worst element quality {worst:.2g})")
        os.makedirs(out_dir, exist_ok=True)
        gmsh.option.setNumber("Mesh.MshFileVersion", 2.2)      # ElmerGrid 9 does not read MSH 4.2 (gmsh 5)
        msh = os.path.join(out_dir, "board.msh")
        gmsh.write(msh)
    finally:
        gmsh.finalize()
    return msh, tags, bodies, {lab: d for lab, _t, d in regions}, warnings


def write_sif(out_dir: str, tags: dict, bodies: dict, regions: dict) -> str:
    from .elmer_gen import build_sif
    s = build_sif("board", tags, bodies, regions)
    s = s.replace('  Linear System Solver = "Direct"\n  Linear System Direct Method = "umfpack"\n',
                  '  Linear System Solver = "Iterative"\n  Linear System Iterative Method = "CG"\n'
                  '  Linear System Preconditioning = "ILU1"\n  Linear System Max Iterations = 5000\n'
                  '  Linear System Convergence Tolerance = 1.0e-10\n  Linear System Residual Output = 0\n')
    if '"CG"' not in s:
        raise BoardCapError("could not set the iterative solver in the Elmer case")
    p = os.path.join(out_dir, "case.sif")
    with open(p, "w") as fh:
        fh.write(s)
    return p


def elmer_exes():
    from .thermal import ThermalError, find_elmer
    try:
        solver = find_elmer()
    except ThermalError as exc:
        raise BoardCapError(str(exc)) from exc
    grid = os.path.join(os.path.dirname(solver), "ElmerGrid.exe")
    if not os.path.isfile(grid):
        raise BoardCapError(f"ElmerGrid.exe not found beside {solver}")
    return grid, solver


def solve(case_dir: str, nets_in_order: list, log=print) -> np.ndarray:
    """Runs ElmerGrid and ElmerSolver in case_dir; returns the mutual capacitance matrix (F) in the order of
    nets_in_order (the boundary tags 1..n)."""
    grid, solver = elmer_exes()
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with open(os.path.join(case_dir, "elmergrid.log"), "w") as fh:
        r = subprocess.run([grid, "14", "2", "board.msh"], cwd=case_dir, stdout=fh, stderr=subprocess.STDOUT,
                           creationflags=flags)
    if r.returncode != 0 or not os.path.isdir(os.path.join(case_dir, "board")):
        raise BoardCapError(f"ElmerGrid failed (see {os.path.join(case_dir, 'elmergrid.log')})")
    t0 = time.time()
    with open(os.path.join(case_dir, "solver.log"), "w") as fh:
        r = subprocess.run([solver, "case.sif"], cwd=case_dir, stdout=fh, stderr=subprocess.STDOUT,
                           creationflags=flags)
    cm = os.path.join(case_dir, "cmatrix.txt")
    if (r.returncode != 0 or not os.path.isfile(cm)) and "Too many iterations" in open(
            os.path.join(case_dir, "solver.log"), errors="replace").read():
        # ILU(1) can break down: on a 4-layer board with an inner plane pair the residual stalled at 3e-3 for
        # 10,000 iterations (BiCGStab too). CG with the diagonal (Jacobi) preconditioner, positive definite
        # whatever the mesh, converged there (1e-10 in 1,800 iterations); it is 2-3x slower where ILU(1) works,
        # so it is the second try.
        log(f"the ILU(1) solve did not converge ({time.time() - t0:.0f} s): solving again with a diagonal "
            f"preconditioner")
        sif = os.path.join(case_dir, "case.sif")
        txt = open(sif).read().replace('  Linear System Preconditioning = "ILU1"\n  Linear System Max Iterations = 5000\n',
                                       '  Linear System Preconditioning = "Diagonal"\n  Linear System Symmetric = True\n'
                                       '  Linear System Max Iterations = 20000\n')
        open(sif, "w").write(txt)
        os.replace(os.path.join(case_dir, "solver.log"), os.path.join(case_dir, "solver_ilu1.log"))
        with open(os.path.join(case_dir, "solver.log"), "w") as fh:
            r = subprocess.run([solver, "case.sif"], cwd=case_dir, stdout=fh, stderr=subprocess.STDOUT,
                               creationflags=flags)
    if r.returncode != 0 or not os.path.isfile(cm):
        tail = open(os.path.join(case_dir, "solver.log"), errors="replace").read()[-1500:]
        raise BoardCapError(f"ElmerSolver failed (see solver.log):\n{tail}")
    log(f"Elmer solved in {time.time() - t0:.0f} s")
    from .spice_gen import _read_cmatrix
    m = _read_cmatrix(cm)
    if m.shape != (len(nets_in_order),) * 2:
        raise BoardCapError(f"cmatrix.txt is {m.shape[0]} x {m.shape[1]}, expected {len(nets_in_order)} nets")
    m = 0.5 * (m + m.T)
    np.fill_diagonal(m, 0.0)
    return m


def reduce_floating(c: np.ndarray, keep: list) -> np.ndarray:
    """Mutual capacitances among the nets `keep` (indices) when the others float (no charge on them)."""
    n = c.shape[0]
    K = -c.copy()
    np.fill_diagonal(K, c.sum(axis=1))                   # Maxwell matrix of the partial capacitances
    f = [i for i in range(n) if i not in keep and c[i].sum() > 0]      # copper-less nets are not in it
    if not f:
        return c[np.ix_(keep, keep)]
    Kkk, Kkf, Kff = K[np.ix_(keep, keep)], K[np.ix_(keep, f)], K[np.ix_(f, f)]
    Kr = Kkk - Kkf @ np.linalg.solve(Kff, Kkf.T)
    r = -Kr
    np.fill_diagonal(r, 0.0)
    return np.maximum(r, 0.0)


def split_over_pins(model, pins: dict, nets: list, cm: np.ndarray, reach: float = None):
    """[(pin a, pin b, C)] for every net pair of cm (indices into nets), and notes."""
    from .cap_alloc import default_reach_mm, net_shape, split_between
    reach = default_reach_mm(model) if reach is None else reach
    terms = {}
    for label, (net, pts) in pins.items():
        for x, y in pts:
            terms.setdefault(net, []).append((x, y, label))
    shapes, out, notes = {}, {}, []
    for i, a in enumerate(nets):
        for j in range(i + 1, len(nets)):
            b, c = nets[j], cm[i, j]
            if c <= 0 or a not in terms or b not in terms:
                continue
            for n in (a, b):
                if n not in shapes:
                    shapes[n] = net_shape(model, n)
            sl, fell = split_between(shapes[a], shapes[b], terms[a], terms[b], reach)
            if fell and c >= 0.01e-12:
                notes.append(f"{a} - {b}: the nets never come within {reach:g} mm; their {c * 1e12:.3g} pF "
                             f"sits at the two closest pins.")
            for pa, pb, fr in sl:
                key = (pa, pb)
                out[key] = out.get(key, 0.0) + c * fr
    return [(a, b, c) for (a, b), c in out.items()], notes


# ---------------------------------------------------------------------------------------------------- libs
def write_c_lib(lib: str, caps: list, head: list) -> str:
    """<lib>_C.lib: the board model with the capacitors between its pins, subcircuit renamed <NAME>_C."""
    text = open(lib, encoding="latin-1").read()
    m = re.search(r"^\.subckt\s+(\S+)", text, re.I | re.M)
    if not m:
        raise BoardCapError(f"no .subckt line in {lib}")
    name = m.group(1)
    new = name + "_C"
    text = re.sub(r"^(\.subckt\s+)" + re.escape(name) + r"\b", r"\g<1>" + new, text, count=1, flags=re.I | re.M)
    ends = re.search(r"^\.ends\b.*$", text, re.I | re.M)
    if not ends:
        raise BoardCapError(f"no .ends line in {lib}")
    clines = ["* --- Copper capacitance (Elmer, app.board_cap) ---"]
    clines += [f"Cb{k} {a} {b} {c:.4e}" for k, (a, b, c) in enumerate(caps, 1)]
    text = (text[:ends.start()] + "\n".join(clines) + "\n" + f".ENDS {new}" + text[ends.end():])
    out = c_path(lib)
    with open(out, "w", encoding="latin-1") as fh:
        fh.write("\n".join(head) + "\n" + text)
    from .qsym import write_for_lib
    from . import symbols
    for fn in (write_for_lib, symbols.write_for_lib):   # QSpice .qsym; LTspice .asy and KiCad / ngspice .kicad_sym
        try:
            fn(out)
        except Exception:                               # noqa: BLE001 - the .lib is what counts
            pass
    return out


def fmt_pf(c: float) -> str:
    pf = c * 1e12
    return f"{pf:.3f} pF" if pf >= 0.01 else f"{pf * 1e3:.2f} fF"


# ---------------------------------------------------------------------------------------------------- main
def run(cfg: dict, log=print) -> dict:
    case_dir = cfg["case_dir"]
    run_dir = cfg["board_run"]
    case = load_case(run_dir)
    with open(os.path.join(case_dir, cfg.get("model", "model.pkl")), "rb") as fh:
        model = pickle.load(fh)
    pins = pin_points(case)
    pin_nets = list(dict.fromkeys(n for n, _p in pins.values()))
    missing = [n for n in pin_nets if n not in model.net_names()]
    if missing:
        raise BoardCapError(f"The board in the application has no net {', '.join(missing)} of this board model: "
                            f"open the project the board model was made from.")
    nets = pin_nets + [n for n in model.net_names() if n not in pin_nets]
    h = float(cfg.get("h_mm", H_DEFAULT_MM))
    results, warns, t0 = [], [], time.time()
    steps = ([2 * h] if cfg.get("check", True) else []) + [h]
    for k, hh in enumerate(steps):
        d = os.path.join(case_dir, f"h{hh:g}mm")
        progress(k / len(steps), f"mesh {hh:g} mm")
        msh, tags, bodies, regions, w = build_mesh(model, nets, d, hh, log)
        if k == len(steps) - 1:
            warns += w
        order = sorted(tags, key=tags.get)
        write_sif(d, tags, bodies, regions)
        progress((k + 0.3) / len(steps), f"Elmer solve, cell {hh:g} mm")
        m = solve(d, order, log)
        full = np.zeros((len(nets), len(nets)))
        idx = [nets.index(n) for n in order]
        full[np.ix_(idx, idx)] = m
        results.append((hh, full))
        if k < len(steps) - 1:                           # the check's mesh: its matrix is read, the mesh goes
            import shutil
            shutil.rmtree(os.path.join(d, "board"), ignore_errors=True)
            try:
                os.remove(msh)
            except OSError:
                pass
    keep = [i for i, n in enumerate(nets) if n in pin_nets]
    cm = reduce_floating(results[-1][1], keep)
    knets = [nets[i] for i in keep]
    caps, notes = split_over_pins(model, pins, knets, cm)
    small = sum(c for _a, _b, c in caps if c < MIN_C)
    caps = sorted(((a, b, c) for a, b, c in caps if c >= MIN_C), key=lambda x: -x[2])
    check_lines = []
    if len(results) == 2:
        cc = reduce_floating(results[0][1], keep)
        rel = []
        for i in range(len(knets)):
            for j in range(i + 1, len(knets)):
                if cm[i, j] >= 0.1e-12:
                    rel.append((abs(cc[i, j] - cm[i, j]) / cm[i, j], knets[i], knets[j]))
        if rel:
            rel.sort()
            med = rel[len(rel) // 2][0]
            check_lines = [f"Mesh check: at twice the cell ({2 * h:g} mm) the net pairs above 0.1 pF came out "
                           f"{100 * med:.0f} % higher in the median, at most {100 * rel[-1][0]:.0f} % "
                           f"({rel[-1][1]} - {rel[-1][2]}). Finite elements overestimate capacitance, so the "
                           f"{h:g} mm figures are the better ones and still somewhat high; the error at {h:g} mm "
                           f"is roughly a third to a half of that difference."]
    floating = [n for n in nets if n not in pin_nets]
    head = [f"* Copper capacitance between the pins: Elmer electrostatics of all {len(nets)} nets of the board "
            f"(cell {h:g} mm next to the copper, quadratic elements), case {case_dir}.",
            f"* {len(caps)} capacitors, {sum(c for _a, _b, c in caps) * 1e12:.3g} pF in all; each net pair's "
            f"capacitance is split over its pins by where the two nets' copper meets."]
    if floating:
        head.append(f"* Nets without a pin (floating copper, eliminated): {', '.join(floating)}.")
    head.append("* The parts' own capacitance (Coss, a diode's Cj, a capacitor) belongs to the circuit's models.")
    written = []
    for lib in board_libs(run_dir):
        out = c_path(lib)
        if os.path.exists(out) and not cfg.get("replace"):
            raise BoardCapError(f"{out} exists already (not replaced)")
        written.append(write_c_lib(lib, caps, head))
    lines = [f"Copper capacitance of the board model {os.path.basename(os.path.normpath(run_dir))}", "",
             *[h_[2:] for h_ in head], ""]
    lines += ["Capacitance between the nets (the board model's nets, floating copper eliminated):"]
    pairs = sorted(((cm[i, j], knets[i], knets[j]) for i in range(len(knets)) for j in range(i + 1, len(knets))
                    if cm[i, j] >= MIN_C), reverse=True)
    w = max((len(a) + len(b) for _c, a, b in pairs), default=10) + 3
    lines += [f"  {a + ' - ' + b:{w}s} {fmt_pf(c)}" for c, a, b in pairs]
    lines += ["", "Between the pins (what the _C model adds):"]
    wp = max((len(a) + len(b) for a, b, _c in caps), default=10) + 3
    lines += [f"  Cb{k:<4d} {a + ' - ' + b:{wp}s} {fmt_pf(c)}" for k, (a, b, c) in enumerate(caps, 1)]
    if small:
        lines.append(f"  (capacitors below 0.1 fF left out: {small * 1e15:.3g} fF in all)")
    lines += [""] + check_lines + ([""] if check_lines else [])
    lines += notes + warns
    lines += ["", "Written: " + ", ".join(os.path.basename(p) for p in written) + " (and their QSpice, LTspice and KiCad symbols), same pins "
              "as the board model; place them instead of it to have the capacitance in the simulation.",
              f"Time: {time.time() - t0:.0f} s."]
    rep = os.path.join(run_dir, "board_cap.txt")
    with open(rep, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    with open(os.path.join(case_dir, "board_cap.json"), "w") as fh:
        json.dump({"nets": knets, "C": cm.tolist(), "floating": floating, "h_mm": h,
                   "check_C": reduce_floating(results[0][1], keep).tolist() if len(results) == 2 else None,
                   "caps": caps, "libs": written}, fh, indent=1)
    progress(1.0, "done")
    return {"libs": written, "report": rep, "text": "\n".join(lines), "caps": caps}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 2
    cfg_path = argv[0]
    with open(cfg_path) as fh:
        cfg = json.load(fh)
    cfg.setdefault("case_dir", os.path.dirname(os.path.abspath(cfg_path)))
    try:
        r = run(cfg)
    except BoardCapError as exc:
        print(f"BOARD-CAP FAILED: {exc}", flush=True)
        return 1
    print(r["text"], flush=True)
    print("BOARD-CAP DONE", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
