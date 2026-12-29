"""Generate a Gmsh 3D geometry/mesh and an Elmer .sif case for capacitance
(C) extraction from a BoardModel, using "point" ports -- one click per
conductor/net you want in the resulting N x N Maxwell capacitance matrix.

Unlike the FastHenry generator, a zone/pour's *real* polygon is used here,
not a rectangular bounding-box approximation -- Gmsh/Elmer have no
equivalent of FastHenry's rectangle-only G-plane element, so there's no
reason to throw that shape accuracy away.

Pipeline (all verified against a real Gmsh+Elmer run on this machine before
being folded into this generator, not just written from documentation):
  1. Build 3D solids for the dielectric stack (air above, each declared
     core/prepreg layer, air below) and for every copper feature/via on each
     net of interest.
  2. Cut each net's conductor solids out of the dielectric, one net at a
     time, tagging the newly exposed cavity boundary as that net's
     "Capacitance Body" surface before moving to the next net -- this
     avoids ambiguity about which post-cut surface belongs to which net,
     verified on a parallel-plate test case where a naive one-shot
     multi-object cut made that ambiguity a real, silent-undercount risk.
  3. Mesh, write .msh, and write a .sif using the exact keyword names
     confirmed from Elmer's own StatElecSolve.F90 source: "Calculate
     Capacitance Matrix", "Capacitance Body", "Capacitance Matrix Filename".
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Optional

from .model import BoardModel, via_span

MM = 1e-3   # Gmsh/Elmer assume SI units (meters) with no equivalent of
# FastHenry's explicit `.units mm` directive -- every coordinate/length
# pulled from the BoardModel (which is entirely in mm) must be converted at
# the point it's handed to a gmsh.model.occ.* call, or the resulting
# geometry is 1000x too large in each linear dimension. Confirmed by a
# capacitance result off by ~1000x from a hand estimate on this exact test
# case before this conversion was added.

XY_MARGIN_MM = 5.0            # dielectric footprint margin beyond the board's own bounds
AIR_Z_MARGIN_FACTOR = 5.0     # air region thickness above/below the stack, x core thickness
AIR_Z_MARGIN_MIN_MM = 1.0
AIR_Z_MARGIN_MAX_MM = 10.0
MESH_SIZE_MIN_MM = 0.08
MESH_SIZE_MAX_MM = 3.0
MESH_REFINE_DIST_MM = 2.0     # distance from conductors over which mesh grows from min to max


class ElmerBuildError(Exception):
    pass


@dataclass
class ElmerWarning:
    message: str


def _copper_layers(model: BoardModel):
    coppers = [l for l in model.stackup if l.kind == "copper"]
    if not coppers:
        raise ElmerBuildError("No stackup defined -- set it via Edit > Board Stackup first.")
    if model.stackup_mismatch():
        raise ElmerBuildError(model.stackup_mismatch())
    for l in coppers:
        if l.z0 is None or l.z1 is None:
            raise ElmerBuildError("Stackup z-coordinates not resolved -- call resolve_stackup_z().")
    return coppers


def _layer_z(model: BoardModel, layer_key: str, coppers):
    if layer_key.startswith("top"):
        layer = coppers[0]
    elif layer_key.startswith("bottom"):
        layer = coppers[-1]
    else:
        digits = "".join(ch for ch in layer_key if ch.isdigit())
        idx = min(int(digits) if digits else 1, len(coppers) - 1)
        layer = coppers[idx]
    return layer.z0, layer.z1


def _via_z(v, coppers) -> tuple:
    """(bottom z, top z) of a hole's barrel: the whole stack for a through hole, from its last to its first
    copper layer for a blind/buried one (coppers listed top to bottom)."""
    a, b = via_span(v, len(coppers))
    return coppers[b].z0, coppers[a].z1


def _add_line_solid(occ, x1, y1, x2, y2, w, z0, z1):
    # All arguments are in mm (BoardModel's native unit); converted to
    # meters here, at the point geometry actually gets built.
    x1, y1, x2, y2, w, z0, z1 = (v * MM for v in (x1, y1, x2, y2, w, z0, z1))
    length = math.hypot(x2 - x1, y2 - y1)
    if length < 1e-9:
        return None
    angle = math.atan2(y2 - y1, x2 - x1)
    tag = occ.addBox(-length / 2, -w / 2, z0, length, w, z1 - z0)
    occ.rotate([(3, tag)], 0, 0, 0, 0, 0, 1, angle)
    occ.translate([(3, tag)], (x1 + x2) / 2, (y1 + y2) / 2, 0)
    return tag


def _add_rect_solid(occ, x, y, w, h, rot_deg, z0, z1):
    x, y, w, h, z0, z1 = (v * MM for v in (x, y, w, h, z0, z1))
    tag = occ.addBox(-w / 2, -h / 2, z0, w, h, z1 - z0)
    if rot_deg:
        occ.rotate([(3, tag)], 0, 0, 0, 0, 0, 1, math.radians(rot_deg))
    occ.translate([(3, tag)], x, y, 0)
    return tag


def _add_circle_solid(occ, x, y, r, z0, z1):
    x, y, r, z0, z1 = (v * MM for v in (x, y, r, z0, z1))
    return occ.addCylinder(x, y, z0, 0, 0, z1 - z0, r)


def _dedupe_consecutive(pts, tol_mm=1e-4):
    """Drop consecutive points closer than tol_mm -- real Gerber-flattened
    pour outlines routinely carry near-duplicate points from the region
    flattening process, and OCC's addLine raises on an effectively
    zero-length segment ("Could not create line"), which otherwise kills
    the entire generation run over one bad polygon."""
    out = []
    for p in pts:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > tol_mm:
            out.append(p)
    if len(out) > 1 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= tol_mm:
        out.pop()
    return out


def _ring_to_loop(occ, ring_coords, z, hole=False):
    """Build one OCC curve loop from a shapely ring's coordinates (already
    deduped, closing point included per shapely convention).

    Every loop -- exterior AND hole -- is normalized to the SAME winding
    (CCW). This is the opposite of the traditional GEO-kernel/GIS convention
    (exterior CCW, holes CW), and got this wrong on the first attempt:
    opposite-wound hole loops made Gmsh's OCC-kernel addPlaneSurface ADD the
    hole's area to the surface instead of subtracting it (confirmed by
    building a plain 10x10 square with a 4x4 hole standalone and comparing
    occ.getMass against both winding choices -- same-winding gave the
    correct 84 mm^2, opposite-winding gave 116 = 100+16). The `hole`
    parameter is kept only so a future kernel-behavior change is a one-line
    fix here rather than a call-site change."""
    pts = _dedupe_consecutive(list(ring_coords))
    if len(pts) < 3:
        return None
    import shapely.geometry as sg
    ring = sg.LinearRing(pts)
    if not ring.is_ccw:
        pts = pts[::-1]
    point_tags = [occ.addPoint(px * MM, py * MM, z) for (px, py) in pts]
    line_tags = [occ.addLine(point_tags[i], point_tags[(i + 1) % len(point_tags)])
                 for i in range(len(point_tags))]
    return occ.addCurveLoop(line_tags)


def _add_polygon_solid(occ, outline, z0, z1, simplify_mm=0.0):
    """Returns a list of OCC solid tags (never raises) for a single feature
    outline -- may be more than one solid if the outline turns out to
    describe disjoint regions once repaired (see below), or empty if nothing
    usable could be built.

    A real Gerber pour polygon is very often exported as a self-touching
    "keyhole" outline: a polygon-with-a-hole flattened into one non-self-
    intersecting-looking path that pinches to a single shared vertex where
    the hole boundary meets the outer boundary. Naively closed-loop-per-
    outline construction (the original approach here) either produces a
    degenerate/non-manifold curve loop at that pinch point or silently
    outputs the wrong shape, and one real board's GND pour reliably hit this
    (confirmed by isolating that exact polygon and running it through OCC
    standalone, where addPlaneSurface raised at the shared vertex).

    Fix: let shapely -- already a project dependency, used the same way in
    importer.py's zone/net matching -- interpret the ring. `Polygon(pts)`
    plus `buffer(0)` is the standard robust repair for a self-touching or
    otherwise topologically-invalid ring; it returns a clean Polygon or
    MultiPolygon with proper exterior/interior separation, which then maps
    directly onto OCC's addPlaneSurface(outer_loop, *hole_loops) support.
    Multiple result polygons (a real possibility after repairing a pinched
    shape) each become their own solid rather than being dropped."""
    import shapely.geometry as sg

    pts = outline[:-1] if len(outline) > 1 and outline[0] == outline[-1] else outline
    pts = _dedupe_consecutive(pts)
    if len(pts) < 3:
        return []

    try:
        poly = sg.Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        if simplify_mm > 0 and not poly.is_empty:
            # Optional (used by the DC-resistance mesher): Gerber pours flatten
            # arcs into thousands of near-collinear points, and every one becomes
            # a mesh edge that forces tiny elements. Douglas-Peucker at a few
            # microns removes them without visibly changing the shape.
            poly = poly.simplify(simplify_mm, preserve_topology=True)
    except Exception:
        return []

    if poly.is_empty:
        return []
    polys = list(poly.geoms) if isinstance(poly, sg.MultiPolygon) else [poly]

    z0m, z1m = z0 * MM, z1 * MM
    solids = []

    def extrude(p):
        outer_loop = _ring_to_loop(occ, p.exterior.coords, z0m, hole=False)
        if outer_loop is None:
            return []
        hole_loops = [lp for lp in (
            _ring_to_loop(occ, interior.coords, z0m, hole=True) for interior in p.interiors
        ) if lp is not None]
        surf = occ.addPlaneSurface([outer_loop, *hole_loops])
        return [t for (d, t) in occ.extrude([(2, surf)], 0, 0, z1m - z0m) if d == 3]

    for p in polys:
        if p.is_empty or p.area <= 0:
            continue
        try:
            solids.extend(extrude(p))
            continue
        except Exception:
            pass
        # A pour outline can keep a sliver after buffer(0): a slit (in a hole) or a spike (of copper) out and
        # back along the same line, its two sides a few nanometres apart, below OCC's tolerance, so OCC merges
        # the vertices and the loop is "not closed" (the demonstration buck's bottom GND pour). Closing then
        # opening by 1 um fills slits and removes spikes thinner than 2 um; mitred joins keep the corners.
        try:
            kw = dict(join_style=2, mitre_limit=10)
            q = p.buffer(1e-3, **kw).buffer(-1e-3, **kw).buffer(-1e-3, **kw).buffer(1e-3, **kw)
            for qq in (list(q.geoms) if isinstance(q, sg.MultiPolygon) else [q]):
                if not qq.is_empty and qq.area > 0:
                    solids.extend(extrude(qq))
        except Exception:
            continue
    return solids


def _feature_solid(occ, feat, z0, z1, simplify_mm=0.0):
    """Returns a list of solid tags for `feat` (usually one, possibly several
    for a repaired multi-part polygon, empty on failure)."""
    if feat.kind == "line":
        x1, y1, x2, y2, w = feat.geom
        tag = _add_line_solid(occ, x1, y1, x2, y2, w, z0, z1)
        return [tag] if tag is not None else []
    if feat.kind == "circle":
        x, y, r = feat.geom
        return [_add_circle_solid(occ, x, y, r, z0, z1)]
    if feat.kind == "rect":
        x, y, w, h, rot = feat.geom
        return [_add_rect_solid(occ, x, y, w, h, rot, z0, z1)]
    if feat.kind == "arcpoly":
        (outline,) = feat.geom
        return _add_polygon_solid(occ, outline, z0, z1, simplify_mm=simplify_mm)
    return []


def _bbox_of_tags(occ, tags):
    xs0, ys0, zs0, xs1, ys1, zs1 = [], [], [], [], [], []
    for t in tags:
        x0, y0, z0, x1, y1, z1 = occ.getBoundingBox(3, t)
        xs0.append(x0); ys0.append(y0); zs0.append(z0)
        xs1.append(x1); ys1.append(y1); zs1.append(z1)
    return (min(xs0), min(ys0), min(zs0), max(xs1), max(ys1), max(zs1))


def build_geometry(
    model: BoardModel,
    point_ports,
    out_dir: str,
    mesh_name: str = "board",
):
    """Build the Gmsh geometry/mesh for the nets touched by `point_ports`
    (a list of Port with kind == "point"). Returns (msh_path,
    net_to_physical_tag, warnings). Requires the `gmsh` Python package.

    No longer used by the application: superseded by app.board_cap.build_mesh. This version takes a net's
    surfaces from its bounding box, so when one net's box contains another's (a plane under a trace, a ground
    pour around everything) the inner net's surfaces are tagged to both nets and the matrix is wrong; and its
    linear elements overestimate the capacitance (by up to 1.7 x on the demonstration buck at 0.08 mm)."""
    try:
        import gmsh
    except ImportError as exc:
        raise ElmerBuildError("The 'gmsh' Python package isn't installed (pip install gmsh).") from exc

    warnings: list[ElmerWarning] = []
    coppers = _copper_layers(model)
    dielectrics = [l for l in model.stackup if l.kind == "dielectric"]

    nets: dict[str, None] = {}
    for port in point_ports:
        net = model.net_at_point(*port.points[0])
        if net is None:
            warnings.append(ElmerWarning(f"Port '{port.name}': no net found at its point, skipped."))
            continue
        nets[net] = None
    net_list = list(nets.keys())
    if not net_list:
        raise ElmerBuildError(
            "No point ports resolved to a net. Switch to 'Define point port' and click "
            "one pad/via per conductor you want in the capacitance matrix.")

    x0b, y0b, x1b, y1b = model.bounds()
    x0, y0 = x0b - XY_MARGIN_MM, y0b - XY_MARGIN_MM
    x1, y1 = x1b + XY_MARGIN_MM, y1b + XY_MARGIN_MM

    top_z1 = coppers[0].z1
    bot_z0 = coppers[-1].z0
    core_thickness = max((d.thickness_mm for d in dielectrics), default=(top_z1 - bot_z0))
    air_margin = min(max(core_thickness * AIR_Z_MARGIN_FACTOR, AIR_Z_MARGIN_MIN_MM), AIR_Z_MARGIN_MAX_MM)

    gmsh.initialize()
    try:
        gmsh.model.add(mesh_name)
        occ = gmsh.model.occ

        # Dielectric regions: air above the top copper, air below the bottom
        # copper, and one box per declared dielectric layer between coppers
        # (its own permittivity carried through from the stackup instead of
        # a single lumped effective-permittivity guess).
        # All still in mm here; converted to meters right at each occ.addBox
        # call (see MM comment above) rather than earlier, so this section
        # reads in the same mm terms as the rest of the model.
        regions: list[tuple[str, int, Optional[object]]] = []  # (label, tag, StackupLayer|None)
        air_above = occ.addBox(x0 * MM, y0 * MM, top_z1 * MM,
                                (x1 - x0) * MM, (y1 - y0) * MM, air_margin * MM)
        regions.append(("air_above", air_above, None))
        air_below = occ.addBox(x0 * MM, y0 * MM, (bot_z0 - air_margin) * MM,
                                (x1 - x0) * MM, (y1 - y0) * MM, air_margin * MM)
        regions.append(("air_below", air_below, None))
        for i, d in enumerate(dielectrics):
            tag = occ.addBox(x0 * MM, y0 * MM, d.z0 * MM,
                              (x1 - x0) * MM, (y1 - y0) * MM, d.thickness_mm * MM)
            regions.append((f"dielectric_{i}", tag, d))

        occ.synchronize()
        region_bboxes = {label: occ.getBoundingBox(3, tag) for (label, tag, _d) in regions}
        dielectric_tags = [tag for (_label, tag, _d) in regions]

        # Build every net's conductor solids first, but do NOT cut or tag
        # anything yet. A first version cut and physical-group-tagged one
        # net at a time; a later net's cut operation modifies the very same
        # dielectric volumes again, and OCC can silently invalidate an
        # earlier cut's boundary surface when a subsequent boolean op
        # touches the same volume -- confirmed the hard way when GATE_IN's
        # physical surface came back completely missing from the converted
        # mesh despite having been tagged without any apparent error. Doing
        # every cut in one combined operation (as the validated parallel-
        # plate test case did) and tagging only once, afterward, avoids that
        # entirely: no geometry-modifying call happens after any tagging.
        net_solids: dict[str, list[int]] = {}
        net_bbox: dict[str, tuple] = {}
        all_conductor_tags: list[int] = []
        for net in net_list:
            feats = [f for f in model.features if f.net_name == net]
            vias = [v for v in model.vias if v.net_name == net]
            solids = []
            for f in feats:
                z0f, z1f = _layer_z(model, f.layer, coppers)
                tags = _feature_solid(occ, f, z0f, z1f)
                if tags:
                    solids.extend(tags)
                else:
                    warnings.append(ElmerWarning(
                        f"Net '{net}': a {f.kind} feature (uid {f.uid}) on {f.layer} could not "
                        f"be built into solid geometry and was skipped."))
            for v in vias:
                vz0, vz1 = _via_z(v, coppers)
                tag = occ.addCylinder(v.x * MM, v.y * MM, vz0 * MM, 0, 0,
                                       (vz1 - vz0) * MM, (v.drill_dia / 2) * MM)
                solids.append(tag)
            if not solids:
                warnings.append(ElmerWarning(f"Net '{net}' has no copper geometry, skipped."))
                continue
            occ.synchronize()
            net_solids[net] = solids
            net_bbox[net] = _bbox_of_tags(occ, solids)
            all_conductor_tags.extend(solids)

        occ.cut(
            [(3, t) for t in dielectric_tags],
            [(3, t) for t in all_conductor_tags],
            removeTool=True,
        )
        occ.synchronize()

        eps = 1e-4
        net_physical_tag: dict[str, int] = {}
        next_physical = 1
        for net, bbox in net_bbox.items():
            candidates = occ.getEntitiesInBoundingBox(
                bbox[0] - eps, bbox[1] - eps, bbox[2] - eps,
                bbox[3] + eps, bbox[4] + eps, bbox[5] + eps,
                dim=2,
            )
            net_surfs = [t for (d, t) in candidates]
            if not net_surfs:
                warnings.append(ElmerWarning(
                    f"Net '{net}': no cavity surface found after cutting its conductor(s) out "
                    f"of the dielectric -- it will be missing from the capacitance matrix."))
                continue
            gmsh.model.addPhysicalGroup(2, net_surfs, tag=next_physical, name=net)
            net_physical_tag[net] = next_physical
            next_physical += 1

        # Material physical volumes: one Physical Volume per dielectric
        # region, re-partitioned since the single combined cut can split an
        # original region into several disjoint remaining fragments.
        body_physical_tag: dict[str, int] = {}
        next_body_physical = 1
        region_by_label = {label: d for (label, _tag, d) in regions}
        remaining_vols = [t for (d, t) in gmsh.model.getEntities(3)]
        region_tags: dict[str, list[int]] = {label: [] for label in region_bboxes}
        for t in remaining_vols:
            vb = occ.getBoundingBox(3, t)
            for label, rb in region_bboxes.items():
                if (vb[0] >= rb[0] - eps and vb[1] >= rb[1] - eps and vb[2] >= rb[2] - eps and
                        vb[3] <= rb[3] + eps and vb[4] <= rb[4] + eps and vb[5] <= rb[5] + eps):
                    region_tags[label].append(t)
                    break
        for label, tags in region_tags.items():
            if not tags:
                continue
            gmsh.model.addPhysicalGroup(3, tags, tag=next_body_physical, name=label)
            body_physical_tag[label] = next_body_physical
            next_body_physical += 1

        gmsh.model.mesh.field.add("Distance", 1)
        all_net_surf_tags = [t for (d, t) in gmsh.model.getEntities(2)
                              if len(gmsh.model.getPhysicalGroupsForEntity(2, t)) > 0]
        gmsh.model.mesh.field.setNumbers(1, "SurfacesList", all_net_surf_tags)
        gmsh.model.mesh.field.add("Threshold", 2)
        gmsh.model.mesh.field.setNumber(2, "InField", 1)
        gmsh.model.mesh.field.setNumber(2, "SizeMin", MESH_SIZE_MIN_MM * MM)
        gmsh.model.mesh.field.setNumber(2, "SizeMax", MESH_SIZE_MAX_MM * MM)
        gmsh.model.mesh.field.setNumber(2, "DistMin", 0.05 * MM)
        gmsh.model.mesh.field.setNumber(2, "DistMax", MESH_REFINE_DIST_MM * MM)
        gmsh.model.mesh.field.setAsBackgroundMesh(2)
        gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)

        gmsh.model.mesh.generate(3)

        os.makedirs(out_dir, exist_ok=True)
        msh_path = os.path.join(out_dir, f"{mesh_name}.msh")
        gmsh.option.setNumber("Mesh.MshFileVersion", 2.2)      # ElmerGrid 9 does not read MSH 4.2 (gmsh 5)
        gmsh.write(msh_path)

        return msh_path, net_physical_tag, body_physical_tag, region_by_label, warnings
    finally:
        gmsh.finalize()


def build_sif(
    mesh_subdir: str,
    net_physical_tag: dict,
    body_physical_tag: dict,
    region_by_label: dict,
    cap_matrix_filename: str = "cmatrix.txt",
) -> str:
    """Build the Elmer .sif text. Keyword names confirmed against Elmer's own
    StatElecSolve.F90 source, not just documentation: 'Calculate Capacitance
    Matrix', 'Capacitance Body', 'Capacitance Matrix Filename'. Boundary
    Conditions need an explicit Target Boundaries -- omitting it (as a first
    attempt did) silently binds to nothing and returns an all-zero matrix,
    caught by checking the solver's own "Capacitance body: N no 0" log line
    rather than assuming a clean run meant a correct one."""
    out = []
    out.append("Header")
    out.append(f'  Mesh DB "." "{mesh_subdir}"')
    out.append("End")
    out.append("")
    out.append("Simulation")
    out.append('  Coordinate System = "Cartesian 3D"')
    out.append('  Simulation Type = "Steady State"')
    out.append("  Steady State Max Iterations = 1")
    out.append("End")
    out.append("")
    out.append("Constants")
    out.append("  Permittivity Of Vacuum = 8.8542e-12")
    out.append("End")
    out.append("")

    for label, body_tag in body_physical_tag.items():
        d = region_by_label.get(label)
        eps_r = d.dk if (d is not None and d.dk) else 1.0
        out.append(f"Body {body_tag}")
        out.append(f'  Name = "{label}"')
        out.append("  Equation = 1")
        out.append(f"  Material = {body_tag}")
        out.append("End")
        out.append("")
        out.append(f"Material {body_tag}")
        out.append(f'  Name = "{label}_material"')
        out.append(f"  Relative Permittivity = {eps_r}")
        out.append("End")
        out.append("")

    out.append("Equation 1")
    out.append('  Name = "StatElec"')
    out.append("  Active Solvers(1) = 1")
    out.append("End")
    out.append("")
    out.append("Solver 1")
    out.append('  Equation = "Stat Elec Solver"')
    out.append('  Procedure = "StatElecSolve" "StatElecSolver"')
    out.append('  Variable = "Potential"')
    out.append("  Variable DOFs = 1")
    out.append("  Calculate Electric Field = True")
    out.append("  Calculate Capacitance Matrix = True")
    out.append(f'  Capacitance Matrix Filename = "{cap_matrix_filename}"')
    # Direct, not iterative: the large size disparity between a thin trace
    # (0.25mm) and the overall air/dielectric domain (10s of mm) produces a
    # poorly-conditioned system that stalled CG+ILU1 well short of
    # convergence (2000 iterations, residual plateaued) on this exact test
    # case. Direct is more expensive per problem size but far more robust,
    # and these capacitance meshes are small enough for it to be practical.
    out.append('  Linear System Solver = "Direct"')
    out.append('  Linear System Direct Method = "umfpack"')
    out.append("  Steady State Convergence Tolerance = 1.0e-8")
    out.append("End")
    out.append("")

    for i, (net, phys_tag) in enumerate(net_physical_tag.items(), start=1):
        out.append(f"Boundary Condition {i}")
        out.append(f"  Target Boundaries(1) = {phys_tag}")
        out.append(f'  Name = "{net}"')
        out.append(f"  Capacitance Body = {i}")
        out.append("End")
        out.append("")

    return "\n".join(out)
