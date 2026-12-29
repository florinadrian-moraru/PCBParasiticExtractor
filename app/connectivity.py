"""Nets from copper connectivity: the fallback when a board comes without a netlist (Altium and
Xpedition Gerbers carry no net names; the IPC-356 netlist supplies them).

Copper is one net where it is one piece of metal:
  * on a layer, features that touch or overlap (gap below `tol_mm`) are joined;
  * a plated hole joins the copper it touches on every layer. A hole touches a layer's copper when the
    copper reaches the drilled wall (distance from the hole centre < drill radius + tol_mm); an inner
    layer whose pour keeps a clearance around the hole is therefore NOT joined, as on the real board.
Every connected group without a name gets AUTO_nnnn (largest copper area first). Copper that already
has a net (Gerber X2 attribute or netlist) keeps it and lends it to the unnamed copper of its group;
a group that joins two different named nets is a short in the data and is left alone (reported).

What it cannot know: a layout short merges two nets into one, a missing or wrong drill file splits
one net into several, and there are no reference designators. The names follow the geometry, so they
stay the same when the same files are imported again (renames are kept in the model and the saved
annotations)."""
from __future__ import annotations

import time

import numpy as np

from .importer import NO_NET_NAMES, _feature_polygon
from .model import BoardModel, via_on_layer, via_span

DEFAULT_TOL_MM = 0.01          # gap still taken as contact: Gerber rounding, not a clearance (>= 0.075 mm)
AUTO_PREFIX = "AUTO_"


def _find(parent, a):
    while parent[a] != a:
        parent[a] = parent[parent[a]]
        a = parent[a]
    return a


def _union(parent, a, b):
    ra, rb = _find(parent, a), _find(parent, b)
    if ra != rb:
        parent[max(ra, rb)] = min(ra, rb)


def derive_nets(model: BoardModel, tol_mm: float = DEFAULT_TOL_MM) -> dict:
    """Give every unnamed piece of copper (and plated hole) the net of its connected group; new nets
    are AUTO_nnnn (or the user's rename of it, model.auto_net_renames). Returns statistics."""
    import shapely
    from shapely import STRtree

    t0 = time.time()
    feats, vias = model.features, model.vias
    nf = len(feats)
    parent = list(range(nf + len(vias)))
    geoms = [None] * nf
    for i, f in enumerate(feats):
        try:
            geoms[i] = _feature_polygon(f)
        except Exception:                                   # noqa: BLE001 -- degenerate feature
            geoms[i] = None

    by_layer: dict[str, list[int]] = {}
    for i, f in enumerate(feats):
        if geoms[i] is not None:
            by_layer.setdefault(f.layer, []).append(i)

    plated = [k for k, v in enumerate(vias) if v.is_plated]
    pts = shapely.points([(vias[k].x, vias[k].y) for k in plated]) if plated else None
    reach = np.array([vias[k].drill_dia / 2.0 + tol_mm for k in plated])
    n_cu = model.n_copper()

    for layer, idx in by_layer.items():
        g = np.array([geoms[i] for i in idx], dtype=object)
        tree = STRtree(g)
        a, b = tree.query(g, predicate="dwithin", distance=tol_mm)
        for p, q in zip(a.tolist(), b.tolist()):
            if p < q:
                _union(parent, idx[p], idx[q])
        # a blind/buried hole joins only the copper of the layers its barrel reaches
        here = [j for j, k in enumerate(plated) if via_on_layer(vias[k], layer, n_cu)]
        if here:
            a, b = tree.query(pts[here], predicate="dwithin", distance=reach[here])
            for p, q in zip(a.tolist(), b.tolist()):
                _union(parent, nf + plated[here[p]], idx[q])
    if plated:                                              # overlapping holes (the chain of one slot)
        tree = STRtree(pts)
        a, b = tree.query(pts, predicate="dwithin", distance=2 * reach)
        for p, q in zip(a.tolist(), b.tolist()):
            if p < q:
                vp, vq = vias[plated[p]], vias[plated[q]]
                (a0, a1), (b0, b1) = via_span(vp, n_cu), via_span(vq, n_cu)
                if a0 > b1 or b0 > a1:                      # e.g. a top and a bottom blind via: no shared layer
                    continue
                if np.hypot(vp.x - vq.x, vp.y - vq.y) < (vp.drill_dia + vq.drill_dia) / 2.0:
                    _union(parent, nf + plated[p], nf + plated[q])

    groups: dict[int, list[int]] = {}
    for n in range(len(parent)):
        groups.setdefault(_find(parent, n), []).append(n)

    def net_of(n):
        return feats[n].net_name if n < nf else vias[n - nf].net_name

    def obj_of(n):
        return feats[n] if n < nf else vias[n - nf]

    used = set(model.net_names())
    new_groups, conflicts = [], []
    given_f = given_v = 0
    auto = model.auto_net_uids
    for members in groups.values():
        if not any(n < nf and geoms[n] is not None for n in members):
            continue                                        # a hole touching no copper, or empty copper
        unnamed = [n for n in members if net_of(n) in NO_NET_NAMES]
        if not unnamed:
            continue
        names = {net_of(n) for n in members} - NO_NET_NAMES
        if len(names) > 1:
            conflicts.append(sorted(names))
            continue
        if names:
            net = names.pop()
            for n in unnamed:
                obj_of(n).net_name = net
                auto.add(obj_of(n).uid)
                given_f += n < nf
                given_v += n >= nf
            continue
        area = sum(geoms[n].area for n in members if n < nf and geoms[n] is not None)
        new_groups.append((-area, min(obj_of(n).uid for n in members), unnamed))

    new_groups.sort()
    width = max(4, len(str(len(new_groups))))
    k = 0
    for _area, _uid, unnamed in new_groups:
        while True:
            k += 1
            base = f"{AUTO_PREFIX}{k:0{width}d}"
            if base not in used:
                break
        net = model.auto_net_renames.get(base, base)
        used.add(net)
        for n in unnamed:
            obj_of(n).net_name = net
            auto.add(obj_of(n).uid)
            given_f += n < nf
            given_v += n >= nf
    return dict(new_nets=len(new_groups), features=given_f, vias=given_v, conflicts=conflicts,
                seconds=time.time() - t0, tol_mm=tol_mm)


def clear_auto_nets(model: BoardModel) -> int:
    """Undo derive_nets: the copper and holes it named lose that net again. Renames are kept, so
    switching the option back on restores them. Returns how many objects were reset."""
    n = 0
    for obj in list(model.features) + list(model.vias):
        if obj.uid in model.auto_net_uids:
            obj.net_name = None
            n += 1
    model.auto_net_uids = set()
    return n


def is_auto_net(model: BoardModel, net: str) -> bool:
    """True if every object of the net got it from derive_nets (a net of the netlist is not, even if
    derive_nets extended it to unnamed copper)."""
    objs = [o for o in list(model.features) + list(model.vias) if o.net_name == net]
    return bool(objs) and all(o.uid in model.auto_net_uids for o in objs)


def rename_net(model: BoardModel, old: str, new: str) -> int:
    """Rename a net derived from connectivity everywhere (copper, holes, ports) and remember the
    rename for re-imports. Returns the number of copper objects renamed."""
    n = 0
    for obj in list(model.features) + list(model.vias):
        if obj.net_name == old:
            obj.net_name = new
            n += 1
    for p in model.ports:
        if p.net_name == old:
            p.net_name = new
    key = next((k for k, v in model.auto_net_renames.items() if v == old), old)
    if key == new:
        model.auto_net_renames.pop(key, None)
    else:
        model.auto_net_renames[key] = new
    return n
