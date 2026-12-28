"""Current-density and voltage maps of a PyPEEC extraction, written for ParaView.

For every port and every frequency one .vtu file holds the copper voxels of the model with the
fields of the state "1 A rms into pin A of this port, out of pin B, all other ports open" -- the same
state that defines column j of the impedance matrix. A .pvd file per port lists its frequencies as the
time steps, so ParaView's time slider steps through frequency. `open_in_paraview.py` sets up a view.
Extra map sets ("drives", see parse_drives) drive several ports at once, e.g. the ports of a loop in
series: forward and return current in one picture. summary.csv: R, L, loss-map total, max |J| per map.

Fields (cell data, per 1 A rms port current; scale them linearly for another current):
  J_rms_A_per_mm2    |J|, rms current density (A/mm2)
  J_re, J_im         J phasor (A/mm2), phase relative to the port current: Glyph arrows
  J_rel_lowest_f     |J(f)| / |J(lowest f of the sweep)|: where current crowds as frequency rises
  V_rms_mV, V_phase_deg, V_re_mV, V_im_mV
                     potential, on the driven net relative to pin B of the port (pin A = the port
                     voltage Z * 1 A); on other nets relative to their reference pad. It contains the
                     resistive AND the inductive drop (PEEC potentials): along a trace it is the
                     voltage drop of that copper.
  loss_W_per_mm3, loss_mW
                     rho |J|^2 per volume, and per voxel (via columns use their scaled rho, so their
                     loss is the real barrel loss). Computed from the cell-average J, so it misses the
                     variation of J inside a voxel: its total is below R * 1 A^2 -- by ~2 % at low
                     frequency, more where the skin effect crowds current into a fraction of a voxel
                     (field 'map_loss_over_R' and summary.csv give the ratio). J and V are exact
                     superpositions; only this quadratic quantity is approximate. (PyPEEC's own per-voxel
                     loss is exact for each single solve but cannot be superposed into a port state.)
  net_id, layer, part  net number (names in nets.txt and the field data), copper layer 1 = top,
                     part 0 copper / 1 via column / 2 terminal pad
Coordinates are mm; x, y as in the imported Gerbers, z from the bottom of the stack.

How the port states are built: the solver ran one solve per non-reference terminal (1 V on it, 0 V on
all others). Those solves are superposed with the weights that make the terminal currents +1 A at pin
A, -1 A at pin B and zero at every other non-reference terminal -- the same inversion used for the
impedance matrix, so the maps are consistent with the Zc.mat of the run.
"""
from __future__ import annotations

import math
import os
from xml.sax.saxutils import escape

import numpy as np

from .pypeec_gen import PeecCase, RHO_CU, TERMINAL_RHO_FACTOR


def _complex(a):
    a = np.asarray(a)
    return a.astype(complex)


def _layer_of_voxel(case: PeecCase, zc_from_bottom_mm: np.ndarray) -> np.ndarray:
    """1-based copper layer (1 = top) for each voxel centre height, 0 for anything else."""
    layers = case.grid["layers"]                       # top -> bottom: [tag, n, real mm, wanted mm]
    out = np.zeros(len(zc_from_bottom_mm), dtype=np.int32)
    z = 0.0
    n_cu = sum(1 for l in layers if l[0].startswith("cu"))
    k_from_bottom = 0
    for tag, _n, real, _want in reversed(layers):
        if tag.startswith("cu"):
            k_from_bottom += 1
            sel = (zc_from_bottom_mm >= z - 1e-9) & (zc_from_bottom_mm < z + real + 1e-9)
            out[sel] = n_cu - k_from_bottom + 1
        z += real
    return out


def parse_drives(text: str, port_names) -> dict:
    """'LOOP: PORT_1=1, PORT_3=1; HALF: PORT_2=0.5@-90' -> {'LOOP': {'PORT_1': 1, 'PORT_3': 1}, ...}.
    A current is a number (A rms, phase 0) or magnitude@phase_in_degrees. Raises ValueError."""
    out = {}
    for chunk in (c.strip() for c in (text or "").split(";")):
        if not chunk:
            continue
        if ":" not in chunk:
            raise ValueError(f"'{chunk}': write NAME: PORT=current, PORT=current")
        name, body = (s.strip() for s in chunk.split(":", 1))
        if not name or name in port_names or name in out:
            raise ValueError(f"map name '{name}' is empty, a port name, or used twice")
        cur = {}
        for item in (i.strip() for i in body.split(",") if i.strip()):
            if "=" not in item:
                raise ValueError(f"'{item}': write PORT=current")
            p, v = (s.strip() for s in item.split("=", 1))
            if p not in port_names:
                raise ValueError(f"'{p}' is not a port (ports: {', '.join(port_names)})")
            if "@" in v:
                mag, ph = v.split("@", 1)
                cur[p] = float(mag) * np.exp(1j * math.radians(float(ph)))
            else:
                cur[p] = complex(float(v))
        if not cur:
            raise ValueError(f"map '{name}' has no port currents")
        out[name] = cur
    return out


def base_grid(case: PeecCase, domain_def: dict, solution: dict, out_dir: str) -> dict:
    """The copper voxels as a pyvista grid (mm, z from the stack bottom) with net_id / layer / part
    (0 copper, 1 via column, 2 terminal pad, 3 component block) and the per-voxel resistivity; also
    writes nets.txt. Returns dict(base, net_id, part, rho, idx_vc, pos_in_vc, n, d, vol_m3, nets, comp_rows)."""
    import pyvista as pv

    os.makedirs(out_dir, exist_ok=True)
    di = solution["data_init"]
    n = np.asarray(di["n"], dtype=np.int64)
    d = np.asarray(di["d"], dtype=float)
    c = np.asarray(di["c"], dtype=float)
    idx_vc = np.asarray(di["idx_vc"], dtype=np.int64)

    # geometry: one hexahedron per conductor voxel, in mm, z from the bottom of the stack
    origin = c - n * d / 2.0
    ix = idx_vc % n[0]
    iy = (idx_vc // n[0]) % n[1]
    iz = idx_vc // (n[0] * n[1])
    x0 = (origin[0] + ix * d[0]) * 1e3
    y0 = (origin[1] + iy * d[1]) * 1e3
    z0 = (iz * d[2]) * 1e3                              # the grid spans the stack: iz = 0 is its bottom
    dmm = d * 1e3
    off = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0],
                    [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]], dtype=float) * dmm
    pts = (np.stack([x0, y0, z0], 1)[:, None, :] + off[None]).reshape(-1, 3)
    cells = np.hstack([np.full((len(idx_vc), 1), 8), np.arange(8 * len(idx_vc)).reshape(-1, 8)]).ravel()
    base = pv.UnstructuredGrid(cells, np.full(len(idx_vc), pv.CellType.HEXAHEDRON, dtype=np.uint8), pts)

    # per-voxel net, part, resistivity
    nets = list(case.net_domains)
    pos_in_vc = {int(v): i for i, v in enumerate(idx_vc)}
    net_id = np.zeros(len(idx_vc), dtype=np.int32)
    part = np.zeros(len(idx_vc), dtype=np.int32)
    spot = np.zeros(len(idx_vc), dtype=bool)          # the source voxels themselves (current injected there)
    rho_cu = float(getattr(case, "rho_cu", RHO_CU))   # copper at the case's temperature
    rho = np.full(len(idx_vc), rho_cu)
    via_factor = case.grid.get("via_rho_factor", {})
    term_names = {t["name"] for t in case.terminals}
    for k, (net, doms) in enumerate(case.net_domains.items(), 1):
        for dom in doms:
            sel = [pos_in_vc[int(v)] for v in np.asarray(domain_def.get(dom, []), dtype=np.int64)
                   if int(v) in pos_in_vc]
            net_id[sel] = k
            if dom in term_names or dom.startswith("lead"):   # source spot / lead (pad under the lead, pin)
                part[sel] = 2
                if dom in term_names:
                    spot[sel] = True
                if getattr(case, "mode", "ports") == "op":
                    rho[sel] = rho_cu * TERMINAL_RHO_FACTOR
            elif dom in via_factor:
                part[sel] = 1
                rho[sel] = rho_cu * via_factor[dom]
    comp_rows = {}
    for comp in getattr(case, "components", []) or []:
        rows = np.array([pos_in_vc[int(v)] for v in np.asarray(domain_def.get(comp["dom"], []), dtype=np.int64)
                         if int(v) in pos_in_vc], dtype=np.int64)
        comp_rows[comp["name"]] = rows
        part[rows] = 3
        net_id[rows] = 0
    # fast z grid (pypeec_gen.apply_fast_z): a copper cell is k times as tall as the copper, so the real
    # in-plane current density is k x the cell's (the vertical one is the cell's); the real volume is 1/k
    from .pypeec_gen import level_scale
    k_cell = np.where((part == 0) | (part == 2), level_scale(case, int(n[2]))[iz], 1.0)
    kvec = np.stack([k_cell, k_cell, np.ones_like(k_cell)], 1)
    zc = z0 + dmm[2] / 2.0
    layer = _layer_of_voxel(case, zc)                  # via columns: their copper layer, 0 in the dielectric
    base.cell_data["net_id"] = net_id
    base.cell_data["layer"] = layer
    base.cell_data["part"] = part
    base.field_data["net_names"] = np.array(nets)
    with open(os.path.join(out_dir, "nets.txt"), "w") as fh:
        fh.write("net_id net\n" + "".join(f"{k} {nm}\n" for k, nm in enumerate(nets, 1)))
    return dict(base=base, net_id=net_id, part=part, spot=spot, rho=rho, kvec=kvec, k_cell=k_cell, idx_vc=idx_vc,
                pos_in_vc=pos_in_vc, n=n, d=d,
                vol_m3=float(np.prod(d)), nets=nets, comp_rows=comp_rows, layer=layer,
                along={cmp["name"]: ((ix if cmp["axis"] == 0 else iy)[comp_rows[cmp["name"]]])
                       for cmp in (getattr(case, "components", []) or [])})


def export_fields(case: PeecCase, domain_def: dict, solution: dict, out_dir: str, drives: dict = None) -> list:
    """Write the .vtu/.pvd files and the ParaView script; returns the list of .pvd paths.

    One map set per port (1 A rms through it, all other ports open) and one per entry of `drives`
    ({name: {port: complex A rms}}), e.g. a loop made of several ports in series."""
    g0 = base_grid(case, domain_def, solution, out_dir)
    base, net_id, rho, nets, vol_m3 = g0["base"], g0["net_id"], g0["rho"], g0["nets"], g0["vol_m3"]
    kvec, k_cell = g0["kvec"], g0["k_cell"]

    # the states to map: each port alone, then the user's combinations
    states = [(p, {p: 1.0 + 0j}) for p in case.port_names] + [(k, dict(v)) for k, v in (drives or {}).items()]
    pidx = {p: i for i, p in enumerate(case.port_names)}
    names = [t["name"] for t in case.terminals]
    exc = list(case.excitations)
    pos = {k: i for i, k in enumerate(exc)}
    net_ref = {t["net"]: i for i, t in enumerate(case.terminals) if t["reference"]}
    pvd = {s: [] for s, _ in states}
    j_low = {}
    summary = []
    for fi, f in enumerate(case.freqs):
        sweeps = [solution["data_sweep"][f"f{fi:03d}_e{e}"] for e in exc]
        im = np.array([[complex(sw["source_values"][names[k]]["I"]) for sw in sweeps] for k in exc])
        jv = [_complex(sw["field_values"]["J_c"]["var"]) for sw in sweeps]      # (n_vc, 3) each
        vv = [_complex(sw["field_values"]["V_c"]["var"]) for sw in sweeps]      # (n_vc,)
        vpad = [{k: complex(sw["source_values"][names[k]]["V"]) for k in range(len(names))} for sw in sweeps]
        for state, cur in states:
            target = np.zeros(len(exc), dtype=complex)
            for p, i_p in cur.items():
                a, b = case.ports[pidx[p]]
                if a in pos:
                    target[pos[a]] += i_p
                if b in pos:
                    target[pos[b]] -= i_p
            w = np.linalg.solve(im, target)
            J = sum(wi * j for wi, j in zip(w, jv)) * kvec          # real copper thickness (fast z grid)
            V = sum(wi * v for wi, v in zip(w, vv))
            vt = {k: sum(wi * vp[k] for wi, vp in zip(w, vpad)) for k in range(len(names))}
            # potential offsets: a net with a driven port -> pin B of its first driven port; others -> reference pad
            zero_pad, seen = dict(net_ref), set()
            for p in cur:
                a, b = case.ports[pidx[p]]
                net = case.terminals[a]["net"]
                if net not in seen:
                    zero_pad[net], _ = b, seen.add(net)
            offs = np.array([vt[zero_pad[net]] if net in zero_pad else 0.0 for net in nets], dtype=complex)
            V = V - offs[np.clip(net_id - 1, 0, None)]
            jmag = np.sqrt((np.abs(J) ** 2).sum(1))      # A/m2 rms
            g = base.copy()
            g.cell_data["J_rms_A_per_mm2"] = (jmag * 1e-6).astype(np.float32)
            g.cell_data["J_re"] = (J.real * 1e-6).astype(np.float32)
            g.cell_data["J_im"] = (J.imag * 1e-6).astype(np.float32)
            if fi == 0:
                j_low[state] = np.maximum(jmag, 1e-30)
            g.cell_data["J_rel_lowest_f"] = (jmag / j_low[state]).astype(np.float32)
            g.cell_data["V_rms_mV"] = (np.abs(V) * 1e3).astype(np.float32)
            g.cell_data["V_phase_deg"] = np.degrees(np.angle(V)).astype(np.float32)
            g.cell_data["V_re_mV"] = (V.real * 1e3).astype(np.float32)
            g.cell_data["V_im_mV"] = (V.imag * 1e3).astype(np.float32)
            p_dens = rho * jmag ** 2                     # W/m3
            g.cell_data["loss_W_per_mm3"] = (p_dens * 1e-9).astype(np.float32)
            g.cell_data["loss_mW"] = (p_dens * vol_m3 / k_cell * 1e3).astype(np.float32)
            # complex power fed through the ports, per (largest port current)^2: for one port its Z, for
            # ports in series carrying the same current the loop impedance
            s_in = sum((vt[case.ports[pidx[p]][0]] - vt[case.ports[pidx[p]][1]]) * np.conj(i_p)
                       for p, i_p in cur.items())
            i_ref2 = max(abs(i_p) for i_p in cur.values()) ** 2
            zpp = s_in / i_ref2
            loss_map = float((p_dens / k_cell).sum() * vol_m3) / i_ref2
            g.field_data["frequency_Hz"] = np.array([f])
            g.field_data["state"] = np.array([state + ": " + ", ".join(f"{p}={_fmt_i(i)}" for p, i in cur.items())])
            g.field_data["Z_ohm"] = np.array([zpp.real, zpp.imag])
            g.field_data["map_loss_over_R"] = np.array([loss_map / zpp.real if zpp.real > 0 else 0.0])
            fname = f"{_safe(state)}_f{fi:03d}.vtu"
            g.save(os.path.join(out_dir, fname), binary=True)
            pvd[state].append((f, fname))
            drv_nets = {nets.index(case.terminals[case.ports[pidx[p]][0]]["net"]) + 1 for p in cur}
            drv = np.isin(net_id, list(drv_nets))
            summary.append((state, f, zpp, loss_map, float(jmag.max() * 1e-6), float(np.abs(V[drv]).max())))
    out = []
    for port, items in pvd.items():
        path = os.path.join(out_dir, f"{_safe(port)}.pvd")
        with open(path, "w") as fh:
            fh.write('<?xml version="1.0"?>\n<VTKFile type="Collection" version="0.1">\n<Collection>\n')
            for f, fname in items:
                fh.write(f'  <DataSet timestep="{f:.9g}" part="0" file="{escape(fname)}"/>\n')
            fh.write("</Collection>\n</VTKFile>\n")
        out.append(path)
    with open(os.path.join(out_dir, "summary.csv"), "w") as fh:
        fh.write("map,frequency_Hz,R_mohm,L_nH,map_loss_mW_per_A2,map_loss_over_R,J_max_A_per_mm2,"
                 "V_max_on_driven_net_mV\n")
        for port, f, z, loss, jmax, vmax in summary:
            fh.write(f"{port},{f:.6g},{z.real * 1e3:.6g},{z.imag / (2 * math.pi * f) * 1e9:.6g},"
                     f"{loss * 1e3:.6g},{loss / z.real if z.real > 0 else 0:.4f},{jmax:.6g},{vmax * 1e3:.6g}\n")
    n_cu = sum(1 for l in case.grid["layers"] if l[0].startswith("cu"))
    j_top = max((s[4] for s in summary), default=1.0)
    # combined maps (loops) first: ParaView shows the first one
    n_ports = len(case.port_names)
    write_paraview_script(out_dir, out[n_ports:] + out[:n_ports], n_cu, j_top)
    return out


def _fmt_i(i: complex) -> str:
    return f"{i.real:g}" if abs(i.imag) < 1e-12 else f"{abs(i):g}@{math.degrees(math.atan2(i.imag, i.real)):g}"


def _safe(name: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)


def write_paraview_script(out_dir: str, pvd_paths: list, n_cu: int = 2, j_max: float = 100.0) -> str:
    """A ParaView Python script (paraview --script=...) that loads every port, shows the first one
    colored by |J| on a fixed log scale (the same at every frequency, so the maps can be compared),
    adds one hidden layer filter per copper layer, labels the frequency, and makes the time slider step
    through the frequencies."""
    files = [os.path.abspath(p).replace("\\", "/") for p in pvd_paths]
    script = TEMPLATE.replace("@FILES@", repr(files)).replace("@NCU@", str(n_cu)) \
                     .replace("@JMAX@", f"{j_max:.6g}")
    path = os.path.join(out_dir, "open_in_paraview.py")
    with open(path, "w") as fh:
        fh.write(script)
    return path


TEMPLATE = """# Generated by PCBParasiticExtractor. Open with:  paraview --script=open_in_paraview.py
#
# Pipeline browser (left): one source per port, and under it one filter per copper layer (L1 = top).
# Click the eye icons to choose what is shown -- from above, the top layer hides the ones below.
# The time slider / "next frame" buttons (toolbar) step through the FREQUENCIES of the sweep.
# Values are for 1 A rms into pin A of the port (out of pin B), all other ports open: scale linearly.
# To color by another quantity choose it in the toolbar list (J_rms_A_per_mm2, V_rms_mV, loss_W_per_mm3,
# J_rel_lowest_f, ...). Current direction: Filters > Glyph, Orientation Array = J_re.
from paraview.simple import *

files = @FILES@
N_CU = @NCU@
J_MAX = @JMAX@            # largest |J| of all ports and frequencies (A/mm2)
view = GetActiveViewOrCreate("RenderView")
first = None
for path in files:
    name = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    src = PVDReader(registrationName=name, FileName=path)
    disp = Show(src, view)
    ColorBy(disp, ("CELLS", "J_rms_A_per_mm2"))
    for k in range(1, N_CU + 1):
        tag = " (top)" if k == 1 else (" (bottom)" if k == N_CU else "")
        th = Threshold(registrationName=f"{name} L{k}{tag}", Input=src)
        th.Scalars = ["CELLS", "layer"]
        th.LowerThreshold = k
        th.UpperThreshold = k
        th.ThresholdMethod = "Between"
        d = Show(th, view)
        ColorBy(d, ("CELLS", "J_rms_A_per_mm2"))
        Hide(th, view)
    if first is None:
        first = src
    else:
        Hide(src, view)

# fixed log range, the same for every map and frequency (set after all ColorBy calls, which rescale)
lut = GetColorTransferFunction("J_rms_A_per_mm2")
lut.ApplyPreset("Turbo", True)
lut.AutomaticRescaleRangeMode = "Never"
lut.RescaleTransferFunction(J_MAX * 1e-4, J_MAX)
lut.MapControlPointsToLogSpace()
lut.UseLogScale = 1
disp = GetDisplayProperties(first, view)
disp.SetScalarBarVisibility(view, True)
bar = GetScalarBar(lut, view)
bar.Title = "|J| rms (A/mm2) per 1 A rms"
bar.ComponentTitle = ""

scene = GetAnimationScene()
scene.UpdateAnimationUsingDataTimeSteps()
scene.PlayMode = "Snap To TimeSteps"
label = AnnotateTimeFilter(registrationName="frequency", Input=first)
label.Format = "f = {time:.4g} Hz"
Show(label, view)

view.CameraPosition = [0, 0, 1]
view.CameraFocalPoint = [0, 0, 0]
view.CameraViewUp = [0, 1, 0]
view.ResetCamera()
SetActiveSource(first)
Render()
"""


BYTES_PER_VOXEL_FILE = 110        # measured: 17 k voxels -> 1.7-1.8 MB per .vtu (zlib-compressed)


def estimate_copper_voxels(case: PeecCase) -> int:
    """Copper voxels of the model before meshing: shape areas x voxel layers / cell area (nets and
    via columns; floating copper that meshing drops is counted too, so this is an upper estimate)."""
    from shapely.geometry import Polygon
    n_of = {tag: n for tag, n, _r, _w in case.grid["layers"]}
    dx, dy = case.grid["dx_mm"] * 1e-3, case.grid["dy_mm"] * 1e-3
    gs = case.geometry["data_voxelize"]["geometry_shape"]
    term = {t["name"] for t in case.terminals}
    total = 0.0
    for dom, entries in gs.items():
        if dom in term:
            continue
        for e in entries:
            sd = e["shape_data"]
            if e["shape_type"] != "polygon":
                continue
            area = Polygon(sd["coord_shell"], sd.get("coord_holes") or []).area
            total += area * sum(n_of.get(tag, 1) for tag in e["shape_layer"]) / (dx * dy)
    return int(total)


def estimate_export_mb(case: PeecCase) -> float:
    return estimate_copper_voxels(case) * BYTES_PER_VOXEL_FILE * len(case.freqs) * len(case.port_names) / 1e6


def find_paraview() -> str:
    """paraview.exe under Program Files (newest version first), or ''."""
    import glob
    hits = sorted(glob.glob(r"C:\Program Files\ParaView*\bin\paraview.exe"), reverse=True)
    return hits[0] if hits else ""
