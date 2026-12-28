"""Distribute Elmer's net-to-net coupling capacitance over the ports of a SPICE model.

Elmer returns ONE capacitance per net pair (e.g. output plane <-> ground plane). Attached at a single
pin pair it is a lumped capacitor at one point, which is wrong for a plane that has several
terminals (a capacitor bank along its perimeter, a diode, a load): the capacitance is spread over the
overlap area, and the plane's own inductance sits between the terminals it is distributed over.

Method: the coupling lives where the two nets' copper overlaps or lies within `reach` of each other
(plan view, all layers). That "hot" region is sampled on a grid; every sample belongs to the nearest
terminal of net A and the nearest terminal of net B (a terminal is the end of an edge port on that
net). The share of samples for a terminal pair is that pair's share of the capacitance, so each
capacitor slice connects the two ports' pins that are closest to the area it represents.
Fringing between conductors that never come within `reach` is not located by this, and falls back to
the closest terminal pair.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from shapely import affinity
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

MIN_SLICE_FRACTION = 0.005      # slices below this share are folded into the others
GRID_TARGET_SAMPLES = 40000
GRID_MIN_CELL_MM = 0.05
DEFAULT_REACH_MM = 0.2


@dataclass
class CapAllocation:
    slices: dict = field(default_factory=dict)     # (netA, netB) sorted -> [((port, end), (port, end), fraction)]
    notes: list = field(default_factory=list)      # str


def net_shape(model, net: str):
    """Plan-view copper of one net over all layers: traces (buffered), pads, pours, via barrels."""
    shapes = []
    for f in model.features:
        if f.net_name != net:
            continue
        try:
            if f.kind == "line":
                x1, y1, x2, y2, w = f.geom
                shapes.append(LineString([(x1, y1), (x2, y2)]).buffer(w / 2.0, 8))
            elif f.kind == "circle":
                x, y, r = f.geom
                shapes.append(Point(x, y).buffer(r, 12))
            elif f.kind == "rect":
                x, y, w, h, rot = f.geom
                shapes.append(affinity.rotate(box(x - w / 2, y - h / 2, x + w / 2, y + h / 2), rot, origin=(x, y)))
            elif f.kind == "arcpoly":
                (outline,) = f.geom
                if len(outline) >= 3:
                    p = Polygon(outline)
                    shapes.append(p if p.is_valid else p.buffer(0))
        except Exception:                           # noqa: BLE001 -- one bad primitive must not kill the model
            continue
    for v in model.vias:
        if v.net_name == net:
            shapes.append(Point(v.x, v.y).buffer(max(v.drill_dia, 0.3) / 2.0, 12))
    return unary_union(shapes) if shapes else Polygon()


def default_reach_mm(model) -> float:
    d = [l.thickness_mm for l in model.stackup if l.kind == "dielectric" and l.thickness_mm > 0]
    return max(DEFAULT_REACH_MM, min(d)) if d else DEFAULT_REACH_MM


def allocate_capacitance(model, port_defs, cap_by_net, reach_mm: Optional[float] = None) -> CapAllocation:
    """port_defs: [(name, net, points)] as given to build_spice_subcircuit (points = the two clicks).
    cap_by_net: {net: {net: C}} from parse_cmatrix."""
    reach = default_reach_mm(model) if reach_mm is None else reach_mm
    out = CapAllocation()

    terms: dict = {}                                # net -> [(x, y, (port, end))]
    for p, pd in enumerate(port_defs):
        pts = pd[2] if len(pd) > 2 else None
        if not pts or len(pts) < 2:
            continue
        for e in (0, 1):
            x, y = pts[e]
            terms.setdefault(model.net_at_point(x, y) or pd[1], []).append((x, y, (p, e)))
    shapes: dict = {}
    seen = set()
    for net, partners in cap_by_net.items():
        for other, c in partners.items():
            key = tuple(sorted((net, other)))
            if key in seen:
                continue
            seen.add(key)
            a, b = key
            if a not in terms or b not in terms:
                continue                            # no port on one of the nets: caller warns
            ta, tb = terms[a], terms[b]
            for n in (a, b):
                if n not in shapes:
                    shapes[n] = net_shape(model, n)
            slices, note = split_between(shapes[a], shapes[b], ta, tb, reach)
            if note:
                out.notes.append(f"{a} <-> {b}: the nets never come within {reach:g} mm, so the "
                                 f"{c * 1e12:.3g} pF sits at their closest ports.")
            # merge slices that land on the same pair of pins (co-located terminals)
            merged: dict = {}
            for (s, t, f) in slices:
                merged[(s, t)] = merged.get((s, t), 0.0) + f
            out.slices[key] = [(s, t, f) for (s, t), f in merged.items()]
    return out


def split_between(ga, gb, ta, tb, reach: float):
    """Shares of one net pair's capacitance per (terminal of A, terminal of B): ([(key a, key b, fraction)],
    fell_back). ga, gb: the nets' plan-view copper (net_shape); ta, tb: [(x, y, key)] of their terminals. The
    coupling region (both nets within `reach`) is sampled; each sample goes to its nearest terminal of A and of B.
    fell_back is True when the nets never come within reach (all of it at the two closest terminals)."""
    import shapely
    pa = np.array([[t[0], t[1]] for t in ta])
    pb = np.array([[t[0], t[1]] for t in tb])
    hot = ga.buffer(reach).intersection(gb.buffer(reach)) if not (ga.is_empty or gb.is_empty) else Polygon()
    if hot.is_empty or hot.area < 1e-6:
        d = np.linalg.norm(pa[:, None, :] - pb[None, :, :], axis=2)
        i, j = np.unravel_index(int(np.argmin(d)), d.shape)
        return [(ta[i][2], tb[j][2], 1.0)], True
    x0, y0, x1, y1 = hot.bounds
    cell = max(GRID_MIN_CELL_MM, math.sqrt(max((x1 - x0) * (y1 - y0), 1e-9) / GRID_TARGET_SAMPLES))
    xs = np.arange(x0 + cell / 2, x1, cell)
    ys = np.arange(y0 + cell / 2, y1, cell)
    gx, gy = np.meshgrid(xs, ys, indexing="ij")
    inside = shapely.contains_xy(hot, gx.ravel(), gy.ravel())
    pts = np.column_stack([gx.ravel()[inside], gy.ravel()[inside]])
    if len(pts) == 0:
        pts = np.array([[hot.centroid.x, hot.centroid.y]])
    ia = np.argmin(np.linalg.norm(pts[:, None, :] - pa[None, :, :], axis=2), axis=1)
    ib = np.argmin(np.linalg.norm(pts[:, None, :] - pb[None, :, :], axis=2), axis=1)
    pair, count = np.unique(np.column_stack([ia, ib]), axis=0, return_counts=True)
    frac = count / count.sum()
    keep = frac >= MIN_SLICE_FRACTION
    frac = frac[keep] / frac[keep].sum()
    return [(ta[int(i)][2], tb[int(j)][2], float(f)) for (i, j), f in zip(pair[keep], frac)], False
