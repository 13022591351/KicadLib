"""
CAD-Native Bend Zone Detection (`Flex.Fold` single source of truth).

Bend zones are defined cleanly on `Flex.Fold`:
  - Solid-filled rectangles, rotated rectangles, or trapezoids (`gr_rect` / `gr_poly`,
    falling back to closed outlines if no solid shapes are present) define the bend
    region and midline arc width `W`.
  - Optional dashed/solid centerline (`gr_line` on `Flex.Fold`) whose endpoints may
    extend beyond both sides of the bend shape defines the exact bend hinge axis.
  - Bend angle & label are configured inside the plugin and saved in `viewer2-config.json`
    by KiCad shape UUID (zero text clutter on the PCB!).
  - Supports continuous / adjacent multi-folds (S-bend, double-90° U-bend, accordion,
    3D orthogonal multi-folds).
"""

from dataclasses import dataclass
import math
from typing import Optional

try:
    from .kicad_parser import KiCadPCB, GraphicLine
except ImportError:
    from kicad_parser import KiCadPCB, GraphicLine


FOLD_MARKER_LAYER = "Flex.Fold"


@dataclass
class FoldMarker:
    """A detected bend zone with all geometric parameters needed for 3D bending."""
    line_a_start: tuple[float, float]
    line_a_end: tuple[float, float]
    line_b_start: tuple[float, float]
    line_b_end: tuple[float, float]

    angle_degrees: float        # Positive = bend toward +Z (F.Cu), negative = toward -Z (B.Cu)
    zone_width: float           # Arc length W perpendicular to fold axis (mm)
    radius: float               # Bend radius R = W / |angle_rad| (mm)
    axis: tuple[float, float]   # Unit vector along bend hinge axis
    center: tuple[float, float] # Geometric center of bend zone

    label: str = ""
    uuid: str = ""
    neutral_z: float = 0.0      # Physical neutral axis Z height relative to board top (mm)

    @property
    def angle_radians(self) -> float:
        return math.radians(self.angle_degrees)

    def __repr__(self):
        lbl = f"'{self.label}', " if self.label else ""
        return (
            f"FoldMarker({lbl}angle={self.angle_degrees:.1f}°, "
            f"W={self.zone_width:.2f}mm, R={self.radius:.2f}mm, "
            f"center=({self.center[0]:.2f}, {self.center[1]:.2f}))"
        )


def _point_in_poly_2d(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon check."""
    x, y = pt
    n = len(poly)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _normalize_axis_vector(ax: float, ay: float) -> tuple[float, float]:
    """Normalize fold axis unit vector with continuous canonical sign (no ±45° flip)."""
    length = math.hypot(ax, ay)
    if length < 1e-9:
        return (1.0, 0.0)
    ax, ay = ax / length, ay / length
    if ax < -1e-9 or (abs(ax) <= 1e-9 and ay < 0.0):
        ax, ay = -ax, -ay
    return (ax, ay)


def _line_is_poly_edge(line: GraphicLine, polygons: list[list[tuple[float, float]]], tol: float = 0.05) -> bool:
    """
    Return True if `line` coincides or is collinear-overlapping with any boundary edge
    of any closed polygon (including overhanging boundary lines along slanted trapezoid edges).
    """
    p1 = (line.start_x, line.start_y)
    p2 = (line.end_x, line.end_y)
    lx, ly = p2[0] - p1[0], p2[1] - p1[1]
    line_len = math.hypot(lx, ly)
    sin_limit = math.sin(math.radians(5.0))

    for raw_poly in polygons:
        poly = _dedup_poly_verts(raw_poly) if len(raw_poly) >= 2 else raw_poly
        n = len(poly)
        if n < 2:
            continue
        for i in range(n):
            a, b = poly[i], poly[(i + 1) % n]
            if (
                (math.hypot(p1[0] - a[0], p1[1] - a[1]) <= tol and math.hypot(p2[0] - b[0], p2[1] - b[1]) <= tol)
                or (math.hypot(p1[0] - b[0], p1[1] - b[1]) <= tol and math.hypot(p2[0] - a[0], p2[1] - a[1]) <= tol)
            ):
                return True

            ex, ey = b[0] - a[0], b[1] - a[1]
            elen = math.hypot(ex, ey)
            if elen <= 1e-6:
                continue
            ux, uy = ex / elen, ey / elen
            perp1 = abs((p1[0] - a[0]) * uy - (p1[1] - a[1]) * ux)
            if perp1 > tol:
                continue
            perp2 = abs((p2[0] - a[0]) * uy - (p2[1] - a[1]) * ux)
            if perp2 > tol:
                continue

            t1 = (p1[0] - a[0]) * ux + (p1[1] - a[1]) * uy
            t2 = (p2[0] - a[0]) * ux + (p2[1] - a[1]) * uy
            t_lo, t_hi = (t1, t2) if t1 <= t2 else (t2, t1)
            overlap = min(t_hi, elen) - max(t_lo, 0.0)
            if line_len <= tol:
                if overlap >= -tol:
                    return True
            else:
                sin_ang = abs(lx * uy - ly * ux) / line_len
                if sin_ang <= sin_limit and overlap > min(tol, 0.25 * min(elen, line_len)):
                    return True
    return False


def _merge_intervals(intervals: list[tuple[float, float]], tol: float = 1e-4) -> list[tuple[float, float]]:
    if not intervals:
        return []
    merged = [intervals[0]]
    for a, b in intervals[1:]:
        pa, pb = merged[-1]
        if a <= pb + tol:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def _board_span_along_axis(
    center: tuple[float, float],
    axis: tuple[float, float],
    outline: list[tuple[float, float]],
    cutouts: Optional[list[list[tuple[float, float]]]] = None,
) -> Optional[float]:
    """
    Return the local board cross-section chord width through `center` along `axis`,
    accounting for internal `Edge.Cuts` cutouts and selecting the contiguous chord
    interval containing `center` (or total finger span if `center` lies in an internal slot).
    """
    if len(outline) < 3:
        return None
    dx, dy = axis
    ox, oy = center
    hits: list[float] = []
    rings = [outline] + [c for c in (cutouts or []) if len(c) >= 3]
    for ring in rings:
        n = len(ring)
        for i in range(n):
            x1, y1 = ring[i]
            x2, y2 = ring[(i + 1) % n]
            ex, ey = x2 - x1, y2 - y1
            denom = dx * ey - dy * ex
            if abs(denom) < 1e-10:
                continue
            rx, ry = x1 - ox, y1 - oy
            t = (rx * ey - ry * ex) / denom
            u = (rx * dy - ry * dx) / denom
            if -1e-6 <= u <= 1.0 + 1e-6:
                hits.append(t)

    if len(hits) < 2:
        return None
    hits.sort()
    uniq = [hits[0]]
    for t in hits[1:]:
        if t - uniq[-1] > 1e-5:
            uniq.append(t)

    cutout_list = [c for c in (cutouts or []) if len(c) >= 3]
    raw_solid: list[tuple[float, float]] = []
    for a, b in zip(uniq, uniq[1:]):
        tm = 0.5 * (a + b)
        mp = (ox + tm * dx, oy + tm * dy)
        if _point_in_poly_2d(mp, outline) and not any(_point_in_poly_2d(mp, c) for c in cutout_list):
            raw_solid.append((a, b))

    solid_ivs = _merge_intervals(raw_solid)
    if not solid_ivs:
        return None

    for a, b in solid_ivs:
        if a - 1e-4 <= 0.0 <= b + 1e-4:
            return b - a

    # If `center` falls inside an internal dual-finger cutout gap, return the outer finger span
    if _point_in_poly_2d(center, outline):
        return solid_ivs[-1][1] - solid_ivs[0][0]
    return None


def _polygon_area_centroid(poly: list[tuple[float, float]]) -> tuple[float, float]:
    """Compute exact shoelace area centroid (falls back to vertex average if degenerate)."""
    n = len(poly)
    if n == 0:
        return (0.0, 0.0)
    a2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x0, y0 = poly[i]
        x1, y1 = poly[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        a2 += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(a2) > 1e-9:
        return (cx / (3.0 * a2), cy / (3.0 * a2))
    return (sum(v[0] for v in poly) / n, sum(v[1] for v in poly) / n)


def _chord_span_through_point(
    origin: tuple[float, float],
    direction: tuple[float, float],
    poly: list[tuple[float, float]],
) -> Optional[tuple[float, float]]:
    """
    Intersect infinite line `origin + t * direction` with polygon boundary edges and
    return the contiguous solid chord interval `(t_min, t_max)` containing `origin`.
    """
    dx, dy = direction
    ox, oy = origin
    hits: list[float] = []
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        ex, ey = x2 - x1, y2 - y1
        denom = dx * ey - dy * ex
        if abs(denom) < 1e-10:
            continue
        rx, ry = x1 - ox, y1 - oy
        t = (rx * ey - ry * ex) / denom
        u = (rx * dy - ry * dx) / denom
        if -1e-6 <= u <= 1.0 + 1e-6:
            hits.append(t)
    if len(hits) < 2:
        return None

    hits.sort()
    uniq = [hits[0]]
    for t in hits[1:]:
        if t - uniq[-1] > 1e-5:
            uniq.append(t)
    if len(uniq) < 2:
        return None

    inside_ivs: list[tuple[float, float]] = []
    for a, b in zip(uniq, uniq[1:]):
        tm = 0.5 * (a + b)
        if _point_in_poly_2d((ox + tm * dx, oy + tm * dy), poly):
            inside_ivs.append((a, b))
    merged = _merge_intervals(inside_ivs)
    if not merged:
        return (uniq[0], uniq[-1])

    for a, b in merged:
        if a - 1e-4 <= 0.0 <= b + 1e-4:
            return (a, b)
    return min(merged, key=lambda iv: min(abs(iv[0]), abs(iv[1])))


def _dedup_poly_verts(poly: list[tuple[float, float]], tol: float = 1e-4) -> list[tuple[float, float]]:
    out = []
    for p in poly:
        if not out or math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) > tol:
            out.append((float(p[0]), float(p[1])))
    if len(out) > 1 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= tol:
        out.pop()
    return out


def _line_clipped_in_poly(
    p1: tuple[float, float],
    p2: tuple[float, float],
    poly: list[tuple[float, float]],
) -> tuple[float, Optional[tuple[float, float]]]:
    """
    Clip finite segment [p1, p2] against polygon `poly`.
    Cleanly handles axis lines whose BOTH endpoints extend beyond the bend shape.
    Returns (inside_length, inside_midpoint).
    """
    dx, dy = p2[0] - p1[0], p2[1] - p1[1]
    seg_len = math.hypot(dx, dy)
    if seg_len < 1e-6:
        return (0.0, None)

    ts = [0.0, 1.0]
    n = len(poly)
    for i in range(n):
        e1, e2 = poly[i], poly[(i + 1) % n]
        ex, ey = e2[0] - e1[0], e2[1] - e1[1]
        denom = dx * ey - dy * ex
        if abs(denom) < 1e-12:
            continue
        t = ((e1[0] - p1[0]) * ey - (e1[1] - p1[1]) * ex) / denom
        u = ((e1[0] - p1[0]) * dy - (e1[1] - p1[1]) * dx) / denom
        if -1e-6 <= t <= 1.0 + 1e-6 and -1e-6 <= u <= 1.0 + 1e-6:
            ts.append(max(0.0, min(1.0, t)))

    ts.sort()
    uniq_t = [ts[0]]
    for t in ts[1:]:
        if t - uniq_t[-1] > 1e-5:
            uniq_t.append(t)

    total_len = 0.0
    weighted_x = 0.0
    weighted_y = 0.0
    for a, b in zip(uniq_t, uniq_t[1:]):
        tm = 0.5 * (a + b)
        mx = p1[0] + tm * dx
        my = p1[1] + tm * dy
        if _point_in_poly_2d((mx, my), poly):
            sub_len = (b - a) * seg_len
            total_len += sub_len
            weighted_x += mx * sub_len
            weighted_y += my * sub_len

    if total_len > 1e-4:
        return (total_len, (weighted_x / total_len, weighted_y / total_len))
    return (0.0, None)


def _compute_polygon_bend_geometry(
    raw_poly: list[tuple[float, float]],
    axis_lines: list[GraphicLine],
    board_outline: list[tuple[float, float]],
    board_cutouts: Optional[list[list[tuple[float, float]]]] = None,
) -> Optional[dict]:
    """
    Compute exact bend axis, center, midline arc width W, and bend lines A/B for
    solid-filled rectangles, rotated rectangles, and trapezoids.
    """
    poly = _dedup_poly_verts(raw_poly)
    n = len(poly)
    if n < 3:
        return None

    centroid = _polygon_area_centroid(poly)

    # Tier 1: Match explicit axis line spanning >= 50% of polygon chord along its direction
    matched_axis_line = None
    matched_inside_len = 0.0
    matched_inside_mid = None
    for ln in axis_lines:
        if _line_is_poly_edge(ln, [poly]):
            continue
        in_len, in_mid = _line_clipped_in_poly((ln.start_x, ln.start_y), (ln.end_x, ln.end_y), poly)
        if in_len <= matched_inside_len:
            continue
        u_ln = _normalize_axis_vector(ln.end_x - ln.start_x, ln.end_y - ln.start_y)
        ch_ln = _chord_span_through_point(centroid, u_ln, poly)
        poly_chord = (ch_ln[1] - ch_ln[0]) if ch_ln else 0.0
        if poly_chord > 1e-4 and in_len < 0.5 * poly_chord:
            continue
        matched_inside_len = in_len
        matched_axis_line = ln
        matched_inside_mid = in_mid

    ref_point = centroid
    if matched_axis_line is not None:
        axis = _normalize_axis_vector(
            matched_axis_line.end_x - matched_axis_line.start_x,
            matched_axis_line.end_y - matched_axis_line.start_y,
        )
        if matched_inside_mid is not None:
            ref_point = matched_inside_mid
    else:
        u_cand1 = None
        u_cand2 = None

        if n == 4:
            e = [
                (poly[(i + 1) % 4][0] - poly[i][0], poly[(i + 1) % 4][1] - poly[i][1])
                for i in range(4)
            ]
            el = [math.hypot(dx, dy) for dx, dy in e]
            sin_tol = math.sin(math.radians(3.0))

            def _is_par(i, j):
                if el[i] < 1e-6 or el[j] < 1e-6:
                    return False
                return abs(e[i][0] * e[j][1] - e[i][1] * e[j][0]) / (el[i] * el[j]) < sin_tol

            par02 = _is_par(0, 2)
            par13 = _is_par(1, 3)

            if par02 and not par13:
                u_cand1 = _normalize_axis_vector(e[0][0], e[0][1])
                u_cand2 = _normalize_axis_vector(-u_cand1[1], u_cand1[0])
            elif par13 and not par02:
                u_cand1 = _normalize_axis_vector(e[1][0], e[1][1])
                u_cand2 = _normalize_axis_vector(-u_cand1[1], u_cand1[0])

        if u_cand1 is None or u_cand2 is None:
            best_len = -1.0
            u1 = (1.0, 0.0)
            for i in range(n):
                a, b = poly[i], poly[(i + 1) % n]
                el_i = math.hypot(b[0] - a[0], b[1] - a[1])
                if el_i > best_len:
                    best_len = el_i
                    if el_i > 1e-9:
                        u1 = ((b[0] - a[0]) / el_i, (b[1] - a[1]) / el_i)
            u_cand1 = _normalize_axis_vector(u1[0], u1[1])
            u_cand2 = _normalize_axis_vector(-u_cand1[1], u_cand1[0])

        ch1 = _chord_span_through_point(centroid, u_cand1, poly)
        ch2 = _chord_span_through_point(centroid, u_cand2, poly)
        span1 = (ch1[1] - ch1[0]) if ch1 else (
            max(v[0] * u_cand1[0] + v[1] * u_cand1[1] for v in poly)
            - min(v[0] * u_cand1[0] + v[1] * u_cand1[1] for v in poly)
        )
        span2 = (ch2[1] - ch2[0]) if ch2 else (
            max(v[0] * u_cand2[0] + v[1] * u_cand2[1] for v in poly)
            - min(v[0] * u_cand2[0] + v[1] * u_cand2[1] for v in poly)
        )

        # Tier 2: Compare polygon span against local board cross-section chord along each axis.
        bspan1 = _board_span_along_axis(centroid, u_cand1, board_outline, cutouts=board_cutouts)
        bspan2 = _board_span_along_axis(centroid, u_cand2, board_outline, cutouts=board_cutouts)
        fits1 = (bspan1 is not None and bspan1 > 1e-4 and span1 >= 0.85 * bspan1)
        fits2 = (bspan2 is not None and bspan2 > 1e-4 and span2 >= 0.85 * bspan2)
        if fits1 and not fits2:
            axis = u_cand1
        elif fits2 and not fits1:
            axis = u_cand2
        elif bspan1 is not None and bspan2 is not None and bspan1 > 1e-4 and bspan2 > 1e-4:
            r1 = min(1.0, span1 / bspan1)
            r2 = min(1.0, span2 / bspan2)
            if abs(r1 - r2) > 0.1:
                axis = u_cand1 if r1 > r2 else u_cand2
            else:
                axis = u_cand1 if span1 >= span2 else u_cand2
        else:
            axis = u_cand1 if span1 >= span2 else u_cand2

    perp = (-axis[1], axis[0])

    a_proj = [v[0] * axis[0] + v[1] * axis[1] for v in poly]
    a_min, a_max = min(a_proj), max(a_proj)
    if (a_max - a_min) < 1e-4:
        return None

    a_mid = (a_min + a_max) * 0.5
    if matched_axis_line is None:
        c_perp_ref = centroid[0] * perp[0] + centroid[1] * perp[1]
        midline_ref = (a_mid * axis[0] + c_perp_ref * perp[0], a_mid * axis[1] + c_perp_ref * perp[1])
    else:
        midline_ref = ref_point

    chord_p = _chord_span_through_point(midline_ref, perp, poly)
    if chord_p is not None and (chord_p[1] - chord_p[0]) > 1e-4:
        c_perp = midline_ref[0] * perp[0] + midline_ref[1] * perp[1]
        p_min = c_perp + chord_p[0]
        p_max = c_perp + chord_p[1]
    else:
        p_proj = [v[0] * perp[0] + v[1] * perp[1] for v in poly]
        p_min, p_max = min(p_proj), max(p_proj)

    zone_width = p_max - p_min
    if zone_width < 1e-4:
        return None

    p_mid = (p_min + p_max) * 0.5
    center = (a_mid * axis[0] + p_mid * perp[0], a_mid * axis[1] + p_mid * perp[1])

    return {
        "axis": axis,
        "center": center,
        "zone_width": zone_width,
        "line_a_start": (a_min * axis[0] + p_min * perp[0], a_min * axis[1] + p_min * perp[1]),
        "line_a_end": (a_max * axis[0] + p_min * perp[0], a_max * axis[1] + p_min * perp[1]),
        "line_b_start": (a_min * axis[0] + p_max * perp[0], a_min * axis[1] + p_max * perp[1]),
        "line_b_end": (a_max * axis[0] + p_max * perp[0], a_max * axis[1] + p_max * perp[1]),
    }


def detect_fold_markers(pcb: KiCadPCB, layer: str = FOLD_MARKER_LAYER) -> list[FoldMarker]:
    """
    Detect all bend zones on `Flex.Fold` (solid-filled rectangles, rotated rectangles,
    or trapezoids + optional overhanging bend centerline `gr_line`).

    Default angle is 90° until overridden by plugin-saved parameters in `viewer2-config.json`.
    """
    raw_layer_polys = pcb.get_layer_polygons(layer) if hasattr(pcb, "get_layer_polygons") else []
    valid_layer_polys = [lp for lp in raw_layer_polys if len(lp.vertices) >= 3]
    filled_layer_polys = [lp for lp in valid_layer_polys if getattr(lp, "filled", False)]
    if filled_layer_polys:
        filled_centers = [_polygon_area_centroid(lp.vertices) for lp in filled_layer_polys]
        selected_layer_polys = list(filled_layer_polys)
        for lp in valid_layer_polys:
            if getattr(lp, "filled", False):
                continue
            c = _polygon_area_centroid(lp.vertices)
            if not any(math.hypot(c[0] - fc[0], c[1] - fc[1]) < 0.25 for fc in filled_centers):
                selected_layer_polys.append(lp)
    else:
        selected_layer_polys = valid_layer_polys

    all_lines = pcb.get_graphic_lines(layer=layer)
    axis_lines = [l for l in all_lines if not _line_is_poly_edge(l, [lp.vertices for lp in valid_layer_polys])]
    board_outline = pcb.get_board_outline()
    board_cutouts: list[list[tuple[float, float]]] = []
    if hasattr(pcb, "get_polygon_cutouts"):
        board_cutouts.extend(pcb.get_polygon_cutouts() or [])
    if hasattr(pcb, "get_circle_cutouts"):
        for circ in (pcb.get_circle_cutouts() or []):
            n_seg = 24
            board_cutouts.append([
                (circ.center_x + circ.radius * math.cos(2.0 * math.pi * k / n_seg),
                 circ.center_y + circ.radius * math.sin(2.0 * math.pi * k / n_seg))
                for k in range(n_seg)
            ])

    markers: list[FoldMarker] = []
    default_angle = 90.0
    default_rad = math.radians(default_angle)

    for lpoly in selected_layer_polys:
        geom_info = _compute_polygon_bend_geometry(
            lpoly.vertices, axis_lines, board_outline, board_cutouts=board_cutouts
        )
        if not geom_info:
            continue
        w = geom_info["zone_width"]
        markers.append(FoldMarker(
            line_a_start=geom_info["line_a_start"],
            line_a_end=geom_info["line_a_end"],
            line_b_start=geom_info["line_b_start"],
            line_b_end=geom_info["line_b_end"],
            angle_degrees=default_angle,
            zone_width=w,
            radius=w / default_rad,
            axis=geom_info["axis"],
            center=geom_info["center"],
            label="",
            uuid=getattr(lpoly, "uuid", "") or "",
        ))

    return sort_markers_by_position(markers)


def sort_markers_by_position(markers: list[FoldMarker], axis: str = "auto") -> list[FoldMarker]:
    """Sort fold markers consistently along dominant spatial progression."""
    if not markers:
        return markers
    if axis == "auto":
        xs = [m.center[0] for m in markers]
        ys = [m.center[1] for m in markers]
        axis = "x" if (max(xs) - min(xs)) >= (max(ys) - min(ys)) else "y"
    if axis == "x":
        return sorted(markers, key=lambda m: (m.center[0], m.center[1]))
    return sorted(markers, key=lambda m: (m.center[1], m.center[0]))
