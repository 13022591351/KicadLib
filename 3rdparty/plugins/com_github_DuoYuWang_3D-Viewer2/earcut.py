"""
Pure-Python faithful implementation of Mapbox Earcut (2D polygon triangulation with holes).

Handles arbitrary concave polygons, U/C/L-shaped internal cutout slots, and hundreds of
drill holes with exact area conservation, zero covered holes, and zero overlapping triangles.
Zero external dependencies — safe for KiCad's bundled Python on all platforms.
"""

from __future__ import annotations

from functools import cmp_to_key
import math
from typing import Optional


class _Node:
    __slots__ = ("i", "x", "y", "prev", "next", "z", "prev_z", "next_z", "steiner")

    def __init__(self, i: int, x: float, y: float):
        self.i = i
        self.x = x
        self.y = y
        self.prev: Optional[_Node] = None
        self.next: Optional[_Node] = None
        self.z: Optional[int] = None
        self.prev_z: Optional[_Node] = None
        self.next_z: Optional[_Node] = None
        self.steiner: bool = False


def _area(p: _Node, q: _Node, r: _Node) -> float:
    return (q.y - p.y) * (r.x - q.x) - (q.x - p.x) * (r.y - q.y)


def _equals(p1: _Node, p2: _Node) -> bool:
    return p1.x == p2.x and p1.y == p2.y


def _sign(num: float) -> int:
    return 1 if num > 0 else (-1 if num < 0 else 0)


def _on_segment(p: _Node, q: _Node, r: _Node) -> bool:
    return (
        q.x <= max(p.x, r.x)
        and q.x >= min(p.x, r.x)
        and q.y <= max(p.y, r.y)
        and q.y >= min(p.y, r.y)
    )


def _intersects(p1: _Node, q1: _Node, p2: _Node, q2: _Node) -> bool:
    o1 = _sign(_area(p1, q1, p2))
    o2 = _sign(_area(p1, q1, q2))
    o3 = _sign(_area(p2, q2, p1))
    o4 = _sign(_area(p2, q2, q1))
    if o1 != o2 and o3 != o4:
        return True
    if o1 == 0 and _on_segment(p1, p2, q1):
        return True
    if o2 == 0 and _on_segment(p1, q2, q1):
        return True
    if o3 == 0 and _on_segment(p2, p1, q2):
        return True
    if o4 == 0 and _on_segment(p2, q1, q2):
        return True
    return False


def _intersects_polygon(a: _Node, b: _Node) -> bool:
    p = a
    while True:
        if (
            p.i != a.i
            and p.next.i != a.i
            and p.i != b.i
            and p.next.i != b.i
            and _intersects(p, p.next, a, b)
        ):
            return True
        p = p.next
        if p is a:
            break
    return False


def _point_in_triangle(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, px: float, py: float) -> bool:
    return (
        (cx - px) * (ay - py) >= (ax - px) * (cy - py)
        and (ax - px) * (by - py) >= (bx - px) * (ay - py)
        and (bx - px) * (cy - py) >= (cx - px) * (by - py)
    )


def _point_in_triangle_except_first(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, px: float, py: float) -> bool:
    return (not (ax == px and ay == py)) and _point_in_triangle(ax, ay, bx, by, cx, cy, px, py)


def _locally_inside(a: _Node, b: _Node) -> bool:
    if _area(a.prev, a, a.next) < 0:
        return _area(a, b, a.next) >= 0 and _area(a, a.prev, b) >= 0
    return _area(a, b, a.prev) < 0 or _area(a, a.next, b) < 0


def _middle_inside(a: _Node, b: _Node) -> bool:
    p = a
    inside = False
    px = (a.x + b.x) * 0.5
    py = (a.y + b.y) * 0.5
    while True:
        if ((p.y > py) != (p.next.y > py)) and p.next.y != p.y and (
            px < (p.next.x - p.x) * (py - p.y) / (p.next.y - p.y) + p.x
        ):
            inside = not inside
        p = p.next
        if p is a:
            break
    return inside


def _sector_contains_sector(m: _Node, p: _Node) -> bool:
    return _area(m.prev, m, p.prev) < 0 and _area(p.next, m, m.next) < 0


def _is_valid_diagonal(a: _Node, b: _Node) -> bool:
    return (
        a.next.i != b.i
        and a.prev.i != b.i
        and not _intersects_polygon(a, b)
        and (
            (_locally_inside(a, b) and _locally_inside(b, a) and _middle_inside(a, b) and (bool(_area(a.prev, a, b.prev)) or bool(_area(a, b.prev, b))))
            or (_equals(a, b) and _area(a.prev, a, a.next) > 0 and _area(b.prev, b, b.next) > 0)
        )
    )


def _insert_node(i: int, x: float, y: float, last: Optional[_Node]) -> _Node:
    p = _Node(i, x, y)
    if last is None:
        p.prev = p
        p.next = p
    else:
        p.next = last.next
        p.prev = last
        last.next.prev = p
        last.next = p
    return p


def _remove_node(p: _Node) -> None:
    p.next.prev = p.prev
    p.prev.next = p.next
    if p.prev_z is not None:
        p.prev_z.next_z = p.next_z
    if p.next_z is not None:
        p.next_z.prev_z = p.prev_z


def _signed_ring_area(pts: list[tuple[float, float]]) -> float:
    s = 0.0
    n = len(pts)
    j = n - 1
    for i in range(n):
        s += (pts[j][0] - pts[i][0]) * (pts[i][1] + pts[j][1])
        j = i
    return s


def _linked_list(pts: list[tuple[float, float]], offset: int, clockwise: bool) -> Optional[_Node]:
    last: Optional[_Node] = None
    n = len(pts)
    if n < 3:
        return None
    if clockwise == (_signed_ring_area(pts) > 0):
        for i in range(n):
            last = _insert_node(offset + i, pts[i][0], pts[i][1], last)
    else:
        for i in range(n - 1, -1, -1):
            last = _insert_node(offset + i, pts[i][0], pts[i][1], last)

    if last is not None and _equals(last, last.next):
        _remove_node(last)
        last = last.next
    return last


def _filter_points(start: Optional[_Node], end: Optional[_Node] = None) -> Optional[_Node]:
    if start is None:
        return start
    if end is None:
        end = start
    p = start
    while True:
        again = False
        if not p.steiner and (_equals(p, p.next) or _area(p.prev, p, p.next) == 0.0):
            _remove_node(p)
            p = end = p.prev
            if p is p.next:
                break
            again = True
        else:
            p = p.next
        if not again and p is end:
            break
    return end


def _z_order(x: float, y: float, min_x: float, min_y: float, inv_size: float) -> int:
    ix = int((x - min_x) * inv_size)
    iy = int((y - min_y) * inv_size)
    ix = max(0, min(32767, ix))
    iy = max(0, min(32767, iy))
    ix = (ix | (ix << 8)) & 0x00FF00FF
    ix = (ix | (ix << 4)) & 0x0F0F0F0F
    ix = (ix | (ix << 2)) & 0x33333333
    ix = (ix | (ix << 1)) & 0x55555555
    iy = (iy | (iy << 8)) & 0x00FF00FF
    iy = (iy | (iy << 4)) & 0x0F0F0F0F
    iy = (iy | (iy << 2)) & 0x33333333
    iy = (iy | (iy << 1)) & 0x55555555
    return ix | (iy << 1)


def _sort_linked(head: _Node) -> _Node:
    in_size = 1
    while True:
        p = head
        head = None
        tail: Optional[_Node] = None
        num_merges = 0

        while p is not None:
            num_merges += 1
            q = p
            p_size = 0
            for _ in range(in_size):
                p_size += 1
                q = q.next_z
                if q is None:
                    break
            q_size = in_size

            while p_size > 0 or (q_size > 0 and q is not None):
                if p_size != 0 and (q_size == 0 or q is None or p.z <= q.z):
                    e = p
                    p = p.next_z
                    p_size -= 1
                else:
                    e = q
                    q = q.next_z
                    q_size -= 1

                if tail is not None:
                    tail.next_z = e
                else:
                    head = e
                e.prev_z = tail
                tail = e

            p = q

        if tail is not None:
            tail.next_z = None
        in_size *= 2
        if num_merges <= 1:
            break
    return head


def _index_curve(start: _Node, min_x: float, min_y: float, inv_size: float) -> None:
    p = start
    while True:
        if p.z is None:
            p.z = _z_order(p.x, p.y, min_x, min_y, inv_size)
        p.prev_z = p.prev
        p.next_z = p.next
        p = p.next
        if p is start:
            break
    p.prev_z.next_z = None
    p.prev_z = None
    _sort_linked(p)


def _get_leftmost(start: _Node) -> _Node:
    p = start
    leftmost = start
    while True:
        if p.x < leftmost.x or (p.x == leftmost.x and p.y < leftmost.y):
            leftmost = p
        p = p.next
        if p is start:
            break
    return leftmost


def _point_in_or_on_ring(px: float, py: float, ring: list[tuple[float, float]], eps: float = 1e-5) -> bool:
    inside = False
    n = len(ring)
    eps2 = eps * eps
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        dx, dy = xj - xi, yj - yi
        l2 = dx * dx + dy * dy
        if l2 > 1e-18:
            t = max(0.0, min(1.0, ((px - xi) * dx + (py - yi) * dy) / l2))
            qx, qy = xi + t * dx, yi + t * dy
            if (px - qx) ** 2 + (py - qy) ** 2 <= eps2:
                return True
        elif (px - xi) ** 2 + (py - yi) ** 2 <= eps2:
            return True
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _ring_signed_area(ring: list[tuple[float, float]]) -> float:
    n = len(ring)
    if n < 3:
        return 0.0
    a = 0.0
    j = n - 1
    for i in range(n):
        a += (ring[j][0] - ring[i][0]) * (ring[i][1] + ring[j][1])
        j = i
    return a * 0.5


def _compare_xy_slope(a: _Node, b: _Node) -> int:
    """Mapbox Earcut v2.2.4+ compareXYSlope tie-breaker for shared leftmost hole vertices."""
    if a.x != b.x:
        return -1 if a.x < b.x else 1
    if a.y != b.y:
        return -1 if a.y < b.y else 1
    dx_a = a.next.x - a.x
    dy_a = a.next.y - a.y
    dx_b = b.next.x - b.x
    dy_b = b.next.y - b.y
    if dx_a == 0.0:
        a_slope = float("inf") if dy_a >= 0.0 else -float("inf")
    else:
        a_slope = dy_a / dx_a
    if dx_b == 0.0:
        b_slope = float("inf") if dy_b >= 0.0 else -float("inf")
    else:
        b_slope = dy_b / dx_b
    if a_slope != b_slope:
        return -1 if a_slope < b_slope else 1
    return 0


def _find_hole_bridge(hole: _Node, outer_node: _Node) -> Optional[_Node]:
    p = outer_node
    hx = hole.x
    hy = hole.y
    qx = -float("inf")
    m: Optional[_Node] = None

    # Check exact vertex coincidence with local-interior verification (handles pinched vertices)
    while True:
        if hx == p.x and hy == p.y and _locally_inside(p, hole):
            return p
        if hy <= p.y and hy >= p.next.y and p.next.y != p.y:
            x = p.x + (hy - p.y) * (p.next.x - p.x) / (p.next.y - p.y)
            if x <= hx and x > qx:
                qx = x
                m = p if p.x < p.next.x else p.next
                if x == hx:
                    if hy == p.y and _locally_inside(p, hole):
                        return p
                    if hy == p.next.y and _locally_inside(p.next, hole):
                        return p.next
        p = p.next
        if p is outer_node:
            break

    if m is None:
        return None

    stop = m
    mx = m.x
    my = m.y
    tan_min = float("inf")
    p = m
    while True:
        if (
            hx >= p.x
            and p.x >= mx
            and hx != p.x
            and _point_in_triangle(
                hx if hy < my else qx, hy, mx, my, qx if hy < my else hx, hy, p.x, p.y
            )
        ):
            tan = abs(hy - p.y) / (hx - p.x)
            if _locally_inside(p, hole) and (
                tan < tan_min
                or (
                    tan == tan_min
                    and (p.x > m.x or (p.x == m.x and _sector_contains_sector(m, p)))
                )
            ):
                m = p
                tan_min = tan
        p = p.next
        if p is stop:
            break
    return m


def _split_polygon(a: _Node, b: _Node) -> _Node:
    a2 = _Node(a.i, a.x, a.y)
    b2 = _Node(b.i, b.x, b.y)
    an = a.next
    bp = b.prev

    a.next = b
    b.prev = a

    a2.next = an
    an.prev = a2

    b2.next = a2
    a2.prev = b2

    bp.next = b2
    b2.prev = bp
    return b2


def _eliminate_hole(hole: _Node, outer_node: _Node) -> _Node:
    bridge = _find_hole_bridge(hole, outer_node)
    if bridge is None:
        return outer_node
    bridge_reverse = _split_polygon(bridge, hole)
    _filter_points(bridge_reverse, bridge_reverse.next)
    return _filter_points(bridge, bridge.next)


def _eliminate_holes(
    holes: list[list[tuple[float, float]]],
    outer_node: _Node,
    base_offset: int,
    outer_pts: Optional[list[tuple[float, float]]] = None,
) -> tuple[_Node, list[tuple[float, float]]]:
    queue: list[_Node] = []
    extra_pts: list[tuple[float, float]] = []
    off = base_offset

    for hole_pts in holes:
        # Always preserve 1-to-1 vertex index alignment with `list(outer) + hole_0 + hole_1 + ...`
        extra_pts.extend(hole_pts)
        hole_start_off = off
        off += len(hole_pts)
        if len(hole_pts) < 3:
            continue
        if abs(_ring_signed_area(hole_pts)) < 1e-12:
            continue
        # Skip holes that protrude outside `outer_pts` (prevents splicing exterior vertices)
        if outer_pts is not None:
            if not all(_point_in_or_on_ring(hp[0], hp[1], outer_pts) for hp in hole_pts):
                continue
            hn = len(hole_pts)
            any_interior = False
            for hi in range(hn):
                a, b = hole_pts[hi], hole_pts[(hi + 1) % hn]
                mx, my = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
                if _point_in_or_on_ring(mx, my, outer_pts, eps=0.0):
                    any_interior = True
                    break
            if not any_interior:
                cx = sum(p[0] for p in hole_pts) / hn
                cy = sum(p[1] for p in hole_pts) / hn
                if not _point_in_or_on_ring(cx, cy, outer_pts, eps=0.0):
                    continue
        lst = _linked_list(hole_pts, hole_start_off, False)
        if lst is None or lst is lst.next or lst.next is lst.prev:
            continue
        queue.append(_get_leftmost(lst))

    queue.sort(key=cmp_to_key(_compare_xy_slope))

    for h in queue:
        outer_node = _eliminate_hole(h, outer_node)
    return outer_node, extra_pts


def _is_ear(ear: _Node) -> bool:
    a = ear.prev
    b = ear
    c = ear.next
    if _area(a, b, c) >= 0:
        return False

    ax, ay = a.x, a.y
    bx, by = b.x, b.y
    cx, cy = c.x, c.y

    x0 = min(ax, bx, cx)
    y0 = min(ay, by, cy)
    x1 = max(ax, bx, cx)
    y1 = max(ay, by, cy)

    p = c.next
    while p is not a:
        if (
            p.x >= x0 and p.x <= x1 and p.y >= y0 and p.y <= y1
            and _point_in_triangle_except_first(ax, ay, bx, by, cx, cy, p.x, p.y)
            and _area(p.prev, p, p.next) >= 0
        ):
            return False
        p = p.next
    return True


def _is_ear_hashed(ear: _Node, min_x: float, min_y: float, inv_size: float) -> bool:
    a = ear.prev
    b = ear
    c = ear.next
    if _area(a, b, c) >= 0:
        return False

    ax, ay = a.x, a.y
    bx, by = b.x, b.y
    cx, cy = c.x, c.y

    x0 = min(ax, bx, cx)
    y0 = min(ay, by, cy)
    x1 = max(ax, bx, cx)
    y1 = max(ay, by, cy)

    min_z = _z_order(x0, y0, min_x, min_y, inv_size)
    max_z = _z_order(x1, y1, min_x, min_y, inv_size)

    p = ear.prev_z
    n = ear.next_z

    while p is not None and p.z >= min_z and n is not None and n.z <= max_z:
        if (
            p.x >= x0 and p.x <= x1 and p.y >= y0 and p.y <= y1
            and p is not a and p is not c
            and _point_in_triangle_except_first(ax, ay, bx, by, cx, cy, p.x, p.y)
            and _area(p.prev, p, p.next) >= 0
        ):
            return False
        p = p.prev_z

        if (
            n.x >= x0 and n.x <= x1 and n.y >= y0 and n.y <= y1
            and n is not a and n is not c
            and _point_in_triangle_except_first(ax, ay, bx, by, cx, cy, n.x, n.y)
            and _area(n.prev, n, n.next) >= 0
        ):
            return False
        n = n.next_z

    while p is not None and p.z >= min_z:
        if (
            p.x >= x0 and p.x <= x1 and p.y >= y0 and p.y <= y1
            and p is not a and p is not c
            and _point_in_triangle_except_first(ax, ay, bx, by, cx, cy, p.x, p.y)
            and _area(p.prev, p, p.next) >= 0
        ):
            return False
        p = p.prev_z

    while n is not None and n.z <= max_z:
        if (
            n.x >= x0 and n.x <= x1 and n.y >= y0 and n.y <= y1
            and n is not a and n is not c
            and _point_in_triangle_except_first(ax, ay, bx, by, cx, cy, n.x, n.y)
            and _area(n.prev, n, n.next) >= 0
        ):
            return False
        n = n.next_z

    return True


def _cure_local_intersections(start: _Node, triangles: list[tuple[int, int, int]]) -> _Node:
    p = start
    while True:
        a = p.prev
        b = p.next.next
        if (
            not _equals(a, b)
            and _intersects(a, p, p.next, b)
            and _locally_inside(a, b)
            and _locally_inside(b, a)
        ):
            triangles.append((a.i, p.i, b.i))
            _remove_node(p)
            _remove_node(p.next)
            p = start = b
        p = p.next
        if p is start:
            break
    return _filter_points(p)


def _split_earcut(start: _Node, triangles: list[tuple[int, int, int]], min_x: float, min_y: float, inv_size: float) -> None:
    a = start
    while True:
        b = a.next.next
        while b is not a.prev:
            if a.i != b.i and _is_valid_diagonal(a, b):
                c = _split_polygon(a, b)
                a = _filter_points(a, a.next)
                c = _filter_points(c, c.next)
                _earcut_linked(a, triangles, min_x, min_y, inv_size, 0)
                _earcut_linked(c, triangles, min_x, min_y, inv_size, 0)
                return
            b = b.next
        a = a.next
        if a is start:
            break


def _earcut_linked(
    ear: Optional[_Node],
    triangles: list[tuple[int, int, int]],
    min_x: float,
    min_y: float,
    inv_size: float,
    pass_num: int = 0,
) -> None:
    if ear is None:
        return
    if pass_num == 0 and inv_size:
        _index_curve(ear, min_x, min_y, inv_size)

    stop = ear
    while ear.prev is not ear.next:
        prev = ear.prev
        nxt = ear.next

        if _is_ear_hashed(ear, min_x, min_y, inv_size) if inv_size else _is_ear(ear):
            # (prev, ear, nxt) has _area < 0 => exact positive CCW winding (+Z upward normal)
            triangles.append((prev.i, ear.i, nxt.i))
            _remove_node(ear)
            ear = nxt.next
            stop = nxt.next
            continue

        ear = nxt
        if ear is stop:
            if pass_num == 0:
                _earcut_linked(_filter_points(ear), triangles, min_x, min_y, inv_size, 1)
            elif pass_num == 1:
                ear = _cure_local_intersections(_filter_points(ear), triangles)
                _earcut_linked(ear, triangles, min_x, min_y, inv_size, 2)
            elif pass_num == 2:
                _split_earcut(ear, triangles, min_x, min_y, inv_size)
            break


def earcut_polygon_with_holes(
    outer: list[tuple[float, float]],
    holes: list[list[tuple[float, float]]] = None,
) -> tuple[list[tuple[int, int, int]], list[tuple[float, float]]]:
    """
    Triangulate a 2D polygon with optional holes using Mapbox Earcut.

    Returns:
        (triangles, combined_vertices)
        - `combined_vertices` is `list(outer) + hole_0 + hole_1 + ...` in exact input order!
        - `triangles` is a list of `(i0, i1, i2)` CCW index tuples into `combined_vertices`.
    """
    if not outer or len(outer) < 3:
        extra = [pt for h in (holes or []) for pt in h]
        return [], list(outer or []) + extra

    all_pts = list(outer)
    outer_node = _linked_list(outer, 0, True)
    if outer_node is None or outer_node.next is outer_node.prev:
        if holes:
            for h in holes:
                all_pts.extend(h)
        return [], all_pts

    if holes:
        outer_node, extra = _eliminate_holes(holes, outer_node, len(outer), outer_pts=outer)
        all_pts.extend(extra)

    min_x = min_y = float("inf")
    max_x = max_y = -float("inf")
    inv_size = 0.0

    # Enable Z-order spatial hashing for polygons with > 60 total vertices
    if len(all_pts) > 60:
        for px, py in outer:
            if px < min_x:
                min_x = px
            if py < min_y:
                min_y = py
            if px > max_x:
                max_x = px
            if py > max_y:
                max_y = py
        size = max(max_x - min_x, max_y - min_y)
        inv_size = (32767.0 / size) if (math.isfinite(size) and size > 1e-12) else 0.0

    triangles: list[tuple[int, int, int]] = []
    _earcut_linked(outer_node, triangles, min_x, min_y, inv_size, 0)
    return triangles, all_pts
