"""Generate a FastHenry2 .inp deck (R + L extraction) from a BoardModel.

Port convention: each "edge" port the user defines on canvas (two clicks =
two terminal points) becomes one FastHenry `.external` pair -- the same
convention used by hand for every GateIn/GateOut/Return port built earlier
in this project. "point" ports are not used here (they're for single-
terminal concepts like Elmer capacitance nodes); an edge port's two points
may land on different nets, but each individual point must resolve to a net
that actually has copper on this board, or the port can't be wired in.

Geometry handling:
  - non-zone "line" features (routed traces) become FastHenry E segments.
  - zone/pour features (is_zone=True) become one FastHenry G plane per zone. The
    plane is FastHenry's rectangle, meshed on a cell-centred node lattice over the
    zone's bounding box; nodes whose cell is not (mostly) inside the pour outline are
    removed with `hole rect` directives, so notches, cut-outs and holes follow the
    real copper. `polygon_planes=False` keeps the full bounding box (old behaviour).
  - a trace that runs up to a pad's centre starts at the pad's edge instead: the part
    inside the pad is pad copper, so counting it as trace overestimates R and L
    (`trim_at_pads`, on by default; the trimmed end is tied to the pad-centre node).
  - vias: a plated hole is a hollow copper tube between the copper layers it connects, written
    as four z-directed wall segments (same copper area and about the same perimeter as the round
    barrel; plating thickness is a setting because the drill file does not carry it) tied to
    the per-layer nodes at its (x, y). Ideal shorts (.equiv) are the fallback (`model_vias`
    off or an unplated hole). Before this, every via was an ideal short: no barrel R or L.
  - pad shapes (circle/rect, non-zone) are not turned into their own
    elements; they are the geometric anchor for port/via lookup and, on a
    plane, the footprint of a contact patch (below).

Meshing (settings the user can override, see FastHenrySettings):
  - Skin/proximity effect. A FastHenry G plane takes its OWN `nhinc=`/`rh=`
    (User Guide, plane definition: "If nhinc is omitted, the value of 1 is
    used regardless of the .Default setting"), so `.default nhinc` never
    reached the planes and R(f) of a plane stayed flat with frequency.
    Planes now get explicit `nhinc`/`rh`; segments get them via `.default`.
    Suggested counts make the smallest filament <= SKIN_TARGET_FRAC * skin
    depth at fmax. Measured on a 30 mm, 35 um plane pair (100 MHz, delta =
    6.6 um): R = 1.14 / 3.24 / 4.97 / 5.54 / 5.61 mOhm for plane nhinc =
    1 / 2 / 3 / 5 / 7 (smallest filament 35 / 14 / 8.8 / 3.5 / 1.6 um).
  - Contacts. A single-node via/port contact makes R and L depend on the cell
    size (spreading resistance of a point diverges), so a contact becomes a
    PATCH: every plane node inside the pad footprint, all tied together.
    Measured (30 mm plane, 1.5 mm contacts): patch resolved by 1 / 2 / 3 / 4 / 6
    nodes across gives R = -17% / -10% / -2.9% / -2.7% / 0 relative to the
    finest mesh, L likewise.
  - Lateral resolution. The return current in a plane under a trace is only a few
    times the dielectric gap wide. gate_ex_1 (0.2 mm gap), plane-only sweep, all
    filaments 1: PORT_3 L at 100 MHz = 14.95 / 14.04 / 13.96 / 13.93 / 13.80 / 13.75 nH
    for cell = 0.5 / 0.35 / 0.25 / 0.175 / 0.12 / 0.085 mm (within ~1.5% from a cell of
    about the gap down); its R at 100 MHz = 4.3 / 6.5 / 7.1 / 7.2 / 7.9 / 8.6 mOhm, i.e.
    plane-dominated R was still rising ~9% per step below 0.175 mm.
  - Filament counts do not multiply out: with trace 5x11 and plane 5 filaments the
    excess R over the unfiltered deck is the sum of the trace-only and plane-only
    excess (0.3% on 6 of 6 checks), so effects can be studied separately.
  - FastHenry 3.0 stops ("Huh? filament not expected length") on trace nwinc > 1
    together with plane nhinc > 1, so in that case each trace's width filaments are
    written as separate parallel nwinc=1 segments tied at both ends (verified equal to
    native filaments through the additivity check above).
  - Node lattice. FastHenry's plane nodes are the (seg+1)^2 grid VERTICES
    (multiples of the cell from the plane corner) and a reference point
    attaches to the nearest one. A point between vertices is a tie that
    FastHenry breaks arbitrarily (neighbouring patch nodes may then land on
    one vertex: "ground plane node ... coincident with another node"), so
    every reference point is placed exactly ON a vertex.

Known limitations, flagged rather than hidden:
  - the outline is followed to the mesh resolution only: features narrower than
    a cell (thermal-relief spokes, slits, thin necks) are lost, and a small island
    around a contact is joined to the pour by a one-node bridge (reported).
  - the plane mesh is uniform (one cell size per plane); FastHenry's
    non-uniform planes (contact decay_rect) would allow fine contacts on a
    coarse plane but are not generated.
  - trace filaments are one uniform nhinc/nwinc for every segment; a wide
    trace needs far more width filaments than a narrow one to resolve skin
    depth, so the suggestion is capped and reported (see the review text).
  - no coplanar-proximity pre-flight check: a plane meshed too close to
    another conductor can still produce the NaN failure this project hit
    and worked around by hand earlier (see gate_ex_1's plane_isolation_test).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from shapely.geometry import Point, Polygon, box as _box

from .model import BoardModel, via_span

COPPER_SIGMA_S_PER_MM = 58000.0  # S/mm = S/m / 1000, matches every FastHenry
# deck built earlier in this project via FreeCAD's EM Workbench with `.units mm`.
MU0 = 4e-7 * math.pi

# --- defaults / suggestion rules -------------------------------------------------
DEFAULT_FMIN = 1e4
DEFAULT_FMAX = 2e8          # a little above CISPR 25's 108 MHz
DEFAULT_NDEC = 2.0          # solve time is proportional to the number of frequency points
SKIN_TARGET_FRAC = 0.6      # smallest filament <= this * skin depth (nhinc=5 = 0.53 delta was
# within 1.3% of nhinc=7 = 0.24 delta at 100 MHz; nhinc=3 = 1.3 delta was 11.5% low)
FILAMENT_RATIO = 2.0        # FastHenry's own default rh / rw
RESOLVED_FRACTION = 0.7     # warn only if the layout resolves skin depth up to less than this * fmax
PLANE_NHINC_MAX = 7         # largest plane filament count validated (cost ~ x7 CPU at 5)
SEG_NHINC_MAX = 7
SEG_NWINC_MAX = 11
PLANE_CELL_MIN_MM = 0.15    # finest suggested cell
PLANE_CELL_MAX_MM = 5.0
PLANE_CELL_DEFAULT_MM = 0.5
CONTACT_NODES_ACROSS = 3    # >= 3 nodes across a contact: within ~3% of the finest mesh
PLANE_SEG_MIN = 10
CELL_TO_GAP_WARN = 1.5      # warn when the plane cell exceeds this * distance to the nearest copper layer
PLANE_BUDGET_UNITS = 45000  # sum(plane cells) * plane nhinc. Measured: 45k cells at nhinc 1
# took 500 s (memory ~23 KB/cell, CPU ~ N^2); 80k cells did not finish in 30 min.
BRIDGE_MAX_NODES = 400     # a copper island (thermal-relief pad ...) up to this size is bridged to the pour
VIA_PLATING_DEFAULT_UM = 25.0   # typical barrel plating; the Gerber/Excellon files do not carry it
VIA_NHINC_MAX = 5
TRIM_MIN_LEFT_MM = 0.05     # never trim a trace shorter than this (or than its own width / 2)
HOLES_WARN = 3000           # number of `hole rect` directives above which a deck gets heavy
PORT_SNAP_TOL_MM = 0.3      # how far a user's click may land from the real node
FOOTPRINT_MATCH_TOL_MM = 0.05

# contact resolution -> measured R/L error relative to the finest mesh (30 mm test plane)
_CONTACT_ERROR_PCT = {1: 17, 2: 10}


class DeckBuildError(Exception):
    pass


@dataclass
class DeckWarning:
    message: str


@dataclass
class FastHenrySettings:
    """Everything the user may change. `suggest_settings` fills in recommended values."""
    fmin: float = DEFAULT_FMIN
    fmax: float = DEFAULT_FMAX
    ndec: float = DEFAULT_NDEC
    # routed traces (E segments), written on the `.default` line
    seg_nhinc: int = 1
    seg_nwinc: int = 1
    seg_rh: float = FILAMENT_RATIO
    seg_rw: float = FILAMENT_RATIO
    # zones / pours (G planes): own nhinc/rh on the plane line
    plane_nhinc: int = 1
    plane_rh: float = FILAMENT_RATIO
    plane_cell_mm: float = PLANE_CELL_DEFAULT_MM
    contact_patches: bool = True   # False: each contact is the single nearest plane node
    polygon_planes: bool = True    # mesh the true pour shape (cut-outs, holes); False: bounding box
    trim_at_pads: bool = True      # a trace starts at its pad's edge, the pad being one equipotential node
    # plated via barrels: a hollow tube of `via_plating_um` copper between the layers it connects
    # (its own R and L) instead of an ideal short
    model_vias: bool = True
    via_plating_um: float = VIA_PLATING_DEFAULT_UM
    via_nhinc: int = 1             # filaments across the plating thickness (skin effect in the barrel)
    # Write each trace's width filaments as separate parallel `nwinc=1` segments tied at both
    # ends. None = automatic: needed whenever trace nwinc > 1 and plane nhinc > 1, because
    # FastHenry 3.0 stops with "Huh? filament not expected length" on that combination
    # (measured on the gate_ex_1 board; each half alone solves, and so does trace nwinc = 1).
    expand_width_filaments: Optional[bool] = None

    def expands_width(self, has_planes: bool) -> bool:
        if self.expand_width_filaments is not None:
            return self.expand_width_filaments and self.seg_nwinc > 1
        return has_planes and self.seg_nwinc > 1 and self.plane_nhinc > 1

    @property
    def n_freq_points(self) -> int:
        if self.fmax <= self.fmin:
            return 1
        return int(round(math.log10(self.fmax / self.fmin) * self.ndec)) + 1


@dataclass
class DeckEstimate:
    delta_mm: float                                   # skin depth at fmax
    plane_cells: list = field(default_factory=list)   # [(label, nx, ny, nodes kept)]
    total_plane_cells: int = 0                        # plane nodes actually meshed
    plane_units: int = 0                              # cells * plane nhinc
    n_freq_points: int = 0
    plane_smallest_um: Optional[float] = None
    seg_smallest_h_um: Optional[float] = None
    seg_smallest_w_um: Optional[float] = None
    width_expanded: bool = False                      # trace width filaments written as parallel segments
    vias_modelled: int = 0                            # plated via barrels written as R-L elements
    via_typ_r_mohm: float = 0.0                       # DC resistance of one barrel over the full board thickness
    via_typ_l_nh: float = 0.0                         # its partial self-inductance
    trimmed_ends: int = 0                             # trace ends moved from a pad centre to its edge
    trimmed_mm: float = 0.0                           # total trace length that became pad copper
    warnings: list = field(default_factory=list)      # list[str]


def via_barrel_walls(drill_mm: float, plating_mm: float):
    """The plated barrel as a hollow SQUARE tube of four walls, each `plating_mm` thick, with the same
    copper area as the round annulus (pi * t * (d + t)) and a perimeter close to its mean circumference.
    Returns [(dx, dy, width, wx, wy)]: wall centre offset from the via centre, wall width and the unit
    vector along the width. Two walls are one thickness shorter so the corners are not double-counted."""
    d, t = drill_mm, plating_mm
    s = (math.pi * (d + t) + 2 * t) / 4.0                    # 2*t*s + 2*t*(s - t) = pi*t*(d + t)
    return [(+s / 2, 0.0, s, 0, 1), (-s / 2, 0.0, s, 0, 1),
            (0.0, +s / 2, s - t, 1, 0), (0.0, -s / 2, s - t, 1, 0)]


def via_barrel_estimate(length_mm: float, drill_mm: float, plating_mm: float) -> tuple[float, float]:
    """(DC resistance in ohm, partial self-inductance in H) of one plated barrel of that length:
    R = rho*l / (pi*t*(d+t)); L = 2e-7*l*(ln(2l/r) - 1 + r/l) for a thin tube of mean radius r
    (surface current, i.e. the high-frequency value)."""
    l, d, t = length_mm * 1e-3, drill_mm * 1e-3, plating_mm * 1e-3
    r = (d + t) / 2.0
    R = (1.0 / (COPPER_SIGMA_S_PER_MM * 1000.0)) * l / (math.pi * t * (d + t))
    L = 2e-7 * l * (math.log(2 * l / r) - 1.0 + r / l)
    return R, L


def skin_depth_mm(f_hz: float) -> float:
    return 1000.0 / math.sqrt(math.pi * f_hz * MU0 * COPPER_SIGMA_S_PER_MM * 1000.0)


def freq_for_skin_depth_hz(delta_mm: float) -> float:
    d = delta_mm / 1000.0
    return 1.0 / (math.pi * MU0 * COPPER_SIGMA_S_PER_MM * 1000.0 * d * d)


def filament_weights(n: int, ratio: float) -> list[float]:
    """Relative filament sizes across one dimension, as FastHenry lays them out:
    symmetric, `ratio` times larger for each step toward the centre
    (nhinc=5, rh=2 -> 1:2:4:2:1)."""
    return [ratio ** min(i, n - 1 - i) for i in range(n)]


def filament_sizes(dim_mm: float, n: int, ratio: float) -> list[float]:
    """Absolute filament sizes across `dim_mm` (see filament_weights)."""
    w = filament_weights(n, ratio)
    return [dim_mm * x / sum(w) for x in w]


def smallest_filament_mm(dim_mm: float, n: int, ratio: float) -> float:
    w = filament_weights(n, ratio)
    return dim_mm * min(w) / sum(w)


def suggest_filaments(dim_mm: float, delta_mm: float, ratio: float, n_max: int) -> int:
    """Smallest count whose smallest filament is <= SKIN_TARGET_FRAC * skin depth
    (n_max if that is not reachable)."""
    for n in range(1, n_max + 1):
        if smallest_filament_mm(dim_mm, n, ratio) <= SKIN_TARGET_FRAC * delta_mm:
            return n
    return n_max


class _NodeRegistry:
    """Coordinates -> stable FastHenry node names, snapping to an existing
    node within `tol` so segment/via/port endpoints that are meant to be the
    same electrical point actually share one node."""

    def __init__(self, tol: float = 0.02):
        self._tol = tol
        self._coords: list[tuple] = []   # [(x, y, z), ...] parallel to _names
        self._names: list[str] = []
        self._counter = 0

    def get_or_create(self, x: float, y: float, z: float) -> str:
        existing = self.find(x, y, z)
        if existing:
            return existing
        self._counter += 1
        name = f"N{self._counter}"
        self._coords.append((x, y, z))
        self._names.append(name)
        return name

    def find(self, x: float, y: float, z: float, tol: Optional[float] = None) -> Optional[str]:
        best, best_d = None, self._tol if tol is None else tol
        for (nx, ny, nz), name in zip(self._coords, self._names):
            if abs(nz - z) > 1e-6:
                continue
            d = math.hypot(nx - x, ny - y)
            if d < best_d:
                best, best_d = name, d
        return best

    def all_coords(self):
        return list(zip(self._names, self._coords))


def _copper_layers(model: BoardModel):
    coppers = [l for l in model.stackup if l.kind == "copper"]
    if not coppers:
        raise DeckBuildError("No stackup defined -- set it via Edit > Board Stackup first.")
    if model.stackup_mismatch():
        raise DeckBuildError(model.stackup_mismatch())
    for l in coppers:
        if l.z0 is None or l.z1 is None:
            raise DeckBuildError("Stackup z-coordinates not resolved -- call resolve_stackup_z().")
    return coppers


def _layer_z_and_thickness(model: BoardModel, layer_key: str, coppers) -> tuple[float, float]:
    """Map a canonical layer key ('top_copper', 'bottom_copper',
    'inner1_copper', ...) to that copper's (mid-plane z, thickness)."""
    if layer_key.startswith("top"):
        layer = coppers[0]
    elif layer_key.startswith("bottom"):
        layer = coppers[-1]
    else:
        digits = "".join(ch for ch in layer_key if ch.isdigit())
        idx = int(digits) if digits else 1
        idx = min(idx, len(coppers) - 1)
        layer = coppers[idx]
    return (layer.z0 + layer.z1) / 2.0, layer.thickness_mm


def _copper_gap_mm(coppers, z_mid: float, thickness: float) -> Optional[float]:
    """Distance from a copper layer's surface to the nearest other copper layer's surface."""
    best = None
    for l in coppers:
        zc = (l.z0 + l.z1) / 2.0
        if abs(zc - z_mid) < 1e-6:
            continue
        gap = abs(zc - z_mid) - (l.thickness_mm + thickness) / 2.0
        if gap > 0 and (best is None or gap < best):
            best = gap
    return best


# --------------------------------------------------------------------------- analysis

@dataclass
class _Zone:
    feat: object
    pname: str
    z_mid: float
    thickness: float
    x0: float
    x1: float
    y0: float
    y1: float
    poly: object = None                                        # shapely geometry of the true pour
    contacts_poly: list = field(default_factory=list)          # [(_Attach, footprint | None)] on the pour
    contacts_bbox: list = field(default_factory=list)          # same, by bounding box (old behaviour)


@dataclass
class _Attach:
    x: float
    y: float
    net: str
    via_drill: Optional[float] = None
    port_names: list = field(default_factory=list)


@dataclass
class _Plan:
    coppers: list
    edge_ports: list
    nets: set
    warnings: list                                   # list[DeckWarning]
    zones: list
    attach: list
    trace_dims: list                                 # [(width, thickness)] of included traces
    pads: dict = field(default_factory=dict)         # (layer, net) -> [shapely pad footprints]


def _analyse(model: BoardModel) -> _Plan:
    """Everything about the board the deck and the settings suggestion both need."""
    warnings: list[DeckWarning] = []
    coppers = _copper_layers(model)

    edge_ports = [p for p in model.ports if p.kind == "edge"]
    if not edge_ports:
        raise DeckBuildError(
            "No edge ports defined. In the app, switch to 'Define edge port', "
            "click the two terminals of each conductor loop you want R/L for, "
            "and name each one."
        )

    nets: set[str] = set()
    for port in edge_ports:
        for (x, y) in port.points:
            net = model.net_at_point(x, y)
            if net is None:
                warnings.append(DeckWarning(
                    f"Port '{port.name}': point ({x:.4f}, {y:.4f}) mm didn't match any "
                    f"net within tolerance -- that terminal will be missing from the deck."))
            else:
                nets.add(net)

    if not nets:
        raise DeckBuildError("None of the defined ports resolved to a net on this board.")

    trace_dims = []
    for feat in model.features:
        if feat.net_name in nets and not feat.is_zone and feat.kind == "line":
            _z, thickness = _layer_z_and_thickness(model, feat.layer, coppers)
            trace_dims.append((feat.geom[4], thickness))

    # Candidate attachment points come from raw via positions and raw user
    # clicks, so two of them can legitimately be a fraction of a mm apart while
    # meaning the same physical terminal (e.g. a via and an edge-port click on
    # that same via). Cluster anything within the port-click tolerance into one
    # point per net: near-coincident-but-distinct points are a classic cause of
    # a near-singular mesh (the universal NaN result this project hit).
    raw: list[_Attach] = []
    for via in model.vias:
        if via.net_name in nets:
            raw.append(_Attach(via.x, via.y, via.net_name, via_drill=via.drill_dia))
    for port in edge_ports:
        for (x, y) in port.points:
            net = model.net_at_point(x, y)
            if net in nets:
                sx, sy = model.pad_center_at_point(x, y) or (x, y)
                raw.append(_Attach(sx, sy, net, port_names=[port.name]))
    attach: list[_Attach] = []
    for a in raw:
        for e in attach:
            if e.net == a.net and math.hypot(e.x - a.x, e.y - a.y) < PORT_SNAP_TOL_MM:
                e.port_names += a.port_names
                if e.via_drill is None:
                    e.via_drill = a.via_drill
                break
        else:
            attach.append(a)

    zones: list[_Zone] = []
    for feat in model.features:
        if feat.net_name not in nets or not feat.is_zone or feat.kind != "arcpoly":
            continue
        z_mid, thickness = _layer_z_and_thickness(model, feat.layer, coppers)
        (outline,) = feat.geom
        xs = [p[0] for p in outline]
        ys = [p[1] for p in outline]
        z = _Zone(feat, f"GPlane{len(zones) + 1}", z_mid, thickness, min(xs), max(xs), min(ys), max(ys))
        z.poly = _zone_polygon(outline)
        for a in attach:
            if a.net != feat.net_name:
                continue
            fp = _footprint(model, a, feat.layer)
            if z.x0 - 1e-6 <= a.x <= z.x1 + 1e-6 and z.y0 - 1e-6 <= a.y <= z.y1 + 1e-6:
                z.contacts_bbox.append((a, fp))
            probe = fp if fp is not None and not fp.is_empty else Point(a.x, a.y)
            if not z.poly.is_empty and z.poly.distance(probe) <= PORT_SNAP_TOL_MM:
                z.contacts_poly.append((a, fp))
        zones.append(z)
    return _Plan(coppers, edge_ports, nets, warnings, zones, attach, trace_dims,
                 pads=_pad_footprints(model, nets))


def pad_at_point(model: BoardModel, x: float, y: float, prefer_layer: Optional[str] = None):
    """The pad CONTAINING (x, y): ((origin x, origin y), layer, net), or None. A click anywhere on a large
    pad means that pad (pad_center_at_point only knows pads whose centre is within 0.6 mm). Pads on
    `prefer_layer` (the front layer) win; among several, the smallest (the most specific) one."""
    from shapely.geometry import Point as _P
    pt = _P(x, y)
    best = None
    for f in model.features:
        if f.is_zone or f.kind == "line":
            continue
        got = _feature_shape(f)
        if got is None:
            continue
        sh, origin = got
        if not sh.buffer(1e-6).contains(pt):
            continue
        key = (f.layer != prefer_layer, sh.area)
        if best is None or key < best[0]:
            best = (key, origin, f.layer, f.net_name)
    return None if best is None else (best[1], best[2], best[3])


def _feature_shape(f):
    """(shapely shape, (origin x, origin y)) of a pad primitive, or None. The origin is the
    flash's own centre (origin_xy) when set: a rounded-rect pad is ~9 primitives sharing one."""
    from shapely import affinity
    if f.kind == "circle":
        cx, cy, r = f.geom
        sh = Point(cx, cy).buffer(r, 16)
    elif f.kind == "rect":
        cx, cy, w, h, rot = f.geom
        sh = affinity.rotate(_box(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2), rot, origin=(cx, cy))
    elif f.kind == "arcpoly":
        (outline,) = f.geom
        if len(outline) < 3:
            return None
        cx = sum(p[0] for p in outline) / len(outline)
        cy = sum(p[1] for p in outline) / len(outline)
        sh = Polygon(outline).buffer(0)
    else:
        return None
    if sh.is_empty:
        return None
    return sh, (f.origin_xy or (cx, cy))


def _pad_footprints(model: BoardModel, nets) -> dict:
    """Every pad of the included nets as ONE footprint per flash: {(layer, net): [shape, ...]}."""
    from shapely.ops import unary_union
    groups: dict = {}
    for f in model.features:
        if f.is_zone or f.net_name not in nets or f.kind == "line":
            continue
        got = _feature_shape(f)
        if got is None:
            continue
        sh, (ox, oy) = got
        groups.setdefault((f.layer, f.net_name, round(ox, 2), round(oy, 2)), []).append(sh)
    out: dict = {}
    for (layer, net, _ox, _oy), shapes in groups.items():
        out.setdefault((layer, net), []).append(unary_union(shapes))
    return out


def _trim_segment(x1, y1, x2, y2, w, shapes):
    """Fractions (ta, tb) of the segment left after removing the parts inside the pads at its
    ends (the trace running over a pad is really pad copper), or None if nothing is trimmed.
    Never trims below TRIM_MIN_LEFT_MM / half the trace width."""
    from shapely.geometry import LineString
    line = LineString([(x1, y1), (x2, y2)])
    length = line.length
    if length < 1e-9 or not shapes:
        return None
    eps = 0.02 / length
    ta, tb = 0.0, 1.0
    for sh in shapes:
        inter = line.intersection(sh)
        if inter.is_empty:
            continue
        for g in getattr(inter, "geoms", [inter]):
            if g.geom_type != "LineString" or len(g.coords) < 2:
                continue
            t0 = line.project(Point(g.coords[0])) / length
            t1 = line.project(Point(g.coords[-1])) / length
            lo, hi = min(t0, t1), max(t0, t1)
            if lo <= eps:
                ta = max(ta, hi)
            elif hi >= 1.0 - eps:
                tb = min(tb, lo)
    if ta <= eps and tb >= 1.0 - eps:
        return None
    if (tb - ta) * length < max(TRIM_MIN_LEFT_MM, 0.5 * w):
        return None
    return (ta if ta > eps else 0.0), (tb if tb < 1.0 - eps else 1.0)


def _zone_polygon(outline):
    """The pour's real shape. A Gerber pour is often one self-touching 'keyhole' ring (a polygon
    with a hole flattened into a single path); shapely's buffer(0) repair returns proper exterior
    and interior rings (same repair the Elmer mesher uses)."""
    pts = list(outline[:-1] if len(outline) > 1 and outline[0] == outline[-1] else outline)
    if len(pts) < 3:
        return Polygon()
    poly = Polygon(pts)
    if not poly.is_valid:
        poly = poly.buffer(0)
    return poly


def _footprint(model: BoardModel, a: _Attach, layer: str):
    """Copper footprint (shapely geometry) of the pad at an attachment point on
    `layer`: the union of every pad primitive of that net whose electrical origin is
    that point (a rounded-rect pad is ~9 primitives sharing one origin). A via with
    no pad on that layer falls back to its drill circle; None if nothing pad-like."""
    from shapely.ops import unary_union

    shapes = []
    for f in model.features:
        if f.is_zone or f.layer != layer or f.net_name != a.net or f.kind == "line":
            continue
        got = _feature_shape(f)
        if got is None:
            continue
        sh, (ox, oy) = got
        if math.hypot(ox - a.x, oy - a.y) <= FOOTPRINT_MATCH_TOL_MM:
            shapes.append(sh)
    if shapes:
        return unary_union(shapes)
    if a.via_drill:
        return Point(a.x, a.y).buffer(a.via_drill / 2.0, 16)
    return None


class _Lattice:
    """Node grid of a G plane, CELL-CENTRED: node (i, j) sits at the centre of its own dx x dy cell,
    the cells tile the zone's bounding box exactly, and the FastHenry plane is defined by the first
    and last node (seg = n - 1). (FastHenry's segments overhang a plane's defining corners by half
    a cell, so putting the corners on the bounding box would enlarge every plane by one cell.)
    Reference points sit exactly on nodes, never between them (ties are broken arbitrarily by
    FastHenry and merged neighbouring patch nodes)."""

    def __init__(self, z: _Zone, cell_mm: float):
        self.x_lo, self.y_lo = round(z.x0, 4), round(z.y0, 4)
        w = round(z.x1, 4) - self.x_lo
        h = round(z.y1, 4) - self.y_lo
        self.nx = max(PLANE_SEG_MIN + 1, int(round(w / cell_mm)))
        self.ny = max(PLANE_SEG_MIN + 1, int(round(h / cell_mm)))
        self.dx = w / self.nx
        self.dy = h / self.ny
        self.seg1, self.seg2 = self.nx - 1, self.ny - 1

    def node(self, i: int, j: int) -> tuple[float, float]:
        return self.x_lo + (i + 0.5) * self.dx, self.y_lo + (j + 0.5) * self.dy

    def keep_mask(self, geom):
        """Boolean nx x ny array: True where at least 5 of 9 sample points of the node's own cell
        lie inside `geom` (a node stands for its cell, so the mesh follows the copper outline)."""
        import shapely
        xs = self.x_lo + (np.arange(self.nx) + 0.5) * self.dx
        ys = self.y_lo + (np.arange(self.ny) + 0.5) * self.dy
        count = np.zeros((self.nx, self.ny), dtype=int)
        for ox in (-1 / 3, 0.0, 1 / 3):
            for oy in (-1 / 3, 0.0, 1 / 3):
                gx, gy = np.meshgrid(xs + ox * self.dx, ys + oy * self.dy, indexing="ij")
                count += shapely.contains_xy(geom, gx.ravel(), gy.ravel()).reshape(self.nx, self.ny)
        return count >= 5

    def patch(self, x: float, y: float, footprint, patches: bool) -> set:
        """Nodes (i, j) forming the contact at (x, y): the nearest node plus, when `patches`,
        every node whose own cell is at least half covered by the pad footprint."""
        ci = min(max(int(round((x - self.x_lo) / self.dx - 0.5)), 0), self.nx - 1)
        cj = min(max(int(round((y - self.y_lo) / self.dy - 0.5)), 0), self.ny - 1)
        out = {(ci, cj)}
        if not patches or footprint is None or footprint.is_empty:
            return out
        minx, miny, maxx, maxy = footprint.bounds
        i_lo = max(0, int(math.floor((minx - self.x_lo) / self.dx)))
        i_hi = min(self.nx - 1, int(math.ceil((maxx - self.x_lo) / self.dx)))
        j_lo = max(0, int(math.floor((miny - self.y_lo) / self.dy)))
        j_hi = min(self.ny - 1, int(math.ceil((maxy - self.y_lo) / self.dy)))
        full = self.dx * self.dy
        for i in range(i_lo, i_hi + 1):
            for j in range(j_lo, j_hi + 1):
                vx, vy = self.node(i, j)
                cell = _box(vx - self.dx / 2, vy - self.dy / 2, vx + self.dx / 2, vy + self.dy / 2)
                if footprint.intersection(cell).area >= 0.5 * full * (1 - 1e-9):
                    out.add((i, j))
        return out


@dataclass
class _PlaneMesh:
    lat: _Lattice
    keep: object                                     # bool array nx x ny: nodes that exist
    contacts: list                                   # [(_Attach, footprint, set of (i, j))]
    holes: list                                      # [(i0, i1, j0, j1)] rectangles of removed nodes
    notes: list                                      # str, shown as warnings
    n_nodes: int = 0


def _zone_contacts(z: _Zone, polygon: bool):
    return z.contacts_poly if polygon else z.contacts_bbox


def _rect_holes(removed) -> list:
    """Cover a boolean node mask with rectangles: runs along i per row, merged across rows."""
    nx, ny = removed.shape
    active = {}                                      # (i0, i1) -> first row of the open rectangle
    out = []
    for j in range(ny + 1):
        runs = set()
        if j < ny:
            col = removed[:, j]
            i = 0
            while i < nx:
                if col[i]:
                    k = i
                    while k + 1 < nx and col[k + 1]:
                        k += 1
                    runs.add((i, k))
                    i = k + 1
                else:
                    i += 1
        for key in list(active):
            if key not in runs:
                out.append((key[0], key[1], active.pop(key), j - 1))
        for key in runs:
            active.setdefault(key, j)
    return out


def _bridge(keep, comp_labels, island_label, main_label):
    """Shortest 4-connected path of nodes from an island to the main component, through nodes that
    are not kept. Returns the list of path nodes (excluding both components) or None."""
    from collections import deque
    nx, ny = keep.shape
    src = list(zip(*np.nonzero(comp_labels == island_label)))
    parent = {p: None for p in src}
    dq = deque(src)
    while dq:
        p = dq.popleft()
        for q in ((p[0] + 1, p[1]), (p[0] - 1, p[1]), (p[0], p[1] + 1), (p[0], p[1] - 1)):
            if not (0 <= q[0] < nx and 0 <= q[1] < ny) or q in parent:
                continue
            parent[q] = p
            if comp_labels[q] == main_label:
                path, cur = [], p
                while cur is not None and comp_labels[cur] != island_label:
                    path.append(cur)
                    cur = parent[cur]
                return path
            dq.append(q)
    return None


def _build_plane_mesh(z: _Zone, cell_mm: float, s: FastHenrySettings) -> _PlaneMesh:
    from scipy import ndimage
    lat = _Lattice(z, cell_mm)
    polygon = s.polygon_planes and z.poly is not None and not z.poly.is_empty
    geom = z.poly if polygon else _box(z.x0, z.y0, z.x1, z.y1)
    keep = lat.keep_mask(geom)
    notes: list[str] = []
    contacts = []
    for (a, fp) in _zone_contacts(z, polygon):
        nodes = lat.patch(a.x, a.y, fp if s.contact_patches else None, s.contact_patches)
        contacts.append((a, fp, nodes))
        for n in nodes:
            keep[n] = True                           # a contact's nodes must exist

    if polygon and contacts:
        labels, n_lab = ndimage.label(keep)          # 4-connectivity = FastHenry's segments
        per_comp = {}
        for ci, (_a, _fp, nodes) in enumerate(contacts):
            for lab in {int(labels[n]) for n in nodes}:
                per_comp.setdefault(lab, set()).add(ci)
        sizes = {lab: int((labels == lab).sum()) for lab in per_comp}
        main = max(per_comp, key=lambda lab: (len(per_comp[lab]), sizes[lab]))
        bridged, unbridged = 0, []
        for lab in sorted(per_comp, key=lambda lab: sizes[lab]):
            if lab == main:
                continue
            path = _bridge(keep, labels, lab, main) if sizes[lab] <= BRIDGE_MAX_NODES else None
            if path is not None:
                for p in path:
                    keep[p] = True
                bridged += 1
            else:
                unbridged.append(lab)
        if bridged:
            notes.append(f"{z.pname}: {bridged} small copper island(s) around contacts (thermal-relief "
                         f"pads or thin necks, narrower than the cell) were joined to the pour by a one-node "
                         f"bridge -- the real connection is a few narrow spokes, so treat these contacts as "
                         f"approximate or use a finer cell.")
        labels, n_lab = ndimage.label(keep)
        used = {int(labels[n]) for (_a, _fp, nodes) in contacts for n in nodes}
        dropped = 0
        for lab in range(1, n_lab + 1):
            if lab not in used:
                dropped += int((labels == lab).sum())
                keep[labels == lab] = False
        if dropped:
            notes.append(f"{z.pname}: {dropped} plane node(s) in copper regions with no via/port contact "
                         f"were left out (they would be electrically floating).")
        if len(used) > 1:
            notes.append(f"{z.pname}: the pour meshes as {len(used)} separate regions that carry contacts "
                         f"(a neck narrower than the {cell_mm:g} mm cell, or genuinely separate copper). They "
                         f"connect only through traces/vias/ports. A finer cell may merge them.")

    removed = ~keep
    holes = _rect_holes(removed)
    if len(holes) > HOLES_WARN:
        notes.append(f"{z.pname}: the outline needs {len(holes)} hole rectangles; the deck gets large "
                     f"and slow to read -- a coarser cell or a simpler outline helps.")
    mesh = _PlaneMesh(lat, keep, contacts, holes, notes, int(keep.sum()))
    if mesh.n_nodes == 0:
        raise DeckBuildError(f"{z.pname}: no plane node falls inside the pour outline at a {cell_mm:g} mm cell.")
    return mesh


def _zone_node_estimate(z: _Zone, cell_mm: float, polygon: bool) -> int:
    """Cheap node count for the cell-size suggestion (no mask)."""
    lat = _Lattice(z, cell_mm)
    frac = 1.0
    if polygon and z.poly is not None and not z.poly.is_empty:
        frac = min(1.0, z.poly.area / max((z.x1 - z.x0) * (z.y1 - z.y0), 1e-12))
    return int(lat.nx * lat.ny * frac)


# --------------------------------------------------------------------------- suggestion / review

def suggest_settings(model: BoardModel, fmin: float = DEFAULT_FMIN, fmax: float = DEFAULT_FMAX,
                     ndec: float = DEFAULT_NDEC) -> FastHenrySettings:
    """Recommended settings for this board and frequency range (the values the user
    starts from; every one can be overridden)."""
    plan = _analyse(model)
    s = FastHenrySettings(fmin=fmin, fmax=fmax, ndec=ndec)
    delta = skin_depth_mm(fmax)

    if plan.trace_dims:
        s.seg_nhinc = suggest_filaments(max(h for _w, h in plan.trace_dims), delta, s.seg_rh, SEG_NHINC_MAX)
        s.seg_nwinc = suggest_filaments(max(w for w, _h in plan.trace_dims), delta, s.seg_rw, SEG_NWINC_MAX)
    s.via_nhinc = suggest_filaments(s.via_plating_um / 1000.0, delta, s.seg_rh, VIA_NHINC_MAX)
    if plan.zones:
        s.plane_nhinc = suggest_filaments(max(z.thickness for z in plan.zones), delta, s.plane_rh,
                                          PLANE_NHINC_MAX)
        # cell: at least CONTACT_NODES_ACROSS nodes across the smallest port pad on a plane ...
        widths = []
        for z in plan.zones:
            for (a, fp) in _zone_contacts(z, s.polygon_planes):
                if a.port_names and fp is not None and not fp.is_empty:
                    b = fp.bounds
                    widths.append(min(b[2] - b[0], b[3] - b[1]))
        cell = PLANE_CELL_DEFAULT_MM
        if widths:
            cell = min(max(min(widths) / CONTACT_NODES_ACROSS, PLANE_CELL_MIN_MM), PLANE_CELL_MAX_MM)
        # ... and about the distance to the nearest copper layer, the scale of the return current
        gaps = [g for g in (_copper_gap_mm(plan.coppers, z.z_mid, z.thickness) for z in plan.zones) if g]
        if gaps:
            cell = min(cell, max(min(gaps), PLANE_CELL_MIN_MM))
        # ... but no finer than the measured compute budget allows
        def units(c):
            return sum(_zone_node_estimate(z, c, s.polygon_planes) for z in plan.zones) * s.plane_nhinc
        while units(cell) > PLANE_BUDGET_UNITS and cell < PLANE_CELL_MAX_MM:
            cell *= 1.05
        s.plane_cell_mm = round(cell, 3)
    return s


def review_settings(model: BoardModel, s: FastHenrySettings) -> DeckEstimate:
    """Size and quality report for a settings choice (shown live in the dialog and
    attached to the generated deck as warnings)."""
    plan = _analyse(model)
    return _review(model, plan, s)


def _review(model: BoardModel, plan: _Plan, s: FastHenrySettings) -> DeckEstimate:
    delta = skin_depth_mm(s.fmax)
    est = DeckEstimate(delta_mm=delta, n_freq_points=s.n_freq_points)
    w = est.warnings

    if s.fmax <= s.fmin:
        w.append("fmax must be larger than fmin.")
    if est.n_freq_points > 25:
        w.append(f"{est.n_freq_points} frequency points: the solve time is proportional to this "
                 f"(a coarse 1-2 points per decade is enough for the SPICE fit).")

    # --- traces
    if plan.trace_dims:
        wmax = max(t[0] for t in plan.trace_dims)
        hmax = max(t[1] for t in plan.trace_dims)
        est.seg_smallest_h_um = 1000 * smallest_filament_mm(hmax, s.seg_nhinc, s.seg_rh)
        est.seg_smallest_w_um = 1000 * smallest_filament_mm(wmax, s.seg_nwinc, s.seg_rw)
        limit = min(freq_for_skin_depth_hz(est.seg_smallest_h_um / 1000 / SKIN_TARGET_FRAC),
                    freq_for_skin_depth_hz(est.seg_smallest_w_um / 1000 / SKIN_TARGET_FRAC))
        if limit < RESOLVED_FRACTION * s.fmax:
            w.append(f"Traces: the filament layout (nhinc={s.seg_nhinc}, nwinc={s.seg_nwinc}; smallest "
                     f"{est.seg_smallest_h_um:.1f} um thick, {est.seg_smallest_w_um:.1f} um wide for the "
                     f"widest {wmax:.2f} mm trace) resolves the skin depth only up to ~{limit / 1e6:.3g} MHz; "
                     f"trace R above that is underestimated (skin depth at fmax = {delta * 1000:.1f} um).")

    est.width_expanded = s.expands_width(bool(plan.zones))
    if s.model_vias and s.via_plating_um > 0:
        z_mids = [(l.z0 + l.z1) / 2.0 for l in plan.coppers]
        span = max(z_mids) - min(z_mids) if z_mids else 0.0
        vs = [v for v in model.vias if v.net_name in plan.nets and v.is_plated and v.drill_dia > 0]
        est.vias_modelled = len(vs)
        if vs and span > 0:
            d = sum(v.drill_dia for v in vs) / len(vs)
            r_dc, l_h = via_barrel_estimate(span, d, s.via_plating_um / 1000.0)
            est.via_typ_r_mohm, est.via_typ_l_nh = r_dc * 1e3, l_h * 1e9
    if s.trim_at_pads:
        for feat in model.features:
            if feat.net_name in plan.nets and not feat.is_zone and feat.kind == "line":
                x1, y1, x2, y2, wd = feat.geom
                tr = _trim_segment(x1, y1, x2, y2, wd, plan.pads.get((feat.layer, feat.net_name), []))
                if tr is not None:
                    est.trimmed_ends += (tr[0] > 0.0) + (tr[1] < 1.0)
                    est.trimmed_mm += (1.0 - (tr[1] - tr[0])) * math.hypot(x2 - x1, y2 - y1)

    # --- planes
    if plan.zones:
        thick = max(z.thickness for z in plan.zones)
        est.plane_smallest_um = 1000 * smallest_filament_mm(thick, s.plane_nhinc, s.plane_rh)
        limit = freq_for_skin_depth_hz(est.plane_smallest_um / 1000 / SKIN_TARGET_FRAC)
        if limit < RESOLVED_FRACTION * s.fmax:
            w.append(f"Planes: plane nhinc={s.plane_nhinc} (smallest filament {est.plane_smallest_um:.1f} um) "
                     f"resolves the skin depth only up to ~{limit / 1e6:.3g} MHz; plane R above that is "
                     f"underestimated (skin depth at fmax = {delta * 1000:.1f} um, plane {thick * 1000:.0f} um "
                     f"thick; measured 30 mm plane at 100 MHz: R = 1.14/3.24/4.97/5.54/5.61 mOhm for "
                     f"nhinc 1/2/3/5/7).")
        gaps = [(g, z) for z in plan.zones for g in [_copper_gap_mm(plan.coppers, z.z_mid, z.thickness)] if g]
        if gaps:
            g, gz = min(gaps, key=lambda gz_: gz_[0])
            if s.plane_cell_mm > CELL_TO_GAP_WARN * g:
                w.append(f"Plane cell {s.plane_cell_mm:g} mm is more than {CELL_TO_GAP_WARN:g}x the {g:.2f} mm distance "
                         f"from {gz.pname} to the nearest copper layer, so the return current under a trace is not "
                         f"resolved: L can be a few % high and R above a few MHz far too low (measured on a 0.2 mm "
                         f"gap board: R of a plane-dominated port at 100 MHz 4.3 mOhm at a 0.5 mm cell vs 7.2 at "
                         f"0.175 mm). Use a cell of about {g:.2f} mm or finer if the size allows.")
        meshes = {}
        for z in plan.zones:
            mesh = meshes[z.pname] = _build_plane_mesh(z, s.plane_cell_mm, s)
            est.plane_cells.append((f"{z.pname} ({z.feat.layer}, net {z.feat.net_name})",
                                    mesh.lat.nx, mesh.lat.ny, mesh.n_nodes))
            est.total_plane_cells += mesh.n_nodes
            w.extend(mesh.notes)
        est.plane_units = est.total_plane_cells * s.plane_nhinc
        if est.plane_units > PLANE_BUDGET_UNITS:
            w.append(f"{est.total_plane_cells} plane cells x plane nhinc {s.plane_nhinc} = {est.plane_units} "
                     f"exceeds the {PLANE_BUDGET_UNITS} that solved in ~8 minutes in the scaling tests "
                     f"(time grows roughly with the square of the cell count, memory ~23 KB per cell at "
                     f"nhinc 1). Expect a long run; a coarser cell or lower nhinc shortens it.")
        # contact resolution of the ports (vias are many and parallel; the port pads decide)
        seen = set()
        for z in plan.zones:
            for (a, fp) in _zone_contacts(z, s.polygon_planes):
                if not a.port_names or fp is None or fp.is_empty:
                    continue
                b = fp.bounds
                across = int(round(min(b[2] - b[0], b[3] - b[1]) / max(s.plane_cell_mm, 1e-9)))
                pct = _CONTACT_ERROR_PCT.get(max(across, 1))
                key = (tuple(a.port_names), z.pname)
                if pct and key not in seen:
                    seen.add(key)
                    w.append(f"Port {'/'.join(dict.fromkeys(a.port_names))}: its {min(b[2] - b[0], b[3] - b[1]):.2f} mm "
                             f"pad on {z.pname} is only ~{max(across, 1)} plane node(s) across at a "
                             f"{s.plane_cell_mm:g} mm cell -- R and L can come out ~{pct}% low (measured on a "
                             f"test plane; 3 or more nodes across: ~3%). Use a cell of <= "
                             f"{min(b[2] - b[0], b[3] - b[1]) / CONTACT_NODES_ACROSS:.2f} mm if the plane size allows.")
        if not s.contact_patches:
            w.append("Contact patches are off: every via/port contact is a single plane node, so R and L "
                     "depend on the cell size (a point contact's spreading resistance does not converge).")
    return est


# --------------------------------------------------------------------------- deck

def generate_fasthenry_deck(
    model: BoardModel,
    settings: Optional[FastHenrySettings] = None,
) -> tuple[str, list[DeckWarning]]:
    """Build the .inp text. Returns (deck_text, warnings) -- warnings are
    non-fatal notes (e.g. a zone approximated as a bounding box) the caller
    should surface to the user, not raise on. `settings=None` uses the
    recommended values for this board."""
    plan = _analyse(model)
    if settings is None:
        settings = suggest_settings(model)
    s = settings
    warnings = list(plan.warnings)
    coppers, edge_ports, nets = plan.coppers, plan.edge_ports, plan.nets
    warnings += [DeckWarning(m) for m in _review(model, plan, s).warnings]

    reg = _NodeRegistry()
    seg_lines: list[str] = []
    plane_blocks: list[str] = []
    equiv_lines: list[str] = []
    extra_node_lines: list[str] = []
    expand = s.expands_width(bool(plan.zones))
    seg_i = 0

    for feat in model.features:
        if feat.net_name not in nets or feat.is_zone:
            continue
        if feat.kind != "line":
            continue
        z_mid, thickness = _layer_z_and_thickness(model, feat.layer, coppers)
        x1, y1, x2, y2, w = feat.geom
        n1 = reg.get_or_create(x1, y1, z_mid)
        n2 = reg.get_or_create(x2, y2, z_mid)
        seg_i += 1
        # A trace that runs over its pad up to the pad centre: the part inside the pad is pad
        # copper, not trace. Start the trace at the pad edge and tie that node to the pad-centre
        # node (the pad is one equipotential node, as a contact patch is on a plane). Validated
        # against the Elmer DC extractor (whole-pad terminals): without it a 2.1 mm trace between two
        # pads was 64% too resistive.
        if s.trim_at_pads:
            tr = _trim_segment(x1, y1, x2, y2, w, plan.pads.get((feat.layer, feat.net_name), []))
            if tr is not None:
                ta, tb = tr
                ex1, ey1 = x1 + ta * (x2 - x1), y1 + ta * (y2 - y1)
                ex2, ey2 = x1 + tb * (x2 - x1), y1 + tb * (y2 - y1)
                e1, e2 = n1, n2
                if ta > 0.0:
                    e1 = f"NT{seg_i}a"
                    extra_node_lines.append(f"{e1} x={ex1:.5f} y={ey1:.5f} z={z_mid:.5f}")
                    equiv_lines.append(f".equiv {n1} {e1}")
                if tb < 1.0:
                    e2 = f"NT{seg_i}b"
                    extra_node_lines.append(f"{e2} x={ex2:.5f} y={ey2:.5f} z={z_mid:.5f}")
                    equiv_lines.append(f".equiv {n2} {e2}")
                n1, n2, x1, y1, x2, y2 = e1, e2, ex1, ey1, ex2, ey2
        length = math.hypot(x2 - x1, y2 - y1)
        if expand and length > 1e-9:
            # width filaments as parallel nwinc=1 segments (same sizes/positions FastHenry
            # itself would use for nwinc/rw), their end nodes tied to the trace's nodes
            ux, uy = -(y2 - y1) / length, (x2 - x1) / length     # in-plane normal = width direction
            pos = -w / 2.0
            for k, wk in enumerate(filament_sizes(w, s.seg_nwinc, s.seg_rw), 1):
                c = pos + wk / 2.0
                pos += wk
                a, b = f"NW{seg_i}_{k}a", f"NW{seg_i}_{k}b"
                extra_node_lines.append(f"{a} x={x1 + c * ux:.5f} y={y1 + c * uy:.5f} z={z_mid:.5f}")
                extra_node_lines.append(f"{b} x={x2 + c * ux:.5f} y={y2 + c * uy:.5f} z={z_mid:.5f}")
                seg_lines.append(f"E{seg_i}_{k} {a} {b} w={wk:.5f} h={thickness:.4f} "
                                 f"nhinc={s.seg_nhinc} nwinc=1 rh={s.seg_rh:g} rw={s.seg_rw:g}")
                equiv_lines.append(f".equiv {n1} {a}")
                equiv_lines.append(f".equiv {n2} {b}")
        else:
            seg_lines.append(f"E{seg_i} {n1} {n2} w={w:.4f} h={thickness:.4f}")

    # Bare pad shapes (circle/rect/arcpoly, non-zone) get a node at their
    # own center too, even when nothing else in the model touches that exact
    # point -- a connector pin or component pad is a legitimate port
    # terminal on its own (the physical part beyond it, not PCB copper,
    # closes the loop), so a port clicked there must not come up empty just
    # because no trace or plane happens to reach it.
    #
    # Critically, use origin_xy (the source Flash's own center) when set,
    # not the primitive's own center: a rounded-rect pad's aperture macro
    # decomposes into ~9 circle/rect/arcpoly primitives (one core shape,
    # four corner circles, four edge rectangles), and every one of them is
    # the same electrical pad. Registering each fragment at its own center
    # instead of their shared origin is exactly what produced multiple
    # isolated port-terminal nodes with no connection to anything else in
    # the model, each one enough on its own to make the whole system matrix
    # singular -- which is what a universal NaN result across every port
    # and every frequency actually looked like once traced back.
    for feat in model.features:
        if feat.net_name not in nets or feat.is_zone:
            continue
        if feat.kind == "circle":
            cx, cy, _r = feat.geom
        elif feat.kind == "rect":
            cx, cy, _w, _h, _rot = feat.geom
        elif feat.kind == "arcpoly":
            (outline,) = feat.geom
            cx = sum(p[0] for p in outline) / len(outline)
            cy = sum(p[1] for p in outline) / len(outline)
        else:
            continue
        cx, cy = feat.origin_xy or (cx, cy)
        z_mid, _thickness = _layer_z_and_thickness(model, feat.layer, coppers)
        reg.get_or_create(cx, cy, z_mid)

    # zone/pour planes: one G plane per zone feature, meshed to the pour's real outline (nodes
    # outside it, or inside a cut-out, are removed with `hole rect`), with each via/port contact
    # exposed as a patch of pseudo-nodes ON the plane's node lattice.
    for z in plan.zones:
        feat = z.feat
        mesh = _build_plane_mesh(z, s.plane_cell_mm, s)
        lat = mesh.lat
        if not s.polygon_planes:
            warnings.append(DeckWarning(
                f"Zone on net '{feat.net_name}' ({feat.layer}) approximated as its "
                f"{z.x1 - z.x0:.2f} x {z.y1 - z.y0:.2f} mm bounding box -- verify this is "
                f"reasonable for its true (possibly non-rectangular) shape."))
        x_a, y_a = lat.node(0, 0)
        x_b, y_b = lat.node(lat.nx - 1, lat.ny - 1)
        lines = [
            f"{z.pname} x1={x_a:.4f} y1={y_a:.4f} z1={z.z_mid:.4f}",
            f"+         x2={x_b:.4f} y2={y_a:.4f} z2={z.z_mid:.4f}",
            f"+         x3={x_b:.4f} y3={y_b:.4f} z3={z.z_mid:.4f}",
            f"+         thick={z.thickness:.4f} seg1={lat.seg1} seg2={lat.seg2} "
            f"nhinc={s.plane_nhinc} rh={s.plane_rh:g}",
        ]
        node_name: dict[tuple, str] = {}         # one pseudo-node per lattice node
        for (a_pt, _fp, nodes) in mesh.contacts:
            # Snap generously to an existing node first (same reasoning as the
            # attach-point clustering) rather than the registry's default tight dedup
            # tolerance, which is sized for numerically-identical Gerber coordinates,
            # not user clicks.
            real_name = reg.find(a_pt.x, a_pt.y, z.z_mid, tol=PORT_SNAP_TOL_MM) or \
                reg.get_or_create(a_pt.x, a_pt.y, z.z_mid)
            for (i, j) in sorted(nodes):
                if (i, j) not in node_name:
                    # FastHenry requires every node name -- including a plane's
                    # internal pseudo-nodes -- to start with 'N'/'n' (confirmed by
                    # its "create_pn: Invalid node name ... First letter should be
                    # 'n'" error); GPlaneN_pM violated that.
                    name = f"N{z.pname}_p{len(node_name) + 1}"
                    node_name[(i, j)] = name
                    vx, vy = lat.node(i, j)
                    lines.append(f"+         {name} ({vx:.4f},{vy:.4f},{z.z_mid:.4f})")
                equiv_lines.append(f".equiv {real_name} {node_name[(i, j)]}")
        for (i0, i1, j0, j1) in mesh.holes:
            xa, ya = lat.node(i0, j0)
            xb, yb = lat.node(i1, j1)
            lines.append(f"+         hole rect ({xa:.4f},{ya:.4f},{z.z_mid:.4f},{xb:.4f},{yb:.4f},{z.z_mid:.4f})")
        if not mesh.contacts:
            warnings.append(DeckWarning(
                f"Zone plane {z.pname} (net '{feat.net_name}') has no via/port attachment "
                f"point on it -- it will be electrically floating in the deck."))
        plane_blocks.append("\n".join(lines))

    # vias: tie together the per-layer nodes at each via's (x, y) across
    # every copper layer it reaches (all of them for a through hole, its own
    # layer pair for a blind/buried one), so current can move between layers through it.
    # Only merges nodes that already exist from a segment/plane/port at that
    # point -- never fabricates a node on a layer nothing else touches there,
    # which would otherwise leave a spurious floating node in the deck.
    # Plated barrels: between consecutive layers on which the via has a node, a hollow square tube of
    # four walls (see via_barrel_walls) with its own R and L, its ends tied to the layer nodes. The
    # walls are z-directed segments; nwinc stays 1 (nwinc > 1 with plane nhinc > 1 crashes FastHenry 3.0).
    # With model_vias off (or an unplated hole) the layers are shorted with .equiv as before.
    for vi, via in enumerate(model.vias, 1):
        if via.net_name not in nets:
            continue
        layer_nodes = []
        first, last = via_span(via, len(coppers))           # a blind/buried hole: only the layers it joins
        for layer in coppers[first:last + 1]:
            z_mid = (layer.z0 + layer.z1) / 2.0
            name = reg.find(via.x, via.y, z_mid)
            if name is not None:
                layer_nodes.append((z_mid, name))
        if len(layer_nodes) < 2:
            continue
        if s.model_vias and via.is_plated and via.drill_dia > 0 and s.via_plating_um > 0:
            t_pl = s.via_plating_um / 1000.0
            layer_nodes.sort()
            for k, ((za, na), (zb, nb)) in enumerate(zip(layer_nodes, layer_nodes[1:]), 1):
                if na == nb or abs(zb - za) < 1e-6:
                    equiv_lines.append(f".equiv {na} {nb}")
                    continue
                for wi, (ox, oy, wlen, wx, wy) in enumerate(via_barrel_walls(via.drill_dia, t_pl), 1):
                    a, b = f"NB{vi}_{k}_{wi}a", f"NB{vi}_{k}_{wi}b"
                    extra_node_lines.append(f"{a} x={via.x + ox:.5f} y={via.y + oy:.5f} z={za:.5f}")
                    extra_node_lines.append(f"{b} x={via.x + ox:.5f} y={via.y + oy:.5f} z={zb:.5f}")
                    seg_lines.append(f"EB{vi}_{k}_{wi} {a} {b} w={wlen:.5f} h={t_pl:.5f} nhinc={s.via_nhinc} "
                                     f"nwinc=1 rh={s.seg_rh:g} wx={wx} wy={wy} wz=0")
                    equiv_lines.append(f".equiv {na} {a}")
                    equiv_lines.append(f".equiv {nb} {b}")
        else:
            base = layer_nodes[0][1]
            for _z, other in layer_nodes[1:]:
                if other != base:
                    equiv_lines.append(f".equiv {base} {other}")

    # .external pairs from edge ports. A user's click lands within a fraction
    # of a mm of the pad/trace/plane node it's meant to be, which is looser
    # than the tight tolerance used to dedupe numerically-coincident Gerber
    # coordinates -- so ports get their own, more forgiving snap radius. And
    # rather than guess which single layer a multi-layer net's terminal is
    # on (wrong whenever the net has copper on more than one layer, e.g. a
    # zone poured on both top and bottom), just try every copper layer's z
    # and take whichever one actually has a node there.
    external_lines = []
    for port in edge_ports:
        if len(port.points) != 2:
            warnings.append(DeckWarning(f"Port '{port.name}' does not have exactly 2 points, skipped."))
            continue
        node_names = []
        for (x, y) in port.points:
            # Snap to the pad/via's true center first (shape-aware -- a
            # click landing on the far side of a wide pad can be further
            # from center than PORT_SNAP_TOL_MM), falling back to the raw
            # click point for the coarser layer-scan tolerance search.
            snapped = model.pad_center_at_point(x, y)
            sx, sy = snapped if snapped is not None else (x, y)
            name = None
            for layer in coppers:
                z_mid = (layer.z0 + layer.z1) / 2.0
                name = reg.find(sx, sy, z_mid, tol=PORT_SNAP_TOL_MM)
                if name is not None:
                    break
            if name is None:
                z_mid = (coppers[0].z0 + coppers[0].z1) / 2.0
                name = reg.get_or_create(sx, sy, z_mid)
                warnings.append(DeckWarning(
                    f"Port '{port.name}' terminal ({x:.4f},{y:.4f}) isn't within "
                    f"{PORT_SNAP_TOL_MM}mm of any modeled segment/plane/via -- created as an "
                    f"isolated node, which FastHenry will likely reject or report as floating."))
            node_names.append(name)
        # No trailing "* comment" here: unlike every other line, .external
        # parses the token right after the two node names as an explicit
        # port name (confirmed in FastHenry's own addexternal()), so a
        # "* port: ..." comment was being read as the literal name "*" for
        # every port -- collides on the second one, since a name (even "*")
        # can't be reused. An empty/absent name is explicitly exempted from
        # that collision check, matching every .external line built by hand
        # elsewhere in this project, so leave it unnamed instead of risking
        # some other constraint on the name argument.
        external_lines.append(f"* port: {port.name}")
        external_lines.append(f".external {node_names[0]} {node_names[1]}")

    node_lines = [f"{name} x={x:.4f} y={y:.4f} z={z:.4f}" for name, (x, y, z) in reg.all_coords()]
    node_lines += extra_node_lines

    out = []
    out.append("* FastHenry input deck generated by PCBParasiticExtractor")
    out.append(f"* Nets included: {', '.join(sorted(nets))}")
    out.append(f"* Frequency {s.fmin:g} .. {s.fmax:g} Hz, {s.ndec:g}/decade; skin depth at fmax "
               f"{skin_depth_mm(s.fmax) * 1000:.2f} um")
    out.append(f"* Traces: nhinc={s.seg_nhinc} nwinc={s.seg_nwinc} rh={s.seg_rh:g} rw={s.seg_rw:g}")
    out.append(f"* Planes: nhinc={s.plane_nhinc} rh={s.plane_rh:g}, cell {s.plane_cell_mm:g} mm, "
               f"contact patches {'on' if s.contact_patches else 'off'}, "
               f"{'true pour outline (hole rect)' if s.polygon_planes else 'bounding box'}")
    if s.model_vias:
        out.append(f"* Vias: plated barrels, {s.via_plating_um:g} um plating, hollow square tube of four walls, "
                   f"nhinc={s.via_nhinc} (else ideal shorts)")
    if s.trim_at_pads:
        out.append("* Traces start at their pad's edge (pad = one equipotential node, tied by .equiv)")
    if expand:
        out.append(f"* Trace width filaments (nwinc={s.seg_nwinc}) written as parallel nwinc=1 segments "
                   f"(FastHenry 3.0 rejects nwinc > 1 together with plane nhinc > 1)")
    out.append("")
    out.append(".units mm")
    out.append("")
    out.append(f".default sigma={COPPER_SIGMA_S_PER_MM} nhinc={s.seg_nhinc} nwinc={s.seg_nwinc} "
               f"rh={s.seg_rh:g} rw={s.seg_rw:g}")
    out.append("")
    out.append("* Nodes")
    out.extend(node_lines)
    out.append("")
    out.append("* Segments")
    out.extend(seg_lines)
    out.append("")
    if plane_blocks:
        out.append("* Planes")
        for block in plane_blocks:
            out.append(block)
            out.append("")
    if equiv_lines:
        out.append("* Equivalences (vias, plane attachment points)")
        out.extend(equiv_lines)
        out.append("")
    out.append("* Ports")
    out.extend(external_lines)
    out.append("")
    out.append(f".freq fmin={s.fmin:g} fmax={s.fmax:g} ndec={s.ndec:g}")
    out.append("")
    out.append(".end")
    out.append("")

    return "\n".join(out), warnings
