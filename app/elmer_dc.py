"""DC resistance (and via current sharing) of PCB copper nets with Elmer FEM.

Step 1 of an Elmer-based alternative to FastHenry for R/L extraction: the DC
limit needs no air box and no skin-depth mesh -- only the copper itself, so it
is cheap, and it works on the TRUE copper shapes (real pour polygons, plated via
barrels) rather than FastHenry's bounding-rectangle plane approximation.

Method (validated on a straight bar against R = L/(sigma*w*t) to 6 digits):
  * each net's copper (traces, pads, pours, via barrels) is fused into one
    conductor volume; different nets are separate, disconnected volumes;
  * each edge-port terminal becomes a CONTACT: the footprint of the pad under the
    port point, on the board's outer face (an equipotential component lead, not
    a mathematical point, which would give a log-divergent spreading resistance);
  * one Elmer StatCurrentSolve per "run": port A contact at 1 V, port B contact
    at 0 V, every other contact left insulating (= FastHenry's "other ports
    open"), current = SaveScalars "diffusive flux" (integral of sigma*grad(phi).n)
    over a contact, R = 1 V / I. At most one port per net is active in a run, so
    the common one-port-per-net case is a single solve;
  * the flux through A and B must balance; the imbalance is reported as a
    quality check.

Elmer 9.0 (the installed release) does not implement StatCurrentSolve's
"Calculate Conductivity Matrix" (that exists only in newer sources), which is
why the potential-plus-flux route is used instead of a constraint-mode matrix.
"""
from __future__ import annotations

import math
import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from .model import BoardModel
from .elmer_gen import (
    _via_z,
    MM, ElmerBuildError, ElmerWarning, _copper_layers, _layer_z, _feature_solid,
    _ring_to_loop, _dedupe_consecutive, _add_rect_solid,
)

COPPER_SIGMA_S_PER_M = 5.8e7
VIA_PLATING_MM = 0.025          # barrel wall thickness (typical 1 oz plating)
CONTACT_FALLBACK_R_MM = 0.3     # contact disc used when no pad lies under a port point
DC_MESH_SIZE_MM = 0.1      # within ~0.3% of a 0.07 mm mesh on the test board
DC_POLY_SIMPLIFY_MM = 0.005
MIN_ELEMENT_QUALITY = 1e-3


class _BadMesh(Exception):
    def __init__(self, quality):
        super().__init__(f"worst element quality {quality:.2e}")
        self.quality = quality


@dataclass
class DCTerminal:
    label: str
    net: str
    x: float
    y: float
    is_high: bool               # True = 1 V (port A), False = 0 V (port B)
    surface_tags: list = field(default_factory=list)   # gmsh 2D entity tags
    physical_tag: int = 0
    volume_tag: int = 0


@dataclass
class DCPortResult:
    port_name: str
    net: str
    resistance_ohm: float
    current_a: float
    imbalance: float            # |I_A + I_B| / |I_A|, should be ~1e-6 or less
    run: int
    via_currents: dict = field(default_factory=dict)   # via uid -> [A per dielectric, at 1 V port drive]


@dataclass
class DCViaCut:
    via_uid: int
    net: str
    dielectric_index: int
    physical_tag: int
    body: int = 1               # body just BELOW the cut plane: flux is integrated from it


@dataclass
class DCCase:
    out_dir: str
    mesh_name: str
    msh_path: str
    runs: list                  # list[list[(port_name, DCTerminal A, DCTerminal B)]]
    warnings: list
    n_tets: int = 0
    via_cuts: list = field(default_factory=list)      # list[DCViaCut]
    bodies: list = field(default_factory=lambda: [1])


# --------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------

def _point_in_feature(feat, px, py, tol=0.05):
    """Does (px, py) lie inside this pad-like feature's footprint?"""
    if feat.kind == "circle":
        x, y, r = feat.geom
        return math.hypot(px - x, py - y) <= r + tol
    if feat.kind == "rect":
        x, y, w, h, rot = feat.geom
        dx, dy = px - x, py - y
        a = math.radians(rot or 0.0)
        u = dx * math.cos(a) + dy * math.sin(a)
        v = -dx * math.sin(a) + dy * math.cos(a)
        return abs(u) <= w / 2 + tol and abs(v) <= h / 2 + tol
    if feat.kind == "arcpoly":
        import shapely.geometry as sg
        (outline,) = feat.geom
        try:
            poly = sg.Polygon(outline)
            if not poly.is_valid:
                poly = poly.buffer(0)
            return poly.buffer(tol).contains(sg.Point(px, py))
        except Exception:
            return False
    return False


def _find_pad(model: BoardModel, net: str, px: float, py: float, coppers):
    """Pad-like (non-trace, non-zone) feature of `net` under the point, preferring
    the top copper layer, then the bottom. Returns (feature, face_z_mm) or None;
    face_z is the board-OUTER face of that layer (top: z1, bottom: z0)."""
    best = None
    for f in model.features:
        if f.net_name != net or f.is_zone or f.kind == "line":
            continue
        if not _point_in_feature(f, px, py):
            continue
        z0, z1 = _layer_z(model, f.layer, coppers)
        is_top = f.layer.startswith("top")
        face_z = z1 if is_top else z0
        rank = 0 if is_top else 1
        if best is None or rank < best[0]:
            best = (rank, f, face_z)
    return (best[1], best[2]) if best else None


def _footprint_face(occ, feat, face_z_mm, simplify_mm):
    """A flat 2D face (gmsh OCC surface tag) with the pad's footprint at z."""
    z = face_z_mm * MM
    if feat.kind == "circle":
        x, y, r = feat.geom
        return occ.addDisk(x * MM, y * MM, z, r * MM, r * MM)
    if feat.kind == "rect":
        x, y, w, h, rot = feat.geom
        a = math.radians(rot or 0.0)
        pts = []
        for (cx, cy) in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)):
            pts.append((x + cx * math.cos(a) - cy * math.sin(a),
                        y + cx * math.sin(a) + cy * math.cos(a)))
        pts.append(pts[0])
    else:
        import shapely.geometry as sg
        (outline,) = feat.geom
        poly = sg.Polygon(outline)
        if not poly.is_valid:
            poly = poly.buffer(0)
        if simplify_mm > 0:
            poly = poly.simplify(simplify_mm, preserve_topology=True)
        if poly.geom_type == "MultiPolygon":
            poly = max(poly.geoms, key=lambda g: g.area)
        pts = list(poly.exterior.coords)
    loop = _ring_to_loop(occ, pts, z)
    if loop is None:
        return None
    return occ.addPlaneSurface([loop])


def _via_tube(occ, v, z_bot_mm, z_top_mm, plating_mm):
    """Plated barrel: a tube of wall `plating_mm` around the drilled hole."""
    r_in = v.drill_dia / 2
    r_out = r_in + plating_mm
    outer = occ.addCylinder(v.x * MM, v.y * MM, z_bot_mm * MM, 0, 0, (z_top_mm - z_bot_mm) * MM, r_out * MM)
    inner = occ.addCylinder(v.x * MM, v.y * MM, z_bot_mm * MM, 0, 0, (z_top_mm - z_bot_mm) * MM, r_in * MM)
    res, _ = occ.cut([(3, outer)], [(3, inner)])
    return [t for (d, t) in res if d == 3]


# --------------------------------------------------------------------------
# Case builder
# --------------------------------------------------------------------------

def _build_dc_case_once(
    model: BoardModel,
    edge_ports,
    out_dir: str,
    mesh_name: str = "dc",
    mesh_size_mm: float = DC_MESH_SIZE_MM,
    via_plating_mm: float = VIA_PLATING_MM,
    simplify_mm: float = DC_POLY_SIMPLIFY_MM,
    sigma: float = COPPER_SIGMA_S_PER_M,
    zone_mode: str = "polygon",
    contact_mode: str = "pad",
    contact_radius_mm: float = 0.125,
    via_mesh_mm: float = 0.02,
) -> DCCase:
    """Mesh the copper of every net touched by `edge_ports` (Port objects with
    kind == "edge", net_name resolved) and write one .sif per run.

    zone_mode:    "polygon" (true pour outline, default) or "bbox" (bounding
                  rectangle -- what FastHenry's plane element does).
    contact_mode: "pad" (terminal = the whole pad footprint under the port point,
                  default) or "disc" (small disc of `contact_radius_mm` at the
                  point, closer to FastHenry's point node). The two modes are
                  there so the same board can be solved FastHenry-like to see how
                  much of any difference is geometry rather than the solver."""
    try:
        import gmsh
    except ImportError as exc:
        raise ElmerBuildError("The 'gmsh' Python package isn't installed (pip install gmsh).") from exc

    warnings: list[ElmerWarning] = []
    coppers = _copper_layers(model)
    top_z1, bot_z0 = coppers[0].z1, coppers[-1].z0

    ports = [p for p in edge_ports if p.kind == "edge" and len(p.points) >= 2 and p.net_name]
    if not ports:
        raise ElmerBuildError("No edge ports with a resolved net -- define edge ports first.")
    nets = list(dict.fromkeys(p.net_name for p in ports))

    # runs: at most one port per net in each run
    runs_ports: list[list] = []
    per_net_count: dict = {}
    for p in ports:
        k = per_net_count.get(p.net_name, 0)
        per_net_count[p.net_name] = k + 1
        while len(runs_ports) <= k:
            runs_ports.append([])
        runs_ports[k].append(p)

    gmsh.initialize()
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add(mesh_name)
        occ = gmsh.model.occ

        # ---- 1. per-net conductor volume ---------------------------------
        net_volumes: dict = {}
        for net in nets:
            solids = []
            for f in [f for f in model.features if f.net_name == net]:
                z0f, z1f = _layer_z(model, f.layer, coppers)
                if zone_mode == "bbox" and f.is_zone and f.kind == "arcpoly":
                    (outline,) = f.geom
                    xs = [q[0] for q in outline]; ys = [q[1] for q in outline]
                    tags = [_add_rect_solid(occ, (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2,
                                            max(xs) - min(xs), max(ys) - min(ys), 0.0, z0f, z1f)]
                else:
                    tags = _feature_solid(occ, f, z0f, z1f, simplify_mm=simplify_mm)
                if tags:
                    solids.extend(tags)
                else:
                    warnings.append(ElmerWarning(
                        f"Net '{net}': a {f.kind} feature (uid {f.uid}) on {f.layer} could not be "
                        f"built and was skipped."))
            for v in [v for v in model.vias if v.net_name == net and v.is_plated]:
                vz0, vz1 = _via_z(v, coppers)                    # blind/buried: its own layer pair
                solids.extend(_via_tube(occ, v, vz0, vz1, via_plating_mm))
            if not solids:
                raise ElmerBuildError(f"Net '{net}' has no copper geometry.")
            if len(solids) > 1:
                res, _ = occ.fuse([(3, solids[0])], [(3, t) for t in solids[1:]])
                net_volumes[net] = [t for (d, t) in res if d == 3]
            else:
                net_volumes[net] = solids

        # ---- 2. contact patches ------------------------------------------
        terminals: list[DCTerminal] = []
        patches: list[tuple[DCTerminal, int]] = []
        port_terms: dict = {}
        for p in ports:
            pair = []
            for is_high, (px, py) in ((True, p.points[0]), (False, p.points[1])):
                term = DCTerminal(label=f"{p.name}_{'A' if is_high else 'B'}", net=p.net_name,
                                  x=px, y=py, is_high=is_high)
                hit = _find_pad(model, p.net_name, px, py, coppers)
                face = None
                if contact_mode == "disc":
                    fz = hit[1] if hit is not None else top_z1
                    face = occ.addDisk(px * MM, py * MM, fz * MM,
                                        contact_radius_mm * MM, contact_radius_mm * MM)
                elif hit is not None:
                    face = _footprint_face(occ, hit[0], hit[1], simplify_mm)
                if face is None:
                    warnings.append(ElmerWarning(
                        f"Port '{p.name}' terminal {'A' if is_high else 'B'} at ({px:.3f}, {py:.3f}): no pad "
                        f"footprint found on net '{p.net_name}' -- using a {CONTACT_FALLBACK_R_MM} mm disc "
                        f"on the top face; the spreading resistance around it depends on that size."))
                    face = occ.addDisk(px * MM, py * MM, top_z1 * MM,
                                        CONTACT_FALLBACK_R_MM * MM, CONTACT_FALLBACK_R_MM * MM)
                patches.append((term, face))
                terminals.append(term)
                pair.append(term)
            port_terms[p.name] = (p, pair[0], pair[1])

        # Mid-dielectric CUT PLANES. Each plane spans the board, so it slices exactly the
        # via barrels (the only copper in a dielectric) and thereby splits every net
        # into an upper and a lower body glued along the barrel cross-sections. That
        # gives consistent flux orientation: SaveScalars integrates sigma*grad(phi).n
        # with the outward normal of ONE chosen parent body ("Flux Integrate Body"), so
        # if both sides were the same body each triangle could pick either side and
        # the signs would partly cancel (barrel currents came out 3-5x too small in a
        # first version that cut each barrel separately inside one connected volume).
        dielectrics = [l for l in model.stackup if l.kind == "dielectric"]
        active_vias = [v for v in model.vias if v.net_name in nets and v.is_plated]
        cut_planes: list = []           # (dielectric_index, z_mm, surface tag)
        if active_vias:
            bx0, by0, bx1, by1 = model.bounds()
            for k, dl in enumerate(dielectrics):
                zmid = (dl.z0 + dl.z1) / 2
                cut_planes.append((k, zmid, occ.addRectangle(
                    (bx0 - 1) * MM, (by0 - 1) * MM, zmid * MM, (bx1 - bx0 + 2) * MM, (by1 - by0 + 2) * MM)))

        # ---- 3. split the volume faces along the contact outlines ---------
        vol_dimtags = [(3, t) for net in nets for t in net_volumes[net]]
        patch_dimtags = [(2, f) for (_t, f) in patches]
        plane_dimtags = [(2, t) for (_k, _z, t) in cut_planes]
        out, out_map = occ.fragment(vol_dimtags, patch_dimtags + plane_dimtags)
        occ.synchronize()
        for i, (term, _f) in enumerate(patches):
            mapped = out_map[len(vol_dimtags) + i]
            term.surface_tags = [t for (d, t) in mapped if d == 2]
        plane_pieces: list = []         # (dielectric_index, z_mm, [final surface tags])
        pos = len(vol_dimtags) + len(patches)
        for (k, zmid, _t) in cut_planes:
            plane_pieces.append((k, zmid, [t for (d, t) in out_map[pos] if d == 2]))
            pos += 1
        final_volumes = [t for (d, t) in gmsh.model.getEntities(3)]

        # keep only patch pieces that really are part of a conductor boundary
        boundary_faces = set()
        face_volumes: dict = {}
        for vt in final_volumes:
            for (d, t) in gmsh.model.getBoundary([(3, vt)], oriented=False):
                boundary_faces.add(t)
                face_volumes.setdefault(t, []).append(vt)
        # Two volumes are ONE conductor if they share a face (a via barrel cut in
        # half by its internal cross-section is two volumes glued along that face).
        parent = {vt: vt for vt in final_volumes}

        def _find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a
        for vols in face_volumes.values():
            for other in vols[1:]:
                parent[_find(other)] = _find(vols[0])
        # Plane pieces outside any copper are free-floating surfaces: delete them.
        dangling = [(2, t) for (_k, _z, tags) in plane_pieces for t in tags if t not in face_volumes]
        if dangling:
            occ.remove(dangling)
            occ.synchronize()
        zcuts = sorted(z * MM for (_k, z, _t) in plane_pieces)
        body_of: dict = {}
        for vt in final_volumes:
            bb = gmsh.model.getBoundingBox(3, vt)
            zc = (bb[2] + bb[5]) / 2
            body_of[vt] = 1 + sum(1 for zz in zcuts if zc > zz)
        bodies = sorted(set(body_of.values()))

        for term in terminals:
            good = [t for t in term.surface_tags if t in boundary_faces]
            if not good:
                raise ElmerBuildError(
                    f"Contact {term.label} did not land on a conductor face (its footprint may not "
                    f"coincide with the copper's outer face).")
            term.surface_tags = good
            up, _down = gmsh.model.getAdjacencies(2, good[0])
            term.volume_tag = _find(int(up[0])) if len(up) else 0

        # A port whose two terminals sit on DIFFERENT conductor pieces would solve to
        # ~zero current (each piece just floats at its own contact's potential) and
        # give a meaningless huge resistance -- say why instead.
        for p in ports:
            _p, ta, tb = port_terms[p.name]
            if ta.volume_tag != tb.volume_tag:
                n_pieces = len({_find(t) for t in final_volumes})
                raise ElmerBuildError(
                    f"Port '{p.name}': its two terminals lie on disconnected copper pieces of net "
                    f"'{p.net_name}' (the model has {n_pieces} separate conductor volumes in total). "
                    f"Usual causes: vias with no net (import the IPC-356 netlist so vias are tied to "
                    f"nets), a pour that doesn't overlap its pads, or a skipped feature.")

        # ---- 4. physical groups -----------------------------------------
        for bdy in bodies:
            gmsh.model.addPhysicalGroup(3, [vt for vt in final_volumes if body_of[vt] == bdy],
                                         tag=bdy, name=f"copper{bdy}")
        tag = 1
        for term in terminals:
            gmsh.model.addPhysicalGroup(2, term.surface_tags, tag=tag, name=term.label)
            term.physical_tag = tag
            tag += 1
        # One physical surface per (via, dielectric): the internal plane pieces that lie
        # inside that barrel's outer radius.
        via_cuts: list[DCViaCut] = []
        cut_surfs: list = []
        for (k, zmid, tags) in plane_pieces:
            per_via: dict = {}
            for t in [t for t in tags if t in face_volumes]:
                bb = gmsh.model.getBoundingBox(2, t)
                cx, cy = (bb[0] + bb[3]) / 2, (bb[1] + bb[4]) / 2
                best = min(active_vias, key=lambda v: math.hypot(cx - v.x * MM, cy - v.y * MM))
                r_out = (best.drill_dia / 2 + via_plating_mm + 0.05) * MM
                if math.hypot(cx - best.x * MM, cy - best.y * MM) <= r_out:
                    per_via.setdefault(best.uid, (best, []))[1].append(t)
            for uid, (v, surfs) in per_via.items():
                gmsh.model.addPhysicalGroup(2, surfs, tag=tag, name=f"via{uid}_d{k}")
                via_cuts.append(DCViaCut(via_uid=uid, net=v.net_name, dielectric_index=k,
                                         physical_tag=tag, body=k + 1))
                cut_surfs.extend(surfs)
                tag += 1

        # ---- 5. mesh: fine near contacts, coarse elsewhere ---------------
        contact_surfs = [t for term in terminals for t in term.surface_tags]
        gmsh.model.mesh.field.add("Distance", 1)
        gmsh.model.mesh.field.setNumbers(1, "SurfacesList", contact_surfs)
        gmsh.model.mesh.field.add("Threshold", 2)
        gmsh.model.mesh.field.setNumber(2, "InField", 1)
        gmsh.model.mesh.field.setNumber(2, "SizeMin", mesh_size_mm * MM / 2)
        gmsh.model.mesh.field.setNumber(2, "SizeMax", mesh_size_mm * MM)
        gmsh.model.mesh.field.setNumber(2, "DistMin", 0.2 * MM)
        gmsh.model.mesh.field.setNumber(2, "DistMax", 1.5 * MM)
        background = 2
        if cut_surfs:
            # The barrel wall is only `via_plating_mm` thick; the current through it is
            # integrated from the solution gradient, which needs elements a fraction of
            # the wall thickness across it (a coarse mesh under-reported barrel current
            # by 3-5x on the test board).
            gmsh.model.mesh.field.add("Distance", 3)
            gmsh.model.mesh.field.setNumbers(3, "SurfacesList", cut_surfs)
            gmsh.model.mesh.field.add("Threshold", 4)
            gmsh.model.mesh.field.setNumber(4, "InField", 3)
            gmsh.model.mesh.field.setNumber(4, "SizeMin", via_mesh_mm * MM)
            gmsh.model.mesh.field.setNumber(4, "SizeMax", mesh_size_mm * MM)
            gmsh.model.mesh.field.setNumber(4, "DistMin", 0.05 * MM)
            gmsh.model.mesh.field.setNumber(4, "DistMax", 0.5 * MM)
            gmsh.model.mesh.field.add("Min", 5)
            gmsh.model.mesh.field.setNumbers(5, "FieldsList", [2, 4])
            background = 5
        gmsh.model.mesh.field.setAsBackgroundMesh(background)
        gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
        gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 0)
        gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 0)
        gmsh.model.mesh.generate(3)
        # Thin copper next to much larger features produces occasional sliver tets;
        # one degenerate element makes Elmer print an ERROR but keep solving, returning
        # a silently wrong potential (seen at a 0.2 mm mesh on the test board), so
        # optimize and then check the worst element quality explicitly.
        gmsh.model.mesh.optimize("Netgen", True)
        etypes, etags, _ = gmsh.model.mesh.getElements(3)
        worst_q = 1.0
        for et, tg in zip(etypes, etags):
            if len(tg):
                q = gmsh.model.mesh.getElementQualities(list(tg), "minSICN")
                worst_q = min(worst_q, float(min(q)))
        if worst_q < MIN_ELEMENT_QUALITY:
            raise _BadMesh(worst_q)

        os.makedirs(out_dir, exist_ok=True)
        msh_path = os.path.join(out_dir, f"{mesh_name}.msh")
        gmsh.write(msh_path)
        n_tets = len(gmsh.model.mesh.getElementsByType(4)[0])
    finally:
        gmsh.finalize()

    # ---- 6. one .sif per run --------------------------------------------
    runs = []
    for r, plist in enumerate(runs_ports):
        entries = [(p.name,) + port_terms[p.name][1:] for p in plist]
        runs.append(entries)
        with open(os.path.join(out_dir, f"run{r}.sif"), "w") as fh:
            active = {a.net for (_n, a, _b) in entries}
            fh.write(build_dc_sif(mesh_name, [(a, b) for (_n, a, b) in entries],
                                   sigma=sigma, scalars_name=f"scalars_run{r}.dat",
                                   via_cuts=[c for c in via_cuts if c.net in active], bodies=bodies))

    return DCCase(out_dir=out_dir, mesh_name=mesh_name, msh_path=msh_path,
                  runs=runs, warnings=warnings, n_tets=n_tets, via_cuts=via_cuts, bodies=bodies)


def build_dc_case(model, edge_ports, out_dir, mesh_size_mm: float = DC_MESH_SIZE_MM, **kwargs) -> DCCase:
    """Same as `_build_dc_case_once`, but a mesh containing a degenerate (zero-volume)
    tetrahedron is discarded and rebuilt 20% finer, up to 4 tries -- one such
    element makes Elmer keep solving but return a silently wrong potential."""
    size = mesh_size_mm
    last = None
    for attempt in range(4):
        try:
            case = _build_dc_case_once(model, edge_ports, out_dir, mesh_size_mm=size, **kwargs)
            if attempt:
                case.warnings.append(ElmerWarning(
                    f"Requested mesh size {mesh_size_mm:g} mm produced a degenerate element; "
                    f"used {size:.3g} mm instead."))
            return case
        except _BadMesh as bad:
            last = bad
            size *= 0.8
    raise ElmerBuildError(f"Could not produce a valid mesh after 4 attempts ({last}).")


def build_dc_sif(mesh_name: str, terminal_pairs, sigma: float, scalars_name: str, via_cuts=(), bodies=(1,)) -> str:
    """Terminal current = sum of the nodal reaction loads over each contact
    ("Calculate Loads" + SaveScalars "boundary sum" of "Potential Loads", one
    operator/mask per contact). The first version integrated the "diffusive
    flux" (sigma*grad(phi).n) over each contact face instead: exact on a bar,
    but on thin skewed PCB elements the gradient integral is NOT conservative near
    the contact edges (flux through A and B disagreed by 50-100%). Nodal loads are
    the actual Dirichlet reactions, so they balance to solver precision."""
    n_bc = 2 * len(terminal_pairs)
    out = [
        "Header", f'  Mesh DB "." "{mesh_name}"', "End", "",
        "Simulation",
        '  Coordinate System = "Cartesian 3D"',
        '  Simulation Type = "Steady State"',
        "  Steady State Max Iterations = 1", "End", "",
    ]
    for bdy in bodies:
        out += [f"Body {bdy}", f'  Name = "copper{bdy}"', "  Equation = 1", "  Material = 1", "End", ""]
    out += [
        "Material 1", f"  Electric Conductivity = {sigma}", "End", "",
        "Equation 1", "  Active Solvers(2) = 1 2", "End", "",
        "Solver 1",
        '  Equation = "Stat Current Solver"',
        '  Procedure = "StatCurrentSolve" "StatCurrentSolver"',
        '  Variable = "Potential"', "  Variable DOFs = 1",
        "  Calculate Loads = Logical True",
        # Direct: the thin-copper / large-domain aspect ratio conditions the system
        # badly enough that an iterative solver stalled on the capacitance meshes.
        '  Linear System Solver = "Direct"', '  Linear System Direct Method = "umfpack"',
        "End", "",
        "Solver 2",
        '  Equation = "SaveScalars"',
        '  Procedure = "SaveData" "SaveScalars"',
        f'  Filename = "{scalars_name}"',
    ]
    for j in range(1, n_bc + 1):
        out += [f'  Variable {j} = "Potential Loads"',
                f'  Operator {j} = "boundary sum"',
                f'  Mask Name {j} = "Save Scalars {j}"']
    # Via barrel currents: gradient flux (sigma*grad(phi).n) through an INTERNAL
    # cross-section. Unlike the contact faces (where that integral was not
    # conservative near the contact edge), the field across a barrel wall far from any
    # contact is smooth; the sum over parallel barrels is checked against the port
    # current by the caller.
    for i in range(len(via_cuts)):
        j = n_bc + 1 + i
        out += [f'  Variable {j} = Potential',
                f'  Operator {j} = "diffusive flux"',
                f'  Coefficient {j} = "Electric Conductivity"',
                f'  Mask Name {j} = "Save Scalars {j}"']
    out += ["End", ""]
    bc = 1
    for (a, b) in terminal_pairs:
        for term in (a, b):
            out += [f"Boundary Condition {bc}",
                    f"  Target Boundaries(1) = {term.physical_tag}",
                    f'  Name = "{term.label}"',
                    f"  Potential = {1.0 if term.is_high else 0.0}",
                    f"  Save Scalars {bc} = Logical True", "End", ""]
            bc += 1
    for c in via_cuts:
        out += [f"Boundary Condition {bc}",
                f"  Target Boundaries(1) = {c.physical_tag}",
                f'  Name = "via{c.via_uid}_d{c.dielectric_index}"',
                f"  Flux Integrate Body = Integer {c.body}",
                f"  Save Scalars {bc} = Logical True", "End", ""]
        bc += 1
    return "\n".join(out)


# --------------------------------------------------------------------------
# Running Elmer and reading results
# --------------------------------------------------------------------------

def run_dc_case(case: DCCase, elmer_bin_dir: str, timeout_s: int = 900) -> list:
    """ElmerGrid + one ElmerSolver per run. Returns list[DCPortResult]."""
    grid = os.path.join(elmer_bin_dir, "ElmerGrid.exe")
    solver = os.path.join(elmer_bin_dir, "ElmerSolver.exe")
    subprocess.run([grid, "14", "2", os.path.basename(case.msh_path)], cwd=case.out_dir,
                   capture_output=True, text=True, timeout=timeout_s)
    results = []
    for r, entries in enumerate(case.runs):
        proc = subprocess.run([solver, f"run{r}.sif"], cwd=case.out_dir,
                              capture_output=True, text=True, timeout=timeout_s)
        if "Degenerate 3D element" in proc.stdout or "Degenerate 3D element" in proc.stderr:
            raise ElmerBuildError(
                "ElmerSolver reported degenerate 3D elements in the mesh, so the solution is not "
                "trustworthy. Re-mesh with a different mesh size.")
        scal = os.path.join(case.out_dir, f"scalars_run{r}.dat")
        if not os.path.isfile(scal):
            raise ElmerBuildError(f"ElmerSolver produced no {os.path.basename(scal)}:\n{proc.stdout[-1500:]}")
        vals = [float(x) for x in open(scal).read().split()]
        names = open(scal + ".names").read()
        # SaveScalars appends "min/max diffusive flux" columns after each flux
        # operator, so column POSITIONS are not simply operator order -- map by name.
        contact_col = {int(m.group(2)): int(m.group(1)) - 1 for m in re.finditer(
            r"(\d+):\s+boundary sum:.*over bc save scalars (\d+)", names)}
        flux_col = {int(m.group(2)): int(m.group(1)) - 1 for m in re.finditer(
            r"(\d+):\s+diffusive flux:.*over bc (\d+)", names)}
        active = {a.net for (_n, a, _b) in entries}
        cut_cols = {}
        j = 2 * len(entries) + 1
        for c in [c for c in case.via_cuts if c.net in active]:
            cut_cols.setdefault(c.net, {}).setdefault(c.via_uid, []).append(abs(vals[flux_col[j]]))
            j += 1
        bc = 1
        for (pname, a, b) in entries:
            ia, ib = vals[contact_col[bc]], vals[contact_col[bc + 1]]
            bc += 2
            cur = abs(ia)
            results.append(DCPortResult(
                port_name=pname, net=a.net,
                resistance_ohm=(1.0 / cur) if cur > 0 else float("inf"),
                current_a=cur, imbalance=abs(ia + ib) / cur if cur > 0 else float("inf"), run=r,
                via_currents=cut_cols.get(a.net, {})))
    return results
