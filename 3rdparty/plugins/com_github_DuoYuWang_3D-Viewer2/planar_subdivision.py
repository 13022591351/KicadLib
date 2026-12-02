"""
Planar Subdivision Module

Partitions a polygon (with holes) into regions using cutting lines.
Used for creating triangulatable regions along fold axes and cavity boundaries in flex PCBs.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import math
from typing import Optional


Point = tuple[float, float]
Polygon = list[Point]
LineEquation = tuple[float, float, float]  # (a, b, c) for ax + by + c = 0
CuttingLine = tuple[LineEquation, Point, Point]  # (line_eq, p1, p2)


def _ring_bbox(poly: Polygon) -> tuple[float, float, float, float]:
    if not poly:
        return (0.0, 0.0, 0.0, 0.0)
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return (min(xs), min(ys), max(xs), max(ys))


def signed_area(polygon: Polygon) -> float:
    """Calculate signed area of polygon using shoelace formula (+CCW, -CW)."""
    n = len(polygon)
    if n < 3:
        return 0.0
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += polygon[i][0] * polygon[j][1]
        area -= polygon[j][0] * polygon[i][1]
    return area / 2.0


def ensure_ccw(polygon: Polygon) -> Polygon:
    """Ensure polygon has counter-clockwise winding order."""
    if signed_area(polygon) < 0:
        return list(reversed(polygon))
    return list(polygon)


def ensure_cw(polygon: Polygon) -> Polygon:
    """Ensure polygon has clockwise winding order."""
    if signed_area(polygon) > 0:
        return list(reversed(polygon))
    return list(polygon)


def point_in_polygon(point: Point, polygon: Polygon) -> bool:
    """Check if point is inside polygon using ray casting algorithm."""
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


def points_equal(p1: Point, p2: Point, eps: float = 1e-9) -> bool:
    """Check if two points are equal within epsilon tolerance."""
    return abs(p1[0] - p2[0]) < eps and abs(p1[1] - p2[1]) < eps


def signed_distance_to_line(point: Point, line: LineEquation) -> float:
    """Compute signed distance from point to line."""
    a, b, c = line
    return a * point[0] + b * point[1] + c


def segment_line_intersection(
    seg_start: Point,
    seg_end: Point,
    line: LineEquation,
) -> Optional[tuple[float, Point]]:
    """Find intersection of line segment with infinite line."""
    d1 = signed_distance_to_line(seg_start, line)
    d2 = signed_distance_to_line(seg_end, line)

    if (d1 > 1e-10 and d2 > 1e-10) or (d1 < -1e-10 and d2 < -1e-10):
        return None
    if abs(d1) <= 1e-10 and abs(d2) <= 1e-10:
        return None
    if abs(d1) <= 1e-10:
        return (0.0, seg_start)
    if abs(d2) <= 1e-10:
        return (1.0, seg_end)

    denom = d1 - d2
    if abs(denom) < 1e-10:
        return None

    t = d1 / denom
    if t < -1e-9 or t > 1.0 + 1e-9:
        return None
    t = max(0.0, min(1.0, t))
    px = seg_start[0] + t * (seg_end[0] - seg_start[0])
    py = seg_start[1] + t * (seg_end[1] - seg_start[1])
    return (t, (px, py))


def polygon_centroid(polygon: Polygon) -> Point:
    """Calculate vertex average of a polygon."""
    if len(polygon) == 0:
        return (0.0, 0.0)
    cx = sum(v[0] for v in polygon) / len(polygon)
    cy = sum(v[1] for v in polygon) / len(polygon)
    return (cx, cy)


def get_interior_test_point(region: Polygon, holes: Optional[list[Polygon]] = None) -> Point:
    """
    Get a point strictly inside `region` and outside all `holes` (even for concave L/U/ring shapes).
    """
    if len(region) < 3:
        return polygon_centroid(region)

    hole_list = [h for h in (holes or []) if len(h) >= 3]

    def _valid(pt: Point) -> bool:
        if not point_in_polygon(pt, region):
            return False
        for h in hole_list:
            if point_in_polygon(pt, h):
                return False
        return True

    area = signed_area(region)
    for i in range(len(region)):
        p1 = region[i]
        p2 = region[(i + 1) % len(region)]
        mid_x = 0.5 * (p1[0] + p2[0])
        mid_y = 0.5 * (p1[1] + p2[1])
        dx = p2[0] - p1[0]
        dy = p2[1] - p1[1]
        length = math.sqrt(dx * dx + dy * dy)
        if length < 1e-10:
            continue
        if area > 0:
            nx, ny = -dy / length, dx / length
        else:
            nx, ny = dy / length, -dx / length

        for off in (min(length * 0.01, 0.1), 1e-3, 1e-4):
            cand = (mid_x + nx * off, mid_y + ny * off)
            if _valid(cand):
                return cand

    for h in hole_list:
        ha = signed_area(h)
        hn = len(h)
        for i in range(hn):
            p1, p2 = h[i], h[(i + 1) % hn]
            dx, dy = p2[0] - p1[0], p2[1] - p1[1]
            length = math.hypot(dx, dy)
            if length < 1e-10:
                continue
            # Outward from hole (into solid material)
            nx, ny = (dy / length, -dx / length) if ha > 0 else (-dy / length, dx / length)
            mx, my = 0.5 * (p1[0] + p2[0]), 0.5 * (p1[1] + p2[1])
            for off in (0.05, 1e-3, 1e-4):
                cand = (mx + nx * off, my + ny * off)
                if _valid(cand):
                    return cand

    c = polygon_centroid(region)
    if _valid(c):
        return c
    return c


class PlanarSubdivision:
    """Computes regions by partitioning a polygon (with holes) using cutting lines."""

    def __init__(
        self,
        outer: Polygon,
        holes: list[Polygon],
        cutting_lines: list[CuttingLine],
    ):
        self.outer = ensure_ccw(outer)
        self.holes = [ensure_cw(h) for h in holes]
        self.cutting_lines = cutting_lines

        self.vertices: list[Point] = []
        self.vertex_to_idx: dict[tuple[int, int], list[int]] = {}
        self.edges: list[tuple[int, int]] = []
        self._edge_set: set[tuple[int, int]] = set()
        self.vertex_edges: dict[int, list[tuple[float, int, str]]] = {}
        self.regions: list[Polygon] = []

    def _add_vertex(self, point: Point, tol: float = 1e-5) -> int:
        """Add vertex with 3x3 tolerance-bucket welding."""
        inv = 1.0 / tol
        bx = int(math.floor(point[0] * inv))
        by = int(math.floor(point[1] * inv))
        tol2 = tol * tol
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                bucket = self.vertex_to_idx.get((bx + dx, by + dy))
                if bucket:
                    for idx in bucket:
                        vx, vy = self.vertices[idx]
                        if (vx - point[0]) ** 2 + (vy - point[1]) ** 2 <= tol2:
                            return idx
        idx = len(self.vertices)
        self.vertices.append(point)
        self.vertex_to_idx.setdefault((bx, by), []).append(idx)
        return idx

    def _add_edge(self, start_idx: int, end_idx: int) -> None:
        """Add edge between two vertices in O(1)."""
        if start_idx == end_idx:
            return
        edge = (start_idx, end_idx) if start_idx < end_idx else (end_idx, start_idx)
        if edge not in self._edge_set:
            self._edge_set.add(edge)
            self.edges.append((start_idx, end_idx))

    def _collect_polygon_edges(
        self,
        polygon: Polygon,
        cutting_lines: list[CuttingLine],
    ) -> list[tuple[Point, Point]]:
        """Collect edges from a polygon, splitting at cutting line intersections (with AABB pre-cull)."""
        n = len(polygon)
        if n < 2:
            return []
        if not cutting_lines:
            return [(polygon[i], polygon[(i + 1) % n]) for i in range(n) if not points_equal(polygon[i], polygon[(i + 1) % n])]

        pmin_x, pmin_y, pmax_x, pmax_y = _ring_bbox(polygon)
        corners = ((pmin_x, pmin_y), (pmax_x, pmin_y), (pmax_x, pmax_y), (pmin_x, pmax_y))
        active_lines: list[tuple[LineEquation, Point, float, float, float, float]] = []
        for line_eq, lp1, lp2 in cutting_lines:
            ldx = lp2[0] - lp1[0]
            ldy = lp2[1] - lp1[1]
            llen_sq = ldx * ldx + ldy * ldy
            if llen_sq < 1e-10:
                continue
            lt_tol = 1e-4 / math.sqrt(llen_sq)
            lmin_x = min(lp1[0], lp2[0]) - 1e-4
            lmax_x = max(lp1[0], lp2[0]) + 1e-4
            lmin_y = min(lp1[1], lp2[1]) - 1e-4
            lmax_y = max(lp1[1], lp2[1]) + 1e-4
            if pmax_x < lmin_x or pmin_x > lmax_x or pmax_y < lmin_y or pmin_y > lmax_y:
                continue
            ds = [signed_distance_to_line(c, line_eq) for c in corners]
            if min(ds) <= 1e-7 and max(ds) >= -1e-7:
                active_lines.append((line_eq, lp1, ldx, ldy, llen_sq, lt_tol))

        if not active_lines:
            return [(polygon[i], polygon[(i + 1) % n]) for i in range(n) if not points_equal(polygon[i], polygon[(i + 1) % n])]

        edges = []
        for i in range(n):
            seg_start = polygon[i]
            seg_end = polygon[(i + 1) % n]

            intersections = []
            for line_eq, lp1, ldx, ldy, llen_sq, lt_tol in active_lines:
                result = segment_line_intersection(seg_start, seg_end, line_eq)
                if result is not None:
                    t, point = result
                    if 0.0 < t < 1.0:
                        lt = ((point[0] - lp1[0]) * ldx + (point[1] - lp1[1]) * ldy) / llen_sq
                        if -lt_tol <= lt <= 1.0 + lt_tol:
                            intersections.append((t, point))

            intersections.sort(key=lambda x: x[0])

            current = seg_start
            for _, int_point in intersections:
                if not points_equal(current, int_point):
                    edges.append((current, int_point))
                current = int_point
            if not points_equal(current, seg_end):
                edges.append((current, seg_end))

        return edges

    def _collect_cutting_line_segments(
        self,
        line_eq: LineEquation,
        line_p1: Point,
        line_p2: Point,
        all_polygons: list[Polygon],
        poly_bboxes: list[tuple[float, float, float, float]],
        hole_bboxes: list[tuple[float, float, float, float]],
    ) -> list[tuple[Point, Point]]:
        """
        Collect segments of cutting line that are inside the board within the finite
        extent `[line_p1, line_p2]` using exact physical tolerance `1e-4 mm`.
        """
        line_dir = (line_p2[0] - line_p1[0], line_p2[1] - line_p1[1])
        line_len_sq = line_dir[0] ** 2 + line_dir[1] ** 2
        if line_len_sq < 1e-10:
            return []

        intersections = []

        for polygon, (bmin_x, bmin_y, bmax_x, bmax_y) in zip(all_polygons, poly_bboxes):
            corners = ((bmin_x, bmin_y), (bmax_x, bmin_y), (bmax_x, bmax_y), (bmin_x, bmax_y))
            ds = [signed_distance_to_line(c, line_eq) for c in corners]
            if min(ds) > 1e-7 or max(ds) < -1e-7:
                continue
            n = len(polygon)
            for i in range(n):
                seg_start = polygon[i]
                seg_end = polygon[(i + 1) % n]
                result = segment_line_intersection(seg_start, seg_end, line_eq)
                if result is not None:
                    _, point = result
                    intersections.append(point)

        a1, b1, c1 = line_eq
        for other_eq, op1, op2 in self.cutting_lines:
            if other_eq == line_eq:
                continue
            a2, b2, c2 = other_eq
            det = a1 * b2 - a2 * b1
            if abs(det) > 1e-10:
                ix = (b1 * c2 - b2 * c1) / det
                iy = (c1 * a2 - c2 * a1) / det
                odx, ody = op2[0] - op1[0], op2[1] - op1[1]
                olen_sq = odx * odx + ody * ody
                if olen_sq > 1e-10:
                    ot = ((ix - op1[0]) * odx + (iy - op1[1]) * ody) / olen_sq
                    ot_tol = 1e-4 / math.sqrt(olen_sq)
                    if -ot_tol <= ot <= 1.0 + ot_tol:
                        intersections.append((ix, iy))

        for ep in (line_p1, line_p2):
            if point_in_polygon(ep, self.outer):
                intersections.append(ep)

        if len(intersections) < 2:
            return []

        def project(p: Point) -> float:
            return (p[0] - line_p1[0]) * line_dir[0] + (p[1] - line_p1[1]) * line_dir[1]

        intersections.sort(key=project)

        tol_t = 1e-4 / math.sqrt(line_len_sq)
        filtered = []
        for p in intersections:
            proj_normalized = project(p) / line_len_sq
            if -tol_t <= proj_normalized <= 1.0 + tol_t:
                filtered.append(p)

        if len(filtered) < 2:
            return []

        unique = [filtered[0]]
        for p in filtered[1:]:
            if not points_equal(p, unique[-1]):
                unique.append(p)

        segments = []
        for i in range(len(unique) - 1):
            p1, p2 = unique[i], unique[i + 1]
            mid = ((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5)
            if point_in_polygon(mid, self.outer):
                mx, my = mid
                inside_hole = False
                for hole, hb in zip(self.holes, hole_bboxes):
                    if hb[0] <= mx <= hb[2] and hb[1] <= my <= hb[3]:
                        if point_in_polygon(mid, hole):
                            inside_hole = True
                            break
                if not inside_hole:
                    segments.append((p1, p2))

        return segments

    def compute(self, debug: bool = False) -> list[Polygon]:
        """Compute the planar subdivision and extract regions."""
        all_polygons = [self.outer] + self.holes
        outer_bbox = _ring_bbox(self.outer)
        hole_bboxes = [_ring_bbox(h) for h in self.holes]
        poly_bboxes = [outer_bbox] + hole_bboxes

        outer_edges = self._collect_polygon_edges(self.outer, self.cutting_lines)
        hole_edges = []
        for hole in self.holes:
            hole_edges.extend(self._collect_polygon_edges(hole, self.cutting_lines))

        cutting_edges = []
        for line_eq, p1, p2 in self.cutting_lines:
            segments = self._collect_cutting_line_segments(
                line_eq, p1, p2, all_polygons, poly_bboxes, hole_bboxes
            )
            cutting_edges.extend(segments)

        if debug:
            print(f"  Outer edges: {len(outer_edges)}")
            print(f"  Hole edges: {len(hole_edges)}")
            print(f"  Cutting edges: {len(cutting_edges)}")

        all_edges = outer_edges + hole_edges + cutting_edges
        for start, end in all_edges:
            start_idx = self._add_vertex(start)
            end_idx = self._add_vertex(end)
            self._add_edge(start_idx, end_idx)

        return self._prune_and_trace(debug=debug)

    def _prune_and_trace(self, debug: bool = False) -> list[Polygon]:
        if self.edges:
            active_edges = list(self.edges)
            changed = True
            while changed:
                changed = False
                deg: dict[int, int] = {}
                for u, v in active_edges:
                    deg[u] = deg.get(u, 0) + 1
                    deg[v] = deg.get(v, 0) + 1
                kept = [(u, v) for u, v in active_edges if deg.get(u, 0) >= 2 and deg.get(v, 0) >= 2]
                if len(kept) != len(active_edges):
                    active_edges = kept
                    changed = True
            self.edges = active_edges

        if debug:
            print(f"  Total vertices: {len(self.vertices)}")
            print(f"  Total edges: {len(self.edges)}")

        self.vertex_edges = {i: [] for i in range(len(self.vertices))}
        for edge_idx, (start_idx, end_idx) in enumerate(self.edges):
            start = self.vertices[start_idx]
            end = self.vertices[end_idx]
            angle_forward = math.atan2(end[1] - start[1], end[0] - start[0])
            angle_backward = math.atan2(start[1] - end[1], start[0] - end[0])
            self.vertex_edges[start_idx].append((angle_forward, edge_idx, "forward"))
            self.vertex_edges[end_idx].append((angle_backward, edge_idx, "backward"))

        for v_idx in self.vertex_edges:
            self.vertex_edges[v_idx].sort(key=lambda x: x[0])

        self._trace_regions()
        return self.regions

    def _trace_regions(self) -> None:
        """Trace all region boundaries using the 'next CW edge' rule."""
        used: set[tuple[int, str]] = set()
        for edge_idx in range(len(self.edges)):
            for direction in ("forward", "backward"):
                if (edge_idx, direction) in used:
                    continue
                region = self._trace_one_region(edge_idx, direction, used)
                if region and len(region) >= 3:
                    self.regions.append(region)

    def _trace_one_region(
        self,
        start_edge_idx: int,
        start_direction: str,
        used: set[tuple[int, str]],
    ) -> Polygon:
        boundary: list[Point] = []
        current_edge = start_edge_idx
        current_dir = start_direction
        max_steps = len(self.edges) * 2 + 10
        steps = 0

        while steps < max_steps:
            steps += 1
            if (current_edge, current_dir) in used:
                if current_edge == start_edge_idx and current_dir == start_direction and len(boundary) > 0:
                    break
                break

            used.add((current_edge, current_dir))

            edge_start, edge_end = self.edges[current_edge]
            if current_dir == "forward":
                from_v, to_v = edge_start, edge_end
            else:
                from_v, to_v = edge_end, edge_start

            boundary.append(self.vertices[from_v])

            incoming_angle = math.atan2(
                self.vertices[to_v][1] - self.vertices[from_v][1],
                self.vertices[to_v][0] - self.vertices[from_v][0],
            )
            reversed_incoming = incoming_angle + math.pi

            edges_at_v = self.vertex_edges[to_v]
            if not edges_at_v:
                break

            best_edge_idx = None
            best_dir = None
            best_angle_diff = float("inf")

            for angle, e_idx, e_dir in edges_at_v:
                if e_idx == current_edge:
                    if current_dir == "forward" and e_dir == "backward":
                        continue
                    if current_dir == "backward" and e_dir == "forward":
                        continue

                diff = (reversed_incoming - angle) % (2.0 * math.pi)
                if diff > 1e-9 and diff < best_angle_diff:
                    best_angle_diff = diff
                    best_edge_idx = e_idx
                    best_dir = e_dir

            if best_edge_idx is None:
                for _, e_idx, e_dir in edges_at_v:
                    if e_idx != current_edge:
                        best_edge_idx = e_idx
                        best_dir = e_dir
                        break
                if best_edge_idx is None:
                    break

            current_edge = best_edge_idx
            current_dir = best_dir

            if current_edge == start_edge_idx and current_dir == start_direction:
                return boundary

        return []


def _segment_segment_intersection_param(
    a1: Point, a2: Point, b1: Point, b2: Point
) -> Optional[tuple[float, float, Point]]:
    """Return `(ta, tb, pt)` if segments `[a1, a2]` and `[b1, b2]` intersect properly."""
    dx1, dy1 = a2[0] - a1[0], a2[1] - a1[1]
    dx2, dy2 = b2[0] - b1[0], b2[1] - b1[1]
    denom = dx1 * dy2 - dy1 * dx2
    if abs(denom) > 1e-12:
        rx, ry = b1[0] - a1[0], b1[1] - a1[1]
        ta = (rx * dy2 - ry * dx2) / denom
        tb = (rx * dy1 - ry * dx1) / denom
        if -1e-7 <= ta <= 1.0 + 1e-7 and -1e-7 <= tb <= 1.0 + 1e-7:
            ta_c = max(0.0, min(1.0, ta))
            tb_c = max(0.0, min(1.0, tb))
            return (ta_c, tb_c, (a1[0] + ta_c * dx1, a1[1] + ta_c * dy1))
    return None


def subtract_polygons_from_outline(
    outer: Polygon,
    cutters: list[Polygon],
) -> tuple[Polygon, list[Polygon]]:
    """
    Boolean difference `outer \\ union(cutters)` for notching edge-straddling castellated
    holes cleanly into `outer`. Returns `(notched_outer_ccw, internal_holes_cw)`.
    """
    if len(outer) < 3 or not cutters:
        return ensure_ccw(outer), []

    outer_ccw = ensure_ccw(outer)
    valid_cutters = [ensure_ccw(c) for c in cutters if len(c) >= 3 and abs(signed_area(c)) > 1e-8]
    if not valid_cutters:
        return outer_ccw, []

    raw_segs: list[tuple[Point, Point, tuple[float, float, float, float]]] = []
    for poly in [outer_ccw] + valid_cutters:
        np_v = len(poly)
        for i in range(np_v):
            p1, p2 = poly[i], poly[(i + 1) % np_v]
            if not points_equal(p1, p2, eps=1e-7):
                bb = (min(p1[0], p2[0]) - 1e-5, min(p1[1], p2[1]) - 1e-5, max(p1[0], p2[0]) + 1e-5, max(p1[1], p2[1]) + 1e-5)
                raw_segs.append((p1, p2, bb))

    m = len(raw_segs)
    splits: list[list[tuple[float, Point]]] = [[] for _ in range(m)]
    for i in range(m):
        a1, a2, ba = raw_segs[i]
        for j in range(i + 1, m):
            b1, b2, bb = raw_segs[j]
            if ba[2] < bb[0] or bb[2] < ba[0] or ba[3] < bb[1] or bb[3] < ba[1]:
                continue
            hit = _segment_segment_intersection_param(a1, a2, b1, b2)
            if hit is not None:
                ta, tb, ipt = hit
                if 1e-7 < ta < 1.0 - 1e-7:
                    splits[i].append((ta, ipt))
                if 1e-7 < tb < 1.0 - 1e-7:
                    splits[j].append((tb, ipt))

    sub = PlanarSubdivision(outer_ccw, [], [])
    for idx, (p1, p2, _) in enumerate(raw_segs):
        pts_t = sorted(splits[idx], key=lambda x: x[0])
        cur = p1
        for _, ipt in pts_t:
            if not points_equal(cur, ipt, eps=1e-6):
                sub._add_edge(sub._add_vertex(cur), sub._add_vertex(ipt))
                cur = ipt
        if not points_equal(cur, p2, eps=1e-6):
            sub._add_edge(sub._add_vertex(cur), sub._add_vertex(p2))

    faces = sub._prune_and_trace()
    cutter_bboxes = [_ring_bbox(c) for c in valid_cutters]
    solid_faces: list[Polygon] = []
    for f in faces:
        sa = signed_area(f)
        if sa <= 1e-7:
            continue
        tp = get_interior_test_point(f)
        if not point_in_polygon(tp, outer_ccw):
            continue
        in_cutter = False
        for c, cb in zip(valid_cutters, cutter_bboxes):
            if cb[0] <= tp[0] <= cb[2] and cb[1] <= tp[1] <= cb[3] and point_in_polygon(tp, c):
                in_cutter = True
                break
        if not in_cutter:
            solid_faces.append(f)

    if not solid_faces:
        return outer_ccw, []

    solid_faces.sort(key=lambda p: abs(signed_area(p)), reverse=True)
    best_outer = ensure_ccw(solid_faces[0])
    extra_holes: list[Polygon] = []
    best_area = abs(signed_area(best_outer))
    for f in faces:
        sa = signed_area(f)
        if sa >= -1e-7 or abs(sa) >= best_area - 1e-4:
            continue
        tp = get_interior_test_point(f)
        if point_in_polygon(tp, best_outer) and any(point_in_polygon(tp, c) for c in valid_cutters):
            extra_holes.append(ensure_cw(f))
    return best_outer, extra_holes


def filter_valid_board_regions(
    regions: list[Polygon],
    outer: Polygon,
    holes: list[Polygon],
) -> list[Polygon]:
    """Filter regions to only include valid CCW board material regions."""
    outer_ccw = ensure_ccw(outer)
    holes_cw = [ensure_cw(h) for h in holes]
    hole_bboxes = [_ring_bbox(h) for h in holes_cw]

    valid_regions = []
    for region in regions:
        if len(region) < 3:
            continue
        if signed_area(region) <= 0:
            continue
        test_point = get_interior_test_point(region)
        if not point_in_polygon(test_point, outer_ccw):
            continue
        tx, ty = test_point
        inside_hole = False
        for hole, hb in zip(holes_cw, hole_bboxes):
            if hb[0] <= tx <= hb[2] and hb[1] <= ty <= hb[3] and point_in_polygon(test_point, hole):
                inside_hole = True
                break
        if not inside_hole:
            valid_regions.append(region)

    return valid_regions


def hole_crosses_cutting_lines(
    hole: Polygon,
    cutting_lines: list[CuttingLine],
) -> bool:
    """Check if a hole crosses or touches any finite cutting line segment."""
    n = len(hole)
    if n < 3 or not cutting_lines:
        return False
    hmin_x, hmin_y, hmax_x, hmax_y = _ring_bbox(hole)
    tol = 0.01
    for line_eq, p1, p2 in cutting_lines:
        cl_min_x, cl_max_x = min(p1[0], p2[0]) - tol, max(p1[0], p2[0]) + tol
        cl_min_y, cl_max_y = min(p1[1], p2[1]) - tol, max(p1[1], p2[1]) + tol
        if hmax_x < cl_min_x or hmin_x > cl_max_x or hmax_y < cl_min_y or hmin_y > cl_max_y:
            continue

        has_pos = False
        has_neg = False
        for i in range(n):
            seg_start = hole[i]
            seg_end = hole[(i + 1) % n]
            d1 = signed_distance_to_line(seg_start, line_eq)
            d2 = signed_distance_to_line(seg_end, line_eq)
            if d1 > 1e-7:
                has_pos = True
            elif d1 < -1e-7:
                has_neg = True
            else:
                if cl_min_x <= seg_start[0] <= cl_max_x and cl_min_y <= seg_start[1] <= cl_max_y:
                    return True

            if (d1 > 1e-10 and d2 < -1e-10) or (d1 < -1e-10 and d2 > 1e-10):
                t = d1 / (d1 - d2)
                ix = seg_start[0] + t * (seg_end[0] - seg_start[0])
                iy = seg_start[1] + t * (seg_end[1] - seg_start[1])
                if cl_min_x <= ix <= cl_max_x and cl_min_y <= iy <= cl_max_y:
                    return True

        if has_pos and has_neg:
            for i in range(n):
                if _segments_intersect_2d(hole[i], hole[(i + 1) % n], p1, p2):
                    return True

    return False


def associate_holes_with_regions(
    valid_regions: list[Polygon],
    original_holes: list[Polygon],
    cutting_lines: list[CuttingLine],
    return_non_crossing: bool = False,
):
    """Associate holes that do not cross cutting lines with their containing region."""
    region_holes: list[list[Polygon]] = [[] for _ in valid_regions]
    region_bboxes = [_ring_bbox(r) for r in valid_regions]
    region_areas = [abs(signed_area(r)) for r in valid_regions]
    non_crossing_holes: list[Polygon] = []

    for hole in original_holes:
        if hole_crosses_cutting_lines(hole, cutting_lines):
            continue
        hole_center = get_interior_test_point(hole)
        hx, hy = hole_center

        best_i = -1
        best_area = float("inf")
        for i, (region, rb, ra) in enumerate(zip(valid_regions, region_bboxes, region_areas)):
            if rb[0] <= hx <= rb[2] and rb[1] <= hy <= rb[3] and ra < best_area:
                if point_in_polygon(hole_center, region):
                    best_area = ra
                    best_i = i
        if best_i >= 0:
            region_holes[best_i].append(hole)
            non_crossing_holes.append(ensure_cw(hole))

    paired = list(zip(valid_regions, region_holes))
    if return_non_crossing:
        return paired, non_crossing_holes
    return paired


@dataclass
class Region:
    """A region of the board between fold lines and cavity boundaries."""
    outline: Polygon
    holes: list[Polygon]
    index: int
    fold_before: Optional[object] = None
    fold_after: Optional[object] = None
    fold_recipe: list[tuple[object, str, bool]] = None
    representative_point: Optional[Point] = None
    outer_bbox: tuple[float, float, float, float] = field(default=(0.0, 0.0, 0.0, 0.0), repr=False)
    hole_bboxes: list[tuple[float, float, float, float]] = field(default_factory=list, repr=False)

    def __post_init__(self):
        if self.fold_recipe is None:
            self.fold_recipe = []
        if self.representative_point is None:
            self.representative_point = get_interior_test_point(self.outline, self.holes)
        self.refresh_bboxes()

    def refresh_bboxes(self) -> None:
        self.outer_bbox = _ring_bbox(self.outline)
        self.hole_bboxes = [_ring_bbox(h) for h in (self.holes or [])]


def line_from_points(p1: Point, p2: Point) -> LineEquation:
    """Compute normalized line equation (a, b, c) with ax + by + c = 0 through p1 and p2."""
    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    length = math.hypot(dx, dy)
    if length < 1e-12:
        return (0.0, 0.0, 0.0)
    a = -dy / length
    b = dx / length
    c = -(a * p1[0] + b * p1[1])
    return (a, b, c)


def _segments_intersect_2d(p1: Point, p2: Point, p3: Point, p4: Point, eps: float = 1e-9) -> bool:
    """Return True if closed 2D segments [p1, p2] and [p3, p4] intersect."""
    def _orient(a: Point, b: Point, c: Point) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def _on_seg(a: Point, b: Point, p: Point) -> bool:
        return (
            min(a[0], b[0]) - eps <= p[0] <= max(a[0], b[0]) + eps
            and min(a[1], b[1]) - eps <= p[1] <= max(a[1], b[1]) + eps
        )

    o1 = _orient(p1, p2, p3)
    o2 = _orient(p1, p2, p4)
    o3 = _orient(p3, p4, p1)
    o4 = _orient(p3, p4, p2)

    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and \
       ((o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)):
        return True
    if abs(o1) <= eps and _on_seg(p1, p2, p3):
        return True
    if abs(o2) <= eps and _on_seg(p1, p2, p4):
        return True
    if abs(o3) <= eps and _on_seg(p3, p4, p1):
        return True
    if abs(o4) <= eps and _on_seg(p3, p4, p2):
        return True
    return False


def split_board_into_regions(
    outline: Polygon,
    holes: list[Polygon],
    markers: list,
    num_bend_subdivisions: int = 1,
    zone_polygons: list[Polygon] = None,
) -> list[Region]:
    """
    Split a board into regions along fold markers and optional Rigid-Flex / Cavity
    zone boundary polygons.
    """
    markers = markers or []
    zone_polygons = [zp for zp in (zone_polygons or []) if len(zp) >= 3]

    if not markers and not zone_polygons:
        return [Region(outline=list(outline), holes=[list(h) for h in holes], index=0)]

    if markers:
        ref_marker = markers[0]
        perp = (-ref_marker.axis[1], ref_marker.axis[0])
    else:
        perp = (1.0, 0.0)

    def marker_sort_key(m):
        return m.center[0] * perp[0] + m.center[1] * perp[1]

    sorted_markers = sorted(markers, key=marker_sort_key)

    cutting_lines: list[CuttingLine] = []
    seen_cut_keys: set[tuple] = set()

    def _add_cutting_line_unique(cline: CuttingLine):
        eq, cp1, cp2 = cline
        a, b, c = eq
        if a < -1e-9 or (abs(a) <= 1e-9 and b < -1e-9):
            a, b, c = -a, -b, -c
        k1 = (round(cp1[0], 3), round(cp1[1], 3))
        k2 = (round(cp2[0], 3), round(cp2[1], 3))
        if k1 > k2:
            k1, k2 = k2, k1
        key = (round(a, 4), round(b, 4), round(c, 3), k1, k2)
        if key not in seen_cut_keys:
            seen_cut_keys.add(key)
            cutting_lines.append(cline)

    for marker in sorted_markers:
        lines = create_cutting_lines_from_marker_segments(
            marker,
            num_subdivisions=max(1, num_bend_subdivisions),
        )
        for cl in lines:
            _add_cutting_line_unique(cl)

    def _merge_collinear_cutting_lines(raw_lines: list[CuttingLine]) -> list[CuttingLine]:
        groups: dict[tuple, list[tuple[LineEquation, Point, Point]]] = {}
        for eq, cp1, cp2 in raw_lines:
            a, b, c = eq
            if math.hypot(a, b) < 1e-12:
                continue
            if a < -1e-9 or (abs(a) <= 1e-9 and b < -1e-9):
                a, b, c = -a, -b, -c
            gkey = (round(a, 4), round(b, 4), round(c, 3))
            groups.setdefault(gkey, []).append(((a, b, c), cp1, cp2))

        merged_out: list[CuttingLine] = []
        for grp in groups.values():
            if len(grp) == 1:
                merged_out.append(grp[0])
                continue
            eq0 = grp[0][0]
            a, b, c = eq0
            tx, ty = b, -a
            px0, py0 = -a * c, -b * c
            intervals: list[tuple[float, float]] = []
            for _, p1, p2 in grp:
                s1 = (p1[0] - px0) * tx + (p1[1] - py0) * ty
                s2 = (p2[0] - px0) * tx + (p2[1] - py0) * ty
                if s1 > s2:
                    s1, s2 = s2, s1
                intervals.append((s1, s2))
            intervals.sort(key=lambda iv: iv[0])
            merged_iv = [intervals[0]]
            for s1, s2 in intervals[1:]:
                p_s1, p_s2 = merged_iv[-1]
                if s1 <= p_s2 + 1e-4:
                    merged_iv[-1] = (p_s1, max(p_s2, s2))
                else:
                    merged_iv.append((s1, s2))
            for s1, s2 in merged_iv:
                if s2 - s1 > 1e-6:
                    mp1 = (px0 + s1 * tx, py0 + s1 * ty)
                    mp2 = (px0 + s2 * tx, py0 + s2 * ty)
                    merged_out.append((eq0, mp1, mp2))
        return merged_out

    interior_zone_polys: list[Polygon] = []
    hole_bboxes = [_ring_bbox(h) for h in holes]

    def _polys_boundary_intersect(pa: Polygon, pb: Polygon) -> bool:
        ba = _ring_bbox(pa)
        bb = _ring_bbox(pb)
        if ba[2] < bb[0] - 1e-6 or bb[2] < ba[0] - 1e-6 or ba[3] < bb[1] - 1e-6 or bb[3] < ba[1] - 1e-6:
            return False
        na, nb = len(pa), len(pb)
        for i in range(na):
            a1, a2 = pa[i], pa[(i + 1) % na]
            for j in range(nb):
                if _segments_intersect_2d(a1, a2, pb[j], pb[(j + 1) % nb]):
                    return True
        return False

    def _poly_crosses_any(z_idx: int, zpoly: Polygon) -> bool:
        zn = len(zpoly)
        zb = _ring_bbox(zpoly)
        for pt in zpoly:
            if not point_in_polygon(pt, outline):
                return True
            for h, hb in zip(holes, hole_bboxes):
                if hb[0] <= pt[0] <= hb[2] and hb[1] <= pt[1] <= hb[3] and point_in_polygon(pt, h):
                    return True
        for h, hb in zip(holes, hole_bboxes):
            if zb[2] < hb[0] - 1e-6 or hb[2] < zb[0] - 1e-6 or zb[3] < hb[1] - 1e-6 or hb[3] < zb[1] - 1e-6:
                continue
            if any(point_in_polygon(hp, zpoly) for hp in h) or point_in_polygon(get_interior_test_point(h), zpoly):
                return True
        for i in range(zn):
            p1, p2 = zpoly[i], zpoly[(i + 1) % zn]
            on = len(outline)
            for j in range(on):
                if _segments_intersect_2d(p1, p2, outline[j], outline[(j + 1) % on]):
                    return True
            for h, hb in zip(holes, hole_bboxes):
                if zb[2] < hb[0] - 1e-6 or hb[2] < zb[0] - 1e-6 or zb[3] < hb[1] - 1e-6 or hb[3] < zb[1] - 1e-6:
                    continue
                hn = len(h)
                for j in range(hn):
                    if _segments_intersect_2d(p1, p2, h[j], h[(j + 1) % hn]):
                        return True
            for _, cp1, cp2 in cutting_lines:
                if _segments_intersect_2d(p1, p2, cp1, cp2):
                    return True
        z_tp = get_interior_test_point(zpoly)
        for oz_idx, oz_poly in enumerate(zone_polygons):
            if oz_idx == z_idx:
                continue
            ozb = _ring_bbox(oz_poly)
            if zb[2] < ozb[0] - 1e-6 or ozb[2] < zb[0] - 1e-6 or zb[3] < ozb[1] - 1e-6 or ozb[3] < zb[1] - 1e-6:
                continue
            if _polys_boundary_intersect(zpoly, oz_poly):
                return True
            if (
                point_in_polygon(oz_poly[0], zpoly)
                or point_in_polygon(zpoly[0], oz_poly)
                or point_in_polygon(get_interior_test_point(oz_poly), zpoly)
                or point_in_polygon(z_tp, oz_poly)
            ):
                return True
        return False

    seen_zone_edges: set[tuple] = set()
    for z_idx, zpoly in enumerate(zone_polygons):
        if _poly_crosses_any(z_idx, zpoly):
            zn = len(zpoly)
            for i in range(zn):
                p1, p2 = zpoly[i], zpoly[(i + 1) % zn]
                if not points_equal(p1, p2, eps=1e-6):
                    k1 = (round(p1[0], 4), round(p1[1], 4))
                    k2 = (round(p2[0], 4), round(p2[1], 4))
                    ekey = (k1, k2) if k1 <= k2 else (k2, k1)
                    if ekey not in seen_zone_edges:
                        seen_zone_edges.add(ekey)
                        cutting_lines.append((line_from_points(p1, p2), p1, p2))
        else:
            interior_zone_polys.append(zpoly)

    if cutting_lines:
        cutting_lines = _merge_collinear_cutting_lines(cutting_lines)

    if cutting_lines:
        subdivision = PlanarSubdivision(outline, holes, cutting_lines)
        all_regions = subdivision.compute()
        valid_regions = filter_valid_board_regions(all_regions, outline, holes)
        regions_with_holes, non_crossing_holes = associate_holes_with_regions(
            valid_regions, holes, cutting_lines, return_non_crossing=True
        )
        non_crossing_bboxes = [_ring_bbox(h) for h in non_crossing_holes]
        non_crossing_areas = [abs(signed_area(h)) for h in non_crossing_holes]

        for poly in all_regions:
            sa = signed_area(poly)
            if sa >= -1e-6:
                continue
            cw_area = abs(sa)
            tp_self = get_interior_test_point(poly)
            if not point_in_polygon(tp_self, outline):
                continue
            if any(
                abs(cw_area - ha) <= 1e-2
                and hb[0] <= tp_self[0] <= hb[2]
                and hb[1] <= tp_self[1] <= hb[3]
                and point_in_polygon(tp_self, h)
                for h, hb, ha in zip(non_crossing_holes, non_crossing_bboxes, non_crossing_areas)
            ):
                continue
            smaller_nc = [h for h, ha in zip(non_crossing_holes, non_crossing_areas) if ha < cw_area - 1e-2]
            tp = get_interior_test_point(poly, smaller_nc) if smaller_nc else tp_self
            if not point_in_polygon(tp, outline):
                tp = tp_self
            best_i = -1
            best_area = float("inf")
            for i, (reg_out, _) in enumerate(regions_with_holes):
                ra = abs(signed_area(reg_out))
                if ra > cw_area + 1e-3 and point_in_polygon(tp, reg_out):
                    if ra < best_area:
                        best_area = ra
                        best_i = i
            if best_i >= 0:
                regions_with_holes[best_i][1].append(ensure_cw(poly))
    else:
        regions_with_holes = [(list(outline), [list(h) for h in holes])]

    def region_sort_key(rh_tuple):
        region, _ = rh_tuple
        centroid = polygon_centroid(region)
        return centroid[0] * perp[0] + centroid[1] * perp[1]

    sorted_regions_with_holes = sorted(regions_with_holes, key=region_sort_key)

    result: list[Region] = []
    for idx, (region_outline, region_holes) in enumerate(sorted_regions_with_holes):
        fold_before = None
        fold_after = None
        region_pos = region_sort_key((region_outline, region_holes))

        for i, marker in enumerate(sorted_markers):
            marker_pos = marker_sort_key(marker)
            if region_pos < marker_pos:
                fold_after = marker
                if i > 0:
                    fold_before = sorted_markers[i - 1]
                break
        else:
            if sorted_markers:
                fold_before = sorted_markers[-1]

        result.append(Region(
            outline=list(region_outline),
            holes=[list(h) for h in region_holes],
            index=idx,
            fold_before=fold_before,
            fold_after=fold_after,
        ))

    if markers:
        adjacency = build_region_adjacency(result)
        compute_fold_recipes(result, adjacency, markers, board_outline=outline)

    interior_zone_polys.sort(key=lambda p: abs(signed_area(p)), reverse=True)
    for iz_poly in interior_zone_polys:
        iz_ccw = ensure_ccw(iz_poly)
        iz_area = abs(signed_area(iz_ccw))
        if iz_area < 1e-6:
            continue
        iz_center = get_interior_test_point(iz_ccw)
        parent = find_containing_region(iz_center, result)
        if parent is not None:
            if abs(abs(signed_area(parent.outline)) - iz_area) < 1e-3:
                continue
            iz_bb = _ring_bbox(iz_ccw)
            child_holes = []
            remaining_parent_holes = []
            for h, hb in zip(parent.holes, parent.hole_bboxes):
                if hb[0] >= iz_bb[0] - 1e-4 and hb[2] <= iz_bb[2] + 1e-4 and hb[1] >= iz_bb[1] - 1e-4 and hb[3] <= iz_bb[3] + 1e-4:
                    hc = get_interior_test_point(h)
                    if point_in_polygon(hc, iz_ccw):
                        child_holes.append(h)
                        continue
                remaining_parent_holes.append(h)
            remaining_parent_holes.append(ensure_cw(iz_ccw))
            parent.holes = remaining_parent_holes
            parent.refresh_bboxes()
            if not point_in_polygon(parent.representative_point, parent.outline) or any(
                point_in_polygon(parent.representative_point, h) for h in parent.holes
            ):
                parent.representative_point = get_interior_test_point(parent.outline, parent.holes)

            child_region = Region(
                outline=iz_ccw,
                holes=child_holes,
                index=len(result),
                fold_before=parent.fold_before,
                fold_after=parent.fold_after,
                fold_recipe=list(parent.fold_recipe),
                representative_point=get_interior_test_point(iz_ccw, child_holes),
            )
            result.append(child_region)

    return result


def create_cutting_lines_from_marker_segments(
    marker,
    num_subdivisions: int = 1,
) -> list[CuttingLine]:
    """Create finite cutting lines from actual fold marker line segments."""
    center = marker.center
    axis = marker.axis
    zone_width = getattr(marker, "zone_width", 0.0)

    line_a_start = marker.line_a_start
    line_a_end = marker.line_a_end
    line_b_start = marker.line_b_start
    line_b_end = marker.line_b_end

    ax, ay = axis
    length = math.sqrt(ax * ax + ay * ay)
    if length < 1e-10:
        return []
    ax, ay = ax / length, ay / length

    def project_along_axis(p: Point) -> float:
        return (p[0] - center[0]) * ax + (p[1] - center[1]) * ay

    all_points = [line_a_start, line_a_end, line_b_start, line_b_end]
    projections = [project_along_axis(p) for p in all_points]
    min_proj = min(projections)
    max_proj = max(projections)

    perp = (-ay, ax)
    half_width = zone_width * 0.5
    lines = []

    for i in range(num_subdivisions + 1):
        t = -half_width + (i / num_subdivisions) * zone_width
        px = center[0] + t * perp[0]
        py = center[1] + t * perp[1]
        line_eq: LineEquation = (-ay, ax, ay * px - ax * py)
        p1 = (px + min_proj * ax, py + min_proj * ay)
        p2 = (px + max_proj * ax, py + max_proj * ay)
        lines.append((line_eq, p1, p2))

    return lines


def compute_fold_extent_on_board(
    fold_marker,
    board_outline: Polygon,
) -> Optional[tuple[Point, Point]]:
    """Get the finite extent of a fold if it intersects the board, else None."""
    marker_points = [
        fold_marker.line_a_start,
        fold_marker.line_a_end,
        fold_marker.line_b_start,
        fold_marker.line_b_end,
    ]
    center = fold_marker.center
    center_inside = point_in_polygon(center, board_outline)
    any_inside = any(point_in_polygon(p, board_outline) for p in marker_points)

    marker_lines = [
        (fold_marker.line_a_start, fold_marker.line_a_end),
        (fold_marker.line_b_start, fold_marker.line_b_end),
    ]
    crosses_board = False
    n = len(board_outline)
    for line_start, line_end in marker_lines:
        for i in range(n):
            if segments_intersect(line_start, line_end, board_outline[i], board_outline[(i + 1) % n]):
                crosses_board = True
                break
        if crosses_board:
            break

    if not center_inside and not any_inside and not crosses_board:
        return None

    axis = fold_marker.axis
    projections = [(p[0] - center[0]) * axis[0] + (p[1] - center[1]) * axis[1] for p in marker_points]
    min_proj = min(projections)
    max_proj = max(projections)
    return (
        (center[0] + min_proj * axis[0], center[1] + min_proj * axis[1]),
        (center[0] + max_proj * axis[0], center[1] + max_proj * axis[1]),
    )


def segments_intersect(p1: Point, p2: Point, p3: Point, p4: Point) -> bool:
    """Check if closed 2D segments (p1, p2) and (p3, p4) intersect."""
    return _segments_intersect_2d(p1, p2, p3, p4, eps=1e-9)


def _edges_from_polygon(polygon: Polygon) -> set[tuple[tuple[float, float], tuple[float, float]]]:
    edges = set()
    n = len(polygon)
    for i in range(n):
        p1 = (round(polygon[i][0], 6), round(polygon[i][1], 6))
        p2 = (round(polygon[(i + 1) % n][0], 6), round(polygon[(i + 1) % n][1], 6))
        edges.add((min(p1, p2), max(p1, p2)))
    return edges


def build_region_adjacency(regions: list[Region]) -> dict[int, list[int]]:
    """Build adjacency list for regions based on shared edges in O(E)."""
    edge_to_regions: dict[tuple, list[int]] = {}
    for region in regions:
        edges = _edges_from_polygon(region.outline)
        for h in region.holes:
            edges |= _edges_from_polygon(h)
        for e in edges:
            edge_to_regions.setdefault(e, []).append(region.index)

    adjacency_sets: dict[int, set[int]] = {r.index: set() for r in regions}
    for r_ids in edge_to_regions.values():
        if len(r_ids) > 1:
            for a in r_ids:
                for b in r_ids:
                    if a != b:
                        adjacency_sets[a].add(b)
    return {k: sorted(v) for k, v in adjacency_sets.items()}


def classify_point_vs_fold(point: Point, fold_marker) -> str:
    """Classify a point relative to a fold marker as 'BEFORE', 'IN_ZONE', or 'AFTER'."""
    center = fold_marker.center
    axis = fold_marker.axis
    half_width = getattr(fold_marker, "zone_width", 0.0) * 0.5
    perp = (-axis[1], axis[0])
    perp_dist = (point[0] - center[0]) * perp[0] + (point[1] - center[1]) * perp[1]
    if perp_dist < -half_width:
        return "BEFORE"
    if perp_dist > half_width:
        return "AFTER"
    return "IN_ZONE"


def _net_area(region: Region) -> float:
    area = abs(signed_area(region.outline))
    for h in (region.holes or []):
        area -= abs(signed_area(h))
    return max(0.0, area)


def find_anchor_region(regions: list[Region], fold_markers: list) -> Optional[Region]:
    """
    Select the largest net-area non-IN_ZONE region as stationary 3D anchor so the main
    rigid PCB body stays flat regardless of whether folds sit North, South, East, or West.
    """
    if not regions:
        return None
    if not fold_markers:
        return max(regions, key=_net_area)

    non_in_zone = [
        r for r in regions
        if all(classify_point_vs_fold(r.representative_point, fold) != "IN_ZONE" for fold in fold_markers)
    ]
    if non_in_zone:
        return max(non_in_zone, key=_net_area)
    return max(regions, key=_net_area)


def region_in_fold_column(fold_marker, region: Region) -> bool:
    """Check if `region` overlaps the oriented band of `fold_marker` along `fold_marker.axis`."""
    ax, ay = fold_marker.axis
    marker_pts = [
        fold_marker.line_a_start, fold_marker.line_a_end,
        fold_marker.line_b_start, fold_marker.line_b_end,
    ]
    m_proj = [p[0] * ax + p[1] * ay for p in marker_pts]
    r_proj = [p[0] * ax + p[1] * ay for p in region.outline]
    if not m_proj or not r_proj:
        return False
    eps = 0.1
    return not (max(r_proj) < min(m_proj) - eps or min(r_proj) > max(m_proj) + eps)


def fold_reaches_region(fold_marker, region: Region) -> bool:
    """Check if a fold's marker lines physically touch or cross a region."""
    marker_points = [
        fold_marker.line_a_start,
        fold_marker.line_a_end,
        fold_marker.line_b_start,
        fold_marker.line_b_end,
    ]
    for p in marker_points:
        if point_in_polygon(p, region.outline):
            return True

    marker_lines = [
        (fold_marker.line_a_start, fold_marker.line_a_end),
        (fold_marker.line_b_start, fold_marker.line_b_end),
    ]
    n = len(region.outline)
    for line_start, line_end in marker_lines:
        for i in range(n):
            if segments_intersect(line_start, line_end, region.outline[i], region.outline[(i + 1) % n]):
                return True

    return False


def detect_crossed_folds(
    region_from: Region,
    region_to: Region,
    fold_markers: list,
    already_in_recipe_with_class: list,
    fold_extents: dict = None,
) -> list[tuple[object, str, bool]]:
    """Detect which folds are crossed when moving from `region_from` to `region_to`."""
    crossed = []
    point_from = region_from.representative_point
    point_to = region_to.representative_point
    already_in_recipe = [entry[0] for entry in already_in_recipe_with_class]

    for fold in fold_markers:
        already_present = any(f is fold for f in already_in_recipe)

        if not already_present and fold_extents is not None:
            fold_extent = fold_extents.get(id(fold))
            if fold_extent is None:
                continue
            if not fold_reaches_region(fold, region_to) and not region_in_fold_column(fold, region_to):
                continue

        class_to = classify_point_vs_fold(point_to, fold)

        if not already_present:
            class_from = classify_point_vs_fold(point_from, fold)
            if class_from == "BEFORE" and class_to != "BEFORE":
                crossed.append((fold, class_to, False))
            elif class_from == "AFTER" and class_to == "IN_ZONE":
                crossed.append((fold, "IN_ZONE", True))
            elif class_from == "AFTER" and class_to == "BEFORE":
                crossed.append((fold, "AFTER", True))
        else:
            current_class = None
            current_back = False
            for entry in already_in_recipe_with_class:
                f = entry[0]
                if f is fold:
                    current_class = entry[1]
                    current_back = entry[2] if len(entry) > 2 else False
                    break

            if current_class == "IN_ZONE" and class_to != "IN_ZONE":
                exited_opposite = (
                    (not current_back and class_to == "AFTER")
                    or (current_back and class_to == "BEFORE")
                )
                if exited_opposite:
                    crossed.append((fold, "AFTER", current_back))
                else:
                    crossed.append((fold, "REMOVE", current_back))

    return crossed


def compute_fold_recipes(
    regions: list[Region],
    adjacency: dict[int, list[int]],
    fold_markers: list,
    board_outline: Polygon = None,
) -> None:
    """Compute `fold_recipe` for each region using BFS from the largest non-IN_ZONE anchor."""
    if not regions:
        return

    region_by_index = {r.index: r for r in regions}

    fold_extents = None
    if board_outline is not None:
        fold_extents = {}
        for fold in fold_markers:
            extent = compute_fold_extent_on_board(fold, board_outline)
            if extent is not None:
                fold_extents[id(fold)] = extent

    anchor = find_anchor_region(regions, fold_markers)
    if anchor is None:
        return

    queue = deque([anchor])
    visited = {anchor.index}
    anchor.fold_recipe = []

    while queue:
        current = queue.popleft()
        for neighbor_idx in adjacency.get(current.index, []):
            if neighbor_idx in visited:
                continue
            neighbor = region_by_index[neighbor_idx]
            crossed = detect_crossed_folds(
                current, neighbor, fold_markers, current.fold_recipe, fold_extents
            )
            neighbor.fold_recipe = list(current.fold_recipe)

            for fold, classification, entered_from_back in crossed:
                existing_idx = None
                for i, entry in enumerate(neighbor.fold_recipe):
                    if entry[0] is fold:
                        existing_idx = i
                        break

                if existing_idx is not None:
                    if classification == "REMOVE":
                        neighbor.fold_recipe.pop(existing_idx)
                    elif classification == "AFTER":
                        old_entry = neighbor.fold_recipe[existing_idx]
                        old_back = old_entry[2] if len(old_entry) > 2 else False
                        neighbor.fold_recipe[existing_idx] = (fold, "AFTER", old_back)
                elif classification != "REMOVE":
                    neighbor.fold_recipe.append((fold, classification, entered_from_back))

            visited.add(neighbor_idx)
            queue.append(neighbor)

    anchor_pt = anchor.representative_point
    for region in regions:
        if region.index not in visited:
            region.fold_recipe = []
            for fold in fold_markers:
                if fold_extents is not None and id(fold) not in fold_extents:
                    continue
                anchor_side = classify_point_vs_fold(anchor_pt, fold)
                classification = classify_point_vs_fold(region.representative_point, fold)
                if anchor_side == "AFTER":
                    if classification == "IN_ZONE":
                        region.fold_recipe.append((fold, "IN_ZONE", True))
                    elif classification == "BEFORE":
                        region.fold_recipe.append((fold, "AFTER", True))
                elif classification != "BEFORE":
                    region.fold_recipe.append((fold, classification, False))


def find_containing_region(point: Point, regions: list[Region]) -> Optional[Region]:
    """Find the region containing `point` with O(1) outer & hole AABB culling."""
    if not regions:
        return None
    x, y = point
    for region in regions:
        ob = region.outer_bbox
        if x < ob[0] or x > ob[2] or y < ob[1] or y > ob[3]:
            continue
        if not point_in_polygon(point, region.outline):
            continue
        holes = region.holes
        if holes:
            hbs = region.hole_bboxes
            if len(hbs) != len(holes):
                region.refresh_bboxes()
                hbs = region.hole_bboxes
            in_hole = False
            for hb, hole in zip(hbs, holes):
                if hb[0] <= x <= hb[2] and hb[1] <= y <= hb[3]:
                    if point_in_polygon(point, hole):
                        in_hole = True
                        break
            if in_hole:
                continue
        return region

    return None
