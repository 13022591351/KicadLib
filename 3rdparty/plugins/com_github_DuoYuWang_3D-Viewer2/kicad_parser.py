"""
KiCad .kicad_pcb file parser.

Parses S-expression format used by KiCad into a tree structure
that can be queried for board data.
"""

from dataclasses import dataclass, field
import math
from pathlib import Path
import re
from typing import Iterator, Union


@dataclass
class SExpr:
    """
    Represents an S-expression node.

    Can be either:
    - A list node with a name and children: (name child1 child2 ...)
    - An atom (string, number, or symbol)
    """
    name: str
    children: list = field(default_factory=list)

    def __getitem__(self, key: Union[int, str]) -> Union["SExpr", str, None]:
        """
        Access children by index or find child by name.

        expr[0] -> first child
        expr['layer'] -> first child named 'layer'
        """
        if isinstance(key, int):
            if 0 <= key < len(self.children):
                return self.children[key]
            return None
        for child in self.children:
            if isinstance(child, SExpr) and child.name == key:
                return child
        return None

    def find_all(self, name: str) -> Iterator["SExpr"]:
        """Find all direct children with the given name."""
        for child in self.children:
            if isinstance(child, SExpr) and child.name == name:
                yield child

    def get_value(self, index: int = 0) -> Union[str, float, None]:
        """Get atom value at index (after the name)."""
        if 0 <= index < len(self.children):
            val = self.children[index]
            if isinstance(val, str):
                return val
            if isinstance(val, SExpr):
                return val.name
        return None

    def get_float(self, index: int = 0) -> float:
        """Get float value at index."""
        val = self.get_value(index)
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                pass
        return 0.0

    def get_string(self, index: int = 0) -> str:
        """Get string value at index."""
        val = self.get_value(index)
        return str(val) if val is not None else ""

    def __repr__(self):
        if not self.children:
            return f"SExpr({self.name!r})"
        return f"SExpr({self.name!r}, {self.children!r})"


class SExprTokenizer:
    """Tokenize S-expression input."""

    TOKEN_PATTERN = re.compile(
        r"""
        (?P<LPAREN>\()|
        (?P<RPAREN>\))|
        (?P<STRING>"(?:[^"\\]|\\.)*")|
        (?P<ATOM>[^\s()"]+)
        """,
        re.VERBOSE | re.DOTALL,
    )

    def __init__(self, text: str):
        self.text = text[1:] if text.startswith("\ufeff") else text
        self.pos = 0
        self.tokens = list(self._tokenize())
        self.token_pos = 0

    def _tokenize(self) -> Iterator[tuple[str, str]]:
        """Generate tokens from input text."""
        for match in self.TOKEN_PATTERN.finditer(self.text):
            kind = match.lastgroup
            value = match.group()
            if kind == "STRING":
                value = (
                    value[1:-1]
                    .replace("\\\\", "\x00")
                    .replace('\\"', '"')
                    .replace("\\n", "\n")
                    .replace("\\r", "\r")
                    .replace("\\t", "\t")
                    .replace("\x00", "\\")
                )
            yield (kind, value)

    def peek(self) -> tuple[str, str] | None:
        """Look at next token without consuming."""
        if self.token_pos < len(self.tokens):
            return self.tokens[self.token_pos]
        return None

    def next(self) -> tuple[str, str] | None:
        """Consume and return next token."""
        token = self.peek()
        if token:
            self.token_pos += 1
        return token

    def expect(self, kind: str) -> str:
        """Consume token of expected kind, raise if not found."""
        token = self.next()
        if token is None:
            raise ValueError(f"Unexpected end of input, expected {kind}")
        if token[0] != kind:
            raise ValueError(f"Expected {kind}, got {token[0]}: {token[1]}")
        return token[1]


def parse_sexpr(tokenizer: SExprTokenizer) -> SExpr:
    """Parse an S-expression from tokenizer."""
    tokenizer.expect("LPAREN")

    token = tokenizer.next()
    if token is None:
        raise ValueError("Unexpected end of input in S-expression")

    if token[0] == "LPAREN":
        tokenizer.token_pos -= 1
        name = ""
    else:
        name = token[1]

    children = []
    while True:
        token = tokenizer.peek()
        if token is None:
            raise ValueError("Unexpected end of input, missing closing paren")
        if token[0] == "RPAREN":
            tokenizer.next()
            break
        if token[0] == "LPAREN":
            children.append(parse_sexpr(tokenizer))
        else:
            tokenizer.next()
            children.append(token[1])

    return SExpr(name, children)


def parse_kicad_pcb(text: str) -> SExpr:
    """Parse a .kicad_pcb file content into S-expression tree."""
    tokenizer = SExprTokenizer(text)
    return parse_sexpr(tokenizer)


def load_kicad_pcb(filepath: Union[str, Path]) -> SExpr:
    """Load and parse a .kicad_pcb file."""
    filepath = Path(filepath)
    if not filepath.exists():
        raise FileNotFoundError(f"File not found: {filepath}")

    text = filepath.read_text(encoding="utf-8-sig")
    return parse_kicad_pcb(text)


@dataclass
class BoardInfo:
    """Basic board information extracted from kicad_pcb."""
    thickness: float = 1.6  # mm
    layers: list = field(default_factory=list)
    layer_aliases: dict = field(default_factory=dict)  # canonical (e.g. "User.3") -> alias (e.g. "Flex.Fold")
    title: str = ""
    date: str = ""
    aux_axis_origin: tuple[float, float] = (0.0, 0.0)
    grid_origin: tuple[float, float] = (0.0, 0.0)


@dataclass
class LayerPolygon:
    """A closed polygon from a user/graphic layer."""
    vertices: list  # list of (x, y) tuples
    layer: str
    uuid: str = ""
    filled: bool = False


@dataclass
class CopperZone:
    """A filled copper pour polygon parsed from `(zone ... (filled_polygon ...))`."""
    layer: str
    net: int
    polygons: list[list[tuple[float, float]]]
    name: str = ""
    uuid: str = ""
    net_name: str = ""


@dataclass
class GraphicLine:
    """A graphic line element."""
    start_x: float
    start_y: float
    end_x: float
    end_y: float
    layer: str
    width: float = 0.1
    stroke_type: str = "solid"


@dataclass
class CircleCutout:
    """A circular cutout/hole on Edge.Cuts layer."""
    center_x: float
    center_y: float
    radius: float


@dataclass
class TraceSegment:
    """A copper trace segment."""
    start_x: float
    start_y: float
    end_x: float
    end_y: float
    width: float
    layer: str
    net: int = 0
    net_name: str = ""


@dataclass
class Via:
    """A PCB copper via."""
    position: tuple[float, float]
    size: float
    drill: float
    layers: list[str] = field(default_factory=list)
    net: int = 0
    net_name: str = ""
    via_type: str = "through"
    uuid: str = ""


@dataclass
class Pad:
    """A component pad."""
    number: str
    pad_type: str  # thru_hole, smd, np_thru_hole
    shape: str  # circle, rect, oval, roundrect, custom
    at_x: float
    at_y: float
    at_angle: float = 0.0
    size_x: float = 0.0
    size_y: float = 0.0
    drill: float = 0.0
    layers: list = field(default_factory=list)
    drill_size_y: float = 0.0
    drill_offset: tuple[float, float] = (0.0, 0.0)


@dataclass
class Model3D:
    """A 3D model reference for a component."""
    path: str
    offset: tuple[float, float, float] = (0.0, 0.0, 0.0)
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0)
    rotate: tuple[float, float, float] = (0.0, 0.0, 0.0)
    hide: bool = False


@dataclass
class DrillHole:
    """A drill hole (through-hole pad, via, or mounting hole; circular or oval/slotted)."""
    center_x: float
    center_y: float
    diameter: float
    plated: bool = True
    diameter_y: float = 0.0
    angle: float = 0.0
    is_via: bool = False


@dataclass
class Footprint:
    """A component footprint."""
    library: str
    name: str
    at_x: float
    at_y: float
    at_angle: float = 0.0
    layer: str = "F.Cu"
    reference: str = ""
    value: str = ""
    pads: list = field(default_factory=list)
    models: list = field(default_factory=list)
    dnp: bool = False
    unspecified: bool = False
    exclude_from_pos: bool = False
    exclude_from_bom: bool = False


def _cluster_vertex_id(
    pt: tuple[float, float],
    buckets: dict[tuple[int, int], list[int]],
    coords: list[tuple[float, float]],
    tol: float,
) -> int:
    inv = 1.0 / max(tol, 1e-9)
    bx = int(math.floor(pt[0] * inv))
    by = int(math.floor(pt[1] * inv))
    tol2 = tol * tol
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for idx in buckets.get((bx + dx, by + dy), ()):
                vx, vy = coords[idx]
                if (vx - pt[0]) ** 2 + (vy - pt[1]) ** 2 <= tol2:
                    return idx
    idx = len(coords)
    coords.append((pt[0], pt[1]))
    buckets.setdefault((bx, by), []).append(idx)
    return idx


class KiCadPCB:
    """Parsed KiCad PCB with extracted data."""

    def __init__(self, root: SExpr, filepath: Union[str, Path, None] = None):
        self.root = root
        self.filepath = str(Path(filepath).resolve()) if filepath is not None else None
        self._board_info = None
        self._outline = None
        self._outline_segments = None
        self._polygon_cutouts = None
        self._circle_cutouts = None
        self._graphic_lines = None
        self._traces = None
        self._vias = None
        self._footprints = None
        self._stackup = None
        self._copper_zones = None
        self._layer_polygons_cache = {}
        self._net_table_built = False
        self._net_id_to_name: dict[int, str] = {}
        self._net_name_to_id: dict[str, int] = {}

    @classmethod
    def load(cls, filepath: Union[str, Path]) -> "KiCadPCB":
        """Load a .kicad_pcb file."""
        root = load_kicad_pcb(filepath)
        return cls(root, filepath=filepath)

    def _ensure_net_table(self) -> None:
        if self._net_table_built:
            return
        self._net_table_built = True
        for net_expr in self.root.find_all("net"):
            if len(net_expr.children) >= 2:
                try:
                    nid = int(float(net_expr.get_string(0)))
                except (ValueError, TypeError):
                    continue
                nname = net_expr.get_string(1)
                self._net_id_to_name[nid] = nname
                if nname and nname not in self._net_name_to_id:
                    self._net_name_to_id[nname] = nid
            elif len(net_expr.children) == 1:
                tok = net_expr.get_string(0)
                try:
                    nid = int(float(tok))
                    self._net_id_to_name.setdefault(nid, "")
                except (ValueError, TypeError):
                    if tok and tok not in self._net_name_to_id:
                        next_id = max(self._net_id_to_name.keys(), default=0) + 1
                        self._net_id_to_name[next_id] = tok
                        self._net_name_to_id[tok] = next_id

    def _resolve_net(self, net_expr: SExpr | None, net_name_expr: SExpr | None = None) -> tuple[int, str]:
        """Resolve KiCad 6-9 `(net 1)` / `(net 1 "VCC")` and KiCad 10 `(net "VCC")` cleanly."""
        self._ensure_net_table()
        explicit_name = net_name_expr.get_string(0) if net_name_expr else ""
        if net_expr is None:
            if explicit_name:
                nid = self._net_name_to_id.get(explicit_name, 0)
                if nid == 0:
                    nid = max(self._net_id_to_name.keys(), default=0) + 1
                    self._net_id_to_name[nid] = explicit_name
                    self._net_name_to_id[explicit_name] = nid
                return (nid, explicit_name)
            return (0, "")

        if len(net_expr.children) >= 2:
            raw_id = net_expr.get_string(0)
            nname = net_expr.get_string(1) or explicit_name
            try:
                nid = int(float(raw_id))
            except (ValueError, TypeError):
                nid = 0
            if nname:
                self._net_id_to_name.setdefault(nid, nname)
                self._net_name_to_id.setdefault(nname, nid)
            return (nid, nname)

        tok = net_expr.get_string(0)
        if not tok:
            return (0, explicit_name)
        try:
            nid = int(tok)
            return (nid, explicit_name or self._net_id_to_name.get(nid, ""))
        except ValueError:
            try:
                fval = float(tok)
                if math.isfinite(fval) and fval.is_integer():
                    nid = int(fval)
                    return (nid, explicit_name or self._net_id_to_name.get(nid, ""))
            except ValueError:
                pass
        # KiCad 10 string net name: `(net "VCC")`
        nname = tok
        if nname in self._net_name_to_id:
            return (self._net_name_to_id[nname], nname)
        nid = max(self._net_id_to_name.keys(), default=0) + 1
        self._net_id_to_name[nid] = nname
        self._net_name_to_id[nname] = nid
        return (nid, nname)

    def get_board_info(self) -> BoardInfo:
        """Extract basic board information."""
        if self._board_info is not None:
            return self._board_info

        info = BoardInfo()

        general = self.root["general"]
        if general:
            thickness = general["thickness"]
            if thickness:
                info.thickness = thickness.get_float(0)

        setup = self.root["setup"]
        if setup:
            aux = setup["aux_axis_origin"]
            if aux:
                info.aux_axis_origin = (aux.get_float(0), aux.get_float(1))
            grid = setup["grid_origin"]
            if grid:
                info.grid_origin = (grid.get_float(0), grid.get_float(1))

        layers_section = self.root["layers"]
        if layers_section:
            for child in layers_section.children:
                if isinstance(child, SExpr):
                    layer_name = child.get_string(0)
                    if layer_name:
                        info.layers.append(layer_name)
                        alias = child.get_string(2)
                        if alias:
                            info.layer_aliases[layer_name] = alias

        title_block = self.root["title_block"]
        if title_block:
            title = title_block["title"]
            if title:
                info.title = title.get_string(0)
            date = title_block["date"]
            if date:
                info.date = date.get_string(0)

        self._board_info = info
        return info

    def get_board_outline(self) -> list[tuple[float, float]]:
        """Extract board outline from Edge.Cuts layer (largest closed polygon)."""
        self._parse_edge_cuts_polygons()
        return self._outline

    def get_polygon_cutouts(self) -> list[list[tuple[float, float]]]:
        """Get polygon cutouts from Edge.Cuts layer."""
        self._parse_edge_cuts_polygons()
        return self._polygon_cutouts

    @staticmethod
    def _linearize_bezier(
        p0: tuple[float, float],
        p1: tuple[float, float],
        p2: tuple[float, float],
        p3: tuple[float, float],
        segments: int = 16,
    ) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        """Linearize a cubic Bezier curve defined by 4 control points into line segments."""
        n = max(2, int(segments))
        segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        prev = p0
        for i in range(1, n + 1):
            if i == n:
                pt = p3
            else:
                t = i / n
                u = 1.0 - t
                u2 = u * u
                t2 = t * t
                b0 = u2 * u
                b1 = 3.0 * u2 * t
                b2 = 3.0 * u * t2
                b3 = t2 * t
                pt = (
                    b0 * p0[0] + b1 * p1[0] + b2 * p2[0] + b3 * p3[0],
                    b0 * p0[1] + b1 * p1[1] + b2 * p2[1] + b3 * p3[1],
                )
            segs.append((prev, pt))
            prev = pt
        return segs

    @staticmethod
    def _rect_to_vertices(
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        radius: float = 0.0,
        segments_per_90deg: int = 8,
    ) -> list[tuple[float, float]]:
        """Convert a KiCad rectangle with optional corner `(radius R)` into a CCW vertex list."""
        min_x, max_x = (x1, x2) if x1 <= x2 else (x2, x1)
        min_y, max_y = (y1, y2) if y1 <= y2 else (y2, y1)
        w = max_x - min_x
        h = max_y - min_y
        if radius <= 1e-6 or w <= 1e-6 or h <= 1e-6:
            return [(min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)]

        r = min(float(radius), w * 0.5, h * 0.5)
        n_seg = max(2, int(segments_per_90deg))
        corners = (
            (max_x - r, min_y + r, -0.5 * math.pi, 0.0),
            (max_x - r, max_y - r, 0.0, 0.5 * math.pi),
            (min_x + r, max_y - r, 0.5 * math.pi, math.pi),
            (min_x + r, min_y + r, math.pi, 1.5 * math.pi),
        )
        verts: list[tuple[float, float]] = []
        for cx, cy, a0, a1 in corners:
            for k in range(n_seg + 1):
                ang = a0 + (a1 - a0) * (k / n_seg)
                pt = (cx + r * math.cos(ang), cy + r * math.sin(ang))
                if not verts or math.hypot(pt[0] - verts[-1][0], pt[1] - verts[-1][1]) > 1e-7:
                    verts.append(pt)
        if len(verts) > 1 and math.hypot(verts[0][0] - verts[-1][0], verts[0][1] - verts[-1][1]) <= 1e-7:
            verts.pop()
        return verts

    def _extract_pts_with_arcs(self, pts_expr: SExpr) -> list[tuple[float, float]]:
        """Extract ordered (x, y) vertices from `(pts ...)`, supporting `xy`, `arc`, and `bezier`."""
        if not pts_expr:
            return []
        verts: list[tuple[float, float]] = []
        for child in pts_expr.children:
            if not isinstance(child, SExpr):
                continue
            if child.name == "xy":
                pt = (child.get_float(0), child.get_float(1))
                if not verts or abs(pt[0] - verts[-1][0]) > 1e-9 or abs(pt[1] - verts[-1][1]) > 1e-9:
                    verts.append(pt)
            elif child.name == "arc":
                s, m, e = child["start"], child["mid"], child["end"]
                if s and e:
                    ps = (s.get_float(0), s.get_float(1))
                    pm = (m.get_float(0), m.get_float(1)) if m else None
                    pe = (e.get_float(0), e.get_float(1))
                    segs = self._linearize_arc(ps, pm, pe)
                    if not verts or abs(ps[0] - verts[-1][0]) > 1e-6 or abs(ps[1] - verts[-1][1]) > 1e-6:
                        verts.append(ps)
                    for _, p_end in segs:
                        verts.append(p_end)
            elif child.name == "bezier":
                bpts_expr = child["pts"] or child
                ctrl = [
                    (c.get_float(0), c.get_float(1))
                    for c in bpts_expr.children
                    if isinstance(c, SExpr) and c.name == "xy"
                ]
                if len(ctrl) == 4:
                    segs = self._linearize_bezier(ctrl[0], ctrl[1], ctrl[2], ctrl[3])
                    ps = ctrl[0]
                    if not verts or abs(ps[0] - verts[-1][0]) > 1e-6 or abs(ps[1] - verts[-1][1]) > 1e-6:
                        verts.append(ps)
                    for _, p_end in segs:
                        verts.append(p_end)
        if len(verts) > 1 and abs(verts[0][0] - verts[-1][0]) < 1e-9 and abs(verts[0][1] - verts[-1][1]) < 1e-9:
            verts.pop()
        return verts

    def _collect_edge_cuts_raw(self) -> tuple[list[dict], list[list[dict]], list[CircleCutout]]:
        """
        Unified Edge.Cuts collector across gr_line/gr_arc/gr_curve/gr_rect/gr_poly/gr_circle
        and footprint fp_line/fp_arc/fp_curve/fp_rect/fp_poly/fp_circle.
        """
        raw_segments: list[dict] = []
        direct_loops: list[list[dict]] = []
        circles: list[CircleCutout] = []

        def _make_arc_dict(start_pt, mid_pt, end_pt) -> dict:
            if mid_pt is None:
                return {"type": "line", "start": start_pt, "end": end_pt}
            ax, ay = start_pt
            bx, by = mid_pt
            cx, cy = end_pt
            chord_len_sq = max(
                (cx - ax) ** 2 + (cy - ay) ** 2,
                (bx - ax) ** 2 + (by - ay) ** 2,
                (cx - bx) ** 2 + (cy - by) ** 2,
            )
            d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
            if chord_len_sq <= 1e-14 or abs(d) <= 1e-7 * chord_len_sq:
                return {"type": "line", "start": start_pt, "end": end_pt}
            ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
            uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
            radius = math.sqrt((ax - ux) ** 2 + (ay - uy) ** 2)
            return {
                "type": "arc",
                "start": start_pt,
                "end": end_pt,
                "mid": mid_pt,
                "center": (ux, uy),
                "radius": radius,
            }

        def _poly_pts_to_loop(pts: list[tuple[float, float]]) -> list[dict]:
            n = len(pts)
            return [{"type": "line", "start": pts[i], "end": pts[(i + 1) % n]} for i in range(n)]

        def _pts_expr_to_seg_loop(pts_expr: SExpr | None, pt_fn=None) -> list[dict]:
            if not pts_expr:
                return []
            xf = pt_fn if pt_fn is not None else (lambda x, y: (x, y))
            loop: list[dict] = []
            first_pt: tuple[float, float] | None = None
            cur_pt: tuple[float, float] | None = None

            def _connect_to(pt: tuple[float, float]):
                nonlocal first_pt, cur_pt
                if first_pt is None:
                    first_pt = pt
                    cur_pt = pt
                    return
                if cur_pt is not None and math.hypot(pt[0] - cur_pt[0], pt[1] - cur_pt[1]) > 1e-7:
                    loop.append({"type": "line", "start": cur_pt, "end": pt})
                    cur_pt = pt

            for child in pts_expr.children:
                if not isinstance(child, SExpr):
                    continue
                if child.name == "xy":
                    _connect_to(xf(child.get_float(0), child.get_float(1)))
                elif child.name == "arc":
                    s, m, e = child["start"], child["mid"], child["end"]
                    if s and e:
                        ps = xf(s.get_float(0), s.get_float(1))
                        pm = xf(m.get_float(0), m.get_float(1)) if m else None
                        pe = xf(e.get_float(0), e.get_float(1))
                        _connect_to(ps)
                        loop.append(_make_arc_dict(ps, pm, pe))
                        cur_pt = pe
                elif child.name == "bezier":
                    bpts_expr = child["pts"] or child
                    ctrl = [
                        xf(c.get_float(0), c.get_float(1))
                        for c in bpts_expr.children
                        if isinstance(c, SExpr) and c.name == "xy"
                    ]
                    if len(ctrl) == 4:
                        _connect_to(ctrl[0])
                        for p1, p2 in self._linearize_bezier(ctrl[0], ctrl[1], ctrl[2], ctrl[3]):
                            loop.append({"type": "line", "start": p1, "end": p2})
                        cur_pt = ctrl[3]

            if first_pt is not None and cur_pt is not None and math.hypot(first_pt[0] - cur_pt[0], first_pt[1] - cur_pt[1]) > 1e-7:
                loop.append({"type": "line", "start": cur_pt, "end": first_pt})
            return loop

        def _rect_to_seg_loop(
            x1: float, y1: float, x2: float, y2: float, radius: float = 0.0, pt_fn=None
        ) -> list[dict]:
            xf = pt_fn if pt_fn is not None else (lambda x, y: (x, y))
            min_x, max_x = (x1, x2) if x1 <= x2 else (x2, x1)
            min_y, max_y = (y1, y2) if y1 <= y2 else (y2, y1)
            w, h = max_x - min_x, max_y - min_y
            if radius <= 1e-6 or w <= 1e-6 or h <= 1e-6:
                return _poly_pts_to_loop([xf(min_x, min_y), xf(max_x, min_y), xf(max_x, max_y), xf(min_x, max_y)])
            r = min(float(radius), w * 0.5, h * 0.5)
            corners = (
                (max_x - r, min_y + r, -0.5 * math.pi, 0.0),
                (max_x - r, max_y - r, 0.0, 0.5 * math.pi),
                (min_x + r, max_y - r, 0.5 * math.pi, math.pi),
                (min_x + r, min_y + r, math.pi, 1.5 * math.pi),
            )
            loop: list[dict] = []
            for cx, cy, a0, a1 in corners:
                am = 0.5 * (a0 + a1)
                ps = xf(cx + r * math.cos(a0), cy + r * math.sin(a0))
                pm = xf(cx + r * math.cos(am), cy + r * math.sin(am))
                pe = xf(cx + r * math.cos(a1), cy + r * math.sin(a1))
                if loop:
                    prev_e = loop[-1]["end"]
                    if math.hypot(ps[0] - prev_e[0], ps[1] - prev_e[1]) > 1e-6:
                        loop.append({"type": "line", "start": prev_e, "end": ps})
                loop.append(_make_arc_dict(ps, pm, pe))
            if loop:
                prev_e = loop[-1]["end"]
                first_s = loop[0]["start"]
                if math.hypot(first_s[0] - prev_e[0], first_s[1] - prev_e[1]) > 1e-6:
                    loop.append({"type": "line", "start": prev_e, "end": first_s})
            return loop

        for line in self.root.find_all("gr_line"):
            layer = line["layer"]
            if layer and layer.get_string(0) == "Edge.Cuts":
                start, end = line["start"], line["end"]
                if start and end:
                    raw_segments.append({
                        "type": "line",
                        "start": (start.get_float(0), start.get_float(1)),
                        "end": (end.get_float(0), end.get_float(1)),
                    })

        for arc in self.root.find_all("gr_arc"):
            layer = arc["layer"]
            if layer and layer.get_string(0) == "Edge.Cuts":
                start, mid, end = arc["start"], arc["mid"], arc["end"]
                if start and end:
                    raw_segments.append(_make_arc_dict(
                        (start.get_float(0), start.get_float(1)),
                        (mid.get_float(0), mid.get_float(1)) if mid else None,
                        (end.get_float(0), end.get_float(1)),
                    ))

        for curve in self.root.find_all("gr_curve"):
            layer = curve["layer"]
            if layer and layer.get_string(0) == "Edge.Cuts":
                pts_expr = curve["pts"]
                if pts_expr:
                    ctrl = [
                        (c.get_float(0), c.get_float(1))
                        for c in pts_expr.children
                        if isinstance(c, SExpr) and c.name == "xy"
                    ]
                    if len(ctrl) == 4:
                        for p1, p2 in self._linearize_bezier(ctrl[0], ctrl[1], ctrl[2], ctrl[3]):
                            raw_segments.append({"type": "line", "start": p1, "end": p2})

        for rect in self.root.find_all("gr_rect"):
            layer = rect["layer"]
            if layer and layer.get_string(0) == "Edge.Cuts":
                start, end = rect["start"], rect["end"]
                if start and end:
                    x1, y1 = start.get_float(0), start.get_float(1)
                    x2, y2 = end.get_float(0), end.get_float(1)
                    r_expr = rect["radius"]
                    rad_v = r_expr.get_float(0) if r_expr else 0.0
                    direct_loops.append(_rect_to_seg_loop(x1, y1, x2, y2, radius=rad_v))

        for poly in self.root.find_all("gr_poly"):
            layer = poly["layer"]
            if layer and layer.get_string(0) == "Edge.Cuts":
                seg_loop = _pts_expr_to_seg_loop(poly["pts"])
                if len(seg_loop) >= 2:
                    direct_loops.append(seg_loop)

        for circle in self.root.find_all("gr_circle"):
            layer = circle["layer"]
            if layer and layer.get_string(0) == "Edge.Cuts":
                center, end = circle["center"], circle["end"]
                if center and end:
                    cx, cy = center.get_float(0), center.get_float(1)
                    ex, ey = end.get_float(0), end.get_float(1)
                    r = math.hypot(ex - cx, ey - cy)
                    if r > 0.01:
                        circles.append(CircleCutout(center_x=cx, center_y=cy, radius=r))

        for fp in self.root.find_all("footprint"):
            at_expr = fp["at"]
            fx = at_expr.get_float(0) if at_expr else 0.0
            fy = at_expr.get_float(1) if at_expr else 0.0
            fangle = at_expr.get_float(2) if at_expr else 0.0
            rad = math.radians(-fangle)
            ca, sa = math.cos(rad), math.sin(rad)

            def _fp_pt(lx: float, ly: float, _fx=fx, _fy=fy, _ca=ca, _sa=sa):
                return (_fx + lx * _ca - ly * _sa, _fy + lx * _sa + ly * _ca)

            for fline in fp.find_all("fp_line"):
                layer = fline["layer"]
                if layer and layer.get_string(0) == "Edge.Cuts":
                    s, e = fline["start"], fline["end"]
                    if s and e:
                        raw_segments.append({
                            "type": "line",
                            "start": _fp_pt(s.get_float(0), s.get_float(1)),
                            "end": _fp_pt(e.get_float(0), e.get_float(1)),
                        })

            for farc in fp.find_all("fp_arc"):
                layer = farc["layer"]
                if layer and layer.get_string(0) == "Edge.Cuts":
                    s, m, e = farc["start"], farc["mid"], farc["end"]
                    if s and e:
                        raw_segments.append(_make_arc_dict(
                            _fp_pt(s.get_float(0), s.get_float(1)),
                            _fp_pt(m.get_float(0), m.get_float(1)) if m else None,
                            _fp_pt(e.get_float(0), e.get_float(1)),
                        ))

            for fcurve in fp.find_all("fp_curve"):
                layer = fcurve["layer"]
                if layer and layer.get_string(0) == "Edge.Cuts":
                    pts_expr = fcurve["pts"]
                    if pts_expr:
                        ctrl = [
                            _fp_pt(c.get_float(0), c.get_float(1))
                            for c in pts_expr.children
                            if isinstance(c, SExpr) and c.name == "xy"
                        ]
                        if len(ctrl) == 4:
                            for p1, p2 in self._linearize_bezier(ctrl[0], ctrl[1], ctrl[2], ctrl[3]):
                                raw_segments.append({"type": "line", "start": p1, "end": p2})

            for frect in fp.find_all("fp_rect"):
                layer = frect["layer"]
                if layer and layer.get_string(0) == "Edge.Cuts":
                    s, e = frect["start"], frect["end"]
                    if s and e:
                        x1, y1 = s.get_float(0), s.get_float(1)
                        x2, y2 = e.get_float(0), e.get_float(1)
                        r_expr = frect["radius"]
                        rad_v = r_expr.get_float(0) if r_expr else 0.0
                        direct_loops.append(_rect_to_seg_loop(x1, y1, x2, y2, radius=rad_v, pt_fn=_fp_pt))

            for fpoly in fp.find_all("fp_poly"):
                layer = fpoly["layer"]
                if layer and layer.get_string(0) == "Edge.Cuts":
                    seg_loop = _pts_expr_to_seg_loop(fpoly["pts"], pt_fn=_fp_pt)
                    if len(seg_loop) >= 2:
                        direct_loops.append(seg_loop)

            for fcircle in fp.find_all("fp_circle"):
                layer = fcircle["layer"]
                if layer and layer.get_string(0) == "Edge.Cuts":
                    center, end = fcircle["center"], fcircle["end"]
                    if center and end:
                        lcx, lcy = center.get_float(0), center.get_float(1)
                        lex, ley = end.get_float(0), end.get_float(1)
                        r = math.hypot(lex - lcx, ley - lcy)
                        if r > 0.01:
                            cx, cy = _fp_pt(lcx, lcy)
                            circles.append(CircleCutout(center_x=cx, center_y=cy, radius=r))

        return raw_segments, direct_loops, circles

    def _seg_loop_to_vertices(self, seg_loop: list[dict], segments_per_90deg: int = 8) -> list[tuple[float, float]]:
        vertices: list[tuple[float, float]] = []
        for seg in seg_loop:
            vertices.append(seg["start"])
            if seg["type"] == "arc" and seg.get("mid"):
                arc_verts = self._arc_to_vertices(seg, segments_per_90deg=segments_per_90deg)
                vertices.extend(arc_verts[1:-1])
        return vertices

    def get_board_outline_with_arcs(self) -> tuple[list[tuple[float, float]], list[dict]]:
        """Extract board outline with arc information preserved."""
        self._parse_edge_cuts_polygons()
        return list(self._outline or []), list(self._outline_segments or [])

    def _order_segments_with_arcs(self, segments: list, tolerance: float = 0.01) -> list[list[dict]]:
        """
        Order segments (including arcs) into continuous closed polygons.
        Iteratively prunes degree-1 open endpoints (preserving 2-segment closed loops)
        and extracts closed sub-cycles cleanly so dangling lines never wipe out Edge.Cuts.
        """
        if not segments:
            return []

        tol2 = tolerance * tolerance

        def dist2(p1, p2):
            dx = p1[0] - p2[0]
            dy = p1[1] - p2[1]
            return dx * dx + dy * dy

        buckets: dict[tuple[int, int], list[int]] = {}
        coords: list[tuple[float, float]] = []
        all_polygons: list[list[dict]] = []
        active: list[tuple[int, int, dict]] = []

        for raw in segments:
            s = dict(raw)
            u = _cluster_vertex_id(s["start"], buckets, coords, tolerance)
            v = _cluster_vertex_id(s["end"], buckets, coords, tolerance)
            if u == v:
                if s.get("type") == "arc" and s.get("mid") and dist2(s["start"], s["mid"]) > tol2:
                    all_polygons.append([s])
                continue
            active.append((u, v, s))

        # Iteratively prune degree-1 open endpoints (2-segment closed loops have deg == 2 -> preserved)
        changed = True
        while changed and active:
            changed = False
            deg: dict[int, int] = {}
            for u, v, _ in active:
                deg[u] = deg.get(u, 0) + 1
                deg[v] = deg.get(v, 0) + 1
            kept = [item for item in active if deg.get(item[0], 0) >= 2 and deg.get(item[1], 0) >= 2]
            if len(kept) != len(active):
                active = kept
                changed = True

        remaining = [item[2] for item in active]

        def _reverse_seg(seg: dict) -> dict:
            rev = dict(seg)
            rev["start"], rev["end"] = rev["end"], rev["start"]
            return rev

        def _accept_cycle(cyc: list[dict]) -> bool:
            has_arc = any(s.get("type") == "arc" for s in cyc)
            return len(cyc) >= 3 or (len(cyc) >= 2 and has_arc)

        while remaining:
            ordered = [remaining.pop(0)]
            max_iterations = len(segments) * 3 + 4
            iterations = 0

            while iterations < max_iterations:
                iterations += 1
                # Check if tail closes against any vertex along `ordered` (including intermediate sub-cycles)
                tail = ordered[-1]["end"]
                closed_at = -1
                for k in range(len(ordered) - 1):
                    if dist2(ordered[k]["start"], tail) <= tol2:
                        cyc_len = len(ordered) - k
                        if cyc_len >= 2:
                            closed_at = k
                            break
                if closed_at >= 0:
                    cyc = ordered[closed_at:]
                    prefix = ordered[:closed_at]
                    if _accept_cycle(cyc):
                        all_polygons.append(cyc)
                    if prefix:
                        remaining.extend(prefix)
                    ordered = []
                    break

                if not remaining:
                    break

                current_start = ordered[0]["start"]
                current_end = ordered[-1]["end"]
                best_i = -1
                best_mode = None
                best_d2 = tol2
                for i, seg in enumerate(remaining):
                    for mode, d2 in (
                        ("end_fwd", dist2(seg["start"], current_end)),
                        ("end_rev", dist2(seg["end"], current_end)),
                        ("start_fwd", dist2(seg["end"], current_start)),
                        ("start_rev", dist2(seg["start"], current_start)),
                    ):
                        if d2 <= best_d2:
                            best_d2 = d2
                            best_i = i
                            best_mode = mode

                if best_i < 0:
                    break

                seg = remaining.pop(best_i)
                if best_mode == "end_fwd":
                    ordered.append(seg)
                elif best_mode == "end_rev":
                    ordered.append(_reverse_seg(seg))
                elif best_mode == "start_fwd":
                    ordered.insert(0, seg)
                elif best_mode == "start_rev":
                    ordered.insert(0, _reverse_seg(seg))

            if ordered and len(ordered) >= 2 and dist2(ordered[0]["start"], ordered[-1]["end"]) <= tol2:
                if _accept_cycle(ordered):
                    all_polygons.append(ordered)

        return all_polygons

    def _arc_to_vertices(self, arc_seg: dict, segments_per_90deg: int = 8) -> list[tuple[float, float]]:
        """Convert an arc segment to linearized vertices."""
        start = arc_seg["start"]
        mid = arc_seg.get("mid")
        end = arc_seg["end"]
        if not mid:
            return [start, end]
        arc_segments = self._linearize_arc(start, mid, end, segments_per_90deg)
        vertices = [start]
        for seg in arc_segments:
            vertices.append(seg[1])
        return vertices

    def _linearize_arc(
        self,
        start: tuple[float, float],
        mid: tuple[float, float],
        end: tuple[float, float],
        segments_per_90deg: int = 8,
    ) -> list[tuple[tuple[float, float], tuple[float, float]]]:
        """Linearize a 3-point arc into line segments with scale-invariant collinearity guard."""
        if mid is None:
            return [(start, end)]

        ax, ay = start
        bx, by = mid
        cx, cy = end

        chord_len_sq = max(
            (cx - ax) ** 2 + (cy - ay) ** 2,
            (bx - ax) ** 2 + (by - ay) ** 2,
            (cx - bx) ** 2 + (cy - by) ** 2,
        )
        d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
        if chord_len_sq <= 1e-14 or abs(d) <= 1e-7 * chord_len_sq:
            return [(start, end)]

        ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
        uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
        radius = math.sqrt((ax - ux) ** 2 + (ay - uy) ** 2)

        def normalize_angle(a: float) -> float:
            return a % (2.0 * math.pi)

        angle_start = normalize_angle(math.atan2(ay - uy, ax - ux))
        angle_mid = normalize_angle(math.atan2(by - uy, bx - ux))
        angle_end = normalize_angle(math.atan2(cy - uy, cx - ux))

        def angle_between(a1: float, a2: float) -> float:
            return (a2 - a1) % (2.0 * math.pi)

        ccw_to_mid = angle_between(angle_start, angle_mid)
        ccw_to_end = angle_between(angle_start, angle_end)

        if ccw_to_mid < ccw_to_end + 1e-9:
            total_angle = ccw_to_end
            direction = 1
        else:
            total_angle = 2.0 * math.pi - ccw_to_end
            direction = -1

        num_segments = max(2, int(round(total_angle / (math.pi / 2.0) * segments_per_90deg)))
        segments = []
        prev_point = start

        for i in range(1, num_segments + 1):
            if i == num_segments:
                point = end
            else:
                t = i / num_segments
                angle = angle_start + direction * total_angle * t
                point = (ux + radius * math.cos(angle), uy + radius * math.sin(angle))
            segments.append((prev_point, point))
            prev_point = point

        return segments

    def _order_segments(self, segments: list, tolerance: float = 0.005) -> list[list[tuple[float, float]]]:
        """Order line segments into strictly closed continuous polygons (pruning open spurs)."""
        if not segments:
            return []
        seg_dicts = [{"type": "line", "start": s[0], "end": s[1]} for s in segments]
        loops = self._order_segments_with_arcs(seg_dicts, tolerance=tolerance)
        result: list[list[tuple[float, float]]] = []
        for loop in loops:
            verts = [seg["start"] for seg in loop]
            if len(verts) >= 3:
                result.append(verts)
        return result

    def _parse_edge_cuts_polygons(self):
        """Parse board outline, polygon cutouts, and circular cutouts uniformly from Edge.Cuts."""
        if self._outline is not None:
            return

        raw_segments, direct_loops, circles = self._collect_edge_cuts_raw()
        ordered_loops = self._order_segments_with_arcs(raw_segments) + direct_loops

        def _poly_area(vertices):
            n = len(vertices)
            if n < 3:
                return 0.0
            area = 0.0
            for i in range(n):
                j = (i + 1) % n
                area += vertices[i][0] * vertices[j][1]
                area -= vertices[j][0] * vertices[i][1]
            return abs(area) / 2.0

        loop_entries: list[tuple[float, list[tuple[float, float]], list[dict]]] = []
        for seg_loop in ordered_loops:
            verts = self._seg_loop_to_vertices(seg_loop, segments_per_90deg=8)
            if len(verts) >= 3:
                loop_entries.append((_poly_area(verts), verts, seg_loop))

        loop_entries.sort(key=lambda e: e[0], reverse=True)

        best_poly_area = loop_entries[0][0] if loop_entries else 0.0
        best_circle_idx = -1
        best_circle_area = 0.0
        for ci, circ in enumerate(circles):
            ca = math.pi * circ.radius * circ.radius
            if ca > best_circle_area:
                best_circle_area = ca
                best_circle_idx = ci

        if best_circle_idx >= 0 and best_circle_area > best_poly_area:
            outer_c = circles[best_circle_idx]
            n_seg = 48
            verts = [
                (outer_c.center_x + outer_c.radius * math.cos(2.0 * math.pi * i / n_seg),
                 outer_c.center_y + outer_c.radius * math.sin(2.0 * math.pi * i / n_seg))
                for i in range(n_seg)
            ]
            self._outline = verts
            self._outline_segments = [
                {"type": "line", "start": verts[i], "end": verts[(i + 1) % n_seg]}
                for i in range(n_seg)
            ]
            self._polygon_cutouts = [e[1] for e in loop_entries]
            self._circle_cutouts = [c for idx, c in enumerate(circles) if idx != best_circle_idx]
        elif loop_entries:
            self._outline = loop_entries[0][1]
            self._outline_segments = loop_entries[0][2]
            self._polygon_cutouts = [e[1] for e in loop_entries[1:]]
            self._circle_cutouts = list(circles)
        else:
            self._outline = []
            self._outline_segments = []
            self._polygon_cutouts = []
            self._circle_cutouts = []

    def get_circle_cutouts(self) -> list[CircleCutout]:
        """Get circular cutouts from Edge.Cuts (excluding circle promoted to board outline)."""
        self._parse_edge_cuts_polygons()
        return self._circle_cutouts

    def get_graphic_lines(self, layer: str = None) -> list[GraphicLine]:
        """Get graphic lines (`gr_line` and transformed `fp_line`), optionally filtered by layer."""
        if self._graphic_lines is None:
            self._graphic_lines = []

            def _parse_stroke(expr: SExpr) -> tuple[float, str]:
                stroke = expr["stroke"]
                width = 0.1
                stroke_type = "solid"
                if stroke:
                    width_expr = stroke["width"]
                    if width_expr:
                        width = width_expr.get_float(0)
                    type_expr = stroke["type"]
                    if type_expr:
                        stroke_type = type_expr.get_string(0)
                else:
                    width_expr = expr["width"]
                    if width_expr:
                        width = width_expr.get_float(0)
                return width, stroke_type

            for line in self.root.find_all("gr_line"):
                layer_expr = line["layer"]
                start = line["start"]
                end = line["end"]
                if not layer_expr or not start or not end:
                    continue
                width, stroke_type = _parse_stroke(line)
                self._graphic_lines.append(GraphicLine(
                    start_x=start.get_float(0),
                    start_y=start.get_float(1),
                    end_x=end.get_float(0),
                    end_y=end.get_float(1),
                    layer=layer_expr.get_string(0),
                    width=width,
                    stroke_type=stroke_type,
                ))

            for fp in self.root.find_all("footprint"):
                at_expr = fp["at"]
                fx = at_expr.get_float(0) if at_expr else 0.0
                fy = at_expr.get_float(1) if at_expr else 0.0
                fangle = at_expr.get_float(2) if at_expr else 0.0
                rad = math.radians(-fangle)
                ca, sa = math.cos(rad), math.sin(rad)

                for fline in fp.find_all("fp_line"):
                    layer_expr = fline["layer"]
                    s = fline["start"]
                    e = fline["end"]
                    if not layer_expr or not s or not e:
                        continue
                    sx, sy = s.get_float(0), s.get_float(1)
                    ex, ey = e.get_float(0), e.get_float(1)
                    width, stroke_type = _parse_stroke(fline)
                    self._graphic_lines.append(GraphicLine(
                        start_x=fx + sx * ca - sy * sa,
                        start_y=fy + sx * sa + sy * ca,
                        end_x=fx + ex * ca - ey * sa,
                        end_y=fy + ex * sa + ey * ca,
                        layer=layer_expr.get_string(0),
                        width=width,
                        stroke_type=stroke_type,
                    ))

        if layer is None:
            return self._graphic_lines

        target = self.resolve_layer_name(layer)
        return [l for l in self._graphic_lines if self.resolve_layer_name(l.layer) == target]

    def get_traces(self, layer: str = None) -> list[TraceSegment]:
        """Get copper trace segments (including linearized `(arc ...)` traces)."""
        if self._traces is None:
            self._traces = []

            for segment in self.root.find_all("segment"):
                layer_expr = segment["layer"]
                start = segment["start"]
                end = segment["end"]
                if not layer_expr or not start or not end:
                    continue
                width = segment["width"]
                net_id, net_name = self._resolve_net(segment["net"])
                self._traces.append(TraceSegment(
                    start_x=start.get_float(0),
                    start_y=start.get_float(1),
                    end_x=end.get_float(0),
                    end_y=end.get_float(1),
                    width=width.get_float(0) if width else 0.25,
                    layer=self.resolve_layer_name(layer_expr.get_string(0)),
                    net=net_id,
                    net_name=net_name,
                ))

            for arc in self.root.find_all("arc"):
                layer_expr = arc["layer"]
                start, mid, end = arc["start"], arc["mid"], arc["end"]
                if not layer_expr or not start or not end:
                    continue
                seg_layer = self.resolve_layer_name(layer_expr.get_string(0))
                w = arc["width"].get_float(0) if arc["width"] else 0.25
                net_id, net_name = self._resolve_net(arc["net"])
                arc_segs = self._linearize_arc(
                    (start.get_float(0), start.get_float(1)),
                    (mid.get_float(0), mid.get_float(1)) if mid else None,
                    (end.get_float(0), end.get_float(1)),
                    segments_per_90deg=6,
                )
                for p1, p2 in arc_segs:
                    self._traces.append(TraceSegment(
                        start_x=p1[0],
                        start_y=p1[1],
                        end_x=p2[0],
                        end_y=p2[1],
                        width=w,
                        layer=seg_layer,
                        net=net_id,
                        net_name=net_name,
                    ))

        if layer is None:
            return self._traces

        target = self.resolve_layer_name(layer)
        return [t for t in self._traces if self.resolve_layer_name(t.layer) == target]

    def get_vias(self) -> list[Via]:
        """Parse all top-level `(via ...)` elements on the board."""
        if self._vias is not None:
            return self._vias

        self._vias = []
        all_cu = [l for l in self.get_available_layers() if l.endswith(".Cu")] or ["F.Cu", "B.Cu"]

        for via_expr in self.root.find_all("via"):
            at_expr = via_expr["at"]
            if not at_expr:
                continue
            vx = at_expr.get_float(0)
            vy = at_expr.get_float(1)
            size_expr = via_expr["size"]
            drill_expr = via_expr["drill"]
            size = size_expr.get_float(0) if size_expr else 0.6
            drill = drill_expr.get_float(0) if drill_expr else 0.3

            via_type = "through"
            for ch in via_expr.children:
                if isinstance(ch, str) and ch.lower() in ("blind", "micro", "through"):
                    via_type = ch.lower()
                    break

            v_layers: list[str] = []
            layers_expr = via_expr["layers"]
            if layers_expr:
                for l in layers_expr.children:
                    if isinstance(l, str):
                        if l == "*.Cu":
                            v_layers.extend(all_cu)
                        elif l == "F&B.Cu":
                            for side in ("F.Cu", "B.Cu"):
                                if side in all_cu:
                                    v_layers.append(side)
                        else:
                            v_layers.append(l)
            if not v_layers:
                v_layers = ["F.Cu", "B.Cu"]
            else:
                v_layers = list(dict.fromkeys(v_layers))

            net_id, net_name = self._resolve_net(via_expr["net"])
            uuid_expr = via_expr["uuid"] or via_expr["tstamp"]
            uid = uuid_expr.get_string(0) if uuid_expr else ""

            self._vias.append(Via(
                position=(vx, vy),
                size=size,
                drill=drill,
                layers=v_layers,
                net=net_id,
                net_name=net_name,
                via_type=via_type,
                uuid=uid,
            ))

        return self._vias

    def get_footprints(self) -> list[Footprint]:
        """Get all footprints (components) on the board."""
        if self._footprints is not None:
            return self._footprints

        self._footprints = []

        for fp in self.root.find_all("footprint"):
            lib_name = fp.get_string(0)
            parts = lib_name.split(":")
            library = parts[0] if len(parts) > 1 else ""
            name = parts[-1]

            at = fp["at"]
            at_x, at_y, at_angle = 0.0, 0.0, 0.0
            if at:
                at_x = at.get_float(0)
                at_y = at.get_float(1)
                at_angle = at.get_float(2)

            layer_expr = fp["layer"]
            layer = layer_expr.get_string(0) if layer_expr else "F.Cu"

            attr_expr = fp["attr"]
            attr_tokens = {str(c).lower() for c in attr_expr.children if isinstance(c, str)} if attr_expr else set()
            dnp_expr = fp["dnp"]
            fp_atoms = {str(c).lower() for c in fp.children if isinstance(c, str)}
            is_dnp = (
                ("dnp" in attr_tokens)
                or bool(dnp_expr and dnp_expr.get_string(0).lower() != "no")
                or ("dnp" in fp_atoms)
            )
            is_unspecified = not ("smd" in attr_tokens or "through_hole" in attr_tokens)
            exclude_from_pos = "exclude_from_pos_files" in attr_tokens
            exclude_from_bom = "exclude_from_bom" in attr_tokens

            reference = ""
            value = ""
            for prop in fp.find_all("property"):
                prop_name = prop.get_string(0)
                if prop_name == "Reference":
                    reference = prop.get_string(1)
                elif prop_name == "Value":
                    value = prop.get_string(1)

            if not reference or not value:
                for txt in fp.find_all("fp_text"):
                    kind = txt.get_string(0)
                    if kind == "reference" and not reference:
                        reference = txt.get_string(1)
                    elif kind == "value" and not value:
                        value = txt.get_string(1)

            models = []
            for model in fp.find_all("model"):
                m_path = model.get_string(0)
                m_offset = (0.0, 0.0, 0.0)
                m_scale = (1.0, 1.0, 1.0)
                m_rotate = (0.0, 0.0, 0.0)
                m_hide = False

                offset_expr = model["offset"]
                if offset_expr and offset_expr["xyz"]:
                    xyz = offset_expr["xyz"]
                    m_offset = (xyz.get_float(0), xyz.get_float(1), xyz.get_float(2))

                scale_expr = model["scale"]
                if scale_expr and scale_expr["xyz"]:
                    xyz = scale_expr["xyz"]
                    m_scale = (xyz.get_float(0), xyz.get_float(1), xyz.get_float(2))

                rotate_expr = model["rotate"]
                if rotate_expr and rotate_expr["xyz"]:
                    xyz = rotate_expr["xyz"]
                    m_rotate = (xyz.get_float(0), xyz.get_float(1), xyz.get_float(2))

                hide_expr = model["hide"]
                if (hide_expr and hide_expr.get_string(0).lower() != "no") or ("hide" in model.children):
                    m_hide = True

                models.append(Model3D(
                    path=m_path,
                    offset=m_offset,
                    scale=m_scale,
                    rotate=m_rotate,
                    hide=m_hide,
                ))

            pads = []
            for pad_expr in fp.find_all("pad"):
                pad_num = pad_expr.get_string(0)
                pad_type = pad_expr.get_string(1)
                pad_shape = pad_expr.get_string(2)

                pad_at = pad_expr["at"]
                pad_x, pad_y, pad_angle = 0.0, 0.0, 0.0
                if pad_at:
                    pad_x = pad_at.get_float(0)
                    pad_y = pad_at.get_float(1)
                    pad_angle = pad_at.get_float(2)

                pad_size = pad_expr["size"]
                size_x, size_y = 0.0, 0.0
                if pad_size:
                    size_x = pad_size.get_float(0)
                    size_y = pad_size.get_float(1)

                drill_expr = pad_expr["drill"]
                drill = 0.0
                drill_size_y = 0.0
                drill_offset = (0.0, 0.0)
                if drill_expr:
                    if drill_expr.get_string(0) == "oval":
                        drill = drill_expr.get_float(1)
                        drill_size_y = drill_expr.get_float(2)
                        if drill_size_y <= 0.0:
                            drill_size_y = drill
                    else:
                        drill = drill_expr.get_float(0)
                    off_expr = drill_expr["offset"]
                    if off_expr:
                        drill_offset = (off_expr.get_float(0), off_expr.get_float(1))

                pad_layers = []
                layers_expr = pad_expr["layers"]
                if layers_expr:
                    pad_layers = [l for l in layers_expr.children if isinstance(l, str)]

                pads.append(Pad(
                    number=pad_num,
                    pad_type=pad_type,
                    shape=pad_shape,
                    at_x=pad_x,
                    at_y=pad_y,
                    at_angle=pad_angle,
                    size_x=size_x,
                    size_y=size_y,
                    drill=drill,
                    layers=pad_layers,
                    drill_size_y=drill_size_y,
                    drill_offset=drill_offset,
                ))

            self._footprints.append(Footprint(
                library=library,
                name=name,
                at_x=at_x,
                at_y=at_y,
                at_angle=at_angle,
                layer=layer,
                reference=reference,
                value=value,
                pads=pads,
                models=models,
                dnp=is_dnp,
                unspecified=is_unspecified,
                exclude_from_pos=exclude_from_pos,
                exclude_from_bom=exclude_from_bom,
            ))

        return self._footprints

    def get_drill_holes(self) -> list[DrillHole]:
        """
        Get all drill holes from through-hole pads, mounting holes, and through-vias.

        Note: In KiCad `.kicad_pcb`, `(pad ... (at x y) (drill d (offset dx dy)))` places
        the drill hole at `(at x y)` in footprint coordinates, while `(offset dx dy)` shifts
        only the copper pad shape relative to the drill center.
        """
        holes: list[DrillHole] = []
        for fp in self.get_footprints():
            fp_angle_rad = math.radians(-fp.at_angle)
            cos_a = math.cos(fp_angle_rad)
            sin_a = math.sin(fp_angle_rad)

            for pad in fp.pads:
                if pad.drill > 0:
                    abs_x = fp.at_x + pad.at_x * cos_a - pad.at_y * sin_a
                    abs_y = fp.at_y + pad.at_x * sin_a + pad.at_y * cos_a
                    plated = pad.pad_type != "np_thru_hole"
                    holes.append(DrillHole(
                        center_x=abs_x,
                        center_y=abs_y,
                        diameter=pad.drill,
                        plated=plated,
                        diameter_y=pad.drill_size_y,
                        angle=-pad.at_angle,
                        is_via=False,
                    ))

        for via in self.get_vias():
            if via.drill > 0 and (via.via_type == "through" or ("F.Cu" in via.layers and "B.Cu" in via.layers)):
                holes.append(DrillHole(
                    center_x=via.position[0],
                    center_y=via.position[1],
                    diameter=via.drill,
                    plated=True,
                    diameter_y=0.0,
                    angle=0.0,
                    is_via=True,
                ))

        return holes

    def get_available_layers(self) -> list[str]:
        """Get list of all layer names defined in the PCB."""
        return self.get_board_info().layers

    def resolve_layer_name(self, name: str) -> str:
        """Resolve a user-edited layer alias (e.g. 'Flex.Fold') to its canonical KiCad layer name."""
        if not name:
            return ""
        info = self.get_board_info()
        for canonical, alias in info.layer_aliases.items():
            if alias == name:
                return canonical
        name_low = name.lower()
        for canonical, alias in info.layer_aliases.items():
            if alias.lower() == name_low:
                return canonical
        return name

    def get_stackup(self) -> list[dict]:
        """Parse physical stackup layers from `(setup (stackup ...))`."""
        if self._stackup is not None:
            return self._stackup

        self._stackup = []
        setup = self.root["setup"]
        if not setup:
            return self._stackup
        stackup = setup["stackup"]
        if not stackup:
            return self._stackup

        for layer_expr in stackup.find_all("layer"):
            lid = layer_expr.get_string(0)
            if not lid:
                continue
            type_expr = layer_expr["type"]
            ltype = type_expr.get_string(0) if type_expr else ""
            thickness = sum(t.get_float(0) for t in layer_expr.find_all("thickness"))
            mat_expr = layer_expr["material"]
            material = mat_expr.get_string(0) if mat_expr else ""
            self._stackup.append({
                "id": lid,
                "type": ltype,
                "thickness": thickness,
                "material": material,
            })

        return self._stackup

    def _expand_zone_layers(self, zone_expr: SExpr) -> list[str]:
        """Extract list of copper layer names from a `(zone ...)` node."""
        layers_list = []
        layers_expr = zone_expr["layers"]
        if layers_expr:
            layers_list = [c for c in layers_expr.children if isinstance(c, str)]
        else:
            layer_expr = zone_expr["layer"]
            if layer_expr:
                l = layer_expr.get_string(0)
                if l:
                    layers_list = [l]

        if any("*" in l or "&" in l for l in layers_list):
            all_cu = [l for l in self.get_available_layers() if l.endswith(".Cu")]
            expanded = []
            for l in layers_list:
                if l == "*.Cu":
                    expanded.extend(all_cu)
                elif l == "F&B.Cu":
                    for side in ("F.Cu", "B.Cu"):
                        if side in all_cu:
                            expanded.append(side)
                else:
                    expanded.append(l)
            layers_list = list(dict.fromkeys(expanded))
        return layers_list

    def get_copper_zones(self) -> list[CopperZone]:
        """Parse all filled copper pours (`(zone ... (filled_polygon ...))`)."""
        if self._copper_zones is not None:
            return self._copper_zones

        self._copper_zones = []
        for zone_expr in self.root.find_all("zone"):
            if zone_expr["keepout"]:
                continue
            net_id, net_name = self._resolve_net(zone_expr["net"], zone_expr["net_name"])
            name_expr = zone_expr["name"]
            name = name_expr.get_string(0) if name_expr else ""
            uuid_expr = zone_expr["uuid"] or zone_expr["tstamp"]
            uid = uuid_expr.get_string(0) if uuid_expr else ""

            by_layer: dict[str, list[list[tuple[float, float]]]] = {}
            for fp_expr in zone_expr.find_all("filled_polygon"):
                l_expr = fp_expr["layer"]
                layer_name = l_expr.get_string(0) if l_expr else ""
                if not layer_name:
                    z_layers = self._expand_zone_layers(zone_expr)
                    layer_name = z_layers[0] if z_layers else ""
                if not layer_name or not layer_name.endswith(".Cu"):
                    continue
                pts_expr = fp_expr["pts"]
                if not pts_expr:
                    continue
                verts = self._extract_pts_with_arcs(pts_expr)
                if len(verts) >= 3:
                    by_layer.setdefault(layer_name, []).append(verts)

            for layer_name, polys in by_layer.items():
                self._copper_zones.append(CopperZone(
                    layer=layer_name,
                    net=net_id,
                    polygons=polys,
                    name=name,
                    uuid=uid,
                    net_name=net_name,
                ))

        return self._copper_zones

    def get_layer_polygons(self, layer: str) -> list[LayerPolygon]:
        """Extract closed polygons from a specific layer (supports aliases and canonical names)."""
        target = self.resolve_layer_name(layer)
        if target in self._layer_polygons_cache:
            return self._layer_polygons_cache[target]

        polygons = []

        def _get_uuid(expr: SExpr) -> str:
            u = expr["uuid"] or expr["tstamp"]
            return u.get_string(0) if u else ""

        def _is_filled(expr: SExpr) -> bool:
            f = expr["fill"]
            if not f:
                return False
            val = (f.get_string(0) or "").lower()
            if val in ("solid", "yes", "true"):
                return True
            t = f["type"]
            if t and (t.get_string(0) or "").lower() in ("solid", "yes", "true"):
                return True
            return False

        def _matches_target(layer_expr: SExpr | None) -> bool:
            return bool(layer_expr and self.resolve_layer_name(layer_expr.get_string(0)) == target)

        for poly in self.root.find_all("gr_poly"):
            if not _matches_target(poly["layer"]):
                continue
            pts = poly["pts"]
            if pts:
                vertices = self._extract_pts_with_arcs(pts)
                if len(vertices) >= 3:
                    polygons.append(LayerPolygon(
                        vertices=vertices, layer=target, uuid=_get_uuid(poly), filled=_is_filled(poly)
                    ))

        for rect in self.root.find_all("gr_rect"):
            if not _matches_target(rect["layer"]):
                continue
            start = rect["start"]
            end = rect["end"]
            if start and end:
                x1, y1 = start.get_float(0), start.get_float(1)
                x2, y2 = end.get_float(0), end.get_float(1)
                r_expr = rect["radius"]
                rad_v = r_expr.get_float(0) if r_expr else 0.0
                vertices = self._rect_to_vertices(x1, y1, x2, y2, radius=rad_v, segments_per_90deg=8)
                polygons.append(LayerPolygon(
                    vertices=vertices, layer=target, uuid=_get_uuid(rect), filled=_is_filled(rect)
                ))

        for circle in self.root.find_all("gr_circle"):
            if not _matches_target(circle["layer"]):
                continue
            center = circle["center"]
            end = circle["end"]
            if center and end:
                cx = center.get_float(0)
                cy = center.get_float(1)
                ex = end.get_float(0)
                ey = end.get_float(1)
                radius = math.sqrt((ex - cx) ** 2 + (ey - cy) ** 2)
                if radius > 0:
                    num_segments = 48
                    vertices = [
                        (cx + radius * math.cos(2.0 * math.pi * i / num_segments),
                         cy + radius * math.sin(2.0 * math.pi * i / num_segments))
                        for i in range(num_segments)
                    ]
                    polygons.append(LayerPolygon(
                        vertices=vertices, layer=target, uuid=_get_uuid(circle), filled=_is_filled(circle)
                    ))

        segments = []
        for line in self.root.find_all("gr_line"):
            if not _matches_target(line["layer"]):
                continue
            start = line["start"]
            end = line["end"]
            if start and end:
                segments.append((
                    (start.get_float(0), start.get_float(1)),
                    (end.get_float(0), end.get_float(1)),
                ))

        for arc in self.root.find_all("gr_arc"):
            if not _matches_target(arc["layer"]):
                continue
            start = arc["start"]
            mid = arc["mid"]
            end = arc["end"]
            if start and end:
                segments.extend(self._linearize_arc(
                    (start.get_float(0), start.get_float(1)),
                    (mid.get_float(0), mid.get_float(1)) if mid else None,
                    (end.get_float(0), end.get_float(1)),
                ))

        for curve in self.root.find_all("gr_curve"):
            if not _matches_target(curve["layer"]):
                continue
            pts_expr = curve["pts"]
            if pts_expr:
                ctrl = [
                    (c.get_float(0), c.get_float(1))
                    for c in pts_expr.children
                    if isinstance(c, SExpr) and c.name == "xy"
                ]
                if len(ctrl) == 4:
                    segments.extend(self._linearize_bezier(ctrl[0], ctrl[1], ctrl[2], ctrl[3]))

        if segments:
            for vertices in self._order_segments(segments):
                if len(vertices) >= 3:
                    polygons.append(LayerPolygon(vertices=vertices, layer=target))

        for zone in self.root.find_all("zone"):
            if zone["keepout"]:
                continue
            z_layers = [self.resolve_layer_name(zl) for zl in self._expand_zone_layers(zone)]
            if target not in z_layers:
                continue

            z_uid = _get_uuid(zone)
            filled_nodes = [
                fp for fp in zone.find_all("filled_polygon")
                if (fp["layer"] is None or _matches_target(fp["layer"]))
            ]
            if filled_nodes:
                for f_idx, fnode in enumerate(filled_nodes):
                    pts = fnode["pts"]
                    if pts:
                        verts = self._extract_pts_with_arcs(pts)
                        if len(verts) >= 3:
                            uid_i = z_uid if len(filled_nodes) == 1 else (f"{z_uid}_{f_idx}" if z_uid else "")
                            polygons.append(LayerPolygon(vertices=verts, layer=target, uuid=uid_i, filled=True))
            else:
                poly_node = zone["polygon"]
                if poly_node and poly_node["pts"]:
                    verts = self._extract_pts_with_arcs(poly_node["pts"])
                    if len(verts) >= 3:
                        polygons.append(LayerPolygon(vertices=verts, layer=target, uuid=z_uid, filled=True))

        for fp_idx, fp in enumerate(self.root.find_all("footprint")):
            at_expr = fp["at"]
            fx = at_expr.get_float(0) if at_expr else 0.0
            fy = at_expr.get_float(1) if at_expr else 0.0
            fangle = at_expr.get_float(2) if at_expr else 0.0
            rad = math.radians(-fangle)
            ca, sa = math.cos(rad), math.sin(rad)
            fp_uid = _get_uuid(fp) or f"fp{fp_idx}"

            def _fp_pt(lx: float, ly: float, _fx=fx, _fy=fy, _ca=ca, _sa=sa):
                return (_fx + lx * _ca - ly * _sa, _fy + lx * _sa + ly * _ca)

            for s_idx, fpoly in enumerate(fp.find_all("fp_poly")):
                if not _matches_target(fpoly["layer"]):
                    continue
                pts = fpoly["pts"]
                if pts:
                    verts = [_fp_pt(px, py) for px, py in self._extract_pts_with_arcs(pts)]
                    if len(verts) >= 3:
                        uid = _get_uuid(fpoly) or f"{fp_uid}_poly{s_idx}"
                        polygons.append(LayerPolygon(vertices=verts, layer=target, uuid=uid, filled=_is_filled(fpoly)))

            for s_idx, frect in enumerate(fp.find_all("fp_rect")):
                if not _matches_target(frect["layer"]):
                    continue
                s, e = frect["start"], frect["end"]
                if s and e:
                    x1, y1 = s.get_float(0), s.get_float(1)
                    x2, y2 = e.get_float(0), e.get_float(1)
                    r_expr = frect["radius"]
                    rad_v = r_expr.get_float(0) if r_expr else 0.0
                    local_verts = self._rect_to_vertices(x1, y1, x2, y2, radius=rad_v, segments_per_90deg=8)
                    verts = [_fp_pt(px, py) for px, py in local_verts]
                    uid = _get_uuid(frect) or f"{fp_uid}_rect{s_idx}"
                    polygons.append(LayerPolygon(vertices=verts, layer=target, uuid=uid, filled=_is_filled(frect)))

            for s_idx, fcircle in enumerate(fp.find_all("fp_circle")):
                if not _matches_target(fcircle["layer"]):
                    continue
                center, end = fcircle["center"], fcircle["end"]
                if center and end:
                    lcx, lcy = center.get_float(0), center.get_float(1)
                    lex, ley = end.get_float(0), end.get_float(1)
                    r = math.hypot(lex - lcx, ley - lcy)
                    if r > 0:
                        cx, cy = _fp_pt(lcx, lcy)
                        num_segments = 48
                        verts = [
                            (cx + r * math.cos(2.0 * math.pi * i / num_segments),
                             cy + r * math.sin(2.0 * math.pi * i / num_segments))
                            for i in range(num_segments)
                        ]
                        uid = _get_uuid(fcircle) or f"{fp_uid}_circ{s_idx}"
                        polygons.append(LayerPolygon(vertices=verts, layer=target, uuid=uid, filled=_is_filled(fcircle)))

            fp_segs = []
            for fline in fp.find_all("fp_line"):
                if not _matches_target(fline["layer"]):
                    continue
                s, e = fline["start"], fline["end"]
                if s and e:
                    fp_segs.append((_fp_pt(s.get_float(0), s.get_float(1)), _fp_pt(e.get_float(0), e.get_float(1))))
            for farc in fp.find_all("fp_arc"):
                if not _matches_target(farc["layer"]):
                    continue
                s, m, e = farc["start"], farc["mid"], farc["end"]
                if s and e:
                    fp_segs.extend(self._linearize_arc(
                        _fp_pt(s.get_float(0), s.get_float(1)),
                        _fp_pt(m.get_float(0), m.get_float(1)) if m else None,
                        _fp_pt(e.get_float(0), e.get_float(1)),
                    ))
            for fcurve in fp.find_all("fp_curve"):
                if not _matches_target(fcurve["layer"]):
                    continue
                pts_expr = fcurve["pts"]
                if pts_expr:
                    ctrl = [
                        _fp_pt(c.get_float(0), c.get_float(1))
                        for c in pts_expr.children
                        if isinstance(c, SExpr) and c.name == "xy"
                    ]
                    if len(ctrl) == 4:
                        fp_segs.extend(self._linearize_bezier(ctrl[0], ctrl[1], ctrl[2], ctrl[3]))
            if fp_segs:
                for loop_idx, verts in enumerate(self._order_segments(fp_segs)):
                    if len(verts) >= 3:
                        polygons.append(LayerPolygon(
                            vertices=verts, layer=target, uuid=f"{fp_uid}_loop{loop_idx}", filled=False
                        ))

        self._layer_polygons_cache[target] = polygons
        return polygons
