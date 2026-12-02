"""
Geometry extraction from KiCad PCB.

Extracts and organizes board geometry into structures suitable for
3D rendering, CAD measurement, and STEP export.
"""

from dataclasses import dataclass, field
import math
from typing import Optional

try:
    from .kicad_parser import KiCadPCB, TraceSegment, Footprint, Pad, CircleCutout, DrillHole, Via
    from .planar_subdivision import (
        point_in_polygon,
        get_interior_test_point,
        _segments_intersect_2d,
        subtract_polygons_from_outline,
    )
except ImportError:
    from kicad_parser import KiCadPCB, TraceSegment, Footprint, Pad, CircleCutout, DrillHole, Via
    from planar_subdivision import (
        point_in_polygon,
        get_interior_test_point,
        _segments_intersect_2d,
        subtract_polygons_from_outline,
    )


@dataclass
class BoundingBox:
    """Axis-aligned bounding box."""
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    @property
    def width(self) -> float:
        return self.max_x - self.min_x

    @property
    def height(self) -> float:
        return self.max_y - self.min_y

    @property
    def center(self) -> tuple[float, float]:
        return (
            (self.min_x + self.max_x) * 0.5,
            (self.min_y + self.max_y) * 0.5,
        )


@dataclass
class OutlineSegment:
    """A segment of an outline that can be either a line or an arc."""
    type: str  # "line" or "arc"
    start: tuple[float, float]
    end: tuple[float, float]
    center: tuple[float, float] = None
    radius: float = 0.0
    mid: tuple[float, float] = None


@dataclass
class Polygon:
    """A 2D polygon defined by vertices, optionally with arc segment info."""
    vertices: list[tuple[float, float]]
    segments: list[OutlineSegment] = field(default_factory=list)

    def __len__(self):
        return len(self.vertices)

    def __getitem__(self, index):
        return self.vertices[index]

    def __iter__(self):
        return iter(self.vertices)

    @property
    def bounding_box(self) -> BoundingBox:
        if not self.vertices:
            return BoundingBox(0.0, 0.0, 0.0, 0.0)
        xs = [v[0] for v in self.vertices]
        ys = [v[1] for v in self.vertices]
        return BoundingBox(min(xs), min(ys), max(xs), max(ys))

    @property
    def centroid(self) -> tuple[float, float]:
        if not self.vertices:
            return (0.0, 0.0)
        x = sum(v[0] for v in self.vertices) / len(self.vertices)
        y = sum(v[1] for v in self.vertices) / len(self.vertices)
        return (x, y)

    def edges(self) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        """Return list of edges as (start, end) point tuples."""
        if len(self.vertices) < 2:
            return []
        return [(self.vertices[i], self.vertices[(i + 1) % len(self.vertices)]) for i in range(len(self.vertices))]


@dataclass
class LineSegment:
    """A line segment with optional width."""
    start: tuple[float, float]
    end: tuple[float, float]
    width: float = 0.1
    layer: str = "F.Cu"

    @property
    def length(self) -> float:
        dx = self.end[0] - self.start[0]
        dy = self.end[1] - self.start[1]
        return math.sqrt(dx * dx + dy * dy)

    @property
    def angle(self) -> float:
        """Angle in radians."""
        dx = self.end[0] - self.start[0]
        dy = self.end[1] - self.start[1]
        return math.atan2(dy, dx)


@dataclass
class PadGeometry:
    """Geometry for a component copper pad."""
    center: tuple[float, float]
    shape: str
    size: tuple[float, float]
    angle: float = 0.0
    drill: float = 0.0
    layer: str = "F.Cu"
    pad_type: str = "smd"
    drill_size_y: float = 0.0
    drill_center: Optional[tuple[float, float]] = None
    layers: list[str] = field(default_factory=list)


@dataclass
class Model3DGeometry:
    """3D model reference for a component."""
    path: str
    offset: tuple[float, float, float] = (0.0, 0.0, 0.0)
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0)
    rotate: tuple[float, float, float] = (0.0, 0.0, 0.0)
    hide: bool = False


@dataclass
class ComponentGeometry:
    """Geometry for a component (footprint)."""
    reference: str
    value: str
    center: tuple[float, float]
    angle: float
    bounding_box: BoundingBox
    pads: list[PadGeometry]
    layer: str
    models: list[Model3DGeometry] = field(default_factory=list)
    dnp: bool = False
    unspecified: bool = False


@dataclass
class BoardGeometry:
    """Complete board geometry extracted from KiCad PCB."""
    outline: Polygon
    thickness: float
    traces: dict[str, list[LineSegment]] = field(default_factory=dict)
    components: list[ComponentGeometry] = field(default_factory=list)
    cutouts: list[Polygon] = field(default_factory=list)
    copper_zones: dict[str, list[Polygon]] = field(default_factory=dict)
    aux_axis_origin: tuple[float, float] = (0.0, 0.0)
    drill_holes: list[DrillHole] = field(default_factory=list)
    vias: list[Via] = field(default_factory=list)

    @property
    def bounding_box(self) -> BoundingBox:
        return self.outline.bounding_box

    @property
    def all_traces(self) -> list[LineSegment]:
        result = []
        for layer_traces in self.traces.values():
            result.extend(layer_traces)
        return result

    @property
    def all_pads(self) -> list[PadGeometry]:
        result = []
        for comp in self.components:
            result.extend(comp.pads)
        return result


def _classify_hole_vs_outline(
    hole_verts: list[tuple[float, float]],
    outline_verts: list[tuple[float, float]],
    outline_bbox: BoundingBox,
) -> str:
    """Classify a candidate cutout ring vs `outline_verts` as 'inside', 'straddle', or 'outside'."""
    if len(hole_verts) < 3 or len(outline_verts) < 3:
        return "outside"

    hx0 = min(p[0] for p in hole_verts)
    hx1 = max(p[0] for p in hole_verts)
    hy0 = min(p[1] for p in hole_verts)
    hy1 = max(p[1] for p in hole_verts)
    if (
        hx1 < outline_bbox.min_x - 1e-5
        or hx0 > outline_bbox.max_x + 1e-5
        or hy1 < outline_bbox.min_y - 1e-5
        or hy0 > outline_bbox.max_y + 1e-5
    ):
        return "outside"

    hn = len(hole_verts)
    on = len(outline_verts)
    edge_cross = False
    for i in range(hn):
        a1, a2 = hole_verts[i], hole_verts[(i + 1) % hn]
        s_min_x, s_max_x = min(a1[0], a2[0]) - 1e-6, max(a1[0], a2[0]) + 1e-6
        s_min_y, s_max_y = min(a1[1], a2[1]) - 1e-6, max(a1[1], a2[1]) + 1e-6
        for j in range(on):
            b1, b2 = outline_verts[j], outline_verts[(j + 1) % on]
            if max(b1[0], b2[0]) < s_min_x or min(b1[0], b2[0]) > s_max_x:
                continue
            if max(b1[1], b2[1]) < s_min_y or min(b1[1], b2[1]) > s_max_y:
                continue
            if _segments_intersect_2d(a1, a2, b1, b2, eps=1e-6):
                edge_cross = True
                break
        if edge_cross:
            break

    if edge_cross:
        tp = get_interior_test_point(hole_verts)
        any_in = point_in_polygon(tp, outline_verts) or any(point_in_polygon(v, outline_verts) for v in hole_verts)
        if not any_in:
            for j in range(on):
                if point_in_polygon(outline_verts[j], hole_verts):
                    any_in = True
                    break
        return "straddle" if any_in else "outside"

    tp = get_interior_test_point(hole_verts)
    return "inside" if point_in_polygon(tp, outline_verts) else "outside"


def extract_geometry(pcb: KiCadPCB) -> BoardGeometry:
    """Extract all geometry from a KiCad PCB."""
    board_info = pcb.get_board_info()
    outline_points, outline_segs = pcb.get_board_outline_with_arcs()

    segments = [
        OutlineSegment(
            type=seg["type"],
            start=seg["start"],
            end=seg["end"],
            center=seg.get("center"),
            radius=seg.get("radius", 0.0),
            mid=seg.get("mid"),
        )
        for seg in outline_segs
    ]
    outline = Polygon(outline_points, segments) if outline_points else Polygon([], [])

    traces: dict[str, list[LineSegment]] = {}
    for trace in pcb.get_traces():
        traces.setdefault(trace.layer, []).append(LineSegment(
            start=(trace.start_x, trace.start_y),
            end=(trace.end_x, trace.end_y),
            width=trace.width,
            layer=trace.layer,
        ))

    components: list[ComponentGeometry] = []
    for fp in pcb.get_footprints():
        angle_rad = math.radians(-fp.at_angle)
        cos_a = math.cos(angle_rad)
        sin_a = math.sin(angle_rad)

        pads: list[PadGeometry] = []
        for p in fp.pads:
            # Skip non-copper aperture/paste/mask-only pads
            if not any(l.endswith(".Cu") for l in p.layers):
                continue

            drill_px = p.at_x * cos_a - p.at_y * sin_a + fp.at_x
            drill_py = p.at_x * sin_a + p.at_y * cos_a + fp.at_y

            # In KiCad, `(drill ... (offset dx dy))` shifts the copper pad shape relative to drill
            odx, ody = p.drill_offset
            if odx != 0.0 or ody != 0.0:
                pad_rad = math.radians(-p.at_angle)
                pc, ps = math.cos(pad_rad), math.sin(pad_rad)
                px = drill_px + odx * pc - ody * ps
                py = drill_py + odx * ps + ody * pc
            else:
                px, py = drill_px, drill_py

            pad_layer = fp.layer
            if p.layers:
                if "B.Cu" in p.layers and "F.Cu" not in p.layers and "*.Cu" not in p.layers and "F&B.Cu" not in p.layers:
                    pad_layer = "B.Cu"
                elif "F.Cu" in p.layers or "*.Cu" in p.layers or "F&B.Cu" in p.layers:
                    pad_layer = "F.Cu"
                else:
                    cu_layers = [l for l in p.layers if l.endswith(".Cu")]
                    if cu_layers:
                        pad_layer = cu_layers[0]

            pads.append(PadGeometry(
                center=(px, py),
                shape=p.shape,
                size=(p.size_x, p.size_y),
                angle=-p.at_angle,
                drill=p.drill,
                layer=pad_layer,
                pad_type=p.pad_type,
                drill_size_y=p.drill_size_y,
                drill_center=(drill_px, drill_py),
                layers=list(p.layers),
            ))

        if pads:
            min_xs, max_xs, min_ys, max_ys = [], [], [], []
            for p in pads:
                hw = p.size[0] * 0.5
                hh = p.size[1] * 0.5
                pr = math.radians(p.angle)
                cp_abs, sp_abs = abs(math.cos(pr)), abs(math.sin(pr))
                ext_x = hw * cp_abs + hh * sp_abs
                ext_y = hw * sp_abs + hh * cp_abs
                min_xs.append(p.center[0] - ext_x)
                max_xs.append(p.center[0] + ext_x)
                min_ys.append(p.center[1] - ext_y)
                max_ys.append(p.center[1] + ext_y)
            bbox = BoundingBox(min(min_xs), min(min_ys), max(max_xs), max(max_ys))
        else:
            bbox = BoundingBox(fp.at_x - 1.0, fp.at_y - 1.0, fp.at_x + 1.0, fp.at_y + 1.0)

        models = [
            Model3DGeometry(
                path=m.path,
                offset=m.offset,
                scale=m.scale,
                rotate=m.rotate,
                hide=m.hide,
            )
            for m in fp.models
        ]

        components.append(ComponentGeometry(
            reference=fp.reference,
            value=fp.value,
            center=(fp.at_x, fp.at_y),
            angle=fp.at_angle,
            bounding_box=bbox,
            pads=pads,
            layer=fp.layer,
            models=models,
            dnp=fp.dnp,
            unspecified=fp.unspecified,
        ))

    raw_cutout_polys: list[Polygon] = []
    for circle in pcb.get_circle_cutouts():
        raw_cutout_polys.append(circle_to_polygon(circle.center_x, circle.center_y, circle.radius))

    for poly_verts in pcb.get_polygon_cutouts():
        raw_cutout_polys.append(Polygon(poly_verts))

    drill_holes = pcb.get_drill_holes()
    vias = pcb.get_vias() if hasattr(pcb, "get_vias") else []
    via_hole_count = 0
    for hole in drill_holes:
        if getattr(hole, "is_via", False):
            via_hole_count += 1
            if via_hole_count > 600:
                continue
        dy = getattr(hole, "diameter_y", 0.0) or 0.0
        n_seg = 12 if getattr(hole, "is_via", False) else 24
        if dy > 0.0 and abs(dy - hole.diameter) > 1e-4:
            hole_poly = stadium_to_polygon(
                hole.center_x,
                hole.center_y,
                hole.diameter,
                dy,
                getattr(hole, "angle", 0.0) or 0.0,
                segments=n_seg,
            )
        else:
            hole_poly = circle_to_polygon(
                hole.center_x,
                hole.center_y,
                hole.diameter * 0.5,
                segments=n_seg,
            )
        raw_cutout_polys.append(hole_poly)

    cutouts: list[Polygon] = []
    if outline.vertices and len(outline.vertices) >= 3:
        outline_bbox = outline.bounding_box
        straddling_rings: list[list[tuple[float, float]]] = []
        for cpoly in raw_cutout_polys:
            cls_tag = _classify_hole_vs_outline(cpoly.vertices, outline.vertices, outline_bbox)
            if cls_tag == "inside":
                cutouts.append(cpoly)
            elif cls_tag == "straddle":
                straddling_rings.append(cpoly.vertices)
        if straddling_rings:
            notched_outer, extra_holes = subtract_polygons_from_outline(outline.vertices, straddling_rings)
            if len(notched_outer) >= 3:
                outline = Polygon(notched_outer)
                for eh in extra_holes:
                    cutouts.append(Polygon(eh))
    else:
        cutouts = raw_cutout_polys

    copper_zones: dict[str, list[Polygon]] = {}
    if hasattr(pcb, "get_copper_zones"):
        for cz in pcb.get_copper_zones():
            for poly_pts in cz.polygons:
                if len(poly_pts) >= 3:
                    copper_zones.setdefault(cz.layer, []).append(Polygon(poly_pts))

    return BoardGeometry(
        outline=outline,
        thickness=board_info.thickness,
        traces=traces,
        components=components,
        cutouts=cutouts,
        copper_zones=copper_zones,
        aux_axis_origin=board_info.aux_axis_origin,
        drill_holes=drill_holes,
        vias=vias,
    )


def subdivide_polygon(polygon: Polygon, max_edge_length: float) -> Polygon:
    """Subdivide polygon edges that exceed `max_edge_length` symmetrically."""
    if not polygon.vertices or max_edge_length <= 0:
        return polygon

    new_vertices = []
    for i in range(len(polygon.vertices)):
        v1 = polygon.vertices[i]
        v2 = polygon.vertices[(i + 1) % len(polygon.vertices)]
        new_vertices.append(v1)

        dx = v2[0] - v1[0]
        dy = v2[1] - v1[1]
        length = math.sqrt(dx * dx + dy * dy)

        if length > max_edge_length:
            num_segments = math.ceil(length / max_edge_length)
            if v1 <= v2:
                p0, p1 = v1, v2
                d_x, d_y = p1[0] - p0[0], p1[1] - p0[1]
                for j in range(1, num_segments):
                    t = j / num_segments
                    new_vertices.append((p0[0] + t * d_x, p0[1] + t * d_y))
            else:
                p0, p1 = v2, v1
                d_x, d_y = p1[0] - p0[0], p1[1] - p0[1]
                for j in range(num_segments - 1, 0, -1):
                    t = j / num_segments
                    new_vertices.append((p0[0] + t * d_x, p0[1] + t * d_y))

    return Polygon(new_vertices)


def line_segment_to_ribbon(segment: LineSegment) -> Polygon:
    """Convert a line segment with width to a 4-vertex ribbon polygon."""
    dx = segment.end[0] - segment.start[0]
    dy = segment.end[1] - segment.start[1]
    length = math.sqrt(dx * dx + dy * dy)

    if length < 1e-10:
        hw = segment.width * 0.5
        cx, cy = segment.start
        return Polygon([
            (cx - hw, cy - hw),
            (cx + hw, cy - hw),
            (cx + hw, cy + hw),
            (cx - hw, cy + hw),
        ])

    px = -dy / length
    py = dx / length
    hw = segment.width * 0.5

    return Polygon([
        (segment.start[0] + px * hw, segment.start[1] + py * hw),
        (segment.end[0] + px * hw, segment.end[1] + py * hw),
        (segment.end[0] - px * hw, segment.end[1] - py * hw),
        (segment.start[0] - px * hw, segment.start[1] - py * hw),
    ])


def pad_to_polygon(pad: PadGeometry) -> Polygon:
    """Convert a pad geometry to a polygon approximation."""
    cx, cy = pad.center
    hw, hh = pad.size[0] * 0.5, pad.size[1] * 0.5
    angle_rad = math.radians(pad.angle)
    cos_a = math.cos(angle_rad)
    sin_a = math.sin(angle_rad)

    def rotate(x, y):
        return (cx + x * cos_a - y * sin_a, cy + x * sin_a + y * cos_a)

    if pad.shape == "circle":
        n = 24
        r = max(hw, hh)
        return Polygon([
            rotate(r * math.cos(2.0 * math.pi * i / n), r * math.sin(2.0 * math.pi * i / n))
            for i in range(n)
        ])

    if pad.shape == "oval":
        return stadium_to_polygon(cx, cy, pad.size[0], pad.size[1], pad.angle, segments=24)

    return Polygon([
        rotate(-hw, -hh),
        rotate(hw, -hh),
        rotate(hw, hh),
        rotate(-hw, hh),
    ])


def component_to_box(comp: ComponentGeometry) -> Polygon:
    """Get the bounding box polygon for a component."""
    bbox = comp.bounding_box
    return Polygon([
        (bbox.min_x, bbox.min_y),
        (bbox.max_x, bbox.min_y),
        (bbox.max_x, bbox.max_y),
        (bbox.min_x, bbox.max_y),
    ])


def stadium_to_polygon(
    center_x: float,
    center_y: float,
    size_x: float,
    size_y: float,
    angle_deg: float = 0.0,
    segments: int = 24,
) -> Polygon:
    """Create a true stadium/obround (rectangle + semicircular endcaps) polygon."""
    hw, hh = size_x * 0.5, size_y * 0.5
    if abs(hw - hh) <= 1e-6:
        return circle_to_polygon(center_x, center_y, max(hw, hh), segments=segments)
    ang = math.radians(angle_deg)
    ca, sa = math.cos(ang), math.sin(ang)

    def _rot(lx: float, ly: float) -> tuple[float, float]:
        return (center_x + lx * ca - ly * sa, center_y + lx * sa + ly * ca)

    half_n = max(6, segments // 2)
    verts: list[tuple[float, float]] = []
    if hw > hh:
        r = hh
        off = hw - r
        for i in range(half_n + 1):
            th = -math.pi * 0.5 + math.pi * i / half_n
            verts.append(_rot(off + r * math.cos(th), r * math.sin(th)))
        for i in range(half_n + 1):
            th = math.pi * 0.5 + math.pi * i / half_n
            verts.append(_rot(-off + r * math.cos(th), r * math.sin(th)))
    else:
        r = hw
        off = hh - r
        for i in range(half_n + 1):
            th = math.pi * i / half_n
            verts.append(_rot(r * math.cos(th), off + r * math.sin(th)))
        for i in range(half_n + 1):
            th = math.pi + math.pi * i / half_n
            verts.append(_rot(r * math.cos(th), -off + r * math.sin(th)))
    return Polygon(verts)


def circle_to_polygon(center_x: float, center_y: float, radius: float, segments: int = 24) -> Polygon:
    """Convert a circle to a polygon approximation."""
    return Polygon([
        (
            center_x + radius * math.cos(2.0 * math.pi * i / segments),
            center_y + radius * math.sin(2.0 * math.pi * i / segments),
        )
        for i in range(segments)
    ])
