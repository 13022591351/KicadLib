"""
PCB Stackup and Controlled-Depth Cavity (`F.Cavity` / `B.Cavity`) model.

Simple, decoupled graphic + JSON design:
  1. Master stackup is read from `.kicad_pcb` `(setup (stackup ...))`.
  2. Controlled-depth cavities are solid-filled rectangles/polygons on `F.Cavity` (top)
     and `B.Cavity` (bottom). Any board text is ignored.
  3. Each cavity is configured cleanly in `viewer2-config.json["cavities"]` by KiCad UUID:
       - `name`     : free-form label
       - `depth_mm` : milling depth inward from its face (mm)
       - `is_flex`  : True -> Rigid-Flex PI amber color; False -> FR4 cavity green color
       - `enabled`  : toggle on/off
"""

from dataclasses import dataclass, field
import math
import re
from typing import Optional


LAYER_ALIAS_FOLD = "Flex.Fold"
LAYER_ALIAS_CAVITY_F = "F.Cavity"
LAYER_ALIAS_CAVITY_B = "B.Cavity"
LAYER_ALIAS_STIFFENER_F = "F.Stiffener"
LAYER_ALIAS_STIFFENER_B = "B.Stiffener"

# Colors (RGB 0-255) — aligned with KiCad 10 3D Viewer realistic defaults
COLOR_RIGID_FR4 = (32, 82, 50)       # KiCad 3D deep soldermask green over FR4
COLOR_FLEX_PI = (194, 122, 34)       # Natural Polyimide / Kapton amber
COLOR_CAVITY_FR4 = (82, 108, 72)     # Milled FR4 olive-green cavity floor
COLOR_FR4_CORE = (110, 115, 77)      # KiCad 3D olive FR4 substrate edge/wall


def _material_is_flex(material: str) -> bool:
    mat_low = (material or "").strip().lower()
    if not mat_low:
        return False
    return (
        "polyimide" in mat_low
        or mat_low in ("pi", "flex", "lcp", "pet")
        or "kapton" in mat_low
        or "coverlay" in mat_low
    )


@dataclass
class StackupLayer:
    """A single physical layer in the master PCB stackup (ordered top -> bottom)."""
    id: str
    kind: str                       # "soldermask" | "copper" | "core" | "prepreg" | "other"
    thickness: float                # mm
    material: str = ""
    is_flex: bool = False
    z_top: float = 0.0              # 0.0 = top of board, negative downwards
    z_bottom: float = 0.0

    @property
    def is_copper(self) -> bool:
        return self.kind == "copper"

    @property
    def z_mid(self) -> float:
        return (self.z_top + self.z_bottom) / 2.0


@dataclass
class EffectiveStackup:
    """Effective local stackup for a board region after applying any active cavities."""
    z_top: float
    z_bottom: float
    is_flex: bool
    kind: str                                   # "RIGID" | "FLEX" | "CAVITY"
    material_color: tuple[int, int, int]
    active_copper_layers: set[str]
    removed_copper_layers: set[str]
    zone_names: list[str] = field(default_factory=list)
    top_color: Optional[tuple[int, int, int]] = None
    bottom_color: Optional[tuple[int, int, int]] = None

    def __post_init__(self):
        if self.top_color is None:
            self.top_color = self.material_color
        if self.bottom_color is None:
            self.bottom_color = self.material_color

    @property
    def thickness(self) -> float:
        return max(0.01, self.z_top - self.z_bottom)


@dataclass
class RemovalZone:
    """A 2D controlled-depth cavity region drawn on `F.Cavity` (top) or `B.Cavity` (bottom)."""
    id: str
    name: str
    kind: str                                   # "FLEX" if is_flex else "CAVITY"
    polygon: list[tuple[float, float]]
    depth_mm: float = 0.5                       # Milling depth inward from `side` (mm)
    side: str = "top"                           # "top" (F.Cavity) | "bottom" (B.Cavity)
    is_flex: bool = False                       # True -> PI amber color; False -> FR4 green
    uuid: str = ""
    enabled: bool = True

    def get_removed_layers(self, all_copper_layers: list[str], stackup: Optional["BoardStackup"] = None) -> set[str]:
        """Compute copper layers falling inside this cavity's milled depth."""
        if stackup is None or self.depth_mm <= 0:
            return set()
        removed = set()
        if (self.side or "top").lower() == "bottom":
            cut_z = -stackup.total_thickness + self.depth_mm
            for lyr in stackup.layers:
                if lyr.is_copper and lyr.z_mid <= cut_z + 1e-4:
                    removed.add(lyr.id)
        else:
            cut_z = -self.depth_mm
            for lyr in stackup.layers:
                if lyr.is_copper and lyr.z_mid >= cut_z - 1e-4:
                    removed.add(lyr.id)
        return removed & set(all_copper_layers)


@dataclass
class BoardStackup:
    """Master physical stackup parsed from `.kicad_pcb` `(setup (stackup ...))`."""
    layers: list[StackupLayer] = field(default_factory=list)
    total_thickness: float = 1.6
    source: str = "kicad_pcb"

    def __post_init__(self):
        self.recompute_z()

    @property
    def copper_layers(self) -> list[str]:
        return [l.id for l in self.layers if l.is_copper]

    def recompute_z(self) -> None:
        if not self.layers:
            return
        z = 0.0
        for layer in self.layers:
            t = max(0.0, float(layer.thickness))
            layer.z_top = z
            layer.z_bottom = z - t
            z = layer.z_bottom
        computed = abs(z)
        if computed > 1e-6:
            self.total_thickness = computed

    def get_layer(self, layer_id: str) -> Optional[StackupLayer]:
        for layer in self.layers:
            if layer.id == layer_id:
                return layer
        return None

    def get_copper_layer_z(self, layer_name: str, surface_offset: float = 0.01) -> float:
        layer = self.get_layer(layer_name)
        if layer is None:
            return (-self.total_thickness - surface_offset) if layer_name == "B.Cu" else surface_offset
        if layer_name == "F.Cu":
            return surface_offset
        if layer_name == "B.Cu":
            return -self.total_thickness - surface_offset
        return layer.z_mid

    def _are_surviving_dielectrics_flex(self, z_bottom: float, z_top: float) -> bool:
        """Return True if all un-milled dielectric layers overlapping [z_bottom, z_top] are flexible."""
        if not self.layers:
            return False
        surviving = [
            lyr for lyr in self.layers
            if lyr.kind in ("core", "prepreg", "other")
            and (min(lyr.z_top, z_top) - max(lyr.z_bottom, z_bottom)) > 1e-4
        ]
        if not surviving:
            surviving = [
                lyr for lyr in self.layers
                if lyr.kind == "soldermask"
                and (min(lyr.z_top, z_top) - max(lyr.z_bottom, z_bottom)) > 1e-4
            ]
        return bool(surviving) and all(lyr.is_flex for lyr in surviving)

    def default_effective_stackup(self) -> EffectiveStackup:
        cu_set = set(self.copper_layers) or {"F.Cu", "B.Cu"}
        z_top = 0.0
        z_bottom = -self.total_thickness
        flex = self._are_surviving_dielectrics_flex(z_bottom, z_top)
        mat_col = COLOR_FLEX_PI if flex else COLOR_RIGID_FR4
        return EffectiveStackup(
            z_top=z_top,
            z_bottom=z_bottom,
            is_flex=flex,
            kind="FLEX" if flex else "RIGID",
            material_color=mat_col,
            active_copper_layers=cu_set,
            removed_copper_layers=set(),
            zone_names=[],
            top_color=mat_col,
            bottom_color=mat_col,
        )

    def compute_effective_stackup(self, active_zones: list[RemovalZone]) -> EffectiveStackup:
        """Compute local [z_top, z_bottom], PI/FR4 color, and remaining copper layers."""
        base = self.default_effective_stackup()
        enabled_zones = [z for z in active_zones if z.enabled]
        if not enabled_zones:
            return base

        cu_order = self.copper_layers or ["F.Cu", "B.Cu"]
        removed_copper: set[str] = set()
        top_depth_mm: Optional[float] = None
        bot_depth_mm: Optional[float] = None
        is_flex = False
        zone_names = []

        for z in enabled_zones:
            zone_names.append(z.name)
            if z.is_flex:
                is_flex = True
            d = max(0.0, float(z.depth_mm or 0.0))
            if d > 0:
                if (z.side or "top").lower() == "bottom":
                    bot_depth_mm = max(bot_depth_mm or 0.0, d)
                else:
                    top_depth_mm = max(top_depth_mm or 0.0, d)
                removed_copper |= z.get_removed_layers(cu_order, self)

        min_rem = min(0.05, max(0.005, self.total_thickness * 0.2))
        z_top = (
            max(-self.total_thickness + min_rem, min(0.0, -top_depth_mm))
            if top_depth_mm is not None
            else 0.0
        )
        z_bottom = (
            min(-min_rem, max(-self.total_thickness, -self.total_thickness + bot_depth_mm))
            if bot_depth_mm is not None
            else -self.total_thickness
        )
        if z_top <= z_bottom + 1e-4:
            half_rem = min_rem * 0.5
            mid = max(-self.total_thickness + half_rem, min(-half_rem, (z_top + z_bottom) * 0.5))
            z_top = min(0.0, mid + half_rem)
            z_bottom = max(-self.total_thickness, mid - half_rem)

        if not is_flex and self._are_surviving_dielectrics_flex(z_bottom, z_top):
            is_flex = True

        top_milled = (top_depth_mm is not None and top_depth_mm > 1e-4)
        bot_milled = (bot_depth_mm is not None and bot_depth_mm > 1e-4)
        if is_flex:
            mat_color = COLOR_FLEX_PI
            top_col = COLOR_FLEX_PI
            bot_col = COLOR_FLEX_PI
        else:
            mat_color = COLOR_CAVITY_FR4 if (top_milled or bot_milled) else COLOR_RIGID_FR4
            top_col = COLOR_CAVITY_FR4 if top_milled else COLOR_RIGID_FR4
            bot_col = COLOR_CAVITY_FR4 if bot_milled else COLOR_RIGID_FR4

        return EffectiveStackup(
            z_top=z_top,
            z_bottom=z_bottom,
            is_flex=is_flex,
            kind="FLEX" if is_flex else ("CAVITY" if (top_milled or bot_milled) else "RIGID"),
            material_color=mat_color,
            active_copper_layers=set(cu_order) - removed_copper,
            removed_copper_layers=removed_copper,
            zone_names=zone_names,
            top_color=top_col,
            bottom_color=bot_col,
        )

    @classmethod
    def from_pcb(cls, pcb, config=None) -> "BoardStackup":
        """Build master BoardStackup directly from `.kicad_pcb` `(setup (stackup ...))`."""
        raw_layers = pcb.get_stackup() if hasattr(pcb, "get_stackup") else []
        board_info = pcb.get_board_info()
        fallback_thickness = board_info.thickness if board_info and board_info.thickness > 0 else 1.6

        layers: list[StackupLayer] = []
        if raw_layers:
            for item in raw_layers:
                lid = item["id"]
                ltype = (item.get("type") or "").lower()
                thickness = float(item.get("thickness") or 0.0)
                material = item.get("material") or ""

                if "silk" in ltype or "paste" in ltype:
                    continue
                if "copper" in ltype or lid.endswith(".Cu"):
                    kind = "copper"
                    thickness = thickness if thickness > 0 else 0.035
                    material = material or "Cu"
                elif "mask" in ltype or lid.endswith(".Mask"):
                    kind = "soldermask"
                    thickness = thickness if thickness > 0 else 0.015
                    material = material or "SR"
                elif "prepreg" in ltype:
                    kind = "prepreg"
                elif "core" in ltype:
                    kind = "core"
                else:
                    kind = "core" if thickness > 0 else "other"

                if thickness <= 0 and kind != "copper":
                    continue

                is_flex = _material_is_flex(material) or ("flex" in ltype)
                layers.append(StackupLayer(
                    id=lid, kind=kind, thickness=thickness, material=material, is_flex=is_flex
                ))

        if not layers:
            all_layers = pcb.get_available_layers() if hasattr(pcb, "get_available_layers") else []
            cu_layers = [l for l in all_layers if l.endswith(".Cu")] or ["F.Cu", "B.Cu"]

            def _cu_sort_key(name):
                if name == "F.Cu":
                    return (0, 0)
                if name == "B.Cu":
                    return (2, 0)
                m = re.match(r"In(\d+)\.Cu", name)
                return (1, int(m.group(1))) if m else (1, 999)

            cu_layers.sort(key=_cu_sort_key)
            n_cu = len(cu_layers)
            cu_t = 0.035
            mask_t = 0.015
            rem_t = max(0.05, fallback_thickness - n_cu * cu_t - 2 * mask_t)
            diel_t = rem_t / max(1, n_cu - 1)

            layers.append(StackupLayer("F.Mask", "soldermask", mask_t, "SR"))
            if n_cu == 1:
                cu = cu_layers[0]
                if cu == "B.Cu":
                    layers.append(StackupLayer("dielectric 1", "core", rem_t, "FR4"))
                    layers.append(StackupLayer(cu, "copper", cu_t, "Cu"))
                else:
                    layers.append(StackupLayer(cu, "copper", cu_t, "Cu"))
                    layers.append(StackupLayer("dielectric 1", "core", rem_t, "FR4"))
            else:
                for idx, cu in enumerate(cu_layers):
                    layers.append(StackupLayer(cu, "copper", cu_t, "Cu"))
                    if idx < n_cu - 1:
                        layers.append(StackupLayer(f"dielectric {idx + 1}", "core", diel_t, "FR4"))
            layers.append(StackupLayer("B.Mask", "soldermask", mask_t, "SR"))

        stackup = cls(
            layers=layers,
            total_thickness=fallback_thickness,
            source="kicad_pcb" if raw_layers else "inferred",
        )

        if config and isinstance(getattr(config, "stackup_overrides", None), dict):
            layer_ov = config.stackup_overrides.get("layers", {})
            if isinstance(layer_ov, dict):
                for lyr in stackup.layers:
                    ov = layer_ov.get(lyr.id)
                    if isinstance(ov, dict):
                        if "thickness" in ov:
                            try:
                                t_val = float(ov["thickness"])
                                if math.isfinite(t_val) and t_val >= 0.0:
                                    lyr.thickness = t_val
                            except (TypeError, ValueError):
                                pass
                        if "material" in ov and ov["material"] is not None:
                            lyr.material = str(ov["material"])
                            if "is_flex" not in ov:
                                lyr.is_flex = _material_is_flex(lyr.material)
                        if "is_flex" in ov:
                            lyr.is_flex = bool(ov["is_flex"])
                stackup.recompute_z()

        return stackup


def _dedupe_filled_and_unfilled(raw_polys: list) -> list:
    """
    Keep all solid-filled polygons PLUS any distinct closed unfilled polygons
    (e.g. irregular line+arc+Bezier loops that cannot carry a fill flag in KiCad),
    skipping only unfilled outlines that duplicate a coincident filled shape.
    """
    def _poly_sig(verts) -> tuple[float, float, float]:
        n = len(verts)
        if n < 3:
            return (0.0, 0.0, 0.0)
        area = 0.0
        for i in range(n):
            j = (i + 1) % n
            area += verts[i][0] * verts[j][1] - verts[j][0] * verts[i][1]
        cx = sum(v[0] for v in verts) / n
        cy = sum(v[1] for v in verts) / n
        return (abs(area) * 0.5, cx, cy)

    filled = [lp for lp in raw_polys if getattr(lp, "filled", False)]
    if not filled:
        return raw_polys
    unfilled = [lp for lp in raw_polys if not getattr(lp, "filled", False)]
    if not unfilled:
        return filled

    filled_sigs = [_poly_sig(lp.vertices) for lp in filled]
    merged = list(filled)
    for lp in unfilled:
        ua, ucx, ucy = _poly_sig(lp.vertices)
        if ua < 1e-6:
            continue
        is_dup = any(
            abs(ua - fa) <= max(0.05, fa * 0.01) and abs(ucx - fcx) < 0.2 and abs(ucy - fcy) < 0.2
            for fa, fcx, fcy in filled_sigs
        )
        if not is_dup:
            merged.append(lp)
    return merged


def extract_removal_zones(pcb, stackup: BoardStackup, config=None) -> list[RemovalZone]:
    """
    Extract controlled-depth cavities from closed shapes (rectangles with optional corner
    radius, polygons with arcs/Beziers, circles, closed line/arc/curve loops, graphic zones,
    and footprint shapes) on `F.Cavity` (top) and `B.Cavity` (bottom), paired with
    `viewer2-config.json["cavities"]` by KiCad UUID.
    """
    zones: list[RemovalZone] = []
    seen_uuids: set[str] = set()
    t_total = max(0.02, float(stackup.total_thickness or 1.6))
    min_rem = min(0.1, t_total * 0.2)
    default_depth = round(max(0.01, min(t_total * 0.4, max(0.01, t_total - min_rem))), 3)

    cav_top_layer = getattr(config, "cavity_layer_top", LAYER_ALIAS_CAVITY_F) if config else LAYER_ALIAS_CAVITY_F
    cav_bot_layer = getattr(config, "cavity_layer_bottom", LAYER_ALIAS_CAVITY_B) if config else LAYER_ALIAS_CAVITY_B

    for side, layer_alias in (("top", cav_top_layer), ("bottom", cav_bot_layer)):
        if not layer_alias or not hasattr(pcb, "get_layer_polygons"):
            continue
        raw_polys = [lp for lp in pcb.get_layer_polygons(layer_alias) if len(lp.vertices) >= 3]
        if not raw_polys:
            continue
        target_polys = _dedupe_filled_and_unfilled(raw_polys)

        used_names: set[str] = set()
        if config and isinstance(getattr(config, "cavities", None), dict):
            for rec in config.cavities.values():
                if isinstance(rec, dict) and (rec.get("side") or "top").lower() == side and rec.get("name"):
                    used_names.add(str(rec["name"]))

        side_tag = "Top" if side == "top" else "Bot"
        next_num = 1
        for idx, lpoly in enumerate(target_polys):
            uid = getattr(lpoly, "uuid", "") or ""
            if uid and uid in seen_uuids:
                continue

            ov = (
                config.get_cavity_params(uuid=uid, index=idx, side=side)
                if config is not None
                else None
            ) or {}

            depth_mm = None
            raw_d = ov.get("depth_mm")
            if raw_d is not None:
                try:
                    val = float(raw_d)
                    if math.isfinite(val) and val > 0:
                        depth_mm = val
                except (TypeError, ValueError):
                    pass
            if depth_mm is None:
                depth_mm = default_depth

            is_flex = bool(ov.get("is_flex", False))
            if ov.get("name"):
                name = str(ov["name"])
            else:
                while f"{side_tag}{next_num}" in used_names:
                    next_num += 1
                name = f"{side_tag}{next_num}"
                next_num += 1
            used_names.add(name)

            zones.append(RemovalZone(
                id=uid or f"{side}_{idx}",
                name=name,
                kind="FLEX" if is_flex else "CAVITY",
                polygon=list(lpoly.vertices),
                depth_mm=depth_mm,
                side=side,
                is_flex=is_flex,
                uuid=uid,
                enabled=bool(ov.get("enabled", True)),
            ))
            if uid:
                seen_uuids.add(uid)

    return zones
