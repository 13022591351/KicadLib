"""
Configuration for KiCad Cavity, Stiffener & Rigid-Flex 3D visualization and STEP export.

Stored as `<pcb_dir>/viewer2-config.json`.
Geometry lives on KiCad graphic layers (`Flex.Fold`, `F.Cavity`, `B.Cavity`,
`F.Stiffener`, `B.Stiffener`). Parameters are stored in `viewer2-config.json` keyed
by KiCad shape UUID (preserving any extra custom fields added by the user).
"""

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import shutil
import tempfile


def _finite_float(val, default: float, lo: float | None = None, hi: float | None = None) -> float:
    try:
        if isinstance(val, bool):
            return default
        v = float(val)
        if not math.isfinite(v):
            return default
    except (TypeError, ValueError, OverflowError):
        return default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _safe_int(val, default: int, lo: int | None = None, hi: int | None = None) -> int:
    try:
        if isinstance(val, bool):
            return default
        if isinstance(val, float) and not math.isfinite(val):
            return default
        v = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _safe_bool(val, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if not math.isfinite(val):
            return default
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        return default
    return bool(val)


def _safe_str(val, default: str) -> str:
    if val is None:
        return default
    s = str(val).strip()
    return s if s else default


def _safe_layer_str(data: dict, key: str, default: str) -> str:
    """Read a configured layer name; preserves explicit empty string '' (disabled)."""
    if key not in data or data[key] is None:
        return default
    return str(data[key]).strip()


def _sanitize_json_value(val):
    """Recursively strip non-finite floats so json.dumps(..., allow_nan=False) always succeeds."""
    if isinstance(val, bool) or val is None or isinstance(val, (int, str)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, dict):
        return {str(k): _sanitize_json_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_sanitize_json_value(v) for v in val]
    return str(val)


# Canonical layer aliases (resolved dynamically via board layer table; never hardcoded
# to User.1/User.2 to avoid colliding with Export-Toolkit's Fab.VCut / Fab.EdgeCuts).
DEFAULT_MARKER_LAYER = "Flex.Fold"
DEFAULT_CAVITY_LAYER_TOP = "F.Cavity"
DEFAULT_CAVITY_LAYER_BOTTOM = "B.Cavity"
DEFAULT_STIFFENER_LAYER_TOP = "F.Stiffener"
DEFAULT_STIFFENER_LAYER_BOTTOM = "B.Stiffener"


CONFIG_FILENAME = "viewer2-config.json"


@dataclass
class Viewer2Config:
    """Configuration for Cavity, Stiffener & Rigid-Flex 3D visualization and STEP export."""
    board_thickness: float = 1.6  # mm (overridden from board stackup / thickness)

    # Layer aliases (resolved dynamically via board layer table)
    marker_layer: str = DEFAULT_MARKER_LAYER
    cavity_layer_top: str = DEFAULT_CAVITY_LAYER_TOP
    cavity_layer_bottom: str = DEFAULT_CAVITY_LAYER_BOTTOM
    stiffener_layer_top: str = DEFAULT_STIFFENER_LAYER_TOP
    stiffener_layer_bottom: str = DEFAULT_STIFFENER_LAYER_BOTTOM

    # Visualization & STEP export preferences
    show_3d_models: bool = True
    show_dnp_models: bool = False
    show_unspecified_models: bool = True
    show_copper_zones: bool = True
    step_drill_origin: bool = False
    board_opacity: float = 1.0          # 0.0..1.0 (Board FR4/PI substrate transparency)
    models_opacity: float = 1.0         # 0.0..1.0 (3D component models transparency)
    display_style: str = "shaded"       # "shaded" | "shaded_edges" | "hlr" | "wireframe"
    background_theme: str = "light"     # "light" (KiCad 3D Viewer gradient) | "dark" (Dark Studio)

    # Validation & mesh quality (advanced parameters editable via viewer2-config.json)
    min_bend_radius_factor: float = 6.0
    bend_subdivisions: int = 16

    # Optional per-layer stackup overrides
    stackup_overrides: dict = field(default_factory=dict)

    # Controlled-depth cavity parameters keyed by KiCad shape UUID (`F.Cavity` / `B.Cavity`).
    # Entry: {"name": str, "side": "top"|"bottom", "depth_mm": float, "is_flex": bool, "enabled": bool}
    cavities: dict = field(default_factory=dict)

    # Per-region stiffener parameters keyed by KiCad shape UUID (`F.Stiffener` / `B.Stiffener`).
    # Entry: {"name": str, "side": "top"|"bottom", "thickness_mm": float, "enabled": bool}
    stiffeners: dict = field(default_factory=dict)

    # Bend parameters keyed by `Flex.Fold` shape UUID.
    # Entry: {"name": str, "angle_degrees": float}
    folds: dict = field(default_factory=dict)

    # Manually attached external STEP/WRL mechanical models (enclosures, brackets, heatsinks, etc.)
    # Entry: {"id": str, "name": str, "path": str, "enabled": bool, "opacity": float,
    #         "offset": [x, y, z], "rotate": [rx, ry, rz], "scale": float}
    external_models: list = field(default_factory=list)
    extra_fields: dict = field(default_factory=dict)

    def get_cavity_params(self, uuid: str = "", index: int = -1, side: str = "") -> dict | None:
        if uuid and uuid in self.cavities and isinstance(self.cavities[uuid], dict):
            return self.cavities[uuid]
        if side and index >= 0:
            key = f"{side}_{index}"
            if key in self.cavities and isinstance(self.cavities[key], dict):
                return self.cavities[key]
        return None

    def set_cavity_params(
        self,
        key: str,
        *,
        side: str,
        name: str = "",
        depth_mm: float = 0.5,
        is_flex: bool = False,
        enabled: bool = True,
    ) -> None:
        """Update a cavity entry while preserving any user-defined custom JSON keys."""
        if not key:
            return
        entry = dict(self.cavities.get(key) or {}) if isinstance(self.cavities.get(key), dict) else {}
        if name:
            entry["name"] = name
        entry["side"] = "bottom" if str(side).strip().lower() == "bottom" else "top"
        entry["depth_mm"] = round(_finite_float(depth_mm, 0.5, lo=0.01, hi=100.0), 4)
        entry["is_flex"] = _safe_bool(is_flex, False)
        entry["enabled"] = _safe_bool(enabled, True)
        self.cavities[key] = entry

    def get_stiffener_params(
        self, uuid: str = "", index: int = -1, side: str = "", name: str = ""
    ) -> dict | None:
        if uuid and uuid in self.stiffeners and isinstance(self.stiffeners[uuid], dict):
            return self.stiffeners[uuid]
        if side and index >= 0:
            key = f"{side}_{index}"
            if key in self.stiffeners and isinstance(self.stiffeners[key], dict):
                return self.stiffeners[key]
        if name and name in self.stiffeners and isinstance(self.stiffeners[name], dict):
            return self.stiffeners[name]
        if name:
            for entry in self.stiffeners.values():
                if isinstance(entry, dict) and entry.get("name") == name:
                    if not side or not entry.get("side") or entry.get("side") == side:
                        return entry
        return None

    def set_stiffener_params(
        self,
        key: str,
        *,
        side: str,
        name: str = "",
        thickness_mm: float = 0.2,
        enabled: bool = True,
    ) -> None:
        """Update a stiffener entry while preserving any user-defined custom JSON keys."""
        if not key:
            return
        entry = dict(self.stiffeners.get(key) or {}) if isinstance(self.stiffeners.get(key), dict) else {}
        if name:
            entry["name"] = name
        entry["side"] = "bottom" if str(side).strip().lower() == "bottom" else "top"
        entry["thickness_mm"] = round(_finite_float(thickness_mm, 0.2, lo=0.01, hi=100.0), 4)
        entry["enabled"] = _safe_bool(enabled, True)
        self.stiffeners[key] = entry

    def get_fold_params(self, uuid: str = "", label: str = "", index: int = -1) -> dict | None:
        if uuid and uuid in self.folds and isinstance(self.folds[uuid], dict):
            return self.folds[uuid]
        if label and label in self.folds and isinstance(self.folds[label], dict):
            return self.folds[label]
        if label:
            for entry in self.folds.values():
                if isinstance(entry, dict) and entry.get("name") == label:
                    return entry
        if index >= 0:
            idx_key = str(index)
            if idx_key in self.folds and isinstance(self.folds[idx_key], dict):
                return self.folds[idx_key]
        return None

    def set_fold_params(self, key: str, angle_degrees: float, name: str = "") -> None:
        if not key:
            return
        entry = dict(self.folds.get(key) or {}) if isinstance(self.folds.get(key), dict) else {}
        entry["angle_degrees"] = round(_finite_float(angle_degrees, 0.0, lo=-360.0, hi=360.0), 2)
        if name:
            entry["name"] = name
        self.folds[key] = entry

    def to_dict(self) -> dict:
        data = _sanitize_json_value(self.extra_fields) if isinstance(self.extra_fields, dict) else {}
        data.update({
            "schema_version": 2,
            "board_thickness": round(_finite_float(self.board_thickness, 1.6, 0.01, 100.0), 4),
            "marker_layer": self.marker_layer,
            "cavity_layer_top": self.cavity_layer_top,
            "cavity_layer_bottom": self.cavity_layer_bottom,
            "stiffener_layer_top": self.stiffener_layer_top,
            "stiffener_layer_bottom": self.stiffener_layer_bottom,
            "show_3d_models": bool(self.show_3d_models),
            "show_dnp_models": bool(self.show_dnp_models),
            "show_unspecified_models": bool(self.show_unspecified_models),
            "show_copper_zones": bool(self.show_copper_zones),
            "step_drill_origin": bool(self.step_drill_origin),
            "board_opacity": round(_finite_float(self.board_opacity, 1.0, 0.0, 1.0), 3),
            "models_opacity": round(_finite_float(self.models_opacity, 1.0, 0.0, 1.0), 3),
            "display_style": self.display_style if self.display_style in ("shaded", "shaded_edges", "hlr", "wireframe") else "shaded",
            "background_theme": self.background_theme if self.background_theme in ("light", "dark") else "light",
            "min_bend_radius_factor": _finite_float(self.min_bend_radius_factor, 6.0, 0.1, 1000.0),
            "bend_subdivisions": _safe_int(self.bend_subdivisions, 16, 1, 64),
        })
        if self.stackup_overrides:
            data["stackup_overrides"] = _sanitize_json_value(self.stackup_overrides)
        else:
            data.pop("stackup_overrides", None)
        if self.cavities:
            data["cavities"] = _sanitize_json_value(self.cavities)
        else:
            data.pop("cavities", None)
        if self.stiffeners:
            data["stiffeners"] = _sanitize_json_value(self.stiffeners)
        else:
            data.pop("stiffeners", None)
        if self.folds:
            data["folds"] = _sanitize_json_value(self.folds)
        else:
            data.pop("folds", None)
        if self.external_models:
            data["external_models"] = _sanitize_json_value(self.external_models)
        else:
            data.pop("external_models", None)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Viewer2Config":
        if not isinstance(data, dict):
            return cls()

        cavities: dict = {}
        raw_cav = data.get("cavities")
        if isinstance(raw_cav, dict):
            for k, v in raw_cav.items():
                if isinstance(v, dict):
                    entry = _sanitize_json_value(dict(v))
                    if "side" in v:
                        entry["side"] = "bottom" if str(v.get("side") or "top").strip().lower() == "bottom" else "top"
                    if "depth_mm" in v:
                        entry["depth_mm"] = round(_finite_float(v.get("depth_mm"), 0.5, lo=0.01, hi=100.0), 4)
                    if "is_flex" in v:
                        entry["is_flex"] = _safe_bool(v.get("is_flex"), False)
                    if "enabled" in v:
                        entry["enabled"] = _safe_bool(v.get("enabled"), True)
                    if "name" in v and v["name"] is not None:
                        entry["name"] = str(v["name"]).strip()
                    cavities[str(k)] = entry

        stiffeners: dict = {}
        raw_stiff = data.get("stiffeners")
        if isinstance(raw_stiff, dict):
            for k, v in raw_stiff.items():
                if isinstance(v, dict):
                    entry = _sanitize_json_value(dict(v))
                    if "side" in v:
                        entry["side"] = "bottom" if str(v.get("side") or "top").strip().lower() == "bottom" else "top"
                    if "thickness_mm" in v:
                        entry["thickness_mm"] = round(_finite_float(v.get("thickness_mm"), 0.2, lo=0.01, hi=100.0), 4)
                    if "enabled" in v:
                        entry["enabled"] = _safe_bool(v.get("enabled"), True)
                    if "name" in v and v["name"] is not None:
                        entry["name"] = str(v["name"]).strip()
                    stiffeners[str(k)] = entry

        folds: dict = {}
        raw_folds = data.get("folds")
        if isinstance(raw_folds, dict):
            for k, v in raw_folds.items():
                if isinstance(v, dict):
                    entry = _sanitize_json_value(dict(v))
                    if "angle_degrees" in v:
                        entry["angle_degrees"] = round(_finite_float(v.get("angle_degrees"), 0.0, lo=-360.0, hi=360.0), 2)
                    if "name" in v and v["name"] is not None:
                        entry["name"] = str(v["name"]).strip()
                    folds[str(k)] = entry

        raw_ov = data.get("stackup_overrides")
        stackup_overrides = _sanitize_json_value(dict(raw_ov)) if isinstance(raw_ov, dict) else {}

        ext_models: list[dict] = []
        used_ext_ids: set[str] = set()
        raw_ext = data.get("external_models")
        if isinstance(raw_ext, list):
            for item in raw_ext:
                if isinstance(item, dict) and item.get("path"):
                    off = item.get("offset")
                    rot = item.get("rotate")
                    off_v = (
                        [_finite_float(off[0], 0.0), _finite_float(off[1], 0.0), _finite_float(off[2], 0.0)]
                        if isinstance(off, (list, tuple)) and len(off) >= 3
                        else [0.0, 0.0, 0.0]
                    )
                    rot_v = (
                        [_finite_float(rot[0], 0.0), _finite_float(rot[1], 0.0), _finite_float(rot[2], 0.0)]
                        if isinstance(rot, (list, tuple)) and len(rot) >= 3
                        else [0.0, 0.0, 0.0]
                    )
                    raw_id = _safe_str(item.get("id"), "")
                    if not raw_id or raw_id in used_ext_ids:
                        idx_num = len(ext_models) + 1
                        while f"ext_{idx_num}" in used_ext_ids:
                            idx_num += 1
                        raw_id = f"ext_{idx_num}"
                    used_ext_ids.add(raw_id)

                    entry = _sanitize_json_value(dict(item))
                    entry.update({
                        "id": raw_id,
                        "name": _safe_str(item.get("name"), Path(str(item["path"])).stem),
                        "path": str(item["path"]),
                        "enabled": _safe_bool(item.get("enabled"), True),
                        "opacity": _finite_float(item.get("opacity", 1.0), 1.0, 0.05, 1.0),
                        "offset": off_v,
                        "rotate": rot_v,
                        "scale": _finite_float(item.get("scale", 1.0), 1.0, 0.001, 10000.0),
                    })
                    ext_models.append(entry)

        known_keys = {
            "schema_version", "board_thickness", "marker_layer",
            "cavity_layer_top", "cavity_layer_bottom",
            "stiffener_layer_top", "stiffener_layer_bottom",
            "show_3d_models", "show_dnp_models", "show_unspecified_models",
            "show_copper_zones", "step_drill_origin",
            "board_opacity", "models_opacity", "display_style", "background_theme",
            "min_bend_radius_factor", "bend_subdivisions",
            "stackup_overrides", "cavities", "stiffeners", "folds", "external_models",
        }
        extra_fields = {k: _sanitize_json_value(v) for k, v in data.items() if k not in known_keys}

        disp = _safe_str(data.get("display_style"), "shaded")
        if disp not in ("shaded", "shaded_edges", "hlr", "wireframe"):
            disp = "shaded"
        bg = _safe_str(data.get("background_theme"), "light")
        if bg not in ("light", "dark"):
            bg = "light"

        return cls(
            board_thickness=_finite_float(data.get("board_thickness", 1.6), 1.6, 0.01, 100.0),
            marker_layer=_safe_layer_str(data, "marker_layer", DEFAULT_MARKER_LAYER),
            cavity_layer_top=_safe_layer_str(data, "cavity_layer_top", DEFAULT_CAVITY_LAYER_TOP),
            cavity_layer_bottom=_safe_layer_str(data, "cavity_layer_bottom", DEFAULT_CAVITY_LAYER_BOTTOM),
            stiffener_layer_top=_safe_layer_str(data, "stiffener_layer_top", DEFAULT_STIFFENER_LAYER_TOP),
            stiffener_layer_bottom=_safe_layer_str(data, "stiffener_layer_bottom", DEFAULT_STIFFENER_LAYER_BOTTOM),
            show_3d_models=_safe_bool(data.get("show_3d_models"), True),
            show_dnp_models=_safe_bool(data.get("show_dnp_models"), False),
            show_unspecified_models=_safe_bool(data.get("show_unspecified_models"), True),
            show_copper_zones=_safe_bool(data.get("show_copper_zones"), True),
            step_drill_origin=_safe_bool(data.get("step_drill_origin"), False),
            board_opacity=_finite_float(data.get("board_opacity", 1.0), 1.0, 0.0, 1.0),
            models_opacity=_finite_float(data.get("models_opacity", 1.0), 1.0, 0.0, 1.0),
            display_style=disp,
            background_theme=bg,
            min_bend_radius_factor=_finite_float(data.get("min_bend_radius_factor", 6.0), 6.0, 0.1, 1000.0),
            bend_subdivisions=_safe_int(data.get("bend_subdivisions", 16), 16, 1, 64),
            stackup_overrides=stackup_overrides,
            cavities=cavities,
            stiffeners=stiffeners,
            folds=folds,
            external_models=ext_models,
            extra_fields=extra_fields,
        )

    def save(self, filepath: Path | str) -> None:
        """Atomically save config JSON via temp file + fsync + os.replace."""
        filepath = Path(filepath)
        filepath.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), indent=2, ensure_ascii=False, allow_nan=False)
        fd, tmp_name = tempfile.mkstemp(prefix=".viewer2_config_", suffix=".tmp", dir=str(filepath.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, str(filepath))
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @classmethod
    def load(cls, filepath: Path | str) -> "Viewer2Config":
        filepath = Path(filepath)
        if not filepath.exists():
            return cls()
        try:
            with open(filepath, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            return cls.from_dict(data)
        except (OSError, json.JSONDecodeError, ValueError, TypeError, OverflowError) as exc:
            print(f"Warning: Failed to load config {filepath} ({exc}); falling back to defaults.")
            try:
                if filepath.exists() and filepath.stat().st_size > 0:
                    backup = filepath.with_suffix(filepath.suffix + ".corrupt")
                    shutil.copy2(str(filepath), str(backup))
            except OSError:
                pass
            return cls()

    @staticmethod
    def config_path_for_pcb(pcb_filepath: Path | str) -> Path:
        """Return `<pcb_dir>/viewer2-config.json`."""
        return Path(pcb_filepath).parent / CONFIG_FILENAME

    @classmethod
    def load_for_pcb(cls, pcb_filepath: Path | str) -> "Viewer2Config":
        return cls.load(cls.config_path_for_pcb(pcb_filepath))

    def save_for_pcb(self, pcb_filepath: Path | str) -> None:
        self.save(self.config_path_for_pcb(pcb_filepath))
