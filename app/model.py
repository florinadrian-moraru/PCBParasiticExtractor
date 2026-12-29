"""Canonical, solver-agnostic board geometry model.

This is the single data structure that the Gerber/Excellon/IPC-356 importer
populates, that the GUI renders and lets the user pick nets/ports on, and
that later stages (FastHenry deck generator, Elmer/Gmsh deck generator) will
consume. Keeping one model here means geometry is only ever built once, no
matter how many downstream solvers read it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


def _point_to_segment_dist(px, py, x1, y1, x2, y2) -> float:
    import math
    dx, dy = x2 - x1, y2 - y1
    length_sq = dx * dx + dy * dy
    if length_sq == 0:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / length_sq))
    cx, cy = x1 + t * dx, y1 + t * dy
    return math.hypot(px - cx, py - cy)


@dataclass
class CopperFeature:
    """One drawable copper primitive (pad, trace segment, pour outline) on one layer."""
    layer: str                              # e.g. "F.Cu", "B.Cu", "In1.Cu"
    kind: str                                # "line" | "circle" | "rect" | "arcpoly"
    net_name: Optional[str] = None
    ref_des: Optional[str] = None
    # geometry payload, meaning depends on `kind` (all coordinates in mm, board frame):
    #   line:    (x1, y1, x2, y2, width)
    #   circle:  (x, y, r)
    #   rect:    (x, y, w, h, rotation_deg)
    #   arcpoly: (outline,)  where outline is a list of (x, y) points
    geom: tuple = field(default_factory=tuple)
    source_attrs: dict = field(default_factory=dict)
    uid: int = 0                             # assigned by importer, stable per-feature id
    is_zone: bool = False                    # True if this came from a Gerber Region
    # (filled zone/pour), as opposed to a Flash-derived pad shape -- zones
    # must always render beneath pads/vias on the same layer, or a pour that
    # wraps around a pad visually swallows it.
    origin_xy: Optional[tuple] = None        # For a feature decomposed from a
    # Flash's aperture macro (a rounded-rect pad becomes ~9 separate circle/
    # rect/arcpoly primitives), this is the Flash's own (x, y) -- the true
    # electrical center every sub-piece shares, as opposed to that specific
    # sub-piece's own geometric center. A trace only ever connects to the
    # pad's true center, so treating each decomposed fragment as its own
    # independent point leaves fragments with no other connection at all,
    # isolated from the rest of the conductor network. None for features
    # that aren't Flash-derived (traces, zones), which have no such origin.


@dataclass
class Via:
    uid: int
    net_name: Optional[str]
    x: float
    y: float
    drill_dia: float
    is_plated: bool = True
    # blind / buried holes: the first and last copper layer the barrel joins (layer keys such as 'top_copper',
    # 'inner_01_copper'); None = a through hole, every copper layer
    start_layer: Optional[str] = None
    end_layer: Optional[str] = None
    # a plated slot is imported as a chain of overlapping holes: every hole of the chain carries the slot
    # centre (a click on any of them means the slot) and its share of the slot's wall length (mm), so the
    # barrel copper is counted once, not once per hole of the chain
    slot_center: Optional[tuple] = None
    barrel_mm: Optional[float] = None


def copper_index(layer_key: str, n_cu: int) -> int:
    """0-based position of a copper layer key from the top: top 0, inner_k k, bottom n_cu - 1."""
    if layer_key.startswith("top"):
        return 0
    if layer_key.startswith("bottom"):
        return n_cu - 1
    digits = "".join(ch for ch in layer_key if ch.isdigit())
    return min(int(digits) if digits else 1, n_cu - 1)


def via_span(v, n_cu: int) -> tuple:
    """(first, last) 0-based copper index the hole's barrel joins (inclusive); the whole stack for a through hole."""
    if not v.start_layer or not v.end_layer or n_cu < 2:
        return 0, max(n_cu - 1, 0)
    a, b = copper_index(v.start_layer, n_cu), copper_index(v.end_layer, n_cu)
    return (a, b) if a <= b else (b, a)


def via_on_layer(v, layer_key: str, n_cu: int) -> bool:
    """True if the hole's barrel reaches that copper layer (always, for a through hole)."""
    if not v.start_layer or not v.end_layer:
        return True
    a, b = via_span(v, n_cu)
    return a <= copper_index(layer_key, n_cu) <= b


@dataclass
class StackupLayer:
    name: str                                # "F.Cu", "core1", "In1.Cu", ...
    kind: str                                 # "copper" | "dielectric"
    thickness_mm: float
    material: Optional[str] = None
    dk: Optional[float] = None
    df: Optional[float] = None
    copper_weight_oz: Optional[float] = None
    # resolved z-range (mm), filled in by BoardModel.resolve_stackup_z()
    z0: Optional[float] = None
    z1: Optional[float] = None


@dataclass
class Port:
    name: str
    net_name: Optional[str] = None
    kind: str = "point"                       # "point" | "edge"
    # point: single (x, y); edge: two points defining a cut line
    points: list = field(default_factory=list)
    layer: Optional[str] = None
    note: str = ""


@dataclass
class Component:
    """A two-terminal part (capacitor, resistor, ...) between two pads, for the operating-point solve.
    `model` is an impedance spec of app.components (series R-L-C or an R/L/C SPICE subcircuit)."""
    name: str
    pads: list = field(default_factory=list)          # [(x, y), (x, y)] pad centres, mm
    side: str = "top"                                 # "top" | "bottom": the outer layer the part sits on
    model: dict = field(default_factory=dict)


@dataclass
class DriveTerminal:
    """Where an operating-point current enters or leaves the board: one or more pads (e.g. both pins of
    a connector) fed together. `reference` terminals are held at 0 V and take whatever current balances
    the network."""
    name: str
    points: list = field(default_factory=list)        # [(x, y), ...] pad centres, mm
    reference: bool = False
    # pin soldered in a plated hole: at points that are on a plated hole (or slot) of the net the terminal
    # is the pad on every copper layer plus the hole between them, one equipotential (an ideal pin), instead
    # of the pad on the first copper layer only
    through: bool = False
    # copper layer of each clicked pad (parallel to points; None = the first layer with a pad there)
    pad_layers: list = field(default_factory=list)


@dataclass
class BoardModel:
    features: list = field(default_factory=list)      # list[CopperFeature]
    vias: list = field(default_factory=list)           # list[Via]
    stackup: list = field(default_factory=list)        # list[StackupLayer], top to bottom
    ports: list = field(default_factory=list)          # list[Port]
    components: list = field(default_factory=list)     # list[Component]   (operating-point solve)
    drive_terminals: list = field(default_factory=list)  # list[DriveTerminal] (operating-point solve)
    source_dir: Optional[str] = None
    netlist_path: Optional[str] = None
    import_report: list = field(default_factory=list)  # [(file name, kind, role, evidence)] of the last import
    # nets derived from copper connectivity (connectivity.derive_nets, the no-netlist fallback): uids of the
    # features/vias that got their net that way, and the user's renames {AUTO_nnnn: new name}
    auto_net_uids: set = field(default_factory=set)
    auto_net_renames: dict = field(default_factory=dict)
    # drill layer spans the user set in the layer-mapping dialog {drill file name: [first, last] or None}
    drill_span_overrides: dict = field(default_factory=dict)

    def net_names(self) -> list[str]:
        names = set()
        for f in self.features:
            if f.net_name:
                names.add(f.net_name)
        for v in self.vias:
            if v.net_name:
                names.add(v.net_name)
        return sorted(names)

    def layers(self) -> list[str]:
        seen = []
        for f in self.features:
            if f.layer not in seen:
                seen.append(f.layer)
        return seen

    def n_copper(self) -> int:
        return sum(1 for k in self.layers() if k.endswith("copper"))

    def features_for_net(self, net_name: str) -> list[CopperFeature]:
        return [f for f in self.features if f.net_name == net_name]

    def vias_for_net(self, net_name: str) -> list[Via]:
        return [v for v in self.vias if v.net_name == net_name]

    def stackup_mismatch(self) -> Optional[str]:
        """Why the stackup does not fit the imported copper layers (None = it fits). Copper layers are matched
        by order (top, inner 1, inner 2 ..., bottom): with fewer copper entries than Gerber copper layers two
        layers end up on the same copper (seen: inner 4 merged into the bottom of a 6-layer board)."""
        n_cu = sum(1 for l in self.stackup if l.kind == "copper")
        gerber = [k for k in self.layers() if k.endswith("copper")]
        if self.stackup and gerber and n_cu != len(gerber):
            return (f"The stackup has {n_cu} copper layer(s) but the board has {len(gerber)} "
                    f"({', '.join(gerber)}). Every copper layer needs its own copper entry in Edit > Board Stackup "
                    f"(check that no copper layer was entered as dielectric).")
        return None

    def resolve_stackup_z(self) -> None:
        """Fill in z0/z1 for every stackup entry, stacking from z=0 at the bottom
        of the last entry upward, in the order the list is given (top to bottom
        as entered by the user)."""
        # compute from the bottom up so z=0 is a stable reference (bottom copper)
        z = 0.0
        for layer in reversed(self.stackup):
            layer.z0 = z
            layer.z1 = z + layer.thickness_mm
            z = layer.z1

    def net_at_point(self, x: float, y: float, tol: float = 0.6) -> Optional[str]:
        """Best-guess net for a clicked/queried board point: vias and pad
        shapes (circle/rect) within `tol` mm win first (a port click is
        aimed at a specific pad/via), then trace segments within `tol` of
        their centerline, then -- only as a last resort -- containment
        inside a zone/pour polygon, so a stray click near a plane's edge
        doesn't silently grab the wrong net."""
        import math

        best_net, best_d = None, tol
        for v in self.vias:
            d = math.hypot(v.x - x, v.y - y)
            if d < best_d:
                best_net, best_d = v.net_name, d
        if best_net:
            return best_net

        for f in self.features:
            if f.is_zone:
                continue
            if f.kind == "circle":
                fx, fy, _r = f.geom
            elif f.kind == "rect":
                fx, fy, _w, _h, _rot = f.geom
            else:
                continue
            d = math.hypot(fx - x, fy - y)
            if d < best_d:
                best_net, best_d = f.net_name, d
        if best_net:
            return best_net

        for f in self.features:
            if f.is_zone or f.kind != "line":
                continue
            x1, y1, x2, y2, w = f.geom
            d = _point_to_segment_dist(x, y, x1, y1, x2, y2)
            if d < max(tol, w):
                return f.net_name

        try:
            from shapely.geometry import Point, Polygon
            pt = Point(x, y)
            for f in self.features:
                if f.is_zone and f.kind == "arcpoly":
                    (outline,) = f.geom
                    if Polygon(outline).contains(pt):
                        return f.net_name
        except Exception:
            pass
        return None

    def pad_center_at_point(self, x: float, y: float, tol: float = 0.6) -> Optional[tuple]:
        """The true electrical center of whatever pad/via is at (x, y), or
        None if nothing pad-like is within `tol`. Unlike net_at_point, this
        returns a *coordinate*, not a net name -- for snapping a raw click
        onto the point a trace actually connects to. A pad decomposed from
        an aperture macro (a rounded rect becomes ~9 circle/rect/arcpoly
        primitives) has its true center in origin_xy, not its own geometric
        center -- that fragment-vs-true-center distinction is exactly what
        left several port terminals on isolated fragment nodes with no
        other connection in the model, producing a singular system matrix
        (every port coming back NaN) in FastHenry."""
        import math

        best_xy, best_d = None, tol
        for v in self.vias:
            # inside a hole counts as on it (a large slot is wider than tol); a slot means its centre
            d = math.hypot(v.x - x, v.y - y)
            d = 0.0 if d < v.drill_dia / 2.0 else d
            if d < best_d:
                best_xy, best_d = (v.slot_center or (v.x, v.y)), d
        if best_xy is not None:
            return best_xy

        for f in self.features:
            if f.is_zone:
                continue
            if f.kind == "circle":
                fx, fy, _r = f.geom
            elif f.kind == "rect":
                fx, fy, _w, _h, _rot = f.geom
            elif f.kind == "arcpoly":
                (outline,) = f.geom
                fx = sum(p[0] for p in outline) / len(outline)
                fy = sum(p[1] for p in outline) / len(outline)
            else:
                continue
            d = math.hypot(fx - x, fy - y)
            if d < best_d:
                best_xy, best_d = (f.origin_xy or (fx, fy)), d
        return best_xy

        for f in self.features:
            if f.is_zone or f.kind != "line":
                continue
            x1, y1, x2, y2, w = f.geom
            d = _point_to_segment_dist(x, y, x1, y1, x2, y2)
            if d < max(tol, w):
                return f.net_name

        try:
            from shapely.geometry import Point, Polygon
            pt = Point(x, y)
            for f in self.features:
                if f.is_zone and f.kind == "arcpoly":
                    (outline,) = f.geom
                    if Polygon(outline).contains(pt):
                        return f.net_name
        except Exception:
            pass
        return None

    def ref_at_point(self, x: float, y: float, tol: float = 0.6) -> Optional[str]:
        """Reference designator (+ pin, when the netlist gives it) of the pad nearest to (x, y), or None."""
        import math

        best, best_d = None, tol
        for f in self.features:
            if f.is_zone or not f.ref_des:
                continue
            if f.kind == "circle":
                fx, fy = f.geom[0], f.geom[1]
            elif f.kind == "rect":
                fx, fy = f.geom[0], f.geom[1]
            elif f.kind == "arcpoly":
                (outline,) = f.geom
                fx = sum(p[0] for p in outline) / len(outline)
                fy = sum(p[1] for p in outline) / len(outline)
            else:
                continue
            fx, fy = f.origin_xy or (fx, fy)
            d = math.hypot(fx - x, fy - y)
            if d < best_d:
                pin = (f.source_attrs or {}).get("pin")
                best, best_d = f.ref_des + (f"-{pin}" if pin else ""), d
        if best is None and self.netlist_path:              # Gerbers without part attributes: the IPC-356 pads
            try:
                from .ipc_parts import _records
                for ref, pin, px, py, _w, _h, _acc in _records(self.netlist_path):
                    d = math.hypot(px - x, py - y)
                    if d < best_d:
                        best, best_d = ref + (f"-{pin}" if pin else ""), d
            except Exception:                               # noqa: BLE001 - a netlist the reader cannot take
                pass
        return best

    def bounds(self):
        xs, ys = [], []
        for f in self.features:
            if f.kind == "line":
                x1, y1, x2, y2, _w = f.geom
                xs += [x1, x2]; ys += [y1, y2]
            elif f.kind == "circle":
                x, y, r = f.geom
                xs += [x - r, x + r]; ys += [y - r, y + r]
            elif f.kind == "rect":
                x, y, w, h, _rot = f.geom
                xs += [x - w / 2, x + w / 2]; ys += [y - h / 2, y + h / 2]
            elif f.kind == "arcpoly":
                (outline,) = f.geom
                xs += [p[0] for p in outline]; ys += [p[1] for p in outline]
        for v in self.vias:
            xs += [v.x - v.drill_dia, v.x + v.drill_dia]
            ys += [v.y - v.drill_dia, v.y + v.drill_dia]
        if not xs:
            return (0, 0, 10, 10)
        return (min(xs), min(ys), max(xs), max(ys))
