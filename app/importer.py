"""Loads a folder of Gerber + Excellon fab outputs (plus an optional IPC-356
netlist) into the canonical BoardModel.

Net-name tagging strategy:
  1. Primary: GerberX2 ``.N`` attribute already attached to each graphic
     object by the exporting CAD tool (KiCad emits this by default). This is
     the most precise source since it's per-primitive.
  2. Fallback / cross-check: IPC-356 test records, nearest-point matched
     against pad (Flash) features and against drill hits, since Excellon
     files carry no net information of their own.
"""
from __future__ import annotations

import math
import re
import tempfile
from pathlib import Path
from typing import Optional

import gerbonara as gn

from . import fabfiles, gerber_fixups
from .fabfiles import FabMappingNeeded
from .model import BoardModel, CopperFeature, Via, via_on_layer

_NET_MATCH_TOL_MM = 0.05


def _net_from_attrs(attrs) -> Optional[str]:
    # Some gerbonara graphic-object instances (notably ones produced while
    # flattening arcs) never run through the dataclass-generated __init__ and
    # end up exposing the raw `attrs` dataclasses.Field descriptor from the
    # class body instead of an actual per-instance dict. Guard against that.
    if not isinstance(attrs, dict) or not attrs:
        return None
    for key in (".N", "N", "net", "net_name"):
        if key in attrs:
            val = attrs[key]
            # gerbonara stores X2 attributes as a list of field values
            if isinstance(val, (list, tuple)):
                return str(val[0]) if val else None
            return str(val)
    return None


def _layer_key(side: str, use: str) -> str:
    return f"{side}_{use}"


def _primitive_to_feature(prim, layer: str, net_name, ref_des, uid, is_zone=False, origin_xy=None) -> Optional[CopperFeature]:
    cls_name = type(prim).__name__
    if cls_name == "Line":
        geom = (prim.x1, prim.y1, prim.x2, prim.y2, prim.width)
        kind = "line"
    elif cls_name == "Circle":
        geom = (prim.x, prim.y, prim.r)
        kind = "circle"
    elif cls_name == "Rectangle":
        geom = (prim.x, prim.y, prim.w, prim.h, math.degrees(prim.rotation))
        kind = "rect"
    elif cls_name == "ArcPoly":
        geom = (list(prim.outline),)
        kind = "arcpoly"
    elif cls_name == "Arc":
        # approximate as a line between endpoints for rendering purposes; full
        # arc fidelity isn't needed to pick nets on the canvas
        geom = (prim.x1, prim.y1, prim.x2, prim.y2, getattr(prim, "width", 0.1))
        kind = "line"
    else:
        return None
    return CopperFeature(layer=layer, kind=kind, net_name=net_name, ref_des=ref_des, geom=geom, uid=uid,
                         is_zone=is_zone, origin_xy=origin_xy)


def _feature_polygon(f: CopperFeature):
    """Shapely area of one copper feature (None if degenerate)."""
    from shapely import affinity
    from shapely.geometry import LineString, Point, Polygon, box
    if f.kind == "line":
        x1, y1, x2, y2, w = f.geom
        if w <= 0:
            return None
        if math.hypot(x2 - x1, y2 - y1) < 1e-9:
            sh = Point(x1, y1).buffer(w / 2.0, 12)
        else:
            sh = LineString([(x1, y1), (x2, y2)]).buffer(w / 2.0, 8)
    elif f.kind == "circle":
        x, y, r = f.geom
        sh = Point(x, y).buffer(r, 16) if r > 0 else None
    elif f.kind == "rect":
        x, y, w, h, rot = f.geom
        sh = affinity.rotate(box(x - w / 2, y - h / 2, x + w / 2, y + h / 2), rot, origin=(x, y))
    elif f.kind == "arcpoly":
        (outline,) = f.geom
        if len(outline) < 3:
            return None
        sh = Polygon(outline)
        if not sh.is_valid:
            sh = sh.buffer(0)
    else:
        return None
    return None if sh is None or sh.is_empty or sh.area <= 0 else sh


def _hole_free(poly) -> list:
    """Split a polygon with holes into hole-free polygons (the BoardModel 'arcpoly' is an outline
    only). Each cut runs through a hole, so the hole opens into a notch on both sides; cutting at the
    median hole keeps the piece count ~ number of holes. The pieces touch along the cuts, and every
    consumer unions the copper of a net per layer, so they join again there."""
    from shapely.geometry import Polygon, box
    out, todo = [], [poly]
    while todo:
        p = todo.pop()
        if not p.interiors:
            out.append(p)
            continue
        minx, miny, maxx, maxy = p.bounds
        holes = sorted(((h.bounds[0] + h.bounds[2]) / 2, (h.bounds[1] + h.bounds[3]) / 2) for h in p.interiors)
        if maxx - minx >= maxy - miny:
            xs = sorted(c[0] for c in holes)[len(holes) // 2]
            halves = (box(minx - 1, miny - 1, xs, maxy + 1), box(xs, miny - 1, maxx + 1, maxy + 1))
        else:
            ys = sorted(c[1] for c in holes)[len(holes) // 2]
            halves = (box(minx - 1, miny - 1, maxx + 1, ys), box(minx - 1, ys, maxx + 1, maxy + 1))
        for hb in halves:
            part = p.intersection(hb)
            for g in getattr(part, "geoms", [part]):
                if isinstance(g, Polygon) and g.area > 1e-9:
                    todo.append(g)
    return out


def _apply_clear(feats: list, clear_shapes: list) -> list:
    """Subtract a block of clear-polarity shapes from the dark features drawn before it. Untouched
    features are kept as they are; a cut one is replaced by hole-free 'arcpoly' pieces carrying the
    same net, reference, zone flag and pad origin; a fully erased one is dropped."""
    from dataclasses import replace
    from shapely.geometry import Polygon
    from shapely.ops import unary_union
    from shapely.strtree import STRtree
    if not clear_shapes or not feats:
        return feats
    tree = STRtree(clear_shapes)
    out = []
    for f in feats:
        sh = _feature_polygon(f)
        if sh is None:
            out.append(f)
            continue
        idx = tree.query(sh, predicate="intersects")
        if len(idx) == 0:
            out.append(f)
            continue
        cut = unary_union([clear_shapes[i] for i in idx])
        rest = sh.difference(cut)
        if rest.is_empty or rest.area < 1e-9:
            continue                                          # erased completely
        if sh.area - rest.area < 1e-9:
            out.append(f)                                     # only touched
            continue
        for g in getattr(rest, "geoms", [rest]):
            if not isinstance(g, Polygon) or g.area < 1e-9:
                continue
            for piece in _hole_free(g.buffer(0) if not g.is_valid else g):
                out.append(replace(f, kind="arcpoly", geom=(list(piece.exterior.coords)[:-1],),
                                   source_attrs=dict(f.source_attrs)))
    return out


_GERBONARA_KEY = {
    fabfiles.ROLE_TOP: "top copper", fabfiles.ROLE_BOTTOM: "bottom copper",
    fabfiles.ROLE_DRILL_PLATED: "drill plated", fabfiles.ROLE_DRILL_NONPLATED: "drill nonplated",
    fabfiles.ROLE_DRILL_UNKNOWN: "drill unknown", fabfiles.ROLE_NETLIST: "other netlist",
}


def load_fab_outputs(directory: str, overrides: Optional[dict] = None, spans: Optional[dict] = None) -> BoardModel:
    """Load a folder of Gerber/Excellon (and, if present, IPC-356) files whatever CAD tool wrote them.

    Every file is classified on its own (Gerber X2 attribute, then the CAD tool's naming convention,
    then words in the name -- see fabfiles.py); `overrides` = {file name: role} replaces or completes
    that. `spans` = {drill file name: (first, last) layer number or None} sets which copper layers a drill
    file's holes join (blind/buried vias; None = through), replacing what the file says. Raises
    FabMappingNeeded (carrying the classification) when a file's role is unknown, so the caller can ask the
    user instead of failing."""
    files = fabfiles.scan_folder(directory)
    for f in files:
        if overrides and f.name in overrides:
            f.role, f.how = overrides[f.name], "chosen by you"
        if spans and f.name in spans:
            f.span = tuple(spans[f.name]) if spans[f.name] else None
            f.span_how = "chosen by you"
    problems = fabfiles.missing_roles(files)
    if problems:
        raise FabMappingNeeded(files, "; ".join(problems))

    used = [f for f in files if f.role != fabfiles.ROLE_IGNORE]
    ov = {re.escape(f.name): (_GERBONARA_KEY.get(f.role) or f.role) for f in used}
    # board_name is given because gerbonara derives it from the common file-name prefix and fails
    # (UnboundLocalError) for names such as b.GTL / b.G1 / b.GP1 that share only one letter
    with tempfile.TemporaryDirectory(prefix="pcb_gerber_fix_") as tmp:
        tmp_dir = Path(tmp)
        # Xpedition/Mentor writes unpadded interpolation G-codes (G1/G2/G3) that trip a gerbonara
        # 1.6.3 bug on the first arc -- see gerber_fixups.py. Only files that actually need it get a
        # (temporary) normalized copy; everything else, including drills and the netlist, is untouched.
        paths = [gerber_fixups.normalize_if_needed(f.path, tmp_dir) if f.kind == "gerber" else f.path
                for f in used]
        stack = gn.LayerStack.from_files(paths, board_name=Path(directory).name or "board",
                                         overrides=ov, autoguess=False)
    model = model_from_stack(stack, {f.name: f.span for f in used if f.kind == "excellon"})
    model.source_dir = directory
    model.drill_span_overrides = dict(spans or {})
    report = [[f.name, f.kind, f.role, f.how + (f"; joins {fabfiles.span_text(f.span)} ({f.span_how})"
                                                if f.kind == "excellon" and f.span else "")] for f in files]
    # net names for pads/vias/pours that carry no Gerber X2 net attribute (Altium, Xpedition ... write
    # none): apply the IPC-D-356 netlist that is in the folder. gerbonara's stack does not do it.
    for row, f in zip(report, files):
        if f.role == fabfiles.ROLE_NETLIST:
            try:
                load_netlist(model, str(f.path))
                row[3] += f"; applied: {len(model.net_names())} nets"
            except Exception as exc:                                  # noqa: BLE001
                row[3] += f"; could NOT be read ({exc})"
    # apply_netlist (via load_netlist above) already appended an info row of its own to
    # model.import_report (e.g. the net-propagation summary) -- keep it, don't overwrite it with
    # just the per-file rows built here.
    extra = [r for r in model.import_report if r[0] not in {f.name for f in files}]
    model.import_report = [tuple(r) for r in report] + extra
    return model


def model_from_stack(stack, spans: Optional[dict] = None) -> BoardModel:
    """Convert an already-constructed gerbonara LayerStack into a BoardModel.
    Split out from load_fab_outputs so it can be exercised directly (e.g. in
    tests, or from callers that build a LayerStack some other way) without
    going through gerbonara's directory-name autoguessing heuristics.
    `spans` = {drill file name: layer span (fabfiles numbering) or None}: the holes of a file with a span
    are blind/buried, their barrel joins only those copper layers."""
    model = BoardModel()
    uid = 0
    n_cleared = {}
    n_cu = len(list(stack.copper_layers))

    def span_of(drill_file):
        name = Path(str(getattr(drill_file, "original_path", "") or "")).name
        span = (spans or {}).get(name)
        if span and max(k for k in span if k != fabfiles.BOTTOM) > n_cu and name not in odd_spans:
            odd_spans.append(name)
            model.import_report.append((
                "(drill layers)", "warning", "",
                f"{name} joins {fabfiles.span_text(span)}, but only {n_cu} copper layers were imported: its holes "
                f"are taken as " + (" to ".join(k.replace("_copper", "") for k in keys) if (keys := fabfiles.span_layer_keys(
                    span, n_cu)) else "through holes") + ". Check the layer mapping (File > Check / Edit Layer Mapping)."))
        return fabfiles.span_layer_keys(span, n_cu) or (None, None)
    odd_spans: list = []

    for (side, use), gerber_file in stack.copper_layers:
        layer = _layer_key(side, use)
        # Gerber image polarity (%LPD*% dark / %LPC*% clear) is order dependent: a clear object erases
        # whatever was drawn BEFORE it on the layer, never what comes after. Altium cuts every pour's
        # clearances out this way (a dark pour region, then a block of clear regions); ignoring it
        # turns the whole layer into solid copper. Dark features are collected per layer and each
        # block of clear objects is subtracted from the dark features drawn so far.
        layer_feats: list = []
        clear_block: list = []
        for obj in gerber_file.objects:
            dark = bool(getattr(obj, "polarity_dark", True))
            if dark and clear_block:
                layer_feats = _apply_clear(layer_feats, clear_block)
                n_cleared[layer] = n_cleared.get(layer, 0) + len(clear_block)
                clear_block = []
            is_zone = type(obj).__name__ == "Region"
            # A Flash's aperture macro (a rounded-rect pad, say) decomposes
            # into ~9 separate circle/rect/arcpoly primitives via
            # to_primitives(); every one of them is really the same
            # electrical pad, so tag them all with the Flash's own (x, y) --
            # its true center -- rather than let each fragment stand alone
            # with no other connection to the rest of the conductor network.
            origin_xy = None
            if type(obj).__name__ == "Flash":
                conv = obj.converted("mm")
                origin_xy = (conv.x, conv.y)
            net_name = _net_from_attrs(getattr(obj, "attrs", None))
            ref_des = None
            attrs = getattr(obj, "attrs", None)
            attrs = attrs if isinstance(attrs, dict) else {}
            for key in (".C", "C", "ref_des"):
                if key in attrs:
                    v = attrs[key]
                    ref_des = str(v[0]) if isinstance(v, (list, tuple)) else str(v)
                    break
            for prim in obj.to_primitives(unit="mm"):
                feat = _primitive_to_feature(prim, layer, net_name, ref_des, 0, is_zone=is_zone,
                                             origin_xy=origin_xy)
                if feat is None:
                    continue
                if dark:
                    layer_feats.append(feat)
                else:
                    sh = _feature_polygon(feat)
                    if sh is not None:
                        clear_block.append(sh)
        if clear_block:
            layer_feats = _apply_clear(layer_feats, clear_block)
            n_cleared[layer] = n_cleared.get(layer, 0) + len(clear_block)
        for feat in layer_feats:
            feat.uid = uid
            model.features.append(feat)
            uid += 1
    if n_cleared:
        model.import_report.append((
            "(clear polarity)", "info", "",
            "clear (%LPC) shapes subtracted from the copper drawn before them: "
            + ", ".join(f"{k} {v}" for k, v in n_cleared.items())))

    n_partial: dict = {}
    for drill_file in stack.drill_layers:
        first, last = span_of(drill_file)
        for obj in drill_file.objects:
            if type(obj).__name__ != "Flash":
                continue
            if first:
                n_partial[(first, last)] = n_partial.get((first, last), 0) + 1
            aperture = obj.aperture
            dia = getattr(aperture, "diameter", None)
            plated = getattr(aperture, "plated", None)
            conv = obj.converted("mm")
            model.vias.append(Via(
                uid=uid,
                net_name=_net_from_attrs(getattr(obj, "attrs", None)),
                x=conv.x, y=conv.y,
                drill_dia=dia if dia is not None else 0.3,
                is_plated=bool(plated) if plated is not None else True,
                start_layer=first, end_layer=last,
            ))
            uid += 1
    # Plated slots and routed holes (Excellon G85 / G00-M15-G01-M16 rout paths) are Line objects. A
    # plated one is a barrel like any hole: it joins its pads on every layer (connector and press-fit
    # pins sit in them). The model has round holes only, so each slot becomes a chain of overlapping
    # plated holes of the slot width along its path. Rout lines without the plated flag (the board
    # outline rout, milled cut-outs) are not holes in the copper and are skipped. Appended after all
    # round holes so their uids stay what they were.
    n_slot, n_slot_vias = 0, 0
    for drill_file in stack.drill_layers:
        first, last = span_of(drill_file)
        for obj in drill_file.objects:
            if type(obj).__name__ != "Line" or getattr(obj.aperture, "plated", None) is not True:
                continue
            c = obj.converted("mm")
            w = getattr(obj.aperture, "diameter", None) or 0.0
            if w <= 0:
                continue
            length = math.hypot(c.x2 - c.x1, c.y2 - c.y1)
            n = max(1, math.ceil(length / (w / 4.0))) + 1 if length > 1e-9 else 1
            centre = ((c.x1 + c.x2) / 2.0, (c.y1 + c.y2) / 2.0)
            wall = 2.0 * length + math.pi * w                  # the slot's wall length (perimeter)
            for k in range(n):
                t = k / (n - 1) if n > 1 else 0.0
                model.vias.append(Via(uid=uid, net_name=_net_from_attrs(getattr(obj, "attrs", None)),
                                      x=c.x1 + t * (c.x2 - c.x1), y=c.y1 + t * (c.y2 - c.y1),
                                      drill_dia=w, is_plated=True, slot_center=centre, barrel_mm=wall / n,
                                      start_layer=first, end_layer=last))
                uid += 1
            n_slot += 1
            n_slot_vias += n
    if n_slot:
        model.import_report.append((
            "(plated slots)", "info", "",
            f"{n_slot} plated slot(s)/routed hole(s), each modelled as a chain of overlapping plated holes "
            f"of the slot width ({n_slot_vias} holes)"))
    if n_partial:
        model.import_report.append((
            "(blind/buried holes)", "info", "",
            "holes that join only some copper layers: " + "; ".join(
                f"{k} {a.replace('_copper', '')} to {b.replace('_copper', '')}" for (a, b), k in n_partial.items())
            + ". They connect copper, carry current and heat only between those layers."))

    if getattr(stack, "netlist", None) is not None:
        apply_netlist(model, stack.netlist)

    return model


def load_netlist(model: BoardModel, path: str) -> None:
    """Explicitly (re)load an IPC-356 netlist file and apply it to an
    already-loaded BoardModel."""
    text = Path(path).read_text(errors="replace")
    # IPC-D-356A '307' records are vias that reach neither outer layer (KiCad writes its buried vias this
    # way, and its blind ones too); gerbonara reads only 317/327/367 and dropped them, so those vias had no
    # net. They carry the same fields as a 317 through-hole record.
    text = re.sub(r"(?m)^307", "317", text)
    netlist = gn.Netlist.from_string(text, path)
    model.netlist_path = path
    apply_netlist(model, netlist)


def apply_netlist(model: BoardModel, netlist) -> None:
    """Match IPC-356 test records onto vias and pad-shaped features that
    don't already carry a net name from GerberX2 attributes (nearest-point,
    for circle/rect pads and as a first try for arcpoly custom pad shapes),
    and, for filled zones/pours -- which gerbonara's Region objects never
    carry a GerberX2 net attribute for, and which are too large for a
    nearest-point match -- fall back to point-in-polygon containment against
    the same records (only applied when exactly one net's worth of records
    falls inside the polygon, to avoid guessing on an ambiguous pour).

    IPC-356 net names are canonicalized against whatever casing the net
    already has in the model (from GerberX2 attrs) since the IPC-356 format
    itself is conventionally all-uppercase and would otherwise appear to be
    a second, distinct net."""
    records = [r for r in netlist.test_records if r.net_name and r.x is not None and r.y is not None]
    if not records:
        return

    def record_xy(r):
        rx = r.unit.convert_to("mm", r.x) if r.unit is not None else r.x
        ry = r.unit.convert_to("mm", r.y) if r.unit is not None else r.y
        return rx, ry

    # Unit-converted once, not per feature: a real multilayer board can have tens of thousands of
    # pads/vias and thousands of netlist records, and nearest_net/containing_net are called once per
    # feature -- redoing the per-record unit conversion inside that loop made it O(features x
    # records) of avoidable work on top of the O(features x records) distance computation itself
    # (166 s on a 46k-feature, 394-net board). The KD-tree turns the distance search itself into
    # O(features x log records); the remaining unit-conversion pass is a single O(records) up front.
    import numpy as np
    from scipy.spatial import KDTree
    rec_xy = np.array([record_xy(r) for r in records])
    rec_nets = [r.net_name for r in records]
    tree = KDTree(rec_xy)
    # the record of a blind/buried via names copper only on the layers that via reaches: per layer, a tree of
    # the records that apply there (all of them on a board with through holes only)
    n_cu = model.n_copper()
    partial = [v for v in model.vias if v.start_layer]
    rec_via = [None] * len(records)
    if partial:
        d, k = KDTree([(v.x, v.y) for v in partial]).query(rec_xy)
        for i in np.flatnonzero(d < _NET_MATCH_TOL_MM).tolist():
            rec_via[i] = partial[int(k[i])]
    layer_trees: dict = {}

    def tree_for(layer):
        if not partial or layer is None:
            return tree, None
        if layer not in layer_trees:
            ok = [i for i in range(len(records)) if rec_via[i] is None or via_on_layer(rec_via[i], layer, n_cu)]
            layer_trees[layer] = (KDTree(rec_xy[ok]) if ok else None, ok)
        return layer_trees[layer]

    existing_by_lower = {n.lower(): n for n in model.net_names()}

    def canonical(net_name: str) -> str:
        return existing_by_lower.get(net_name.lower(), net_name)

    def nearest_net(x: float, y: float, layer=None) -> Optional[str]:
        t, ok = tree_for(layer)
        if t is None:
            return None
        d, idx = t.query((x, y))
        idx = ok[idx] if ok is not None else idx
        return canonical(rec_nets[idx]) if d < _NET_MATCH_TOL_MM else None

    def containing_net(outline, layer=None) -> Optional[str]:
        from shapely.geometry import Point, Polygon
        try:
            poly = Polygon(outline)
        except Exception:
            return None
        # Narrow to records near the polygon first (its bounding box, padded a touch): a pour can be
        # large, but the netlist as a whole is not, so this keeps containing_net cheap too.
        x0, y0, x1, y1 = poly.bounds
        cx, cy, r = (x0 + x1) / 2, (y0 + y1) / 2, math.hypot(x1 - x0, y1 - y0) / 2 + 1e-6
        t, ok = tree_for(layer)
        if t is None:
            return None
        hits = t.query_ball_point((cx, cy), r)
        hits = [ok[i] for i in hits] if ok is not None else hits
        nets_inside = {rec_nets[i] for i in hits if poly.contains(Point(*rec_xy[i]))}
        return canonical(nets_inside.pop()) if len(nets_inside) == 1 else None

    for via in model.vias:
        net = nearest_net(via.x, via.y)
        if net:
            via.net_name = net

    for feat in model.features:
        if feat.kind == "circle":
            x, y, _r = feat.geom
        elif feat.kind == "rect":
            x, y, _w, _h, _rot = feat.geom
        elif feat.kind == "arcpoly":
            (outline,) = feat.geom
            xs = [p[0] for p in outline]; ys = [p[1] for p in outline]
            x, y = sum(xs) / len(xs), sum(ys) / len(ys)
        else:
            continue
        net = nearest_net(x, y, feat.layer)
        if not net and feat.kind == "arcpoly":
            net = containing_net(outline, feat.layer)
        if net:
            feat.net_name = net

    n_prop, n_conflict = propagate_zone_nets(model)
    if n_prop or n_conflict:
        model.import_report = list(model.import_report) + [(
            "(net propagation)", "info", None,
            f"gave {n_prop} pour piece(s) with no matched net the net of a touching piece"
            + (f"; {n_conflict} group(s) left unresolved because they touch pieces of more than one "
               f"already-known net" if n_conflict else ""))]
    n_pad, n_pad_conflict = propagate_unnamed_copper_nets(model)
    if n_pad or n_pad_conflict:
        model.import_report = list(model.import_report) + [(
            "(net propagation)", "info", None,
            f"gave {n_pad} copper piece(s) without a net (or 'N/C') the net of the plated vias inside them or of "
            f"the copper they touch on the same layer"
            + (f"; {n_pad_conflict} group(s) left without a net because they touch more than one net"
               if n_pad_conflict else ""))]


NO_NET_NAMES = {None, "", "N/C"}      # "N/C": Gerber X2 reserved name for a pad on no net (KiCad writes it)


def propagate_unnamed_copper_nets(model: BoardModel) -> tuple[int, int]:
    """Copper with no net -- or the Gerber X2 'N/C' (not connected) name, which KiCad writes for pads
    of footprints whose pads were given no net -- is still metal: if it touches copper of a known net
    on the same layer, or a plated via of a known net passes through it, it carries that net. Real
    case (C-par board): the capacitor pads are netless islands joined to the inner planes only by
    vias-in-pad; without this step they would be left out of the R/L model.

    Netless pieces that touch each other form one group (all the strokes and fills of one pad); the
    group takes the net if exactly one net is found among the touching named copper and the vias
    inside it. A group that touches several nets is left alone. Returns (pieces given a net, groups
    left alone because of a conflict)."""
    from shapely import STRtree
    from shapely.geometry import Point

    from .pypeec_gen import _feature_geom

    given, conflicts = 0, 0
    by_layer: dict[str, list] = {}
    for f in model.features:
        by_layer.setdefault(f.layer, []).append(f)
    n_cu = model.n_copper()
    all_named = [v for v in model.vias if v.is_plated and v.net_name not in NO_NET_NAMES]

    for layer, feats in by_layer.items():
        unnamed = [i for i, f in enumerate(feats) if f.net_name in NO_NET_NAMES]
        if not unnamed:
            continue
        named_vias = [v for v in all_named if via_on_layer(v, layer, n_cu)]      # blind/buried: its layers only
        via_tree = STRtree([Point(v.x, v.y) for v in named_vias]) if named_vias else None
        geoms = []
        for f in feats:
            try:
                g = _feature_geom(f)
            except Exception:                                     # noqa: BLE001 -- degenerate feature
                g = None
            geoms.append(g if g is not None and not g.is_empty else None)
        idx = [i for i, g in enumerate(geoms) if g is not None]
        tree = STRtree([geoms[i].buffer(_NET_MATCH_TOL_MM / 2) for i in idx])
        pos_of = {i: k for k, i in enumerate(idx)}
        unnamed = [i for i in unnamed if geoms[i] is not None]
        parent = {i: i for i in unnamed}

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        touch_nets: dict[int, set] = {i: set() for i in unnamed}
        for i in unnamed:
            g = geoms[i].buffer(_NET_MATCH_TOL_MM / 2)
            for k in tree.query(g, predicate="intersects"):
                j = idx[int(k)]
                if j == i:
                    continue
                if feats[j].net_name in NO_NET_NAMES:
                    if j in parent:
                        ra, rb = find(i), find(j)
                        if ra != rb:
                            parent[ra] = rb
                else:
                    touch_nets[i].add(feats[j].net_name)
            if via_tree is not None:
                for k in via_tree.query(geoms[i], predicate="contains"):
                    touch_nets[i].add(named_vias[int(k)].net_name)

        groups: dict[int, list] = {}
        for i in unnamed:
            groups.setdefault(find(i), []).append(i)
        for members in groups.values():
            nets = set().union(*(touch_nets[i] for i in members))
            if len(nets) == 1:
                net = nets.pop()
                for i in members:
                    feats[i].net_name = net
                    given += 1
            elif len(nets) > 1:
                conflicts += 1
    return given, conflicts


def propagate_zone_nets(model: BoardModel) -> tuple[int, int]:
    """Some CAD tools (confirmed on a real Xpedition/Mentor Graphics export) write a single pour as
    many separate Gerber Region pieces instead of one polygon with holes. Each piece only gets a net
    from `apply_netlist` if an IPC-356 test point happens to fall on/in that specific piece, which a
    thin slice of the decomposition often doesn't -- on that real board, 12-48% of pour pieces per
    layer came out with no net this way, despite genuinely being part of a named plane.

    Pieces that physically touch or overlap ARE the same copper, so this spreads an already-resolved
    net across every zone piece connected to it on the SAME layer (copper on different layers touching
    in (x, y) is not electrically connected, so layers are never mixed here). A connected group that
    touches more than one already-known net is left untouched rather than guessed at -- that shouldn't
    happen for a genuine single-net pour, and if it does the ambiguity is real. Returns
    (pieces given a net, groups left unresolved because of such a conflict)."""
    from shapely import STRtree
    from shapely.geometry import Polygon

    given, conflicts = 0, 0
    by_layer: dict[str, list] = {}
    for f in model.features:
        if f.is_zone and f.kind == "arcpoly":
            by_layer.setdefault(f.layer, []).append(f)

    for feats in by_layer.values():
        polys = []
        for f in feats:
            (outline,) = f.geom
            try:
                p = Polygon(outline)
            except Exception:                                     # noqa: BLE001 -- degenerate outline
                p = Polygon()
            if not p.is_valid:
                p = p.buffer(0)
            # Buffered by the same tolerance used elsewhere for "this is Gerber-file rounding noise,
            # not a real gap": a decomposition seam can be a hairline apart even where the pour is
            # genuinely continuous, while an actual clearance to a different net is far larger.
            polys.append(p.buffer(_NET_MATCH_TOL_MM) if not p.is_empty else p)

        parent = list(range(len(feats)))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        tree = STRtree(polys)
        for i, p in enumerate(polys):
            if p.is_empty:
                continue
            for j in tree.query(p):
                j = int(j)
                if j <= i or not p.intersects(polys[j]):
                    continue
                ra, rb = find(i), find(j)
                if ra != rb:
                    parent[ra] = rb

        groups: dict[int, list[int]] = {}
        for i in range(len(feats)):
            groups.setdefault(find(i), []).append(i)

        for idxs in groups.values():
            nets = {feats[i].net_name for i in idxs if feats[i].net_name}
            if len(nets) != 1:
                conflicts += len(nets) > 1
                continue
            net = nets.pop()
            for i in idxs:
                if feats[i].net_name is None:
                    feats[i].net_name = net
                    given += 1

    return given, conflicts
