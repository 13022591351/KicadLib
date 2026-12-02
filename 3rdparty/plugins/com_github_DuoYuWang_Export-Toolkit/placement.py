"""Pick-and-place coordinate and orientation computation for KiCad 10 footprints.

Computes millimeter coordinates relative to the board's auxiliary (drill/place)
origin with Y-up Cartesian polarity, bottom-side mirroring ((180 - angle) % 360),
and optional per-footprint override fields (`Origin`, `Layer Override`,
`Rotation Offset`, `Position Offset`).
"""
import math
from typing import Tuple

import pcbnew

from .errors import ExportError


def footprint_field_text(footprint, name: str, *, expand: bool = True) -> str:
    """Read a trimmed footprint field string, expanding project text variables by default."""
    if not footprint.HasField(name):
        return ''
    field = footprint.GetField(name)
    if not field:
        return ''
    raw = field.GetShownText(True) if expand else field.GetText()
    return str(raw).strip()


def duplicate_footprint(footprint):
    """Create a standalone Python-owned copy of a KiCad 10 FOOTPRINT (`thisown=True`)."""
    return pcbnew.FOOTPRINT(footprint)


def has_pos_layer(footprint) -> bool:
    """Return True when the footprint sits on F.Cu/B.Cu or specifies a Layer Override."""
    if footprint.GetLayer() in (pcbnew.F_Cu, pcbnew.B_Cu):
        return True
    return bool(footprint_field_text(footprint, 'Layer Override'))


def _round_coord(value: float, *, angle: bool = False) -> float:
    rounded = round(float(value), 4)
    if rounded == 0.0:
        rounded = 0.0
    if angle:
        rounded %= 360.0
        if rounded in (0.0, 360.0):
            rounded = 0.0
    return rounded


class PlacementRules:
    """First-principles pick-and-place transform from KiCad 10 footprint geometry."""

    def calculate(self, footprint, origin) -> dict:
        """Compute `Mid X`, `Mid Y`, `Rotation`, and `Layer` for one footprint."""
        side = self._resolve_side(footprint)
        pos_x, pos_y = self._resolve_position_iu(footprint)
        mm_x = (pos_x - origin[0]) / 1e6
        mm_y = -(pos_y - origin[1]) / 1e6

        angle_deg = footprint.GetOrientation().AsDegrees()
        off_x, off_y = self._parse_position_offset(footprint)
        rad = math.radians(angle_deg)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)

        if side == 'bottom':
            shift_x = off_x * cos_a + off_y * sin_a
            shift_y = off_x * sin_a - off_y * cos_a
            out_angle = 180.0 - angle_deg
        else:
            shift_x = off_x * cos_a - off_y * sin_a
            shift_y = off_x * sin_a + off_y * cos_a
            out_angle = angle_deg

        out_angle = (out_angle + self._parse_rotation_offset(footprint)) % 360.0
        return {
            'Mid X': _round_coord(mm_x + shift_x),
            'Mid Y': _round_coord(mm_y + shift_y),
            'Rotation': _round_coord(out_angle, angle=True),
            'Layer': side,
        }

    def _resolve_position_iu(self, footprint) -> Tuple[float, float]:
        origin_mode = self._resolve_origin_mode(footprint)
        anchor = footprint.GetPosition()
        if origin_mode == 'Anchor':
            return (float(anchor[0]), float(anchor[1]))

        pads = footprint.Pads()
        if len(pads) == 0:
            return (float(anchor[0]), float(anchor[1]))

        angle_deg = footprint.GetOrientation().AsDegrees()
        if (angle_deg % 90.0) == 0.0:
            bbox = pads[0].GetBoundingBox()
            for pad in pads:
                bbox.Merge(pad.GetBoundingBox())
            center = bbox.GetCenter()
            return (float(center[0]), float(center[1]))

        # Non-orthogonal rotations inflate axis-aligned pad bounding boxes;
        # measure unrotated pad bounds on a Python-owned copy, then rotate back.
        unrotated = duplicate_footprint(footprint)
        unrotated.SetOrientationDegrees(0.0)
        clone_pads = unrotated.Pads()
        bbox = clone_pads[0].GetBoundingBox()
        for pad in clone_pads:
            bbox.Merge(pad.GetBoundingBox())
        center_zero = bbox.GetCenter()
        base = unrotated.GetPosition()
        rel_x = float(center_zero[0] - base[0])
        rel_y = float(center_zero[1] - base[1])

        rad = math.radians(angle_deg)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        rot_x = rel_x * cos_a + rel_y * sin_a
        rot_y = -rel_x * sin_a + rel_y * cos_a
        return (float(anchor[0]) + rot_x, float(anchor[1]) + rot_y)

    def _resolve_origin_mode(self, footprint) -> str:
        mode = 'Anchor' if (footprint.GetAttributes() & pcbnew.FP_SMD) else 'Center'
        override = footprint_field_text(footprint, 'Origin')
        if override:
            normalized = override.capitalize()
            if normalized not in ('Anchor', 'Center'):
                raise ExportError(
                    f'Origin of {footprint.GetReference()} must be Anchor or Center: {override!r}'
                )
            mode = normalized
        return mode

    def _resolve_side(self, footprint) -> str:
        layer_id = footprint.GetLayer()
        if layer_id == pcbnew.F_Cu:
            side = 'top'
        elif layer_id == pcbnew.B_Cu:
            side = 'bottom'
        else:
            side = None

        override = footprint_field_text(footprint, 'Layer Override')
        if override:
            lowered = override.lower()
            if lowered in ('top', 't'):
                side = 'top'
            elif lowered in ('bottom', 'bot', 'b'):
                side = 'bottom'
            else:
                raise ExportError(
                    f'Layer override of {footprint.GetReference()} must be top or bottom: {override!r}'
                )

        if side not in ('top', 'bottom'):
            raise ExportError(
                f'Footprint {footprint.GetReference()} is not on F.Cu or B.Cu and has no valid layer override.'
            )
        return side

    def _parse_rotation_offset(self, footprint) -> float:
        raw = footprint_field_text(footprint, 'Rotation Offset')
        if not raw:
            return 0.0
        try:
            angle = float(raw)
        except ValueError as exc:
            raise ExportError(
                f'Rotation offset of {footprint.GetReference()} is not a valid number'
            ) from exc
        if not math.isfinite(angle):
            raise ExportError(f'Rotation offset of {footprint.GetReference()} is not a finite number')
        return angle

    def _parse_position_offset(self, footprint) -> Tuple[float, float]:
        raw = footprint_field_text(footprint, 'Position Offset')
        if not raw:
            return (0.0, 0.0)
        tokens = [part.strip() for part in raw.split(',')]
        if len(tokens) != 2:
            raise ExportError(
                f'Position offset of {footprint.GetReference()} is not a valid pair of numbers'
            )
        try:
            dx = float(tokens[0])
            dy = float(tokens[1])
        except ValueError as exc:
            raise ExportError(
                f'Position offset of {footprint.GetReference()} is not a valid pair of numbers'
            ) from exc
        if not (math.isfinite(dx) and math.isfinite(dy)):
            raise ExportError(f'Position offset of {footprint.GetReference()} must be finite numbers')
        return (dx, dy)
