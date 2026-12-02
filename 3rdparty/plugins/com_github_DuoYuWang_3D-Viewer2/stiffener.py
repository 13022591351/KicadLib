"""
Stiffener region extraction and queries.

Stiffeners are rigid areas bonded to flex PCBs that cannot bend.
This module extracts stiffener polygons from KiCad layers and provides
geometry queries for validation.
"""

from dataclasses import dataclass
import math

try:
    from .kicad_parser import KiCadPCB
    from .config import Viewer2Config
except ImportError:
    from kicad_parser import KiCadPCB
    from config import Viewer2Config


Point = tuple[float, float]
Polygon = list[Point]


def _signed_polygon_area(polygon: Polygon) -> float:
    """
    Calculate signed area of polygon using shoelace formula.

    Positive area = CCW winding (outer boundary)
    Negative area = CW winding (hole/cutout)
    """
    n = len(polygon)
    if n < 3:
        return 0.0
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += polygon[i][0] * polygon[j][1]
        area -= polygon[j][0] * polygon[i][1]
    return area / 2.0


def _shoelace_area_and_centroid(polygon: Polygon) -> tuple[float, Point]:
    """Return (abs_area, shoelace_centroid) for a simple polygon."""
    n = len(polygon)
    if n == 0:
        return (0.0, (0.0, 0.0))
    if n < 3:
        return (0.0, (sum(p[0] for p in polygon) / n, sum(p[1] for p in polygon) / n))
    a2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        j = (i + 1) % n
        cross = polygon[i][0] * polygon[j][1] - polygon[j][0] * polygon[i][1]
        a2 += cross
        cx += (polygon[i][0] + polygon[j][0]) * cross
        cy += (polygon[i][1] + polygon[j][1]) * cross
    if abs(a2) < 1e-10:
        return (0.0, (sum(p[0] for p in polygon) / n, sum(p[1] for p in polygon) / n))
    return (abs(a2) * 0.5, (cx / (3.0 * a2), cy / (3.0 * a2)))


@dataclass
class StiffenerRegion:
    """
    An external stiffener plate bonded to the PCB (`F.Stiffener` or `B.Stiffener`).
    Each region has its own configurable thickness stored by UUID in `viewer2-config.json`.
    """
    outline: Polygon
    cutouts: list[Polygon]
    layer: str
    thickness: float
    side: str               # "top" or "bottom"
    uuid: str = ""
    name: str = ""
    enabled: bool = True
    id: str = ""

    @property
    def area(self) -> float:
        """Calculate net solid polygon area (outer area minus cutouts)."""
        outer_area = abs(_signed_polygon_area(self.outline))
        cut_area = sum(abs(_signed_polygon_area(c)) for c in (self.cutouts or []))
        return max(0.0, outer_area - cut_area)

    @property
    def centroid(self) -> Point:
        """Calculate net area-weighted centroid subtracting cutouts."""
        a_out, c_out = _shoelace_area_and_centroid(self.outline)
        if a_out <= 1e-10 or not self.cutouts:
            return c_out
        wx = a_out * c_out[0]
        wy = a_out * c_out[1]
        net_a = a_out
        for cut in self.cutouts:
            a_c, c_c = _shoelace_area_and_centroid(cut)
            if a_c > 1e-10:
                wx -= a_c * c_c[0]
                wy -= a_c * c_c[1]
                net_a -= a_c
        if net_a <= 1e-10:
            return c_out
        return (wx / net_a, wy / net_a)


def _polygon_centroid(polygon: Polygon) -> Point:
    """Calculate vertex average of a polygon."""
    n = len(polygon)
    if n == 0:
        return (0.0, 0.0)
    cx = sum(p[0] for p in polygon) / n
    cy = sum(p[1] for p in polygon) / n
    return (cx, cy)


def _polygon_interior_point(polygon: Polygon) -> Point:
    """Return a point guaranteed to lie strictly inside `polygon` (even for concave shapes)."""
    n = len(polygon)
    if n < 3:
        return _polygon_centroid(polygon)
    area = _signed_polygon_area(polygon)
    sign = 1.0 if area >= 0 else -1.0
    for i in range(n):
        p1 = polygon[i]
        p2 = polygon[(i + 1) % n]
        dx = p2[0] - p1[0]
        dy = p2[1] - p1[1]
        length = math.hypot(dx, dy)
        if length < 1e-9:
            continue
        nx = -dy / length * sign
        ny = dx / length * sign
        mx = 0.5 * (p1[0] + p2[0])
        my = 0.5 * (p1[1] + p2[1])
        for eps in (min(length * 0.01, 0.05), 1e-3, 1e-4):
            cand = (mx + nx * eps, my + ny * eps)
            if point_in_polygon(cand, polygon):
                return cand
    return _polygon_centroid(polygon)


def _extract_stiffeners_from_layer(
    pcb: KiCadPCB,
    layer: str,
    side: str,
    config: Viewer2Config = None,
    default_thickness: float = 0.2,
) -> list[StiffenerRegion]:
    """Extract stiffener polygons (with cutouts & KiCad UUIDs) from `F.Stiffener` or `B.Stiffener`."""
    raw_polys = [lp for lp in pcb.get_layer_polygons(layer) if len(lp.vertices) >= 3]
    if not raw_polys:
        return []

    filled_polys = [lp for lp in raw_polys if getattr(lp, "filled", False)]
    if filled_polys:
        unfilled_polys = [lp for lp in raw_polys if not getattr(lp, "filled", False)]
        if unfilled_polys:
            filled_sigs = [
                (abs(_signed_polygon_area(lp.vertices)), *_polygon_centroid(lp.vertices))
                for lp in filled_polys
            ]
            target_polys = list(filled_polys)
            for lp in unfilled_polys:
                ua = abs(_signed_polygon_area(lp.vertices))
                if ua < 1e-6:
                    continue
                ucx, ucy = _polygon_centroid(lp.vertices)
                is_dup = any(
                    abs(ua - fa) <= max(0.05, fa * 0.01) and abs(ucx - fcx) < 0.2 and abs(ucy - fcy) < 0.2
                    for fa, fcx, fcy in filled_sigs
                )
                if not is_dup:
                    target_polys.append(lp)
        else:
            target_polys = filled_polys
    else:
        target_polys = raw_polys
    valid_polygons = [lp.vertices for lp in target_polys]
    poly_uuids = [getattr(lp, "uuid", "") or "" for lp in target_polys]

    n = len(valid_polygons)
    areas = [abs(_signed_polygon_area(p)) for p in valid_polygons]
    test_pts = [_polygon_interior_point(p) for p in valid_polygons]

    is_hole = [False] * n
    hole_parent = [-1] * n
    for i in range(n):
        containers = [
            j for j in range(n)
            if j != i and areas[j] > areas[i] + 1e-9 and point_in_polygon(test_pts[i], valid_polygons[j])
        ]
        if len(containers) % 2 == 1:
            is_hole[i] = True
            hole_parent[i] = min(containers, key=lambda j: areas[j])

    outer_indices = [i for i in range(n) if not is_hole[i]]
    outer_to_holes: dict[int, list[Polygon]] = {i: [] for i in outer_indices}
    for i in range(n):
        if is_hole[i] and hole_parent[i] in outer_to_holes:
            outer_to_holes[hole_parent[i]].append(valid_polygons[i])

    result = []
    side_tag = "Top" if side == "top" else "Bot"
    for region_idx, i in enumerate(outer_indices):
        outline = valid_polygons[i]
        if _signed_polygon_area(outline) < 0:
            outline = list(reversed(outline))

        cutouts = []
        for hole in outer_to_holes[i]:
            if _signed_polygon_area(hole) > 0:
                hole = list(reversed(hole))
            cutouts.append(hole)

        uid = poly_uuids[i]
        default_name = f"Stiff_{side_tag}{region_idx + 1}"
        ov = (
            config.get_stiffener_params(uuid=uid, index=region_idx, side=side, name=default_name)
            if config is not None
            else None
        ) or {}
        try:
            thick_v = float(ov.get("thickness_mm", default_thickness))
            thick = max(0.01, thick_v) if math.isfinite(thick_v) else default_thickness
        except (TypeError, ValueError):
            thick = default_thickness
        name = str(ov.get("name") or default_name)
        enabled = bool(ov.get("enabled", True))
        stable_id = uid or f"{side}_{region_idx}"

        result.append(StiffenerRegion(
            outline=outline,
            cutouts=cutouts,
            layer=layer,
            thickness=thick,
            side=side,
            uuid=uid,
            name=name,
            enabled=enabled,
            id=stable_id,
        ))

    return result


def extract_stiffeners(pcb: KiCadPCB, config: Viewer2Config) -> list[StiffenerRegion]:
    """Extract all stiffener regions from `F.Stiffener` (top) and `B.Stiffener` (bottom)."""
    result = []
    if getattr(config, "stiffener_layer_top", ""):
        result.extend(_extract_stiffeners_from_layer(pcb, config.stiffener_layer_top, "top", config=config))
    if getattr(config, "stiffener_layer_bottom", ""):
        result.extend(_extract_stiffeners_from_layer(pcb, config.stiffener_layer_bottom, "bottom", config=config))
    return result


def point_in_polygon(point: Point, polygon: Polygon) -> bool:
    """
    Check if a point is inside or on the boundary of a polygon using exact edge distance
    followed by strict half-open ray casting (handles peak/trough vertices cleanly).
    """
    x, y = point
    n = len(polygon)
    if n < 3:
        return False

    inside = False
    eps2 = 1e-18
    j = n - 1

    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]

        dx = xj - xi
        dy = yj - yi
        l2 = dx * dx + dy * dy
        if l2 > 1e-20:
            t = max(0.0, min(1.0, ((x - xi) * dx + (y - yi) * dy) / l2))
            qx = xi + t * dx
            qy = yi + t * dy
            if (x - qx) ** 2 + (y - qy) ** 2 <= eps2:
                return True
        elif (x - xi) ** 2 + (y - yi) ** 2 <= eps2:
            return True

        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside

        j = i

    return inside


def point_in_stiffener_region(point: Point, stiffener: StiffenerRegion) -> bool:
    """Return True if point is inside an enabled stiffener's solid area (excluding cutouts)."""
    if not getattr(stiffener, "enabled", True):
        return False
    if not point_in_polygon(point, stiffener.outline):
        return False
    for hole in stiffener.cutouts:
        if point_in_polygon(point, hole):
            return False
    return True


def segment_intersects_polygon(p1: Point, p2: Point, polygon: Polygon, strict: bool = False) -> bool:
    """Check if a line segment intersects a polygon boundary."""
    n = len(polygon)
    if n < 3:
        return False

    for i in range(n):
        j = (i + 1) % n
        if _segments_intersect(p1, p2, polygon[i], polygon[j], strict=strict):
            return True

    return False


def _segments_intersect(p1: Point, p2: Point, p3: Point, p4: Point, strict: bool = False) -> bool:
    """
    Check if two line segments intersect.
    When `strict=True`, only proper interior crossings return True (boundary/endpoint touches return False).
    """
    def cross(o: Point, a: Point, b: Point) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    d1 = cross(p3, p4, p1)
    d2 = cross(p3, p4, p2)
    d3 = cross(p1, p2, p3)
    d4 = cross(p1, p2, p4)

    eps = 1e-10
    if ((d1 > eps and d2 < -eps) or (d1 < -eps and d2 > eps)) and \
       ((d3 > eps and d4 < -eps) or (d3 < -eps and d4 > eps)):
        return True

    if strict:
        return False

    if abs(d1) <= eps and _on_segment(p3, p1, p4):
        return True
    if abs(d2) <= eps and _on_segment(p3, p2, p4):
        return True
    if abs(d3) <= eps and _on_segment(p1, p3, p2):
        return True
    if abs(d4) <= eps and _on_segment(p1, p4, p2):
        return True

    return False


def _on_segment(p: Point, q: Point, r: Point) -> bool:
    """Check if point q lies on segment pr."""
    return (min(p[0], r[0]) - 1e-10 <= q[0] <= max(p[0], r[0]) + 1e-10 and
            min(p[1], r[1]) - 1e-10 <= q[1] <= max(p[1], r[1]) + 1e-10)
