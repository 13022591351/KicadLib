"""
Bend Transformation Module

Transforms 2D PCB coordinates to 3D based on fold recipes from region subdivision,
preserving exact arc length on each fold's physical neutral plane `z = neutral_z`.

Recipe format: [(fold, classification, entered_from_back), ...]
  - fold: FoldDefinition with center, axis, zone_width, angle, neutral_z
  - classification: "IN_ZONE" (point is in bend zone) or "AFTER" (point is past bend)
  - entered_from_back: True if fold was entered from the AFTER side during BFS
"""

from dataclasses import dataclass
import math
from typing import Optional

try:
    import numpy as np
    _NUMPY_AVAILABLE = True
except ImportError:
    np = None
    _NUMPY_AVAILABLE = False


@dataclass
class FoldDefinition:
    """Defines a fold for transformation."""
    center: tuple[float, float]  # Fold line center
    axis: tuple[float, float]    # Unit vector along fold line
    zone_width: float            # Width of bend zone
    angle: float                 # Bend angle in radians (positive = up toward +Z)
    neutral_z: float = 0.0       # Physical neutral surface height relative to z=0 (mm)

    @property
    def radius(self) -> float:
        """Neutral bend radius: R = zone_width / |angle|."""
        if abs(self.angle) < 1e-9:
            return float("inf")
        return self.zone_width / abs(self.angle)

    @property
    def perp(self) -> tuple[float, float]:
        """Perpendicular to axis (direction of bending)."""
        return (-self.axis[1], self.axis[0])

    @classmethod
    def from_marker(cls, marker, neutral_z: Optional[float] = None) -> "FoldDefinition":
        """Create from a FoldMarker object."""
        nz = float(neutral_z) if neutral_z is not None else float(getattr(marker, "neutral_z", 0.0) or 0.0)
        return cls(
            center=marker.center,
            axis=marker.axis,
            zone_width=marker.zone_width,
            angle=marker.angle_radians,
            neutral_z=nz,
        )


FoldRecipe = list[tuple[FoldDefinition, str, bool]]


def clamp_bend_surface_offset(z: float, recipe: FoldRecipe) -> float:
    """
    Clamp signed surface height `z` inside an `IN_ZONE` bend so inner faces cannot
    invert past the center of curvature (`effective_r >= 1e-3`) on extreme bend radii,
    while keeping `z == neutral_z` and all physical bend radii exact.
    """
    if not recipe:
        return z
    eff_z = float(z)
    for entry in recipe:
        if entry[1] != "IN_ZONE":
            continue
        fold = entry[0]
        ang = float(fold.angle)
        if abs(ang) < 1e-9 or fold.zone_width <= 0.0:
            continue
        r_neutral = fold.zone_width / abs(ang)
        nz = float(getattr(fold, "neutral_z", 0.0) or 0.0)
        dz = eff_z - nz
        max_inner = max(0.0, r_neutral - 1e-3)
        if ang > 0.0 and dz > max_inner:
            eff_z = nz + max_inner
        elif ang < 0.0 and dz < -max_inner:
            eff_z = nz - max_inner
    return eff_z


def transform_point(
    point: tuple[float, float],
    recipe: FoldRecipe,
) -> tuple[float, float, float]:
    """
    Transform a 2D point `(x, y)` on `z = 0` to 3D using a fold recipe.

    Returns `pos_3d_at_z0 = pos_neutral - normal_3d * neutral_z` so any layer at
    height `z` placed via `pos_3d_at_z0 + normal_3d * z` sits at signed normal
    offset `(z - neutral_z)` from the zero-strain neutral cylinder `z = neutral_z`.
    Supports non-terminal `IN_ZONE` followed by rigid `AFTER` folds.
    """
    if not recipe:
        return (point[0], point[1], 0.0)

    rot = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    origin = (0.0, 0.0, 0.0)
    pos_3d = (point[0], point[1], 0.0)
    has_in_zone = False

    for entry in recipe:
        fold = entry[0]
        classification = entry[1]
        entered_from_back = entry[2] if len(entry) > 2 else False

        hw = fold.zone_width * 0.5
        R = fold.radius
        nz = float(getattr(fold, "neutral_z", 0.0) or 0.0)

        dx = point[0] - fold.center[0]
        dy = point[1] - fold.center[1]
        along = dx * fold.axis[0] + dy * fold.axis[1]
        perp_dist = dx * fold.perp[0] + dy * fold.perp[1]

        effective_angle = fold.angle
        if entered_from_back:
            perp_dist = -perp_dist

        fold_axis_3d = _apply_rotation(rot, (fold.axis[0], fold.axis[1], 0.0))
        fold_perp_3d = _apply_rotation(rot, (fold.perp[0], fold.perp[1], 0.0))
        up_3d = _apply_rotation(rot, (0.0, 0.0, 1.0))

        fold_center_3d = (
            rot[0][0] * fold.center[0] + rot[0][1] * fold.center[1] + origin[0],
            rot[1][0] * fold.center[0] + rot[1][1] * fold.center[1] + origin[1],
            rot[2][0] * fold.center[0] + rot[2][1] * fold.center[1] + origin[2],
        )

        if classification == "AFTER":
            rotation_angle = (-effective_angle + math.pi) if entered_from_back else effective_angle
            surface_rot_angle = -effective_angle if entered_from_back else effective_angle
            cos_a = math.cos(rotation_angle)
            sin_a = math.sin(rotation_angle)

            if abs(effective_angle) < 1e-9:
                zone_end_perp = hw
                zone_end_up = 0.0
            else:
                neutral_end_perp = R * math.sin(abs(effective_angle)) - hw
                neutral_end_up = R * (1.0 - math.cos(abs(effective_angle)))
                if effective_angle < 0.0:
                    neutral_end_up = -neutral_end_up
                zone_end_perp = neutral_end_perp + nz * math.sin(effective_angle)
                zone_end_up = neutral_end_up + nz * (1.0 - math.cos(effective_angle))

            if entered_from_back:
                zone_end_perp = -zone_end_perp

            fold_rot = _rotation_matrix_around_axis(fold_axis_3d, surface_rot_angle)
            new_rot = _multiply_matrices(fold_rot, rot)

            center_local_perp = zone_end_perp - hw * cos_a
            center_local_up = zone_end_up - hw * sin_a
            fold_center_transformed = (
                fold_center_3d[0] + center_local_perp * fold_perp_3d[0] + center_local_up * up_3d[0],
                fold_center_3d[1] + center_local_perp * fold_perp_3d[1] + center_local_up * up_3d[1],
                fold_center_3d[2] + center_local_perp * fold_perp_3d[2] + center_local_up * up_3d[2],
            )

            if has_in_zone:
                rel = (
                    pos_3d[0] - fold_center_3d[0],
                    pos_3d[1] - fold_center_3d[1],
                    pos_3d[2] - fold_center_3d[2],
                )
                rot_rel = _apply_rotation(fold_rot, rel)
                pos_3d = (
                    fold_center_transformed[0] + rot_rel[0],
                    fold_center_transformed[1] + rot_rel[1],
                    fold_center_transformed[2] + rot_rel[2],
                )
            else:
                excess = perp_dist - hw
                local_perp = zone_end_perp + excess * cos_a
                local_up = zone_end_up + excess * sin_a
                pos_3d = (
                    fold_center_3d[0] + along * fold_axis_3d[0] + local_perp * fold_perp_3d[0] + local_up * up_3d[0],
                    fold_center_3d[1] + along * fold_axis_3d[1] + local_perp * fold_perp_3d[1] + local_up * up_3d[1],
                    fold_center_3d[2] + along * fold_axis_3d[2] + local_perp * fold_perp_3d[2] + local_up * up_3d[2],
                )

            rotated_fold_center = (
                new_rot[0][0] * fold.center[0] + new_rot[0][1] * fold.center[1],
                new_rot[1][0] * fold.center[0] + new_rot[1][1] * fold.center[1],
                new_rot[2][0] * fold.center[0] + new_rot[2][1] * fold.center[1],
            )
            origin = (
                fold_center_transformed[0] - rotated_fold_center[0],
                fold_center_transformed[1] - rotated_fold_center[1],
                fold_center_transformed[2] - rotated_fold_center[2],
            )
            rot = new_rot

        elif classification == "IN_ZONE":
            dist_into_zone = max(0.0, min(perp_dist + hw, fold.zone_width))
            arc_fraction = (dist_into_zone / fold.zone_width) if fold.zone_width > 0.0 else 0.0
            theta = arc_fraction * effective_angle

            if abs(effective_angle) < 1e-9:
                local_perp = dist_into_zone - hw
                local_up = 0.0
            else:
                neutral_perp = R * math.sin(abs(theta)) - hw
                arc_up = R * (1.0 - math.cos(abs(theta)))
                if effective_angle < 0.0:
                    arc_up = -arc_up
                local_perp = neutral_perp + nz * math.sin(theta)
                local_up = arc_up + nz * (1.0 - math.cos(theta))

            if entered_from_back:
                local_perp = -local_perp

            pos_3d = (
                fold_center_3d[0] + along * fold_axis_3d[0] + local_perp * fold_perp_3d[0] + local_up * up_3d[0],
                fold_center_3d[1] + along * fold_axis_3d[1] + local_perp * fold_perp_3d[1] + local_up * up_3d[1],
                fold_center_3d[2] + along * fold_axis_3d[2] + local_perp * fold_perp_3d[2] + local_up * up_3d[2],
            )
            has_in_zone = True

    return pos_3d


def compute_normal(
    point: tuple[float, float],
    recipe: FoldRecipe,
) -> tuple[float, float, float]:
    """Compute unit surface normal at `point` using `recipe` (including non-terminal IN_ZONE)."""
    if not recipe:
        return (0.0, 0.0, 1.0)

    rot = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    normal = (0.0, 0.0, 1.0)

    for entry in recipe:
        fold = entry[0]
        classification = entry[1]
        entered_from_back = entry[2] if len(entry) > 2 else False

        fold_axis_3d = _apply_rotation(rot, (fold.axis[0], fold.axis[1], 0.0))

        if classification == "AFTER":
            surface_angle = -fold.angle if entered_from_back else fold.angle
            fold_rot = _rotation_matrix_around_axis(fold_axis_3d, surface_angle)
            rot = _multiply_matrices(fold_rot, rot)
            normal = _apply_rotation(fold_rot, normal)

        elif classification == "IN_ZONE":
            dx = point[0] - fold.center[0]
            dy = point[1] - fold.center[1]
            perp_dist = dx * fold.perp[0] + dy * fold.perp[1]
            hw = fold.zone_width * 0.5
            if entered_from_back:
                perp_dist = -perp_dist

            dist_into_zone = max(0.0, min(perp_dist + hw, fold.zone_width))
            arc_fraction = (dist_into_zone / fold.zone_width) if fold.zone_width > 0.0 else 0.0
            theta = arc_fraction * fold.angle
            if entered_from_back:
                theta = -theta

            fold_rot = _rotation_matrix_around_axis(fold_axis_3d, theta)
            normal = _apply_rotation(fold_rot, normal)

    length = math.sqrt(normal[0] ** 2 + normal[1] ** 2 + normal[2] ** 2)
    if length > 1e-10:
        normal = (normal[0] / length, normal[1] / length, normal[2] / length)
    return normal


def transform_point_and_normal(
    point: tuple[float, float],
    recipe: FoldRecipe,
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Transform point and compute normal in one call."""
    return (transform_point(point, recipe), compute_normal(point, recipe))


def transform_points_and_normals_batch(
    points_2d: list[tuple[float, float]],
    recipe: FoldRecipe,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """
    Vectorized NumPy batch transform for a sequence of 2D points sharing the same
    FoldRecipe. Produces equivalent positions and normals to calling
    `transform_point_and_normal(p, recipe)` per point at ~20-50x higher throughput.
    """
    n = len(points_2d)
    if n == 0:
        return [], []
    if not recipe:
        return [(p[0], p[1], 0.0) for p in points_2d], [(0.0, 0.0, 1.0)] * n
    if not _NUMPY_AVAILABLE or n < 4:
        pts_out = []
        nrm_out = []
        for p in points_2d:
            v3d, nm = transform_point_and_normal(p, recipe)
            pts_out.append(v3d)
            nrm_out.append(nm)
        return pts_out, nrm_out

    pts = np.asarray(points_2d, dtype=np.float64)
    px = pts[:, 0]
    py = pts[:, 1]

    rot = np.eye(3, dtype=np.float64)
    origin = np.zeros(3, dtype=np.float64)
    pos_3d = np.column_stack([px, py, np.zeros(n, dtype=np.float64)])
    normals = np.tile(np.array([0.0, 0.0, 1.0], dtype=np.float64), (n, 1))
    has_in_zone = False

    for entry in recipe:
        fold = entry[0]
        classification = entry[1]
        entered_from_back = entry[2] if len(entry) > 2 else False

        hw = fold.zone_width * 0.5
        R = fold.radius
        nz = float(getattr(fold, "neutral_z", 0.0) or 0.0)
        ax, ay = fold.axis
        perpx, perpy = fold.perp
        cx, cy = fold.center

        dx = px - cx
        dy = py - cy
        along = dx * ax + dy * ay
        perp_dist = dx * perpx + dy * perpy
        if entered_from_back:
            perp_dist = -perp_dist

        effective_angle = fold.angle
        fold_axis_3d = rot @ np.array([ax, ay, 0.0], dtype=np.float64)
        fold_perp_3d = rot @ np.array([perpx, perpy, 0.0], dtype=np.float64)
        up_3d = rot[:, 2]
        fold_center_3d = rot[:, 0] * cx + rot[:, 1] * cy + origin

        if classification == "AFTER":
            rotation_angle = (-effective_angle + math.pi) if entered_from_back else effective_angle
            surface_rot_angle = -effective_angle if entered_from_back else effective_angle
            cos_a = math.cos(rotation_angle)
            sin_a = math.sin(rotation_angle)

            if abs(effective_angle) < 1e-9:
                zone_end_perp = hw
                zone_end_up = 0.0
            else:
                neutral_end_perp = R * math.sin(abs(effective_angle)) - hw
                neutral_end_up = R * (1.0 - math.cos(abs(effective_angle)))
                if effective_angle < 0.0:
                    neutral_end_up = -neutral_end_up
                zone_end_perp = neutral_end_perp + nz * math.sin(effective_angle)
                zone_end_up = neutral_end_up + nz * (1.0 - math.cos(effective_angle))
            if entered_from_back:
                zone_end_perp = -zone_end_perp

            fold_rot = np.asarray(
                _rotation_matrix_around_axis(tuple(fold_axis_3d), surface_rot_angle), dtype=np.float64
            )
            new_rot = fold_rot @ rot

            center_local_perp = zone_end_perp - hw * cos_a
            center_local_up = zone_end_up - hw * sin_a
            fold_center_transformed = (
                fold_center_3d + center_local_perp * fold_perp_3d + center_local_up * up_3d
            )

            if has_in_zone:
                pos_3d = (pos_3d - fold_center_3d[None, :]) @ fold_rot.T + fold_center_transformed[None, :]
            else:
                excess = perp_dist - hw
                local_perp = zone_end_perp + excess * cos_a
                local_up = zone_end_up + excess * sin_a
                pos_3d = (
                    fold_center_3d[None, :]
                    + along[:, None] * fold_axis_3d[None, :]
                    + local_perp[:, None] * fold_perp_3d[None, :]
                    + local_up[:, None] * up_3d[None, :]
                )

            normals = normals @ fold_rot.T
            rotated_fold_center = new_rot[:, 0] * cx + new_rot[:, 1] * cy
            origin = fold_center_transformed - rotated_fold_center
            rot = new_rot

        elif classification == "IN_ZONE":
            dist_into_zone = np.clip(perp_dist + hw, 0.0, fold.zone_width)
            arc_fraction = (
                (dist_into_zone / fold.zone_width)
                if fold.zone_width > 0.0
                else np.zeros_like(dist_into_zone)
            )
            theta = arc_fraction * effective_angle

            if abs(effective_angle) < 1e-9:
                local_perp = dist_into_zone - hw
                local_up = np.zeros_like(dist_into_zone)
            else:
                abs_theta = np.abs(theta)
                neutral_perp = R * np.sin(abs_theta) - hw
                arc_up = R * (1.0 - np.cos(abs_theta))
                if effective_angle < 0.0:
                    arc_up = -arc_up
                local_perp = neutral_perp + nz * np.sin(theta)
                local_up = arc_up + nz * (1.0 - np.cos(theta))
            if entered_from_back:
                local_perp = -local_perp

            pos_3d = (
                fold_center_3d[None, :]
                + along[:, None] * fold_axis_3d[None, :]
                + local_perp[:, None] * fold_perp_3d[None, :]
                + local_up[:, None] * up_3d[None, :]
            )

            k_len = float(np.linalg.norm(fold_axis_3d))
            if k_len > 1e-10:
                k = fold_axis_3d / k_len
                n_theta = -theta if entered_from_back else theta
                c = np.cos(n_theta)[:, None]
                s = np.sin(n_theta)[:, None]
                k_cross_v = np.cross(k[None, :], normals)
                k_dot_v = np.sum(normals * k[None, :], axis=1, keepdims=True)
                normals = normals * c + k_cross_v * s + k[None, :] * (k_dot_v * (1.0 - c))
            has_in_zone = True

    nlens = np.linalg.norm(normals, axis=1, keepdims=True)
    normals = np.where(nlens > 1e-10, normals / np.where(nlens > 1e-10, nlens, 1.0), np.array([[0.0, 0.0, 1.0]]))
    return [tuple(row) for row in pos_3d.tolist()], [tuple(row) for row in normals.tolist()]


def _rotation_matrix_around_axis(
    axis: tuple[float, float, float],
    angle: float,
) -> list[list[float]]:
    """Create 3x3 rotation matrix for rotation around axis by angle."""
    length = math.sqrt(axis[0] ** 2 + axis[1] ** 2 + axis[2] ** 2)
    if length < 1e-10:
        return [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

    ax, ay, az = axis[0] / length, axis[1] / length, axis[2] / length
    c = math.cos(angle)
    s = math.sin(angle)
    t = 1.0 - c

    return [
        [t * ax * ax + c, t * ax * ay - s * az, t * ax * az + s * ay],
        [t * ax * ay + s * az, t * ay * ay + c, t * ay * az - s * ax],
        [t * ax * az - s * ay, t * ay * az + s * ax, t * az * az + c],
    ]


def _multiply_matrices(a: list[list[float]], b: list[list[float]]) -> list[list[float]]:
    """Multiply two 3x3 matrices."""
    result = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    for i in range(3):
        for j in range(3):
            for k in range(3):
                result[i][j] += a[i][k] * b[k][j]
    return result


def _apply_rotation(
    rot: list[list[float]],
    vec: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Apply 3x3 rotation matrix to vector."""
    return (
        rot[0][0] * vec[0] + rot[0][1] * vec[1] + rot[0][2] * vec[2],
        rot[1][0] * vec[0] + rot[1][1] * vec[1] + rot[1][2] * vec[2],
        rot[2][0] * vec[0] + rot[2][1] * vec[1] + rot[2][2] * vec[2],
    )
