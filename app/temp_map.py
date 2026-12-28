"""Copper at the board temperature: the resistivity of every copper / via voxel of an operating point taken
from a thermal result (app.thermal), for the electro-thermal loop (app.electrothermal).

The thermal case writes T_stack.npz: the cell edges in the board plane (mm) and, for every layer of the
operating point's stack (case.grid["layers"], top -> bottom, the part layers cmp* left as NaN), the
temperature of each (x, y) cell (the volume mean over the thermal cells of that layer, degC).

A case with  case.temp_map = {"npz": <path>, "thermal": <thermal case folder>, "parts_c": {name: degC}, ...}
gets, at meshing (pypeec_gen.mesh_case -> apply), per-voxel ("distributed") resistivity for the copper and
the via columns, and its terminal / lead materials at their mean temperature. The values live in
vox["_tmap"] (numpy arrays, one per material) and go into the problem only when it is solved
(pypeec_gen.solve_case): kept out of case.json, which stays small."""
from __future__ import annotations

import numpy as np

ALPHA = 0.00393


def rho_t(t_c):
    from .pypeec_gen import RHO_CU
    return RHO_CU * (1.0 + ALPHA * (np.asarray(t_c, float) - 20.0))


def write_stack(path: str, xe, ye, zcells, layers, Tc, exists, vol) -> None:
    """From the thermal grid: the temperature per (x, y) cell and stack layer (see the module doc)."""
    nx, ny = len(xe) - 1, len(ye) - 1
    T = np.full((nx, ny, len(layers)), np.nan, np.float32)
    for j in range(len(layers)):
        izs = [iz for iz, c in enumerate(zcells) if c[0] == j]
        if not izs:
            continue
        w = np.where(exists[:, :, izs], vol[:, :, izs], 0.0)
        t = np.where(exists[:, :, izs], Tc[:, :, izs], 0.0)
        sw = w.sum(2)
        with np.errstate(invalid="ignore", divide="ignore"):
            T[:, :, j] = np.where(sw > 0, (w * t).sum(2) / np.where(sw > 0, sw, 1.0), np.nan)
    np.savez_compressed(path, xe=np.asarray(xe, float), ye=np.asarray(ye, float), T=T,
                        tags=np.array([L[0] for L in layers]))


def voxel_temperature(case, n, d, c, idx) -> np.ndarray:
    """degC of the voxels idx (flat indices of the PyPEEC grid n, d, c in m); voxels in a part layer take the
    board layer next to it, voxels off the thermal map the map's mean."""
    tm = case.temp_map if isinstance(case.temp_map, dict) else {}
    z = np.load(tm["npz"])
    xe, ye, T = z["xe"], z["ye"], z["T"]
    layers = case.grid["layers"]                     # top -> bottom: [tag, n, real mm, wanted mm]
    if T.shape[2] != len(layers):
        raise ValueError(f"the temperature map has {T.shape[2]} stack layers, the case {len(layers)}: not the same board")
    n = np.asarray(n, np.int64)
    d = np.asarray(d, float)
    c = np.asarray(c, float)
    idx = np.asarray(idx, np.int64)
    origin = c - n * d / 2.0
    ix, iy, iz = idx % n[0], (idx // n[0]) % n[1], idx // (n[0] * n[1])
    x = (origin[0] + (ix + 0.5) * d[0]) * 1e3
    y = (origin[1] + (iy + 0.5) * d[1]) * 1e3
    zb = (iz + 0.5) * d[2] * 1e3                     # from the stack bottom
    # stack layer of each voxel (real meshed thicknesses, bottom up)
    bounds, zz = [], 0.0
    for L in reversed(layers):
        bounds.append(zz + float(L[2]))
        zz += float(L[2])
    j_from_bottom = np.clip(np.searchsorted(np.array(bounds), zb - 1e-9), 0, len(layers) - 1)
    j = len(layers) - 1 - j_from_bottom
    board = [k for k, L in enumerate(layers) if not str(L[0]).startswith("cmp")]
    j = np.clip(j, min(board), max(board))           # part layers: the outer board layer beside them
    ti = np.clip(np.searchsorted(xe, x) - 1, 0, len(xe) - 2)
    tj = np.clip(np.searchsorted(ye, y) - 1, 0, len(ye) - 2)
    t = T[ti, tj, j].astype(float)
    if np.isnan(t).any():
        fill = float(np.nanmean(T[:, :, board])) if np.isfinite(T[:, :, board]).any() else 20.0
        t = np.where(np.isnan(t), fill, t)
    return t


def apply(case, vox, dom: dict, log=None) -> None:
    """Per-voxel resistivity from case.temp_map (see the module doc). Updates the problem's material_def,
    the lumped terminal / lead values in every sweep, vox["_tmap"] and case.grid / case.notes."""
    from .pypeec_gen import RHO_CU, TERMINAL_RHO_FACTOR
    md = case.problem["material_def"]
    n, d, c = vox["n"], vox["d"], vox["c"]
    rho0 = float(getattr(case, "rho_cu", RHO_CU))
    out, stats = {}, {}

    def idx_of(mat):
        return np.concatenate([np.asarray(dom[k], np.int64) for k in md[mat]["domain_list"]])

    # copper: per voxel
    t = voxel_temperature(case, n, d, c, idx_of("copper"))
    out["copper"] = rho_t(t)
    md["copper"]["var_type"] = "distributed"
    stats["copper"] = (float(t.min()), float(t.mean()), float(t.max()), len(t))
    # via columns: their factor x rho(T)
    for vd, f in case.grid.get("via_rho_factor", {}).items():
        mat = f"mat_{vd}"
        if mat not in md:
            continue
        tv = voxel_temperature(case, n, d, c, idx_of(mat))
        out[mat] = rho_t(tv) * float(f)
        md[mat]["var_type"] = "distributed"
    # terminals / leads: lumped, at their mean temperature (they are 100x better conductors anyway)
    for mat in ("terminal", "lead"):
        if mat in md:
            tm = float(voxel_temperature(case, n, d, c, idx_of(mat)).mean())
            for sw in case.problem["sweep_solver"].values():
                mv = sw["param"]["material_val"].get(mat)
                if mv is not None:
                    mv["rho_re"] = float(mv["rho_re"]) * float(rho_t(tm)) / rho0
    for sw in case.problem["sweep_solver"].values():
        for mat in out:                               # placeholders: the arrays go in at the solve
            sw["param"]["material_val"][mat] = {"rho_re": [], "rho_im": []}
    vox["_tmap"] = out
    tmin, tmean, tmax, nv = stats["copper"]
    src = case.temp_map.get("thermal", "") if isinstance(case.temp_map, dict) else ""
    case.grid["temp_map"] = dict(t_min_c=tmin, t_mean_c=tmean, t_max_c=tmax, voxels=nv, source=src)
    case.notes.append(f"Copper at the board temperature (electro-thermal): resistivity per voxel from the thermal "
                      f"result {src or case.temp_map.get("npz", "")}: copper {tmin:.1f} .. {tmax:.1f} degC (mean {tmean:.1f} degC over its "
                      f"{nv} voxels). The setting 'copper at {case.copper_temp_c:g} degC' applies to nothing but "
                      f"the report's reference.")
    if log:
        log(f"PEEC-RUN : copper resistivity per voxel from the board temperature: {tmin:.1f} .. {tmax:.1f} degC")


def inject(problem: dict, tmap: dict) -> dict:
    """The problem with the per-voxel arrays in every sweep (shared arrays, not copies)."""
    if not tmap:
        return problem
    for mat, arr in tmap.items():
        # same shape as the real part: (n,) or, with the fast z grid's anisotropic copper, (n, 3); one zero
        # array for all the sweeps (one per sweep made every parallel solve receive 31 copies: 75 MB)
        zero = np.zeros_like(np.asarray(arr, float)).tolist() if isinstance(arr, list) else np.zeros_like(arr)
        for sw in problem["sweep_solver"].values():
            sw["param"]["material_val"][mat] = {"rho_re": arr, "rho_im": zero}
    return problem


def stack_from_vtr(vtr_path: str, layers: list, dielectric_cell_mm: float, out_path: str) -> str:
    """T_stack.npz from a thermal case's thermal_grid.vtr (cases made before T_stack.npz existed): the thermal
    z cells are rebuilt the way app.thermal.build makes them (copper one cell, dielectric in cells of at most
    dielectric_cell_mm, part layers left out)."""
    import math
    import pyvista as pv
    g = pv.read(vtr_path)
    xe, ye, ze = np.asarray(g.x, float), np.asarray(g.y, float), np.asarray(g.z, float)
    nx, ny, nz = len(xe) - 1, len(ye) - 1, len(ze) - 1
    zc = []
    for j, L in enumerate(layers):
        if str(L[0]).startswith("cmp"):
            continue
        if str(L[0]).startswith("cu"):
            zc.append((j, "cu", float(L[3])))
        else:
            n = max(1, int(math.ceil(float(L[3]) / dielectric_cell_mm - 1e-9)))
            zc += [(j, "di", float(L[3]) / n)] * n
    zc = zc[::-1]
    if len(zc) != nz:
        raise ValueError(f"{vtr_path}: {nz} z cells, the stack gives {len(zc)}")
    T = np.asarray(g.cell_data["T_C"], float).reshape(nz, ny, nx).transpose(2, 1, 0)
    ex = np.isfinite(T)
    vol = np.diff(xe)[:, None, None] * np.diff(ye)[None, :, None] * np.diff(ze)[None, None, :]
    write_stack(out_path, xe, ye, zc, layers, np.where(ex, T, 0.0), ex, vol)
    return out_path


def outer_layer_temperature(npz_path: str, layers: list, x: float, y: float, side: str) -> float:
    """degC of the outer copper layer (top or bottom) at (x, y) mm."""
    z = np.load(npz_path)
    xe, ye, T = z["xe"], z["ye"], z["T"]
    board = [k for k, L in enumerate(layers) if not str(L[0]).startswith("cmp")]
    j = min(board) if side == "top" else max(board)
    i = int(np.clip(np.searchsorted(xe, x) - 1, 0, len(xe) - 2))
    k = int(np.clip(np.searchsorted(ye, y) - 1, 0, len(ye) - 2))
    v = float(T[i, k, j])
    return v if np.isfinite(v) else float(np.nanmean(T[:, :, j]))
