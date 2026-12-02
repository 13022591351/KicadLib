"""
Native CAD STEP AP214 Assembly Exporter for KiCad Flex & Rigid-Flex PCBs.

Uses pure OCP (OpenCASCADE Python bindings) inside an isolated external Python process
(`step_export_cli.py`) so OCCT 8.x never collides with KiCad's in-process OCCT 7.x libraries.
"""

import math
import os
import shutil
import sys
import tempfile

try:
    from .model_loader import _is_in_kicad_process
except ImportError:
    from model_loader import _is_in_kicad_process

_ocp_available = False
if not _is_in_kicad_process():
    try:
        from OCP.BRepBuilderAPI import (
            BRepBuilderAPI_MakePolygon,
            BRepBuilderAPI_MakeFace,
            BRepBuilderAPI_MakeSolid,
            BRepBuilderAPI_Sewing,
            BRepBuilderAPI_Transform,
            BRepBuilderAPI_GTransform,
        )
        from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
        from OCP.BRepCheck import BRepCheck_Analyzer
        from OCP.BRep import BRep_Builder
        from OCP.TopoDS import TopoDS, TopoDS_Compound
        from OCP.TopAbs import TopAbs_SHELL
        from OCP.gp import gp_Pnt, gp_Vec, gp_Trsf, gp_GTrsf
        _ocp_available = True
    except ImportError:
        pass


def is_step_export_available() -> bool:
    """Return True if OCP is safely importable in the current external Python interpreter."""
    return _ocp_available


def _make_label_sequence():
    """Create OCP TDF LabelSequence compatible across OCP 7.x and 8.x."""
    try:
        from OCP.collections import Sequence_TDF_Label
        return Sequence_TDF_Label()
    except ImportError:
        from OCP.TDF import TDF_LabelSequence
        return TDF_LabelSequence()


def _label_entry_str(label) -> str:
    """Return unique XCAF tree entry string (e.g. '0:1:1:1') for a TDF_Label."""
    from OCP.TDF import TDF_Tool
    from OCP.TCollection import TCollection_AsciiString
    s = TCollection_AsciiString()
    TDF_Tool.Entry_s(label, s)
    return s.ToCString()


def _ext_str(text: str):
    """Create UTF-8 safe TCollection_ExtendedString."""
    from OCP.TCollection import TCollection_ExtendedString
    return TCollection_ExtendedString(str(text), True)


def _color_group_name(rgb: tuple[int, int, int]) -> str:
    try:
        from .stackup import COLOR_RIGID_FR4, COLOR_FLEX_PI, COLOR_CAVITY_FR4, COLOR_FR4_CORE
        from .mesh import COLOR_STIFFENER, COLOR_FLEX_WALL
    except ImportError:
        from stackup import COLOR_RIGID_FR4, COLOR_FLEX_PI, COLOR_CAVITY_FR4, COLOR_FR4_CORE
        from mesh import COLOR_STIFFENER, COLOR_FLEX_WALL

    if rgb == COLOR_RIGID_FR4:
        return "PCB_Rigid_FR4"
    if rgb in (COLOR_FLEX_PI, COLOR_FLEX_WALL):
        return "PCB_Flex_PI"
    if rgb == COLOR_CAVITY_FR4:
        return "PCB_Cavity_FR4"
    if rgb == COLOR_FR4_CORE:
        return "PCB_FR4_Core"
    if rgb == COLOR_STIFFENER:
        return "PCB_Stiffener"
    r, g, b = rgb
    if r > 150 and g > 80 and b < 80:
        return "PCB_Copper"
    return f"PCB_Part_{r}_{g}_{b}"


def _resolve_sibling_step(resolved_path: str | None, raw_path: str, pcb_dir: str | None, pcb, expand_fn) -> str | None:
    """Return existing STEP path, auto-substituting sibling `.step`/`.stp` when `.wrl` is referenced."""
    if resolved_path and os.path.isfile(resolved_path):
        ext = os.path.splitext(resolved_path)[1].lower()
        if ext in (".step", ".stp"):
            return resolved_path
        if ext in (".wrl", ".vrml"):
            stem = os.path.splitext(resolved_path)[0]
            for s_ext in (".step", ".stp", ".STEP", ".STP"):
                cand = stem + s_ext
                if os.path.isfile(cand):
                    return cand
    if raw_path and os.path.splitext(raw_path)[1].lower() in (".wrl", ".vrml"):
        raw_stem = os.path.splitext(raw_path)[0]
        for s_ext in (".step", ".stp", ".STEP", ".STP"):
            cand = expand_fn(raw_stem + s_ext, pcb_dir, pcb)
            if cand and os.path.isfile(cand) and os.path.splitext(cand)[1].lower() in (".step", ".stp"):
                return cand
    return None


def _needs_ascii_path_shim(path: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        path.encode("ascii")
        return False
    except UnicodeEncodeError:
        return True


def _ring_bbox_2d(ring: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def export_pcb_assembly_step(
    board_geometry,
    filename: str,
    markers: list = None,
    stackup=None,
    removal_zones: list = None,
    stiffeners: list = None,
    num_bend_subdivisions: int = 12,
    apply_bend: bool = True,
    include_traces: bool = False,
    include_pads: bool = False,
    include_copper_zones: bool = False,
    include_3d_models: bool = True,
    pcb_dir: str = None,
    pcb=None,
    assembly_name: str = "PCB_Assembly",
    external_models: list = None,
    include_dnp_models: bool = False,
    include_unspecified_models: bool = True,
    origin_xy: tuple[float, float] = (0.0, 0.0),
) -> bool:
    """
    Export a Rigid-Flex PCB + native B-Rep 3D STEP component models + external STEP models
    as a colored STEP AP214 assembly in standard right-handed CAD coordinates `(x, -y, z)`.
    """
    if not _ocp_available:
        print("STEP export not available: OCP not installed or blocked inside KiCad", flush=True)
        return False

    try:
        import numpy as np
        from OCP.STEPCAFControl import STEPCAFControl_Reader, STEPCAFControl_Writer
        from OCP.STEPControl import STEPControl_AsIs
        from OCP.TDocStd import TDocStd_Document
        from OCP.TCollection import TCollection_ExtendedString
        from OCP.TDataStd import TDataStd_Name
        from OCP.TDF import TDF_Label
        from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv
        from OCP.Quantity import Quantity_Color, Quantity_TOC_RGB
        from OCP.TopLoc import TopLoc_Location
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.Interface import Interface_Static
        from OCP.ShapeFix import ShapeFix_Face, ShapeFix_Solid
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
        from OCP.BRepGProp import BRepGProp_Face

        try:
            from .mesh import (
                create_board_geometry_mesh,
                _get_cached_regions_and_triangulations,
                _compute_region_stackups,
                _compute_fold_neutral_z,
                _compute_rigid_bend_frame,
                _find_nearest_region,
                get_region_recipe,
                signed_area,
                ensure_ccw,
                ensure_cw,
                point_in_polygon,
                triangulate_with_holes,
                COLOR_STIFFENER,
                COLOR_FLEX_WALL,
            )
            from .planar_subdivision import (
                find_containing_region,
                get_interior_test_point,
                _segments_intersect_2d,
            )
            from .geometry import component_to_box
            from .model_loader import expand_kicad_vars
            from .stackup import BoardStackup, COLOR_FR4_CORE
            from .bend_transform import transform_point_and_normal, clamp_bend_surface_offset
        except ImportError:
            from mesh import (
                create_board_geometry_mesh,
                _get_cached_regions_and_triangulations,
                _compute_region_stackups,
                _compute_fold_neutral_z,
                _compute_rigid_bend_frame,
                _find_nearest_region,
                get_region_recipe,
                signed_area,
                ensure_ccw,
                ensure_cw,
                point_in_polygon,
                triangulate_with_holes,
                COLOR_STIFFENER,
                COLOR_FLEX_WALL,
            )
            from planar_subdivision import (
                find_containing_region,
                get_interior_test_point,
                _segments_intersect_2d,
            )
            from geometry import component_to_box
            from model_loader import expand_kicad_vars
            from stackup import BoardStackup, COLOR_FR4_CORE
            from bend_transform import transform_point_and_normal, clamp_bend_surface_offset

        Interface_Static.SetCVal_s("xstep.cascade.unit", "MM")
        Interface_Static.SetCVal_s("write.step.unit", "MM")
        Interface_Static.SetCVal_s("write.step.schema", "AP214")

        if stackup is None:
            stackup = BoardStackup.from_pcb(pcb) if pcb is not None else BoardStackup(total_thickness=board_geometry.thickness)

        enabled_zones = [z for z in (removal_zones or []) if z.enabled]
        substrate_polys = [
            z.polygon for z in enabled_zones
            if z.kind != "NOCU" and len(z.polygon) >= 3
        ]
        outline_verts = [(v[0], v[1]) for v in board_geometry.outline.vertices]
        cutout_verts = [[(v[0], v[1]) for v in c.vertices] for c in (board_geometry.cutouts or [])]
        regions, _ = _get_cached_regions_and_triangulations(
            outline_verts, cutout_verts, markers or [], 50.0, num_bend_subdivisions, substrate_polys
        )
        region_stackups = _compute_region_stackups(
            regions, board_geometry.thickness, stackup=stackup, removal_zones=enabled_zones
        )
        fold_neutral_z = _compute_fold_neutral_z(
            markers or [],
            regions,
            region_stackups,
            stackup=stackup,
            removal_zones=enabled_zones,
            board_thickness=board_geometry.thickness,
        )

        ox = float(origin_xy[0]) if origin_xy else 0.0
        oy = float(origin_xy[1]) if origin_xy else 0.0
        has_origin_shift = abs(ox) > 1e-9 or abs(oy) > 1e-9
        origin_trsf = gp_Trsf()
        if has_origin_shift:
            origin_trsf.SetTranslation(gp_Vec(-ox, oy, 0.0))

        def _shift_shape_origin(sh):
            if sh is None or not has_origin_shift:
                return sh
            return BRepBuilderAPI_Transform(sh, origin_trsf, True).Shape()

        def _shift_trsf_origin(trsf_in: gp_Trsf) -> gp_Trsf:
            if not has_origin_shift:
                return trsf_in
            res = gp_Trsf()
            res.SetTranslation(gp_Vec(-ox, oy, 0.0))
            res.Multiply(trsf_in)
            return res

        doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
        shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
        color_tool = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())

        asm_lbl = shape_tool.NewShape()
        TDataStd_Name.Set_s(asm_lbl, _ext_str(assembly_name or "PCB_Assembly"))

        Y_flip = np.diag([1.0, -1.0, 1.0])
        to_shell = getattr(TopoDS, "Shell", getattr(TopoDS, "Shell_s", None))
        to_face = getattr(TopoDS, "Face", getattr(TopoDS, "Face_s", None))

        def _dedup_ring(pts_2d, tol=1e-4):
            out = []
            for p in pts_2d:
                if not out or abs(p[0] - out[-1][0]) > tol or abs(p[1] - out[-1][1]) > tol:
                    out.append((float(p[0]), float(p[1])))
            if len(out) > 1 and abs(out[0][0] - out[-1][0]) <= tol and abs(out[0][1] - out[-1][1]) <= tol:
                out.pop()
            return out

        def _make_cad_wire(pts_2d, z_val, want_ccw: bool):
            ring = _dedup_ring(pts_2d)
            if len(ring) < 3:
                return None
            cad_pts = [(p[0], -p[1]) for p in ring]
            area = signed_area(cad_pts)
            if abs(area) < 1e-7:
                return None
            if (want_ccw and area < 0) or (not want_ccw and area > 0):
                cad_pts.reverse()
            poly = BRepBuilderAPI_MakePolygon()
            for x, y in cad_pts:
                poly.Add(gp_Pnt(x, y, z_val))
            poly.Close()
            return poly.Wire() if poly.IsDone() else None

        def _rings_intersect_or_overlap(
            r1: list[tuple[float, float]],
            b1: tuple[float, float, float, float],
            r2: list[tuple[float, float]],
            b2: tuple[float, float, float, float],
        ) -> bool:
            if b1[2] < b2[0] - 1e-4 or b2[2] < b1[0] - 1e-4 or b1[3] < b2[1] - 1e-4 or b2[3] < b1[1] - 1e-4:
                return False
            n1, n2 = len(r1), len(r2)
            for i in range(n1):
                a1, a2 = r1[i], r1[(i + 1) % n1]
                s_min_x, s_max_x = min(a1[0], a2[0]) - 1e-5, max(a1[0], a2[0]) + 1e-5
                s_min_y, s_max_y = min(a1[1], a2[1]) - 1e-5, max(a1[1], a2[1]) + 1e-5
                for j in range(n2):
                    c1, c2 = r2[j], r2[(j + 1) % n2]
                    if max(c1[0], c2[0]) < s_min_x or min(c1[0], c2[0]) > s_max_x:
                        continue
                    if max(c1[1], c2[1]) < s_min_y or min(c1[1], c2[1]) > s_max_y:
                        continue
                    if _segments_intersect_2d(a1, a2, c1, c2, eps=1e-5):
                        return True
            return point_in_polygon(r1[0], r2) or point_in_polygon(r2[0], r1)

        def _ring_strictly_inside(
            inner: list[tuple[float, float]],
            ib: tuple[float, float, float, float],
            outer: list[tuple[float, float]],
            ob: tuple[float, float, float, float],
        ) -> bool:
            if ib[0] <= ob[0] + 1e-5 or ib[2] >= ob[2] - 1e-5 or ib[1] <= ob[1] + 1e-5 or ib[3] >= ob[3] - 1e-5:
                return False
            for pt in inner:
                if not point_in_polygon(pt, outer):
                    return False
            ni, no = len(inner), len(outer)
            for i in range(ni):
                a1, a2 = inner[i], inner[(i + 1) % ni]
                s_min_x, s_max_x = min(a1[0], a2[0]) - 1e-5, max(a1[0], a2[0]) + 1e-5
                s_min_y, s_max_y = min(a1[1], a2[1]) - 1e-5, max(a1[1], a2[1]) + 1e-5
                for j in range(no):
                    b1, b2 = outer[j], outer[(j + 1) % no]
                    if max(b1[0], b2[0]) < s_min_x or min(b1[0], b2[0]) > s_max_x:
                        continue
                    if max(b1[1], b2[1]) < s_min_y or min(b1[1], b2[1]) > s_max_y:
                        continue
                    if _segments_intersect_2d(a1, a2, b1, b2, eps=1e-5):
                        return False
            return True

        def _make_rigid_bend_trsf(ref_pt: tuple[float, float], recipe) -> gp_Trsf:
            p0, ux, uy, nz = _compute_rigid_bend_frame(ref_pt, recipe)
            R_frame = np.column_stack([ux, uy, nz]).astype(np.float64)
            R_cad = Y_flip @ R_frame @ Y_flip
            U, _, Vt = np.linalg.svd(R_cad)
            R_orth = U @ Vt
            if np.linalg.det(R_orth) < 0:
                U[:, -1] *= -1.0
                R_orth = U @ Vt

            ref_cad = np.array([ref_pt[0], -ref_pt[1], 0.0], dtype=np.float64)
            p0_cad = np.array([p0[0], -p0[1], p0[2]], dtype=np.float64)
            t_cad = p0_cad - R_orth @ ref_cad

            trsf = gp_Trsf()
            trsf.SetValues(
                float(R_orth[0, 0]), float(R_orth[0, 1]), float(R_orth[0, 2]), float(t_cad[0]),
                float(R_orth[1, 0]), float(R_orth[1, 1]), float(R_orth[1, 2]), float(t_cad[1]),
                float(R_orth[2, 0]), float(R_orth[2, 1]), float(R_orth[2, 2]), float(t_cad[2]),
            )
            return trsf

        def _boolean_cut_hole_rings(base_solid, hole_rings: list[list[tuple[float, float]]], z_top: float, thick: float):
            cur_solid = base_solid
            for bhring in hole_rings:
                bhw = _make_cad_wire(bhring, z_top + 0.05, want_ccw=True)
                if bhw is None:
                    continue
                bfm = BRepBuilderAPI_MakeFace(bhw, True)
                if not bfm.IsDone():
                    continue
                bprism = BRepPrimAPI_MakePrism(bfm.Face(), gp_Vec(0.0, 0.0, -(thick + 0.10)))
                if not bprism.IsDone():
                    continue
                cutter = BRepAlgoAPI_Cut(cur_solid, bprism.Shape())
                if cutter.IsDone():
                    cand = cutter.Shape()
                    if BRepCheck_Analyzer(cand).IsValid():
                        cur_solid = cand
            return cur_solid

        def _extrude_flat_polygon_solid(outline_2d, holes_2d, z_top: float, z_bot: float, recipe, ref_pt=None):
            """Build ONE watertight B-Rep extruded Solid with deduplicated & boolean-safe holes."""
            thick = float(z_top) - float(z_bot)
            if thick <= 1e-4:
                return None

            outer_ring = _dedup_ring(outline_2d)
            if len(outer_ring) < 3:
                return None
            outer_area = abs(signed_area(outer_ring))
            if outer_area < 1e-6:
                return None
            outer_bbox = _ring_bbox_2d(outer_ring)
            outer_wire = _make_cad_wire(outer_ring, z_top, want_ccw=True)
            if outer_wire is None:
                return None

            fm = BRepBuilderAPI_MakeFace(outer_wire, True)
            if not fm.IsDone():
                return None

            seen_hkeys: set[tuple] = set()
            accepted_holes: list[list[tuple[float, float]]] = []
            accepted_bboxes: list[tuple[float, float, float, float]] = []
            boolean_cut_holes: list[list[tuple[float, float]]] = []

            for hole in (holes_2d or []):
                hring = _dedup_ring(hole)
                if len(hring) < 3:
                    continue
                harea = abs(signed_area(hring))
                if harea < 1e-6 or harea >= outer_area - 1e-4:
                    continue
                cx = round(sum(p[0] for p in hring) / len(hring), 3)
                cy = round(sum(p[1] for p in hring) / len(hring), 3)
                hkey = (cx, cy, round(harea, 3), len(hring))
                if hkey in seen_hkeys:
                    continue
                seen_hkeys.add(hkey)
                hbbox = _ring_bbox_2d(hring)

                if _ring_strictly_inside(hring, hbbox, outer_ring, outer_bbox) and not any(
                    _rings_intersect_or_overlap(hring, hbbox, prev_r, prev_b)
                    for prev_r, prev_b in zip(accepted_holes, accepted_bboxes)
                ):
                    hw = _make_cad_wire(hring, z_top, want_ccw=False)
                    if hw is not None:
                        fm.Add(hw)
                        accepted_holes.append(hring)
                        accepted_bboxes.append(hbbox)
                    else:
                        boolean_cut_holes.append(hring)
                else:
                    boolean_cut_holes.append(hring)

            solid = None
            if fm.IsDone():
                face = fm.Face()
                fixer = ShapeFix_Face(face)
                fixer.Perform()
                face = fixer.Face()
                prism = BRepPrimAPI_MakePrism(face, gp_Vec(0.0, 0.0, -thick))
                if prism.IsDone():
                    solid = _boolean_cut_hole_rings(prism.Shape(), boolean_cut_holes, z_top, thick)

            if solid is None or not BRepCheck_Analyzer(solid).IsValid():
                # Rebuild clean outer prism and boolean-subtract ALL holes so zero holes are lost
                fm0 = BRepBuilderAPI_MakeFace(outer_wire, True)
                if not fm0.IsDone():
                    return None
                p0 = BRepPrimAPI_MakePrism(fm0.Face(), gp_Vec(0.0, 0.0, -thick))
                if not p0.IsDone():
                    return None
                solid = _boolean_cut_hole_rings(p0.Shape(), accepted_holes + boolean_cut_holes, z_top, thick)

            if recipe:
                rp = ref_pt or outer_ring[0]
                trsf = _make_rigid_bend_trsf(rp, recipe)
                solid = BRepBuilderAPI_Transform(solid, trsf, True).Shape()

            return _shift_shape_origin(solid)

        def _build_flat_region_solid(region, eff, recipe):
            return _extrude_flat_polygon_solid(
                region.outline,
                region.holes,
                float(eff.z_top),
                float(eff.z_bottom),
                recipe,
                ref_pt=region.representative_point or region.outline[0],
            )

        def _build_bend_strip_solid(region, eff, recipe):
            """Build a watertight B-Rep Solid for a curved bend strip with dynamic sewing tolerance."""
            ring = ensure_ccw(_dedup_ring(region.outline))
            if len(ring) < 3:
                return None
            norm_holes = []
            for h in (region.holes or []):
                hr = _dedup_ring(h)
                if len(hr) >= 3 and abs(signed_area(hr)) > 1e-6:
                    norm_holes.append(ensure_cw(hr))

            z_top = clamp_bend_surface_offset(float(eff.z_top), recipe)
            z_bot = clamp_bend_surface_offset(float(eff.z_bottom), recipe)
            thick = max(1e-4, float(eff.z_top) - float(eff.z_bottom))

            def _lift_ring(pts_2d):
                tp, bp = [], []
                for v in pts_2d:
                    v3d, nm = transform_point_and_normal(v, recipe)
                    tx = v3d[0] + nm[0] * z_top - ox
                    ty = -(v3d[1] + nm[1] * z_top) + oy
                    tz = v3d[2] + nm[2] * z_top
                    bx = v3d[0] + nm[0] * z_bot - ox
                    by = -(v3d[1] + nm[1] * z_bot) + oy
                    bz = v3d[2] + nm[2] * z_bot
                    tp.append(gp_Pnt(tx, ty, tz))
                    bp.append(gp_Pnt(bx, by, bz))
                return tp, bp

            top_pts, bot_pts = _lift_ring(ring)
            all_top = list(top_pts)
            all_bot = list(bot_pts)
            hole_lifted = []
            for hr in norm_holes:
                htp, hbp = _lift_ring(hr)
                hole_lifted.append((htp, hbp))
                all_top.extend(htp)
                all_bot.extend(hbp)

            sew_tol = min(0.02, max(1e-4, 0.2 * thick))
            sewing = BRepBuilderAPI_Sewing(sew_tol)
            added = 0

            def _add_tri(pa: gp_Pnt, pb: gp_Pnt, pc: gp_Pnt):
                nonlocal added
                if pa.SquareDistance(pb) <= 1e-12 or pb.SquareDistance(pc) <= 1e-12 or pc.SquareDistance(pa) <= 1e-12:
                    return
                poly = BRepBuilderAPI_MakePolygon(pa, pb, pc, True)
                if poly.IsDone():
                    fm = BRepBuilderAPI_MakeFace(poly.Wire(), True)
                    if fm.IsDone():
                        sewing.Add(fm.Face())
                        added += 1

            tris, _ = triangulate_with_holes(ring, norm_holes)
            for a, b, c in tris:
                _add_tri(all_top[a], all_top[c], all_top[b])
                _add_tri(all_bot[a], all_bot[b], all_bot[c])

            n_pts = len(ring)
            for i in range(n_pts):
                j = (i + 1) % n_pts
                _add_tri(top_pts[i], top_pts[j], bot_pts[j])
                _add_tri(top_pts[i], bot_pts[j], bot_pts[i])

            for htp, hbp in hole_lifted:
                nh = len(htp)
                for i in range(nh):
                    j = (i + 1) % nh
                    _add_tri(htp[i], htp[j], hbp[j])
                    _add_tri(htp[i], hbp[j], hbp[i])

            if added == 0:
                return None
            sewing.Perform()
            sewed = sewing.SewedShape()
            if sewed.ShapeType() == TopAbs_SHELL and to_shell is not None:
                try:
                    ms = BRepBuilderAPI_MakeSolid(to_shell(sewed))
                    if ms.IsDone():
                        sf = ShapeFix_Solid(ms.Solid())
                        sf.Perform()
                        solid = sf.Solid()
                        if BRepCheck_Analyzer(solid).IsValid():
                            return solid
                except Exception:
                    pass
            return sewed

        print("[3/4] Building native B-Rep solids for PCB assembly...", flush=True)
        region_shapes_by_color: dict[tuple[int, int, int], list] = {}
        per_face_override_specs: dict[tuple[int, int, int], list] = {}
        flat_solid_count = 0
        bend_strip_count = 0

        for region in regions:
            eff = region_stackups.get(region.index) or stackup.default_effective_stackup()
            recipe = get_region_recipe(region, fold_neutral_z=fold_neutral_z) if apply_bend else []
            is_in_zone = any(entry[1] == "IN_ZONE" for entry in recipe)

            if not is_in_zone:
                sh = _build_flat_region_solid(region, eff, recipe)
                if sh is not None:
                    region_shapes_by_color.setdefault(eff.material_color, []).append(sh)
                    flat_solid_count += 1
            else:
                sh = _build_bend_strip_solid(region, eff, recipe)
                if sh is not None:
                    region_shapes_by_color.setdefault(eff.material_color, []).append(sh)
                    bend_strip_count += 1

            if sh is not None:
                top_rgb = eff.top_color or eff.material_color
                bot_rgb = eff.bottom_color or eff.material_color
                if top_rgb != bot_rgb and to_face is not None:
                    rp = region.representative_point or (region.outline[0] if region.outline else (0.0, 0.0))
                    _, nm = transform_point_and_normal(rp, recipe)
                    cad_top_n = (float(nm[0]), -float(nm[1]), float(nm[2]))
                    wall_rgb = COLOR_FLEX_WALL if eff.is_flex else COLOR_FR4_CORE
                    per_face_override_specs.setdefault(eff.material_color, []).append(
                        (sh, cad_top_n, top_rgb, bot_rgb, wall_rgb)
                    )

        for rgb, shapes in region_shapes_by_color.items():
            if len(shapes) == 1:
                group_shape = shapes[0]
            else:
                builder = BRep_Builder()
                comp = TopoDS_Compound()
                builder.MakeCompound(comp)
                for sh in shapes:
                    builder.Add(comp, sh)
                group_shape = comp

            part_lbl = shape_tool.AddShape(group_shape, False)
            TDataStd_Name.Set_s(part_lbl, _ext_str(_color_group_name(rgb)))
            qcol = Quantity_Color(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0, Quantity_TOC_RGB)
            color_tool.SetColor(part_lbl, qcol, XCAFDoc_ColorSurf)
            color_tool.SetColor(part_lbl, qcol, XCAFDoc_ColorGen)

            for sh_ov, cad_top_n, top_rgb, bot_rgb, wall_rgb in per_face_override_specs.get(rgb, ()):
                exp = TopExp_Explorer(sh_ov, TopAbs_FACE)
                while exp.More():
                    try:
                        face = to_face(exp.Current())
                        gf = BRepGProp_Face(face)
                        u1, u2, v1, v2 = gf.Bounds()
                        pt = gp_Pnt()
                        nv = gp_Vec()
                        gf.Normal(0.5 * (u1 + u2), 0.5 * (v1 + v2), pt, nv)
                        mag = nv.Magnitude()
                        if mag > 1e-9:
                            dot = (nv.X() * cad_top_n[0] + nv.Y() * cad_top_n[1] + nv.Z() * cad_top_n[2]) / mag
                            if dot > 0.7:
                                f_rgb = top_rgb
                            elif dot < -0.7:
                                f_rgb = bot_rgb
                            else:
                                f_rgb = wall_rgb
                            if f_rgb != rgb:
                                fq = Quantity_Color(f_rgb[0] / 255.0, f_rgb[1] / 255.0, f_rgb[2] / 255.0, Quantity_TOC_RGB)
                                color_tool.SetColor(face, fq, XCAFDoc_ColorSurf)
                    except Exception:
                        pass
                    exp.Next()

            shape_tool.AddComponent(asm_lbl, part_lbl, TopLoc_Location())

        print(
            f"      Native PCB B-Rep: {flat_solid_count} extruded solid(s) + "
            f"{bend_strip_count} bend strip(s) across {len(region_shapes_by_color)} material group(s)",
            flush=True,
        )

        if stiffeners:
            stiff_count = 0
            stiff_qcol = Quantity_Color(
                COLOR_STIFFENER[0] / 255.0, COLOR_STIFFENER[1] / 255.0, COLOR_STIFFENER[2] / 255.0, Quantity_TOC_RGB
            )
            fallback_t = float(getattr(stackup, "total_thickness", board_geometry.thickness) or board_geometry.thickness)
            for s_idx, stiff in enumerate(stiffeners):
                if not getattr(stiff, "enabled", True) or stiff.thickness <= 0 or len(stiff.outline) < 3:
                    continue
                s_ccw = ensure_ccw(stiff.outline)
                s_cuts = getattr(stiff, "cutouts", None)
                test_pt = get_interior_test_point(s_ccw, s_cuts)
                reg = find_containing_region(test_pt, regions) if regions else None
                if reg is None and regions:
                    reg = _find_nearest_region(test_pt, regions, ignore_holes=True)
                recipe = get_region_recipe(reg, fold_neutral_z=fold_neutral_z) if (reg and apply_bend) else []
                eff = region_stackups.get(reg.index) if (reg and region_stackups) else None
                if stiff.side == "top":
                    zb = eff.z_top if eff is not None else 0.0
                    zt = zb + float(stiff.thickness)
                else:
                    zt = eff.z_bottom if eff is not None else -fallback_t
                    zb = zt - float(stiff.thickness)
                s_solid = _extrude_flat_polygon_solid(
                    stiff.outline, s_cuts, zt, zb, recipe, ref_pt=test_pt
                )
                if s_solid is not None:
                    s_lbl = shape_tool.AddShape(s_solid, False)
                    s_name = getattr(stiff, "name", "") or f"Stiffener_{s_idx + 1}"
                    TDataStd_Name.Set_s(s_lbl, _ext_str(s_name))
                    color_tool.SetColor(s_lbl, stiff_qcol, XCAFDoc_ColorSurf)
                    color_tool.SetColor(s_lbl, stiff_qcol, XCAFDoc_ColorGen)
                    shape_tool.AddComponent(asm_lbl, s_lbl, TopLoc_Location())
                    stiff_count += 1
            if stiff_count:
                print(f"      Attached {stiff_count} native B-Rep stiffener solid(s)", flush=True)

        if include_traces or include_pads or include_copper_zones:
            extra_mesh = create_board_geometry_mesh(
                board_geometry,
                markers=markers,
                include_traces=include_traces,
                include_pads=include_pads,
                subdivide_length=50.0,
                num_bend_subdivisions=num_bend_subdivisions,
                stiffeners=None,
                apply_bend=apply_bend,
                include_3d_models=False,
                pcb_dir=pcb_dir,
                pcb=pcb,
                stackup=stackup,
                removal_zones=removal_zones,
                include_copper_zones=include_copper_zones,
            )
            extra_groups: dict[tuple[int, int, int], list[list[int]]] = {}
            n_sub_flags = len(extra_mesh.face_is_substrate)
            for idx, face in enumerate(extra_mesh.faces):
                if len(face) < 3:
                    continue
                if idx < n_sub_flags and extra_mesh.face_is_substrate[idx]:
                    continue
                col = tuple(extra_mesh.colors[idx]) if idx < len(extra_mesh.colors) else (180, 180, 180)
                extra_groups.setdefault(col, []).append(face)

            for rgb, faces in extra_groups.items():
                builder = BRep_Builder()
                comp = TopoDS_Compound()
                builder.MakeCompound(comp)
                added_extra = 0
                for face_indices in faces:
                    try:
                        pts = [extra_mesh.vertices[i] for i in reversed(face_indices)]
                    except IndexError:
                        continue
                    poly = BRepBuilderAPI_MakePolygon()
                    for p in pts:
                        poly.Add(gp_Pnt(float(p[0]) - ox, -float(p[1]) + oy, float(p[2])))
                    poly.Close()
                    if poly.IsDone():
                        fm = BRepBuilderAPI_MakeFace(poly.Wire(), True)
                        if fm.IsDone():
                            builder.Add(comp, fm.Face())
                            added_extra += 1
                if added_extra > 0:
                    part_lbl = shape_tool.AddShape(comp, False)
                    TDataStd_Name.Set_s(part_lbl, _ext_str(_color_group_name(rgb)))
                    qcol = Quantity_Color(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0, Quantity_TOC_RGB)
                    color_tool.SetColor(part_lbl, qcol, XCAFDoc_ColorSurf)
                    color_tool.SetColor(part_lbl, qcol, XCAFDoc_ColorGen)
                    shape_tool.AddComponent(asm_lbl, part_lbl, TopLoc_Location())

        step_proto_cache: dict[str, list] = {}
        nonuniform_scaled_cache: dict[tuple, list] = {}

        def _read_step_into_doc(abs_step: str, target_doc) -> bool:
            Interface_Static.SetCVal_s("xstep.cascade.unit", "MM")
            read_path = abs_step
            tmp_copy = None
            if _needs_ascii_path_shim(abs_step):
                fd, tmp_copy = tempfile.mkstemp(prefix="viewer2_in_", suffix=".step")
                os.close(fd)
                shutil.copy2(abs_step, tmp_copy)
                read_path = tmp_copy
            try:
                reader = STEPCAFControl_Reader()
                reader.SetColorMode(True)
                reader.SetNameMode(True)
                return bool(reader.ReadFile(read_path) == IFSelect_RetDone and reader.Transfer(target_doc))
            finally:
                if tmp_copy and os.path.exists(tmp_copy):
                    try:
                        os.unlink(tmp_copy)
                    except OSError:
                        pass

        def _load_step_prototype_uniform(abs_step: str) -> list:
            if abs_step in step_proto_cache:
                return step_proto_cache[abs_step]
            print(f"      Loading native STEP: {os.path.basename(abs_step)}", flush=True)
            before_seq = _make_label_sequence()
            shape_tool.GetFreeShapes(before_seq)
            before_entries = {
                _label_entry_str(before_seq.Value(i))
                for i in range(1, before_seq.Length() + 1)
            }
            if _read_step_into_doc(abs_step, doc):
                after_seq = _make_label_sequence()
                shape_tool.GetFreeShapes(after_seq)
                step_proto_cache[abs_step] = [
                    after_seq.Value(i)
                    for i in range(1, after_seq.Length() + 1)
                    if _label_entry_str(after_seq.Value(i)) not in before_entries
                ]
            else:
                step_proto_cache[abs_step] = []
            return step_proto_cache[abs_step]

        def _load_step_prototype_nonuniform(abs_step: str, sx_s: float, sy_s: float, sz_s: float) -> list:
            """
            Load STEP into an isolated temporary XCAF document, apply non-uniform `gp_GTrsf`
            scaling, and copy XCAF shape/solid/face colors into `doc` without leaving any
            unreferenced prototype FreeShape at `(0, 0, 0)` in `doc`.
            """
            skey = (abs_step, round(sx_s, 4), round(sy_s, 4), round(sz_s, 4))
            if skey in nonuniform_scaled_cache:
                return nonuniform_scaled_cache[skey]

            print(f"      Loading & scaling native STEP ({sx_s:.2f}, {sy_s:.2f}, {sz_s:.2f}): {os.path.basename(abs_step)}", flush=True)
            tmp_doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
            if not _read_step_into_doc(abs_step, tmp_doc):
                nonuniform_scaled_cache[skey] = []
                return []

            tmp_st = XCAFDoc_DocumentTool.ShapeTool_s(tmp_doc.Main())
            tmp_ct = XCAFDoc_DocumentTool.ColorTool_s(tmp_doc.Main())
            free_seq = _make_label_sequence()
            tmp_st.GetFreeShapes(free_seq)

            gtrsf = gp_GTrsf()
            gtrsf.SetValue(1, 1, sx_s)
            gtrsf.SetValue(2, 2, sy_s)
            gtrsf.SetValue(3, 3, sz_s)

            def _get_tmp_color(sh_or_lbl, fallback_qcol=None):
                qc = Quantity_Color()
                for ctype in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv):
                    try:
                        if tmp_ct.GetColor(sh_or_lbl, ctype, qc):
                            return Quantity_Color(qc.Red(), qc.Green(), qc.Blue(), Quantity_TOC_RGB)
                    except TypeError:
                        pass
                return fallback_qcol

            scaled_lbls = []

            def _collect_and_scale(lbl, parent_loc: TopLoc_Location, inherited_qcol):
                loc_here = parent_loc.Multiplied(tmp_st.GetLocation_s(lbl))
                sh_lbl = tmp_st.GetShape_s(lbl)
                cur_qcol = _get_tmp_color(sh_lbl, inherited_qcol) if not sh_lbl.IsNull() else inherited_qcol

                ref_lbl = TDF_Label()
                if tmp_st.GetReferredShape_s(lbl, ref_lbl):
                    _collect_and_scale(ref_lbl, loc_here, cur_qcol)
                    return

                if tmp_st.IsAssembly_s(lbl):
                    comps = _make_label_sequence()
                    tmp_st.GetComponents_s(lbl, comps)
                    for k in range(1, comps.Length() + 1):
                        _collect_and_scale(comps.Value(k), loc_here, cur_qcol)
                    return

                if sh_lbl.IsNull():
                    return

                # Bake assembly sub-location first if inside a multi-part STEP assembly
                tr_op = None
                src_shape = sh_lbl
                if not loc_here.IsIdentity():
                    tr_op = BRepBuilderAPI_Transform(sh_lbl, loc_here.Transformation(), True)
                    if not tr_op.IsDone():
                        return
                    src_shape = tr_op.Shape()

                gt = BRepBuilderAPI_GTransform(src_shape, gtrsf, True)
                if not gt.IsDone():
                    return
                new_shape = gt.Shape()
                new_lbl = shape_tool.AddShape(new_shape, False)

                if cur_qcol is not None:
                    color_tool.SetColor(new_lbl, cur_qcol, XCAFDoc_ColorSurf)
                    color_tool.SetColor(new_lbl, cur_qcol, XCAFDoc_ColorGen)

                # Copy solid-level and face-level XCAF colors from original `sh_lbl` through transform(s)
                sexp = TopExp_Explorer(sh_lbl, TopAbs_SOLID)
                while sexp.More():
                    sol = sexp.Current()
                    scol = _get_tmp_color(sol, None)
                    if scol is not None:
                        try:
                            sol_mid = tr_op.ModifiedShape(sol) if tr_op is not None else sol
                            msol = gt.ModifiedShape(sol_mid)
                            if not msol.IsNull():
                                color_tool.SetColor(msol, scol, XCAFDoc_ColorSurf)
                                color_tool.SetColor(msol, scol, XCAFDoc_ColorGen)
                        except Exception:
                            pass
                    sexp.Next()

                fexp = TopExp_Explorer(sh_lbl, TopAbs_FACE)
                while fexp.More():
                    f_src = fexp.Current()
                    fcol = _get_tmp_color(f_src, None)
                    if fcol is not None:
                        try:
                            f_mid = tr_op.ModifiedShape(f_src) if tr_op is not None else f_src
                            f_dst = gt.ModifiedShape(f_mid)
                            if not f_dst.IsNull():
                                color_tool.SetColor(f_dst, fcol, XCAFDoc_ColorSurf)
                        except Exception:
                            pass
                    fexp.Next()

                scaled_lbls.append(new_lbl)

            for idx in range(1, free_seq.Length() + 1):
                _collect_and_scale(free_seq.Value(idx), TopLoc_Location(), None)

            nonuniform_scaled_cache[skey] = scaled_lbls
            return scaled_lbls

        fallback_board_t = float(getattr(stackup, "total_thickness", board_geometry.thickness) or board_geometry.thickness)
        if include_3d_models and board_geometry.components:
            placed_count = 0

            for comp in board_geometry.components:
                if getattr(comp, "dnp", False) and not include_dnp_models:
                    continue
                if getattr(comp, "unspecified", False) and not include_unspecified_models:
                    continue
                models = getattr(comp, "models", None) or []
                if not models:
                    continue

                containing_region = find_containing_region(comp.center, regions) if regions else None
                if not containing_region and regions:
                    box = component_to_box(comp)
                    for v in box.vertices:
                        containing_region = find_containing_region((v[0], v[1]), regions)
                        if containing_region:
                            break
                if not containing_region and regions:
                    containing_region = _find_nearest_region(comp.center, regions, ignore_holes=True)
                recipe = get_region_recipe(containing_region, fold_neutral_z=fold_neutral_z) if (containing_region and apply_bend) else []
                eff = region_stackups.get(containing_region.index) if (containing_region and region_stackups) else None
                is_back = comp.layer == "B.Cu"
                surface_z = (
                    (eff.z_bottom if eff is not None else -fallback_board_t)
                    if is_back
                    else (eff.z_top if eff is not None else 0.0)
                )
                surface_z = clamp_bend_surface_offset(surface_z, recipe)

                p0, ux, uy, nz = _compute_rigid_bend_frame(comp.center, recipe)
                R_frame = np.column_stack([ux, uy, nz]).astype(np.float64)
                R_flip = np.diag([1.0, -1.0, -1.0]) if is_back else np.eye(3, dtype=np.float64)
                fa = math.radians(comp.angle)
                cf, sf = math.cos(fa), math.sin(fa)
                R_fp = np.array([[cf, -sf, 0.0], [sf, cf, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)

                for m_idx, mref in enumerate(models):
                    if mref.hide:
                        continue
                    resolved = expand_kicad_vars(mref.path, pcb_dir, pcb)
                    step_file = _resolve_sibling_step(resolved, mref.path, pcb_dir, pcb, expand_kicad_vars)
                    if not step_file:
                        continue

                    sx_s, sy_s, sz_s = (float(mref.scale[0]), float(mref.scale[1]), float(mref.scale[2]))
                    if not (math.isfinite(sx_s) and math.isfinite(sy_s) and math.isfinite(sz_s)):
                        continue
                    if abs(sx_s) <= 1e-6 or abs(sy_s) <= 1e-6 or abs(sz_s) <= 1e-6:
                        continue

                    abs_step = os.path.abspath(step_file)
                    is_uniform = sx_s > 0.0 and abs(sx_s - sy_s) < 1e-4 and abs(sx_s - sz_s) < 1e-4
                    if is_uniform:
                        use_labels = _load_step_prototype_uniform(abs_step)
                    else:
                        use_labels = _load_step_prototype_nonuniform(abs_step, sx_s, sy_s, sz_s)
                    if not use_labels:
                        continue

                    ax = math.radians(-mref.rotate[0])
                    ay = math.radians(-mref.rotate[1])
                    az = math.radians(-mref.rotate[2])
                    cx, sx_r = math.cos(ax), math.sin(ax)
                    cy, sy_r = math.cos(ay), math.sin(ay)
                    cz, sz_r = math.cos(az), math.sin(az)
                    Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx_r], [0.0, sx_r, cx]], dtype=np.float64)
                    Ry = np.array([[cy, 0.0, sy_r], [0.0, 1.0, 0.0], [-sy_r, 0.0, cy]], dtype=np.float64)
                    Rz = np.array([[cz, -sz_r, 0.0], [sz_r, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
                    R_model = Rz @ Ry @ Rx

                    R_to_pcb = Y_flip @ R_fp @ R_flip
                    R_cad = (Y_flip @ R_frame @ Y_flip) @ R_fp @ R_flip @ R_model
                    U, _, Vt = np.linalg.svd(R_cad)
                    R_orth = U @ Vt
                    if np.linalg.det(R_orth) < 0:
                        U[:, -1] *= -1.0
                        R_orth = U @ Vt

                    off = np.array(mref.offset, dtype=np.float64)
                    t_local_pcb = R_to_pcb @ off + np.array([0.0, 0.0, surface_z], dtype=np.float64)
                    t_cad = Y_flip @ (np.array(p0, dtype=np.float64) + R_frame @ t_local_pcb)

                    trsf = gp_Trsf()
                    trsf.SetValues(
                        float(R_orth[0, 0]), float(R_orth[0, 1]), float(R_orth[0, 2]), float(t_cad[0]),
                        float(R_orth[1, 0]), float(R_orth[1, 1]), float(R_orth[1, 2]), float(t_cad[1]),
                        float(R_orth[2, 0]), float(R_orth[2, 1]), float(R_orth[2, 2]), float(t_cad[2]),
                    )

                    if is_uniform and abs(sx_s - 1.0) > 1e-5:
                        trsf_scale = gp_Trsf()
                        trsf_scale.SetScale(gp_Pnt(0.0, 0.0, 0.0), sx_s)
                        trsf.Multiply(trsf_scale)

                    loc = TopLoc_Location(_shift_trsf_origin(trsf))
                    for p_lbl in use_labels:
                        comp_inst = shape_tool.AddComponent(asm_lbl, p_lbl, loc)
                        inst_name = f"{comp.reference}_{os.path.splitext(os.path.basename(abs_step))[0]}"
                        if len(models) > 1:
                            inst_name += f"_{m_idx + 1}"
                        TDataStd_Name.Set_s(comp_inst, _ext_str(inst_name))
                        placed_count += 1

            print(f"      Attached {placed_count} native B-Rep 3D STEP model instance(s)", flush=True)

        if external_models:
            ext_placed = 0
            for item in external_models:
                if not isinstance(item, dict) or not item.get("enabled", True):
                    continue
                raw_p = str(item.get("path") or "").strip()
                if not raw_p:
                    continue
                cand_p = raw_p
                if not os.path.isabs(cand_p) and pcb_dir:
                    cand_p = os.path.normpath(os.path.join(pcb_dir, cand_p))
                if not os.path.isfile(cand_p):
                    cand_p = expand_kicad_vars(raw_p, pcb_dir, pcb) or cand_p
                step_ext_file = _resolve_sibling_step(cand_p, raw_p, pcb_dir, pcb, expand_kicad_vars)
                if not step_ext_file:
                    continue

                sc = float(item.get("scale", 1.0) or 1.0)
                if sc <= 1e-6:
                    continue
                proto_labels = _load_step_prototype_uniform(os.path.abspath(step_ext_file))
                if not proto_labels:
                    continue

                off = item.get("offset") or [0.0, 0.0, 0.0]
                rot = item.get("rotate") or [0.0, 0.0, 0.0]
                ax = math.radians(float(rot[0]))
                ay = math.radians(float(rot[1]))
                az = math.radians(float(rot[2]))
                cx, sx_r = math.cos(ax), math.sin(ax)
                cy, sy_r = math.cos(ay), math.sin(ay)
                cz, sz_r = math.cos(az), math.sin(az)
                Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx_r], [0.0, sx_r, cx]], dtype=np.float64)
                Ry = np.array([[cy, 0.0, sy_r], [0.0, 1.0, 0.0], [-sy_r, 0.0, cy]], dtype=np.float64)
                Rz = np.array([[cz, -sz_r, 0.0], [sz_r, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
                R_cad = Rz @ Ry @ Rx
                trsf = gp_Trsf()
                trsf.SetValues(
                    float(R_cad[0, 0]), float(R_cad[0, 1]), float(R_cad[0, 2]), float(off[0]),
                    float(R_cad[1, 0]), float(R_cad[1, 1]), float(R_cad[1, 2]), -float(off[1]),
                    float(R_cad[2, 0]), float(R_cad[2, 1]), float(R_cad[2, 2]), float(off[2]),
                )
                if abs(sc - 1.0) > 1e-5:
                    trsf_sc = gp_Trsf()
                    trsf_sc.SetScale(gp_Pnt(0.0, 0.0, 0.0), sc)
                    trsf.Multiply(trsf_sc)

                loc = TopLoc_Location(_shift_trsf_origin(trsf))
                ext_name = str(item.get("name") or os.path.splitext(os.path.basename(step_ext_file))[0])
                for p_lbl in proto_labels:
                    ext_inst = shape_tool.AddComponent(asm_lbl, p_lbl, loc)
                    TDataStd_Name.Set_s(ext_inst, _ext_str(ext_name))
                    ext_placed += 1
            if ext_placed:
                print(f"      Attached {ext_placed} external mechanical STEP model instance(s)", flush=True)

        shape_tool.UpdateAssemblies()

        # Remove any stray top-level FreeShapes other than `asm_lbl` so `(0,0,0)` ghosts can never exist
        asm_entry = _label_entry_str(asm_lbl)
        free_check = _make_label_sequence()
        shape_tool.GetFreeShapes(free_check)
        for i in range(1, free_check.Length() + 1):
            flbl = free_check.Value(i)
            if _label_entry_str(flbl) != asm_entry:
                shape_tool.RemoveShape(flbl, True)
        shape_tool.UpdateAssemblies()

        abs_out = os.path.abspath(filename)
        out_dir = os.path.dirname(abs_out)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)

        Interface_Static.SetCVal_s("write.step.schema", "AP214")
        Interface_Static.SetCVal_s("write.step.unit", "MM")
        writer = STEPCAFControl_Writer()
        writer.SetColorMode(True)
        writer.SetNameMode(True)
        if not writer.Transfer(doc, STEPControl_AsIs):
            print("STEPCAFControl_Writer.Transfer failed", flush=True)
            return False

        # Atomic write via temporary file + os.replace so failed exports never leave partial files
        if _needs_ascii_path_shim(abs_out):
            fd, ascii_tmp = tempfile.mkstemp(prefix="viewer2_out_", suffix=".step")
            os.close(fd)
            fd2, sibling_tmp = tempfile.mkstemp(prefix=".viewer2_step_", suffix=".tmp", dir=out_dir or None)
            os.close(fd2)
            try:
                status = writer.Write(ascii_tmp)
                if status != IFSelect_RetDone or not os.path.exists(ascii_tmp) or os.path.getsize(ascii_tmp) == 0:
                    return False
                shutil.copy2(ascii_tmp, sibling_tmp)
                os.replace(sibling_tmp, abs_out)
                return True
            finally:
                for p in (ascii_tmp, sibling_tmp):
                    if os.path.exists(p):
                        try:
                            os.unlink(p)
                        except OSError:
                            pass

        fd, sibling_tmp = tempfile.mkstemp(prefix=".viewer2_step_", suffix=".step", dir=out_dir or None)
        os.close(fd)
        try:
            status = writer.Write(sibling_tmp)
            if status != IFSelect_RetDone or not os.path.exists(sibling_tmp) or os.path.getsize(sibling_tmp) == 0:
                return False
            os.replace(sibling_tmp, abs_out)
            return True
        finally:
            if os.path.exists(sibling_tmp):
                try:
                    os.unlink(sibling_tmp)
                except OSError:
                    pass

    except Exception as e:
        print(f"STEP export failed: {e}", flush=True)
        import traceback
        traceback.print_exc()
        return False
