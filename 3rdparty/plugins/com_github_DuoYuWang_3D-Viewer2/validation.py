"""
Validation module for flex, rigid-flex, and cavity PCB design rules.

Checks for:
- Fold bend zones strictly overlapping enabled stiffeners (respecting cutouts)
- Overlapping top (`F.Cavity`) + bottom (`B.Cavity`) depths meeting or exceeding board thickness
- Active folds placed outside `FLEX` regions on rigid-flex boards
- Live minimum bend radius violations (using local effective thickness)
- Components placed inside bend zones
"""

from dataclasses import dataclass, field
import math
from typing import Optional

try:
    from .markers import FoldMarker
    from .stiffener import (
        StiffenerRegion,
        segment_intersects_polygon,
        point_in_polygon,
    )
    from .geometry import BoardGeometry, BoundingBox
    from .config import Viewer2Config
    from .earcut import earcut_polygon_with_holes
except ImportError:
    from markers import FoldMarker
    from stiffener import (
        StiffenerRegion,
        segment_intersects_polygon,
        point_in_polygon,
    )
    from geometry import BoardGeometry, BoundingBox
    from config import Viewer2Config
    from earcut import earcut_polygon_with_holes


def _live_bend_radius(marker: FoldMarker) -> float:
    """Compute live bend radius from current angle & zone_width (never stale cached `marker.radius`)."""
    rad = abs(getattr(marker, "angle_radians", math.radians(getattr(marker, "angle_degrees", 0.0))))
    if rad <= 1e-6:
        return float("inf")
    return float(marker.zone_width) / rad


def _fold_display_name(marker: FoldMarker, idx: int) -> str:
    return getattr(marker, "label", "") or f"Fold {idx + 1}"


def _signed_poly_area(poly: list[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    a = 0.0
    for i in range(n):
        j = (i + 1) % n
        a += poly[i][0] * poly[j][1] - poly[j][0] * poly[i][1]
    return a * 0.5


def _ensure_ccw(poly: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return list(reversed(poly)) if _signed_poly_area(poly) < 0.0 else list(poly)


def _ensure_cw(poly: list[tuple[float, float]]) -> list[tuple[float, float]]:
    return list(reversed(poly)) if _signed_poly_area(poly) > 0.0 else list(poly)


def _point_strictly_inside(pt: tuple[float, float], poly: list[tuple[float, float]], eps: float = 1e-5) -> bool:
    """Return True if `pt` is strictly inside `poly` (not merely on its boundary)."""
    if not poly or len(poly) < 3 or not point_in_polygon(pt, poly):
        return False
    px, py = pt
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        if l2 < 1e-14:
            continue
        t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
        qx, qy = x1 + t * dx, y1 + t * dy
        if math.hypot(px - qx, py - qy) <= eps:
            return False
    return True


def _interior_sample_points(poly: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return guaranteed interior points via Earcut triangle centroids (exact for concave L/U shapes)."""
    tris, verts = earcut_polygon_with_holes(_ensure_ccw(poly), None)
    pts: list[tuple[float, float]] = []
    for i0, i1, i2 in tris:
        p0, p1, p2 = verts[i0], verts[i1], verts[i2]
        area2 = abs((p1[0] - p0[0]) * (p2[1] - p0[1]) - (p2[0] - p0[0]) * (p1[1] - p0[1]))
        if area2 > 1e-8:
            pts.append(((p0[0] + p1[0] + p2[0]) / 3.0, (p0[1] + p1[1] + p2[1]) / 3.0))
    if not pts and poly:
        pts.append((sum(p[0] for p in poly) / len(poly), sum(p[1] for p in poly) / len(poly)))
    return pts


def _polygons_strictly_overlap(poly_a: list[tuple[float, float]], poly_b: list[tuple[float, float]]) -> bool:
    """Return True if two polygons have non-zero interior overlap (ignoring boundary-only touching)."""
    if len(poly_a) < 3 or len(poly_b) < 3:
        return False
    ax0 = min(p[0] for p in poly_a)
    ax1 = max(p[0] for p in poly_a)
    ay0 = min(p[1] for p in poly_a)
    ay1 = max(p[1] for p in poly_a)
    bx0 = min(p[0] for p in poly_b)
    bx1 = max(p[0] for p in poly_b)
    by0 = min(p[1] for p in poly_b)
    by1 = max(p[1] for p in poly_b)
    if ax1 <= bx0 + 1e-6 or bx1 <= ax0 + 1e-6 or ay1 <= by0 + 1e-6 or by1 <= ay0 + 1e-6:
        return False
    for i in range(len(poly_a)):
        p1, p2 = poly_a[i], poly_a[(i + 1) % len(poly_a)]
        if segment_intersects_polygon(p1, p2, poly_b, strict=True):
            return True
    for p in poly_a:
        if _point_strictly_inside(p, poly_b):
            return True
    for p in poly_b:
        if _point_strictly_inside(p, poly_a):
            return True
    for pt in _interior_sample_points(poly_a):
        if _point_strictly_inside(pt, poly_b):
            return True
    for pt in _interior_sample_points(poly_b):
        if _point_strictly_inside(pt, poly_a):
            return True
    return False


@dataclass
class ValidationWarning:
    """A single validation warning."""
    category: str  # "stiffener", "bend_radius", "component", "cavity", "rigid_flex"
    severity: str  # "error", "warning", "info"
    message: str
    details: dict = field(default_factory=dict)


@dataclass
class ValidationResult:
    """Results of all validation checks."""
    warnings: list[ValidationWarning] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(w.severity == "error" for w in self.warnings)

    @property
    def has_warnings(self) -> bool:
        return any(w.severity == "warning" for w in self.warnings)

    @property
    def error_count(self) -> int:
        return sum(1 for w in self.warnings if w.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for w in self.warnings if w.severity == "warning")

    def get_by_category(self, category: str) -> list[ValidationWarning]:
        return [w for w in self.warnings if w.category == category]


def _get_bend_zone_polygon(marker: FoldMarker) -> list[tuple[float, float]]:
    """Get the bend zone as a polygon (rectangle between the two fold lines)."""
    return [
        marker.line_a_start,
        marker.line_a_end,
        marker.line_b_end,
        marker.line_b_start,
    ]


def _bbox_overlaps_bend_zone(bbox: BoundingBox, marker: FoldMarker) -> bool:
    """Check if a bounding box strictly overlaps the bend zone."""
    bbox_poly = [
        (bbox.min_x, bbox.min_y),
        (bbox.max_x, bbox.min_y),
        (bbox.max_x, bbox.max_y),
        (bbox.min_x, bbox.max_y),
    ]
    return _polygons_strictly_overlap(bbox_poly, _get_bend_zone_polygon(marker))


def _sample_fold_board_points(
    marker: FoldMarker,
    board: Optional[BoardGeometry] = None,
) -> list[tuple[float, float]]:
    """
    Sample points across the fold span and bend width, excluding points that lie
    in `Edge.Cuts` air gaps (outside `board.outline` or inside `board.cutouts`).
    """
    p00 = marker.line_a_start
    p10 = marker.line_a_end
    p11 = marker.line_b_end
    p01 = marker.line_b_start

    raw_samples: list[tuple[float, float]] = []
    for u in (0.05, 0.15, 0.30, 0.50, 0.70, 0.85, 0.95):
        for v in (0.20, 0.50, 0.80):
            px = (1.0 - u) * (1.0 - v) * p00[0] + u * (1.0 - v) * p10[0] + u * v * p11[0] + (1.0 - u) * v * p01[0]
            py = (1.0 - u) * (1.0 - v) * p00[1] + u * (1.0 - v) * p10[1] + u * v * p11[1] + (1.0 - u) * v * p01[1]
            raw_samples.append((px, py))

    if board is None or not getattr(board, "outline", None) or len(board.outline.vertices) < 3:
        return raw_samples or [marker.center]

    outline_verts = [(p[0], p[1]) for p in board.outline.vertices]
    cutouts_verts = [
        [(p[0], p[1]) for p in c.vertices]
        for c in (getattr(board, "cutouts", None) or [])
        if len(c.vertices) >= 3
    ]
    valid: list[tuple[float, float]] = []
    for pt in raw_samples:
        if not _point_strictly_inside(pt, outline_verts, eps=1e-4):
            continue
        if any(point_in_polygon(pt, hole) for hole in cutouts_verts):
            continue
        valid.append(pt)
    if valid:
        return valid
    if point_in_polygon(marker.center, outline_verts) and not any(
        point_in_polygon(marker.center, hole) for hole in cutouts_verts
    ):
        return [marker.center]
    return []


def check_fold_stiffener_conflicts(
    markers: list[FoldMarker],
    stiffeners: list[StiffenerRegion]
) -> list[ValidationWarning]:
    """
    Check if any active fold bend zone strictly overlaps the solid material
    of any enabled stiffener (triangulating cutouts exactly via Earcut).
    """
    warnings = []
    if not stiffeners:
        return warnings

    enabled_stiffs = [(j, s) for j, s in enumerate(stiffeners) if getattr(s, "enabled", True)]
    if not enabled_stiffs:
        return warnings

    stiff_tris_cache: dict[int, list[list[tuple[float, float]]]] = {}
    for j, stiffener in enabled_stiffs:
        if stiffener.cutouts:
            outer_ccw = _ensure_ccw(stiffener.outline)
            holes_cw = [_ensure_cw(c) for c in stiffener.cutouts if len(c) >= 3]
            tris, verts = earcut_polygon_with_holes(outer_ccw, holes_cw)
            solid_tris: list[list[tuple[float, float]]] = []
            for a, b, c in tris:
                tri_p = [verts[a], verts[b], verts[c]]
                if abs(_signed_poly_area(tri_p)) > 1e-8:
                    solid_tris.append(tri_p)
            stiff_tris_cache[j] = solid_tris

    for i, marker in enumerate(markers):
        fold_name = _fold_display_name(marker, i)
        bz = _get_bend_zone_polygon(marker)

        for j, stiffener in enabled_stiffs:
            stiff_name = getattr(stiffener, "name", "") or f"Stiffener {j + 1} ({stiffener.side})"
            if not _polygons_strictly_overlap(bz, stiffener.outline):
                continue

            if not stiffener.cutouts:
                conflict = True
            else:
                conflict = any(_polygons_strictly_overlap(bz, tri) for tri in stiff_tris_cache.get(j, ()))

            if conflict:
                warnings.append(ValidationWarning(
                    category="stiffener",
                    severity="error",
                    message=f"{fold_name} crosses {stiff_name}",
                    details={
                        "fold_index": i,
                        "stiffener_index": j,
                        "stiffener_side": stiffener.side,
                        "fold_center": marker.center,
                    }
                ))

    return warnings


def check_cavity_overlaps(
    removal_zones: list = None,
    stackup=None,
) -> list[ValidationWarning]:
    """Warn if overlapping enabled F.Cavity + B.Cavity depths equal or exceed board thickness."""
    if not removal_zones or stackup is None:
        return []
    enabled = [z for z in removal_zones if getattr(z, "enabled", True) and len(getattr(z, "polygon", [])) >= 3]
    top_zones = [z for z in enabled if (getattr(z, "side", "top") or "top").lower() != "bottom"]
    bot_zones = [z for z in enabled if (getattr(z, "side", "top") or "top").lower() == "bottom"]
    warnings = []
    t_total = float(getattr(stackup, "total_thickness", 0.0) or 0.0)
    if t_total <= 0:
        return []
    for tz in top_zones:
        for bz in bot_zones:
            if float(tz.depth_mm) + float(bz.depth_mm) >= t_total - 1e-4:
                if _polygons_strictly_overlap(tz.polygon, bz.polygon):
                    warnings.append(ValidationWarning(
                        category="cavity",
                        severity="error",
                        message=(
                            f"Cavities '{tz.name}' ({tz.depth_mm:.2f}mm) + '{bz.name}' "
                            f"({bz.depth_mm:.2f}mm) >= board thickness ({t_total:.2f}mm)"
                        ),
                        details={"top_zone": tz.name, "bottom_zone": bz.name, "total_thickness": t_total},
                    ))
    return warnings


def _max_fold_local_thickness(
    marker: FoldMarker,
    base_thick: float,
    removal_zones: list = None,
    stackup=None,
    board: Optional[BoardGeometry] = None,
) -> float:
    if not removal_zones or stackup is None:
        return base_thick
    enabled = [z for z in removal_zones if getattr(z, "enabled", True) and getattr(z, "polygon", None)]
    if not enabled:
        return base_thick
    sample_pts = _sample_fold_board_points(marker, board=board)
    if not sample_pts:
        sample_pts = [marker.center]
    thicknesses: list[float] = []
    for pt in sample_pts:
        covering = [z for z in enabled if point_in_polygon(pt, z.polygon)]
        if covering:
            thicknesses.append(stackup.compute_effective_stackup(covering).thickness)
        else:
            thicknesses.append(base_thick)
    return max(thicknesses) if thicknesses else base_thick


def check_bend_radius(
    markers: list[FoldMarker],
    config: Viewer2Config,
    removal_zones: list = None,
    stackup=None,
    board: Optional[BoardGeometry] = None,
) -> list[ValidationWarning]:
    """
    Check if bend radius meets minimum requirements using live angle-derived radius
    and maximum local effective thickness across the fold's board span.
    """
    warnings = []
    base_thick = float(getattr(stackup, "total_thickness", 0.0) or config.board_thickness)

    for i, marker in enumerate(markers):
        fold_name = _fold_display_name(marker, i)

        if abs(marker.angle_degrees) < 0.1:
            continue

        local_thickness = _max_fold_local_thickness(
            marker, base_thick, removal_zones=removal_zones, stackup=stackup, board=board
        )
        min_radius = config.min_bend_radius_factor * local_thickness
        actual_radius = _live_bend_radius(marker)

        if actual_radius < min_radius:
            ratio = actual_radius / local_thickness if local_thickness > 0 else 0
            severity = "error" if actual_radius < min_radius * 0.5 else "warning"

            warnings.append(ValidationWarning(
                category="bend_radius",
                severity=severity,
                message=f"{fold_name}: radius {actual_radius:.2f}mm < min {min_radius:.2f}mm (t={local_thickness:.2f}mm)",
                details={
                    "fold_index": i,
                    "actual_radius": actual_radius,
                    "min_radius": min_radius,
                    "radius_factor": ratio,
                    "min_factor": config.min_bend_radius_factor,
                    "board_thickness": local_thickness,
                }
            ))
        elif actual_radius < min_radius * 1.5:
            warnings.append(ValidationWarning(
                category="bend_radius",
                severity="info",
                message=f"{fold_name}: radius {actual_radius:.2f}mm near minimum",
                details={
                    "fold_index": i,
                    "actual_radius": actual_radius,
                    "min_radius": min_radius,
                }
            ))

    return warnings


def check_folds_in_rigid_regions(
    markers: list[FoldMarker],
    removal_zones: list = None,
    stackup=None,
    board: Optional[BoardGeometry] = None,
) -> list[ValidationWarning]:
    """
    For rigid-flex boards, verify that every active fold marker's board span lies inside
    a flexible region (excluding `Edge.Cuts` air gaps) and does not bend rigid FR4.
    """
    if stackup is not None and stackup.default_effective_stackup().is_flex:
        return []
    if not removal_zones:
        return []
    enabled = [z for z in removal_zones if z.enabled and len(getattr(z, "polygon", [])) >= 3]
    if not enabled:
        return []

    has_any_flex = any(z.kind == "FLEX" or getattr(z, "is_flex", False) for z in enabled)
    if not has_any_flex and stackup is not None:
        for z in enabled:
            for pt in _interior_sample_points(z.polygon)[:3]:
                cov = [oz for oz in enabled if point_in_polygon(pt, oz.polygon)]
                if cov and stackup.compute_effective_stackup(cov).is_flex:
                    has_any_flex = True
                    break
            if has_any_flex:
                break
    if not has_any_flex:
        return []

    warnings = []
    for i, marker in enumerate(markers):
        if abs(marker.angle_degrees) < 0.1:
            continue
        sample_pts = _sample_fold_board_points(marker, board=board)
        if not sample_pts:
            continue
        outside_pt = None
        for pt in sample_pts:
            covering = [z for z in enabled if point_in_polygon(pt, z.polygon)]
            in_flex = any(z.kind == "FLEX" or getattr(z, "is_flex", False) for z in covering)
            if not in_flex and covering and stackup is not None:
                in_flex = stackup.compute_effective_stackup(covering).is_flex
            if not in_flex:
                outside_pt = pt
                break
        if outside_pt is not None:
            fold_name = _fold_display_name(marker, i)
            warnings.append(ValidationWarning(
                category="rigid_flex",
                severity="error",
                message=f"{fold_name} is outside any FLEX region (bending rigid substrate)",
                details={"fold_index": i, "fold_center": marker.center, "violating_point": outside_pt},
            ))
    return warnings


def check_components_in_bend_zones(
    markers: list[FoldMarker],
    board: BoardGeometry
) -> list[ValidationWarning]:
    """Check if any components are placed in bend zones."""
    warnings = []

    for i, marker in enumerate(markers):
        fold_name = _fold_display_name(marker, i)

        for comp in board.components:
            if _bbox_overlaps_bend_zone(comp.bounding_box, marker):
                warnings.append(ValidationWarning(
                    category="component",
                    severity="warning",
                    message=f"{comp.reference} in {fold_name} bend zone",
                    details={
                        "fold_index": i,
                        "component_ref": comp.reference,
                        "component_value": comp.value,
                        "component_center": comp.center,
                        "component_layer": comp.layer,
                    }
                ))

    return warnings


def validate_design(
    markers: list[FoldMarker],
    board: BoardGeometry,
    stiffeners: list[StiffenerRegion],
    config: Viewer2Config,
    removal_zones: list = None,
    stackup=None,
) -> ValidationResult:
    """Run all validation checks on the flex / rigid-flex PCB design."""
    result = ValidationResult()

    result.warnings.extend(check_fold_stiffener_conflicts(markers, stiffeners))
    result.warnings.extend(check_cavity_overlaps(removal_zones, stackup=stackup))
    result.warnings.extend(check_folds_in_rigid_regions(markers, removal_zones, stackup=stackup, board=board))
    result.warnings.extend(check_bend_radius(markers, config, removal_zones=removal_zones, stackup=stackup, board=board))
    result.warnings.extend(check_components_in_bend_zones(markers, board))

    return result


def get_fold_radius_status(
    marker: FoldMarker,
    config: Viewer2Config,
    removal_zones: list = None,
    stackup=None,
    board: Optional[BoardGeometry] = None,
) -> str:
    """Get the status color for a fold's bend radius ("green", "yellow", or "red")."""
    if abs(marker.angle_degrees) < 0.1:
        return "green"

    base_thick = float(getattr(stackup, "total_thickness", 0.0) or config.board_thickness)
    local_thickness = _max_fold_local_thickness(
        marker, base_thick, removal_zones=removal_zones, stackup=stackup, board=board
    )
    min_radius = config.min_bend_radius_factor * local_thickness
    actual_radius = _live_bend_radius(marker)

    if actual_radius >= min_radius:
        return "green"
    elif actual_radius >= min_radius * 0.5:
        return "yellow"
    return "red"
