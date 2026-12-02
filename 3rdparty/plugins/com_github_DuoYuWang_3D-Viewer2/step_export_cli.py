#!/usr/bin/env python3
"""
Command-line & subprocess STEP AP214 exporter for KiCad Flex / Rigid-Flex PCBs.

Runs in an isolated external Python process so OCP (OCCT 8.x) never collides with
KiCad's in-process OCCT 7.x libraries.

Usage:
    python3 step_export_cli.py <input.kicad_pcb> <output.step> [options]
"""

import argparse
import json
import math
import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

from config import Viewer2Config, DEFAULT_MARKER_LAYER, _safe_bool
from geometry import extract_geometry
from kicad_parser import KiCadPCB
from markers import FoldMarker, detect_fold_markers
from stackup import BoardStackup, extract_removal_zones
from stiffener import extract_stiffeners
from step_export import is_step_export_available, export_pcb_assembly_step


def _load_markers_from_state(state: dict) -> list[FoldMarker]:
    """Reconstruct and validate FoldMarker list from viewer live state JSON."""
    markers = []
    for m in state.get("markers", []) or []:
        if not isinstance(m, dict):
            continue
        try:
            la_s = (float(m["line_a_start"][0]), float(m["line_a_start"][1]))
            la_e = (float(m["line_a_end"][0]), float(m["line_a_end"][1]))
            lb_s = (float(m["line_b_start"][0]), float(m["line_b_start"][1]))
            lb_e = (float(m["line_b_end"][0]), float(m["line_b_end"][1]))
            ang = float(m["angle_degrees"])
            zw = float(m["zone_width"])
            ax_raw = (float(m["axis"][0]), float(m["axis"][1]))
            ctr = (float(m["center"][0]), float(m["center"][1]))
        except (KeyError, IndexError, TypeError, ValueError):
            continue

        coords = (*la_s, *la_e, *lb_s, *lb_e, ang, zw, *ax_raw, *ctr)
        if not all(math.isfinite(v) for v in coords) or zw <= 1e-6:
            continue

        alen = math.hypot(ax_raw[0], ax_raw[1])
        if not math.isfinite(alen) or alen < 1e-9:
            continue
        axis_norm = (ax_raw[0] / alen, ax_raw[1] / alen)

        rad_ang = abs(math.radians(ang))
        raw_rad = m.get("radius")
        try:
            rad_val = float(raw_rad) if raw_rad is not None else float("nan")
        except (TypeError, ValueError):
            rad_val = float("nan")
        if not math.isfinite(rad_val) or rad_val <= 0.0:
            rad_val = (zw / rad_ang) if rad_ang > 1e-6 else float("inf")

        markers.append(FoldMarker(
            line_a_start=la_s,
            line_a_end=la_e,
            line_b_start=lb_s,
            line_b_end=lb_e,
            angle_degrees=ang,
            zone_width=zw,
            radius=rad_val,
            axis=axis_norm,
            center=ctr,
            label=str(m.get("label", "")),
            uuid=str(m.get("uuid", "")),
        ))
    return markers


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export KiCad Rigid-Flex PCB + native 3D STEP components to STEP AP214",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("input", help="Input KiCad PCB file (.kicad_pcb)")
    parser.add_argument("output", help="Output STEP file (.step)")
    parser.add_argument("--state-json", type=str, default=None,
                        help="Optional JSON file with live viewer state (angles, config, toggles)")
    parser.add_argument("--profile", choices=("lite", "full"), default="lite",
                        help="Export preset: 'lite' (board + stiffeners + 3D models) or 'full' (+ pads, traces, copper pours)")
    parser.add_argument("--flat", dest="flat", action="store_true", default=None,
                        help="Export flat (unbent) board")
    parser.add_argument("--no-flat", dest="flat", action="store_false",
                        help="Export bent board")
    parser.add_argument("--subdivisions", type=int, default=None,
                        help="Bend zone subdivisions (default: from config or 16)")
    parser.add_argument("--traces", dest="traces", action="store_true", default=None,
                        help="Include copper traces")
    parser.add_argument("--no-traces", dest="traces", action="store_false",
                        help="Exclude copper traces")
    parser.add_argument("--pads", dest="pads", action="store_true", default=None,
                        help="Include pads")
    parser.add_argument("--no-pads", dest="pads", action="store_false",
                        help="Exclude pads")
    parser.add_argument("--copper-pours", dest="copper_pours", action="store_true", default=None,
                        help="Include filled copper pours")
    parser.add_argument("--no-copper-pours", dest="copper_pours", action="store_false",
                        help="Exclude filled copper pours")
    parser.add_argument("--3d-models", dest="models_3d", action="store_true", default=None,
                        help="Include native B-Rep 3D STEP component models")
    parser.add_argument("--no-3d-models", dest="models_3d", action="store_false",
                        help="Exclude 3D component models")
    parser.add_argument("--dnp", dest="include_dnp", action="store_true", default=None,
                        help="Include 3D models for DNP footprints")
    parser.add_argument("--no-dnp", dest="include_dnp", action="store_false",
                        help="Exclude 3D models for DNP footprints")
    parser.add_argument("--unspecified", dest="include_unspecified", action="store_true", default=None,
                        help="Include 3D models for footprints with Unspecified/Other placement type")
    parser.add_argument("--no-unspecified", dest="include_unspecified", action="store_false",
                        help="Exclude 3D models for footprints with Unspecified/Other placement type")
    parser.add_argument("--drill-origin", dest="drill_origin", action="store_true", default=None,
                        help="Use PCB drill/place file origin (aux_axis_origin) as STEP (0, 0)")
    parser.add_argument("--sheet-origin", dest="drill_origin", action="store_false",
                        help="Use KiCad sheet origin (0, 0) as STEP (0, 0)")
    parser.add_argument("--stiffeners", dest="stiffeners", action="store_true", default=None,
                        help="Include external stiffeners")
    parser.add_argument("--no-stiffeners", dest="stiffeners", action="store_false",
                        help="Exclude external stiffeners")
    parser.add_argument("--marker-layer", type=str, default=None,
                        help="Layer containing fold markers (default: from config or Flex.Fold)")
    return parser


def resolve_cli_export_options(
    args: argparse.Namespace,
    state: dict | None,
    config: Viewer2Config,
) -> dict:
    """
    Resolve STEP export flags using strict 3-tier precedence:
      1. Explicit CLI flag (`args.X is not None`)
      2. `--state-json` live GUI state (`key in state`)
      3. Project `viewer2-config.json` + `--profile` defaults
    """
    st = state if isinstance(state, dict) else {}
    is_full_profile = (args.profile == "full")

    def _pick(cli_val, state_key: str, fallback: bool) -> bool:
        if cli_val is not None:
            return bool(cli_val)
        if state_key in st:
            return _safe_bool(st[state_key], fallback)
        return bool(fallback)

    is_flat = _pick(args.flat, "flat", False)
    include_3d_models = _pick(args.models_3d, "include_3d_models", bool(config.show_3d_models))
    include_dnp_models = _pick(args.include_dnp, "include_dnp_models", bool(config.show_dnp_models))
    include_unspecified_models = _pick(
        args.include_unspecified, "include_unspecified_models", bool(config.show_unspecified_models)
    )
    include_stiffeners = _pick(args.stiffeners, "include_stiffeners", True)
    include_traces = _pick(args.traces, "include_traces", is_full_profile)
    include_pads = _pick(args.pads, "include_pads", is_full_profile)
    include_copper_pours = _pick(
        args.copper_pours, "include_copper_pours", is_full_profile and bool(config.show_copper_zones)
    )
    use_drill_origin = _pick(args.drill_origin, "use_drill_origin", bool(config.step_drill_origin))

    return {
        "apply_bend": not is_flat,
        "include_3d_models": include_3d_models,
        "include_dnp_models": include_dnp_models,
        "include_unspecified_models": include_unspecified_models,
        "include_stiffeners": include_stiffeners,
        "include_traces": include_traces,
        "include_pads": include_pads,
        "include_copper_pours": include_copper_pours,
        "use_drill_origin": use_drill_origin,
    }


def main():
    parser = build_arg_parser()
    args = parser.parse_args()

    if not is_step_export_available():
        print("ERROR: STEP export requires OCP (cadquery-ocp) in external Python.", flush=True)
        sys.exit(1)

    if not os.path.exists(args.input):
        print(f"ERROR: Input PCB file not found: {args.input}", flush=True)
        sys.exit(1)

    state = {}
    if args.state_json:
        if not os.path.exists(args.state_json):
            print(f"ERROR: State JSON file not found: {args.state_json}", flush=True)
            sys.exit(1)
        with open(args.state_json, "r", encoding="utf-8-sig") as f:
            loaded_state = json.load(f)
            if isinstance(loaded_state, dict):
                state = loaded_state

    print(f"[1/4] Loading PCB: {os.path.basename(args.input)}", flush=True)
    try:
        pcb = KiCadPCB.load(args.input)
        geom = extract_geometry(pcb)
        pcb_dir = os.path.dirname(os.path.abspath(args.input))

        config = (
            Viewer2Config.from_dict(state["config"])
            if isinstance(state.get("config"), dict)
            else Viewer2Config.load_for_pcb(args.input)
        )

        board_info = pcb.get_board_info()
        if board_info.thickness > 0:
            config.board_thickness = board_info.thickness

        if args.subdivisions is not None:
            config.bend_subdivisions = args.subdivisions
        raw_subdiv = config.bend_subdivisions if config.bend_subdivisions is not None else 16
        subdivisions = max(1, min(64, int(raw_subdiv)))

        if args.marker_layer is not None:
            config.marker_layer = args.marker_layer
        marker_layer = config.marker_layer if config.marker_layer is not None else DEFAULT_MARKER_LAYER

        opts = resolve_cli_export_options(args, state, config)
        apply_bend = opts["apply_bend"]
        origin_xy = geom.aux_axis_origin if opts["use_drill_origin"] else (0.0, 0.0)

        if not apply_bend:
            markers = []
        elif "markers" in state:
            markers = _load_markers_from_state(state)
        elif not marker_layer:
            markers = []
        else:
            markers = detect_fold_markers(pcb, layer=marker_layer)
            for i, m in enumerate(markers):
                params = config.get_fold_params(uuid=m.uuid, label=m.label, index=i)
                if params and "angle_degrees" in params:
                    ang = float(params["angle_degrees"])
                    if math.isfinite(ang):
                        m.angle_degrees = ang
                        rad = abs(math.radians(ang))
                        m.radius = m.zone_width / rad if rad > 1e-6 else float("inf")
                    if params.get("name"):
                        m.label = str(params["name"])

        stackup = BoardStackup.from_pcb(pcb, config)
        removal_zones = extract_removal_zones(pcb, stackup, config)
        all_stiffeners = extract_stiffeners(pcb, config) if opts["include_stiffeners"] else []
        stiffeners = [s for s in all_stiffeners if getattr(s, "enabled", True)] or None
        ext_models = [m for m in (config.external_models or []) if isinstance(m, dict) and m.get("enabled", True)]

        print(
            f"[2/4] Stackup: {len(stackup.copper_layers)}L ({stackup.total_thickness:.2f}mm), "
            f"Cavities: {len(removal_zones)}, Folds: {len(markers)}, Subdiv: {subdivisions}",
            flush=True,
        )

        success = export_pcb_assembly_step(
            board_geometry=geom,
            filename=args.output,
            markers=markers,
            stackup=stackup,
            removal_zones=removal_zones,
            stiffeners=stiffeners,
            num_bend_subdivisions=subdivisions,
            apply_bend=apply_bend,
            include_traces=opts["include_traces"],
            include_pads=opts["include_pads"],
            include_copper_zones=opts["include_copper_pours"],
            include_3d_models=opts["include_3d_models"],
            pcb_dir=pcb_dir,
            pcb=pcb,
            assembly_name=os.path.splitext(os.path.basename(args.input))[0],
            external_models=ext_models,
            include_dnp_models=opts["include_dnp_models"],
            include_unspecified_models=opts["include_unspecified_models"],
            origin_xy=origin_xy,
        )

        if success and os.path.exists(args.output):
            size = os.path.getsize(args.output)
            print(f"[4/4] SUCCESS: {args.output} ({size:,} bytes)", flush=True)
            sys.exit(0)
        else:
            print("ERROR: STEP export failed.", flush=True)
            sys.exit(1)

    except Exception as e:
        print(f"ERROR: {e}", flush=True)
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
