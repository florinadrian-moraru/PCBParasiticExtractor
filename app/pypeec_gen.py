"""R + L extraction with PyPEEC (FFT-accelerated PEEC on a regular voxel grid) -- fully automatic,
no GUI click-through, so it replaces FastHenry as the default R/L path of the workflow.

How the board becomes a PyPEEC problem
  * Geometry: the true copper shapes (traces with round ends, pads, pour polygons with their holes)
    of every net touched by an edge port are unioned per layer and handed to PyPEEC's "shape" mesher,
    which rasterizes them onto one uniform voxel grid: `cell_mm` in x and y, and in z the copper
    thickness divided by `nz_copper` (dielectric layers are rounded to a whole number of those).
    There is no bounding-box plane, contact patch, hole list or pad trimming as in the FastHenry deck:
    pads and pours are simply copper.
  * Vias: a column of voxels through the stack. A drilled, plated barrel cannot be resolved on the
    grid, so the column gets its own material whose resistivity is scaled by (voxel column area /
    real barrel copper area): the DC resistance of the barrel is right, its inductance approximately.
  * Terminals: both ends of every edge port. A terminal is the pad under the click (on the first
    copper layer, from the top, where that net has a pad there). Every terminal is a voltage source
    over the whole pad, i.e. an equipotential at every frequency (a soldered lead; the same choice as
    the FastHenry and Elmer models). A first version drove the pads with current sources: those are
    not equipotential at high frequency, and the result then depended on which pad was the reference
    (up to 6 % at 1 MHz on a three-port plane test) -- with voltage sources it does not.
  * Excitation: per net one terminal is the reference (0 V). Every other terminal is set to 1 V in
    turn with all the others at 0 V, and every terminal current is recorded. From these voltage and
    current sets the terminal impedance matrix Zt follows (V = Zt I), and the port matrix by superposition,
        Z[i][j] = Zt[a_i][a_j] - Zt[a_i][b_j] - Zt[b_i][a_j] + Zt[b_i][b_j]
    (a, b = the two terminals of a port; rows/columns of a reference terminal are zero), which is
    exactly "1 A into pin A of port j, out of its pin B, all other ports open".
  * Output: the same Zc.mat text format FastHenry writes, so the SPICE generator is unchanged.

Operating-point mode (build_case(..., op=...)): instead of ports, `model.drive_terminals` carry given
current phasors (one solve per frequency / harmonic, all sources at once), `reference` terminals are held
at 0 V, and `model.components` (capacitors, resistors) sit on the board as voxel blocks with the
component's impedance (app.components). Nothing is superposed afterwards, so PyPEEC's own per-voxel
loss is exact for each harmonic.

What a uniform grid cannot do (stated, not hidden)
  * Skin and proximity effect are resolved only down to the voxel size. FastHenry's graded filaments
    reached ~3 um at the conductor edges; a uniform grid that fine is not affordable for a board.
    High-frequency RESISTANCE therefore comes out low unless cell and nz_copper are refined; the
    review text says up to which frequency the chosen grid resolves the skin depth. Inductance is
    much less sensitive.
  * Two nets closer than one cell would merge. This is detected after meshing and reported as an
    error (never silently solved).
  * Magnetoquasistatic: no capacitance (that stays with Elmer).
"""
from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass, field
from typing import Optional

from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import unary_union

from .fasthenry_gen import (
    COPPER_SIGMA_S_PER_MM, PORT_SNAP_TOL_MM, VIA_PLATING_DEFAULT_UM, _Attach, _copper_layers, _feature_shape,
    _footprint, skin_depth_mm,
)
from .model import BoardModel, copper_index, via_on_layer, via_span

MM = 1e-3
RHO_CU = 1.0 / (COPPER_SIGMA_S_PER_MM * 1000.0)          # ohm*m, at 20 degC
CU_ALPHA_PER_K = 0.00393                                 # copper resistivity temperature coefficient at 20 degC


def rho_copper(temp_c: float = 20.0) -> float:
    """Copper resistivity (ohm*m) at temp_c, linear in temperature from 20 degC."""
    return RHO_CU * (1.0 + CU_ALPHA_PER_K * (float(temp_c) - 20.0))
Z_SOURCE = 1e-6                 # internal impedance of the terminal voltage sources, ohm (pad = equipotential)
# Terminal voxels conduct 100x better than copper: the terminal is the soldered lead / pin over the pad, one
# potential. PyPEEC attaches a lumped source to EVERY voxel of its terminal (a current source as I/n per voxel,
# a voltage source through n*Z per voxel), so with copper-resistivity terminals the pad was not equipotential:
# a multi-pad current terminal split its current by voxel count, a large reference terminal absorbed up to
# 16 % of the power in the source links, and the reported input power (mean voxel V x I) was off by as much.
TERMINAL_RHO_FACTOR = 0.01
SKIN_TARGET_FRAC = 1.0          # a voxel <= 1 skin depth is called "resolved" (see module docstring)
VOXEL_BUDGET = 3.0e6            # FFT grid cells (nx*ny*nz) that solve in minutes on a desktop
DEFAULT_FMIN, DEFAULT_FMAX, DEFAULT_NDEC = 1e3, 1.2e8, 3.0


class PeecBuildError(Exception):
    pass


@dataclass
class PeecSettings:
    fmin: float = DEFAULT_FMIN
    fmax: float = DEFAULT_FMAX
    ndec: float = DEFAULT_NDEC
    cell_mm: float = 0.1            # voxel size in x and y
    nz_copper: int = 1              # voxels across the (thinnest) copper thickness
    # fast z grid: with one voxel through the copper, cells taller than the copper (up to the in-plane cell),
    # copper resistivity scaled per layer (x k in the board plane, / k across it: the sheet resistance and
    # the through-copper resistance stay those of the real copper) and the copper-to-copper spacings kept
    # (see fast_z_grid). A 1.5 mm core is then ~10 cells instead of 43: 3 to 5 x faster, half the memory.
    # Off by default here (R/L sweeps, board models); the operating-point dialog turns it on. Measured on the
    # demo board (16-port model, 155 um cells, against 3 voxels through the 35 um copper): R +0.0 % / L -2 %
    # at 1 kHz, R +2 % / L -4.5 % at 1 MHz, R +16 % / L -7 % at 10 MHz; OP copper loss (DC..300 kHz) -0.02 %.
    fast_z: bool = False
    fast_z_max_mm: float = 0.0      # tallest fast-z cell (0: the in-plane cell)
    via_plating_um: float = VIA_PLATING_DEFAULT_UM
    n_jobs: int = 0                 # parallel sweeps (0 = one after another; each one is multi-threaded)
    subtract_block_inductance: bool = True   # components: remove the voxel block's own partial inductance
    copper_temp_c: float = 20.0     # copper temperature: sets the resistivity of copper, vias and terminal leads
    # board model, compact version only: the compact model (app.board_compact) takes the DC resistance from the
    # lowest frequency and the inductance from the highest, so the sweep is those two (no full model)
    compact_only: bool = False
    note: str = ""                  # set by suggest_settings when the suggestion had to trade accuracy for size

    def frequencies(self) -> list[float]:
        if self.fmax <= self.fmin:
            return [self.fmin]
        if self.compact_only:
            return [self.fmin, self.fmax]
        n = int(round(math.log10(self.fmax / self.fmin) * self.ndec)) + 1
        return [self.fmin * 10 ** (k / self.ndec) for k in range(n)]


@dataclass
class PeecCase:
    """Everything needed to mesh, solve and post-process; plain data (JSON-serializable)."""
    geometry: dict
    problem: dict
    freqs: list
    port_names: list
    ports: list                      # [(terminal index a, terminal index b)]
    terminals: list                  # [{name, net, x, y, layer, reference}]
    excitations: list                # terminal indices driven with 1 A
    net_domains: dict                # net -> [domain names] (copper + its terminals + its vias)
    via_domains: list
    via_barrel_area_m2: dict         # via domain -> sum over its vias of the real barrel copper area
    via_count: dict
    grid: dict                       # dx, dy, dz, layers [(tag, n, real thickness mm, wanted mm)], est. cells
    notes: list = field(default_factory=list)
    mode: str = "ports"              # "ports" (impedance extraction) | "op" (operating point)
    components: list = field(default_factory=list)   # [{name, dom, axis, model, nets, side, ...}]
    harmonics: list = field(default_factory=list)    # op: [{"f": Hz, "I": {terminal name: [re, im]}}] (peak)
    copper_temp_c: float = 20.0
    rho_cu: float = RHO_CU           # copper resistivity used for this case (ohm*m), at copper_temp_c
    temp_map: Optional[dict] = None  # electro-thermal: copper resistivity per voxel from a thermal result (app.temp_map)

    def to_json(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_json(d: dict) -> "PeecCase":
        return PeecCase(**d)


_copper_index = copper_index


def _polys(geom) -> list:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    if isinstance(geom, MultiPolygon):
        return list(geom.geoms)
    return [g for g in getattr(geom, "geoms", []) if isinstance(g, Polygon) and not g.is_empty]


def _shape_entries(geom, layers: list) -> list:
    """PyPEEC 'polygon' shapes (metres) for a shapely geometry on the given layer tags."""
    out = []
    for p in _polys(geom):
        if p.area <= 0:
            continue
        out.append({
            "shape_layer": layers, "shape_operation": "add", "shape_type": "polygon",
            "shape_data": {
                "buffer": 0.0,
                "coord_shell": [[x * MM, y * MM] for x, y in p.exterior.coords[:-1]],
                "coord_holes": [[[x * MM, y * MM] for x, y in r.coords[:-1]] for r in p.interiors],
            }})
    return out


def _feature_geom(f):
    if f.kind == "line":
        x1, y1, x2, y2, w = f.geom
        if math.hypot(x2 - x1, y2 - y1) < 1e-9:
            return Point(x1, y1).buffer(max(w, 1e-4) / 2.0, 12)
        return LineString([(x1, y1), (x2, y2)]).buffer(max(w, 1e-4) / 2.0, 8)
    got = _feature_shape(f)
    return None if got is None else got[0]


def skin_resolved_up_to_hz(voxel_mm: float, rho: float = RHO_CU) -> float:
    """Frequency at which the skin depth equals SKIN_TARGET_FRAC voxels."""
    d = voxel_mm / SKIN_TARGET_FRAC * MM
    return rho / (math.pi * 4e-7 * math.pi * d * d)


def _geom_cache(model: BoardModel) -> dict:
    """Shapely shapes of the model's copper features, built once per imported board (the features are only
    created by the import; the nets may change, the shapes do not). Building them is the slow part: a
    board has ~10^5 primitives and the operating-point dialog builds the case on every change."""
    key = (id(model.features), len(model.features))
    c = getattr(model, "_peec_geom_cache", None)
    if c is None or c["key"] != key:
        c = {"key": key, "geoms": [None] * len(model.features), "done": [False] * len(model.features),
             "pad_trees": {}, "by_layer": None}
        try:
            model._peec_geom_cache = c
        except AttributeError:                           # a model that takes no attributes: no cache
            pass
    return c


def _geom_of(model: BoardModel, i: int):
    c = _geom_cache(model)
    if not c["done"][i]:
        c["geoms"][i] = _feature_geom(model.features[i])
        c["done"][i] = True
    return c["geoms"][i]


def _layer_index(model: BoardModel) -> dict:
    """{layer key: [feature index, ...]} (cached with the shapes)."""
    c = _geom_cache(model)
    if c["by_layer"] is None:
        by = {}
        for i, f in enumerate(model.features):
            by.setdefault(f.layer, []).append(i)
        c["by_layer"] = by
    return c["by_layer"]


def net_layer_shapes(model: BoardModel, net: str, layer_key: str) -> list:
    """Non-empty copper shapes of one net on one layer (from the shape cache)."""
    out = []
    for i in _layer_index(model).get(layer_key, ()):
        if model.features[i].net_name == net:
            g = _geom_of(model, i)
            if g is not None and not g.is_empty:
                out.append(g)
    return out


def _pad_tree(model: BoardModel, layer_key: str):
    """(STRtree, feature indices) of the pad primitives (non-zone, not strokes) of one layer."""
    from shapely.strtree import STRtree
    c = _geom_cache(model)
    if layer_key not in c["pad_trees"]:
        idx = [i for i in _layer_index(model).get(layer_key, ())
               if not model.features[i].is_zone and model.features[i].kind != "line"
               and _geom_of(model, i) is not None]
        c["pad_trees"][layer_key] = (STRtree([c["geoms"][i] for i in idx]) if idx else None, idx)
    return c["pad_trees"][layer_key]


def _pad_shape(model: BoardModel, x: float, y: float, layer_key: str):
    """(geometry, net) of the pad at (x, y) on one layer: the non-zone copper primitives containing the
    point, plus the touching primitives of the SAME FLASH (the corner circles / strokes of a rounded pad,
    which share the pad's origin). A via pad or another part's pad touching it has its own origin and is
    not part of this pad: taking it in widened the component block across the gap to the next part (two
    0.5 mm-spaced capacitors with stitching vias between them got overlapping blocks)."""
    tree, idx = _pad_tree(model, layer_key)
    if tree is None:
        return None, None
    geoms = _geom_cache(model)["geoms"]
    pt = Point(x, y)
    hits, hit_idx, net = [], set(), None
    for j in sorted(int(j) for j in tree.query(pt.buffer(1e-5))):       # candidates by bounding box
        i = idx[j]
        g = geoms[i]
        if g.buffer(1e-6).contains(pt):
            hits.append(g)
            hit_idx.add(i)
            net = net or model.features[i].net_name
    if not hits:
        return None, None
    core = unary_union(hits)
    origins = {model.features[i].origin_xy for i in hit_idx} - {None}
    cb = core.bounds

    def same_flash(i):
        o = model.features[i].origin_xy
        if o is not None and origins:
            return any(abs(o[0] - a) < 1e-4 and abs(o[1] - b) < 1e-4 for a, b in origins)
        b = geoms[i].bounds                              # no flash origin known: only pieces within the pad
        return b[0] >= cb[0] - 1e-3 and b[1] >= cb[1] - 1e-3 and b[2] <= cb[2] + 1e-3 and b[3] <= cb[3] + 1e-3
    more = [geoms[idx[j]] for j in sorted(int(j) for j in tree.query(core))
            if idx[j] not in hit_idx and model.features[idx[j]].net_name == net
            and geoms[idx[j]].intersects(core) and same_flash(idx[j])]
    return unary_union([core] + more), net


FAST_Z_MAX_ERR = 0.03            # copper-to-copper spacing error allowed on the fast z grid
FAST_Z_GOOD_ERR = 0.01           # ... preferred (the tallest cell within it is taken)


def fast_z_grid(stackup: list, dz_max: float) -> Optional[dict]:
    """The tallest cell (<= dz_max, >= the thickest copper) for which every copper layer is one cell and every
    dielectric n_i cells, with the copper centre-to-centre spacings ((n_i + 1) dz) within FAST_Z_MAX_ERR of the
    real ones (dielectric + half of each copper): the tallest cell within FAST_Z_GOOD_ERR, else the one with the
    smallest error. {"dz", "n_di": {stack index: n}, "err"} or None when no cell taller than 1.25 x the thinnest
    copper fits (no gain)."""
    cu = [L.thickness_mm for L in stackup if L.kind == "copper"]
    if not cu:
        return None
    t_min, t_max = min(cu), max(cu)
    gaps = []                                       # (stack index, real copper-to-copper pitch or None)
    for i, L in enumerate(stackup):
        if L.kind == "copper":
            continue
        up = next((stackup[j] for j in range(i - 1, -1, -1) if stackup[j].kind == "copper"), None)
        dn = next((stackup[j] for j in range(i + 1, len(stackup)) if stackup[j].kind == "copper"), None)
        if up is None or dn is None:
            gaps.append((i, None, L.thickness_mm))   # outside the outer copper: not meshed
            continue
        # dielectrics stacked between the same two coppers share the pitch: split by thickness
        j0 = stackup.index(up)
        j1 = stackup.index(dn)
        di_tot = sum(stackup[j].thickness_mm for j in range(j0 + 1, j1))
        pitch = di_tot + (up.thickness_mm + dn.thickness_mm) / 2.0
        gaps.append((i, pitch * L.thickness_mm / di_tot if di_tot > 0 else pitch, L.thickness_mm, j0, j1))
    best = None
    dz = dz_max
    while dz >= 1.25 * t_min and dz >= t_max:
        n_di, err = {}, 0.0
        groups = {}
        for g in gaps:
            if g[1] is None:
                n_di[g[0]] = max(1, int(round(g[2] / dz)))
                continue
            i, _share, th, j0, j1 = g
            groups.setdefault((j0, j1), []).append((i, th))
        ok = True
        for (j0, j1), members in groups.items():
            pitch = sum(th for _i, th in members) + (stackup[j0].thickness_mm + stackup[j1].thickness_mm) / 2.0
            n_tot = max(len(members), int(round(pitch / dz)) - 1)   # cells between the two copper cells
            err = max(err, abs((n_tot + 1) * dz - pitch) / pitch)
            rest, left = n_tot, sum(th for _i, th in members)
            for k, (i, th) in enumerate(members):     # cells shared by thickness, at least one each
                n = rest if k == len(members) - 1 else max(1, int(round(n_tot * th / left)))
                n_di[i] = n
                rest -= n
            if rest < 0 or any(n_di[i] < 1 for i, _t in members):
                ok = False
        if ok and err <= FAST_Z_GOOD_ERR:              # the tallest cell that keeps the spacings within 1 %
            return {"dz": dz, "n_di": n_di, "err": err}
        if ok and err <= FAST_Z_MAX_ERR and (best is None or err < best["err"] - 1e-12):
            best = {"dz": dz, "n_di": n_di, "err": err}
        dz *= 0.995
    return best


def build_case(model: BoardModel, s: Optional[PeecSettings] = None, op: Optional[dict] = None,
               board: Optional[dict] = None) -> PeecCase:
    """Ports mode (op None): impedance extraction of model.ports. Operating-point mode: op =
    {"harmonics": [{"f": Hz, "I": {drive terminal name: [re, im]}}]} with peak current phasors for the
    non-reference model.drive_terminals; model.components are placed on the board.

    Board model (board = {"group": "bank" | "part"}, op None): the copper of the operating point as a
    multi-port for the circuit simulator. Terminals: the drive terminals and the parts' pads, the parts
    themselves left out (the simulator has its own models). "bank": the parts across the same two nets
    are one bank and the pads of a bank on one net are one terminal (one lumped capacitor per bank in the
    schematic); "part": every pad is its own terminal. Each net's ports run from its reference terminal
    (a drive terminal where there is one) to each of its other terminals."""
    s = s or PeecSettings()
    if board is not None and op is not None:
        raise PeecBuildError("A board model is not an operating point (internal: board and op given).")
    notes: list[str] = []
    if model.stackup_mismatch():
        raise PeecBuildError(model.stackup_mismatch())
    coppers = _copper_layers(model)
    n_cu = len(coppers)
    mode = "op" if op is not None else "ports"
    edge_ports = [p for p in model.ports if p.kind == "edge" and len(p.points) == 2] if (mode == "ports" and
                                                                                         not board) else []
    if board is not None:
        if not model.drive_terminals and not model.components:
            raise PeecBuildError("A board model needs the parts (Place component) and the terminals where the "
                                 "current enters and leaves (Place current terminal), as for an operating point.")
        if board.get("group") not in ("bank", "part"):
            raise PeecBuildError(f"Board model: unknown grouping '{board.get('group')}'.")
    elif mode == "ports" and not edge_ports:
        raise PeecBuildError("No edge ports defined: click the two ends of each piece of copper you want "
                             "R and L for (mode 'Define edge port').")
    if mode == "op":
        if not model.drive_terminals:
            raise PeecBuildError("No drive terminals: mark where the current enters and leaves the board.")
        if not any(d.reference for d in model.drive_terminals):
            raise PeecBuildError("No reference terminal: mark one drive terminal per connected network as the "
                                 "0 V reference.")
        if not op.get("harmonics"):
            raise PeecBuildError("No frequencies / harmonics to solve.")
    comps_in = list(model.components) if (mode == "op" or board) else []

    layer_keys = sorted({f.layer for f in model.features}, key=lambda k: _copper_index(k, n_cu))

    # ---- z grid: one uniform dz for the whole stack
    dz = min(c.thickness_mm for c in coppers) / max(1, s.nz_copper)
    fz = (fast_z_grid(model.stackup, min(s.cell_mm, getattr(s, "fast_z_max_mm", 0.0) or s.cell_mm))
          if (getattr(s, "fast_z", False) and s.nz_copper <= 1) else None)
    if fz:
        dz = fz["dz"]
    stack, tag_of_cu, ci = [], {}, 0
    for li, layer in enumerate(model.stackup):                 # listed top -> bottom
        n = max(1, int(round(layer.thickness_mm / dz)))
        if layer.kind == "copper":
            tag = f"cu{ci}"
            tag_of_cu[ci] = tag
            ci += 1
            if fz:
                n = 1
        else:
            tag = f"di{li}"
            if fz:
                n = fz["n_di"][li]
        stack.append((tag, n, n * dz, layer.thickness_mm))
        if fz:
            continue
        if abs(n * dz - layer.thickness_mm) > 0.1 * layer.thickness_mm:
            notes.append(f"Stack layer '{layer.name}' is {layer.thickness_mm:g} mm but becomes {n * dz:.4g} mm on "
                         f"the {dz * 1000:.3g} um z-grid ({n} voxels). Loop inductance scales with the dielectric "
                         f"thickness: choose nz_copper so the layers fit better if this matters.")
    first_cu = next(i for i, e in enumerate(stack) if e[0].startswith("cu"))
    last_cu = max(i for i, e in enumerate(stack) if e[0].startswith("cu"))
    through_tags = [e[0] for e in stack[first_cu:last_cu + 1]]

    def span_tags(v) -> list:
        """The stack layers a hole's barrel runs through: all of them for a through hole, from its first to
        its last copper layer for a blind/buried one."""
        a, b = via_span(v, n_cu)
        return through_tags[through_tags.index(f"cu{a}"):through_tags.index(f"cu{b}") + 1]
    # component layers: solder two voxels high on the pads; the block sits on the upper one, with air
    # below it (a first version laid the block on the board with "insulating" transverse rho = 1e3 ohm*m:
    # through ~2 ohm per block it leaked 2.5 % of the current into copper under the gap on C-par)
    sides = {c.side for c in comps_in}
    stack = stack[first_cu:last_cu + 1]
    if "top" in sides:
        stack[:0] = [("cmpT2", 1, dz, dz), ("cmpT", 1, dz, dz)]
    if "bottom" in sides:
        stack += [("cmpB", 1, dz, dz), ("cmpB2", 1, dz, dz)]
    first_cu, last_cu = 0, len(stack) - 1

    # ---- terminals (both ends of every edge port), nets
    terminals, ports = [], []

    def terminal_index(x, y, port_name):
        net = model.net_at_point(x, y)
        if net is None:
            raise PeecBuildError(f"Port '{port_name}': the point ({x:.3f}, {y:.3f}) mm is not on any net.")
        sx, sy = model.pad_center_at_point(x, y) or (x, y)
        for k, t in enumerate(terminals):
            if t["net"] == net and math.hypot(t["x"] - sx, t["y"] - sy) < PORT_SNAP_TOL_MM:
                return k
        terminals.append(dict(name=f"term{len(terminals)}", net=net, x=sx, y=sy, layer=None, reference=False))
        return len(terminals) - 1

    for p in edge_ports:
        a = terminal_index(*p.points[0], p.name)
        b = terminal_index(*p.points[1], p.name)
        if terminals[a]["net"] != terminals[b]["net"]:
            raise PeecBuildError(f"Port '{p.name}': its two points are on different nets "
                                 f"('{terminals[a]['net']}' and '{terminals[b]['net']}'). A port is a piece of "
                                 f"copper of ONE net.")
        if a == b:
            raise PeecBuildError(f"Port '{p.name}': both points are on the same pad.")
        ports.append((a, b))
    for d in (model.drive_terminals if (mode == "op" or board) else []):
        pts = []
        for (x, y) in d.points:
            net = model.net_at_point(x, y)
            if net is None:
                raise PeecBuildError(f"Drive terminal '{d.name}': ({x:.3f}, {y:.3f}) mm is not on any net.")
            pts.append((net,) + (model.pad_center_at_point(x, y) or (x, y)))
        if len({p[0] for p in pts}) != 1:
            raise PeecBuildError(f"Drive terminal '{d.name}': its pads are on different nets.")
        terminals.append(dict(name=f"term{len(terminals)}", label=d.name, net=pts[0][0], x=pts[0][1], y=pts[0][2],
                              points=[[p[1], p[2]] for p in pts], layer=None, reference=bool(d.reference),
                              pad_refs=[model.ref_at_point(p[1], p[2]) for p in pts],
                              through=bool(getattr(d, "through", False)),
                              pad_layers=list(getattr(d, "pad_layers", None) or [])))
    comp_pads = []                                       # per component: [(geom, net), (geom, net)]
    for c in comps_in:
        if len(c.pads) != 2:
            raise PeecBuildError(f"Component '{c.name}' needs exactly two pads.")
        key = layer_keys[0] if c.side == "top" else layer_keys[-1]
        got = []
        for (x, y) in c.pads:
            g, net = _pad_shape(model, x, y, key)
            if g is None or not net or net == "N/C":
                raise PeecBuildError(f"Component '{c.name}': no pad with a net at ({x:.3f}, {y:.3f}) mm on the "
                                     f"{c.side} copper.")
            got.append((g, net))
        comp_pads.append(got)
    nets = list(dict.fromkeys([t["net"] for t in terminals] + [g[1] for cp in comp_pads for g in cp]))
    net_id = {n: i for i, n in enumerate(nets)}

    # ---- copper per net and layer
    geometry_shape: dict = {}
    net_domains = {n: [f"net{net_id[n]}"] for n in nets}
    net_geom: dict = {}
    for n in nets:
        entries = []
        for key in layer_keys:
            shapes = net_layer_shapes(model, n, key)
            if not shapes:
                continue
            geom = unary_union(shapes)
            net_geom[(n, key)] = geom
            entries += _shape_entries(geom, [tag_of_cu[_copper_index(key, n_cu)]])
        if not entries:
            raise PeecBuildError(f"Net '{n}' has no copper in the model.")
        geometry_shape[f"net{net_id[n]}"] = entries

    # ---- terminal pads
    t_pl = s.via_plating_um / 1000.0
    pin_holes = set()                                    # holes taken by 'pin through the hole' terminals
    for t in terminals:
        if t.get("through"):
            entries, rest = [], []
            for px, py in t.get("points", [[t["x"], t["y"]]]):
                holes = [v for v in model.vias if v.net_name == t["net"] and v.is_plated and v.drill_dia > 0
                         and math.hypot((v.slot_center or (v.x, v.y))[0] - px,
                                        (v.slot_center or (v.x, v.y))[1] - py) < 1e-3]
                if not holes:
                    rest.append([px, py])
                    continue
                pin_holes.update(v.uid for v in holes)
                column = unary_union([Point(v.x, v.y).buffer(max(v.drill_dia + 2 * t_pl, 1.5 * s.cell_mm) / 2.0, 16)
                                      for v in holes])
                for key in layer_keys:
                    if not via_on_layer(holes[0], key, n_cu):
                        continue                                  # a blind hole: only the layers it joins
                    pad = _footprint(model, _Attach(px, py, t["net"]), key)
                    shape = column if pad is None or pad.is_empty else unary_union([pad, column])
                    entries += _shape_entries(shape, [tag_of_cu[_copper_index(key, n_cu)]])
                entries += _shape_entries(column, span_tags(holes[0]))
            if rest:
                notes.append(f"Terminal '{t.get('label', t['name'])}': 'pin through the hole' is set but "
                             f"{len(rest)} of its pads are not on a plated hole; those use the pad on one layer.")
            if entries:
                t["layer"] = layer_keys[0]
                if rest:                                 # mixed: the other pads as usual, on the first layer found
                    for key in layer_keys:
                        sh = [g for g in (_footprint(model, _Attach(px, py, t["net"]), key) for px, py in rest)
                              if g is not None and not g.is_empty]
                        if sh:
                            entries += _shape_entries(unary_union(sh), [tag_of_cu[_copper_index(key, n_cu)]])
                            break
                geometry_shape[t["name"]] = entries
                net_domains[t["net"]].append(t["name"])
                continue
        pl = t.get("pad_layers") or []
        if any(k in layer_keys for k in pl):              # pads clicked on a known layer: each on its own layer
            entries = []
            for k, (px, py) in enumerate(t["points"]):
                key = pl[k] if k < len(pl) and pl[k] in layer_keys else None
                fp = None
                for kk in ([key] if key else layer_keys):
                    g = _footprint(model, _Attach(px, py, t["net"]), kk)
                    if g is not None and not g.is_empty:
                        fp, key = g, kk
                        break
                if fp is None:
                    raise PeecBuildError(f"Terminal '{t.get('label', t['name'])}': no pad of net '{t['net']}' at "
                                         f"({px:.3f}, {py:.3f}) mm on {key or 'any layer'}.")
                if min(fp.bounds[2] - fp.bounds[0], fp.bounds[3] - fp.bounds[1]) < 1.5 * s.cell_mm:
                    fp = fp.buffer(0.75 * s.cell_mm)
                entries += _shape_entries(fp, [tag_of_cu[_copper_index(key, n_cu)]])
                t["layer"] = t.get("layer") or key
            geometry_shape[t["name"]] = entries
            net_domains[t["net"]].append(t["name"])
            continue
        fp, layer = None, None
        for key in layer_keys:
            shapes = [_footprint(model, _Attach(px, py, t["net"]), key) for px, py in t.get("points", [[t["x"], t["y"]]])]
            shapes = [g for g in shapes if g is not None and not g.is_empty]
            if shapes:
                fp, layer = unary_union(shapes), key
                break
        if fp is None:                                   # no pad there: a small disc on the net's copper
            for key in layer_keys:
                g = net_geom.get((t["net"], key))
                if g is not None and g.distance(Point(t["x"], t["y"])) < PORT_SNAP_TOL_MM:
                    fp, layer = Point(t["x"], t["y"]).buffer(max(1.5 * s.cell_mm, 0.2), 16), key
                    notes.append(f"Terminal at ({t['x']:.3f}, {t['y']:.3f}) mm on '{t['net']}' is not on a pad: "
                                 f"a {2 * max(1.5 * s.cell_mm, 0.2):.2f} mm disc of the copper there is used.")
                    break
        if fp is None:
            raise PeecBuildError(f"No copper of net '{t['net']}' at ({t['x']:.3f}, {t['y']:.3f}) mm.")
        if min(fp.bounds[2] - fp.bounds[0], fp.bounds[3] - fp.bounds[1]) < 1.5 * s.cell_mm:
            fp = fp.buffer(0.75 * s.cell_mm)             # always at least one voxel
        t["layer"] = layer
        geometry_shape[t["name"]] = _shape_entries(fp, [tag_of_cu[_copper_index(layer, n_cu)]])
        net_domains[t["net"]].append(t["name"])

    # ---- operating point: the source sits on a small SPOT at each clicked pad; the rest of the terminal
    # footprint (the pad, or the pin through all layers) is a 'lead' conductor, 100x better than copper.
    # PyPEEC wires a lumped source to every voxel of its domain: spread over a whole pad (or a 6-layer pin)
    # those wires close loops around the magnetic field, and at 125 kHz circulating currents in them
    # absorbed 7-16 % of the power at the reference terminal (none at DC). A spot has no room for loops.
    lead_names = []
    if mode == "op":
        for t in terminals:
            full = geometry_shape.pop(t["name"])
            lead = "lead" + t["name"][4:]
            geometry_shape[lead] = full
            net_domains[t["net"]].insert(net_domains[t["net"]].index(t["name"]), lead)
            lead_names.append(lead)
            spots = []
            r_spot = max(1.0 * s.cell_mm, 0.2)
            for px, py in t.get("points", [[t["x"], t["y"]]]):
                pt = Point(px, py)
                hit = next((e for e in full if Polygon(e["shape_data"]["coord_shell"]).buffer(1e-12)
                            .contains(Point(px * MM, py * MM))), None)
                if hit is None:                          # clicked point outside its own pad: nearest piece
                    hit = min(full, key=lambda e: Polygon(e["shape_data"]["coord_shell"]).distance(Point(px * MM, py * MM)))
                    shell = Polygon([(x / MM, y / MM) for x, y in hit["shape_data"]["coord_shell"]])
                    pt = shell.representative_point() if shell.distance(pt) > 0 else pt
                shell = Polygon([(x / MM, y / MM) for x, y in hit["shape_data"]["coord_shell"]]).buffer(0)
                spot = pt.buffer(r_spot, 16).intersection(shell)
                if spot.is_empty or spot.area < (0.5 * s.cell_mm) ** 2:
                    spot = pt.buffer(r_spot, 16)
                spots += _shape_entries(spot, hit["shape_layer"][:1])
            geometry_shape[t["name"]] = spots

    # ---- vias
    via_domains, via_area, via_count = [], {}, {}
    t_pl = s.via_plating_um / 1000.0
    # One domain per net AND hole kind (drill size; plated slot): each column gets the resistivity that
    # gives it the DC resistance of its own real barrels. A single domain per net forced one resistivity
    # on columns of very different area/barrel ratio (a 0.3 mm via: column ~4x its barrel; a 3 mm slot:
    # ~45x) -- small vias came out ~2x too resistive and large holes several times too conductive.
    for n in nets:
        vias = [v for v in model.vias if v.net_name == n and v.is_plated and v.drill_dia > 0
                and v.uid not in pin_holes]
        if not vias or n_cu < 2:
            continue
        kinds: dict = {}
        for v in vias:                                    # blind/buried holes of each layer pair: their own group
            kinds.setdefault((round(v.drill_dia, 4), v.slot_center is not None, via_span(v, n_cu)), []).append(v)
        placed = []                                       # (stack tags, discs) of the groups already written
        for gi, key in enumerate(sorted(kinds, key=lambda k: (-k[0], k[1], k[2]))):   # largest holes first
            group = kinds[key]
            dom = f"via{net_id[n]}" if len(kinds) == 1 else f"via{net_id[n]}_{gi}"
            discs = unary_union([Point(v.x, v.y).buffer(max(v.drill_dia + 2 * t_pl, 1.5 * s.cell_mm) / 2.0, 12)
                                 for v in group])
            # groups must not overlap (no conflict rule): on every stack layer, leave out the area an earlier
            # group already has there. Stacked microvias (top-In1 on In1-In2) share only their common copper
            # layer, which the first one fills; the second keeps the rest of its column below it.
            tags = span_tags(group[0])
            by_conflict: dict = {}
            for tag in tags:
                conf = tuple(i for i, (ptags, pd) in enumerate(placed) if tag in ptags and pd.intersects(discs))
                by_conflict.setdefault(conf, []).append(tag)
            entries = []
            for conf, ts in by_conflict.items():
                g = discs
                for i in conf:
                    g = g.difference(placed[i][1])
                entries += _shape_entries(g, ts)
            if not entries:
                continue
            placed.append((tags, discs))
            geometry_shape[dom] = entries
            via_domains.append(dom)
            net_domains[n].append(dom)
            via_area[dom] = sum(t_pl * v.barrel_mm if v.barrel_mm else math.pi * t_pl * (v.drill_dia + t_pl)
                                for v in group) * MM * MM
            via_count[dom] = len(group)

    # ---- board model: the parts' pads become terminals (one per pad, or one per bank and net)
    board_info = None
    if board:
        board_info = _board_terminals(board["group"], comps_in, comp_pads, terminals, geometry_shape, net_domains)
        comps_in, comp_pads = [], []
        if board.get("compact_only"):
            board_info["compact_only"] = True
            notes.append("Compact board model only: two frequencies, the lowest (DC resistance) and the highest "
                         "(inductance a switching edge sees). No full model is written: for impedance or loss "
                         "studies over frequency, run the board model again without this option.")

    # ---- components: solder over both pads (copper of the pad's net) + the block between them
    components = []
    block_polys: dict = {}
    for ci_, (c, pads) in enumerate(zip(comps_in, comp_pads)):
        tag = "cmpT" if c.side == "top" else "cmpB"
        tag2 = tag + "2"                               # block layer, one voxel off the board
        (ga, na), (gb, nb) = pads
        for g, n in pads:
            geometry_shape[f"net{net_id[n]}"] += _shape_entries(g, [tag, tag2])
        (xa, ya), (xb, yb) = c.pads
        axis = 0 if abs(xb - xa) >= abs(yb - ya) else 1
        if min(abs(xb - xa), abs(yb - ya)) > 0.1 * max(abs(xb - xa), abs(yb - ya)):
            notes.append(f"Component '{c.name}' is not aligned with x or y: its block runs along "
                         f"{'x' if axis == 0 else 'y'} only (approximation).")
        ba, bb = ga.bounds, gb.bounds                  # (minx, miny, maxx, maxy)
        lo, hi = (ba, bb) if (xa if axis == 0 else ya) <= (xb if axis == 0 else yb) else (bb, ba)
        half = 0.5 * s.cell_mm                         # overlap half a cell into the pads (solder wins there)
        if axis == 0:
            box = (lo[2] - half, max(ba[1], bb[1]), hi[0] + half, min(ba[3], bb[3]))
        else:
            box = (max(ba[0], bb[0]), lo[3] - half, min(ba[2], bb[2]), hi[1] + half)
        if box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
            raise PeecBuildError(f"Component '{c.name}': its pads do not face each other (no gap between them "
                                 f"along {'x' if axis == 0 else 'y'}).")
        dom = f"cmp{ci_}"
        poly = Polygon([(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])])
        for other, (otag, opoly) in block_polys.items():
            if otag == tag2 and poly.intersection(opoly).area > 1e-9:
                notes.append(f"Component blocks of '{c.name}' and '{other}' overlap on the board: the shared "
                             f"cells go to '{other}'. Check that the parts' pads were picked right.")
        block_polys[c.name] = (tag2, poly)
        geometry_shape[dom] = _shape_entries(poly, [tag2])
        cmodel = dict(c.model)
        if cmodel.get("type") == "curves" and cmodel.get("temp_auto"):
            cmodel.update(temp_c=float(s.copper_temp_c), temp_set=True)
        components.append(dict(name=c.name, dom=dom, axis=axis, model=cmodel, side=c.side, nets=[na, nb],
                                pads=[list(p) for p in c.pads],
                                subtract_l=bool(s.subtract_block_inductance) or c.model.get("type") == "short"))

    hdc = next((h for h in (op or {}).get("harmonics", []) if h.get("dc") and h.get("f_parts")), None)
    if hdc and components:
        notes.append(f"Whole record: the mean current of each switching period (the 'DC' entry) is a slow current of about "
                     f"{hdc['f_parts']:.4g} Hz (a sine fitted to the period means explains {100 * hdc.get('f_parts_fit', 0):.0f} % "
                     f"of it). The copper takes it at the 1 Hz DC proxy; the parts are evaluated at {hdc['f_parts']:.4g} Hz "
                     f"(a capacitor carries no DC, and its ESR falls about as 1/f).")
    if any(c["model"].get("type") == "curves" for c in components):
        from .cap_curves import CurveError, model_tables
        from .components import part_freq
        try:
            for t in model_tables(components, [part_freq(h) for h in op["harmonics"]]):
                names = ", ".join(t["names"][:4]) + (f" ... ({len(t['names'])} parts)" if len(t["names"]) > 4 else "")
                notes += [f"{names}: {n}" for n in t["notes"]]
        except CurveError as exc:
            raise PeecBuildError(f"Capacitor curves: {exc}") from exc

    term_names = [t["name"] for t in terminals]
    net_names = [f"net{i}" for i in range(len(nets))]
    comp_doms = [c["dom"] for c in components]
    conflict_rules = [{"domain_resolve": net_names + via_domains + lead_names, "domain_keep": term_names}]
    if lead_names:
        conflict_rules.append({"domain_resolve": net_names + via_domains, "domain_keep": lead_names})
    if via_domains:
        conflict_rules.append({"domain_resolve": via_domains, "domain_keep": net_names})
    if comp_doms:
        conflict_rules.append({"domain_resolve": comp_doms, "domain_keep": net_names + term_names + lead_names})
        # two parts placed close together may share a voxel at the block edge (cell larger than the gap):
        # the earlier block keeps it (else PyPEEC stops with 'domain indices should be unique')
        for i in range(len(comp_doms) - 1):
            conflict_rules.append({"domain_resolve": comp_doms[i + 1:], "domain_keep": [comp_doms[i]]})

    geometry = {
        "mesh_type": "shape",
        "data_voxelize": {
            "param": {"dx": s.cell_mm * MM, "dy": s.cell_mm * MM, "dz": dz * MM, "cz": 0.0,
                      "simplify": s.cell_mm * MM / 50.0, "construct": None, "xy_min": None, "xy_max": None},
            # PyPEEC stacks the layers upward (first = lowest z); the board stackup is listed top-down
            "layer_stack": [{"n_layer": n, "tag_layer": tag} for (tag, n, _t, _w) in reversed(stack)],
            "geometry_shape": geometry_shape,
        },
        "data_point": {"check_cloud": True, "filter_cloud": True, "pts_cloud": []},
        "data_resampling": {"use_reduce": True, "use_resample": False, "resampling_factor": [1, 1, 1]},
        "data_conflict": {"resolve_rules": True, "resolve_random": False, "conflict_rules": conflict_rules},
        "data_integrity": {"check_integrity": False, "domain_connected": {}, "domain_adjacent": {}},
    }

    # ---- sources and sweeps
    if board:
        ports = _board_ports(terminals, nets, notes)
        port_names = [terminals[a]["label"] for a, _b in ports]
    elif mode == "ports":
        for n in nets:                                    # first terminal of each net is its reference
            next(t for t in terminals if t["net"] == n)["reference"] = True
    excitations = [k for k, t in enumerate(terminals) if not t["reference"]] if mode == "ports" else []
    material_def = {
        "copper": {"domain_list": net_names, "material_type": "electric",
                   "orientation_type": "isotropic", "var_type": "lumped"},
        "terminal": {"domain_list": term_names, "material_type": "electric",
                     "orientation_type": "isotropic", "var_type": "lumped"},     # copper; its own name for reports
    }
    if lead_names:
        material_def["lead"] = {"domain_list": lead_names, "material_type": "electric",
                                "orientation_type": "isotropic", "var_type": "lumped"}
    for dom in via_domains:
        material_def[f"mat_{dom}"] = {"domain_list": [dom], "material_type": "electric",
                                      "orientation_type": "isotropic", "var_type": "lumped"}
    for c in components:
        material_def[f"mat_{c['dom']}"] = {"domain_list": [c["dom"]], "material_type": "electric",
                                           "orientation_type": "anisotropic", "var_type": "lumped"}
    source_def = {t["name"]: {"domain_list": [t["name"]],
                              "source_type": "voltage" if (mode == "ports" or t["reference"]) else "current",
                              "var_type": "lumped"} for t in terminals}
    rho_cu = rho_copper(s.copper_temp_c)
    material_val = {"copper": {"rho_re": rho_cu, "rho_im": 0.0},
                    "terminal": {"rho_re": rho_cu * (TERMINAL_RHO_FACTOR if mode == "op" else 1.0), "rho_im": 0.0}}
    if lead_names:
        material_val["lead"] = {"rho_re": rho_cu * TERMINAL_RHO_FACTOR, "rho_im": 0.0}
    for dom in via_domains:                               # final value set after meshing (needs voxel counts)
        material_val[f"mat_{dom}"] = {"rho_re": rho_cu, "rho_im": 0.0}
    for c in components:                                  # final value set after meshing (needs voxel counts)
        material_val[f"mat_{c['dom']}"] = {"rho_re": [rho_cu] * 3, "rho_im": [0.0] * 3}
    freqs = s.frequencies() if mode == "ports" else [float(h["f"]) for h in op["harmonics"]]
    sweeps = {}
    if mode == "op":
        by_label = {t["label"]: t for t in terminals}
        for hi, h in enumerate(op["harmonics"]):
            unknown = set(h["I"]) - set(by_label)
            if unknown:
                raise PeecBuildError(f"Currents given for unknown drive terminal(s): {sorted(unknown)}")
            src = {}
            for t in terminals:
                if t["reference"]:
                    src[t["name"]] = {"V_re": 0.0, "V_im": 0.0, "Z_re": Z_SOURCE, "Z_im": 0.0}
                else:
                    i = h["I"].get(t["label"], [0.0, 0.0])
                    src[t["name"]] = {"I_re": float(i[0]), "I_im": float(i[1]), "Y_re": 0.0, "Y_im": 0.0}
            sweeps[f"h{hi:03d}"] = {"init": None, "param": {"freq": float(h["f"]),
                                                            "material_val": json_copy(material_val),
                                                            "source_val": src}}
    for fi, f in enumerate(freqs if mode == "ports" else []):
        for e in excitations:
            src = {}
            for k, t in enumerate(terminals):
                src[t["name"]] = {"V_re": 1.0 if k == e else 0.0, "V_im": 0.0, "Z_re": Z_SOURCE, "Z_im": 0.0}
            # no warm start from the previous frequency: every sweep is independent, so they can all
            # run in parallel (one solve uses about one core whatever the FFT thread count)
            sweeps[f"f{fi:03d}_e{e}"] = {
                "init": None,
                "param": {"freq": f, "material_val": json_copy(material_val), "source_val": src}}
    problem = {"material_def": material_def, "source_def": source_def, "sweep_solver": sweeps}

    # ---- size estimate and resolution notes
    xs0, ys0, xs1, ys1 = [], [], [], []
    for g in net_geom.values():
        b = g.bounds
        xs0.append(b[0]); ys0.append(b[1]); xs1.append(b[2]); ys1.append(b[3])
    nx = int(math.ceil((max(xs1) - min(xs0)) / s.cell_mm))
    ny = int(math.ceil((max(ys1) - min(ys0)) / s.cell_mm))
    nz = sum(e[1] for e in stack[first_cu:last_cu + 1])
    cells = nx * ny * nz
    grid = dict(dx_mm=s.cell_mm, dy_mm=s.cell_mm, dz_mm=dz, nx=nx, ny=ny, nz=nz, cells=cells,
                layers=[list(e) for e in stack], n_sweeps=len(sweeps))
    t_cu = min(c.thickness_mm for c in coppers) / max(1, s.nz_copper)
    if getattr(s, "fast_z", False) and not fz:
        notes.append("Fast z grid not used: " + ("it needs 1 voxel through the copper." if s.nz_copper > 1 else
                     f"no cell between the copper thickness and the {s.cell_mm:g} mm in-plane cell keeps every "
                     f"copper-to-copper spacing within {100 * FAST_Z_MAX_ERR:g} %, so the uniform grid of the "
                     f"copper thickness is used."))
    if fz:
        grid["fast_z"] = {"dz_mm": dz, "k": {e[0]: e[2] / e[3] for e in stack if e[0].startswith("cu")},
                          "spacing_err": fz["err"]}
        notes.append(f"Fast z grid: cells {dz * 1000:.3g} um high instead of the copper's {t_cu * 1000:.3g} um "
                     f"({nz} cell layers). Each copper layer is one cell with its resistivity scaled (x "
                     + ", ".join(f"{e[2] / e[3]:.2f}" for e in stack if e[0].startswith("cu"))
                     + " in the board plane, divided across it), so it keeps the real copper's sheet resistance; "
                     f"the copper-to-copper spacings are kept within {100 * fz['err']:.1f} %. Current densities in "
                     f"the results are those of the real copper thickness.")
        f_fz = skin_resolved_up_to_hz(dz / 2, rho_cu)
        if max(freqs) > f_fz:
            notes.append(f"Fast z grid above ~{f_fz / 1e6:.2g} MHz (skin depth below half the {dz * 1000:.3g} um cell): "
                         f"the current through the copper thickness is no longer that of the real copper. On the "
                         f"test board (155 um cells, 35 um copper) R was +2 % and L -4.5 % at 1 MHz, R +16 % and "
                         f"L -7 % at 10 MHz. Untick the fast z grid for R/L or a board model at these frequencies.")
    f_z, f_xy = skin_resolved_up_to_hz(t_cu, rho_cu), skin_resolved_up_to_hz(s.cell_mm, rho_cu)
    if f_z < max(freqs):
        notes.append(f"Copper thickness: {max(1, s.nz_copper)} voxel(s) of {t_cu * 1000:.3g} um resolve the skin depth "
                     f"up to ~{f_z / 1e6:.3g} MHz (skin depth at fmax = {skin_depth_mm(max(freqs)) * math.sqrt(rho_cu / RHO_CU) * 1000:.1f} um). "
                     f"Above that the resistance is underestimated; raise nz_copper to push it up.")
    if f_xy < max(freqs):
        # measured on a 2-D cross-section (70 um copper, return 0.4 mm away), resistance vs an 11 um
        # reference with 2 voxels through the copper: a 0.33 mm cell misses ~1 % at 0.5 MHz, ~3 % at
        # 1 MHz, ~5 % at 2 MHz, ~8 % at 5 MHz (0.165 mm: about half of that). Inductance far less.
        notes.append(f"In the board plane a {s.cell_mm:g} mm cell is coarser than the skin depth above "
                     f"~{f_xy / 1e6:.2g} MHz: the crowding into the conductor edges and corners is only partly "
                     f"resolved there, so the resistance comes out somewhat low at the high harmonics (a 0.33 mm "
                     f"cell: about 3 % at 1 MHz, 8 % at 5 MHz on a 70 um layer; inductance far less affected). "
                     f"The cells through the copper thickness matter more (see above).")
    if abs(s.copper_temp_c - 20.0) > 1e-9:
        notes.append(f"Copper at {s.copper_temp_c:g} degC: resistivity {rho_cu:.4g} ohm*m "
                     f"({rho_cu / RHO_CU:.3f} x the 20 degC value), in the copper, vias and terminal leads.")
    if cells > VOXEL_BUDGET:
        notes.append(f"{nx} x {ny} x {nz} = {cells / 1e6:.1f} million grid cells: expect a long run and several GB of "
                     f"memory. A larger cell, fewer nz_copper or fewer nets (ports) reduce it.")
    if board_info is not None:
        grid["board"] = board_info
    return PeecCase(geometry=geometry, problem=problem, freqs=freqs,
                    port_names=port_names if board else [p.name for p in edge_ports],
                    ports=ports, terminals=terminals, excitations=excitations, net_domains=net_domains,
                    via_domains=via_domains, via_barrel_area_m2=via_area, via_count=via_count, grid=grid, notes=notes,
                    mode=mode, components=components, harmonics=list(op["harmonics"]) if op else [],
                    copper_temp_c=float(s.copper_temp_c), rho_cu=rho_cu)


def _pin(text: str) -> str:
    """A SPICE-safe piece of a pin name."""
    import re
    return re.sub(r"[^A-Za-z0-9_]", "_", str(text)).strip("_") or "X"


def _board_terminals(group, comps, comp_pads, terminals, geometry_shape, net_domains) -> dict:
    """Terminals at the parts' pads for the board model (see build_case). Appends to terminals,
    geometry_shape and net_domains; returns the record kept in case.grid["board"]."""
    banks = []                                         # [{"name", "nets", "parts"}], parts across the same two nets
    for c, pads in zip(comps, comp_pads):
        key = sorted({pads[0][1], pads[1][1]})
        b = next((b for b in banks if b["nets"] == key), None)
        if b is None:
            b = {"name": f"BANK{len(banks) + 1}", "nets": key, "parts": []}
            banks.append(b)
        b["parts"].append(c.name)
    groups: dict = {}                                  # terminal label -> [(component, pad index)]
    for c, pads in zip(comps, comp_pads):
        bank = next(b for b in banks if c.name in b["parts"])
        for k, (_g, net) in enumerate(pads):
            if group == "bank":
                label = f"{bank['name']}_{_pin(net)}"
            else:
                label = f"{_pin(c.name)}_{k + 1}"
            groups.setdefault(label, []).append((c, k))
    for label, members in groups.items():
        entries, pts, net = [], [], None
        for c, k in members:
            g, net = comp_pads[comps.index(c)][k]
            tag = "cmpT" if c.side == "top" else "cmpB"
            entries += _shape_entries(g, [tag, tag + "2"])          # the solder on the pad: the part's terminal
            pts.append(list(c.pads[k]))
        name = f"term{len(terminals)}"
        terminals.append(dict(name=name, label=label, net=net, x=pts[0][0], y=pts[0][1], points=pts, layer=None,
                              reference=False, parts=[f"{c.name}.{k + 1}" for c, k in members]))
        geometry_shape[name] = entries
        net_domains[net].append(name)
    return {"group": group, "banks": banks,
            "pins": {t["label"]: {"net": t["net"], "parts": t.get("parts", [])} for t in terminals}}


def board_port_counts(model: BoardModel) -> dict:
    """Quick count for the choice of the board model's grouping, without building it:
    {"banks": [(nets, [part names])], "bank": ports, "part": ports, "parts": n}."""
    drive_nets = []
    for d in model.drive_terminals:
        n = next((model.net_at_point(x, y) for x, y in d.points if model.net_at_point(x, y)), None)
        if n:
            drive_nets.append(n)
    banks: dict = {}
    pad_nets = []
    for c in model.components:
        nn = [model.net_at_point(x, y) or f"?{c.name}{k}" for k, (x, y) in enumerate(c.pads)]
        pad_nets += nn
        banks.setdefault(tuple(sorted(set(nn))), []).append(c.name)

    def ports(terms: list) -> int:                   # every net: its terminals minus its reference
        return sum(terms.count(n) - 1 for n in set(terms))
    bank_terms = drive_nets + [n for key in banks for n in key]
    return {"banks": [(list(k), v) for k, v in banks.items()], "bank": ports(bank_terms),
            "part": ports(drive_nets + pad_nets), "parts": len(model.components)}


def _board_ports(terminals, nets, notes) -> list:
    """Reference per net (a reference drive terminal, else a drive terminal, else the first) and one port from
    each other terminal of the net to it: [(terminal, reference)]."""
    ports = []
    for n in nets:
        on = [k for k, t in enumerate(terminals) if t["net"] == n]
        drive = [k for k in on if "parts" not in terminals[k]]
        ref = next((k for k in drive if terminals[k]["reference"]), None)
        ref = ref if ref is not None else (drive[0] if drive else on[0])
        for k in on:
            terminals[k]["reference"] = k == ref
        if len(on) == 1:
            notes.append(f"Net '{n}' has one terminal only ({terminals[ref]['label']}): no port on it, its copper "
                         f"still couples to the others.")
        ports += [(k, ref) for k in on if k != ref]
    if not ports:
        raise PeecBuildError("Board model: no net has two terminals, so there is no port to extract.")
    return ports


def json_copy(d):
    import copy
    return copy.deepcopy(d)


def suggest_settings(model: BoardModel, fmin: float = DEFAULT_FMIN, fmax: float = DEFAULT_FMAX,
                     ndec: float = DEFAULT_NDEC, op: Optional[dict] = None,
                     board: Optional[dict] = None) -> PeecSettings:
    """Recommended starting values for this board: 5 voxels across the narrowest trace of the nets in
    the model (measured: 2-3 voxels gave +27 % DC resistance, 5 voxels +0.4 %), then coarsened until the
    grid fits the size that solves in minutes -- but never beyond the two HARD limits: 0.7 x the smallest
    clearance between two of those nets (else they merge on the grid) and a third of the smallest
    terminal pad. If the budget forced the cell above the 5-voxel rule, `s.note` says so."""
    s = PeecSettings(fmin=fmin, fmax=fmax, ndec=ndec)
    probe = build_case(model, PeecSettings(fmin=fmin, fmax=fmin, ndec=1, cell_mm=0.5),
                       op=None if op is None else {"harmonics": op["harmonics"][:1]}, board=board)
    nets = list(probe.net_domains)
    widths = [f.geom[4] for f in model.features if f.kind == "line" and not f.is_zone and f.net_name in nets
              and f.geom[4] > 0]
    accurate = min(widths) / 5.0 if widths else 0.25
    hard = 2.0
    for key in sorted({f.layer for f in model.features}):  # clearance between different nets, per layer
        per = {}
        for n in nets:
            shapes = net_layer_shapes(model, n, key)
            if shapes:
                per[n] = unary_union(shapes)
        names = list(per)
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                d = per[names[i]].distance(per[names[j]])
                if d > 1e-6:
                    hard = min(hard, 0.7 * d)
    for sh in probe.geometry["data_voxelize"]["geometry_shape"].items():
        if sh[0].startswith("term"):
            for e in sh[1]:
                xs = [p[0] / MM for p in e["shape_data"]["coord_shell"]]
                ys = [p[1] / MM for p in e["shape_data"]["coord_shell"]]
                hard = min(hard, min(max(xs) - min(xs), max(ys) - min(ys)) / 3.0)
    snap = lambda c: max(0.01, math.floor(c * 200.0 + 1e-9) / 200.0)     # steps of 5 um
    hard = snap(hard)
    cell = snap(min(accurate, hard))
    g = probe.grid
    extent_x, extent_y = g["nx"] * 0.5, g["ny"] * 0.5                     # mm (probe cell 0.5)
    nz = g["nz"]
    while (extent_x / cell) * (extent_y / cell) * nz > VOXEL_BUDGET and cell < hard:
        cell = min(hard, snap(cell * 1.1 + 0.005))
    s.cell_mm = cell
    if cell > accurate * 1.01:
        s.note = (f"The suggested cell ({cell:g} mm) is coarser than the accuracy rule of 5 voxels across the "
                  f"narrowest trace ({accurate:.3g} mm), to keep the run to minutes: resistance of narrow traces will "
                  f"come out high (2-3 voxels across: +27 % measured). Use a smaller cell or fewer nets for accuracy.")
    return s


def pick_n_jobs(case: PeecCase, max_gb: float = 12.0) -> int:
    """How many sweeps to solve at the same time: every sweep is independent and one solve uses about
    one core (measured: FFT thread count made no difference), so parallel sweeps are the speed-up.
    Limited by the cores (half of them, leaving the machine usable), the number of sweeps and memory.
    Measured again on a 24-thread laptop (demo board, 0.77 M cells, fast z grid): with 12 parallel sweeps,
    all / 2 / 1 FFT threads per sweep came within 5 % of each other; 12 parallel sweeps were 28 % faster than 8
    (24 harmonics). Starting the highest frequencies first gained nothing; nor did sending the operators to
    each worker once instead of with every sweep (3 s of 430 s)."""
    import os
    per_job = GB_PER_JOB_BASE + GB_PER_MCELL * case.grid["cells"] / 1e6
    by_mem = int((0.8 * max_gb) // per_job)
    return max(1, min((os.cpu_count() or 2) // 2, len(case.problem["sweep_solver"]), by_mem))


def estimate_cost(case: PeecCase, n_jobs: int = 1) -> tuple[float, float]:
    """(seconds, GB) -- a rough figure from runs of the gate-drive test board on one 24-core desktop.
    The solver needs ~20 passes per sweep at low frequency and ~100 at 100 MHz; one pass costs about
    SECONDS_PER_PASS_BASE + SECONDS_PER_PASS_MCELL * (million grid cells); 12 parallel sweeps ran 5.6x
    faster than one after another (speed-up ~ n^0.7)."""
    cells_m = case.grid["cells"] / 1e6
    t_pass = SECONDS_PER_PASS_BASE + SECONDS_PER_PASS_MCELL * cells_m
    n_exc = max(1, len(case.excitations))
    passes = sum(20.0 + 25.0 * max(0.0, math.log10(max(f, 1.0) / 1e5)) for f in case.freqs) * n_exc
    n = max(1, n_jobs)
    per_job = GB_PER_JOB_BASE + GB_PER_MCELL * cells_m
    return passes * t_pass / n ** 0.7, 0.2 + per_job * n


SECONDS_PER_PASS_BASE = 0.45     # measured 0.66 s per pass at 0.19 M cells, 1.3 s at 0.75 M
SECONDS_PER_PASS_MCELL = 1.15
GB_PER_MCELL = 1.1               # peak memory per million grid cells (measured 0.24 / 0.77 / 3.3 GB)
GB_PER_JOB_BASE = 0.05


# ------------------------------------------------------------------------------------------ mesh

def _conflict_names(case: PeecCase) -> str:
    """After 'domain indices should be unique': voxelize again and name the domains that still share cells
    (nets by name, components by reference), for the error message."""
    import itertools
    import numpy as np
    import pypeec
    from pypeec.lib_mesher import voxel_conflict
    found = []

    def grab(domain_def):
        for a, b in itertools.combinations(list(domain_def), 2):
            n = len(np.intersect1d(domain_def[a], domain_def[b]))
            if n:
                found.append((a, b, n))
    orig = voxel_conflict._get_resolution
    voxel_conflict._get_resolution = grab
    try:
        pypeec.run_mesher_data(case.geometry)
    except Exception:                                                     # noqa: BLE001
        pass
    finally:
        voxel_conflict._get_resolution = orig
    label = {c["dom"]: f"component {c['name']}" for c in case.components}
    label.update({d: f"net {n}" for n, ds in case.net_domains.items() for d in ds})
    label.update({f"term{k}": f"terminal {t.get('label', t.get('name'))}" for k, t in enumerate(case.terminals)})
    return "; ".join(f"{label.get(a, a)} and {label.get(b, b)} ({n} cells)" for a, b, n in found[:8])


CROP_GRID = True     # shrink the grid to the copper that is kept (tests set False to compare)


def _crop_grid(vox: dict, dom: dict, nx: int, ny: int, nz: int, case: PeecCase) -> tuple[int, int]:
    """Shrink the grid in x and y to the voxels still in use (after floating copper was dropped).

    PyPEEC's FFT works on the whole grid (2 nx x 2 ny x 2 nz), empty cells included, so the copper of the
    meshed nets that no terminal reaches still set the run time and memory although it was left out.
    Cropping changes no voxel and no distance between voxels: the result is the same. z is kept (the
    post-processing counts z from the bottom of the stack). Updates vox (n, s, c, domain_def,
    component_def) and dom in place; returns the new (nx, ny)."""
    import numpy as np
    used = [v for v in dom.values() if len(v)]
    if not used:
        return nx, ny
    allv = np.concatenate(used)
    ix, iy = allv % nx, (allv // nx) % ny
    x0, x1 = max(0, int(ix.min()) - 1), min(nx - 1, int(ix.max()) + 1)      # one empty cell of margin
    y0, y1 = max(0, int(iy.min()) - 1), min(ny - 1, int(iy.max()) + 1)
    nx2, ny2 = x1 - x0 + 1, y1 - y0 + 1
    if nx2 * ny2 >= 0.95 * nx * ny:
        return nx, ny

    def remap(idx):
        idx = np.asarray(idx, dtype=np.int64)
        jx, jy, jz = idx % nx, (idx // nx) % ny, idx // (nx * ny)
        inside = (jx >= x0) & (jx <= x1) & (jy >= y0) & (jy <= y1)
        return ((jx - x0) + nx2 * (jy - y0) + nx2 * ny2 * jz)[inside]

    for k in list(dom):
        dom[k] = remap(dom[k])
    vox["domain_def"] = {k: v for k, v in dom.items()}
    if "component_def" in vox:                       # PyPEEC checks every connected group has a source
        comps = [remap(c) for c in vox["component_def"]]
        vox["component_def"] = [c for c in comps if len(c)]
    d = np.asarray(vox["d"], float)
    c = np.asarray(vox["c"], float)
    org = c - np.array([nx, ny, nz]) * d / 2.0
    lo = org + np.array([x0, y0, 0]) * d
    n2 = np.array([nx2, ny2, nz])
    vox["n"] = n2
    vox["s"] = n2 * d
    vox["c"] = lo + n2 * d / 2.0
    case.grid["cropped_from"] = [nx, ny]
    case.notes.append(f"Grid cropped to the copper that carries current: {nx} x {ny} -> {nx2} x {ny2} cells in "
                      f"the board plane ({nx * ny / (nx2 * ny2):.1f}x fewer grid cells; same result, less time "
                      f"and memory).")
    return nx2, ny2


def mesh_case(case: PeecCase):
    """Voxelize; drop copper not connected to any terminal; check that nets stayed separate and every
    net's terminals are connected; set the via resistivity from the voxel counts. Returns the PyPEEC
    voxel data (and updates case.problem / case.notes / case.grid in place)."""
    import numpy as np
    import pypeec
    from scipy import ndimage

    try:
        vox = pypeec.run_mesher_data(case.geometry)
    except Exception as exc:                                              # noqa: BLE001
        who = _conflict_names(case) if "unique" in str(exc) else ""
        raise PeecBuildError(f"PyPEEC could not voxelize the board: {exc}"
                             + (f"\nThese share grid cells: {who}." if who else "")
                             + "\n(Two different nets that overlap at this cell size: use a smaller cell. Two "
                               "component blocks: check the parts' pads.)") from exc
    nx, ny, nz = (int(v) for v in vox["n"])
    dom = {k: np.asarray(v, dtype=np.int64) for k, v in vox["domain_def"].items()}

    # voxel index = ix + nx*iy + nx*ny*iz
    grid = np.zeros(nx * ny * nz, dtype=np.int32)
    order = list(dom)
    comp_doms = {c["dom"] for c in case.components}
    for i, name in enumerate(order, 1):
        grid[dom[name]] = i
    copper_only = grid.copy()
    for name in comp_doms:
        copper_only[dom.get(name, [])] = 0
    labels, n_lab = ndimage.label(copper_only.reshape(nz, ny, nx) > 0)    # face connectivity, as PyPEEC
    labels = labels.ravel()
    if comp_doms:                                       # what is connected through components too
        labels_all = ndimage.label(grid.reshape(nz, ny, nx) > 0)[0].ravel()
    else:
        labels_all = labels

    term = [t["name"] for t in case.terminals]
    missing = [t for t in term if len(dom.get(t, [])) == 0]
    missing += [c["name"] for c in case.components if len(dom.get(c["dom"], [])) == 0]
    if missing:
        raise PeecBuildError(f"Terminal(s) / component(s) {missing} have no voxel at this cell size: use a "
                             f"smaller cell.")
    comp_of_term = {t: set(np.unique(labels[dom[t]]).tolist()) for t in term}
    live_all = set().union(*(set(np.unique(labels_all[dom[t]]).tolist()) for t in term))
    if case.mode == "op":
        ref_groups = set().union(*(set(np.unique(labels_all[dom[t["name"]]]).tolist())
                                   for t in case.terminals if t["reference"]))
        orphan = [t.get("label", t["name"]) for t in case.terminals if not t["reference"]
                  and not set(np.unique(labels_all[dom[t["name"]]]).tolist()) <= ref_groups]
        if orphan:
            raise PeecBuildError(f"Drive terminal(s) {orphan} are on copper that no reference terminal reaches "
                                 f"(through copper or components): add a reference there.")

    # nets must not have merged, and each net's terminals must be joined by copper
    owner: dict = {}
    for net, doms in case.net_domains.items():
        comps = set()
        for t in (d for d in doms if d in comp_of_term):
            comps |= comp_of_term[t]
        if len(comps) > 1 and case.mode == "ports":
            raise PeecBuildError(
                f"On net '{net}' the terminals are not all connected by copper at a "
                f"{case.grid['dx_mm']:g} mm cell (a trace or neck narrower than the cell breaks up, or the "
                f"ports are on copper that is not joined in the model: check vias / pour nets). "
                f"Use a smaller cell.")
        for c in comps:
            if c in owner and owner[c] != net:
                raise PeecBuildError(
                    f"Nets '{owner[c]}' and '{net}' touch on the {case.grid['dx_mm']:g} mm grid (their clearance "
                    f"is smaller than one cell), which would short them. Use a cell no larger than the smallest "
                    f"clearance between these nets.")
            owner[c] = net

    dropped = 0
    for name in order:
        keep = np.isin(labels_all[dom[name]], list(live_all))
        dropped += int((~keep).sum())
        dom[name] = dom[name][keep]
    if dropped:
        case.notes.append(f"{dropped} voxels of copper not connected to any port terminal were left out "
                          f"(floating copper has no defined potential).")
    if CROP_GRID:
        nx, ny = _crop_grid(vox, dom, nx, ny, nz, case)
    if case.mode == "op":
        # A reference terminal is a 0 V voltage source tied to EVERY voxel of its spot through a tiny
        # impedance. At AC the spot's voxels sit at slightly different induced potentials, and those stiff
        # links then carry circulating currents whose loss is real power taken from the source (measured:
        # 5 % of the copper loss on XR800 at 0.25 mm). One voxel per pad has no loop: keep the voxel nearest
        # to each clicked point, the rest of the spot joins the pad's lead.
        cen = np.asarray(vox["c"], float)
        dd = np.asarray(vox["d"], float)
        org = cen - np.array([nx, ny, nz]) * dd / 2.0
        for t in case.terminals:
            idx = dom.get(t["name"])
            lead = "lead" + t["name"][4:]
            if not t["reference"] or idx is None or len(idx) <= len(t["points"]) or lead not in dom:
                continue
            ix, iy, iz = idx % nx, (idx // nx) % ny, idx // (nx * ny)
            xs = (org[0] + (ix + 0.5) * dd[0]) * 1e3
            ys = (org[1] + (iy + 0.5) * dd[1]) * 1e3
            keep = set()
            for px, py in t["points"]:
                r2 = (xs - px) ** 2 + (ys - py) ** 2 - 1e-9 * iz      # nearest; ties -> the upper voxel
                keep.add(int(np.argmin(r2)))
            sel = np.zeros(len(idx), bool)
            sel[list(keep)] = True
            dom[lead] = np.concatenate([dom[lead], idx[~sel]])
            dom[t["name"]] = idx[sel]
    for name in list(dom):
        if len(dom[name]) == 0 and name.startswith("lead"):     # a pad no larger than its source spot
            del dom[name]
            for doms in case.net_domains.values():
                if name in doms:
                    doms.remove(name)
            lead_def = case.problem["material_def"].get("lead")
            if lead_def and name in lead_def["domain_list"]:
                lead_def["domain_list"].remove(name)
                if not lead_def["domain_list"]:
                    del case.problem["material_def"]["lead"]
                    for sw in case.problem["sweep_solver"].values():
                        sw["param"]["material_val"].pop("lead", None)
            continue
        if len(dom[name]) == 0:
            raise PeecBuildError(f"Domain '{name}' is empty after voxelization: use a smaller cell.")
    vox["domain_def"] = {k: v for k, v in dom.items()}

    # via columns: resistivity so that the column has the DC resistance of the real plated barrels
    dx, dy = float(vox["d"][0]), float(vox["d"][1])
    for vd in case.via_domains:
        idx = dom[vd]
        iz = idx // (nx * ny)
        per_level = np.bincount(iz).astype(float)
        a_col = float(np.median(per_level[per_level > 0])) * dx * dy      # column area per z-level, all vias
        factor = a_col / case.via_barrel_area_m2[vd]
        for sw in case.problem["sweep_solver"].values():
            sw["param"]["material_val"][f"mat_{vd}"] = {"rho_re": getattr(case, "rho_cu", RHO_CU) * factor,
                                                         "rho_im": 0.0}
        case.grid.setdefault("via_rho_factor", {})[vd] = factor
    # component blocks: geometry factor A / l along the axis, the block's own inductance, rho(f) per sweep
    from .components import block_inductance, block_rho, impedance, part_freq
    dz = float(vox["d"][2])
    for c in case.components:
        idx = dom[c["dom"]]
        ix, iy, iz = idx % nx, (idx // nx) % ny, idx // (nx * ny)
        along, across = (ix, iy) if c["axis"] == 0 else (iy, ix)
        d_al, d_ac = (dx, dy) if c["axis"] == 0 else (dy, dx)
        # The block outline reaches half a cell into the pads so that it touches the solder; where a
        # rounded pad corner leaves voxels free, a sliver of block survives BESIDE the solder (in
        # parallel, not in series). Drop every slice that is not a full cross-section (measured on C-par:
        # a 2-voxel end slice made the series formula halve rho, and those caps took 30 % too much current).
        pos_al, n_s = np.unique(along, return_counts=True)
        full = pos_al[n_s >= 0.6 * n_s.max()]
        keep = np.isin(along, full)
        if not keep.all():
            idx = idx[keep]
            dom[c["dom"]] = idx
            vox["domain_def"][c["dom"]] = idx
            ix, iy, iz = idx % nx, (idx // nx) % ny, idx // (nx * ny)
            along, across = (ix, iy) if c["axis"] == 0 else (iy, ix)
        # slices across the axis in series: R = rho * sum(d_al / (n_s * d_ac * dz)) -> rho = Z * k_geom
        _, n_s = np.unique(along, return_counts=True)
        k_geom = 1.0 / float(np.sum(d_al / (n_s * d_ac * dz)))
        n_z = len(np.unique(iz))
        length = len(n_s) * d_al
        width = float(np.median(n_s)) / n_z * d_ac
        l_blk = block_inductance(length, width, n_z * dz) if c.get("subtract_l", True) else 0.0
        c.update(k_geom=k_geom, l_block=l_blk, block_mm=[length * 1e3, width * 1e3], n_vox=int(len(idx)),
                 slice_counts=[int(v) for v in n_s])
        harm = case.harmonics or []
        for name, sw in case.problem["sweep_solver"].items():
            f = sw["param"]["freq"]
            fz = part_freq(harm[int(name[1:])]) if name.startswith("h") and int(name[1:]) < len(harm) else f
            sw["param"]["material_val"][f"mat_{c['dom']}"] = block_rho(impedance(c["model"], fz), c["axis"],
                                                                        k_geom, l_blk, f)
    n_used = int(sum(len(v) for v in dom.values()))
    case.grid.update(nx=nx, ny=ny, nz=nz, cells=nx * ny * nz, used=n_used)
    if getattr(case, "temp_map", None):
        from .temp_map import apply
        apply(case, vox, vox["domain_def"], log=lambda m: print(m, flush=True))
    if case.grid.get("fast_z"):
        apply_fast_z(case, vox)
    return vox


def level_scale(case: PeecCase, nz: int):
    """Per z level (0 = the stack bottom): the in-plane resistivity scale k of the fast z grid (1 in the
    dielectric; the part layers take their side's outer copper)."""
    import numpy as np
    layers = case.grid["layers"]                       # top -> bottom: [tag, n, meshed mm, wanted mm]
    kz = (case.grid.get("fast_z") or {}).get("k", {})
    cu_tags = [L[0] for L in layers if L[0].startswith("cu")]
    out = []
    for tag, n, _m, _w in reversed(layers):
        if tag.startswith("cu"):
            k = kz.get(tag, 1.0)
        elif tag.startswith("cmpT"):
            k = kz.get(cu_tags[0], 1.0) if cu_tags else 1.0
        elif tag.startswith("cmpB"):
            k = kz.get(cu_tags[-1], 1.0) if cu_tags else 1.0
        else:
            k = 1.0
        out += [k] * int(n)
    out = np.asarray(out[:nz] + [1.0] * max(0, nz - len(out)), float)
    return out


def apply_fast_z(case: PeecCase, vox: dict) -> None:
    """Fast z grid (PeecSettings.fast_z): copper, terminal and lead voxels get their resistivity per voxel and
    direction, x k in the board plane and / k across it (k = cell height / copper thickness of the voxel's
    layer), on top of the temperature map when there is one. The arrays go into vox["_tmap"] and into the
    problem at the solve (temp_map.inject)."""
    import numpy as np
    md = case.problem["material_def"]
    n = np.asarray(vox["n"], np.int64)
    klev = level_scale(case, int(n[2]))
    if np.allclose(klev, 1.0):
        return
    dom = vox["domain_def"]
    tmap = vox.setdefault("_tmap", {})
    sweeps = list(case.problem["sweep_solver"].values())
    for mat in ("copper", "terminal", "lead"):
        if mat not in md:
            continue
        idx = np.concatenate([np.asarray(dom[k], np.int64) for k in md[mat]["domain_list"]])
        k = klev[idx // (n[0] * n[1])]
        scale = np.stack([k, k, 1.0 / k], 1)
        if mat in tmap:
            base = np.asarray(tmap[mat], float)
            base = base[:, 0] if base.ndim == 2 else base
        else:
            vals = {float(sw["param"]["material_val"][mat]["rho_re"]) for sw in sweeps}
            if len(vals) != 1:
                raise PeecBuildError(f"fast z grid: the '{mat}' resistivity differs between the sweeps")
            base = np.full(len(idx), vals.pop())
        tmap[mat] = base[:, None] * scale
        md[mat]["var_type"] = "distributed"
        md[mat]["orientation_type"] = "anisotropic"
        for sw in sweeps:
            sw["param"]["material_val"][mat] = {"rho_re": [], "rho_im": []}


# ------------------------------------------------------------------------------------------ solve / post

def default_tolerance(n_jobs: int = 0) -> dict:
    return {
        "parallel_sweep": {"n_jobs": n_jobs, "n_threads": None},
        "integral_simplify": 20.0,
        "biot_savart": "face",
        "dense_options": {"method": "fft", "split": True,
                          "fft_options": {"library": "SciPy", "scipy_worker": -1, "fftw_thread": -1,
                                          "fftw_cache": True, "fftw_timeout": 100.0, "fftw_byte_align": 16}},
        "factorization_options": {"schur": True, "library": "SuperLU",
                                  "pyamg_options": {"tol": 1e-6, "solver": "root", "krylov": None},
                                  "pardiso_options": {"thread_pardiso": -1, "thread_mkl": -1}},
        "solver_options": {
            "coupling": "direct",
            "status_options": {"ignore_status": False, "ignore_res": True, "rel_tol": 1e-3, "abs_tol": 1e-9},
            "power_options": {"stop": True, "n_min": 4, "n_cmp": 3, "rel_tol": 1e-5, "abs_tol": 1e-12},
            # 1e-4 instead of PyPEEC's 1e-6: measured on the test board, half the solver passes and the
            # impedance changes in the 5th digit (72.7093 vs 72.7103 mOhm); 1e-3 moved it by 0.2 %.
            # n_inner 100 (PyPEEC default 20): at 100 MHz with 3 voxels through the copper, GMRES restarted
            # every 20 passes stagnated (not converged after 420 passes); restarted every 100 it converged
            # in 221 passes. Same impedance as GCROT and a 300-pass restart (to 5 digits).
            "direct_options": {"solver": "gmres", "rel_tol": 1e-4, "abs_tol": 1e-12, "n_inner": 100, "n_outer": 10},
            "segregated_options": {
                "rel_tol": 1e-6, "abs_tol": 1e-12, "relax_electric": 1.0, "relax_magnetic": 1.0,
                "n_min": 2, "n_max": 20,
                "iter_electric_options": {"solver": "gmres", "rel_tol": 1e-6, "abs_tol": 1e-12,
                                          "n_inner": 20, "n_outer": 20},
                "iter_magnetic_options": {"solver": "gmres", "rel_tol": 1e-6, "abs_tol": 1e-12,
                                          "n_inner": 20, "n_outer": 20}}},
        "condition_options": {"check": True, "tolerance_electric": 1e15, "tolerance_magnetic": 1e15,
                              "norm_options": {"t_accuracy": 2, "n_iter_max": 25}},
    }


def solve_case(case: PeecCase, vox, n_jobs: int = 0, checkpoint_dir: str = None, log=print):
    """Solve every sweep. With checkpoint_dir, each sweep is written there (sweep_<tag>.pkl.gz) the moment
    it finishes, and sweeps already there are not solved again: a run that was stopped, ran out of memory
    or crashed resumes where it was. The caller makes sure the directory belongs to the same case."""
    import pypeec
    tol = default_tolerance(n_jobs)

    def plain():                                      # PyPEEC's own entry: per-voxel values as lists
        from .temp_map import inject
        tm = vox.get("_tmap")
        v = {k: x for k, x in vox.items() if k != "_tmap"}
        if not tm:
            return pypeec.run_solver_data(v, case.problem, tol)
        import copy
        return pypeec.run_solver_data(v, inject(copy.deepcopy(case.problem), {k: a.tolist() for k, a in tm.items()}), tol)
    if not checkpoint_dir:
        return plain()
    try:
        from pypeec.run import solver as S
        needed = (S._run_solver_init, S._run_solver_sweep, S._run_assemble_solution, S.check_data_format)
    except (ImportError, AttributeError):
        log("PEEC-RUN : this PyPEEC version has no per-sweep hook: solving without checkpoints")
        return plain()
    if any(sw.get("init") for sw in case.problem["sweep_solver"].values()):
        return plain()                                                # chained sweeps: no checkpoints
    import copy
    import gzip
    import pickle
    os.makedirs(checkpoint_dir, exist_ok=True)

    def path(tag):
        return os.path.join(checkpoint_dir, f"sweep_{tag}.pkl.gz")
    from .temp_map import inject
    tmap = vox.get("_tmap")
    vox = {k: v for k, v in vox.items() if k != "_tmap"}
    problem = copy.deepcopy(case.problem)
    S.check_data_format.check_data_problem(problem)
    S.check_data_format.check_data_tolerance(tol)
    problem = inject(problem, tmap)                  # per-voxel resistivity (electro-thermal), after the check
    data_solver = {**copy.deepcopy(tol), **copy.deepcopy(vox), **problem}
    data_init, data_internal, sweep_solver, parallel_sweep = S._run_solver_init(data_solver)
    done = {}
    for tag in sweep_solver:
        if os.path.exists(path(tag)):
            try:
                with gzip.open(path(tag), "rb") as fh:
                    done[tag] = pickle.load(fh)
                log(f"PEEC-RUN : sweep / {tag} : exit (from the checkpoint)")
            except Exception:                                          # noqa: BLE001  half-written: solve again
                done.pop(tag, None)
    todo = [t for t in sweep_solver if t not in done]
    if done:
        log(f"PEEC-RUN : resuming: {len(done)} of {len(sweep_solver)} frequencies already solved, {len(todo)} to go")

    def keep(tag, data):
        tmp = path(tag) + ".part"
        with gzip.open(tmp, "wb", compresslevel=1) as fh:
            pickle.dump(data, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path(tag))                     # whole file or none
        done[tag] = data

    def one(tag, param):
        with S.LOGGER.BlockTimer("sweep / %s" % tag):
            data_sweep, _sol = S._run_solver_sweep(data_solver, data_internal, param, None)
        return tag, data_sweep

    params = {t: sweep_solver[t]["param"] for t in todo}
    nj = parallel_sweep["n_jobs"]
    if todo and nj == 0:
        for t in todo:
            keep(*one(t, params[t]))
    elif todo:
        import joblib
        import scilogger
        g_ts, g_lv = scilogger.get_global()

        def one_job(tag, param):
            scilogger.set_global(g_ts, g_lv)
            return one(tag, param)
        with joblib.parallel_config(backend="loky", n_jobs=nj, inner_max_num_threads=parallel_sweep["n_threads"]):
            for tag, data in joblib.Parallel(return_as="generator_unordered")(
                    joblib.delayed(one_job)(t, params[t]) for t in todo):
                keep(tag, data)
    return S._run_assemble_solution(data_init, {t: done[t] for t in sweep_solver})


def impedance_matrices(case: PeecCase, solution):
    """(freqs, [N x N complex port matrices]); raises if a sweep did not converge.

    Each excitation puts 1 V on one terminal and 0 V on all the others (every terminal pad is an
    equipotential, at every frequency). The terminal voltages V (relative to the net's reference
    terminal) and the terminal currents I of all excitations are related by V = Zt * I, so
    Zt = V * inv(I) over the non-reference terminals; the port matrix follows by superposition."""
    import numpy as np
    names = [t["name"] for t in case.terminals]
    exc = list(case.excitations)
    ref_of = {k: next(i for i, r in enumerate(case.terminals) if r["net"] == t["net"] and r["reference"])
              for k, t in enumerate(case.terminals)}
    pos = {k: i for i, k in enumerate(exc)}
    mats, bad = [], []
    for fi, _f in enumerate(case.freqs):
        vm = np.zeros((len(exc), len(exc)), dtype=complex)
        im = np.zeros((len(exc), len(exc)), dtype=complex)
        for e in exc:
            sw = solution["data_sweep"][f"f{fi:03d}_e{e}"]
            if not sw.get("solution_ok", True):
                bad.append(f"f{fi:03d}_e{e}")
            val = sw["source_values"]
            for k in exc:
                vm[pos[k], pos[e]] = complex(val[names[k]]["V"]) - complex(val[names[ref_of[k]]]["V"])
                im[pos[k], pos[e]] = complex(val[names[k]]["I"])          # current the source feeds into the pad
        zt_red = vm @ np.linalg.inv(im)

        def zt(a, b):
            return zt_red[pos[a], pos[b]] if a in pos and b in pos else 0.0

        n = len(case.ports)
        z = np.zeros((n, n), dtype=complex)
        for i, (ai, bi) in enumerate(case.ports):
            for j, (aj, bj) in enumerate(case.ports):
                z[i, j] = zt(ai, aj) - zt(ai, bj) - zt(bi, aj) + zt(bi, bj)
        mats.append(z)
    if bad:
        raise PeecBuildError(f"PyPEEC did not converge for {len(bad)} sweep(s): {', '.join(bad[:6])} ...")
    return list(case.freqs), mats


def write_zc_mat(path: str, port_names, freqs, mats) -> None:
    """The text format FastHenry writes (and spice_gen.parse_zc_mat reads)."""
    n = len(port_names)
    with open(path, "w") as fh:
        for i in range(n, 0, -1):
            fh.write(f"Row {i}:  {port_names[i - 1]}_A  to  {port_names[i - 1]}_B\n")
        for f, z in zip(freqs, mats):
            fh.write(f"Impedance matrix for frequency = {f:.9g} {n} x {n}\n")
            for i in range(n):
                fh.write(" ".join(f"{z[i, j].real:16.9g} {z[i, j].imag:+16.9g}j" for j in range(n)) + " \n")
