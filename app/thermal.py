"""Steady-state temperature of the board from the losses of an operating-point run (Elmer HeatSolver).

    python -m app.thermal <thermal settings .json> [--post-only]

--post-only rebuilds the model and redoes the maps and the report from the Elmer result already in
<out_dir>\\elmer (no new solve; the settings must be those of that solve).

The settings file (written by the dialog, or by hand; see ThermalSettings and the keys below) names:
  op_dir      the operating-point run folder (case.json, Results\\combined.vtu -- op\\ in earlier runs --
              with the loss per voxel)
  fab_dir     the fab-output folder of the board (all copper of every net, the holes, the outline)
  name        the case name
  out_dir     the case folder; default (app.layout): <project>\\Thermal\\<loss run>__<name> with Elmer\\ and
              Results\\ inside (layout 2) when the run is in a project, else <op_dir>\\thermal_<name> (layout 1, flat)
  layout      1 or 2, with out_dir
  settings    the ThermalSettings fields

What is modelled
  * The whole board inside its outline (rout path of the drill files, or an outline Gerber; else the
    copper's bounding box), on a structured grid: fine (cell_fine_mm) around the net that carries the loss,
    growing towards the board edge (at most cell_max_mm). Every copper layer is one cell thick; every
    dielectric layer one or more cells.
  * Copper of ALL nets on every layer (planes spread heat): each cell gets the copper fraction of its area
    (rasterised from the fab files) and conductivity f*k_cu + (1-f)*k_FR4 in all three directions.
  * Plated holes (all nets): the barrel copper (pi * d * plating) raises the through-thickness conductivity
    of the dielectric cells they pass through.
  * Heat source: the loss of the operating point (all harmonics), summed per thermal cell, so the total is
    exact. Optionally (scale_loss_with_t) scaled with the local copper temperature:
    q(T) = q * (1 + a (T - 20)) / (1 + a (T_op - 20)), T_op = the copper temperature of the operating point.
    This assumes the current distribution does not change with temperature (slightly pessimistic).
  * Surfaces: natural convection (board-level correlations for a horizontal or vertical plate, evaluated at
    the local surface temperature) plus radiation to ambient (emissivity). Optionally a heatsink: a contact
    region on the top or bottom with a thermal resistance (total K/W over the region, or specific K cm^2/W)
    to a heatsink at a fixed temperature.
  * Elmer solves for every cell properties grouped into classes (bodies): the copper fraction in steps of
    0.1, the via fraction in steps of 1/4 decade, the heat source in steps of 1/24 decade (each class gets the
    volume-weighted mean, so the total heat is exact and local values are within +-5 %).
  * Parts of the operating point (component blocks above / below the board, e.g. capacitors with ESR): not in
    the thermal grid; their loss (block + leads) goes into the outer copper under their leads (parts_heat =
    "pads", not scaled with temperature) or is left out ("none").
What is NOT modelled: other heat sources on the board (other parts, other nets' losses), the parts' bodies and their
heatsinking, solder mask, an enclosure, forced air. The result is the temperature caused by this trace's
loss alone, in the cooling conditions given.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field

import numpy as np

SIGMA_SB = 5.670374419e-8
K0 = 273.15
ALPHA_CU = 0.00393


@dataclass
class ThermalSettings:
    t_amb_c: float = 25.0
    # still air
    orientation: str = "horizontal"          # "horizontal" | "vertical"
    emissivity: float = 0.9
    cool_top: bool = True
    cool_bottom: bool = True
    cool_edges: bool = True
    # heatsink
    heatsink: bool = False
    hs_side: str = "bottom"                  # "top" | "bottom"
    hs_region_mm: list = field(default_factory=list)   # [x0, y0, x1, y1]; empty = the whole side
    hs_r_mode: str = "specific"              # "specific" (K cm^2/W) | "total" (K/W over the region)
    hs_r_value: float = 2.0
    hs_temp_c: float = None                  # None = ambient
    # materials
    k_cu: float = 390.0                      # W/m/K (copper at ~100 degC)
    k_fr4_xy: float = 0.8
    k_fr4_z: float = 0.3
    via_plating_um: float = 25.0
    # grid
    cell_fine_mm: float = 0.25
    cell_max_mm: float = 3.0
    growth: float = 1.25
    margin_mm: float = 3.0                   # fine cells this far around the net
    dielectric_cell_mm: float = 0.4          # dielectric layers: cells at most this thick
    # electro-thermal
    scale_loss_with_t: bool = True
    # parts of the operating point (component blocks above / below the board, e.g. capacitors with ESR): their
    # loss (block + leads) goes "pads" = into the outer copper under the part's leads, or "none" = left out
    parts_heat: str = "pads"
    # solver
    max_nonlinear: int = 60
    n_cores: int = 1                         # >1: the mesh is split in n parts, ElmerSolver_mpi under mpiexec


class ThermalError(Exception):
    pass


# ------------------------------------------------------------------ geometry
def board_outline(fab_dir: str):
    """Board outline (shapely Polygon with cut-outs as holes) from the rout paths of the drill files or an
    outline Gerber in fab_dir; None if there is none."""
    import warnings
    import gerbonara as gn
    from shapely.geometry import LineString
    from shapely.ops import polygonize, unary_union
    from .fabfiles import scan_folder
    segs = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for f in scan_folder(fab_dir):
            try:
                if f.kind == "excellon":
                    objs = gn.ExcellonFile.open(str(f.path)).objects
                    objs = [o for o in objs if type(o).__name__ in ("Line", "Arc")
                            and getattr(o.aperture, "plated", None) is not True]
                elif f.kind == "gerber" and "outline" in (f.how or "").lower():
                    objs = [o for o in gn.GerberFile.open(str(f.path)).objects
                            if type(o).__name__ in ("Line", "Arc")]
                else:
                    continue
            except Exception:                                     # noqa: BLE001 -- an unreadable file
                continue
            for o in objs:
                c = o.converted("mm")
                if type(o).__name__ == "Arc":
                    try:
                        pts = [(round(p[0], 3), round(p[1], 3)) for p in c.approximate(max_error=0.01)]
                    except Exception:                             # noqa: BLE001
                        pts = [(c.x1, c.y1), (c.x2, c.y2)]
                    segs.append(LineString(pts))
                else:
                    segs.append(LineString([(round(c.x1, 3), round(c.y1, 3)), (round(c.x2, 3), round(c.y2, 3))]))
    if not segs:
        return None
    polys = sorted(polygonize(unary_union(segs)), key=lambda p: -p.area)
    if not polys or polys[0].area < 25.0:
        return None
    board = polys[0]
    for p in polys[1:]:                                          # nested loops: cut-outs
        if board.contains(p.representative_point()) and p.area < board.area:
            board = board.difference(p)
    return board


def graded_edges(lo: float, hi: float, f0: float, f1: float, h: float, hmax: float, g: float) -> np.ndarray:
    """1-D cell edges on [lo, hi]: uniform h inside [f0, f1], growing by g per cell outside, at most hmax."""
    f0, f1 = max(lo, f0), min(hi, f1)
    n = max(1, int(math.ceil((f1 - f0) / h)))
    mid = list(np.linspace(f0, f1, n + 1))
    right, x, d = [], f1, h
    while x < hi - 1e-9:
        d = min(d * g, hmax)
        x = min(x + d, hi)
        if hi - x < 0.3 * d:
            x = hi
        right.append(x)
    left, x, d = [], f0, h
    while x > lo + 1e-9:
        d = min(d * g, hmax)
        x = max(x - d, lo)
        if x - lo < 0.3 * d:
            x = lo
        left.append(x)
    return np.array(sorted(set([round(v, 6) for v in left[::-1] + mid + right])))


def _raster_fraction(geoms, xe, ye, res):
    """Area fraction of each (x, y) cell covered by the polygons (cells defined by edges xe, ye), from a
    raster of pixel size res; returns array (nx, ny)."""
    from PIL import Image, ImageDraw
    W = int(math.ceil((xe[-1] - xe[0]) / res))
    H = int(math.ceil((ye[-1] - ye[0]) / res))
    img = Image.new("1", (W, H), 0)
    dr = ImageDraw.Draw(img)

    def px(coords):
        return [((x - xe[0]) / res, (y - ye[0]) / res) for x, y in coords]
    for g in geoms:
        for p in getattr(g, "geoms", [g]):
            if p.is_empty or p.geom_type != "Polygon":
                continue
            dr.polygon(px(p.exterior.coords), fill=1)
            for r in p.interiors:
                dr.polygon(px(r.coords), fill=0)
    a = np.asarray(img, dtype=np.float32)                       # (H, W): row = y
    xc = xe[0] + (np.arange(W) + 0.5) * res
    yc = ye[0] + (np.arange(H) + 0.5) * res
    ix0 = np.searchsorted(xc, xe[:-1])
    iy0 = np.searchsorted(yc, ye[:-1])
    sx = np.add.reduceat(a, ix0, axis=1)                         # (H, nx)
    s = np.add.reduceat(sx, iy0, axis=0)                         # (ny, nx)
    cx = np.diff(np.append(ix0, W))
    cy = np.diff(np.append(iy0, H))
    cnt = np.outer(cy, cx).astype(np.float64)
    frac = np.where(cnt > 0, s / np.maximum(cnt, 1), 0.0)
    return frac.T                                                # (nx, ny)


# ------------------------------------------------------------------ air
def _air(T):
    """k (W/m/K), nu (m^2/s), Pr of air at T (K)."""
    return 0.02624 * (T / 300.0) ** 0.8, 1.568e-5 * (T / 300.0) ** 1.75, 0.707


def h_natural(dT: float, t_amb_k: float, L: float, where: str) -> float:
    """Natural-convection coefficient (W/m^2/K) of a plate at dT above ambient.
    where: 'up' (hot side facing up), 'down' (hot side facing down), 'vertical'."""
    if dT <= 1e-6:
        dT = 1e-6
    tf = t_amb_k + dT / 2.0
    k, nu, pr = _air(tf)
    ra = 9.81 * (1.0 / tf) * dT * L ** 3 / (nu * nu / pr)
    if where == "up":
        nu_ = 0.54 * ra ** 0.25 if ra < 1e7 else 0.15 * ra ** (1.0 / 3.0)
    elif where == "down":
        nu_ = 0.52 * ra ** 0.2
    else:
        nu_ = (0.825 + 0.387 * ra ** (1.0 / 6.0) / (1 + (0.492 / pr) ** (9.0 / 16.0)) ** (8.0 / 27.0)) ** 2
    return nu_ * k / L


# ------------------------------------------------------------------ build
def build(op_dir: str, fab_dir: str, s: ThermalSettings, log=print) -> dict:
    import pyvista as pv
    from .importer import load_fab_outputs
    from .pypeec_gen import _copper_index, _feature_geom

    case = json.load(open(os.path.join(op_dir, "case.json")))["case"]
    t_op = float(case.get("copper_temp_c", 20.0))
    layers = case["grid"]["layers"]                       # top -> bottom: [tag, n, real mm, wanted mm]
    # component layers (cmpT2, cmpT above the board, cmpB, cmpB2 below): the parts' blocks and leads, not board
    is_part = [L[0].startswith("cmp") for L in layers]
    n_cu = sum(1 for L in layers if L[0].startswith("cu"))

    # --- losses per voxel
    from .layout import op_results_dir
    g = pv.read(os.path.join(op_results_dir(op_dir), "combined.vtu"))
    cen = np.asarray(g.cell_centers().points, float)
    p_w = np.asarray(g.cell_data["loss_mW"], float) * 1e-3
    keep = p_w > 0
    cen, p_w = cen[keep], p_w[keep]
    p_total = float(p_w.sum())
    log(f"loss voxels: {len(p_w)}, total {p_total * 1e3:.1f} mW, copper at {t_op:g} degC in the operating point")
    # voxel z (from the bottom, voxel thicknesses) -> stack layer index + fraction inside it
    zb, z = [], 0.0
    for L in reversed(layers):
        zb.append((z, z + L[2]))
        z += L[2]
    zb = zb[::-1]                                         # top -> bottom, (z0, z1) voxel heights
    lay_idx = np.full(len(cen), -1)
    lay_frac = np.zeros(len(cen))
    for j, (z0, z1) in enumerate(zb):
        sel = (cen[:, 2] >= z0 - 1e-9) & (cen[:, 2] < z1 + 1e-9) & (lay_idx < 0)
        lay_idx[sel] = j
        lay_frac[sel] = (cen[sel, 2] - z0) / max(z1 - z0, 1e-12)
    if (lay_idx < 0).any():
        raise ThermalError("some loss voxels are outside the stackup")

    # --- board model (all copper, holes, outline)
    t0 = time.time()
    model = load_fab_outputs(fab_dir)
    log(f"fab files read in {time.time() - t0:.0f} s: {len(model.features)} copper features, {len(model.vias)} holes")
    outline = board_outline(fab_dir)
    if outline is None:
        from shapely.geometry import box
        xs = [v for f in model.features for v in (_feature_geom(f).bounds[0::2] if _feature_geom(f) else [])]
        ys = [v for f in model.features for v in (_feature_geom(f).bounds[1::2] if _feature_geom(f) else [])]
        outline = box(min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1)
        log("no board outline found in the fab files: the copper's bounding box + 1 mm is used")
    bx0, by0, bx1, by1 = outline.bounds
    log(f"board outline {bx1 - bx0:.1f} x {by1 - by0:.1f} mm, area {outline.area / 100:.1f} cm^2")

    # --- grid
    fx0, fy0 = cen[:, 0].min() - s.margin_mm, cen[:, 1].min() - s.margin_mm
    fx1, fy1 = cen[:, 0].max() + s.margin_mm, cen[:, 1].max() + s.margin_mm
    if s.heatsink and s.hs_region_mm:
        hx0, hy0, hx1, hy1 = s.hs_region_mm
        fx0, fy0, fx1, fy1 = min(fx0, hx0), min(fy0, hy0), max(fx1, hx1), max(fy1, hy1)
    xe = graded_edges(bx0, bx1, fx0, fx1, s.cell_fine_mm, s.cell_max_mm, s.growth)
    ye = graded_edges(by0, by1, fy0, fy1, s.cell_fine_mm, s.cell_max_mm, s.growth)
    zcells = []                                           # top -> bottom: (stack index, kind, thickness mm)
    for j, L in enumerate(layers):
        t = float(L[3])
        if is_part[j]:
            continue
        if L[0].startswith("cu"):
            zcells.append((j, "cu", t))
        else:
            n = max(1, int(math.ceil(t / s.dielectric_cell_mm - 1e-9)))
            zcells += [(j, "di", t / n)] * n
    zcells = zcells[::-1]                                 # bottom -> top
    ze = np.concatenate([[0.0], np.cumsum([c[2] for c in zcells])])
    nx, ny, nz = len(xe) - 1, len(ye) - 1, len(zcells)
    log(f"grid {nx} x {ny} x {nz} = {nx * ny * nz / 1e6:.2f} million cells (fine {s.cell_fine_mm:g} mm over "
        f"{fx1 - fx0:.0f} x {fy1 - fy0:.0f} mm, up to {s.cell_max_mm:g} mm)")

    # --- board mask and copper fraction per layer
    res = min(s.cell_fine_mm / 4.0, 0.0625)
    t0 = time.time()
    inside = _raster_fraction([outline], xe, ye, res) >= 0.5
    cu_geoms = [[] for _ in range(n_cu)]
    for f in model.features:
        gg = _feature_geom(f)
        if gg is None or gg.is_empty:
            continue
        cu_geoms[_copper_index(f.layer, n_cu)].append(gg)
    cu_frac = [_raster_fraction(cu_geoms[i], xe, ye, res) for i in range(n_cu)]
    log(f"copper rasterised in {time.time() - t0:.0f} s; copper share per layer: "
        + ", ".join(f"L{i + 1} {100 * (cu_frac[i] * _areas(xe, ye))[inside].sum() / _areas(xe, ye)[inside].sum():.0f} %"
                    for i in range(n_cu)))
    # via barrel copper per (x, y) cell
    via_a = np.zeros((nx, ny))
    t_pl = s.via_plating_um * 1e-3
    for v in model.vias:
        if not v.is_plated or v.drill_dia <= 0:
            continue
        i = np.searchsorted(xe, v.x) - 1
        j = np.searchsorted(ye, v.y) - 1
        if 0 <= i < nx and 0 <= j < ny:
            wall = v.barrel_mm if v.barrel_mm else math.pi * v.drill_dia
            via_a[i, j] += wall * t_pl
    phi = np.minimum(via_a / _areas(xe, ye), 1.0)

    # --- per-cell properties (index order: ix, iy, iz)
    kx = np.zeros((nx, ny, nz)); kz = np.zeros((nx, ny, nz))
    matkey = np.zeros((nx, ny, nz), dtype=np.int32)
    cu_of_stack = {}
    k = 0
    for j, L in enumerate(layers):
        if L[0].startswith("cu"):
            cu_of_stack[j] = k
            k += 1
    for iz, (j, kind, _t) in enumerate(zcells):
        if kind == "cu":
            f = np.round(cu_frac[cu_of_stack[j]] * 10) / 10.0
            kx[:, :, iz] = f * s.k_cu + (1 - f) * s.k_fr4_xy
            kz[:, :, iz] = f * s.k_cu + (1 - f) * s.k_fr4_z
            matkey[:, :, iz] = (np.round(f * 10)).astype(np.int32)              # 0..10
        else:
            b = np.where(phi < 1e-4, 0, np.clip(np.floor(np.log10(np.maximum(phi, 1e-12)) * 4) + 17, 1, 16)).astype(np.int32)
            for bb in np.unique(b):
                sel = b == bb
                pm = float(phi[sel].mean()) if bb else 0.0
                kz[:, :, iz][sel] = (1 - pm) * s.k_fr4_z + pm * s.k_cu
            kx[:, :, iz] = s.k_fr4_xy
            matkey[:, :, iz] = 100 + b

    # --- heat source per cell
    ixv = np.clip(np.searchsorted(xe, cen[:, 0]) - 1, 0, nx - 1)
    iyv = np.clip(np.searchsorted(ye, cen[:, 1]) - 1, 0, ny - 1)
    izv = np.zeros(len(cen), dtype=int)
    in_part = np.array([is_part[j] for j in lay_idx], bool)
    for j in np.unique(lay_idx[~in_part]):
        cand = [iz for iz, c in enumerate(zcells) if c[0] == j]          # bottom -> top
        sel = lay_idx == j
        # fraction measured from the layer bottom; cand is bottom -> top
        pos = np.minimum((lay_frac[sel] * len(cand)).astype(int), len(cand) - 1)
        izv[sel] = np.array(cand)[pos]
    P_cu = np.zeros((nx, ny, nz))
    P_parts = np.zeros((nx, ny, nz))
    np.add.at(P_cu, (ixv[~in_part], iyv[~in_part], izv[~in_part]), p_w[~in_part])
    p_parts = float(p_w[in_part].sum())
    if p_parts > 0:
        # the parts' loss (blocks between the pads and their leads): into the outer copper layer of their side,
        # each voxel moved to the nearest part voxel that sits over copper (the leads on the pads), so the heat
        # enters the board where the part is soldered; or left out
        first_board = min(j for j in range(len(layers)) if not is_part[j])
        cu_z = [iz for iz, c in enumerate(zcells) if c[1] == "cu"]
        top_side = lay_idx < first_board
        if s.parts_heat == "pads":
            from scipy.spatial import cKDTree
            for side, iz_out in ((True, max(cu_z)), (False, min(cu_z))):
                sel = in_part & (top_side == side)
                if not sel.any():
                    continue
                f_out = cu_frac[cu_of_stack[zcells[iz_out][0]]]
                over = sel & (f_out[ixv, iyv] >= 0.5)
                tx, ty = ixv[sel], iyv[sel]
                if over.any():
                    _d, nn_ = cKDTree(cen[over, :2]).query(cen[sel, :2])
                    tx, ty = ixv[over][nn_], iyv[over][nn_]
                np.add.at(P_parts, (tx, ty, np.full(len(tx), iz_out)), p_w[sel])
            log(f"parts (component blocks and their leads, outside the board): {p_parts * 1e3:.1f} mW, put into the "
                f"outer copper under their leads (not scaled with temperature)")
        else:
            log(f"parts (component blocks and their leads, outside the board): {p_parts * 1e3:.1f} mW, left out")
    P = P_cu + P_parts
    vol = _areas(xe, ye)[:, :, None] * np.diff(ze)[None, None, :] * 1e-9   # m^3
    exists = np.repeat(inside[:, :, None], nz, axis=2)
    lost = P[~exists].sum()
    if lost > 1e-6 * p_total:
        log(f"warning: {lost * 1e3:.2f} mW of loss lies outside the board outline and is dropped")
        P_cu[~exists] = 0.0
        P_parts[~exists] = 0.0
        P = P_cu + P_parts
    # check: the loss of the copper-layer voxels should sit in cells that the fab files call copper
    cu_iz = np.array([c[1] == "cu" for c in zcells])
    f_all = np.zeros((nx, ny, nz))
    for iz, (j, kind, _t) in enumerate(zcells):
        if kind == "cu":
            f_all[:, :, iz] = cu_frac[cu_of_stack[j]]
    p_cu = P[:, :, cu_iz].sum()
    p_off = P[:, :, cu_iz][f_all[:, :, cu_iz] < 0.5].sum()
    log(f"check: {100 * p_off / max(p_cu, 1e-30):.2f} % of the copper-layer loss lies in cells with < 50 % copper "
        f"(cell edges along the copper edge; a large value means the layers or positions do not match)")
    q = P / vol
    qbin = np.zeros((nx, ny, nz), dtype=np.int32)
    pos = q > 0
    if pos.any():
        qmax = q[pos].max()
        qbin[pos] = np.clip(np.floor(np.log10(q[pos] / qmax) * 24) + 121, 1, 121).astype(np.int32)

    # --- bodies: unique (material class, source class, share of the parts' heat in 1/4 steps)
    with np.errstate(invalid="ignore", divide="ignore"):
        sbin = np.where(P > 0, np.round(4 * P_parts / np.where(P > 0, P, 1.0)), 0).astype(np.int64)
    key = (matkey.astype(np.int64) * 1000 + qbin) * 8 + sbin
    key[~exists] = -1
    uk, inv = np.unique(key[exists], return_inverse=True)
    body = np.zeros((nx, ny, nz), dtype=np.int32)
    body[exists] = inv + 1
    bodies = []
    flat_kx, flat_kz = kx[exists], kz[exists]
    flat_P, flat_V, flat_Pp = P[exists], vol[exists], P_parts[exists]
    for b, kk in enumerate(uk, start=1):
        sel = inv == b - 1
        Vb = flat_V[sel].sum()
        has_q = bool((kk // 8) % 1000)
        bodies.append(dict(id=b, kx=float(np.average(flat_kx[sel], weights=flat_V[sel])),
                           kz=float(np.average(flat_kz[sel], weights=flat_V[sel])),
                           q=float(flat_P[sel].sum() / Vb) if has_q else 0.0,
                           q_parts=float(flat_Pp[sel].sum() / Vb) if has_q else 0.0, n=int(sel.sum())))
    log(f"{len(bodies)} property classes (bodies); heat in the mesh {P.sum() * 1e3:.1f} mW")
    return dict(xe=xe, ye=ye, ze=ze, zcells=zcells, exists=exists, body=body, bodies=bodies, P=P, vol=vol,
                P_cu=P_cu, P_parts=P_parts, p_parts_op=p_parts,
                kx=kx, kz=kz, q=q, inside=inside, cu_frac=cu_frac, cu_of_stack=cu_of_stack, layers=layers,
                n_cu=n_cu, p_total=p_total, t_op=t_op, outline=outline, fine=(fx0, fy0, fx1, fy1),
                case=case, cen=cen, p_w=p_w)


def _areas(xe, ye):
    return np.outer(np.diff(xe), np.diff(ye))


# ------------------------------------------------------------------ Elmer
def write_elmer(m: dict, s: ThermalSettings, case_dir: str, log=print) -> dict:
    xe, ye, ze = m["xe"], m["ye"], m["ze"]
    nx, ny, nz = len(xe) - 1, len(ye) - 1, len(ze) - 1
    ex = m["exists"]
    mesh = os.path.join(case_dir, "mesh")
    os.makedirs(mesh, exist_ok=True)
    # nodes
    used = np.zeros((nx + 1, ny + 1, nz + 1), bool)
    ci = np.argwhere(ex)
    for dx in (0, 1):
        for dy in (0, 1):
            for dz in (0, 1):
                used[ci[:, 0] + dx, ci[:, 1] + dy, ci[:, 2] + dz] = True
    nid = np.zeros(used.shape, dtype=np.int64)
    nid[used] = np.arange(1, used.sum() + 1)
    nn = int(used.sum())
    pts = np.argwhere(used)
    X = np.stack([xe[pts[:, 0]], ye[pts[:, 1]], ze[pts[:, 2]]], 1) * 1e-3
    with open(os.path.join(mesh, "mesh.nodes"), "w") as fh:
        np.savetxt(fh, np.column_stack([np.arange(1, nn + 1), -np.ones(nn), X]), fmt="%d %d %.9e %.9e %.9e")
    # elements (808: VTK hexahedron order)
    i, j, k = ci[:, 0], ci[:, 1], ci[:, 2]
    corners = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]
    en = np.stack([nid[i + a, j + b, k + c] for a, b, c in corners], 1)
    ne = len(ci)
    eid = np.zeros(ex.shape, dtype=np.int64)
    eid[ex] = np.arange(1, ne + 1)
    with open(os.path.join(mesh, "mesh.elements"), "w") as fh:
        np.savetxt(fh, np.column_stack([np.arange(1, ne + 1), m["body"][ex], np.full(ne, 808), en]), fmt="%d")
    # boundary faces: a face of an existing cell whose neighbour does not exist
    faces = []                                            # (tag, parent, n1..n4, ix, iy, area m^2, cz)
    hs = s.heatsink
    hx = s.hs_region_mm or None

    def add(dirn, sel_cells, quad):
        if not len(sel_cells):
            return
        a, b, c = sel_cells[:, 0], sel_cells[:, 1], sel_cells[:, 2]
        nds = np.stack([nid[a + p, b + q, c + r] for p, q, r in quad], 1)
        faces.append((dirn, eid[a, b, c], nds, a, b, c))
    pad = np.pad(ex, 1)
    for dirn, (di, dj, dk), quad in (
            ("top", (0, 0, 1), [(0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]),
            ("bottom", (0, 0, -1), [(0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)]),
            ("xm", (-1, 0, 0), [(0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)]),
            ("xp", (1, 0, 0), [(1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)]),
            ("ym", (0, -1, 0), [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)]),
            ("yp", (0, 1, 0), [(0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)])):
        nb = pad[1 + di:1 + di + nx, 1 + dj:1 + dj + ny, 1 + dk:1 + dk + nz]
        add(dirn, np.argwhere(ex & ~nb), quad)
    xc = 0.5 * (xe[:-1] + xe[1:])
    yc = 0.5 * (ye[:-1] + ye[1:])
    rows, tags_area = [], {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
    face_info = []
    for dirn, par, nds, a, b, c in faces:
        if dirn in ("top", "bottom"):
            tag = np.full(len(a), 1 if dirn == "top" else 2)
            area = np.diff(xe)[a] * np.diff(ye)[b] * 1e-6
            if hs and s.hs_side == dirn:
                inr = np.ones(len(a), bool) if not hx else ((xc[a] >= hx[0]) & (xc[a] <= hx[2]) &
                                                            (yc[b] >= hx[1]) & (yc[b] <= hx[3]))
                tag[inr] = 4
        else:
            tag = np.full(len(a), 3)
            if dirn in ("xm", "xp"):
                area = np.diff(ye)[b] * np.diff(ze)[c] * 1e-6
            else:
                area = np.diff(xe)[a] * np.diff(ze)[c] * 1e-6
        for t in (1, 2, 3, 4):
            tags_area[t] += float(area[tag == t].sum())
        rows.append(np.column_stack([tag, par, np.zeros(len(a), dtype=np.int64), np.full(len(a), 404), nds]))
        face_info.append((tag, nds, area))
    R = np.vstack(rows)
    nb_ = len(R)
    with open(os.path.join(mesh, "mesh.boundary"), "w") as fh:
        np.savetxt(fh, np.column_stack([np.arange(1, nb_ + 1), R]), fmt="%d")
    with open(os.path.join(mesh, "mesh.header"), "w") as fh:
        fh.write(f"{nn} {ne} {nb_}\n2\n808 {ne}\n404 {nb_}\n")
    log(f"Elmer mesh: {nn} nodes, {ne} elements, {nb_} boundary faces")

    # --- sif
    ta = s.t_amb_c + K0
    ths = (s.hs_temp_c if s.hs_temp_c is not None else s.t_amb_c) + K0
    ob = m["outline"]
    L_h = ob.area / ob.length * 1e-3                       # horizontal plate: area / perimeter
    L_v = (ob.bounds[3] - ob.bounds[1]) * 1e-3             # vertical: the height (y extent)
    dts = np.concatenate([[0.0, 0.5, 1, 2, 3, 5, 7.5], np.arange(10, 301, 5.0)])

    def htab(where, L):
        return "\n".join(f"    {ta + dt:.3f} {h_natural(dt, ta, L, where):.5f}" for dt in dts)
    if s.orientation == "vertical":
        h_top = h_bot = h_edge = ("vertical", L_v)
    else:
        h_top, h_bot, h_edge = ("up", L_h), ("down", L_h), ("vertical", max(L_v, 1e-3))
    if s.hs_r_mode == "total":
        a_hs = tags_area[4]
        if a_hs <= 0:
            raise ThermalError("the heatsink region covers no board surface")
        h_hs = 1.0 / (s.hs_r_value * a_hs)
    else:
        h_hs = 1.0 / (s.hs_r_value * 1e-4)
    a_ = ALPHA_CU

    def scale(tk):
        return (1 + a_ * (tk - K0 - 20)) / (1 + a_ * (m["t_op"] - 20)) if s.scale_loss_with_t else 1.0

    def heat(b, tk):
        qp = b.get("q_parts", 0.0)
        return (b["q"] - qp) * scale(tk) + qp
    L = ["Header", '  Mesh DB "." "mesh"', "End", "",
         "Simulation", "  Max Output Level = 5", "  Coordinate System = Cartesian 3D",
         "  Simulation Type = Steady State", "  Steady State Max Iterations = 1", "  Output Intervals = 1",
         "End", "", "Constants", "  Stefan Boltzmann = 5.670374419e-08", "End", "",
         "Solver 1", "  Equation = Heat Equation", '  Procedure = "HeatSolve" "HeatSolver"', "  Variable = Temperature",
         "  Linear System Solver = Iterative", "  Linear System Iterative Method = BiCGStab",
         "  Linear System Max Iterations = 10000", "  Linear System Convergence Tolerance = 1.0e-10",
         "  Linear System Preconditioning = ILU0", "  Linear System Residual Output = 200",
         f"  Nonlinear System Max Iterations = {s.max_nonlinear}", "  Nonlinear System Convergence Tolerance = 1.0e-6",
         "  Nonlinear System Newton After Iterations = 4", "  Nonlinear System Newton After Tolerance = 1.0e-3",
         "  Nonlinear System Relaxation Factor = 1.0", "  Steady State Convergence Tolerance = 1.0e-6", "End", "",
         "Solver 2", "  Exec Solver = After Simulation", '  Equation = "ResultOutput"',
         '  Procedure = "ResultOutputSolve" "ResultOutputSolver"', '  Output File Name = "thermal"',
         "  Vtu Format = True", "  Binary Output = True", "  Single Precision = False", "End", "",
         "Equation 1", "  Active Solvers(1) = 1", "End", "",
         "Initial Condition 1", f"  Temperature = {ta + 10:.3f}", "End", ""]
    for b in m["bodies"]:
        L += [f"Body {b['id']}", f"  Target Bodies(1) = {b['id']}", "  Equation = 1", f"  Material = {b['id']}",
              "  Initial Condition = 1"]
        if b["q"] > 0:
            L.append(f"  Body Force = {b['id']}")
        L += ["End", f"Material {b['id']}", "  Density = 1.0",
              f"  Heat Conductivity(3,3) = {b['kx']:.6g} 0 0 0 {b['kx']:.6g} 0 0 0 {b['kz']:.6g}", "End"]
        if b["q"] > 0:
            L += [f"Body Force {b['id']}", "  Heat Source = Variable Temperature",
                  "    Real", f"      150.0 {heat(b, 150.0):.8g}", f"      900.0 {heat(b, 900.0):.8g}",
                  "    End", "End"]
    L.append("")

    def bc(n, tag, hdef, rad):
        out = [f"Boundary Condition {n}", f"  Target Boundaries(1) = {tag}", f"  External Temperature = {ta:.3f}"]
        if hdef is not None:
            out += ["  Heat Transfer Coefficient = Variable Temperature", "    Real", htab(*hdef), "    End"]
        if rad:
            out += ["  Radiation = Idealized", f"  Emissivity = {s.emissivity:g}"]
        return out + ["End", ""]
    L += bc(1, 1, h_top if s.cool_top else None, s.cool_top)
    L += bc(2, 2, h_bot if s.cool_bottom else None, s.cool_bottom)
    L += bc(3, 3, h_edge if s.cool_edges else None, s.cool_edges)
    if s.heatsink:
        L += ["Boundary Condition 4", "  Target Boundaries(1) = 4", f"  External Temperature = {ths:.3f}",
              f"  Heat Transfer Coefficient = {h_hs:.6g}", "End", ""]
    with open(os.path.join(case_dir, "case.sif"), "w") as fh:
        fh.write("\n".join(L))
    with open(os.path.join(case_dir, "ELMERSOLVER_STARTINFO"), "w") as fh:
        fh.write("case.sif\n1\n")
    return dict(nodes=X, nid=nid, used=used, face_info=face_info, tags_area=tags_area, h_hs=h_hs, ta=ta, ths=ths,
                L_h=L_h, L_v=L_v, hdefs=dict(top=h_top, bottom=h_bot, edge=h_edge), n_nodes=nn, n_el=ne)


def find_elmer() -> str:
    for p in (shutil.which("ElmerSolver"), r"C:\Program Files\Elmer 9.0-Release\bin\ElmerSolver.exe"):
        if p and os.path.exists(p):
            return p
    try:
        from PySide6.QtCore import QSettings
        d = QSettings("PCBParasiticExtractor", "PCBParasiticExtractor").value("elmer_bin_dir", "")
        p = os.path.join(d, "ElmerSolver.exe") if d else ""
        if p and os.path.exists(p):
            return p
    except Exception:                                             # noqa: BLE001
        pass
    raise ThermalError("ElmerSolver not found: set the Elmer bin folder (Extract > Set Elmer Bin Directory)")


def find_mpi(solver: str):
    """(mpiexec, ElmerGrid, ElmerSolver_mpi) for a parallel run, or a str saying what is missing.
    ElmerSolver_mpi and ElmerGrid sit beside ElmerSolver; mpiexec is Microsoft MPI's (MSMPI_BIN, PATH, the
    default install folder)."""
    d = os.path.dirname(solver)
    smpi, grid = os.path.join(d, "ElmerSolver_mpi.exe"), os.path.join(d, "ElmerGrid.exe")
    mpx = None
    for p in (os.path.join(os.environ.get("MSMPI_BIN", ""), "mpiexec.exe") if os.environ.get("MSMPI_BIN") else None,
              shutil.which("mpiexec"), r"C:\Program Files\Microsoft MPI\Bin\mpiexec.exe"):
        if p and os.path.exists(p):
            mpx = p
            break
    missing = [n for n, p in (("ElmerSolver_mpi.exe (in the Elmer bin folder)", smpi if os.path.exists(smpi) else None),
                              ("ElmerGrid.exe (in the Elmer bin folder)", grid if os.path.exists(grid) else None),
                              ("mpiexec.exe (Microsoft MPI)", mpx)) if not p]
    return ", ".join(missing) if missing else (mpx, grid, smpi)


def max_cores() -> int:
    return max(1, os.cpu_count() or 1)


# ------------------------------------------------------------------ progress
# The thermal run prints 'PROGRESS <0..1> <text>' lines; the main window turns them into its progress bar
# (and keeps them out of run.log). Shares of the whole run: model 0-4 %, Elmer files 4-6 %, ElmerSolver
# 6-96 %, maps and report 96-100 %.
P_BUILD, P_WRITE, P_ELMER, P_POST = 0.0, 0.04, 0.06, 0.96


def progress(frac: float, text: str) -> None:
    print(f"PROGRESS {min(max(frac, 0.0), 1.0):.4f} {text}", flush=True)


def _fmt_s(t: float) -> str:
    t = max(0.0, t)
    return f"{t / 60:.0f} min" if t >= 90 else f"{t:.0f} s"


class ElmerProgress:
    """Progress of ElmerSolver's steady heat solve from its output lines. Every temperature (nonlinear)
    iteration = assembly (~10 %) + the linear solve, whose residual falls (on a log scale) from its first
    printed value to the linear tolerance. The number of iterations needed comes from how fast the relative
    change falls towards the nonlinear tolerance (geometric extrapolation; 5 assumed at the start)."""
    import re as _re
    _it = _re.compile(r"TEMPERATURE ITERATION\s+(\d+)")
    _asm = _re.compile(r"^:\s*\.*\s*(\d+)%")
    _res = _re.compile(r"^\s*(\d+)\s+([0-9.]+E[+-]?\d+)\s*$")
    _chg = _re.compile(r"ComputeChange: NS \(ITER=(\d+)\).*?\(\s*[0-9.E+-]+\s+([0-9.E+-]+)\s*\)")

    def __init__(self, lin_tol: float = 1e-10, nl_tol: float = 1e-6, nl_max: int = 60, guess: int = 5):
        self.lin_tol, self.nl_tol, self.nl_max = lin_tol, nl_tol, nl_max
        self.k, self.n_est, self.within = 0, guess, 0.0
        self.r_first, self.r = None, None
        self.changes = {}
        self.phase = "starting"
        self.frac = 0.0

    def feed(self, line: str):
        """Returns (fraction of the Elmer solve 0..1, text) when the line moved it, else None."""
        m = self._it.search(line)
        if m:
            self.k = int(m.group(1))
            self.n_est = max(self.n_est, self.k)
            self.within, self.r_first, self.r, self.phase = 0.0, None, None, "assembling the matrix"
            return self._out()
        if self.k == 0:
            return None
        m = self._asm.match(line)
        if m:
            self.within = max(self.within, 0.1 * int(m.group(1)) / 100.0)
            self.phase = f"assembling the matrix ({m.group(1)} %)"
            return self._out()
        m = self._res.match(line)
        if m:
            r = float(m.group(2))
            if r <= 0:
                return None
            if self.r_first is None:
                self.r_first = max(r, self.lin_tol * 10)
            self.r = r
            span = math.log10(self.r_first) - math.log10(self.lin_tol)
            done = (math.log10(self.r_first) - math.log10(max(r, self.lin_tol))) / span if span > 0 else 1.0
            self.within = max(self.within, 0.1 + 0.88 * min(max(done, 0.0), 1.0))
            self.phase = (f"linear solve, {m.group(1)} steps, residual {r:.1e} (target {self.lin_tol:.0e})")
            return self._out()
        m = self._chg.search(line)
        if m:
            k, c = int(m.group(1)), float(m.group(2))
            self.changes[k] = c
            self.within = 1.0
            if c <= self.nl_tol:
                self.n_est = k
            elif k >= 2:
                prev = self.changes.get(k - 1)
                ratio = c / prev if (prev and k >= 3 and 0 < c < prev) else 0.05   # iteration 1 always says 2.0
                rem = math.ceil(math.log(self.nl_tol / c) / math.log(ratio)) if ratio < 1 else self.nl_max
                self.n_est = min(self.nl_max, max(k + 1, k + rem))
            self.phase = f"iteration done, change {c:.1e} (converged below {self.nl_tol:.0e})"
            return self._out()
        return None

    def _out(self):
        f = (self.k - 1 + self.within) / max(self.n_est, 1)
        self.frac = max(self.frac, min(f, 0.999))
        return self.frac, f"temperature iteration {self.k} of ~{self.n_est}: {self.phase}"


def run_elmer(case_dir: str, log=print, nl_max: int = 60, n_cores: int = 1) -> None:
    """ElmerSolver on case.sif. n_cores > 1: ElmerGrid splits the mesh into n_cores parts (METIS, by elements;
    mesh\\partitioning.<n>) and mpiexec runs ElmerSolver_mpi on them; the result is then thermal_t0001.pvtu with
    one .vtu per part. Same equations and tolerances: the temperatures agree with the serial solve (2e-7 K on
    the test board); the per-part ILU0 preconditioner is weaker, so the linear solve needs a few more steps."""
    exe = find_elmer()
    t0 = time.time()
    env = dict(os.environ, GFORTRAN_UNBUFFERED_PRECONNECTED="y",   # Elmer's output line by line, not in blocks
               OMP_NUM_THREADS="1")                                 # one thread per MPI part
    n = max(1, min(int(n_cores or 1), max_cores()))
    cmd = [exe, "case.sif"]
    if n > 1:
        mpi = find_mpi(exe)
        if isinstance(mpi, str):
            log(f"Parallel run not possible (missing: {mpi}); ElmerSolver runs on one core")
            n = 1
        else:
            mpx, grid, smpi = mpi
            progress(P_ELMER, f"ElmerGrid: splitting the mesh into {n} parts")
            r = subprocess.run([grid, "2", "2", "mesh", "-partdual", "-metiskway", str(n)], cwd=case_dir,
                               capture_output=True, text=True, errors="replace")
            with open(os.path.join(case_dir, "elmergrid.log"), "w") as fh:
                fh.write(r.stdout + r.stderr)
            if r.returncode != 0 or not os.path.isdir(os.path.join(case_dir, "mesh", f"partitioning.{n}")):
                raise ThermalError(f"ElmerGrid could not split the mesh into {n} parts (exit {r.returncode}):\n"
                                   + (r.stdout + r.stderr)[-1500:])
            cmd = [mpx, "-n", str(n), smpi, "case.sif"]
    log(f"ElmerSolver on {n} core{'s' if n > 1 else ''}" + (" (mesh split in parts, MPI)" if n > 1 else ""))
    who = "ElmerSolver" if n == 1 else f"ElmerSolver on {n} cores"
    prog = ElmerProgress(nl_max=nl_max)
    progress(P_ELMER, "ElmerSolver: reading the mesh")
    last = 0.0
    with open(os.path.join(case_dir, "elmer.log"), "w") as fh:
        p = subprocess.Popen(cmd, cwd=case_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors="replace", bufsize=1, env=env)
        for line in p.stdout:                       # text mode: a '\r' of the assembly dots ends a line too
            fh.write(line)
            fh.flush()
            got = prog.feed(line)
            if got is None:
                continue
            now = time.time()
            if now - last < 0.5 and "ITERATION" not in line:
                continue
            last = now
            f, txt = got
            el = now - t0
            eta = f", about {_fmt_s(el * (1 - f) / f)} left" if f > 0.05 else ""
            progress(P_ELMER + (P_POST - P_ELMER) * f, f"{who} ({_fmt_s(el)}{eta}): {txt}")
        r_code = p.wait()
    txt = open(os.path.join(case_dir, "elmer.log"), errors="replace").read()
    if r_code != 0 or "ALL DONE" not in txt:
        raise ThermalError(f"ElmerSolver failed (exit {r_code}); see {os.path.join(case_dir, 'elmer.log')}:\n"
                           + txt[-1500:])
    log(f"Elmer solved in {time.time() - t0:.0f} s")


# ------------------------------------------------------------------ results
def post(m: dict, e: dict, s: ThermalSettings, case_dir: str, out_dir: str, log=print) -> dict:
    import glob
    import pyvista as pv
    import re
    # the newest result: thermal_t0001.vtu (one core) or thermal_t0001.pvtu (parallel; its parts are
    # thermal_<n>np<k>_t0001.vtu, read through the .pvtu)
    vtus = [f for f in glob.glob(os.path.join(case_dir, "**", "thermal*.*vtu"), recursive=True)
            if f.endswith(".pvtu") or (f.endswith(".vtu") and not re.search(r"_\d+np\d+_", os.path.basename(f)))]
    vtus.sort(key=os.path.getmtime)
    if not vtus:
        raise ThermalError("Elmer wrote no result file")
    g = pv.read(vtus[-1])
    T = np.asarray(g.point_data["temperature"] if "temperature" in g.point_data else g.point_data["Temperature"], float)
    pts = np.asarray(g.points)
    if len(pts) == len(e["nodes"]) and np.abs(pts - e["nodes"]).max() < 1e-9:
        Tn = T
    else:                                   # other node order, or the parts of a parallel run (shared nodes twice)
        from scipy.spatial import cKDTree
        d, ix = cKDTree(pts).query(e["nodes"])
        if d.max() > 1e-8:
            raise ThermalError("cannot match Elmer's nodes to the mesh")
        Tn = T[ix]
    Tn_c = Tn - K0
    # node temperature on the grid -> cell temperature (mean of its 8 nodes)
    xe, ye, ze = m["xe"], m["ye"], m["ze"]
    nx, ny, nz = len(xe) - 1, len(ye) - 1, len(ze) - 1
    Tg = np.full((nx + 1, ny + 1, nz + 1), np.nan)
    Tg[e["used"]] = Tn_c
    Tc = np.zeros((nx, ny, nz))
    for a in (0, 1):
        for b in (0, 1):
            for c in (0, 1):
                Tc += Tg[a:a + nx, b:b + ny, c:c + nz]
    Tc /= 8.0
    Tc[~m["exists"]] = np.nan
    ex = m["exists"]
    vol = np.diff(xe)[:, None, None] * np.diff(ye)[None, :, None] * np.diff(ze)[None, None, :]

    # heat balance: generated (with the temperature scaling) vs leaving through the surfaces
    sc = (1 + ALPHA_CU * (Tc - 20)) / (1 + ALPHA_CU * (m["t_op"] - 20)) if s.scale_loss_with_t else np.ones_like(Tc)
    q_gen = float(np.nansum(m["P_cu"] * sc) + m["P_parts"].sum())
    ta, ths = e["ta"], e["ths"]
    out = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
    for tag, nds, area in e["face_info"]:
        Tf = Tn[nds - 1].mean(1)
        for t in (1, 2, 3, 4):
            sel = tag == t
            if not sel.any():
                continue
            if t == 4:
                out[4] += float((e["h_hs"] * (Tf[sel] - ths) * area[sel]).sum())
                continue
            cooled = {1: s.cool_top, 2: s.cool_bottom, 3: s.cool_edges}[t]
            if not cooled:
                continue
            where, L = e["hdefs"][{1: "top", 2: "bottom", 3: "edge"}[t]]
            hh = np.array([h_natural(dt, ta, L, where) for dt in (Tf[sel] - ta)])
            out[t] += float((hh * (Tf[sel] - ta) * area[sel]).sum()
                            + (s.emissivity * SIGMA_SB * (Tf[sel] ** 4 - ta ** 4) * area[sel]).sum())
    q_out = sum(out.values())

    # where the loss is: cells with a source
    src = (m["P_cu"] > 0) & ex                             # the net's copper (its own loss)
    w = m["P_cu"][src]
    i_max = np.nanargmax(np.where(ex, Tc, -np.inf))
    a, b, c = np.unravel_index(i_max, Tc.shape)
    xc = 0.5 * (xe[:-1] + xe[1:]); yc = 0.5 * (ye[:-1] + ye[1:]); zc = 0.5 * (ze[:-1] + ze[1:])
    zc_layer = {}
    for iz, (j, kind, _t) in enumerate(m["zcells"]):
        if kind == "cu":
            zc_layer[iz] = m["cu_of_stack"][j] + 1
    per_layer = {}
    for iz, Lno in sorted(zc_layer.items(), key=lambda kv: kv[1]):
        sel = src[:, :, iz]
        if sel.any():
            t_l = Tc[:, :, iz][sel]
            per_layer[f"L{Lno}"] = dict(max=float(t_l.max()), mean=float(np.average(t_l, weights=m["P_cu"][:, :, iz][sel])))
    summary = dict(
        t_amb_c=s.t_amb_c, t_max_c=float(np.nanmax(Tc)), t_max_at_mm=[float(xc[a]), float(yc[b]), float(zc[c])],
        t_max_layer=zc_layer.get(c), t_net_max_c=float(Tc[src].max()), t_net_mean_c=float(np.average(Tc[src], weights=w)),
        t_board_mean_c=float(np.average(Tc[ex], weights=vol[ex])), per_layer=per_layer, q_gen_W=q_gen, q_out_W=q_out,
        q_out_by=dict(top=out[1], bottom=out[2], edges=out[3], heatsink=out[4]), loss_op_W=m["p_total"], op_dir=m.get("op_dir", ""),
        t_op_c=m["t_op"], settings=asdict(s), parts_loss_W=float(m["p_parts_op"]),
        parts_heat_W=float(m["P_parts"].sum()), board_loss_W=float(m["P_cu"].sum()), areas_m2=dict(top=e["tags_area"][1], bottom=e["tags_area"][2],
                                                            edges=e["tags_area"][3], heatsink=e["tags_area"][4]),
        h_heatsink=e["h_hs"], L_char_mm=dict(horizontal=e["L_h"] * 1e3, vertical=e["L_v"] * 1e3),
        grid=dict(nx=nx, ny=ny, nz=nz, cells=int(ex.sum()), nodes=e["n_nodes"], bodies=len(m["bodies"])))
    with open(os.path.join(out_dir, "thermal_summary.json"), "w") as fh:
        json.dump(summary, fh, indent=1)
    # ParaView: the grid with cell temperature, heat source and conductivity
    rg = pv.RectilinearGrid(xe, ye, ze)
    def flat(a):                                           # (nx, ny, nz) -> VTK cell order (x fastest)
        return np.ascontiguousarray(a.transpose(2, 1, 0)).ravel()
    rg.cell_data["T_C"] = flat(np.where(ex, Tc, np.nan)).astype(np.float32)
    rg.cell_data["heat_W_per_mm3"] = flat(np.where(ex, m["q"] * 1e-9, np.nan)).astype(np.float32)
    rg.cell_data["k_xy"] = flat(m["kx"]).astype(np.float32)
    rg.cell_data["k_z"] = flat(m["kz"]).astype(np.float32)
    rg.cell_data["on_board"] = flat(ex.astype(np.uint8))
    lay_no = np.zeros((nx, ny, nz), np.uint8)               # copper layer number (1 = top), 0 = dielectric
    for iz, Lno in zc_layer.items():
        lay_no[:, :, iz] = Lno
    rg.cell_data["layer"] = flat(lay_no)
    rg.save(os.path.join(out_dir, "thermal_grid.vtr"))
    write_paraview_script(out_dir, summary, sorted(set(zc_layer.values())))
    figures(m, Tc, summary, out_dir)
    txt = report_text(summary)
    with open(os.path.join(out_dir, "thermal_report.txt"), "w") as fh:
        fh.write(txt)
    log(txt)
    return summary


def refresh_paraview_script(out_dir: str) -> str:
    """Write open_in_paraview.py again for a finished case (e.g. one made with an older version of the
    script), from thermal_summary.json and the layer numbers in thermal_grid.vtr. Returns its path."""
    import pyvista as pv
    with open(os.path.join(out_dir, "thermal_summary.json"), encoding="utf-8") as fh:
        summary = json.load(fh)
    g = pv.read(os.path.join(out_dir, "thermal_grid.vtr"))
    layers = sorted(int(v) for v in np.unique(np.asarray(g.cell_data["layer"])) if v > 0)
    return write_paraview_script(out_dir, summary, layers)


def write_paraview_script(out_dir: str, summary: dict, layers: list) -> str:
    """open_in_paraview.py next to thermal_grid.vtr (paraview --script=open_in_paraview.py)."""
    st = summary["settings"]
    case = os.path.basename(os.path.normpath(out_dir))
    if case == "Results":                                  # project layout: the case folder is one up
        case = os.path.basename(os.path.dirname(os.path.normpath(out_dir)))
    x, y, _z = summary["t_max_at_mm"]
    title = (f"{case}: ambient {summary['t_amb_c']:g} C"
             + (f", heatsink {st['hs_side']} {st['hs_r_value']:g} "
                f"{'K/W' if st['hs_r_mode'] == 'total' else 'K cm2/W'}" if st.get("heatsink") else ", still air")
             + f"\nhottest {summary['t_max_c']:.1f} C at ({x:.1f}, {y:.1f}) mm"
             + (f", L{summary['t_max_layer']}" if summary.get("t_max_layer") else ""))
    script = (PV_TEMPLATE.replace("@VTR@", repr(os.path.abspath(os.path.join(out_dir, "thermal_grid.vtr")).replace("\\", "/")))
              .replace("@LAYERS@", repr([int(v) for v in layers]))
              .replace("@TMIN@", f"{summary['t_amb_c']:.6g}").replace("@TMAX@", f"{summary['t_max_c']:.6g}")
              .replace("@TITLE@", repr(title)))
    path = os.path.join(out_dir, "open_in_paraview.py")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(script)
    return path


PV_TEMPLATE = """# Generated by PCBParasiticExtractor (board temperature). Open with:  paraview --script=open_in_paraview.py
#
# Pipeline browser (left), click the eye icons to choose what is shown:
#   board (z x10)        the whole board, 3D, thickness exaggerated 10 x, temperature interpolated between the
#                        cell centres (smooth; shown)
#   L1 (top) ...         one copper layer each (all nets' copper and the dielectric share of its cells), seen
#                        from above, smooth: show one at a time for the temperature map of that layer (hidden)
#   isotherms            surfaces of equal temperature through the board (hidden)
#   raw cells: ...       the same, one flat colour per cell = exactly what was solved (hidden): the cells are
#                        fine (the 'Fine cell' setting) around the net with the loss and grow towards the edge
# Colour: T_C (degC). The smooth view averages neighbouring cells, so its brightest spot is a little below the
# hottest cell in the title. Other arrays (raw cells): heat_W_per_mm3 (the loss), k_xy, k_z, layer.
# Coordinates in mm, as in the Gerbers. Elmer's own result (node temperature in K) is elmer/mesh/thermal_t0001.vtu.
import os
from paraview.simple import *

VTR = @VTR@
if not os.path.isfile(VTR):                       # folder moved: look next to this script / in the working dir
    VTR = os.path.join(os.getcwd(), "thermal_grid.vtr")
LAYERS = @LAYERS@
T_MIN, T_MAX = @TMIN@, @TMAX@
TITLE = @TITLE@

view = GetActiveViewOrCreate("RenderView")
src = XMLRectilinearGridReader(registrationName="thermal_grid", FileName=[VTR])
board = Threshold(registrationName="board cells", Input=src)
board.Scalars = ["CELLS", "on_board"]
board.LowerThreshold = 1
board.UpperThreshold = 1
board.ThresholdMethod = "Between"


def smooth(name, inp):
    # cell values -> node values (average of the cells around each node), only from the cells given: the board
    # (no empty space beyond the edge), or one layer (no mixing with the layers above and below)
    c2p = CellDatatoPointData(registrationName=name, Input=inp)
    c2p.ProcessAllArrays = 0
    c2p.CellDataArraytoprocess = ["T_C"]
    c2p.PassCellData = 1
    return c2p


def z10(name, inp):
    t = Transform(registrationName=name, Input=inp)
    t.Transform = "Transform"
    t.Transform.Scale = [1.0, 1.0, 10.0]
    return t


raw = z10("raw cells: board (z x10)", board)
dr = Show(raw, view)
ColorBy(dr, ("CELLS", "T_C"))
Hide(raw, view)
tr = z10("board (z x10)", smooth("board, smooth", board))
d = Show(tr, view)
ColorBy(d, ("POINTS", "T_C"))
d.InterpolateScalarsBeforeMapping = 1
for k in LAYERS:
    tag = " (top)" if k == LAYERS[0] else (" (bottom)" if k == LAYERS[-1] else "")
    th = Threshold(registrationName=f"raw cells: L{k}{tag}", Input=board)
    th.Scalars = ["CELLS", "layer"]
    th.LowerThreshold = k
    th.UpperThreshold = k
    th.ThresholdMethod = "Between"
    dl = Show(th, view)
    ColorBy(dl, ("CELLS", "T_C"))
    Hide(th, view)
    sm = smooth(f"L{k}{tag}", th)
    ds = Show(sm, view)
    ColorBy(ds, ("POINTS", "T_C"))
    ds.InterpolateScalarsBeforeMapping = 1
    Hide(sm, view)
iso = Contour(registrationName="isotherms", Input=tr)
iso.ContourBy = ["POINTS", "T_C"]
iso.Isosurfaces = [T_MIN + f * (T_MAX - T_MIN) for f in (0.25, 0.5, 0.75, 0.9)]
di = Show(iso, view)
ColorBy(di, ("POINTS", "T_C"))
Hide(iso, view)

lut = GetColorTransferFunction("T_C")
lut.ApplyPreset("Inferno (matplotlib)", True)
lut.AutomaticRescaleRangeMode = "Never"
lut.RescaleTransferFunction(T_MIN, T_MAX)
d.SetScalarBarVisibility(view, True)
bar = GetScalarBar(lut, view)
bar.Title = "T (degC)"
bar.ComponentTitle = ""
txt = Text(registrationName="title")
txt.Text = TITLE
dt = Show(txt, view)
dt.WindowLocation = "Upper Left Corner"
dt.FontSize = 14

view.CameraPosition = [0, 0, 1]
view.CameraFocalPoint = [0, 0, 0]
view.CameraViewUp = [0, 1, 0]
view.ResetCamera()
SetActiveSource(tr)
Render()
"""


def report_text(s: dict) -> str:
    st = s["settings"]
    L = [f"Board temperature from the loss of the operating point ({s['loss_op_W'] * 1e3:.1f} mW at "
         f"{s['t_op_c']:g} degC copper)",
         f"Ambient {s['t_amb_c']:g} degC; still air, board {st['orientation']}, emissivity {st['emissivity']:g}"
         + (f"; heatsink on the {st['hs_side']} at {st['hs_temp_c'] if st['hs_temp_c'] is not None else st['t_amb_c']:g} degC, "
            f"{st['hs_r_value']:g} {'K/W over the region' if st['hs_r_mode'] == 'total' else 'K cm2/W'}"
            f" (h = {s['h_heatsink']:.4g} W/m2K)" if st["heatsink"] else ""),
         "",
         f"Hottest point          {s['t_max_c']:8.1f} degC at ({s['t_max_at_mm'][0]:.1f}, {s['t_max_at_mm'][1]:.1f}) mm"
         + (f", L{s['t_max_layer']}" if s.get("t_max_layer") else ""),
         f"Net copper: hottest    {s['t_net_max_c']:8.1f} degC; loss-weighted mean {s['t_net_mean_c']:.1f} degC "
         f"(the operating point assumed {s['t_op_c']:g} degC)",
         f"Board mean             {s['t_board_mean_c']:8.1f} degC",
         "Per layer (net copper): " + ", ".join(f"{k} max {v['max']:.1f} / mean {v['mean']:.1f}"
                                                for k, v in s["per_layer"].items()),
         "",
         f"Heat generated {s['q_gen_W'] * 1e3:.1f} mW" + (" (scaled with the local copper temperature)" if st["scale_loss_with_t"] else ""),
         f"Heat leaving   {s['q_out_W'] * 1e3:.1f} mW  (top {s['q_out_by']['top'] * 1e3:.1f}, bottom "
         f"{s['q_out_by']['bottom'] * 1e3:.1f}, edges {s['q_out_by']['edges'] * 1e3:.1f}, heatsink "
         f"{s['q_out_by']['heatsink'] * 1e3:.1f}); balance {100 * (s['q_out_W'] / s['q_gen_W'] - 1):+.2f} %",
         f"Grid {s['grid']['nx']} x {s['grid']['ny']} x {s['grid']['nz']}, {s['grid']['cells']} cells on the board, "
         f"{s['grid']['bodies']} property classes"]
    if s.get("parts_loss_W"):
        L.insert(2, f"Parts (component blocks and their leads): {s['parts_loss_W'] * 1e3:.1f} mW of the operating "
                    f"point's loss, " + ("put into the board under their leads" if s.get("parts_heat_W")
                                         else "left out (board copper only)"))
    if abs(s["t_net_mean_c"] - s["t_op_c"]) > 10:
        L.append(f"NOTE: the copper is at about {s['t_net_mean_c']:.0f} degC, the operating point was solved at "
                 f"{s['t_op_c']:g} degC: solve the operating point again at about {s['t_net_mean_c']:.0f} degC for a "
                 f"consistent loss.")
    return "\n".join(L) + "\n"


def figures(m, Tc, summary, out_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap
    seq = ["#fff4e8", "#fdd9b5", "#fbb47e", "#f68c4a", "#e3641f", "#b8460c", "#843007", "#4f1c04"]
    cmap = LinearSegmentedColormap.from_list("heat", seq)
    cmap.set_bad("#ffffff")
    plt.rcParams.update({"font.size": 9, "text.color": "#191919", "axes.labelcolor": "#666666",
                         "xtick.color": "#666666", "ytick.color": "#666666", "axes.edgecolor": "#c2c2c2"})
    xe, ye = m["xe"], m["ye"]
    fx0, fy0, fx1, fy1 = m["fine"]
    i0, i1 = np.searchsorted(xe, fx0), np.searchsorted(xe, fx1)
    j0, j1 = np.searchsorted(ye, fy0), np.searchsorted(ye, fy1)
    cu_z = [(m["cu_of_stack"][j] + 1, iz) for iz, (j, kind, _t) in enumerate(m["zcells"]) if kind == "cu"]
    cu_z.sort()
    vals = np.concatenate([Tc[i0:i1, j0:j1, iz].ravel() for _, iz in cu_z])
    vmin, vmax = np.nanmin(vals), np.nanmax(vals)
    n = len(cu_z)
    ncol = min(3, n)
    nrow = math.ceil(n / ncol)
    w_, h_ = fx1 - fx0, fy1 - fy0
    fig, axes = plt.subplots(nrow, ncol, figsize=(5 * ncol + 1.2, max(1.8, 5 * h_ / w_) * nrow + 0.8), squeeze=False,
                             sharex=True, sharey=True, layout="constrained")
    im = None
    for k, (Lno, iz) in enumerate(cu_z):
        ax = axes[k // ncol][k % ncol]
        im = ax.pcolormesh(xe[i0:i1 + 1], ye[j0:j1 + 1], Tc[i0:i1, j0:j1, iz].T, cmap=cmap, vmin=vmin, vmax=vmax,
                           shading="flat")
        cu = m["cu_frac"][Lno - 1][i0:i1, j0:j1].T
        xc = 0.5 * (xe[i0:i1] + xe[i0 + 1:i1 + 1]); yc = 0.5 * (ye[j0:j1] + ye[j0 + 1:j1 + 1])
        ax.contour(xc, yc, cu, levels=[0.5], colors="#191919", linewidths=0.4)
        src = m["P_cu"][i0:i1, j0:j1, iz].T > 0
        tl = Tc[i0:i1, j0:j1, iz][m["P_cu"][i0:i1, j0:j1, iz] > 0]
        ax.set_title(f"L{Lno}" + (f"   net copper max {tl.max():.1f} \u00b0C" if len(tl) else ""), fontsize=9, loc="left")
        ax.set_aspect("equal")
    for k in range(n, nrow * ncol):
        axes[k // ncol][k % ncol].set_visible(False)
    for ax in axes[-1]:
        ax.set_xlabel("x (mm)")
    for row in axes:
        row[0].set_ylabel("y (mm)")
    fig.suptitle(f"Temperature per copper layer around the net (ambient {summary['t_amb_c']:g} \u00b0C, hottest "
                 f"{summary['t_max_c']:.1f} \u00b0C); black line = copper edge", x=0.01, ha="left", fontsize=11)
    cb = fig.colorbar(im, ax=axes.ravel().tolist(), shrink=0.85)
    cb.set_label("temperature (\u00b0C)")
    cb.outline.set_visible(False)
    fig.savefig(os.path.join(out_dir, "temperature_layers.png"), dpi=150, facecolor="#ffffff")
    plt.close(fig)

    # whole board, the hottest layer (spreading)
    Lh = max(summary["per_layer"].items(), key=lambda kv: kv[1]["max"])[0] if summary["per_layer"] else "L1"
    iz = dict(cu_z)[int(Lh[1:])]
    ob = m["outline"]
    fig, ax = plt.subplots(figsize=(9, 9 * (ye[-1] - ye[0]) / (xe[-1] - xe[0]) + 0.6), layout="constrained")
    xcb = 0.5 * (xe[:-1] + xe[1:]); ycb = 0.5 * (ye[:-1] + ye[1:])
    im = ax.pcolormesh(xcb, ycb, np.ma.masked_invalid(Tc[:, :, iz].T), cmap=cmap, shading="gouraud")
    for ring in [ob.exterior] + list(getattr(ob, "interiors", [])):
        xs, ys = ring.xy
        ax.plot(xs, ys, color="#666666", lw=0.6)
    ax.set_xlim(xe[0], xe[-1]); ax.set_ylim(ye[0], ye[-1])
    ax.set_aspect("equal")
    ax.set_xlabel("x (mm)"); ax.set_ylabel("y (mm)")
    ax.set_title(f"Whole board, layer {Lh} (the hottest), ambient {summary['t_amb_c']:g} \u00b0C", loc="left", fontsize=11)
    cb = fig.colorbar(im, ax=ax, shrink=0.8)
    cb.set_label("temperature (\u00b0C)")
    cb.outline.set_visible(False)
    fig.savefig(os.path.join(out_dir, "temperature_board.png"), dpi=150, facecolor="#ffffff")
    plt.close(fig)


# ------------------------------------------------------------------ driver
def run(cfg: dict, log=print, post_only: bool = False) -> dict:
    s = ThermalSettings(**cfg.get("settings", {}))
    op_dir = os.path.abspath(cfg["op_dir"])
    name = cfg.get("name") or ("heatsink" if s.heatsink else "still_air")
    from .layout import thermal_case_dir, thermal_dirs
    if cfg.get("out_dir"):
        out_dir, lay = os.path.abspath(cfg["out_dir"]), int(cfg.get("layout", 1))
    else:
        out_dir, lay = thermal_case_dir(op_dir, name)
    case_dir, res_dir = thermal_dirs(out_dir, lay)      # solver files / results (the same as out_dir in layout 1)
    for d in (out_dir, case_dir, res_dir):
        os.makedirs(d, exist_ok=True)
    with open(os.path.join(out_dir, "thermal_settings.json"), "w") as fh:
        json.dump(dict(cfg, out_dir=out_dir, layout=lay, settings=asdict(s)), fh, indent=1)
    progress(P_BUILD, "Building the thermal model (fab files, grid, losses)")
    m = build(op_dir, cfg["fab_dir"], s, log)
    m["op_dir"] = op_dir
    progress(P_WRITE, "Writing the Elmer mesh and case")
    e = write_elmer(m, s, case_dir, log)
    if post_only:
        log("post-processing only: using the Elmer result already in the case folder")
    else:
        run_elmer(case_dir, log, nl_max=s.max_nonlinear, n_cores=s.n_cores)
    progress(P_POST, "Results: temperature maps, ParaView files and report")
    out = post(m, e, s, case_dir, res_dir, log)
    progress(1.0, "Done")
    return out


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    post_only = "--post-only" in argv
    argv = [a for a in argv if a != "--post-only"]
    if len(argv) != 1:
        print(__doc__)
        return 2
    cfg = json.load(open(argv[0]))
    try:
        r = run(cfg, log=lambda t: print(t, flush=True), post_only=post_only)
    except ThermalError as exc:
        print(f"THERMAL ERROR: {exc}", flush=True)
        return 3
    print(f"THERMAL DONE: {r['t_max_c']:.2f}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
