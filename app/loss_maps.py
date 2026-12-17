"""Loss maps of an operating-point result: where in the copper the power is lost.

From the per-voxel loss of op_results (W/m^3, all harmonics summed) this writes, in out_dir:
  loss_by_layer.csv       loss per copper layer and in the via columns (mW, % of the total)
  loss_map_layers.png     top view of every copper layer: loss per board area (mW/mm^2), summed over the
                          layer thickness; one shared colour scale so layers compare directly
  loss_map_layers.csv     the same maps as numbers: x_mm, y_mm, layer, loss_mW_per_mm2 (non-zero cells only)
  loss_profile.png        left: top view of the loss (all layers summed) with lines of equal s, the
                          terminals and the peak bin; right: loss per mm of s, one line per layer plus the total
  loss_profile.csv        s_mm, one column per layer (mW/mm), total, cumulative total (mW)

The path axis is the straight line from the first driven terminal to the first reference terminal
(s = 0 at the driven terminal); every voxel is projected onto it. For a bent trace, read s as "distance
along the main direction", not the arc length; the map on the left shows which copper falls at which s.
"""
from __future__ import annotations

import math
import os

import numpy as np

SURFACE, INK, INK2, GRID = "#ffffff", "#191919", "#666666", "#e7e7e7"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
SEQ = ["#ffffff", "#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]


def layer_label(L: int, n_cu: int) -> str:
    if L == 0:
        return "via columns"
    if L == 1:
        return "L1 top"
    if L == n_cu:
        return f"L{L} bottom"
    return f"L{L}"


def _path_axis(case, xy, w):
    """(origin, unit vector) of the along-path axis, in mm."""
    def pt(t):
        p = (t.get("points") or [(t.get("x"), t.get("y"))])[0]
        return None if p[0] is None else np.array(p, float)
    drv = [pt(t) for t in case.terminals if not t.get("reference")]
    ref = [pt(t) for t in case.terminals if t.get("reference")]
    drv = [p for p in drv if p is not None]
    ref = [p for p in ref if p is not None]
    if drv and ref and np.linalg.norm(ref[0] - drv[0]) > 1e-6:
        u = ref[0] - drv[0]
        return drv[0], u / np.linalg.norm(u)
    c = np.average(xy, axis=0, weights=w + 1e-30)      # no terminals: principal axis of the loss
    cov = np.cov((xy - c).T, aweights=w + 1e-30)
    u = np.linalg.eigh(cov)[1][:, -1]
    return c, u


def _nice_step(span: float) -> float:
    """1-2-5 step giving about 8-12 ticks over span."""
    if span <= 0:
        return 1.0
    raw = span / 10
    mag = 10 ** math.floor(math.log10(raw))
    return next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw)


def _clip_line(p, d, box):
    """Segment of the line p + t d inside box (x0, x1, y0, y1), as a (2, 2) array, or None."""
    x0, x1, y0, y1 = box
    t0, t1 = -np.inf, np.inf
    for pk, dk, lo, hi in ((p[0], d[0], x0, x1), (p[1], d[1], y0, y1)):
        if abs(dk) < 1e-12:
            if not lo <= pk <= hi:
                return None
            continue
        a, b = sorted(((lo - pk) / dk, (hi - pk) / dk))
        t0, t1 = max(t0, a), min(t1, b)
    if t1 <= t0:
        return None
    return np.array([p + t0 * d, p + t1 * d])


def _clip_band(o, u, n, s0, s1, box):
    """Polygon of the strip s0 <= (x - o).u <= s1 inside box, or None."""
    x0, x1, y0, y1 = box
    poly = [np.array(v, float) for v in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    for lim, sign in ((s0, 1.0), (s1, -1.0)):           # keep sign*((x-o).u - lim) >= 0
        out = []
        for i in range(len(poly)):
            a, b = poly[i], poly[(i + 1) % len(poly)]
            fa, fb = sign * ((a - o) @ u - lim), sign * ((b - o) @ u - lim)
            if fa >= 0:
                out.append(a)
            if fa * fb < 0:
                out.append(a + (b - a) * fa / (fa - fb))
        poly = out
        if len(poly) < 3:
            return None
    return np.array(poly)


def write_loss_maps(case, out_dir: str, centers_mm, layer, part, loss_W_m3, d_m, n_cu: int) -> dict:
    """centers_mm: (nv, 3) voxel centres; layer, part: per voxel; loss_W_m3: per voxel; d_m: cell size (m)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap

    cu = part != 3                                      # components are reported separately
    dx, dy = float(d_m[0]) * 1e3, float(d_m[1]) * 1e3
    vol_mm3 = float(np.prod(d_m)) * 1e9
    p_mW = loss_W_m3 * 1e-9 * vol_mm3 * 1e3              # mW per voxel
    xy = centers_mm[:, :2]
    total = float(p_mW[cu].sum())
    layers = sorted({int(v) for v in layer[cu]})
    # via columns inside a copper layer belong to that layer; only the dielectric part is "via columns"

    # ---- per-layer totals
    rows = []
    for L in layers:
        s = float(p_mW[cu & (layer == L)].sum())
        rows.append((L, layer_label(L, n_cu), s))
    with open(os.path.join(out_dir, "loss_by_layer.csv"), "w") as fh:
        fh.write("layer,name,loss_mW,share_pct\n")
        for L, nm, s in rows:
            fh.write(f"{L},{nm},{s:.6g},{100 * s / total if total else 0:.3f}\n")
        fh.write(f",total,{total:.6g},100\n")

    # ---- top-view maps (mW/mm^2), one per layer
    x0, y0 = xy[cu, 0].min(), xy[cu, 1].min()
    ix = np.rint((xy[:, 0] - x0) / dx).astype(int)
    iy = np.rint((xy[:, 1] - y0) / dy).astype(int)
    nx, ny = ix[cu].max() + 1, iy[cu].max() + 1
    maps, present = {}, {}
    for L in layers:
        sel = cu & (layer == L)
        m = np.zeros((ny, nx))
        np.add.at(m, (iy[sel], ix[sel]), p_mW[sel] / (dx * dy))
        has = np.zeros((ny, nx), bool)
        has[iy[sel], ix[sel]] = True
        maps[L], present[L] = m, has
    with open(os.path.join(out_dir, "loss_map_layers.csv"), "w") as fh:
        fh.write("x_mm,y_mm,layer,loss_mW_per_mm2\n")
        for L in layers:
            jj, ii = np.nonzero(maps[L] > 0)
            for j, i in zip(jj, ii):
                fh.write(f"{x0 + i * dx:.4f},{y0 + j * dy:.4f},{L},{maps[L][j, i]:.5g}\n")

    allv = np.concatenate([maps[L][present[L]] for L in layers]) if layers else np.zeros(1)
    vmax = float(np.percentile(allv[allv > 0], 99.5)) if (allv > 0).any() else 1.0
    cmap = LinearSegmentedColormap.from_list("seq_blue", SEQ)
    cmap.set_bad(SURFACE)
    plt.rcParams.update({"font.size": 9, "text.color": INK, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2, "axes.edgecolor": "#c2c2c2"})
    npan = len(layers)
    ncol = min(3, npan)
    nrow = math.ceil(npan / ncol)
    span_x, span_y = nx * dx, ny * dy
    pw = 5.0
    ph = max(1.6, pw * span_y / max(span_x, 1e-9))
    fig, axes = plt.subplots(nrow, ncol, figsize=(pw * ncol + 1.2, ph * nrow + 0.8), squeeze=False,
                             sharex=True, sharey=True, facecolor=SURFACE, layout="constrained")
    ext = (x0 - dx / 2, x0 + (nx - 0.5) * dx, y0 - dy / 2, y0 + (ny - 0.5) * dy)
    im = None
    order = [L for L in layers if L > 0] + [L for L in layers if L == 0]
    for k, L in enumerate(order):
        ax = axes[k // ncol][k % ncol]
        outline = np.where(present[L], 0.0, np.nan)
        ax.imshow(outline, origin="lower", extent=ext, cmap=LinearSegmentedColormap.from_list("o", [GRID, GRID]),
                  vmin=0, vmax=1, interpolation="nearest")
        im = ax.imshow(np.where(maps[L] > 0, maps[L], np.nan), origin="lower", extent=ext, cmap=cmap,
                       vmin=0, vmax=vmax, interpolation="nearest")
        s = dict((r[0], r[2]) for r in rows)[L]
        ax.set_title(f"{layer_label(L, n_cu)}   {s:.1f} mW ({100 * s / total if total else 0:.1f} %)",
                     fontsize=9, loc="left", color=INK)
        ax.set_aspect("equal")
        ax.tick_params(length=2)
    for k in range(npan, nrow * ncol):
        axes[k // ncol][k % ncol].set_visible(False)
    for ax in axes[-1]:
        ax.set_xlabel("x (mm)")
    for row in axes:
        row[0].set_ylabel("y (mm)")
    fig.suptitle(f"Copper loss per board area, by layer (summed over the layer thickness)   total {total:.1f} mW",
                 x=0.01, ha="left", fontsize=11, color=INK)
    if im is not None:
        cb = fig.colorbar(im, ax=axes.ravel().tolist(), shrink=0.85, extend="max")
        cb.set_label("mW/mm²  (scale clipped at the 99.5th percentile)", color=INK2)
        cb.outline.set_visible(False)
    fig.savefig(os.path.join(out_dir, "loss_map_layers.png"), dpi=150, facecolor=SURFACE)
    plt.close(fig)

    # ---- profile along the current path (mW per mm of length)
    o, u = _path_axis(case, xy[cu], p_mW[cu])
    s_mm = (xy - o) @ u
    ds = max(dx, 0.5)
    lo, hi = s_mm[cu].min(), s_mm[cu].max()
    edges = np.arange(math.floor(lo / ds) * ds, hi + ds, ds)
    mid = 0.5 * (edges[1:] + edges[:-1])
    prof = {}
    for L in layers:
        sel = cu & (layer == L)
        prof[L] = np.histogram(s_mm[sel], bins=edges, weights=p_mW[sel])[0] / ds
    tot = sum(prof.values()) if prof else np.zeros_like(mid)
    with open(os.path.join(out_dir, "loss_profile.csv"), "w") as fh:
        fh.write("s_mm," + ",".join(f"{layer_label(L, n_cu).replace(' ', '_')}_mW_per_mm" for L in order)
                 + ",total_mW_per_mm,cumulative_mW\n")
        cum = np.cumsum(tot) * ds
        for i in range(len(mid)):
            fh.write(f"{mid[i]:.3f}," + ",".join(f"{prof[L][i]:.5g}" for L in order)
                     + f",{tot[i]:.5g},{cum[i]:.5g}\n")
    ipk = int(np.argmax(tot)) if len(tot) else 0
    pk_lo, pk_hi = (edges[ipk], edges[ipk + 1]) if len(tot) else (0.0, 0.0)
    step = _nice_step(hi - lo)
    ticks = np.arange(math.ceil(lo / step) * step, hi + 1e-9, step)

    # left: where each s lies on the board (all layers summed, lines of equal s); right: the profile
    tmap = sum(maps[L] for L in layers) if layers else np.zeros((ny, nx))
    thas = np.any([present[L] for L in layers], axis=0) if layers else np.zeros((ny, nx), bool)
    tv = tmap[tmap > 0]
    tvmax = float(np.percentile(tv, 99.5)) if tv.size else 1.0
    mw = 5.2
    mh = max(2.0, mw * span_y / max(span_x, 1e-9))
    fig, (axm, ax) = plt.subplots(1, 2, figsize=(mw + 8.2, max(4.6, mh + 0.9)), facecolor=SURFACE,
                                  gridspec_kw=dict(width_ratios=[mw, 8.2]), layout="constrained")
    axm.imshow(np.where(thas, 0.0, np.nan), origin="lower", extent=ext,
               cmap=LinearSegmentedColormap.from_list("o", [GRID, GRID]), vmin=0, vmax=1, interpolation="nearest")
    axm.imshow(np.where(tmap > 0, tmap, np.nan), origin="lower", extent=ext, cmap=cmap, vmin=0, vmax=tvmax,
               interpolation="nearest")
    nrm = np.array([-u[1], u[0]])
    if nrm @ np.array([1.0, 0.0]) < 0 or (abs(nrm[0]) < 1e-9 and nrm[1] < 0):
        nrm = -nrm                                      # labels on the right (or top) side of the map
    box = (ext[0], ext[1], ext[2], ext[3])
    band = _clip_band(o, u, nrm, pk_lo, pk_hi, box)
    if band is not None:
        axm.fill(band[:, 0], band[:, 1], color=SERIES[1], alpha=0.28, lw=0, zorder=3)
    for sv in ticks:
        seg = _clip_line(o + sv * u, nrm, box)
        if seg is None:
            continue
        axm.plot(seg[:, 0], seg[:, 1], color=INK2, lw=0.8, ls=(0, (4, 3)), zorder=4)
        end = seg[np.argmax(seg @ nrm)]
        axm.annotate(f"{sv:g}", end, xytext=(3, 0), textcoords="offset points", fontsize=8, color=INK,
                     va="center", ha="left", annotation_clip=False, zorder=5)
    for t in case.terminals:
        p = (t.get("points") or [(t.get("x"), t.get("y"))])[0]
        if p[0] is None:
            continue
        ref = bool(t.get("reference"))
        axm.plot(p[0], p[1], marker="s" if ref else "o", ms=8, mfc=SURFACE, mec=INK, mew=1.6, ls="none", zorder=6)
        axm.annotate((t.get("label") or t.get("name") or "") + (" (ref)" if ref else ""), p,
                     xytext=(6, 6), textcoords="offset points", fontsize=8, color=INK, zorder=6,
                     bbox=dict(boxstyle="round,pad=0.15", fc=SURFACE, ec="none", alpha=0.8))
    axm.set_xlim(ext[0], ext[1])
    axm.set_ylim(ext[2], ext[3])
    axm.set_aspect("equal")
    axm.set_xlabel("x (mm)")
    axm.set_ylabel("y (mm)")
    axm.tick_params(length=2)
    axm.set_title("Where s lies on the board (dashed: equal s, mm;\nshaded: the peak bin; all layers summed)",
                  loc="left", fontsize=9, color=INK, pad=12)

    for k, L in enumerate(order):
        ax.plot(mid, prof[L], lw=2, color=SERIES[k % len(SERIES)], label=layer_label(L, n_cu))
    ax.plot(mid, tot, lw=2, color=INK, label="all layers")
    if len(tot):
        ax.axvspan(pk_lo, pk_hi, color=SERIES[1], alpha=0.28, lw=0, zorder=0)
    ax.set_xticks(ticks)
    drv0 = next((t for t in case.terminals if not t.get("reference")), None)
    ref0 = next((t for t in case.terminals if t.get("reference")), None)
    nm = lambda t: (t.get("label") or t.get("name") or "?") if t else "?"
    ax.set_xlabel(f"s = distance along the straight line from ({o[0]:.2f}, {o[1]:.2f}) towards "
                  f"({o[0] + u[0]:.2f}, {o[1] + u[1]:.2f}) (mm)" if not (drv0 and ref0) else
                  f"s = distance along the straight line {nm(drv0)} (s = 0) → {nm(ref0)} (mm); "
                  "every cell is projected onto it")
    ax.set_ylabel("loss per length (mW/mm)")
    ax.set_title(f"Copper loss along the current path ({ds:g} mm bins)   total {total:.1f} mW",
                 loc="left", fontsize=11, color=INK)
    ax.grid(True, color=GRID, lw=0.6)
    ax.set_axisbelow(True)
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)
    ax.set_ylim(bottom=0)
    ax.legend(frameon=False, ncol=4, fontsize=8, loc="upper right")
    fig.savefig(os.path.join(out_dir, "loss_profile.png"), dpi=150, facecolor=SURFACE)
    plt.close(fig)
    return dict(loss_by_layer_mW={layer_label(L, n_cu): s for L, _nm, s in rows}, total_mW=total,
                path_origin_mm=[float(o[0]), float(o[1])], path_dir=[float(u[0]), float(u[1])], bin_mm=ds)
