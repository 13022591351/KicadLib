"""
Mesh generation for 3D visualization.

Creates 3D meshes from board geometry with neutral-axis bend transformations applied.
"""

from dataclasses import dataclass, field
import math
import os
import threading
from typing import Optional

try:
    import numpy as np
    _NUMPY_AVAILABLE = True
except ImportError:
    np = None
    _NUMPY_AVAILABLE = False

try:
    from .geometry import (
        Polygon, LineSegment, BoardGeometry, PadGeometry,
        ComponentGeometry, subdivide_polygon, line_segment_to_ribbon,
        pad_to_polygon, component_to_box, stadium_to_polygon, circle_to_polygon,
    )
    from .bend_transform import (
        FoldDefinition, FoldRecipe, transform_point_and_normal,
        transform_points_and_normals_batch, clamp_bend_surface_offset,
    )
    from .markers import FoldMarker
    from .planar_subdivision import (
        split_board_into_regions, Region, find_containing_region,
        get_interior_test_point, subtract_polygons_from_outline, _ring_bbox,
    )
    from .model_loader import load_model, expand_kicad_vars, preload_step_models
    from .stackup import (
        BoardStackup, RemovalZone, EffectiveStackup,
        COLOR_RIGID_FR4, COLOR_FLEX_PI, COLOR_CAVITY_FR4, COLOR_FR4_CORE,
    )
    from .earcut import earcut_polygon_with_holes
except ImportError:
    from geometry import (
        Polygon, LineSegment, BoardGeometry, PadGeometry,
        ComponentGeometry, subdivide_polygon, line_segment_to_ribbon,
        pad_to_polygon, component_to_box, stadium_to_polygon, circle_to_polygon,
    )
    from bend_transform import (
        FoldDefinition, FoldRecipe, transform_point_and_normal,
        transform_points_and_normals_batch, clamp_bend_surface_offset,
    )
    from markers import FoldMarker
    from planar_subdivision import (
        split_board_into_regions, Region, find_containing_region,
        get_interior_test_point, subtract_polygons_from_outline, _ring_bbox,
    )
    from model_loader import load_model, expand_kicad_vars, preload_step_models
    from stackup import (
        BoardStackup, RemovalZone, EffectiveStackup,
        COLOR_RIGID_FR4, COLOR_FLEX_PI, COLOR_CAVITY_FR4, COLOR_FR4_CORE,
    )
    from earcut import earcut_polygon_with_holes


def signed_area(polygon: list[tuple[float, float]]) -> float:
    """Calculate signed area of polygon (+CCW, -CW)."""
    n = len(polygon)
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += polygon[i][0] * polygon[j][1]
        area -= polygon[j][0] * polygon[i][1]
    return area / 2.0


def ensure_ccw(polygon: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Ensure polygon is counter-clockwise ordered."""
    if signed_area(polygon) < 0:
        return list(reversed(polygon))
    return list(polygon)


def ensure_cw(polygon: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Ensure polygon is clockwise ordered."""
    if signed_area(polygon) > 0:
        return list(reversed(polygon))
    return list(polygon)


def point_in_polygon(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    """Check if point is inside polygon using ray casting."""
    x, y = point
    n = len(polygon)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def triangulate_with_holes(
    outer: list[tuple[float, float]],
    holes: list[list[tuple[float, float]]],
) -> tuple[list[tuple[int, int, int]], list[tuple[float, float]]]:
    """Triangulate a 2D polygon with arbitrary concave cutouts / drill holes using Mapbox Earcut."""
    return earcut_polygon_with_holes(outer, holes)


def triangulate_polygon(vertices: list[tuple[float, float]]) -> list[tuple[int, int, int]]:
    """Triangulate a simple 2D polygon using Mapbox Earcut."""
    if not vertices or len(vertices) < 3:
        return []
    tris, _ = earcut_polygon_with_holes(vertices, None)
    return tris


@dataclass
class Mesh:
    """A 3D mesh with vertices, faces, per-face colors, and analytical CAD metadata."""
    vertices: list[tuple[float, float, float]] = field(default_factory=list)
    faces: list[list[int]] = field(default_factory=list)
    colors: list[tuple[int, int, int]] = field(default_factory=list)
    face_is_substrate: list[bool] = field(default_factory=list)
    np_batches: list = field(default_factory=list)
    cylinder_axes: list[dict] = field(default_factory=list)
    substrate_cad_edges: list[tuple[tuple[float, float, float], tuple[float, float, float]]] = field(default_factory=list)

    def add_vertex(self, v: tuple[float, float, float]) -> int:
        """Add a vertex and return its index."""
        self.vertices.append(v)
        return len(self.vertices) - 1

    def add_face(self, indices: list[int], color: tuple[int, int, int] = None, is_substrate: bool = False):
        """Add a face (list of vertex indices)."""
        self.faces.append(indices)
        self.colors.append(color if color is not None else (51, 153, 51))
        self.face_is_substrate.append(bool(is_substrate))

    def add_triangle(self, v0: int, v1: int, v2: int, color: tuple[int, int, int] = None, is_substrate: bool = False):
        """Add a triangle face."""
        self.add_face([v0, v1, v2], color, is_substrate=is_substrate)

    def add_quad(self, v0: int, v1: int, v2: int, v3: int, color: tuple[int, int, int] = None, is_substrate: bool = False):
        """Add a quad face."""
        self.add_face([v0, v1, v2, v3], color, is_substrate=is_substrate)

    def add_numpy_batch(self, verts_np, faces_np, colors_np):
        """Append a pre-triangulated NumPy mesh batch without Python per-vertex overhead."""
        if verts_np is not None and faces_np is not None and len(verts_np) > 0 and len(faces_np) > 0:
            self.np_batches.append((verts_np, faces_np, colors_np))

    def merge(self, other: "Mesh"):
        """Merge another mesh into this one."""
        if other.vertices:
            offset = len(self.vertices)
            self.vertices.extend(other.vertices)
            for face in other.faces:
                self.faces.append([i + offset for i in face])
            if len(other.colors) == len(other.faces):
                self.colors.extend(other.colors)
            else:
                self.colors.extend([(51, 153, 51)] * len(other.faces))
            if len(other.face_is_substrate) == len(other.faces):
                self.face_is_substrate.extend(other.face_is_substrate)
            else:
                self.face_is_substrate.extend([False] * len(other.faces))
        if other.np_batches:
            self.np_batches.extend(other.np_batches)
        if other.cylinder_axes:
            self.cylinder_axes.extend(other.cylinder_axes)
        if other.substrate_cad_edges:
            self.substrate_cad_edges.extend(other.substrate_cad_edges)

    def get_bounds(self) -> tuple[tuple[float, float, float], tuple[float, float, float]] | None:
        """Return ((min_x, min_y, min_z), (max_x, max_y, max_z)) across finite vertices and NumPy batches."""
        mins = []
        maxs = []
        if self.vertices:
            if _NUMPY_AVAILABLE:
                v = np.asarray(self.vertices, dtype=np.float32)
                fin = np.all(np.isfinite(v), axis=1)
                if np.any(fin):
                    vf = v[fin]
                    mins.append(vf.min(axis=0))
                    maxs.append(vf.max(axis=0))
            else:
                pts = [p for p in self.vertices if math.isfinite(p[0]) and math.isfinite(p[1]) and math.isfinite(p[2])]
                if pts:
                    mins.append((min(p[0] for p in pts), min(p[1] for p in pts), min(p[2] for p in pts)))
                    maxs.append((max(p[0] for p in pts), max(p[1] for p in pts), max(p[2] for p in pts)))
        for v_np, _, _ in self.np_batches:
            if len(v_np) > 0:
                fin = np.all(np.isfinite(v_np), axis=1)
                if np.any(fin):
                    vf = v_np[fin]
                    mins.append(vf.min(axis=0))
                    maxs.append(vf.max(axis=0))
        if not mins:
            return None
        if _NUMPY_AVAILABLE:
            mn = np.min(np.asarray(mins, dtype=np.float32), axis=0)
            mx = np.max(np.asarray(maxs, dtype=np.float32), axis=0)
            return ((float(mn[0]), float(mn[1]), float(mn[2])), (float(mx[0]), float(mx[1]), float(mx[2])))
        return (
            (min(m[0] for m in mins), min(m[1] for m in mins), min(m[2] for m in mins)),
            (max(m[0] for m in maxs), max(m[1] for m in maxs), max(m[2] for m in maxs)),
        )

    def _pack_face_subset(self, verts: "np.ndarray", tri_idx: list, tri_col: list):
        if not tri_idx:
            return None, None, None
        idx_arr = np.asarray(tri_idx, dtype=np.int32)
        tris = verts[idx_arr]
        e1 = tris[:, 1, :] - tris[:, 0, :]
        e2 = tris[:, 2, :] - tris[:, 0, :]
        nrm = np.cross(e1, e2)
        lens = np.linalg.norm(nrm, axis=1, keepdims=True)
        valid = lens > 1e-10
        nrm = np.where(valid, nrm / np.where(valid, lens, 1.0), np.array([0.0, 0.0, 1.0], dtype=np.float32))
        nrm_rep = np.repeat(nrm[:, np.newaxis, :], 3, axis=1)
        col_arr = np.asarray(tri_col, dtype=np.float32) * (1.0 / 255.0)
        col_rep = np.repeat(col_arr[:, np.newaxis, :], 3, axis=1)
        return (
            np.ascontiguousarray(tris.reshape(-1, 3), dtype=np.float32),
            np.ascontiguousarray(nrm_rep.reshape(-1, 3), dtype=np.float32),
            np.ascontiguousarray(col_rep.reshape(-1, 3), dtype=np.float32),
        )

    def to_gl_arrays_grouped(self):
        """
        Pack mesh into three independent OpenGL triangle groups: `(copper, substrate, models)`.
        """
        if not _NUMPY_AVAILABLE:
            empty = (None, None, None)
            return empty, empty, empty

        cu_pos, cu_nrm, cu_col = [], [], []
        sub_pos, sub_nrm, sub_col = [], [], []
        mod_pos, mod_nrm, mod_col = [], [], []

        if self.vertices and self.faces:
            verts = np.asarray(self.vertices, dtype=np.float32)
            n_verts = len(verts)
            cu_idx, cu_c = [], []
            sub_idx, sub_c = [], []
            default_col = (51, 153, 51)
            colors_list = self.colors
            n_cols = len(colors_list)
            sub_flags = self.face_is_substrate
            n_flags = len(sub_flags)

            for i, face in enumerate(self.faces):
                fl = len(face)
                if fl < 3:
                    continue
                col = colors_list[i] if i < n_cols else default_col
                is_sub = sub_flags[i] if i < n_flags else False
                t_idx = sub_idx if is_sub else cu_idx
                t_col = sub_c if is_sub else cu_c
                f0 = face[0]
                if fl == 3:
                    if 0 <= f0 < n_verts and 0 <= face[1] < n_verts and 0 <= face[2] < n_verts:
                        t_idx.append((f0, face[1], face[2]))
                        t_col.append(col)
                elif fl == 4:
                    f1, f2, f3 = face[1], face[2], face[3]
                    if 0 <= f0 < n_verts and 0 <= f1 < n_verts and 0 <= f2 < n_verts and 0 <= f3 < n_verts:
                        t_idx.append((f0, f1, f2))
                        t_col.append(col)
                        t_idx.append((f0, f2, f3))
                        t_col.append(col)
                else:
                    for j in range(1, fl - 1):
                        fa, fb = face[j], face[j + 1]
                        if 0 <= f0 < n_verts and 0 <= fa < n_verts and 0 <= fb < n_verts:
                            t_idx.append((f0, fa, fb))
                            t_col.append(col)

            p, n, c = self._pack_face_subset(verts, cu_idx, cu_c)
            if p is not None:
                cu_pos.append(p)
                cu_nrm.append(n)
                cu_col.append(c)
            p, n, c = self._pack_face_subset(verts, sub_idx, sub_c)
            if p is not None:
                sub_pos.append(p)
                sub_nrm.append(n)
                sub_col.append(c)

        for v_np, f_np, c_np in self.np_batches:
            if len(v_np) == 0 or len(f_np) == 0:
                continue
            n_vnp = len(v_np)
            in_bounds = np.all((f_np >= 0) & (f_np < n_vnp), axis=1)
            if not np.all(in_bounds):
                f_np = f_np[in_bounds]
                if len(f_np) == 0:
                    continue
                c_np = c_np[in_bounds] if (c_np is not None and len(c_np) == len(in_bounds)) else None
            tris = v_np[f_np]
            fin = np.all(np.isfinite(tris.reshape(-1, 9)), axis=1)
            if not np.all(fin):
                tris = tris[fin]
                if len(tris) == 0:
                    continue
                c_np = c_np[fin] if (c_np is not None and len(c_np) == len(f_np)) else None
            e1 = tris[:, 1, :] - tris[:, 0, :]
            e2 = tris[:, 2, :] - tris[:, 0, :]
            nrm = np.cross(e1, e2)
            lens = np.linalg.norm(nrm, axis=1, keepdims=True)
            valid = lens > 1e-10
            nrm = np.where(valid, nrm / np.where(valid, lens, 1.0), np.array([0.0, 0.0, 1.0], dtype=np.float32))
            nrm_rep = np.repeat(nrm[:, np.newaxis, :], 3, axis=1)

            if c_np is not None and len(c_np) == len(tris):
                col_arr = c_np.astype(np.float32) * (1.0 / 255.0)
            else:
                col_arr = np.full((len(tris), 3), 180.0 / 255.0, dtype=np.float32)
            col_rep = np.repeat(col_arr[:, np.newaxis, :], 3, axis=1)

            mod_pos.append(tris.reshape(-1, 3))
            mod_nrm.append(nrm_rep.reshape(-1, 3))
            mod_col.append(col_rep.reshape(-1, 3))

        def _pack(ps, ns, cs):
            if not ps:
                return (None, None, None)
            return (
                np.ascontiguousarray(np.concatenate(ps, axis=0), dtype=np.float32),
                np.ascontiguousarray(np.concatenate(ns, axis=0), dtype=np.float32),
                np.ascontiguousarray(np.concatenate(cs, axis=0), dtype=np.float32),
            )

        return _pack(cu_pos, cu_nrm, cu_col), _pack(sub_pos, sub_nrm, sub_col), _pack(mod_pos, mod_nrm, mod_col)


COLOR_BOARD = COLOR_RIGID_FR4
COLOR_COPPER = (176, 134, 52)
COLOR_PAD = (191, 156, 59)
COLOR_STIFFENER = (132, 92, 50)
COLOR_FLEX_WALL = (172, 108, 28)


def _marker_geom_key(fm) -> tuple[float, float, float, float]:
    return (
        round(float(fm.center[0]), 3),
        round(float(fm.center[1]), 3),
        round(float(fm.axis[0]), 4),
        round(float(fm.axis[1]), 4),
    )


def _compute_fold_neutral_z(
    markers: list,
    regions: list[Region] | None,
    region_stackups: dict[int, EffectiveStackup] | None,
    stackup: BoardStackup | None = None,
    removal_zones: list[RemovalZone] | None = None,
    board_thickness: float = 1.6,
) -> dict[tuple, float]:
    """Compute each fold marker's physical neutral plane `0.5 * (eff.z_top + eff.z_bottom)`."""
    nz_map: dict[tuple, float] = {}
    all_markers: list = list(markers or [])
    seen_ids = {id(m) for m in all_markers}
    for r in (regions or []):
        for entry in (r.fold_recipe or []):
            fm = entry[0]
            if id(fm) not in seen_ids:
                seen_ids.add(id(fm))
                all_markers.append(fm)

    if not all_markers:
        return nz_map

    enabled_rz = [z for z in (removal_zones or []) if z.enabled]
    for fm in all_markers:
        gkey = _marker_geom_key(fm)
        if gkey in nz_map:
            continue

        best_eff: EffectiveStackup | None = None
        if regions and region_stackups:
            in_zone_regs = []
            for r in regions:
                for entry in (r.fold_recipe or []):
                    if entry[1] == "IN_ZONE" and (entry[0] is fm or _marker_geom_key(entry[0]) == gkey):
                        in_zone_regs.append(r)
                        break
            if in_zone_regs:
                # Prefer flex IN_ZONE region containing fm.center, else any flex IN_ZONE, else largest IN_ZONE
                flex_regs = [r for r in in_zone_regs if region_stackups.get(r.index) and region_stackups[r.index].is_flex]
                pool = flex_regs if flex_regs else in_zone_regs
                chosen = None
                for r in pool:
                    if point_in_polygon(fm.center, r.outline):
                        chosen = r
                        break
                if chosen is None:
                    chosen = max(pool, key=lambda r: abs(signed_area(r.outline)))
                best_eff = region_stackups.get(chosen.index)
            else:
                reg_c = find_containing_region(fm.center, regions)
                if reg_c is not None:
                    best_eff = region_stackups.get(reg_c.index)

        if best_eff is None and stackup is not None:
            covering = [z for z in enabled_rz if point_in_polygon(fm.center, z.polygon)]
            best_eff = stackup.compute_effective_stackup(covering) if covering else stackup.default_effective_stackup()

        if best_eff is not None:
            nz = 0.5 * (float(best_eff.z_top) + float(best_eff.z_bottom))
        else:
            explicit = getattr(fm, "neutral_z", None)
            nz = float(explicit) if (explicit is not None and explicit != 0.0) else -0.5 * float(board_thickness)

        nz_map[gkey] = nz

    return nz_map


def get_region_recipe(region: Region, fold_neutral_z: dict | None = None) -> FoldRecipe:
    """Get the fold recipe for a region with physical `neutral_z` populated."""
    if not hasattr(region, "fold_recipe") or not region.fold_recipe:
        return []
    result = []
    for entry in region.fold_recipe:
        fm = entry[0]
        classification = entry[1]
        entered_from_back = entry[2] if len(entry) > 2 else False
        nz = None
        if fold_neutral_z:
            nz = fold_neutral_z.get(_marker_geom_key(fm))
        result.append((FoldDefinition.from_marker(fm, neutral_z=nz), classification, entered_from_back))
    return result


def snap_to_plane(
    vertices: list[tuple[float, float, float]],
    normals: list[tuple[float, float, float]],
) -> list[tuple[float, float, float]]:
    """Snap vertices to their best-fit plane for flat regions."""
    if len(vertices) < 3:
        return vertices

    n0 = normals[0]
    for n in normals[1:]:
        dot = n0[0] * n[0] + n0[1] * n[1] + n0[2] * n[2]
        if abs(dot - 1.0) > 1e-6:
            return vertices

    avg_nx = sum(n[0] for n in normals) / len(normals)
    avg_ny = sum(n[1] for n in normals) / len(normals)
    avg_nz = sum(n[2] for n in normals) / len(normals)
    length = math.sqrt(avg_nx ** 2 + avg_ny ** 2 + avg_nz ** 2)
    if length < 1e-10:
        return vertices
    avg_nx /= length
    avg_ny /= length
    avg_nz /= length

    avg_x = sum(v[0] for v in vertices) / len(vertices)
    avg_y = sum(v[1] for v in vertices) / len(vertices)
    avg_z = sum(v[2] for v in vertices) / len(vertices)

    result = []
    for v in vertices:
        dist = (v[0] - avg_x) * avg_nx + (v[1] - avg_y) * avg_ny + (v[2] - avg_z) * avg_nz
        result.append((v[0] - dist * avg_nx, v[1] - dist * avg_ny, v[2] - dist * avg_nz))
    return result


_TOPOLOGY_CACHE: dict = {}
_TOPOLOGY_CACHE_LOCK = threading.Lock()
_TOPOLOGY_CACHE_MAX = 8


def _make_topology_cache_key(
    outline_verts: list,
    cutout_verts: list,
    markers: list,
    subdivide_length: float,
    num_bend_subdivisions: int,
    zone_polys: list,
):
    o_sig = tuple((round(v[0], 3), round(v[1], 3)) for v in outline_verts)
    c_sig = tuple(tuple((round(v[0], 3), round(v[1], 3)) for v in h) for h in cutout_verts)
    m_sig = tuple(
        (
            round(m.line_a_start[0], 3), round(m.line_a_start[1], 3),
            round(m.line_a_end[0], 3), round(m.line_a_end[1], 3),
            round(m.line_b_start[0], 3), round(m.line_b_start[1], 3),
            round(m.line_b_end[0], 3), round(m.line_b_end[1], 3),
        )
        for m in (markers or [])
    )
    z_sig = tuple(tuple((round(v[0], 3), round(v[1], 3)) for v in zp) for zp in (zone_polys or []))
    return (o_sig, c_sig, m_sig, round(subdivide_length, 3), int(num_bend_subdivisions), z_sig)


def _clone_regions_with_markers(regions: list[Region], markers: list[FoldMarker]) -> list[Region]:
    """Return shallow-cloned Region objects referencing the caller's live FoldMarker angles."""
    marker_map = {_marker_geom_key(m): m for m in (markers or [])}
    out: list[Region] = []
    for r in regions:
        updated_recipe = []
        for entry in (r.fold_recipe or []):
            old_m = entry[0]
            new_m = marker_map.get(_marker_geom_key(old_m), old_m)
            updated_recipe.append((new_m, entry[1], entry[2] if len(entry) > 2 else False))
        out.append(Region(
            outline=r.outline,
            holes=r.holes,
            index=r.index,
            fold_before=r.fold_before,
            fold_after=r.fold_after,
            fold_recipe=updated_recipe,
            representative_point=r.representative_point,
        ))
    return out


def _get_cached_regions_and_triangulations(
    outline_verts: list,
    cutout_verts: list,
    markers: list,
    subdivide_length: float,
    num_bend_subdivisions: int,
    zone_polys: list,
):
    key = _make_topology_cache_key(
        outline_verts, cutout_verts, markers, subdivide_length, num_bend_subdivisions, zone_polys
    )
    with _TOPOLOGY_CACHE_LOCK:
        cached = _TOPOLOGY_CACHE.get(key)
    if cached is not None:
        regions, region_2d_data = cached
        return _clone_regions_with_markers(regions, markers), region_2d_data

    regions = split_board_into_regions(
        outline_verts,
        cutout_verts,
        markers or [],
        num_bend_subdivisions=num_bend_subdivisions,
        zone_polygons=zone_polys,
    )

    region_2d_data = {}
    for region in regions:
        region_poly = Polygon(ensure_ccw(region.outline))
        subdivided = subdivide_polygon(region_poly, subdivide_length)
        subdivided_verts = [(v[0], v[1]) for v in subdivided.vertices]

        region_holes_2d = []
        for hole in region.holes:
            hole_poly = Polygon(ensure_cw(hole))
            sub_hole = subdivide_polygon(hole_poly, subdivide_length)
            region_holes_2d.append([(v[0], v[1]) for v in sub_hole.vertices])

        if region_holes_2d:
            triangles, _ = triangulate_with_holes(subdivided_verts, region_holes_2d)
        else:
            triangles = triangulate_polygon(subdivided_verts)

        region_2d_data[region.index] = {
            "subdivided_verts": subdivided_verts,
            "region_holes_2d": region_holes_2d,
            "triangles": triangles,
        }

    with _TOPOLOGY_CACHE_LOCK:
        if len(_TOPOLOGY_CACHE) >= _TOPOLOGY_CACHE_MAX:
            _TOPOLOGY_CACHE.pop(next(iter(_TOPOLOGY_CACHE)))
        _TOPOLOGY_CACHE[key] = (regions, region_2d_data)
    return _clone_regions_with_markers(regions, markers), region_2d_data


def _compute_region_stackups(
    regions: list[Region],
    thickness: float,
    stackup: BoardStackup = None,
    removal_zones: list[RemovalZone] = None,
) -> dict[int, EffectiveStackup]:
    """Map each Region.index to its local EffectiveStackup."""
    result: dict[int, EffectiveStackup] = {}
    if stackup is None:
        stackup = BoardStackup(total_thickness=thickness)
    enabled_zones = [z for z in (removal_zones or []) if z.enabled]

    for region in regions:
        if enabled_zones:
            pt = region.representative_point
            covering = [z for z in enabled_zones if point_in_polygon(pt, z.polygon)]
            result[region.index] = stackup.compute_effective_stackup(covering)
        else:
            result[region.index] = stackup.default_effective_stackup()
    return result


def _build_plated_barrel_matcher(drill_holes: list | None):
    """Build fast O(1) bucketed matcher for plated drill / slot wall facets."""
    if not drill_holes:
        return None
    buckets: dict[tuple[int, int], list[tuple[float, float, float, float, float, float]]] = {}
    cell = 4.0
    inv = 1.0 / cell
    has_any = False
    for dh in drill_holes:
        if not getattr(dh, "plated", True) or dh.diameter <= 0:
            continue
        has_any = True
        cx, cy = float(dh.center_x), float(dh.center_y)
        rx = float(dh.diameter) * 0.5
        dy_raw = float(getattr(dh, "diameter_y", 0.0) or 0.0)
        ry = dy_raw * 0.5 if dy_raw > 1e-4 else rx
        ang = math.radians(float(getattr(dh, "angle", 0.0) or 0.0))
        ca, sa = math.cos(-ang), math.sin(-ang)
        rmax = max(rx, ry) + 0.06
        bx0 = int(math.floor((cx - rmax) * inv))
        bx1 = int(math.floor((cx + rmax) * inv))
        by0 = int(math.floor((cy - rmax) * inv))
        by1 = int(math.floor((cy + rmax) * inv))
        rec = (cx, cy, rx, ry, ca, sa)
        for bx in range(bx0, bx1 + 1):
            for by in range(by0, by1 + 1):
                buckets.setdefault((bx, by), []).append(rec)
    if not has_any:
        return None

    def _pt_on_hole(px: float, py: float, rec: tuple[float, float, float, float, float, float]) -> bool:
        cx, cy, rx, ry, ca, sa = rec
        dx, dy = px - cx, py - cy
        if abs(rx - ry) <= 1e-4:
            return abs(math.hypot(dx, dy) - rx) <= max(0.035, rx * 0.08)
        lx = dx * ca - dy * sa
        ly = dx * sa + dy * ca
        if rx > ry:
            r = ry
            off = rx - r
            clamped_x = max(-off, min(off, lx))
            return abs(math.hypot(lx - clamped_x, ly) - r) <= max(0.035, r * 0.08)
        r = rx
        off = ry - r
        clamped_y = max(-off, min(off, ly))
        return abs(math.hypot(lx, ly - clamped_y) - r) <= max(0.035, r * 0.08)

    def _is_plated_edge(p1: tuple[float, float], p2: tuple[float, float]) -> bool:
        mx = 0.5 * (p1[0] + p2[0])
        my = 0.5 * (p1[1] + p2[1])
        cands = buckets.get((int(math.floor(mx * inv)), int(math.floor(my * inv))))
        if not cands:
            return False
        seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        for rec in cands:
            rmax = max(rec[2], rec[3])
            if seg_len <= rmax * 1.25 and _pt_on_hole(p1[0], p1[1], rec) and _pt_on_hole(p2[0], p2[1], rec):
                return True
        return False

    return _is_plated_edge


def create_board_mesh_with_regions(
    outline: Polygon,
    thickness: float,
    markers: list[FoldMarker] = None,
    subdivide_length: float = 1.0,
    cutouts: list[Polygon] = None,
    num_bend_subdivisions: int = 1,
    apply_bend: bool = True,
    regions: list[Region] = None,
    region_2d_data: dict = None,
    region_stackups: dict = None,
    fold_neutral_z: dict = None,
    plated_drill_holes: list = None,
) -> Mesh:
    """Create a 3D mesh for the board, split by fold regions and Rigid-Flex/Cavity zones."""
    if not outline.vertices:
        return Mesh()

    mesh = Mesh()
    cutouts = cutouts or []

    if regions is None or region_2d_data is None:
        outline_verts = [(v[0], v[1]) for v in outline.vertices]
        cutout_verts = [[(v[0], v[1]) for v in c.vertices] for c in cutouts]
        regions, region_2d_data = _get_cached_regions_and_triangulations(
            outline_verts, cutout_verts, markers, subdivide_length, num_bend_subdivisions, []
        )

    if fold_neutral_z is None and markers:
        fold_neutral_z = _compute_fold_neutral_z(
            markers, regions, region_stackups, board_thickness=thickness
        )

    is_plated_edge = _build_plated_barrel_matcher(plated_drill_holes)

    def _ekey2d(a: tuple[float, float], b: tuple[float, float]):
        ka = (int(round(a[0] * 100)), int(round(a[1] * 100)))
        kb = (int(round(b[0] * 100)), int(round(b[1] * 100)))
        return (ka, kb) if ka <= kb else (kb, ka)

    edge_z_map: dict[tuple, list[tuple[float, float]]] = {}
    for region in regions:
        eff = region_stackups.get(region.index) if region_stackups else None
        zt = eff.z_top if eff is not None else 0.0
        zb = eff.z_bottom if eff is not None else -thickness
        sv = region_2d_data[region.index]["subdivided_verts"]
        nsv = len(sv)
        for i in range(nsv):
            edge_z_map.setdefault(_ekey2d(sv[i], sv[(i + 1) % nsv]), []).append((zt, zb))
        for h2d in region_2d_data[region.index]["region_holes_2d"]:
            nh2 = len(h2d)
            for i in range(nh2):
                edge_z_map.setdefault(_ekey2d(h2d[i], h2d[(i + 1) % nh2]), []).append((zt, zb))

    corner_cos = math.cos(math.radians(22.0))

    def _is_sharp_corner_2d(pts: list[tuple[float, float]], idx: int) -> bool:
        m = len(pts)
        if m < 3:
            return False
        p_prev = pts[(idx - 1) % m]
        p_curr = pts[idx]
        p_next = pts[(idx + 1) % m]
        d1x, d1y = p_curr[0] - p_prev[0], p_curr[1] - p_prev[1]
        d2x, d2y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
        l1 = math.hypot(d1x, d1y)
        l2 = math.hypot(d2x, d2y)
        if l1 < 1e-6 or l2 < 1e-6:
            return False
        dot = (d1x * d2x + d1y * d2y) / (l1 * l2)
        return dot < corner_cos

    def _subtract_z_intervals(z_bot: float, z_top: float, neighbor_intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
        bands = [(z_bot, z_top)]
        for nzt, nzb in neighbor_intervals:
            lo, hi = (nzb, nzt) if nzb <= nzt else (nzt, nzb)
            nxt = []
            for a, b in bands:
                if hi <= a + 1e-4 or lo >= b - 1e-4:
                    nxt.append((a, b))
                else:
                    if lo > a + 1e-4:
                        nxt.append((a, lo))
                    if hi < b - 1e-4:
                        nxt.append((hi, b))
            bands = nxt
            if not bands:
                break
        return [(a, b) for a, b in bands if b - a > 1e-3]

    for region in regions:
        eff = region_stackups.get(region.index) if region_stackups else None
        z_top = eff.z_top if eff is not None else 0.0
        z_bottom = eff.z_bottom if eff is not None else -thickness
        top_color = (eff.top_color or eff.material_color) if eff is not None else COLOR_BOARD
        bottom_color = (eff.bottom_color or eff.material_color) if eff is not None else COLOR_BOARD

        r2d = region_2d_data[region.index]
        subdivided_verts = r2d["subdivided_verts"]
        region_holes_2d = r2d["region_holes_2d"]
        triangles = r2d["triangles"]

        region_recipe = get_region_recipe(region, fold_neutral_z=fold_neutral_z) if apply_bend else []
        is_in_zone = any(entry[1] == "IN_ZONE" for entry in region_recipe)
        lift_zt = clamp_bend_surface_offset(z_top, region_recipe) if is_in_zone else z_top
        lift_zb = clamp_bend_surface_offset(z_bottom, region_recipe) if is_in_zone else z_bottom

        base_verts, vertex_normals = transform_points_and_normals_batch(subdivided_verts, region_recipe)

        top_vertices = [
            (v3d[0] + nm[0] * lift_zt, v3d[1] + nm[1] * lift_zt, v3d[2] + nm[2] * lift_zt)
            for v3d, nm in zip(base_verts, vertex_normals)
        ]
        bottom_vertices = [
            (v3d[0] + nm[0] * lift_zb, v3d[1] + nm[1] * lift_zb, v3d[2] + nm[2] * lift_zb)
            for v3d, nm in zip(base_verts, vertex_normals)
        ]
        if not is_in_zone:
            top_vertices = snap_to_plane(top_vertices, vertex_normals)
            bottom_vertices = snap_to_plane(bottom_vertices, vertex_normals)

        n = len(top_vertices)
        top_indices = [mesh.add_vertex(v) for v in top_vertices]
        bottom_indices = [mesh.add_vertex(v) for v in bottom_vertices]

        seam_top = []
        seam_bot = []
        edge_exposed_bands: list[list[tuple[float, float]]] = []
        for i in range(n):
            j = (i + 1) % n
            zs_all = edge_z_map.get(_ekey2d(subdivided_verts[i], subdivided_verts[j]), ())
            neighbors = []
            removed_self = False
            for zt2, zb2 in zs_all:
                if not removed_self and abs(zt2 - z_top) < 1e-4 and abs(zb2 - z_bottom) < 1e-4:
                    removed_self = True
                    continue
                neighbors.append((zt2, zb2))
            same_top = any(abs(zt2 - z_top) < 0.02 for zt2, _ in neighbors)
            same_bot = any(abs(zb2 - z_bottom) < 0.02 for _, zb2 in neighbors)
            seam_top.append(same_top)
            seam_bot.append(same_bot)
            exposed = _subtract_z_intervals(z_bottom, z_top, neighbors) if neighbors else [(z_bottom, z_top)]
            edge_exposed_bands.append(exposed)
            if not same_top:
                mesh.substrate_cad_edges.append((top_vertices[i], top_vertices[j]))
            if not same_bot:
                mesh.substrate_cad_edges.append((bottom_vertices[i], bottom_vertices[j]))

        for i in range(n):
            prev_i = (i - 1) % n
            is_internal_corner = seam_top[i] and seam_bot[i] and seam_top[prev_i] and seam_bot[prev_i]
            if not is_internal_corner and _is_sharp_corner_2d(subdivided_verts, i):
                bands_here = edge_exposed_bands[i] or edge_exposed_bands[prev_i]
                v3d, nm = base_verts[i], vertex_normals[i]
                for zb_s, zt_s in bands_here:
                    czt = clamp_bend_surface_offset(zt_s, region_recipe) if is_in_zone else zt_s
                    czb = clamp_bend_surface_offset(zb_s, region_recipe) if is_in_zone else zb_s
                    pa = (v3d[0] + nm[0] * czt, v3d[1] + nm[1] * czt, v3d[2] + nm[2] * czt)
                    pb = (v3d[0] + nm[0] * czb, v3d[1] + nm[1] * czb, v3d[2] + nm[2] * czb)
                    mesh.substrate_cad_edges.append((pa, pb))

        hole_top_indices = []
        hole_bottom_indices = []
        hole_wall_specs: list[tuple[list[int], list[int], list, list, list[list[tuple[float, float]]], list[tuple[float, float]]]] = []

        for hole_2d in region_holes_2d:
            h_base, h_nrms = transform_points_and_normals_batch(hole_2d, region_recipe)
            ht_verts = [
                (v3d[0] + nm[0] * lift_zt, v3d[1] + nm[1] * lift_zt, v3d[2] + nm[2] * lift_zt)
                for v3d, nm in zip(h_base, h_nrms)
            ]
            hb_verts = [
                (v3d[0] + nm[0] * lift_zb, v3d[1] + nm[1] * lift_zb, v3d[2] + nm[2] * lift_zb)
                for v3d, nm in zip(h_base, h_nrms)
            ]
            if not is_in_zone:
                ht_verts = snap_to_plane(ht_verts, h_nrms)
                hb_verts = snap_to_plane(hb_verts, h_nrms)

            nh = len(ht_verts)
            h_seam_top: list[bool] = []
            h_seam_bot: list[bool] = []
            h_exposed_bands: list[list[tuple[float, float]]] = []
            for i in range(nh):
                j = (i + 1) % nh
                zs_all = edge_z_map.get(_ekey2d(hole_2d[i], hole_2d[j]), ())
                neighbors = []
                removed_self = False
                for zt2, zb2 in zs_all:
                    if not removed_self and abs(zt2 - z_top) < 1e-4 and abs(zb2 - z_bottom) < 1e-4:
                        removed_self = True
                        continue
                    neighbors.append((zt2, zb2))
                same_top = any(abs(zt2 - z_top) < 0.02 for zt2, _ in neighbors)
                same_bot = any(abs(zb2 - z_bottom) < 0.02 for _, zb2 in neighbors)
                h_seam_top.append(same_top)
                h_seam_bot.append(same_bot)
                exposed = _subtract_z_intervals(z_bottom, z_top, neighbors) if neighbors else [(z_bottom, z_top)]
                h_exposed_bands.append(exposed)
                if not same_top:
                    mesh.substrate_cad_edges.append((ht_verts[i], ht_verts[j]))
                if not same_bot:
                    mesh.substrate_cad_edges.append((hb_verts[i], hb_verts[j]))

            for i in range(nh):
                prev_i = (i - 1) % nh
                is_internal_corner = h_seam_top[i] and h_seam_bot[i] and h_seam_top[prev_i] and h_seam_bot[prev_i]
                if not is_internal_corner and _is_sharp_corner_2d(hole_2d, i):
                    bands_here = h_exposed_bands[i] or h_exposed_bands[prev_i]
                    v3d, nm = h_base[i], h_nrms[i]
                    for zb_s, zt_s in bands_here:
                        czt = clamp_bend_surface_offset(zt_s, region_recipe) if is_in_zone else zt_s
                        czb = clamp_bend_surface_offset(zb_s, region_recipe) if is_in_zone else zb_s
                        pa = (v3d[0] + nm[0] * czt, v3d[1] + nm[1] * czt, v3d[2] + nm[2] * czt)
                        pb = (v3d[0] + nm[0] * czb, v3d[1] + nm[1] * czb, v3d[2] + nm[2] * czb)
                        mesh.substrate_cad_edges.append((pa, pb))

            ht_indices = [mesh.add_vertex(v) for v in ht_verts]
            hb_indices = [mesh.add_vertex(v) for v in hb_verts]
            hole_top_indices.append(ht_indices)
            hole_bottom_indices.append(hb_indices)
            hole_wall_specs.append((ht_indices, hb_indices, h_base, h_nrms, h_exposed_bands, hole_2d))

        if region_holes_2d:
            all_top = list(top_indices)
            all_bottom = list(bottom_indices)
            for ht_idx, hb_idx in zip(hole_top_indices, hole_bottom_indices):
                all_top.extend(ht_idx)
                all_bottom.extend(hb_idx)

            for tri in triangles:
                mesh.add_triangle(all_top[tri[0]], all_top[tri[1]], all_top[tri[2]], top_color, is_substrate=True)
            for tri in triangles:
                mesh.add_triangle(all_bottom[tri[0]], all_bottom[tri[2]], all_bottom[tri[1]], bottom_color, is_substrate=True)
        else:
            for tri in triangles:
                mesh.add_triangle(top_indices[tri[0]], top_indices[tri[1]], top_indices[tri[2]], top_color, is_substrate=True)
            for tri in triangles:
                mesh.add_triangle(bottom_indices[tri[0]], bottom_indices[tri[2]], bottom_indices[tri[1]], bottom_color, is_substrate=True)

        wall_color = COLOR_FLEX_WALL if (eff is not None and eff.is_flex) else COLOR_FR4_CORE
        for i in range(n):
            bands = edge_exposed_bands[i]
            if not bands:
                continue
            j = (i + 1) % n
            edge_col = (
                COLOR_PAD
                if (is_plated_edge is not None and is_plated_edge(subdivided_verts[i], subdivided_verts[j]))
                else wall_color
            )
            if len(bands) == 1 and abs(bands[0][0] - z_bottom) < 1e-4 and abs(bands[0][1] - z_top) < 1e-4:
                mesh.add_quad(top_indices[i], bottom_indices[i], bottom_indices[j], top_indices[j], edge_col, is_substrate=True)
            else:
                vi_b, ni = base_verts[i], vertex_normals[i]
                vj_b, nj = base_verts[j], vertex_normals[j]
                for zb_s, zt_s in bands:
                    czt = clamp_bend_surface_offset(zt_s, region_recipe) if is_in_zone else zt_s
                    czb = clamp_bend_surface_offset(zb_s, region_recipe) if is_in_zone else zb_s
                    ti = mesh.add_vertex((vi_b[0] + ni[0] * czt, vi_b[1] + ni[1] * czt, vi_b[2] + ni[2] * czt))
                    bi = mesh.add_vertex((vi_b[0] + ni[0] * czb, vi_b[1] + ni[1] * czb, vi_b[2] + ni[2] * czb))
                    bj = mesh.add_vertex((vj_b[0] + nj[0] * czb, vj_b[1] + nj[1] * czb, vj_b[2] + nj[2] * czb))
                    tj = mesh.add_vertex((vj_b[0] + nj[0] * czt, vj_b[1] + nj[1] * czt, vj_b[2] + nj[2] * czt))
                    mesh.add_quad(ti, bi, bj, tj, edge_col, is_substrate=True)

        for ht_idx, hb_idx, h_base, h_nrms, h_exposed_bands, h_2d in hole_wall_specs:
            nh = len(ht_idx)
            hole_is_plated = (
                is_plated_edge is not None
                and nh >= 3
                and is_plated_edge(h_2d[0], h_2d[1])
                and is_plated_edge(h_2d[nh // 2], h_2d[(nh // 2 + 1) % nh])
            )
            for i in range(nh):
                bands = h_exposed_bands[i]
                if not bands:
                    continue
                j = (i + 1) % nh
                h_col = (
                    COLOR_PAD
                    if (hole_is_plated or (is_plated_edge is not None and is_plated_edge(h_2d[i], h_2d[j])))
                    else wall_color
                )
                if len(bands) == 1 and abs(bands[0][0] - z_bottom) < 1e-4 and abs(bands[0][1] - z_top) < 1e-4:
                    mesh.add_quad(ht_idx[j], ht_idx[i], hb_idx[i], hb_idx[j], h_col, is_substrate=True)
                else:
                    vi_b, ni = h_base[i], h_nrms[i]
                    vj_b, nj = h_base[j], h_nrms[j]
                    for zb_s, zt_s in bands:
                        czt = clamp_bend_surface_offset(zt_s, region_recipe) if is_in_zone else zt_s
                        czb = clamp_bend_surface_offset(zb_s, region_recipe) if is_in_zone else zb_s
                        ti = mesh.add_vertex((vi_b[0] + ni[0] * czt, vi_b[1] + ni[1] * czt, vi_b[2] + ni[2] * czt))
                        bi = mesh.add_vertex((vi_b[0] + ni[0] * czb, vi_b[1] + ni[1] * czb, vi_b[2] + ni[2] * czb))
                        bj = mesh.add_vertex((vj_b[0] + nj[0] * czb, vj_b[1] + nj[1] * czb, vj_b[2] + nj[2] * czb))
                        tj = mesh.add_vertex((vj_b[0] + nj[0] * czt, vj_b[1] + nj[1] * czt, vj_b[2] + nj[2] * czt))
                        mesh.add_quad(tj, ti, bi, bj, h_col, is_substrate=True)

    return mesh


def _compute_copper_surface_z(
    layer_name: str,
    z_offset: float,
    pcb_thickness: float,
    stackup: BoardStackup = None,
    eff: EffectiveStackup = None,
    is_pour: bool = False,
) -> tuple[float, bool]:
    """
    Determine Z offset and winding flip for a copper element on `layer_name`.
    Outer layers track `eff.z_top` / `eff.z_bottom`; buried inner layers stay at their
    physical stackup `z_mid` (never teleporting onto a milled cavity floor).
    """
    if layer_name == "F.Cu":
        return ((eff.z_top if eff is not None else 0.0) + z_offset, False)
    if layer_name == "B.Cu":
        return ((eff.z_bottom if eff is not None else -pcb_thickness) - z_offset, True)

    if stackup is not None:
        base_z = stackup.get_copper_layer_z(layer_name, surface_offset=z_offset)
        sep = -0.002 if is_pour else 0.002
        return (base_z + sep, False)

    return (-0.5 * pcb_thickness + (-0.002 if is_pour else 0.002), False)


def _is_copper_layer_active(
    layer_name: str,
    eff: EffectiveStackup | None,
    stackup: BoardStackup | None = None,
) -> bool:
    if eff is None:
        return True
    if layer_name in eff.removed_copper_layers or layer_name not in eff.active_copper_layers:
        return False
    if layer_name not in ("F.Cu", "B.Cu") and stackup is not None:
        lyr = stackup.get_layer(layer_name)
        if lyr is not None and (lyr.z_mid > eff.z_top + 1e-4 or lyr.z_mid < eff.z_bottom - 1e-4):
            return False
    return True


def create_trace_mesh(
    segment: LineSegment,
    z_offset: float,
    regions: list[Region] = None,
    subdivisions: int = 20,
    pcb_thickness: float = 0.0,
    stackup: BoardStackup = None,
    region_stackups: dict = None,
    apply_bend: bool = True,
    removal_zones: list[RemovalZone] = None,
    fold_neutral_z: dict = None,
) -> Mesh:
    """Create a 3D mesh for a copper trace on any copper layer (F.Cu, In*.Cu, B.Cu)."""
    mesh = Mesh()
    ribbon = line_segment_to_ribbon(segment)
    if len(ribbon.vertices) != 4:
        return mesh

    layer_name = segment.layer
    v0, v1, v2, v3 = ribbon.vertices
    trace_color = COLOR_COPPER if layer_name in ("F.Cu", "B.Cu") else (215, 140, 60)

    # Fast single-flat-region check (turns 5,000 traces + 1,000 holes into O(1) per trace!)
    single_flat_reg: Region | None = None
    if regions:
        rmin_x = min(v0[0], v1[0], v2[0], v3[0])
        rmax_x = max(v0[0], v1[0], v2[0], v3[0])
        rmin_y = min(v0[1], v1[1], v2[1], v3[1])
        rmax_y = max(v0[1], v1[1], v2[1], v3[1])
        mid_xy = (0.5 * (segment.start[0] + segment.end[0]), 0.5 * (segment.start[1] + segment.end[1]))

        overlapping_regs = [
            r for r in regions
            if not (rmax_x < r.outer_bbox[0] or rmin_x > r.outer_bbox[2] or rmax_y < r.outer_bbox[1] or rmin_y > r.outer_bbox[3])
        ]
        if len(overlapping_regs) == 1:
            cand = overlapping_regs[0]
            is_in_z = apply_bend and any(e[1] == "IN_ZONE" for e in (cand.fold_recipe or []))
            if not is_in_z:
                has_rz_overlap = False
                for rz in (removal_zones or ()):
                    if rz.enabled and rz.polygon:
                        zb = _ring_bbox(rz.polygon)
                        if not (rmax_x < zb[0] or rmin_x > zb[2] or rmax_y < zb[1] or rmin_y > zb[3]):
                            has_rz_overlap = True
                            break
                if not has_rz_overlap or (region_stackups and cand.index in region_stackups):
                    if find_containing_region(mid_xy, [cand]) is not None:
                        single_flat_reg = cand

    if single_flat_reg is not None or not regions:
        eff = region_stackups.get(single_flat_reg.index) if (single_flat_reg and region_stackups) else None
        if not _is_copper_layer_active(layer_name, eff, stackup):
            return mesh
        if eff is None and removal_zones:
            mid_xy = (0.5 * (segment.start[0] + segment.end[0]), 0.5 * (segment.start[1] + segment.end[1]))
            cu_all = stackup.copper_layers if stackup else ["F.Cu", "B.Cu"]
            for rz in removal_zones:
                if rz.enabled and point_in_polygon(mid_xy, rz.polygon):
                    if layer_name in rz.get_removed_layers(cu_all, stackup):
                        return mesh

        recipe = get_region_recipe(single_flat_reg, fold_neutral_z=fold_neutral_z) if (single_flat_reg and apply_bend) else []
        total_offset, is_bottom = _compute_copper_surface_z(layer_name, z_offset, pcb_thickness, stackup, eff)
        pts_3d, nrms = transform_points_and_normals_batch([v0, v1, v3, v2], recipe)
        i_e1_0 = mesh.add_vertex((pts_3d[0][0] + nrms[0][0] * total_offset, pts_3d[0][1] + nrms[0][1] * total_offset, pts_3d[0][2] + nrms[0][2] * total_offset))
        i_e1_1 = mesh.add_vertex((pts_3d[1][0] + nrms[1][0] * total_offset, pts_3d[1][1] + nrms[1][1] * total_offset, pts_3d[1][2] + nrms[1][2] * total_offset))
        i_e2_0 = mesh.add_vertex((pts_3d[2][0] + nrms[2][0] * total_offset, pts_3d[2][1] + nrms[2][1] * total_offset, pts_3d[2][2] + nrms[2][2] * total_offset))
        i_e2_1 = mesh.add_vertex((pts_3d[3][0] + nrms[3][0] * total_offset, pts_3d[3][1] + nrms[3][1] * total_offset, pts_3d[3][2] + nrms[3][2] * total_offset))
        if is_bottom:
            mesh.add_quad(i_e1_0, i_e1_1, i_e2_1, i_e2_0, trace_color)
        else:
            mesh.add_quad(i_e2_0, i_e2_1, i_e1_1, i_e1_0, trace_color)
        return mesh

    seg_len = segment.length
    n_sub = max(2, min(120, max(subdivisions if seg_len > 2.0 else 2, int(math.ceil(seg_len / 1.5)))))

    edge1_points = []
    edge2_points = []
    sample_active = []
    sample_bottom = []
    recipe_cache: dict[int, FoldRecipe] = {}

    def _recipe_for(reg: Region | None) -> FoldRecipe:
        if reg is None or not apply_bend:
            return []
        if reg.index not in recipe_cache:
            recipe_cache[reg.index] = get_region_recipe(reg, fold_neutral_z=fold_neutral_z)
        return recipe_cache[reg.index]

    cu_all = stackup.copper_layers if stackup else ["F.Cu", "B.Cu"]

    for i in range(n_sub + 1):
        t = i / n_sub
        p1 = (v0[0] + t * (v1[0] - v0[0]), v0[1] + t * (v1[1] - v0[1]))
        p2 = (v3[0] + t * (v2[0] - v3[0]), v3[1] + t * (v2[1] - v3[1]))
        pmid = ((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5)

        reg_mid = find_containing_region(pmid, regions)
        reg1 = find_containing_region(p1, regions)
        reg2 = find_containing_region(p2, regions)
        reg_eff = reg_mid or reg1 or reg2

        eff = region_stackups.get(reg_eff.index) if (reg_eff and region_stackups) else None
        removed = not _is_copper_layer_active(layer_name, eff, stackup)
        if not removed and eff is None and removal_zones:
            for rz in removal_zones:
                if rz.enabled and point_in_polygon(pmid, rz.polygon):
                    if layer_name in rz.get_removed_layers(cu_all, stackup):
                        removed = True
                        break

        sample_active.append(not removed)
        if removed:
            edge1_points.append(None)
            edge2_points.append(None)
            sample_bottom.append(layer_name == "B.Cu")
            continue

        r1 = reg1 or reg_eff
        r2 = reg2 or reg_eff
        recipe1 = _recipe_for(r1)
        recipe2 = _recipe_for(r2)

        p1_3d, n1 = transform_point_and_normal(p1, recipe1)
        p2_3d, n2 = transform_point_and_normal(p2, recipe2)

        total_offset, is_bottom = _compute_copper_surface_z(layer_name, z_offset, pcb_thickness, stackup, eff)
        off1 = clamp_bend_surface_offset(total_offset, recipe1)
        off2 = clamp_bend_surface_offset(total_offset, recipe2)
        sample_bottom.append(is_bottom)

        edge1_points.append((p1_3d[0] + n1[0] * off1, p1_3d[1] + n1[1] * off1, p1_3d[2] + n1[2] * off1))
        edge2_points.append((p2_3d[0] + n2[0] * off2, p2_3d[1] + n2[1] * off2, p2_3d[2] + n2[2] * off2))

    edge1_indices = [mesh.add_vertex(p) if p is not None else -1 for p in edge1_points]
    edge2_indices = [mesh.add_vertex(p) if p is not None else -1 for p in edge2_points]

    for i in range(n_sub):
        if not (sample_active[i] and sample_active[i + 1]):
            continue
        if sample_bottom[i]:
            mesh.add_quad(edge1_indices[i], edge1_indices[i + 1], edge2_indices[i + 1], edge2_indices[i], trace_color)
        else:
            mesh.add_quad(edge2_indices[i], edge2_indices[i + 1], edge1_indices[i + 1], edge1_indices[i], trace_color)

    return mesh


def create_pad_mesh(
    pad: PadGeometry,
    z_offset: float,
    regions: list[Region] = None,
    pcb_thickness: float = 0.0,
    stackup: BoardStackup = None,
    region_stackups: dict = None,
    apply_bend: bool = True,
    fold_neutral_z: dict = None,
) -> Mesh:
    """
    Create a 3D mesh for a copper pad aligned to active `F.Cu` / `B.Cu` surfaces,
    punching circular or oval drill cutouts at `pad.drill_center`.
    """
    mesh = Mesh()
    if getattr(pad, "pad_type", "smd") == "np_thru_hole":
        return mesh

    poly = pad_to_polygon(pad)
    if len(poly.vertices) < 3:
        return mesh

    containing_region = None
    region_recipe = []
    if regions:
        containing_region = find_containing_region(pad.center, regions)
        if not containing_region:
            for v in poly.vertices:
                containing_region = find_containing_region((v[0], v[1]), regions)
                if containing_region:
                    break
        if not containing_region:
            containing_region = _find_nearest_region(pad.center, regions, ignore_holes=True)
        if containing_region and apply_bend:
            region_recipe = get_region_recipe(containing_region, fold_neutral_z=fold_neutral_z)

    eff = region_stackups.get(containing_region.index) if (containing_region and region_stackups) else None
    has_drill = pad.drill > 0
    pad_layers = getattr(pad, "layers", None) or []
    is_both_outer = any(l in ("*.Cu", "F&B.Cu") for l in pad_layers) or (
        "F.Cu" in pad_layers and "B.Cu" in pad_layers
    )

    target_surfaces: list[tuple[float, bool]] = []
    if has_drill or is_both_outer:
        has_top_cu = (not pad_layers) or is_both_outer or ("F.Cu" in pad_layers)
        has_bot_cu = (not pad_layers) or is_both_outer or ("B.Cu" in pad_layers)
        if has_top_cu and _is_copper_layer_active("F.Cu", eff, stackup):
            zt = eff.z_top if eff is not None else 0.0
            target_surfaces.append((zt + z_offset, False))
        if has_bot_cu and _is_copper_layer_active("B.Cu", eff, stackup):
            zb = eff.z_bottom if eff is not None else -pcb_thickness
            target_surfaces.append((zb - z_offset, True))
        if not target_surfaces:
            return mesh
    else:
        if not _is_copper_layer_active(pad.layer, eff, stackup):
            return mesh
        if pad.layer not in ("F.Cu", "B.Cu") and eff is not None and stackup is not None:
            lyr = stackup.get_layer(pad.layer)
            if lyr is not None:
                if eff.z_top <= lyr.z_top + 1e-3:
                    target_surfaces.append((eff.z_top + z_offset, False))
                elif eff.z_bottom >= lyr.z_bottom - 1e-3:
                    target_surfaces.append((eff.z_bottom - z_offset, True))
        if not target_surfaces:
            target_surfaces.append(_compute_copper_surface_z(pad.layer, z_offset, pcb_thickness, stackup, eff))

    outer_2d = ensure_ccw([(v[0], v[1]) for v in poly.vertices])
    holes_2d: list[list[tuple[float, float]]] = []
    if has_drill:
        dcx, dcy = pad.drill_center if getattr(pad, "drill_center", None) is not None else pad.center
        dy = getattr(pad, "drill_size_y", 0.0) or 0.0
        if dy > 0.0 and abs(dy - pad.drill) > 1e-4:
            raw_hole = stadium_to_polygon(dcx, dcy, pad.drill, dy, pad.angle, segments=24).vertices
        else:
            raw_hole = circle_to_polygon(dcx, dcy, pad.drill * 0.5, segments=24).vertices

        if all(point_in_polygon(hp, outer_2d) for hp in raw_hole):
            holes_2d = [ensure_cw(raw_hole)]
        else:
            notched_outer, extra_holes = subtract_polygons_from_outline(outer_2d, [raw_hole])
            if len(notched_outer) < 3 or abs(signed_area(notched_outer)) < 1e-7:
                return mesh
            outer_2d = notched_outer
            holes_2d = [ensure_cw(h) for h in extra_holes]

    triangles, combined_2d = triangulate_with_holes(outer_2d, holes_2d)
    if not triangles:
        return mesh

    base_3d, nrms_3d = transform_points_and_normals_batch(combined_2d, region_recipe)

    for total_offset, is_back_layer in target_surfaces:
        clamped_off = clamp_bend_surface_offset(total_offset, region_recipe)
        all_indices = [
            mesh.add_vertex((v3d[0] + nm[0] * clamped_off, v3d[1] + nm[1] * clamped_off, v3d[2] + nm[2] * clamped_off))
            for v3d, nm in zip(base_3d, nrms_3d)
        ]
        for tri in triangles:
            if is_back_layer:
                mesh.add_triangle(all_indices[tri[0]], all_indices[tri[2]], all_indices[tri[1]], COLOR_PAD)
            else:
                mesh.add_triangle(all_indices[tri[0]], all_indices[tri[1]], all_indices[tri[2]], COLOR_PAD)

    return mesh


def _append_via_rings(
    mesh: Mesh,
    vias: list,
    z_offset: float,
    regions: list[Region] | None,
    pcb_thickness: float,
    stackup: BoardStackup | None,
    region_stackups: dict | None,
    apply_bend: bool,
    fold_neutral_z: dict | None,
) -> None:
    """Append lightweight copper annular rings on active F.Cu / B.Cu for vias."""
    if not vias:
        return
    n_seg = 12
    unit_cos = [math.cos(2.0 * math.pi * k / n_seg) for k in range(n_seg)]
    unit_sin = [math.sin(2.0 * math.pi * k / n_seg) for k in range(n_seg)]

    for via in vias[:1500]:
        r_out = float(via.size) * 0.5
        r_in = float(via.drill) * 0.5
        if r_out <= r_in + 1e-3 or r_out <= 0.0:
            continue
        vx, vy = via.position
        reg = _find_nearest_region((vx, vy), regions, ignore_holes=True) if regions else None
        eff = region_stackups.get(reg.index) if (reg and region_stackups) else None
        recipe = get_region_recipe(reg, fold_neutral_z=fold_neutral_z) if (reg and apply_bend) else []

        surfaces: list[tuple[float, bool]] = []
        if "F.Cu" in via.layers and _is_copper_layer_active("F.Cu", eff, stackup):
            surfaces.append(((eff.z_top if eff is not None else 0.0) + z_offset, False))
        if "B.Cu" in via.layers and _is_copper_layer_active("B.Cu", eff, stackup):
            surfaces.append(((eff.z_bottom if eff is not None else -pcb_thickness) - z_offset, True))
        if not surfaces:
            continue

        pts_2d = [(vx + r_out * c, vy + r_out * s) for c, s in zip(unit_cos, unit_sin)] + [
            (vx + r_in * c, vy + r_in * s) for c, s in zip(unit_cos, unit_sin)
        ]
        base_3d, nrms = transform_points_and_normals_batch(pts_2d, recipe)
        for surf_z, is_back in surfaces:
            cz = clamp_bend_surface_offset(surf_z, recipe)
            idx_out = [
                mesh.add_vertex((base_3d[k][0] + nrms[k][0] * cz, base_3d[k][1] + nrms[k][1] * cz, base_3d[k][2] + nrms[k][2] * cz))
                for k in range(n_seg)
            ]
            idx_in = [
                mesh.add_vertex((base_3d[n_seg + k][0] + nrms[n_seg + k][0] * cz, base_3d[n_seg + k][1] + nrms[n_seg + k][1] * cz, base_3d[n_seg + k][2] + nrms[n_seg + k][2] * cz))
                for k in range(n_seg)
            ]
            for k in range(n_seg):
                kn = (k + 1) % n_seg
                if is_back:
                    mesh.add_quad(idx_out[k], idx_in[k], idx_in[kn], idx_out[kn], COLOR_PAD)
                else:
                    mesh.add_quad(idx_out[k], idx_out[kn], idx_in[kn], idx_in[k], COLOR_PAD)


def create_stiffener_mesh(
    outline: list[tuple[float, float]],
    stiffener_thickness: float,
    pcb_thickness: float,
    side: str,
    regions: list[Region] = None,
    cutouts: list[list[tuple[float, float]]] = None,
    region_stackups: dict = None,
    apply_bend: bool = True,
    fold_neutral_z: dict = None,
) -> Mesh:
    """Create a 3D mesh for an external stiffener bonded to the local PCB surface."""
    if len(outline) < 3 or stiffener_thickness <= 0:
        return Mesh()

    mesh = Mesh()
    containing_region = None
    region_recipe = []
    outline_2d = ensure_ccw([(v[0], v[1]) for v in outline])

    if regions:
        test_pt = get_interior_test_point(outline_2d, cutouts)
        containing_region = find_containing_region(test_pt, regions)
        if not containing_region:
            containing_region = _find_nearest_region(test_pt, regions, ignore_holes=True)
        if containing_region and apply_bend:
            region_recipe = get_region_recipe(containing_region, fold_neutral_z=fold_neutral_z)

    eff = region_stackups.get(containing_region.index) if (containing_region and region_stackups) else None
    if side == "top":
        z_bot = eff.z_top if eff is not None else 0.0
        z_top = z_bot + stiffener_thickness
    else:
        z_top = eff.z_bottom if eff is not None else -pcb_thickness
        z_bot = z_top - stiffener_thickness

    base_pts, vertex_normals = transform_points_and_normals_batch(outline_2d, region_recipe)
    stiffener_top = [
        (v3d[0] + nm[0] * z_top, v3d[1] + nm[1] * z_top, v3d[2] + nm[2] * z_top)
        for v3d, nm in zip(base_pts, vertex_normals)
    ]
    stiffener_bottom = [
        (v3d[0] + nm[0] * z_bot, v3d[1] + nm[1] * z_bot, v3d[2] + nm[2] * z_bot)
        for v3d, nm in zip(base_pts, vertex_normals)
    ]

    n = len(outline_2d)
    top_indices = [mesh.add_vertex(v) for v in stiffener_top]
    bottom_indices = [mesh.add_vertex(v) for v in stiffener_bottom]

    all_top_indices = list(top_indices)
    all_bottom_indices = list(bottom_indices)
    norm_cutouts: list[list[tuple[float, float]]] = []

    if cutouts:
        for cutout in cutouts:
            if len(cutout) < 3:
                continue
            cw_cut = ensure_cw([(v[0], v[1]) for v in cutout])
            norm_cutouts.append(cw_cut)
            c_base, c_nrms = transform_points_and_normals_batch(cw_cut, region_recipe)
            cutout_top_indices = [
                mesh.add_vertex((v3d[0] + nm[0] * z_top, v3d[1] + nm[1] * z_top, v3d[2] + nm[2] * z_top))
                for v3d, nm in zip(c_base, c_nrms)
            ]
            cutout_bottom_indices = [
                mesh.add_vertex((v3d[0] + nm[0] * z_bot, v3d[1] + nm[1] * z_bot, v3d[2] + nm[2] * z_bot))
                for v3d, nm in zip(c_base, c_nrms)
            ]

            all_top_indices.extend(cutout_top_indices)
            all_bottom_indices.extend(cutout_bottom_indices)

            nc = len(cw_cut)
            for i in range(nc):
                j = (i + 1) % nc
                mesh.add_quad(
                    cutout_top_indices[j], cutout_top_indices[i],
                    cutout_bottom_indices[i], cutout_bottom_indices[j],
                    COLOR_STIFFENER,
                )

    if norm_cutouts:
        triangles, _ = triangulate_with_holes(outline_2d, norm_cutouts)
        for tri in triangles:
            mesh.add_triangle(all_top_indices[tri[0]], all_top_indices[tri[1]], all_top_indices[tri[2]], COLOR_STIFFENER)
        for tri in triangles:
            mesh.add_triangle(all_bottom_indices[tri[0]], all_bottom_indices[tri[2]], all_bottom_indices[tri[1]], COLOR_STIFFENER)
    else:
        triangles = triangulate_polygon(outline_2d)
        for tri in triangles:
            mesh.add_triangle(top_indices[tri[0]], top_indices[tri[1]], top_indices[tri[2]], COLOR_STIFFENER)
        for tri in triangles:
            mesh.add_triangle(bottom_indices[tri[0]], bottom_indices[tri[2]], bottom_indices[tri[1]], COLOR_STIFFENER)

    for i in range(n):
        j = (i + 1) % n
        mesh.add_quad(top_indices[i], bottom_indices[i], bottom_indices[j], top_indices[j], COLOR_STIFFENER)

    return mesh


def _point_to_segment_dist2(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 < 1e-14:
        return (px - ax) ** 2 + (py - ay) ** 2
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    qx, qy = ax + t * dx, ay + t * dy
    return (px - qx) ** 2 + (py - qy) ** 2


def _find_nearest_region(point: tuple[float, float], regions: list[Region], ignore_holes: bool = False) -> Region | None:
    """Find containing region (optionally ignoring holes), falling back to nearest region by edge distance."""
    if not regions:
        return None
    px, py = point
    if ignore_holes:
        best_containing = None
        best_area = float("inf")
        for r in regions:
            ob = r.outer_bbox
            if ob[0] <= px <= ob[2] and ob[1] <= py <= ob[3]:
                if point_in_polygon(point, r.outline):
                    ra = abs(signed_area(r.outline))
                    if ra < best_area:
                        best_area = ra
                        best_containing = r
        if best_containing is not None:
            return best_containing
    else:
        reg = find_containing_region(point, regions)
        if reg is not None:
            return reg

    best_r = None
    best_d2 = float("inf")
    for r in regions:
        pts = r.outline
        m = len(pts)
        for i in range(m):
            a, b = pts[i], pts[(i + 1) % m]
            d2 = _point_to_segment_dist2(px, py, a[0], a[1], b[0], b[1])
            if d2 < best_d2:
                best_d2 = d2
                best_r = r
    return best_r


def _compute_rigid_bend_frame(
    center_2d: tuple[float, float],
    recipe: FoldRecipe,
):
    """Compute exact orthonormal 3D frame `(origin_at_z0, u_x, u_y, n_z)` at `center_2d`."""
    cx, cy = center_2d
    p0, n0 = transform_point_and_normal((cx, cy), recipe)
    eps = 1e-4

    def _tangent(dx_s: float, dy_s: float):
        pa, _ = transform_point_and_normal((cx + dx_s, cy + dy_s), recipe)
        v = (pa[0] - p0[0], pa[1] - p0[1], pa[2] - p0[2])
        lv = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
        if lv < eps * 0.25:
            pb, _ = transform_point_and_normal((cx - dx_s, cy - dy_s), recipe)
            v = (p0[0] - pb[0], p0[1] - pb[1], p0[2] - pb[2])
            lv = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
        return v, lv

    ln = math.sqrt(n0[0] * n0[0] + n0[1] * n0[1] + n0[2] * n0[2])
    nz = (n0[0] / ln, n0[1] / ln, n0[2] / ln) if ln > 1e-12 else (0.0, 0.0, 1.0)

    vx, lvx = _tangent(eps, 0.0)
    if lvx > 1e-12:
        dot_xn = vx[0] * nz[0] + vx[1] * nz[1] + vx[2] * nz[2]
        tx = (vx[0] - dot_xn * nz[0], vx[1] - dot_xn * nz[1], vx[2] - dot_xn * nz[2])
        ltx = math.sqrt(tx[0] * tx[0] + tx[1] * tx[1] + tx[2] * tx[2])
        ux = (tx[0] / ltx, tx[1] / ltx, tx[2] / ltx) if ltx > 1e-12 else (1.0, 0.0, 0.0)
    else:
        ux = (1.0, 0.0, 0.0) if abs(nz[0]) < 0.9 else (0.0, 1.0, 0.0)
        dot_xn = ux[0] * nz[0] + ux[1] * nz[1] + ux[2] * nz[2]
        ux = (ux[0] - dot_xn * nz[0], ux[1] - dot_xn * nz[1], ux[2] - dot_xn * nz[2])
        ltx = math.sqrt(ux[0] * ux[0] + ux[1] * ux[1] + ux[2] * ux[2])
        ux = (ux[0] / ltx, ux[1] / ltx, ux[2] / ltx)

    uy = (
        nz[1] * ux[2] - nz[2] * ux[1],
        nz[2] * ux[0] - nz[0] * ux[2],
        nz[0] * ux[1] - nz[1] * ux[0],
    )
    return p0, ux, uy, nz


def create_component_3d_model_mesh(
    component: ComponentGeometry,
    pcb_dir: str,
    pcb_thickness: float,
    regions: list[Region] = None,
    pcb=None,
    preloaded_models: dict = None,
    region_stackups: dict = None,
    apply_bend: bool = True,
    fold_neutral_z: dict = None,
    cancel_check=None,
) -> Mesh:
    """Create a 3D mesh for all non-hidden 3D models attached to a component footprint."""
    mesh = Mesh()
    if not hasattr(component, "models") or not component.models:
        return mesh
    if cancel_check is not None and cancel_check():
        return mesh

    containing_region = None
    region_recipe = []
    if regions:
        containing_region = find_containing_region(component.center, regions)
        if not containing_region:
            box = component_to_box(component)
            if box.vertices:
                for v in box.vertices:
                    containing_region = find_containing_region((v[0], v[1]), regions)
                    if containing_region:
                        break
        if not containing_region:
            containing_region = _find_nearest_region(component.center, regions, ignore_holes=True)
        if containing_region and apply_bend:
            region_recipe = get_region_recipe(containing_region, fold_neutral_z=fold_neutral_z)

    eff = region_stackups.get(containing_region.index) if (containing_region and region_stackups) else None
    is_back_layer = component.layer == "B.Cu"
    surface_z = (eff.z_bottom if eff is not None else -pcb_thickness) if is_back_layer else (eff.z_top if eff is not None else 0.0)
    surface_z = clamp_bend_surface_offset(surface_z, region_recipe)

    p0, ux, uy, nz = _compute_rigid_bend_frame(component.center, region_recipe)

    for model_ref in component.models:
        if cancel_check is not None and cancel_check():
            return mesh
        if model_ref.hide:
            continue

        resolved_path = expand_kicad_vars(model_ref.path, pcb_dir, pcb)
        if not resolved_path:
            continue

        abs_path = os.path.abspath(resolved_path)
        loaded = preloaded_models.get(abs_path) if preloaded_models else None
        if loaded is None:
            loaded = load_model(resolved_path, cancel_check=cancel_check)
        if loaded is None:
            continue

        if _NUMPY_AVAILABLE and loaded.vertices_np is not None and loaded.faces_np is not None:
            verts = loaded.vertices_np.astype(np.float64)

            sx, sy, sz = model_ref.scale
            if sx != 1.0 or sy != 1.0 or sz != 1.0:
                verts = verts * np.array([sx, sy, sz], dtype=np.float64)

            ax = math.radians(-model_ref.rotate[0])
            ay = math.radians(-model_ref.rotate[1])
            az = math.radians(-model_ref.rotate[2])
            cx, s_x = math.cos(ax), math.sin(ax)
            cy, s_y = math.cos(ay), math.sin(ay)
            cz, s_z = math.cos(az), math.sin(az)

            Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -s_x], [0.0, s_x, cx]], dtype=np.float64)
            Ry = np.array([[cy, 0.0, s_y], [0.0, 1.0, 0.0], [-s_y, 0.0, cy]], dtype=np.float64)
            Rz = np.array([[cz, -s_z, 0.0], [s_z, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
            R_model = Rz @ Ry @ Rx

            off = np.array(model_ref.offset, dtype=np.float64)
            R_flip = np.diag([1.0, -1.0, -1.0]) if is_back_layer else np.eye(3, dtype=np.float64)

            fa = math.radians(component.angle)
            cf, sf = math.cos(fa), math.sin(fa)
            R_fp = np.array([[cf, -sf, 0.0], [sf, cf, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)

            Y_flip = np.diag([1.0, -1.0, 1.0])
            R_frame = np.column_stack([ux, uy, nz]).astype(np.float64)

            R_to_pcb = Y_flip @ R_fp @ R_flip
            R_total = R_frame @ R_to_pcb @ R_model
            t_local_pcb = R_to_pcb @ off + np.array([0.0, 0.0, surface_z], dtype=np.float64)
            t_total = np.array(p0, dtype=np.float64) + R_frame @ t_local_pcb

            verts_3d = (verts @ R_total.T + t_total).astype(np.float32)

            det_sign = float(np.linalg.det(R_total)) * (sx * sy * sz)
            faces_out = loaded.faces_np[:, [0, 2, 1]] if det_sign < 0.0 else loaded.faces_np
            mesh.add_numpy_batch(verts_3d, faces_out, loaded.colors_np)

    return mesh


def create_copper_zone_mesh(
    layer_name: str,
    polygons: list[Polygon],
    z_offset: float,
    regions: list[Region] = None,
    pcb_thickness: float = 0.0,
    stackup: BoardStackup = None,
    region_stackups: dict = None,
    apply_bend: bool = True,
    fold_neutral_z: dict = None,
    fold_markers: list[FoldMarker] = None,
    num_bend_subdivisions: int = 16,
) -> Mesh:
    """
    Create 3D mesh for filled copper pours on `layer_name` (including inner copper layers),
    adaptively subdividing and resolving per-vertex regions when pours span bends or cavities.
    """
    mesh = Mesh()
    if not polygons:
        return mesh

    pour_color = (166, 102, 44) if layer_name in ("F.Cu", "B.Cu") else (200, 125, 55)

    active_folds = list(fold_markers or [])
    if not active_folds and regions:
        seen_fm = set()
        for r in regions:
            for entry in (r.fold_recipe or []):
                fm = entry[0]
                if id(fm) not in seen_fm:
                    seen_fm.add(id(fm))
                    active_folds.append(fm)

    fold_bands: list[tuple[float, float, float, float, float]] = []
    if apply_bend and active_folds:
        for fm in active_folds:
            zw = float(getattr(fm, "zone_width", 0.0) or 0.0)
            if zw > 1e-4:
                fold_bands.append((-fm.axis[1], fm.axis[0], fm.center[0], fm.center[1], zw * 0.5 + 1e-4))

    min_bend_zw = min(
        (float(fm.zone_width) for fm in active_folds if getattr(fm, "zone_width", 0.0) > 1e-4),
        default=3.0,
    )
    max_bend_edge = max(0.35, min_bend_zw / max(4, int(num_bend_subdivisions or 16)))
    min_seam_edge = min(0.25, max_bend_edge * 0.6) if fold_bands else 0.35

    def _edge_touches_bend(p1: tuple[float, float], p2: tuple[float, float]) -> bool:
        for px, py, cx, cy, hw in fold_bands:
            d1 = (p1[0] - cx) * px + (p1[1] - cy) * py
            d2 = (p2[0] - cx) * px + (p2[1] - cy) * py
            if min(d1, d2) <= hw and max(d1, d2) >= -hw:
                return True
        return False

    pt_reg_cache: dict[tuple[float, float], Region | None] = {}

    def _reg_at(pt: tuple[float, float]) -> Region | None:
        if not regions:
            return None
        key = (round(pt[0], 5), round(pt[1], 5))
        if key in pt_reg_cache:
            return pt_reg_cache[key]
        reg = find_containing_region(pt, regions)
        pt_reg_cache[key] = reg
        return reg

    recipe_cache: dict[int, FoldRecipe] = {}

    def _recipe_for(reg: Region | None) -> FoldRecipe:
        if reg is None or not apply_bend:
            return []
        if reg.index not in recipe_cache:
            recipe_cache[reg.index] = get_region_recipe(reg, fold_neutral_z=fold_neutral_z)
        return recipe_cache[reg.index]

    for poly in polygons:
        verts_2d = ensure_ccw([(v[0], v[1]) for v in poly.vertices])
        if len(verts_2d) < 3:
            continue

        test_pt = get_interior_test_point(verts_2d)
        r0 = _find_nearest_region(test_pt, regions) if regions else None
        single_region = True
        if regions and r0 is not None:
            if apply_bend and any(e[1] == "IN_ZONE" for e in (r0.fold_recipe or [])):
                single_region = False
            elif len(regions) > 1:
                pbb = _ring_bbox(verts_2d)
                for r in regions:
                    if r.index == r0.index:
                        continue
                    ob = r.outer_bbox
                    if not (pbb[2] < ob[0] or pbb[0] > ob[2] or pbb[3] < ob[1] or pbb[1] > ob[3]):
                        single_region = False
                        break

        if single_region:
            eff = region_stackups.get(r0.index) if (r0 and region_stackups) else None
            if not _is_copper_layer_active(layer_name, eff, stackup):
                continue
            recipe = _recipe_for(r0)
            layer_z, is_bottom = _compute_copper_surface_z(
                layer_name, z_offset, pcb_thickness, stackup, eff, is_pour=True
            )
            layer_z = clamp_bend_surface_offset(layer_z, recipe)
            tris = triangulate_polygon(verts_2d)
            if not tris:
                continue
            base_3d, nrms = transform_points_and_normals_batch(verts_2d, recipe)
            v_indices = [
                mesh.add_vertex((v3d[0] + nm[0] * layer_z, v3d[1] + nm[1] * layer_z, v3d[2] + nm[2] * layer_z))
                for v3d, nm in zip(base_3d, nrms)
            ]
            for tri in tris:
                if is_bottom:
                    mesh.add_triangle(v_indices[tri[0]], v_indices[tri[2]], v_indices[tri[1]], pour_color)
                else:
                    mesh.add_triangle(v_indices[tri[0]], v_indices[tri[1]], v_indices[tri[2]], pour_color)
        else:
            edge_step = min(2.0, max(0.8, min_bend_zw)) if fold_bands else 3.0
            sub_verts = [(v[0], v[1]) for v in subdivide_polygon(Polygon(verts_2d), edge_step).vertices]
            tris = triangulate_polygon(sub_verts)
            if not tris:
                continue

            max_depth = 6 if fold_bands else 4
            refined_tris: list[tuple[tuple[float, float], tuple[float, float], tuple[float, float]]] = []

            def _refine_tri(va: tuple[float, float], vb: tuple[float, float], vc: tuple[float, float], depth: int):
                if depth >= max_depth:
                    refined_tris.append((va, vb, vc))
                    return
                ra = _reg_at(va)
                rb = _reg_at(vb)
                rc = _reg_at(vc)
                ia = ra.index if ra is not None else -1
                ib = rb.index if rb is not None else -1
                ic = rc.index if rc is not None else -1
                same_reg = (ia == ib == ic) and (ia >= 0)

                lab = math.hypot(vb[0] - va[0], vb[1] - va[1])
                lbc = math.hypot(vc[0] - vb[0], vc[1] - vb[1])
                lca = math.hypot(va[0] - vc[0], va[1] - vc[1])
                max_len = max(lab, lbc, lca)

                bab = bool(fold_bands) and lab > max_bend_edge and _edge_touches_bend(va, vb)
                bbc = bool(fold_bands) and lbc > max_bend_edge and _edge_touches_bend(vb, vc)
                bca = bool(fold_bands) and lca > max_bend_edge and _edge_touches_bend(vc, va)
                need_bend = bab or bbc or bca
                need_seam = (not same_reg) and (max_len > min_seam_edge)

                if not (need_bend or need_seam):
                    refined_tris.append((va, vb, vc))
                    return

                if need_bend:
                    sab = bab or ((not same_reg) and lab > max_bend_edge)
                    sbc = bbc or ((not same_reg) and lbc > max_bend_edge)
                    sca = bca or ((not same_reg) and lca > max_bend_edge)
                else:
                    sab = lab > min_seam_edge
                    sbc = lbc > min_seam_edge
                    sca = lca > min_seam_edge

                n_split = int(sab) + int(sbc) + int(sca)
                if n_split == 3 or n_split == 0:
                    mab = (0.5 * (va[0] + vb[0]), 0.5 * (va[1] + vb[1]))
                    mbc = (0.5 * (vb[0] + vc[0]), 0.5 * (vb[1] + vc[1]))
                    mca = (0.5 * (vc[0] + va[0]), 0.5 * (vc[1] + va[1]))
                    _refine_tri(va, mab, mca, depth + 1)
                    _refine_tri(mab, vb, mbc, depth + 1)
                    _refine_tri(mca, mbc, vc, depth + 1)
                    _refine_tri(mab, mbc, mca, depth + 1)
                elif n_split == 2:
                    if not sca:
                        p0, p1, p2 = va, vb, vc
                    elif not sab:
                        p0, p1, p2 = vb, vc, va
                    else:
                        p0, p1, p2 = vc, va, vb
                    m01 = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
                    m12 = (0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1]))
                    _refine_tri(p0, m01, p2, depth + 1)
                    _refine_tri(m01, m12, p2, depth + 1)
                    _refine_tri(m01, p1, m12, depth + 1)
                else:
                    if sab:
                        p0, p1, p2 = va, vb, vc
                    elif sbc:
                        p0, p1, p2 = vb, vc, va
                    else:
                        p0, p1, p2 = vc, va, vb
                    m01 = (0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1]))
                    _refine_tri(p0, m01, p2, depth + 1)
                    _refine_tri(m01, p1, p2, depth + 1)

            for a, b, c in tris:
                _refine_tri(sub_verts[a], sub_verts[b], sub_verts[c], 0)

            for va, vb, vc in refined_tris:
                tc = ((va[0] + vb[0] + vc[0]) / 3.0, (va[1] + vb[1] + vc[1]) / 3.0)
                ra = _reg_at(va)
                rb = _reg_at(vb)
                rc = _reg_at(vc)
                rt = _reg_at(tc) or ra or rb or rc
                if rt is None and regions:
                    continue
                eff_rt = region_stackups.get(rt.index) if (rt and region_stackups) else None
                if not _is_copper_layer_active(layer_name, eff_rt, stackup):
                    continue

                v_regs = (ra or rt, rb or rt, rc or rt)
                raw_lzs: list[float] = []
                is_bottom_flag = False
                skip_tri = False
                for rv in v_regs:
                    eff_v = region_stackups.get(rv.index) if (rv and region_stackups) else None
                    if not _is_copper_layer_active(layer_name, eff_v, stackup):
                        skip_tri = True
                        break
                    lz_v, is_bot_v = _compute_copper_surface_z(
                        layer_name, z_offset, pcb_thickness, stackup, eff_v, is_pour=True
                    )
                    raw_lzs.append(lz_v)
                    is_bottom_flag = is_bot_v
                if skip_tri or (max(raw_lzs) - min(raw_lzs) > 0.05):
                    continue

                p3_list = []
                nm_list = []
                for vp, rv, lz_v in zip((va, vb, vc), v_regs, raw_lzs):
                    rec_v = _recipe_for(rv)
                    clamped_z = clamp_bend_surface_offset(lz_v, rec_v)
                    p3, nm = transform_point_and_normal(vp, rec_v)
                    p3_list.append((p3[0] + nm[0] * clamped_z, p3[1] + nm[1] * clamped_z, p3[2] + nm[2] * clamped_z))
                    nm_list.append(nm)

                p3a, p3b, p3c = p3_list
                e1x, e1y, e1z = p3b[0] - p3a[0], p3b[1] - p3a[1], p3b[2] - p3a[2]
                e2x, e2y, e2z = p3c[0] - p3a[0], p3c[1] - p3a[1], p3c[2] - p3a[2]
                fnx = e1y * e2z - e1z * e2y
                fny = e1z * e2x - e1x * e2z
                fnz = e1x * e2y - e1y * e2x
                if fnx * fnx + fny * fny + fnz * fnz <= 1e-18:
                    continue

                nma, nmb, nmc = nm_list
                exp_sign = -1.0 if is_bottom_flag else 1.0
                dot_out = exp_sign * (
                    fnx * (nma[0] + nmb[0] + nmc[0])
                    + fny * (nma[1] + nmb[1] + nmc[1])
                    + fnz * (nma[2] + nmb[2] + nmc[2])
                )
                ia3 = mesh.add_vertex(p3a)
                ib3 = mesh.add_vertex(p3b)
                ic3 = mesh.add_vertex(p3c)
                if dot_out < 0.0:
                    mesh.add_triangle(ia3, ic3, ib3, pour_color)
                else:
                    mesh.add_triangle(ia3, ib3, ic3, pour_color)

    return mesh


def create_board_geometry_mesh(
    board: BoardGeometry,
    markers: list[FoldMarker] = None,
    include_traces: bool = True,
    include_pads: bool = True,
    subdivide_length: float = 25.0,
    num_bend_subdivisions: int = 1,
    stiffeners: list = None,
    apply_bend: bool = True,
    include_3d_models: bool = False,
    pcb_dir: str = None,
    pcb=None,
    stackup: BoardStackup = None,
    removal_zones: list[RemovalZone] = None,
    include_copper_zones: bool = True,
    include_dnp_models: bool = False,
    include_unspecified_models: bool = True,
    cancel_check=None,
) -> Mesh:
    """
    Create a complete 3D mesh from board geometry with Rigid-Flex stackup,
    controlled-depth cavities, neutral-axis bend zones, 3D component models, and stiffeners.
    """
    mesh = Mesh()
    if cancel_check is not None and cancel_check():
        return mesh

    if stackup is None:
        stackup = BoardStackup.from_pcb(pcb) if pcb is not None else BoardStackup(total_thickness=board.thickness)

    enabled_removal_zones = [z for z in (removal_zones or []) if z.enabled]
    substrate_zone_polys = [
        z.polygon for z in enabled_removal_zones
        if z.kind != "NOCU" and len(z.polygon) >= 3
    ]

    regions = None
    region_2d_data = None
    region_stackups = None
    fold_neutral_z = None

    if board.outline.vertices:
        outline_verts = [(v[0], v[1]) for v in board.outline.vertices]
        cutout_verts = [[(v[0], v[1]) for v in c.vertices] for c in (board.cutouts or [])]
        regions, region_2d_data = _get_cached_regions_and_triangulations(
            outline_verts,
            cutout_verts,
            markers or [],
            subdivide_length,
            num_bend_subdivisions,
            substrate_zone_polys,
        )
        region_stackups = _compute_region_stackups(
            regions, board.thickness, stackup=stackup, removal_zones=enabled_removal_zones
        )
        fold_neutral_z = _compute_fold_neutral_z(
            markers or [],
            regions,
            region_stackups,
            stackup=stackup,
            removal_zones=enabled_removal_zones,
            board_thickness=board.thickness,
        )

        board_mesh = create_board_mesh_with_regions(
            board.outline,
            board.thickness,
            markers=markers,
            subdivide_length=subdivide_length,
            cutouts=board.cutouts,
            num_bend_subdivisions=num_bend_subdivisions,
            apply_bend=apply_bend,
            regions=regions,
            region_2d_data=region_2d_data,
            region_stackups=region_stackups,
            fold_neutral_z=fold_neutral_z,
            plated_drill_holes=getattr(board, "drill_holes", None),
        )
        mesh.merge(board_mesh)

    if cancel_check is not None and cancel_check():
        return mesh

    if include_traces and board.traces:
        z_offset = 0.012
        for _, traces in board.traces.items():
            if cancel_check is not None and cancel_check():
                return mesh
            for trace in traces:
                t_mesh = create_trace_mesh(
                    trace, z_offset, regions, pcb_thickness=board.thickness,
                    stackup=stackup, region_stackups=region_stackups, apply_bend=apply_bend,
                    removal_zones=enabled_removal_zones, fold_neutral_z=fold_neutral_z,
                )
                if t_mesh.vertices:
                    mesh.merge(t_mesh)

    if cancel_check is not None and cancel_check():
        return mesh

    if include_copper_zones and getattr(board, "copper_zones", None):
        z_offset = 0.008
        for layer, polys in board.copper_zones.items():
            if cancel_check is not None and cancel_check():
                return mesh
            z_mesh = create_copper_zone_mesh(
                layer, polys, z_offset, regions, pcb_thickness=board.thickness,
                stackup=stackup, region_stackups=region_stackups, apply_bend=apply_bend,
                fold_neutral_z=fold_neutral_z, fold_markers=markers,
                num_bend_subdivisions=num_bend_subdivisions,
            )
            if z_mesh.vertices:
                mesh.merge(z_mesh)

    if cancel_check is not None and cancel_check():
        return mesh

    if include_pads:
        z_offset = 0.02
        for pad in board.all_pads:
            p_mesh = create_pad_mesh(
                pad, z_offset, regions, board.thickness,
                stackup=stackup, region_stackups=region_stackups, apply_bend=apply_bend,
                fold_neutral_z=fold_neutral_z,
            )
            if p_mesh.vertices:
                mesh.merge(p_mesh)
        if getattr(board, "vias", None):
            _append_via_rings(
                mesh, board.vias, z_offset, regions, board.thickness,
                stackup=stackup, region_stackups=region_stackups,
                apply_bend=apply_bend, fold_neutral_z=fold_neutral_z,
            )

    if cancel_check is not None and cancel_check():
        return mesh

    if include_3d_models and pcb_dir:
        filtered_comps = [
            comp for comp in board.components
            if (include_dnp_models or not getattr(comp, "dnp", False))
            and (include_unspecified_models or not getattr(comp, "unspecified", False))
        ]
        unique_step_paths = []
        for comp in filtered_comps:
            for mref in getattr(comp, "models", []) or []:
                if mref.hide:
                    continue
                resolved = expand_kicad_vars(mref.path, pcb_dir, pcb)
                if resolved and os.path.splitext(resolved)[1].lower() in (".step", ".stp"):
                    unique_step_paths.append(resolved)

        preloaded = (
            preload_step_models(unique_step_paths, cancel_check=cancel_check)
            if unique_step_paths
            else {}
        )
        if cancel_check is not None and cancel_check():
            return mesh

        for comp in filtered_comps:
            if cancel_check is not None and cancel_check():
                return mesh
            model_mesh = create_component_3d_model_mesh(
                comp, pcb_dir, board.thickness, regions, pcb,
                preloaded_models=preloaded,
                region_stackups=region_stackups,
                apply_bend=apply_bend,
                fold_neutral_z=fold_neutral_z,
                cancel_check=cancel_check,
            )
            if model_mesh.vertices or model_mesh.np_batches:
                mesh.merge(model_mesh)

    if stiffeners:
        for stiffener in stiffeners:
            if not getattr(stiffener, "enabled", True) or stiffener.thickness <= 0:
                continue
            mesh.merge(create_stiffener_mesh(
                outline=stiffener.outline,
                stiffener_thickness=stiffener.thickness,
                pcb_thickness=board.thickness,
                side=stiffener.side,
                regions=regions,
                cutouts=getattr(stiffener, "cutouts", None),
                region_stackups=region_stackups,
                apply_bend=apply_bend,
                fold_neutral_z=fold_neutral_z,
            ))

    fallback_z_bot = -float(getattr(stackup, "total_thickness", board.thickness) or board.thickness)
    _seen_axes: set[tuple[int, int]] = set()

    def _add_drill_axis(cx: float, cy: float, radius: float, label: str):
        if radius <= 0.025:
            return
        key_xy = (int(round(cx * 100)), int(round(cy * 100)))
        if key_xy in _seen_axes:
            return
        _seen_axes.add(key_xy)
        reg = _find_nearest_region((cx, cy), regions, ignore_holes=True) if regions else None
        recipe = get_region_recipe(reg, fold_neutral_z=fold_neutral_z) if (reg and apply_bend) else []
        eff = region_stackups.get(reg.index) if (reg and region_stackups) else None
        z_top = eff.z_top if eff is not None else 0.0
        z_bot = eff.z_bottom if eff is not None else fallback_z_bot
        z_mid = 0.5 * (z_top + z_bot)
        p0, nm = transform_point_and_normal((cx, cy), recipe)
        orig = (p0[0] + nm[0] * z_mid, p0[1] + nm[1] * z_mid, p0[2] + nm[2] * z_mid)
        mesh.cylinder_axes.append({
            "origin": orig,
            "direction": nm,
            "radius": radius,
            "length": max(0.3, z_top - z_bot),
            "label": label,
            "kind": "hole",
        })

    if getattr(board, "drill_holes", None):
        for hole in board.drill_holes:
            dy = getattr(hole, "diameter_y", 0.0) or 0.0
            if dy > 0.0 and abs(dy - hole.diameter) > 1e-4:
                continue
            tag = "Via" if getattr(hole, "is_via", False) else "Drill"
            _add_drill_axis(hole.center_x, hole.center_y, hole.diameter * 0.5, f"{tag} Ø{hole.diameter:.2f}")
    elif getattr(board, "all_pads", None):
        for pad in board.all_pads:
            if getattr(pad, "drill", 0.0) > 0.05:
                dcx, dcy = pad.drill_center if getattr(pad, "drill_center", None) is not None else pad.center
                _add_drill_axis(dcx, dcy, pad.drill * 0.5, f"Drill Ø{pad.drill:.2f}")

    if getattr(board, "cutouts", None):
        for cutout in board.cutouts:
            cverts = [(v[0], v[1]) for v in cutout.vertices]
            if len(cverts) < 8:
                continue
            cx = sum(p[0] for p in cverts) / len(cverts)
            cy = sum(p[1] for p in cverts) / len(cverts)
            rs = [math.hypot(p[0] - cx, p[1] - cy) for p in cverts]
            rmean = sum(rs) / len(rs)
            if rmean > 0.2 and max(abs(r - rmean) for r in rs) <= max(0.08, 0.06 * rmean):
                _add_drill_axis(cx, cy, rmean, f"Hole Ø{rmean * 2.0:.2f}")

    # Add analytical cylinder axes for active bend arcs
    if apply_bend and markers and regions:
        for fm in markers:
            ang_rad = fm.angle_radians
            if abs(ang_rad) < math.radians(1.0) or fm.zone_width <= 1e-4:
                continue
            gkey = _marker_geom_key(fm)
            in_reg = None
            for r in regions:
                if any(e[1] == "IN_ZONE" and (e[0] is fm or _marker_geom_key(e[0]) == gkey) for e in (r.fold_recipe or [])):
                    in_reg = r
                    if point_in_polygon(fm.center, r.outline):
                        break
            if in_reg is None:
                continue
            recipe = get_region_recipe(in_reg, fold_neutral_z=fold_neutral_z)
            nz = fold_neutral_z.get(gkey, 0.0) if fold_neutral_z else 0.0
            r_neutral = fm.zone_width / abs(ang_rad)
            sign_c = 1.0 if ang_rad > 0.0 else -1.0
            p0, nm = transform_point_and_normal(fm.center, recipe)
            p_neutral = (p0[0] + nm[0] * nz, p0[1] + nm[1] * nz, p0[2] + nm[2] * nz)
            coc = (p_neutral[0] + nm[0] * sign_c * r_neutral, p_neutral[1] + nm[1] * sign_c * r_neutral, p_neutral[2] + nm[2] * sign_c * r_neutral)

            ma = (0.5 * (fm.line_a_start[0] + fm.line_b_start[0]), 0.5 * (fm.line_a_start[1] + fm.line_b_start[1]))
            mb = (0.5 * (fm.line_a_end[0] + fm.line_b_end[0]), 0.5 * (fm.line_a_end[1] + fm.line_b_end[1]))
            pa_3d, _ = transform_point_and_normal(ma, recipe)
            pb_3d, _ = transform_point_and_normal(mb, recipe)
            dx_a, dy_a, dz_a = pb_3d[0] - pa_3d[0], pb_3d[1] - pa_3d[1], pb_3d[2] - pa_3d[2]
            alen = math.sqrt(dx_a * dx_a + dy_a * dy_a + dz_a * dz_a)
            if alen > 1e-4:
                mesh.cylinder_axes.append({
                    "origin": coc,
                    "direction": (dx_a / alen, dy_a / alen, dz_a / alen),
                    "radius": r_neutral,
                    "length": max(0.5, alen),
                    "label": f"Bend R{r_neutral:.2f}",
                    "kind": "bend",
                })

    return mesh


def compute_smooth_normals_and_feature_edges(
    pos_f32: "np.ndarray | None",
    flat_nrm_f32: "np.ndarray | None",
    smooth_angle_deg: float = 35.0,
    feature_angle_deg: float = 24.0,
    compute_smooth: bool = True,
    keep_nonmanifold_edges: bool = True,
    weld_grid: float = 200.0,
) -> tuple["np.ndarray | None", "np.ndarray | None"]:
    """
    Fast vectorized NumPy CAD mesh post-processor computing crease-angle smooth vertex
    normals and SolidWorks-style sharp CAD feature edges.
    """
    if not _NUMPY_AVAILABLE or pos_f32 is None or len(pos_f32) < 3:
        return flat_nrm_f32, None

    n_tris = len(pos_f32) // 3
    tris = pos_f32[: n_tris * 3].reshape(n_tris, 3, 3)

    e1 = tris[:, 1] - tris[:, 0]
    e2 = tris[:, 2] - tris[:, 0]
    raw_n = np.cross(e1, e2).astype(np.float32)
    lens = np.linalg.norm(raw_n, axis=1, keepdims=True)
    valid = lens > 1e-10
    fn = np.where(valid, raw_n / np.where(valid, lens, 1.0), np.array([0.0, 0.0, 1.0], dtype=np.float32))

    # Subtract scene origin before quantizing so boards far from (0, 0) never clamp
    origin_shift = tris.min(axis=(0, 1))
    rel_tris = tris - origin_shift[None, None, :]
    q = np.clip(np.round(rel_tris * weld_grid).astype(np.int64), -1_048_575, 1_048_575).reshape(-1, 3) + 1_048_576
    v_keys = (q[:, 0] << 42) | (q[:, 1] << 21) | q[:, 2]
    uniq_keys, inv = np.unique(v_keys, return_inverse=True)
    n_uniq = int(len(uniq_keys))
    tri_vids = inv.reshape(n_tris, 3)

    ea = np.stack([np.minimum(tri_vids[:, 0], tri_vids[:, 1]), np.maximum(tri_vids[:, 0], tri_vids[:, 1])], axis=1)
    eb = np.stack([np.minimum(tri_vids[:, 1], tri_vids[:, 2]), np.maximum(tri_vids[:, 1], tri_vids[:, 2])], axis=1)
    ec = np.stack([np.minimum(tri_vids[:, 2], tri_vids[:, 0]), np.maximum(tri_vids[:, 2], tri_vids[:, 0])], axis=1)
    all_e = np.concatenate([ea, eb, ec], axis=0)
    t_idx_base = np.arange(n_tris, dtype=np.int32)
    all_t = np.tile(t_idx_base, 3)
    all_c0 = np.concatenate([t_idx_base * 3, t_idx_base * 3 + 1, t_idx_base * 3 + 2], axis=0)
    all_c1 = np.concatenate([t_idx_base * 3 + 1, t_idx_base * 3 + 2, t_idx_base * 3], axis=0)
    all_p0 = np.concatenate([tris[:, 0], tris[:, 1], tris[:, 2]], axis=0)
    all_p1 = np.concatenate([tris[:, 1], tris[:, 2], tris[:, 0]], axis=0)

    n_v_stride = n_uniq + 1
    ekey = all_e[:, 0].astype(np.int64) * n_v_stride + all_e[:, 1].astype(np.int64)
    order = np.argsort(ekey, kind="mergesort")
    s_ekey = ekey[order]
    s_t = all_t[order]

    change = np.empty(len(s_ekey) + 1, dtype=bool)
    change[0] = True
    change[-1] = True
    change[1:-1] = s_ekey[1:] != s_ekey[:-1]
    starts = np.nonzero(change)[0]
    run_starts = starts[:-1]
    run_lens = starts[1:] - run_starts

    feat_cos = math.cos(math.radians(feature_angle_deg))
    smooth_cos = math.cos(math.radians(smooth_angle_deg))
    keep_edge_positions = []

    mask_bnd = (run_lens == 1) | (run_lens > 2) if keep_nonmanifold_edges else (run_lens == 1)
    if np.any(mask_bnd):
        keep_edge_positions.append(order[run_starts[mask_bnd]])

    idx_2 = np.nonzero(run_lens == 2)[0]
    s2 = run_starts[idx_2] if len(idx_2) > 0 else np.zeros(0, dtype=np.int64)
    dots_2 = np.sum(fn[s_t[s2]] * fn[s_t[s2 + 1]], axis=1) if len(s2) > 0 else np.zeros(0, dtype=np.float32)
    if len(s2) > 0:
        sharp_mask = dots_2 < feat_cos
        if np.any(sharp_mask):
            keep_edge_positions.append(order[s2[sharp_mask]])

    if keep_edge_positions:
        k_idx = np.concatenate(keep_edge_positions, axis=0)
        ep0 = all_p0[k_idx]
        ep1 = all_p1[k_idx]
        seg_len2 = np.sum((ep1 - ep0) ** 2, axis=1)
        non_deg = seg_len2 > 1e-8
        if np.any(non_deg):
            ep0 = ep0[non_deg]
            ep1 = ep1[non_deg]
            edges_f32 = np.empty((len(ep0) * 2, 3), dtype=np.float32)
            edges_f32[0::2] = ep0
            edges_f32[1::2] = ep1
        else:
            edges_f32 = None
    else:
        edges_f32 = None

    if not compute_smooth:
        return flat_nrm_f32, edges_f32

    corner_fn = np.repeat(fn, 3, axis=0)
    corner_wn = np.repeat(raw_n, 3, axis=0)

    v_sum = np.zeros((n_uniq, 3), dtype=np.float32)
    np.add.at(v_sum, inv, corner_wn)
    v_len = np.linalg.norm(v_sum, axis=1, keepdims=True)
    v_avg = np.where(v_len > 1e-10, v_sum / np.where(v_len > 1e-10, v_len, 1.0), np.array([0.0, 0.0, 1.0], dtype=np.float32))

    corner_dots = np.sum(corner_fn * v_avg[inv], axis=1)
    v_min_dot = np.ones(n_uniq, dtype=np.float32)
    np.minimum.at(v_min_dot, inv, corner_dots)

    edge_nrm = corner_wn.copy()
    if len(s2) > 0:
        sm_mask = dots_2 >= smooth_cos
        if np.any(sm_mask):
            sm_s2 = s2[sm_mask]
            oa = order[sm_s2]
            ob = order[sm_s2 + 1]
            ta = all_t[oa]
            tb = all_t[ob]
            np.add.at(edge_nrm, all_c0[oa], raw_n[tb])
            np.add.at(edge_nrm, all_c1[oa], raw_n[tb])
            np.add.at(edge_nrm, all_c0[ob], raw_n[ta])
            np.add.at(edge_nrm, all_c1[ob], raw_n[ta])
    el = np.linalg.norm(edge_nrm, axis=1, keepdims=True)
    edge_nrm = np.where(el > 1e-10, edge_nrm / np.where(el > 1e-10, el, 1.0), corner_fn)

    is_smooth_v = (v_min_dot[inv] >= smooth_cos)[:, None]
    out_nrm = np.where(is_smooth_v, v_avg[inv], edge_nrm)
    return np.ascontiguousarray(out_nrm, dtype=np.float32), edges_f32


def build_highlight_polylines(
    polygon_2d: list[tuple[float, float]],
    board: BoardGeometry,
    markers: list[FoldMarker] = None,
    removal_zones: list[RemovalZone] = None,
    stackup: BoardStackup = None,
    num_bend_subdivisions: int = 16,
    side: str = "top",
    apply_bend: bool = True,
    z_extra: float = 0.05,
) -> list[list[tuple[float, float, float]]]:
    """Build transformed 3D closed boundary loop(s) for highlighting a selected Cavity, Stiffener, or Bend Zone."""
    if not polygon_2d or len(polygon_2d) < 3 or board is None or not board.outline.vertices:
        return []

    enabled_rz = [z for z in (removal_zones or []) if z.enabled]
    sub_polys = [z.polygon for z in enabled_rz if z.kind != "NOCU" and len(z.polygon) >= 3]
    outline_verts = [(v[0], v[1]) for v in board.outline.vertices]
    cutout_verts = [[(v[0], v[1]) for v in c.vertices] for c in (board.cutouts or [])]
    regions, _ = _get_cached_regions_and_triangulations(
        outline_verts, cutout_verts, markers or [], 25.0, num_bend_subdivisions, sub_polys
    )
    region_stackups = _compute_region_stackups(regions, board.thickness, stackup=stackup, removal_zones=enabled_rz)
    fold_neutral_z = _compute_fold_neutral_z(
        markers or [], regions, region_stackups, stackup=stackup, removal_zones=enabled_rz, board_thickness=board.thickness
    )

    poly_ccw = ensure_ccw([(p[0], p[1]) for p in polygon_2d])
    dense_2d: list[tuple[float, float]] = []
    lookup_2d: list[tuple[float, float]] = []
    n_pts = len(poly_ccw)
    for i in range(n_pts):
        a = poly_ccw[i]
        b = poly_ccw[(i + 1) % n_pts]
        dx, dy = b[0] - a[0], b[1] - a[1]
        dist = math.hypot(dx, dy)
        nx, ny = (-dy / dist, dx / dist) if dist > 1e-9 else (0.0, 0.0)
        steps = max(1, min(24, int(math.ceil(dist / 1.5))))
        for s in range(steps):
            t = s / steps
            pt = (a[0] + t * dx, a[1] + t * dy)
            dense_2d.append(pt)
            lookup_2d.append((pt[0] + nx * 0.02, pt[1] + ny * 0.02))

    fallback_bot = -float(getattr(stackup, "total_thickness", board.thickness) or board.thickness)

    def _build_loop(use_top: bool) -> list[tuple[float, float, float]]:
        loop = []
        for pt, lpt in zip(dense_2d, lookup_2d):
            reg = _find_nearest_region(lpt, regions, ignore_holes=True)
            recipe = get_region_recipe(reg, fold_neutral_z=fold_neutral_z) if (reg and apply_bend) else []
            eff = region_stackups.get(reg.index) if (reg and region_stackups) else None
            if use_top:
                z_off = (eff.z_top if eff is not None else 0.0) + z_extra
            else:
                z_off = (eff.z_bottom if eff is not None else fallback_bot) - z_extra
            z_off = clamp_bend_surface_offset(z_off, recipe)
            p3, nm = transform_point_and_normal(pt, recipe)
            loop.append((p3[0] + nm[0] * z_off, p3[1] + nm[1] * z_off, p3[2] + nm[2] * z_off))
        return loop

    if side == "both":
        return [_build_loop(True), _build_loop(False)]
    return [_build_loop(side != "bottom")]
