"""
High-performance 3D Viewer for KiCad Cavities (`F.Cavity` / `B.Cavity`),
Stiffeners (`F.Stiffener` / `B.Stiffener`), Flex / Rigid-Flex (`Flex.Fold`),
and External Mechanical STEP Assemblies.

Visual Engine & Features:
  - Hardware MSAA (8x -> 4x -> 0x) + KiCad 3D Viewer-matched GLSL 120 per-pixel shader
    (soft hemisphere ambient + camera headlight + gentle fill, restrained soldermask sheen,
    satin metallic pads/pins, user KiCad 3D backdrop gradient or Dark Studio)
  - Exact crease-angle smooth vertex normals + vectorized CAD feature edge extraction
  - SolidWorks Display Styles: Shaded | Shaded + Edges | Hidden Lines (HLR) | Wireframe (HLV)
  - Independent back-to-front Depth-Primed Glass transparency channels:
    Board Substrate (0-100%), 3D Components (0-100%), and per-model External STEP (5-100%)
  - Clean 3-tab CAD sidebar (`Flex & Cavity` | `Models` | `View`) + pinned bottom Export bar
  - HiDPI viewport scaling, dynamic Near/Far clipping, true screen-plane panning,
    middle-double-click fit, CAD shortcuts, HUD Orientation Triad, live-updating 3D selection
    highlights, real-time Section View, PNG Snapshot & SolidWorks-grade CAD Measure
"""

import copy
import ctypes
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid as _uuid_mod
import wx
import wx.glcanvas as glcanvas

try:
    import numpy as np
    _NUMPY_AVAILABLE = True
except ImportError:
    np = None
    _NUMPY_AVAILABLE = False


def _is_wx_glcanvas_glx_only() -> bool:
    """
    Return True on Linux when `wx._glcanvas` / `libwx_gtk*u_gl*` is linked against GLX
    without EGL (`eglMakeCurrent`). Used to prevent PyOpenGL from picking `EGLPlatform`
    under Wayland when wxWidgets / XWayland actually creates a GLX context.
    """
    if not sys.platform.startswith("linux"):
        return False
    candidate_libs: list[str] = []
    has_libglx = False
    has_libegl = False
    try:
        try:
            import wx._glcanvas as _wx_glc
            glc_file = getattr(_wx_glc, "__file__", None)
            if glc_file and os.path.isfile(glc_file):
                candidate_libs.append(glc_file)
        except Exception:
            pass
        with open("/proc/self/maps", "r", encoding="utf-8", errors="ignore") as f:
            seen_paths: set[str] = set()
            for line in f:
                parts = line.split()
                if not parts:
                    continue
                path = parts[-1]
                if not path.startswith("/") or path in seen_paths:
                    continue
                seen_paths.add(path)
                base_low = os.path.basename(path).lower()
                if "libglx" in base_low:
                    has_libglx = True
                if base_low.startswith("libegl.so"):
                    has_libegl = True
                if ("wx" in base_low and "_gl" in base_low) or "_glcanvas" in base_low:
                    if os.path.isfile(path) and path not in candidate_libs:
                        candidate_libs.append(path)
    except Exception:
        pass

    found_glx_sym = False
    for lib_path in candidate_libs:
        try:
            with open(lib_path, "rb") as bf:
                blob = bf.read()
            if b"eglMakeCurrent" in blob or b"libEGL.so" in blob:
                return False
            if b"glXMakeCurrent" in blob or b"glXCreateContext" in blob:
                found_glx_sym = True
        except OSError:
            pass

    if found_glx_sym:
        return True
    if has_libglx and not has_libegl:
        return True
    return False


def _configure_linux_pyopengl_platform() -> None:
    """Ensure `PYOPENGL_PLATFORM` matches the active wx/KiCad display backend on Linux."""
    if not sys.platform.startswith("linux") or "PYOPENGL_PLATFORM" in os.environ:
        return
    gdk_backend = os.environ.get("GDK_BACKEND", "").strip().lower()
    has_x11 = bool(os.environ.get("DISPLAY"))
    has_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
    if gdk_backend.startswith("x11") or (has_x11 and not has_wayland):
        os.environ["PYOPENGL_PLATFORM"] = "glx"
        return
    glx_only = _is_wx_glcanvas_glx_only()
    if has_x11 and glx_only:
        os.environ["PYOPENGL_PLATFORM"] = "glx"
    elif has_wayland and not glx_only:
        os.environ["PYOPENGL_PLATFORM"] = "egl"
    elif has_x11:
        os.environ["PYOPENGL_PLATFORM"] = "glx"


_configure_linux_pyopengl_platform()

try:
    from OpenGL.GL import *
    from OpenGL.GLU import *
    OPENGL_AVAILABLE = True
except ImportError:
    OPENGL_AVAILABLE = False

try:
    from .mesh import (
        Mesh,
        create_board_geometry_mesh,
        build_highlight_polylines,
        compute_smooth_normals_and_feature_edges,
    )
    from .geometry import BoardGeometry, extract_geometry
    from .markers import detect_fold_markers
    from .config import (
        Viewer2Config,
        DEFAULT_MARKER_LAYER,
        DEFAULT_CAVITY_LAYER_TOP,
        DEFAULT_CAVITY_LAYER_BOTTOM,
        DEFAULT_STIFFENER_LAYER_TOP,
        DEFAULT_STIFFENER_LAYER_BOTTOM,
    )
    from .kicad_parser import KiCadPCB
    from .stiffener import StiffenerRegion, extract_stiffeners
    from .stackup import BoardStackup, RemovalZone, extract_removal_zones
    from .validation import validate_design, get_fold_radius_status
    from .model_loader import (
        _find_external_python,
        expand_kicad_vars,
        get_sanitized_subprocess_env,
        preload_step_models,
        load_model,
    )
    from .cad_measure import MeasureScene, PickEntity, MeasureResult, describe_single_entity, measure_entities
except ImportError:
    from mesh import (
        Mesh,
        create_board_geometry_mesh,
        build_highlight_polylines,
        compute_smooth_normals_and_feature_edges,
    )
    from geometry import BoardGeometry, extract_geometry
    from markers import detect_fold_markers
    from config import (
        Viewer2Config,
        DEFAULT_MARKER_LAYER,
        DEFAULT_CAVITY_LAYER_TOP,
        DEFAULT_CAVITY_LAYER_BOTTOM,
        DEFAULT_STIFFENER_LAYER_TOP,
        DEFAULT_STIFFENER_LAYER_BOTTOM,
    )
    from kicad_parser import KiCadPCB
    from stiffener import StiffenerRegion, extract_stiffeners
    from stackup import BoardStackup, RemovalZone, extract_removal_zones
    from validation import validate_design, get_fold_radius_status
    from model_loader import (
        _find_external_python,
        expand_kicad_vars,
        get_sanitized_subprocess_env,
        preload_step_models,
        load_model,
    )
    from cad_measure import MeasureScene, PickEntity, MeasureResult, describe_single_entity, measure_entities


def _call_find_external_python(require_ocp: bool = False):
    try:
        return _find_external_python(require_ocp=require_ocp)
    except TypeError:
        return _find_external_python()


def _call_preload_step_models(step_paths: list[str], cancel_check=None):
    if not step_paths:
        return {}
    if cancel_check is not None:
        try:
            return preload_step_models(step_paths, cancel_check=cancel_check)
        except TypeError:
            pass
    return preload_step_models(step_paths)


def _call_create_board_mesh(snap: dict, cancel_check=None):
    if cancel_check is not None:
        try:
            return create_board_geometry_mesh(**snap, cancel_check=cancel_check)
        except TypeError:
            pass
    return create_board_geometry_mesh(**snap)


_BUILD_LOCK = threading.Lock()

DISPLAY_STYLES = [
    ("shaded", "Shaded"),
    ("shaded_edges", "Shaded + Edges"),
    ("hlr", "Hidden Lines"),
    ("wireframe", "Wireframe"),
]


def _parse_kicad_rgb(raw: str, default: tuple[float, float, float]) -> tuple[float, float, float]:
    """Parse KiCad `rgb(r, g, b)` or `rgba(r, g, b, a)` string into normalized 0..1 RGB."""
    try:
        s = str(raw).strip()
        if s.startswith("rgb"):
            inner = s[s.index("(") + 1 : s.index(")")]
            parts = [float(x.strip()) for x in inner.split(",")]
            if len(parts) >= 3:
                return (
                    max(0.0, min(1.0, parts[0] / 255.0)),
                    max(0.0, min(1.0, parts[1] / 255.0)),
                    max(0.0, min(1.0, parts[2] / 255.0)),
                )
    except Exception:
        pass
    return default


def _load_kicad_3d_backdrop() -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """
    Read the user's actual KiCad 3D Viewer backdrop gradient (`background_top`, `background_bottom`)
    from KiCad's per-OS config directory (`colors/user.json`), falling back to KiCad 10 defaults.
    """
    default_top = (204 / 255.0, 204 / 255.0, 230 / 255.0)
    default_bot = (102 / 255.0, 102 / 255.0, 128 / 255.0)

    config_roots: list[Path] = []
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            config_roots.append(Path(appdata) / "kicad")
    elif sys.platform == "darwin":
        config_roots.append(Path.home() / "Library" / "Preferences" / "kicad")
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
    if xdg_cfg:
        config_roots.append(Path(xdg_cfg) / "kicad")
    config_roots.append(Path.home() / ".config" / "kicad")

    for base in config_roots:
        for ver in ("10.99", "10.0", "9.99", "9.0", "8.0", "7.0"):
            p = base / ver / "colors" / "user.json"
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    v3d = data.get("3d_viewer") or {}
                    top_c = _parse_kicad_rgb(v3d.get("background_top", ""), default_top)
                    bot_c = _parse_kicad_rgb(v3d.get("background_bottom", ""), default_bot)
                    return top_c, bot_c
                except Exception:
                    pass
    return default_top, default_bot


_KICAD_BG_TOP, _KICAD_BG_BOT = _load_kicad_3d_backdrop()


# =============================================================================
# Clean KiCad 3D Viewer-Matched OpenGL Shader (Natural, Balanced, Non-Overcooked)
# =============================================================================

_STUDIO_VERT_SRC = """#version 120
varying vec3 v_pos_eye;
varying vec3 v_normal_eye;
varying vec3 v_world_pos;
varying vec3 v_color;

void main() {
    v_world_pos = gl_Vertex.xyz;
    vec4 eye_pos = gl_ModelViewMatrix * gl_Vertex;
    v_pos_eye = eye_pos.xyz;
    v_normal_eye = normalize(gl_NormalMatrix * gl_Normal);
    v_color = gl_Color.rgb;
    gl_Position = ftransform();
}
"""

_STUDIO_FRAG_SRC = """#version 120
varying vec3 v_pos_eye;
varying vec3 v_normal_eye;
varying vec3 v_world_pos;
varying vec3 v_color;

uniform float u_alpha;
uniform int u_mat_mode;       // 0=copper/pads/stiffeners, 1=board substrate, 2=3D models/STEP
uniform int u_is_ortho;       // 1=orthographic, 0=perspective
uniform int u_clip_enabled;
uniform vec4 u_clip_plane;

void main() {
    if (u_clip_enabled != 0) {
        if (dot(v_world_pos, u_clip_plane.xyz) + u_clip_plane.w < 0.0) {
            discard;
        }
    }

    vec3 V = (u_is_ortho != 0) ? vec3(0.0, 0.0, 1.0) : normalize(-v_pos_eye);
    vec3 N = normalize(v_normal_eye);
    if (dot(N, V) < 0.0) {
        N = -N;
    }

    vec3 base = v_color;
    float shininess = 32.0;
    float spec_strength = 0.22;
    vec3 spec_tint = vec3(1.0);

    if (u_mat_mode == 0) {
        // Satin ENIG gold pads & copper tracks (KiCad 3D style)
        shininess = 48.0;
        spec_strength = 0.36;
        spec_tint = mix(vec3(1.0), base, 0.45);
    } else if (u_mat_mode == 1) {
        // Natural KiCad PCB soldermask / FR4 / PI (clean, restrained sheen — no harsh glare)
        shininess = 28.0;
        spec_strength = 0.16;
    } else {
        // 3D components & STEP models (clean natural CAD shading)
        float mx = max(base.r, max(base.g, base.b));
        float mn = min(base.r, min(base.g, base.b));
        float lum = dot(base, vec3(0.299, 0.587, 0.114));
        if ((mx - mn) < 0.08 && lum > 0.50) {
            // Metal shells & tinned pins
            shininess = 52.0;
            spec_strength = 0.34;
        } else {
            shininess = 26.0;
            spec_strength = 0.18;
        }
    }

    // Clean KiCad OpenGL 3D Viewer lighting: soft ambient + camera headlight + gentle fill
    float hemi = 0.5 + 0.5 * N.y;
    vec3 ambient = base * mix(0.32, 0.42, hemi);

    vec3 L1 = normalize(vec3(0.28, 0.36, 0.89));
    float NdotL1 = max(dot(N, L1), 0.0);
    vec3 H1 = normalize(L1 + V);
    float spec1 = pow(max(dot(N, H1), 0.0), shininess);

    vec3 L2 = normalize(vec3(-0.55, -0.25, 0.80));
    float NdotL2 = max(dot(N, L2), 0.0);

    vec3 color = ambient
        + base * (0.60 * NdotL1 + 0.16 * NdotL2)
        + spec_tint * (spec_strength * spec1);

    color = clamp(color, 0.0, 1.0);
    gl_FragColor = vec4(color, u_alpha);
}
"""


def _compile_studio_shader() -> dict | None:
    """Compile the KiCad-matched GLSL 120 lighting shader; returns program + uniform locations or None."""
    try:
        vs = glCreateShader(GL_VERTEX_SHADER)
        glShaderSource(vs, _STUDIO_VERT_SRC)
        glCompileShader(vs)
        if not glGetShaderiv(vs, GL_COMPILE_STATUS):
            glDeleteShader(vs)
            return None

        fs = glCreateShader(GL_FRAGMENT_SHADER)
        glShaderSource(fs, _STUDIO_FRAG_SRC)
        glCompileShader(fs)
        if not glGetShaderiv(fs, GL_COMPILE_STATUS):
            glDeleteShader(vs)
            glDeleteShader(fs)
            return None

        prog = glCreateProgram()
        glAttachShader(prog, vs)
        glAttachShader(prog, fs)
        glLinkProgram(prog)
        glDeleteShader(vs)
        glDeleteShader(fs)
        if not glGetProgramiv(prog, GL_LINK_STATUS):
            glDeleteProgram(prog)
            return None

        return {
            "program": int(prog),
            "u_alpha": glGetUniformLocation(prog, "u_alpha"),
            "u_mat_mode": glGetUniformLocation(prog, "u_mat_mode"),
            "u_is_ortho": glGetUniformLocation(prog, "u_is_ortho"),
            "u_clip_enabled": glGetUniformLocation(prog, "u_clip_enabled"),
            "u_clip_plane": glGetUniformLocation(prog, "u_clip_plane"),
        }
    except Exception:
        return None


def get_opengl_install_instructions() -> str:
    pkgs: list[str] = []
    if not _NUMPY_AVAILABLE:
        pkgs.append("numpy")
    if not OPENGL_AVAILABLE:
        pkgs.append("PyOpenGL PyOpenGL_accelerate" if sys.platform == "win32" else "PyOpenGL")
    pkg_str = " ".join(pkgs) or "numpy PyOpenGL"
    missing = " and ".join(
        name for name, ok in (("numpy", _NUMPY_AVAILABLE), ("PyOpenGL", OPENGL_AVAILABLE)) if not ok
    ) or "PyOpenGL"
    return (
        f"{missing} is required by 3D-Viewer2 but not installed in this Python environment.\n\n"
        f'    "{sys.executable}" -m pip install {pkg_str}\n\n'
        "Then restart KiCad."
    )


def check_opengl_available() -> bool:
    if not OPENGL_AVAILABLE or not _NUMPY_AVAILABLE:
        missing = " / ".join(
            name for name, ok in (("numpy", _NUMPY_AVAILABLE), ("PyOpenGL", OPENGL_AVAILABLE)) if not ok
        )
        wx.MessageBox(
            get_opengl_install_instructions(),
            f"Missing Dependency: {missing}",
            wx.OK | wx.ICON_ERROR,
        )
        return False
    return True


def _esc_mnemonic(text: str) -> str:
    """Escape `&` as `&&` for wx controls whose labels parse mnemonics (such as StaticBox)."""
    return str(text).replace("&", "&&")


def _is_live_pcb_modified(pcb_filepath: str | None) -> bool:
    """Return True if the open board in KiCad matches `pcb_filepath` and has unsaved edits."""
    if not pcb_filepath or "pcbnew" not in sys.modules:
        return False
    try:
        import pcbnew
        board = pcbnew.GetBoard()
        if board is None:
            return False
        open_path = board.GetFileName() or ""
        if open_path and os.path.realpath(open_path) == os.path.realpath(pcb_filepath):
            return bool(board.IsModified())
    except Exception:
        pass
    return False


def select_pcb_item_by_uuid(pcb_filepath: str | None, target_uuid: str) -> bool:
    """Select and focus a `PCB_SHAPE` in the live KiCad PCB Editor by KiCad UUID."""
    if not target_uuid:
        return False
    try:
        import pcbnew
    except Exception:
        return False

    try:
        board = pcbnew.GetBoard()
        if board is None:
            return False
        if pcb_filepath:
            open_path = board.GetFileName() or ""
            if open_path and os.path.realpath(open_path) != os.path.realpath(pcb_filepath):
                return False

        target = None
        for item in board.GetDrawings():
            uid = item.m_Uuid.AsString() if hasattr(item, "m_Uuid") else ""
            if uid == target_uuid:
                target = item
                break
        if target is None:
            return False

        try:
            for sel_item in list(pcbnew.GetCurrentSelection()):
                sel_item.ClearSelected()
        except Exception:
            pass
        for item in board.GetDrawings():
            item.ClearSelected()
        for fp in board.GetFootprints():
            fp.ClearSelected()
        for trk in board.GetTracks():
            trk.ClearSelected()
        for zn in board.Zones():
            zn.ClearSelected()

        target.SetSelected()
        try:
            pcbnew.FocusOnItem(target, target.GetLayer())
        except Exception:
            try:
                pcbnew.FocusOnItem(target)
            except Exception:
                pass
        try:
            pcbnew.UpdateUserInterface()
        except Exception:
            pass
        pcbnew.Refresh()
        return True
    except Exception:
        return False


def _pack_cad_edge_list(edge_list) -> "np.ndarray | None":
    """Convert list of ((x0,y0,z0), (x1,y1,z1)) analytical CAD edges into (2E, 3) float32 array."""
    if not _NUMPY_AVAILABLE or not edge_list:
        return None
    arr = np.asarray(edge_list, dtype=np.float32).reshape(-1, 3)
    return np.ascontiguousarray(arr, dtype=np.float32) if len(arr) >= 2 else None


def _prepare_gl_group(
    pos: "np.ndarray | None",
    nrm: "np.ndarray | None",
    rgb: "np.ndarray | None",
    *,
    smooth_angle: float = 35.0,
    feature_angle: float = 24.0,
    compute_smooth: bool = True,
    keep_nonmanifold_edges: bool = True,
    weld_grid: float = 200.0,
    override_edges: "np.ndarray | None" = None,
) -> tuple | None:
    """Precompute smooth crease normals & SolidWorks CAD feature edges off the UI thread."""
    if pos is None or len(pos) == 0:
        return None
    s_nrm, edges = compute_smooth_normals_and_feature_edges(
        pos, nrm,
        smooth_angle_deg=smooth_angle,
        feature_angle_deg=feature_angle,
        compute_smooth=compute_smooth,
        keep_nonmanifold_edges=keep_nonmanifold_edges,
        weld_grid=weld_grid,
    )
    final_edges = override_edges if override_edges is not None else edges
    return (pos, s_nrm if s_nrm is not None else nrm, rgb, final_edges)


def _euler_yflip_matrix(rotate_deg) -> "np.ndarray":
    """Return 3x3 CAD-to-PCB rotation matrix: `Y_flip @ Rz @ Ry @ Rx`."""
    ax = math.radians(float(rotate_deg[0]))
    ay = math.radians(float(rotate_deg[1]))
    az = math.radians(float(rotate_deg[2]))
    cx, sx = math.cos(ax), math.sin(ax)
    cy, sy = math.cos(ay), math.sin(ay)
    cz, sz = math.cos(az), math.sin(az)

    Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=np.float64)
    Ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=np.float64)
    Rz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    Y_flip = np.diag([1.0, -1.0, 1.0])
    return Y_flip @ Rz @ Ry @ Rx


def _transform_external_model(
    loaded_model,
    offset: list[float],
    rotate_deg: list[float],
    scale: float,
) -> tuple | None:
    """
    Transform a LoadedModel into viewer world coordinates (mm) and compute
    smooth crease normals + CAD feature edges for SolidWorks display styles.
    Returns `(pos, smooth_nrm, rgb, edges)` or None.
    """
    if not _NUMPY_AVAILABLE or loaded_model is None:
        return None
    if loaded_model.vertices_np is None or loaded_model.faces_np is None:
        return None
    if len(loaded_model.vertices_np) == 0 or len(loaded_model.faces_np) == 0:
        return None

    v = loaded_model.vertices_np.astype(np.float64)
    scale_f = float(scale)
    if abs(scale_f - 1.0) > 1e-6:
        v = v * scale_f

    R_tot = _euler_yflip_matrix(rotate_deg)
    off = np.array([float(offset[0]), float(offset[1]), float(offset[2])], dtype=np.float64)
    v_world = (v @ R_tot.T + off).astype(np.float32)

    # Preserve outward triangle winding under orientation-reversing transforms (Y_flip or negative scale)
    f_np = loaded_model.faces_np
    det_sign = float(np.linalg.det(R_tot)) * (-1.0 if scale_f < 0.0 else 1.0)
    if det_sign < 0.0:
        f_np = f_np[:, [0, 2, 1]]

    tris = v_world[f_np]
    fin = np.all(np.isfinite(tris.reshape(-1, 9)), axis=1)
    c_np = loaded_model.colors_np
    if not np.all(fin):
        tris = tris[fin]
        if len(tris) == 0:
            return None
        if c_np is not None and len(c_np) == len(f_np):
            c_np = c_np[fin]

    e1 = tris[:, 1, :] - tris[:, 0, :]
    e2 = tris[:, 2, :] - tris[:, 0, :]
    nrm = np.cross(e1, e2)
    lens = np.linalg.norm(nrm, axis=1, keepdims=True)
    valid = lens > 1e-10
    nrm = np.where(valid, nrm / np.where(valid, lens, 1.0), np.array([0.0, 0.0, 1.0], dtype=np.float32))
    nrm_rep = np.repeat(nrm[:, np.newaxis, :], 3, axis=1)

    if c_np is not None and len(c_np) == len(tris):
        col_arr = c_np.astype(np.float32) * (1.0 / 255.0)
    else:
        col_arr = np.full((len(tris), 3), 0.72, dtype=np.float32)
    col_rep = np.repeat(col_arr[:, np.newaxis, :], 3, axis=1)

    pos_f32 = np.ascontiguousarray(tris.reshape(-1, 3), dtype=np.float32)
    nrm_f32 = np.ascontiguousarray(nrm_rep.reshape(-1, 3), dtype=np.float32)
    rgb_f32 = np.ascontiguousarray(col_rep.reshape(-1, 3), dtype=np.float32)
    return _prepare_gl_group(pos_f32, nrm_f32, rgb_f32, smooth_angle=35.0, feature_angle=24.0, compute_smooth=True)


# =============================================================================
# SolidWorks-Style SO(3) Screen-Space Trackball Rotation Helpers
# =============================================================================

def _euler_xz_matrix(rot_x_deg: float, rot_z_deg: float) -> "np.ndarray":
    """Return 3x3 SO(3) matrix `Rx(rot_x_deg) @ Rz(rot_z_deg)` matching CAD preset views."""
    rx = math.radians(float(rot_x_deg))
    rz = math.radians(float(rot_z_deg))
    cx, sx = math.cos(rx), math.sin(rx)
    cz, sz = math.cos(rz), math.sin(rz)
    return np.array(
        [
            [cz, -sz, 0.0],
            [cx * sz, cx * cz, -sx],
            [sx * sz, sx * cz, cx],
        ],
        dtype=np.float64,
    )


def _rodrigues_matrix(axis: tuple[float, float, float], angle_rad: float) -> "np.ndarray":
    """Return 3x3 SO(3) Rodrigues rotation matrix around unit `axis` by `angle_rad`."""
    kx, ky, kz = float(axis[0]), float(axis[1]), float(axis[2])
    n = math.sqrt(kx * kx + ky * ky + kz * kz)
    if n < 1e-12 or abs(angle_rad) < 1e-12:
        return np.eye(3, dtype=np.float64)
    kx /= n
    ky /= n
    kz /= n
    c = math.cos(angle_rad)
    s = math.sin(angle_rad)
    v = 1.0 - c
    return np.array(
        [
            [kx * kx * v + c, kx * ky * v - kz * s, kx * kz * v + ky * s],
            [ky * kx * v + kz * s, ky * ky * v + c, ky * kz * v - kx * s],
            [kz * kx * v - ky * s, kz * ky * v + kx * s, kz * kz * v + c],
        ],
        dtype=np.float64,
    )


def _orthonormalize_rot3(R: "np.ndarray") -> "np.ndarray":
    """Project a 3x3 matrix back to exact SO(3) (`R @ R.T = I`, `det(R) = +1`)."""
    U, _, Vt = np.linalg.svd(R)
    R_orth = U @ Vt
    if np.linalg.det(R_orth) < 0.0:
        U[:, -1] *= -1.0
        R_orth = U @ Vt
    return np.ascontiguousarray(R_orth, dtype=np.float64)


# =============================================================================
# Stroke Glyphs for Bottom-Left HUD Orientation Triad
# =============================================================================

_HUD_GLYPHS = {
    "X": [((-0.5, -0.7), (0.5, 0.7)), ((-0.5, 0.7), (0.5, -0.7))],
    "Y": [((-0.5, 0.7), (0.0, 0.05)), ((0.5, 0.7), (0.0, 0.05)), ((0.0, 0.05), (0.0, -0.7))],
    "Z": [((-0.5, 0.7), (0.5, 0.7)), ((0.5, 0.7), (-0.5, -0.7)), ((-0.5, -0.7), (0.5, -0.7))],
}


# =============================================================================
# GPU Buffer Set & Studio OpenGL Canvas
# =============================================================================

class _GLBufferSet:
    """Manages one triangle mesh group (pos, smooth_nrm, rgb) + SolidWorks CAD feature edges VBO."""

    def __init__(self):
        self.vcount: int = 0
        self.ecount: int = 0
        self.pos: np.ndarray | None = None
        self.nrm: np.ndarray | None = None
        self.rgb: np.ndarray | None = None
        self.edges: np.ndarray | None = None
        self.bounds: tuple[tuple[float, float, float], tuple[float, float, float]] | None = None
        self.center: np.ndarray | None = None
        self.diag: float = 0.0
        self._rgba: np.ndarray | None = None
        self._rgba_alpha: float = -1.0
        self.vbo_ids: tuple[int, int, int] | None = None
        self.edge_vbo_id: int | None = None

    def detach_vbo_ids(self) -> list[int]:
        """Return and clear owned VBO IDs for deferred deletion when a GL context is current."""
        out: list[int] = []
        if self.vbo_ids is not None:
            out.extend(int(i) for i in self.vbo_ids)
            self.vbo_ids = None
        if self.edge_vbo_id is not None:
            out.append(int(self.edge_vbo_id))
            self.edge_vbo_id = None
        return out

    def delete_vbos(self):
        ids = self.detach_vbo_ids()
        if ids:
            try:
                glDeleteBuffers(len(ids), ids)
            except Exception:
                pass

    def set_packed(self, packed: tuple | None):
        if packed is None:
            self.pos = self.nrm = self.rgb = self.edges = None
            self.vcount = 0
            self.ecount = 0
            self.bounds = None
            self.center = None
            self.diag = 0.0
        else:
            pos, nrm, rgb, edges = packed
            self.pos = pos
            self.nrm = nrm
            self.rgb = rgb
            self.edges = edges
            self.vcount = int(pos.shape[0]) if pos is not None else 0
            self.ecount = int(edges.shape[0]) if edges is not None else 0
            if self.vcount > 0 and _NUMPY_AVAILABLE:
                pmin = pos.min(axis=0)
                pmax = pos.max(axis=0)
                bmin = (float(pmin[0]), float(pmin[1]), float(pmin[2]))
                bmax = (float(pmax[0]), float(pmax[1]), float(pmax[2]))
                self.bounds = (bmin, bmax)
                self.center = 0.5 * (pmin.astype(np.float64) + pmax.astype(np.float64))
                self.diag = math.sqrt(
                    (bmax[0] - bmin[0]) ** 2 + (bmax[1] - bmin[1]) ** 2 + (bmax[2] - bmin[2]) ** 2
                )
            else:
                self.bounds = None
                self.center = None
                self.diag = 0.0
        self._rgba = None
        self._rgba_alpha = -1.0

    def upload(self, use_vbo: bool):
        self.delete_vbos()
        if not use_vbo:
            return
        if self.vcount > 0:
            gen_ids: list[int] = []
            try:
                ids = glGenBuffers(3)
                gen_ids = [int(ids[0]), int(ids[1]), int(ids[2])]
                v_id, n_id, c_id = gen_ids
                glBindBuffer(GL_ARRAY_BUFFER, v_id)
                glBufferData(GL_ARRAY_BUFFER, self.pos.nbytes, self.pos, GL_STATIC_DRAW)
                glBindBuffer(GL_ARRAY_BUFFER, n_id)
                glBufferData(GL_ARRAY_BUFFER, self.nrm.nbytes, self.nrm, GL_STATIC_DRAW)
                glBindBuffer(GL_ARRAY_BUFFER, c_id)
                glBufferData(GL_ARRAY_BUFFER, self.rgb.nbytes, self.rgb, GL_STATIC_DRAW)
                self.vbo_ids = (v_id, n_id, c_id)
            except Exception:
                if gen_ids:
                    try:
                        glDeleteBuffers(len(gen_ids), gen_ids)
                    except Exception:
                        pass
                self.vbo_ids = None
            finally:
                try:
                    glBindBuffer(GL_ARRAY_BUFFER, 0)
                except Exception:
                    pass
        if self.ecount > 0 and self.edges is not None:
            eid = None
            try:
                eid = int(glGenBuffers(1))
                glBindBuffer(GL_ARRAY_BUFFER, eid)
                glBufferData(GL_ARRAY_BUFFER, self.edges.nbytes, self.edges, GL_STATIC_DRAW)
                self.edge_vbo_id = eid
            except Exception:
                if eid is not None:
                    try:
                        glDeleteBuffers(1, [eid])
                    except Exception:
                        pass
                self.edge_vbo_id = None
            finally:
                try:
                    glBindBuffer(GL_ARRAY_BUFFER, 0)
                except Exception:
                    pass

    def draw_depth_only(self):
        if self.vcount <= 0:
            return
        glEnableClientState(GL_VERTEX_ARRAY)
        if self.vbo_ids is not None:
            glBindBuffer(GL_ARRAY_BUFFER, self.vbo_ids[0])
            glVertexPointer(3, GL_FLOAT, 0, ctypes.c_void_p(0))
            glBindBuffer(GL_ARRAY_BUFFER, 0)
        elif self.pos is not None:
            glVertexPointer(3, GL_FLOAT, 0, self.pos)
        else:
            glDisableClientState(GL_VERTEX_ARRAY)
            return
        glDrawArrays(GL_TRIANGLES, 0, self.vcount)
        glDisableClientState(GL_VERTEX_ARRAY)

    def draw_fill(self, alpha: float = 1.0, use_shader: bool = True):
        if self.vcount <= 0:
            return
        glEnableClientState(GL_VERTEX_ARRAY)
        glEnableClientState(GL_NORMAL_ARRAY)
        glEnableClientState(GL_COLOR_ARRAY)

        need_rgba_array = (not use_shader) and (alpha < 0.995)
        if self.vbo_ids is not None and not need_rgba_array:
            v_id, n_id, c_id = self.vbo_ids
            glBindBuffer(GL_ARRAY_BUFFER, v_id)
            glVertexPointer(3, GL_FLOAT, 0, ctypes.c_void_p(0))
            glBindBuffer(GL_ARRAY_BUFFER, n_id)
            glNormalPointer(GL_FLOAT, 0, ctypes.c_void_p(0))
            glBindBuffer(GL_ARRAY_BUFFER, c_id)
            glColorPointer(3, GL_FLOAT, 0, ctypes.c_void_p(0))
            glBindBuffer(GL_ARRAY_BUFFER, 0)
        elif self.pos is not None:
            if self.vbo_ids is not None:
                v_id, n_id, _ = self.vbo_ids
                glBindBuffer(GL_ARRAY_BUFFER, v_id)
                glVertexPointer(3, GL_FLOAT, 0, ctypes.c_void_p(0))
                glBindBuffer(GL_ARRAY_BUFFER, n_id)
                glNormalPointer(GL_FLOAT, 0, ctypes.c_void_p(0))
                glBindBuffer(GL_ARRAY_BUFFER, 0)
            else:
                glVertexPointer(3, GL_FLOAT, 0, self.pos)
                glNormalPointer(GL_FLOAT, 0, self.nrm)

            if need_rgba_array:
                if self._rgba is None or abs(self._rgba_alpha - alpha) > 1e-4:
                    rgba = np.empty((self.vcount, 4), dtype=np.float32)
                    rgba[:, :3] = self.rgb
                    rgba[:, 3] = float(alpha)
                    self._rgba = np.ascontiguousarray(rgba, dtype=np.float32)
                    self._rgba_alpha = float(alpha)
                glColorPointer(4, GL_FLOAT, 0, self._rgba)
            else:
                glColorPointer(3, GL_FLOAT, 0, self.rgb)
        else:
            glDisableClientState(GL_COLOR_ARRAY)
            glDisableClientState(GL_NORMAL_ARRAY)
            glDisableClientState(GL_VERTEX_ARRAY)
            return

        glPolygonMode(GL_FRONT_AND_BACK, GL_FILL)
        glDrawArrays(GL_TRIANGLES, 0, self.vcount)

        glDisableClientState(GL_COLOR_ARRAY)
        glDisableClientState(GL_NORMAL_ARRAY)
        glDisableClientState(GL_VERTEX_ARRAY)

    def draw_edges(self, rgba: tuple[float, float, float, float], line_width: float = 1.15):
        if self.ecount <= 0:
            return
        glColor4f(rgba[0], rgba[1], rgba[2], rgba[3])
        glLineWidth(line_width)
        glEnableClientState(GL_VERTEX_ARRAY)
        if self.edge_vbo_id is not None:
            glBindBuffer(GL_ARRAY_BUFFER, self.edge_vbo_id)
            glVertexPointer(3, GL_FLOAT, 0, ctypes.c_void_p(0))
            glBindBuffer(GL_ARRAY_BUFFER, 0)
        elif self.edges is not None:
            glVertexPointer(3, GL_FLOAT, 0, self.edges)
        else:
            glDisableClientState(GL_VERTEX_ARRAY)
            return
        glDrawArrays(GL_LINES, 0, self.ecount)
        glDisableClientState(GL_VERTEX_ARRAY)


def _create_msaa_canvas_attribs() -> list[int]:
    """Select best hardware MSAA sample count + 8-bit stencil visual supported by the GPU."""
    candidates = (
        [
            glcanvas.WX_GL_RGBA,
            glcanvas.WX_GL_DOUBLEBUFFER,
            glcanvas.WX_GL_DEPTH_SIZE, 24,
            glcanvas.WX_GL_STENCIL_SIZE, 8,
            glcanvas.WX_GL_SAMPLE_BUFFERS, 1,
            glcanvas.WX_GL_SAMPLES, 8,
            0,
        ],
        [
            glcanvas.WX_GL_RGBA,
            glcanvas.WX_GL_DOUBLEBUFFER,
            glcanvas.WX_GL_DEPTH_SIZE, 24,
            glcanvas.WX_GL_STENCIL_SIZE, 8,
            glcanvas.WX_GL_SAMPLE_BUFFERS, 1,
            glcanvas.WX_GL_SAMPLES, 4,
            0,
        ],
        [
            glcanvas.WX_GL_RGBA,
            glcanvas.WX_GL_DOUBLEBUFFER,
            glcanvas.WX_GL_DEPTH_SIZE, 24,
            glcanvas.WX_GL_STENCIL_SIZE, 8,
            0,
        ],
    )
    for attribs in candidates:
        try:
            if glcanvas.GLCanvas.IsDisplaySupported(attribs):
                return attribs
        except Exception:
            pass
    return [
        glcanvas.WX_GL_RGBA,
        glcanvas.WX_GL_DOUBLEBUFFER,
        glcanvas.WX_GL_DEPTH_SIZE, 24,
        0,
    ]


class GLCanvas(glcanvas.GLCanvas):
    """
    OpenGL 3D Canvas featuring:
      - Hardware MSAA (8x/4x/0x) + KiCad 3D Viewer-matched GLSL 120 per-pixel lighting
      - KiCad Light (read from user config) / Dark Studio vertical gradient background
      - SolidWorks Display Styles: Shaded | Shaded + Edges | Hidden Lines | Wireframe
      - Independent back-to-front Depth-Primed Glass transparency for Board, 3D Components & External STEP
      - Real-time Section View (`glClipPlane`), HUD Orientation Triad, 3D Highlights & CAD Measure
    """

    def __init__(self, parent, on_measure_update=None):
        super().__init__(parent, attribList=_create_msaa_canvas_attribs())

        self.context = glcanvas.GLContext(self)
        self.initialized = False
        self._closing = False
        self._camera_initialized = False
        self._on_measure_update = on_measure_update
        self._shader: dict | None = None
        self._stencil_bits: int = 0

        # Camera state (+Z upward in Iso; SO(3) trackball rotation + dynamic SolidWorks pivot)
        self.camera_distance = 120.0
        self._rot_x_deg = -55.0
        self._rot_z_deg = -35.0
        self._cam_R = _euler_xz_matrix(self._rot_x_deg, self._rot_z_deg) if _NUMPY_AVAILABLE else None
        self.camera_target = [0.0, 0.0, 0.0]
        self._orbit_pivot: "np.ndarray | None" = None
        self._orbit_pivot_eye: "np.ndarray | None" = None

        # Mouse state
        self.last_mouse_pos = None
        self.mouse_down_pos = None
        self.mouse_mode = None
        self._dragged = False

        # PCB Mesh & grouped GPU buffers
        self.mesh: Mesh | None = None
        self._pending_packed: tuple | None = None
        self._gl_dirty = False
        self._use_vbo = False
        self._buf_copper = _GLBufferSet()
        self._buf_substrate = _GLBufferSet()
        self._buf_models = _GLBufferSet()
        self._retired_vbos: list[int] = []
        self._cached_bounds: tuple[tuple[float, float, float], tuple[float, float, float]] | None = None

        # External STEP models
        self._ext_buffers: list[dict] = []

        # Display & Transparency options (default matches KiCad 10 3D Viewer)
        self.display_style = "shaded"         # "shaded" | "shaded_edges" | "hlr" | "wireframe"
        self.background_theme = "light"       # "light" (KiCad 3D gradient) | "dark" (Dark Studio)
        self.orthographic = False
        self.board_opacity = 1.0
        self.models_opacity = 1.0

        # Section View state
        self.section_enabled = False
        self.section_axis = "X"
        self.section_pos = 0.0
        self.section_flip = False

        # 3D Selection Highlight loops
        self._highlight_loops: list[list[tuple[float, float, float]]] = []
        self._highlight_color: tuple[float, float, float] = (0.05, 0.85, 1.0)

        # CAD Measure state
        self.measure_active = False
        self.measure_mode = "auto"
        self.measure_show_xyz = True
        self._measure_scene: MeasureScene | None = None
        self._measure_scene_dirty = True
        self._measure_mesh_epoch = 0
        self._measure_build_gen = 0
        self._measure_inflight: tuple[int, bool] | None = None
        self._measure_hover: PickEntity | None = None
        self._measure_e1: PickEntity | None = None
        self._measure_e2: PickEntity | None = None
        self._measure_result: MeasureResult | None = None
        self._last_hover_ts = 0.0
        self._label_tex_cache: dict[tuple, tuple[int, int, int]] = {}  # key -> (tex_id, w, h)

        self.Bind(wx.EVT_PAINT, self.on_paint)
        self.Bind(wx.EVT_ERASE_BACKGROUND, lambda evt: None)
        self.Bind(wx.EVT_SIZE, self.on_size)
        self.Bind(wx.EVT_MOUSE_EVENTS, self.on_mouse)
        self.Bind(wx.EVT_MOUSE_CAPTURE_LOST, self._on_capture_lost)
        self.Bind(wx.EVT_MOUSEWHEEL, self.on_wheel)
        self.Bind(wx.EVT_WINDOW_DESTROY, self.on_destroy)

    # -------------------------------------------------------------------------
    # OpenGL Setup & Buffer Management
    # -------------------------------------------------------------------------

    def init_gl(self):
        glEnable(GL_DEPTH_TEST)
        glDepthFunc(GL_LEQUAL)
        glEnable(GL_LIGHTING)
        glEnable(GL_LIGHT0)
        glEnable(GL_LIGHT1)
        glEnable(GL_COLOR_MATERIAL)
        glColorMaterial(GL_FRONT_AND_BACK, GL_AMBIENT_AND_DIFFUSE)

        # Fallback fixed-function studio lights (used only if GLSL unavailable)
        glLightfv(GL_LIGHT0, GL_POSITION, [0.42, 0.58, 0.70, 0.0])
        glLightfv(GL_LIGHT0, GL_AMBIENT, [0.34, 0.35, 0.38, 1.0])
        glLightfv(GL_LIGHT0, GL_DIFFUSE, [0.76, 0.75, 0.72, 1.0])
        glLightfv(GL_LIGHT0, GL_SPECULAR, [0.45, 0.45, 0.45, 1.0])

        glLightfv(GL_LIGHT1, GL_POSITION, [-0.62, -0.25, 0.74, 0.0])
        glLightfv(GL_LIGHT1, GL_AMBIENT, [0.0, 0.0, 0.0, 1.0])
        glLightfv(GL_LIGHT1, GL_DIFFUSE, [0.34, 0.36, 0.40, 1.0])

        glMaterialfv(GL_FRONT_AND_BACK, GL_SPECULAR, [0.35, 0.35, 0.35, 1.0])
        glMaterialf(GL_FRONT_AND_BACK, GL_SHININESS, 42.0)

        glLightModeli(GL_LIGHT_MODEL_TWO_SIDE, GL_TRUE)
        glEnable(GL_NORMALIZE)
        glDisable(GL_CULL_FACE)
        glShadeModel(GL_SMOOTH)

        try:
            glEnable(GL_MULTISAMPLE)
        except Exception:
            pass
        try:
            glEnable(GL_LINE_SMOOTH)
            glHint(GL_LINE_SMOOTH_HINT, GL_NICEST)
        except Exception:
            pass

        try:
            self._use_vbo = bool(glGenBuffers)
        except Exception:
            self._use_vbo = False

        try:
            self._stencil_bits = int(glGetIntegerv(GL_STENCIL_BITS))
        except Exception:
            self._stencil_bits = 0

        self._shader = _compile_studio_shader()
        self.initialized = True

    def _flush_retired_vbos(self):
        if self._retired_vbos:
            ids = self._retired_vbos
            self._retired_vbos = []
            try:
                glDeleteBuffers(len(ids), ids)
            except Exception:
                pass

    def _invalidate_measure_scene(self, clear_picks: bool = True):
        self._measure_mesh_epoch += 1
        self._measure_build_gen += 1
        self._measure_inflight = None
        self._measure_scene = None
        self._measure_scene_dirty = True
        if clear_picks and (
            self._measure_hover is not None
            or self._measure_e1 is not None
            or self._measure_e2 is not None
            or self._measure_result is not None
        ):
            self._measure_hover = None
            self._measure_e1 = None
            self._measure_e2 = None
            self._measure_result = None
            if self._on_measure_update:
                self._on_measure_update(None, None, None)

    def _upload_mesh_buffers(self):
        if self._pending_packed is not None:
            p_cu, p_sub, p_mod = self._pending_packed
            self._pending_packed = None
            self._buf_copper.set_packed(p_cu)
            self._buf_substrate.set_packed(p_sub)
            self._buf_models.set_packed(p_mod)
        elif (
            self._buf_copper.pos is None
            and self._buf_substrate.pos is None
            and self._buf_models.pos is None
            and self.mesh is not None
            and _NUMPY_AVAILABLE
        ):
            (cu_p, cu_n, cu_c), (sub_p, sub_n, sub_c), (mod_p, mod_n, mod_c) = self.mesh.to_gl_arrays_grouped()
            sub_cad_edges = _pack_cad_edge_list(getattr(self.mesh, "substrate_cad_edges", None))
            p_cu = _prepare_gl_group(cu_p, cu_n, cu_c, smooth_angle=30.0, feature_angle=35.0, compute_smooth=False)
            p_sub = _prepare_gl_group(
                sub_p, sub_n, sub_c, smooth_angle=20.0, feature_angle=26.0,
                compute_smooth=True, keep_nonmanifold_edges=False, weld_grid=100.0,
                override_edges=sub_cad_edges,
            )
            p_mod = _prepare_gl_group(mod_p, mod_n, mod_c, smooth_angle=35.0, feature_angle=24.0, compute_smooth=True)
            self._buf_copper.set_packed(p_cu)
            self._buf_substrate.set_packed(p_sub)
            self._buf_models.set_packed(p_mod)

        self._buf_copper.upload(self._use_vbo)
        self._buf_substrate.upload(self._use_vbo)
        self._buf_models.upload(self._use_vbo)

    def _upload_dirty_ext_buffers(self):
        for item in self._ext_buffers:
            if item.get("dirty"):
                item["buf"].upload(self._use_vbo)
                item["dirty"] = False

    def set_mesh(self, mesh: Mesh, reset_camera: bool = False, prepacked: tuple | None = None):
        self.mesh = mesh
        self._retired_vbos.extend(self._buf_copper.detach_vbo_ids())
        self._retired_vbos.extend(self._buf_substrate.detach_vbo_ids())
        self._retired_vbos.extend(self._buf_models.detach_vbo_ids())
        if prepacked is not None:
            p_cu, p_sub, p_mod = prepacked
            self._buf_copper.set_packed(p_cu)
            self._buf_substrate.set_packed(p_sub)
            self._buf_models.set_packed(p_mod)
            self._pending_packed = None
        else:
            self._buf_copper.set_packed(None)
            self._buf_substrate.set_packed(None)
            self._buf_models.set_packed(None)
            self._pending_packed = None
        self._gl_dirty = True
        self._cached_bounds = None
        self._invalidate_measure_scene(clear_picks=True)
        if prepacked is not None:
            self.prewarm_measure_scene_async(prebuild_topology=False)
        if reset_camera or not self._camera_initialized:
            self.frame_camera()
        else:
            self.Refresh()

    def set_external_models(self, rendered_items: list[dict]):
        old_bufs = self._ext_buffers
        new_bufs = []
        for item in rendered_items:
            b = _GLBufferSet()
            b.set_packed(item.get("packed"))
            new_bufs.append({
                "id": item["id"],
                "enabled": bool(item.get("enabled", True)),
                "opacity": max(0.05, min(1.0, float(item.get("opacity", 1.0)))),
                "buf": b,
                "bounds": b.bounds,
                "dirty": True,
            })
        for ob in old_bufs:
            self._retired_vbos.extend(ob["buf"].detach_vbo_ids())
        self._ext_buffers = new_bufs
        self._cached_bounds = None
        self._invalidate_measure_scene(clear_picks=True)
        self.prewarm_measure_scene_async(prebuild_topology=False)
        self.Refresh()

    def set_external_models_enabled(self, enabled_map: dict[str, bool]):
        changed = False
        for item in self._ext_buffers:
            mid = item["id"]
            if mid in enabled_map:
                val = bool(enabled_map[mid])
                if item.get("enabled", True) != val:
                    item["enabled"] = val
                    changed = True
        if changed:
            self._cached_bounds = None
            self._invalidate_measure_scene(clear_picks=True)
        self.Refresh()

    def update_external_model_opacity(self, model_id: str, opacity: float):
        vis_changed = False
        for item in self._ext_buffers:
            if item["id"] == model_id:
                was_vis = item["opacity"] > 0.015
                new_op = max(0.05, min(1.0, float(opacity)))
                item["opacity"] = new_op
                vis_changed = (was_vis != (new_op > 0.015))
                break
        if vis_changed:
            self._invalidate_measure_scene(clear_picks=True)
        self.Refresh()

    def get_scene_bounds(self) -> tuple[tuple[float, float, float], tuple[float, float, float]] | None:
        if self._cached_bounds is not None:
            return self._cached_bounds
        mins = []
        maxs = []
        if self.mesh is not None:
            b = self.mesh.get_bounds()
            if b is not None:
                mins.append(b[0])
                maxs.append(b[1])
        for item in self._ext_buffers:
            if not item.get("enabled", True):
                continue
            ib = item.get("bounds")
            if ib is not None:
                mins.append(ib[0])
                maxs.append(ib[1])
            else:
                p = item["buf"].pos
                if p is not None and len(p) > 0:
                    mins.append(tuple(float(x) for x in p.min(axis=0)))
                    maxs.append(tuple(float(x) for x in p.max(axis=0)))
        if not mins:
            return None
        self._cached_bounds = (
            (min(m[0] for m in mins), min(m[1] for m in mins), min(m[2] for m in mins)),
            (max(m[0] for m in maxs), max(m[1] for m in maxs), max(m[2] for m in maxs)),
        )
        return self._cached_bounds

    # -------------------------------------------------------------------------
    # Exact Camera / Projection Matrices & SolidWorks Trackball Orbit
    # -------------------------------------------------------------------------

    @property
    def camera_rot_x(self) -> float:
        return self._rot_x_deg

    @camera_rot_x.setter
    def camera_rot_x(self, val: float):
        self._rot_x_deg = float(val)
        if _NUMPY_AVAILABLE:
            self._cam_R = _euler_xz_matrix(self._rot_x_deg, self._rot_z_deg)

    @property
    def camera_rot_z(self) -> float:
        return self._rot_z_deg

    @camera_rot_z.setter
    def camera_rot_z(self, val: float):
        self._rot_z_deg = float(val)
        if _NUMPY_AVAILABLE:
            self._cam_R = _euler_xz_matrix(self._rot_x_deg, self._rot_z_deg)

    def _camera_rot_eff(self) -> "np.ndarray":
        """Return 3x3 orthogonal matrix mapping PCB world vectors to eye space (`R_cam @ diag(1, -1, 1)`)."""
        R = self._cam_R
        if R is None:
            R = _euler_xz_matrix(self._rot_x_deg, self._rot_z_deg)
            self._cam_R = R
        R_eff = R.copy()
        R_eff[:, 1] = -R_eff[:, 1]
        return R_eff

    def _cam_gl_matrix4(self) -> "np.ndarray":
        """Return column-major 4x4 float64 OpenGL rotation matrix for `self._cam_R`."""
        M = np.eye(4, dtype=np.float64)
        R = self._cam_R if self._cam_R is not None else _euler_xz_matrix(self._rot_x_deg, self._rot_z_deg)
        M[:3, :3] = R
        return np.ascontiguousarray(M.T, dtype=np.float64)

    def _camera_basis_world(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        R_eff = self._camera_rot_eff()
        return R_eff[0], R_eff[1], R_eff[2]

    def _pick_surface_point(self, mx: float, my: float) -> "np.ndarray | None":
        """
        Resolve the exact 3D world surface point under screen pixel `(mx, my)` for
        SolidWorks-style dynamic orbit pivot via our Morton-BVH Möller–Trumbore raycast.

        Works identically across MSAA 8x, Wireframe/HLR, Translucent X-Ray, Section View,
        and all GPU drivers with zero GPU readback stall (<2 ms).
        """
        if not _NUMPY_AVAILABLE:
            return None
        w, h = self.GetClientSize()
        if w <= 0 or h <= 0:
            return None

        scene = self._measure_scene
        if scene is None or self._measure_scene_dirty:
            pos_parts = self._collect_measure_positions(copy_arrays=False)
            if not pos_parts:
                return None
            total_verts = sum(len(p) for p in pos_parts)
            if total_verts <= 300_000:
                all_p = np.concatenate(pos_parts, axis=0)
                axes = list(self.mesh.cylinder_axes) if (self.mesh is not None and hasattr(self.mesh, "cylinder_axes")) else []
                if self._measure_inflight != (self._measure_mesh_epoch, True):
                    self._measure_build_gen += 1
                    self._measure_inflight = None
                scene = MeasureScene(all_p, None, cylinder_axes=axes, prebuild_topology=False)
                self._measure_scene = scene
                self._measure_scene_dirty = False
            else:
                self.prewarm_measure_scene_async(prebuild_topology=False)
                return None

        try:
            ro, rd = self.unproject_ray(mx, my)
            hit = scene.raycast(ro, rd, clip_plane=self.get_clip_plane_equation())
            if hit is not None:
                pt = np.asarray(hit[2], dtype=np.float64)
                if np.all(np.isfinite(pt)):
                    return pt
        except Exception:
            pass
        return None

    def _compute_orbit_pivot(self, mx: float, my: float) -> "np.ndarray":
        """
        Compute SolidWorks-style dynamic 3D orbit pivot for a drag starting at `(mx, my)`:
          1. Exact surface hit under cursor when dragging over the model.
          2. Model center when dragging over empty background and model center is visible.
          3. Surface point at viewport center when zoomed into a sub-region (model center off-screen).
          4. Current `camera_target` fallback.
        """
        hit = self._pick_surface_point(mx, my)
        if hit is not None:
            return hit

        w, h = self.GetClientSize()
        bounds = self.get_scene_bounds()
        if bounds is not None and w > 0 and h > 0:
            bmin, bmax = bounds
            center = np.array(
                [
                    0.5 * (bmin[0] + bmax[0]),
                    0.5 * (bmin[1] + bmax[1]),
                    0.5 * (bmin[2] + bmax[2]),
                ],
                dtype=np.float64,
            )
            proj = self.make_project_fn()
            sc = proj(center)
            if sc is not None and (-0.25 * w <= sc[0] <= 1.25 * w) and (-0.25 * h <= sc[1] <= 1.25 * h):
                return center
            # Zoomed into a detail with model center off-screen: pivot around screen-center geometry
            mid_hit = self._pick_surface_point(w * 0.5, h * 0.5)
            if mid_hit is not None:
                return mid_hit

        return np.asarray(self.camera_target, dtype=np.float64)

    def _orbit_by_screen_delta(self, dx: float, dy: float):
        """
        Apply SolidWorks-style screen-space trackball orbit around `self._orbit_pivot`.

        Dragging in direction `(dx, dy)` always rotates the camera-facing surface directly
        along the cursor motion — never reversed even when flipped upside-down (Bottom view)
        or at arbitrary 3D orientations, and keeps `self._orbit_pivot` pixel-locked on screen.
        """
        if not _NUMPY_AVAILABLE:
            self.camera_rot_z += dx * 0.5
            self.camera_rot_x += dy * 0.5
            return

        mag = math.hypot(dx, dy)
        if mag < 1e-6:
            return

        # Screen-right is +X_eye, screen-up is +Y_eye, wx dy increases downward (-Y_eye).
        # Cross product (0,0,1) x (dx, -dy, 0) = (dy, dx, 0) yields the exact eye-space rotation axis.
        angle_rad = mag * math.radians(0.45)
        axis = (dy / mag, dx / mag, 0.0)
        R_delta = _rodrigues_matrix(axis, angle_rad)

        R_eff_old = self._camera_rot_eff()
        self._cam_R = _orthonormalize_rot3(R_delta @ self._cam_R)
        R_eff_new = self._camera_rot_eff()

        if self._orbit_pivot is not None:
            if self._orbit_pivot_eye is None:
                t_old = np.asarray(self.camera_target, dtype=np.float64)
                eye_old = t_old + self.camera_distance * R_eff_old[2]
                self._orbit_pivot_eye = R_eff_old @ (self._orbit_pivot - eye_old)
            eye_new = self._orbit_pivot - (R_eff_new.T @ self._orbit_pivot_eye)
            t_new = eye_new - self.camera_distance * R_eff_new[2]
            self.camera_target = [float(t_new[0]), float(t_new[1]), float(t_new[2])]

    def _content_scale(self) -> float:
        try:
            s = float(self.GetContentScaleFactor())
            if math.isfinite(s) and s > 0.0:
                return s
        except Exception:
            pass
        return 1.0

    def _fb_scale(self) -> float:
        """
        Return logical-to-framebuffer pixel scale factor.
        On Windows (`wxMSW`), `GetClientSize()` is already in physical pixels (`1.0`).
        """
        if sys.platform == "win32":
            return 1.0
        return self._content_scale()

    def _compute_near_far(self) -> tuple[float, float]:
        bounds = self.get_scene_bounds()
        if bounds is not None:
            (x0, y0, z0), (x1, y1, z1) = bounds
            diag = math.sqrt((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2)
        else:
            diag = 200.0
        dist = float(self.camera_distance)
        if self.orthographic:
            z_ext = max(2000.0, dist * 4.0 + diag * 4.0)
            return (-z_ext, z_ext)
        near = max(0.05, min(2.0, dist * 0.01))
        far = max(2000.0, dist * 6.0 + diag * 4.0)
        return (near, far)

    def _get_mvp_matrices(self) -> tuple[np.ndarray, np.ndarray, int, int]:
        w, h = self.GetClientSize()
        w = max(1, int(w))
        h = max(1, int(h))
        aspect = w / float(h)
        n, f = self._compute_near_far()

        P = np.zeros((4, 4), dtype=np.float64)
        if self.orthographic:
            half_h = self.camera_distance * math.tan(math.radians(22.5))
            half_w = half_h * aspect
            P[0, 0] = 1.0 / max(1e-9, half_w)
            P[1, 1] = 1.0 / max(1e-9, half_h)
            P[2, 2] = -2.0 / (f - n)
            P[2, 3] = -(f + n) / (f - n)
            P[3, 3] = 1.0
        else:
            fovy = math.radians(45.0)
            f_cot = 1.0 / math.tan(fovy * 0.5)
            P[0, 0] = f_cot / aspect
            P[1, 1] = f_cot
            P[2, 2] = (f + n) / (n - f)
            P[2, 3] = (2.0 * f * n) / (n - f)
            P[3, 2] = -1.0

        right, up, back = self._camera_basis_world()
        R_eff = np.vstack([right, up, back])
        t_vec = np.array(self.camera_target, dtype=np.float64)
        MV = np.eye(4, dtype=np.float64)
        MV[:3, :3] = R_eff
        MV[:3, 3] = -(R_eff @ t_vec) + np.array([0.0, 0.0, -self.camera_distance], dtype=np.float64)
        return P, MV, w, h

    def unproject_ray(self, mx: float, my: float) -> tuple[np.ndarray, np.ndarray]:
        P, MV, w, h = self._get_mvp_matrices()
        inv_mvp = np.linalg.inv(P @ MV)
        nx = 2.0 * mx / w - 1.0
        ny = 1.0 - 2.0 * my / h
        p_near_h = inv_mvp @ np.array([nx, ny, -1.0, 1.0], dtype=np.float64)
        p_far_h = inv_mvp @ np.array([nx, ny, 1.0, 1.0], dtype=np.float64)
        p_near = p_near_h[:3] / p_near_h[3]
        p_far = p_far_h[:3] / p_far_h[3]
        d = p_far - p_near
        dn = float(np.linalg.norm(d))
        return p_near, (d / dn if dn > 1e-12 else np.array([0.0, 0.0, -1.0]))

    def make_project_fn(self):
        P, MV, w, h = self._get_mvp_matrices()
        MVP = P @ MV

        def _proj(pt: np.ndarray) -> tuple[float, float] | None:
            v = MVP @ np.array([pt[0], pt[1], pt[2], 1.0], dtype=np.float64)
            if abs(v[3]) < 1e-9 or v[3] <= 0.0:
                return None
            ndc_x = v[0] / v[3]
            ndc_y = v[1] / v[3]
            return ((ndc_x + 1.0) * 0.5 * w, (1.0 - ndc_y) * 0.5 * h)

        _proj.P = P
        _proj.MV = MV
        _proj.w = w
        _proj.h = h
        _proj.MVP = MVP
        _proj.viewport = (w, h)
        return _proj

    def frame_camera(self, rot_x: float = None, rot_z: float = None):
        if rot_x is not None:
            self._rot_x_deg = float(rot_x)
        if rot_z is not None:
            self._rot_z_deg = float(rot_z)
        if (rot_x is not None or rot_z is not None) and _NUMPY_AVAILABLE:
            self._cam_R = _euler_xz_matrix(self._rot_x_deg, self._rot_z_deg)
        self._orbit_pivot = None
        self._orbit_pivot_eye = None
        bounds = self.get_scene_bounds()
        if bounds is not None:
            bmin, bmax = bounds
            self.camera_target = [
                (bmin[0] + bmax[0]) * 0.5,
                (bmin[1] + bmax[1]) * 0.5,
                (bmin[2] + bmax[2]) * 0.5,
            ]
            size = max(bmax[0] - bmin[0], bmax[1] - bmin[1], bmax[2] - bmin[2], 10.0)
            self.camera_distance = size * 1.50
            self._camera_initialized = True
        self.Refresh()

    # -------------------------------------------------------------------------
    # Display Style, Transparency, Section, Highlight, Measure & Snapshot APIs
    # -------------------------------------------------------------------------

    def set_display_style(self, style: str):
        if style in ("shaded", "shaded_edges", "hlr", "wireframe"):
            self.display_style = style
            self.Refresh()

    def set_background_theme(self, theme: str):
        if theme in ("light", "dark"):
            self.background_theme = theme
            self.Refresh()

    def set_orthographic(self, ortho: bool):
        self.orthographic = bool(ortho)
        self.Refresh()

    def set_board_opacity(self, opacity: float):
        was_vis = self.board_opacity > 0.015
        self.board_opacity = max(0.0, min(1.0, float(opacity)))
        if was_vis != (self.board_opacity > 0.015):
            self._invalidate_measure_scene(clear_picks=True)
        self.Refresh()

    def set_models_opacity(self, opacity: float):
        was_vis = self.models_opacity > 0.015
        self.models_opacity = max(0.0, min(1.0, float(opacity)))
        if was_vis != (self.models_opacity > 0.015):
            self._invalidate_measure_scene(clear_picks=True)
        self.Refresh()

    def get_clip_plane_equation(self) -> tuple[float, float, float, float] | None:
        if not self.section_enabled:
            return None
        sign = 1.0 if self.section_flip else -1.0
        pos = float(self.section_pos)
        if self.section_axis == "X":
            return (sign, 0.0, 0.0, -sign * pos)
        if self.section_axis == "Y":
            return (0.0, sign, 0.0, -sign * pos)
        return (0.0, 0.0, sign, -sign * pos)

    def set_section(self, enabled: bool, axis: str = None, pos: float = None, flip: bool = None):
        self.section_enabled = bool(enabled)
        if axis is not None:
            self.section_axis = axis
        if pos is not None:
            self.section_pos = float(pos)
        if flip is not None:
            self.section_flip = bool(flip)
        self.Refresh()

    def set_highlight_loops(self, loops: list[list[tuple[float, float, float]]], color=(0.05, 0.85, 1.0)):
        self._highlight_loops = loops or []
        self._highlight_color = color
        self.Refresh()

    def set_measure_active(self, active: bool, mode: str = None):
        self.measure_active = bool(active)
        if mode is not None:
            self.measure_mode = mode
        if not self.measure_active:
            self._measure_hover = None
            self.SetCursor(wx.Cursor(wx.CURSOR_ARROW))
        else:
            self.SetCursor(wx.Cursor(wx.CURSOR_CROSS))
        self.Refresh()

    def set_measure_mode(self, mode: str):
        self.measure_mode = mode
        self._measure_hover = None
        self.Refresh()

    def set_measure_show_xyz(self, show: bool):
        self.measure_show_xyz = bool(show)
        self.Refresh()

    def _clear_label_textures(self):
        if self._label_tex_cache:
            try:
                ids = [v[0] for v in self._label_tex_cache.values()]
                if ids:
                    glDeleteTextures(ids)
            except Exception:
                pass
            self._label_tex_cache.clear()

    def _get_callout_texture(self, text: str, accent_rgb: tuple[int, int, int], primary: bool = False) -> tuple[int, int, int] | None:
        """Render a crisp HiDPI SolidWorks-style callout badge into a cached OpenGL RGB texture."""
        scale = self._content_scale()
        scale_key = round(scale, 2)
        key = (text, accent_rgb, primary, self.background_theme, scale_key)
        cached = self._label_tex_cache.get(key)
        if cached is not None:
            return cached

        try:
            is_light = (self.background_theme == "light")
            font = wx.Font(
                9 if not primary else 10,
                wx.FONTFAMILY_SWISS,
                wx.FONTSTYLE_NORMAL,
                wx.FONTWEIGHT_BOLD,
            )
            probe_bmp = wx.Bitmap(1, 1)
            probe_dc = wx.MemoryDC(probe_bmp)
            probe_dc.SetFont(font)
            tw, th = probe_dc.GetTextExtent(text)
            probe_dc.SelectObject(wx.NullBitmap)

            pad_l, pad_r, pad_y = 10, 7, 4
            w = max(24, int(tw) + pad_l + pad_r)
            h = max(18, int(th) + pad_y * 2)
            pw = max(24, int(round(w * scale)))
            ph = max(18, int(round(h * scale)))

            bmp = wx.Bitmap(pw, ph)
            dc = wx.MemoryDC(bmp)
            if pw != w or ph != h:
                dc.SetUserScale(pw / float(w), ph / float(h))
            dc.SetFont(font)

            if is_light:
                bg = wx.Colour(255, 252, 232) if primary else wx.Colour(250, 252, 255)
                fg = wx.Colour(22, 26, 34)
                border = wx.Colour(accent_rgb[0], accent_rgb[1], accent_rgb[2])
            else:
                bg = wx.Colour(34, 38, 48) if primary else wx.Colour(26, 30, 38)
                fg = wx.Colour(255, 244, 180) if primary else wx.Colour(238, 242, 248)
                border = wx.Colour(accent_rgb[0], accent_rgb[1], accent_rgb[2])

            dc.SetBrush(wx.Brush(bg))
            dc.SetPen(wx.Pen(border, 1))
            dc.DrawRectangle(0, 0, w, h)

            # SolidWorks-style colored left accent bar
            dc.SetBrush(wx.Brush(border))
            dc.SetPen(wx.TRANSPARENT_PEN)
            dc.DrawRectangle(0, 0, 4, h)

            dc.SetTextForeground(fg)
            dc.DrawText(text, pad_l - 2, pad_y - 1)
            dc.SelectObject(wx.NullBitmap)

            img = bmp.ConvertToImage()
            rgb_bytes = bytes(img.GetData())

            tex_id = int(glGenTextures(1))
            glBindTexture(GL_TEXTURE_2D, tex_id)
            glPixelStorei(GL_UNPACK_ALIGNMENT, 1)
            try:
                filt = GL_LINEAR if (pw != w or ph != h) else GL_NEAREST
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, filt)
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, filt)
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE)
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE)
                glTexImage2D(GL_TEXTURE_2D, 0, GL_RGB, pw, ph, 0, GL_RGB, GL_UNSIGNED_BYTE, rgb_bytes)
            except Exception:
                try:
                    glBindTexture(GL_TEXTURE_2D, 0)
                    glDeleteTextures([tex_id])
                except Exception:
                    pass
                raise
            finally:
                glPixelStorei(GL_UNPACK_ALIGNMENT, 4)
                glBindTexture(GL_TEXTURE_2D, 0)

            self._label_tex_cache[key] = (tex_id, w, h)
            return (tex_id, w, h)
        except Exception:
            return None

    def _draw_screen_callouts(self, callouts: list[tuple[float, float, str, tuple[int, int, int], bool]], width: int, height: int):
        """Draw 2D screen-space SolidWorks callout badges with simple overlap avoidance."""
        if not callouts:
            return

        # Prune texture cache BEFORE resolving this frame's badges (never mid-loop!)
        if len(self._label_tex_cache) + len(callouts) > 64:
            self._clear_label_textures()

        def _overlaps(ax: float, ay: float, aw: int, ah: int, occ: list[tuple[float, float, float, float]]) -> bool:
            for ox0, oy0, ox1, oy1 in occ:
                if not (ax + aw + 4 < ox0 or ax - 4 > ox1 or ay + ah + 3 < oy0 or ay - 3 > oy1):
                    return True
            return False

        # Resolve overlapping boxes in screen coordinates without bottom-edge ping-pong
        placed: list[tuple[float, float, int, int, int, float, float, tuple[int, int, int]]] = []
        occupied: list[tuple[float, float, float, float]] = []

        for sx, sy, text, accent, primary in callouts:
            tex = self._get_callout_texture(text, accent, primary=primary)
            if tex is None:
                continue
            tex_id, bw, bh = tex
            base_x = max(6.0, min(width - bw - 6.0, sx - bw * 0.5))
            base_y = max(6.0, min(height - bh - 6.0, sy - bh - 8.0))
            bx, by = base_x, base_y

            if _overlaps(bx, by, bw, bh, occupied):
                step_y = float(bh + 6)
                step_x = float(bw + 8)
                found = False
                for ring in range(1, 6):
                    for dx_m, dy_m in (
                        (0.0, ring * step_y),
                        (0.0, -ring * step_y),
                        (ring * step_x, 0.0),
                        (-ring * step_x, 0.0),
                    ):
                        cx = max(6.0, min(width - bw - 6.0, base_x + dx_m))
                        cy = max(6.0, min(height - bh - 6.0, base_y + dy_m))
                        if not _overlaps(cx, cy, bw, bh, occupied):
                            bx, by = cx, cy
                            found = True
                            break
                    if found:
                        break

            occupied.append((bx, by, bx + bw, by + bh))
            placed.append((bx, by, bw, bh, tex_id, sx, sy, accent))

        if not placed:
            return

        self._unbind_shader()
        glDisable(GL_LIGHTING)
        glDisable(GL_DEPTH_TEST)
        glDepthMask(GL_FALSE)
        glDisable(GL_CLIP_PLANE0)

        glMatrixMode(GL_PROJECTION)
        glPushMatrix()
        glLoadIdentity()
        glOrtho(0.0, float(width), float(height), 0.0, -1.0, 1.0)
        glMatrixMode(GL_MODELVIEW)
        glPushMatrix()
        glLoadIdentity()

        # Draw crisp leader ticks from badge center to 3D anchor
        glLineWidth(1.2)
        for bx, by, bw, bh, _, sx, sy, accent in placed:
            cx, cy = bx + bw * 0.5, by + bh * 0.5
            if math.hypot(cx - sx, cy - sy) > 10.0:
                glColor3f(accent[0] / 255.0, accent[1] / 255.0, accent[2] / 255.0)
                glBegin(GL_LINES)
                glVertex2f(cx, cy)
                glVertex2f(sx, sy)
                glEnd()

        # Draw textured callout cards
        glEnable(GL_TEXTURE_2D)
        glColor3f(1.0, 1.0, 1.0)
        for bx, by, bw, bh, tex_id, _, _, _ in placed:
            glBindTexture(GL_TEXTURE_2D, tex_id)
            glBegin(GL_QUADS)
            glTexCoord2f(0.0, 0.0)
            glVertex2f(bx, by)
            glTexCoord2f(1.0, 0.0)
            glVertex2f(bx + bw, by)
            glTexCoord2f(1.0, 1.0)
            glVertex2f(bx + bw, by + bh)
            glTexCoord2f(0.0, 1.0)
            glVertex2f(bx, by + bh)
            glEnd()
        glBindTexture(GL_TEXTURE_2D, 0)
        glDisable(GL_TEXTURE_2D)

        glPopMatrix()
        glMatrixMode(GL_PROJECTION)
        glPopMatrix()
        glMatrixMode(GL_MODELVIEW)

        glDepthMask(GL_TRUE)
        glEnable(GL_DEPTH_TEST)
        glEnable(GL_LIGHTING)

    def clear_measurement(self):
        self._measure_e1 = None
        self._measure_e2 = None
        self._measure_hover = None
        self._measure_result = None
        if self._on_measure_update:
            self._on_measure_update(None, None, None)
        self.Refresh()

    def _collect_measure_positions(self, copy_arrays: bool = False) -> list["np.ndarray"]:
        pos_parts: list["np.ndarray"] = []
        candidates = [(self._buf_copper, True)]
        if self.board_opacity > 0.015:
            candidates.append((self._buf_substrate, True))
        if self.models_opacity > 0.015:
            candidates.append((self._buf_models, True))
        for buf, _ in candidates:
            if buf.pos is not None and len(buf.pos) > 0:
                pos_parts.append(buf.pos.copy() if copy_arrays else buf.pos)
        for item in self._ext_buffers:
            if (
                item.get("enabled", True)
                and item["opacity"] > 0.015
                and item["buf"].pos is not None
                and len(item["buf"].pos) > 0
            ):
                pos_parts.append(item["buf"].pos.copy() if copy_arrays else item["buf"].pos)
        return pos_parts

    def prewarm_measure_scene_async(self, prebuild_topology: bool = True):
        """Build spatial Morton BVH (and optionally CSR topology) on a background thread (zero UI freeze)."""
        if not _NUMPY_AVAILABLE:
            return
        if self._measure_scene is not None and not self._measure_scene_dirty:
            if (not prebuild_topology) or getattr(self._measure_scene, "_adj_built", False):
                return
        epoch = self._measure_mesh_epoch
        if self._measure_inflight == (epoch, True) or (
            not prebuild_topology
            and self._measure_inflight is not None
            and self._measure_inflight[0] == epoch
        ):
            return
        pos_parts = self._collect_measure_positions(copy_arrays=True)
        if not pos_parts:
            return
        axes = list(self.mesh.cylinder_axes) if (self.mesh is not None and hasattr(self.mesh, "cylinder_axes")) else []
        self._measure_build_gen += 1
        gen = self._measure_build_gen
        self._measure_inflight = (epoch, bool(prebuild_topology))

        def _worker():
            try:
                all_p = np.concatenate(pos_parts, axis=0)
                sc = MeasureScene(all_p, None, cylinder_axes=axes, prebuild_topology=prebuild_topology)
                wx.CallAfter(self._on_measure_scene_ready, gen, sc)
            except Exception:
                wx.CallAfter(self._on_measure_scene_failed, gen)

        threading.Thread(target=_worker, daemon=True, name="viewer2-measure-bvh").start()

    def _on_measure_scene_ready(self, gen: int, scene: MeasureScene):
        if not self or self.IsBeingDeleted() or gen != self._measure_build_gen:
            return
        self._measure_inflight = None
        self._measure_scene = scene
        self._measure_scene_dirty = False

    def _on_measure_scene_failed(self, gen: int):
        if not self or self.IsBeingDeleted() or gen != self._measure_build_gen:
            return
        self._measure_inflight = None

    def _ensure_measure_scene(self) -> MeasureScene:
        if self._measure_scene is not None and not self._measure_scene_dirty:
            if not getattr(self._measure_scene, "_adj_built", False):
                self._measure_scene._ensure_topology()
                self._measure_build_gen += 1
                self._measure_inflight = None
            return self._measure_scene
        pos_parts = self._collect_measure_positions(copy_arrays=False)
        all_p = np.concatenate(pos_parts, axis=0) if pos_parts else None
        axes = list(self.mesh.cylinder_axes) if (self.mesh is not None and hasattr(self.mesh, "cylinder_axes")) else []
        self._measure_build_gen += 1
        self._measure_inflight = None
        self._measure_scene = MeasureScene(all_p, None, cylinder_axes=axes, prebuild_topology=True)
        self._measure_scene_dirty = False
        return self._measure_scene

    def capture_png(self, filepath: str) -> bool:
        if self._closing or self.IsBeingDeleted() or not self.IsShownOnScreen() or not _NUMPY_AVAILABLE:
            return False
        w, h = self.GetClientSize()
        if w <= 0 or h <= 0:
            return False
        try:
            if not self.SetCurrent(self.context):
                return False
            self._render_scene(w, h)
            glFlush()
            scale = self._fb_scale()
            pw = max(1, int(round(w * scale)))
            ph = max(1, int(round(h * scale)))
            glReadBuffer(GL_BACK)
            glPixelStorei(GL_PACK_ALIGNMENT, 1)
            try:
                raw = glReadPixels(0, 0, pw, ph, GL_RGB, GL_UNSIGNED_BYTE)
            finally:
                try:
                    glPixelStorei(GL_PACK_ALIGNMENT, 4)
                except Exception:
                    pass
            if raw is None:
                return False
            if isinstance(raw, (bytes, bytearray, memoryview)):
                raw_bytes = bytes(raw)
            else:
                raw_bytes = np.asarray(raw, dtype=np.uint8).tobytes()
            expected = pw * ph * 3
            if len(raw_bytes) < expected:
                return False
            arr = np.frombuffer(raw_bytes[:expected], dtype=np.uint8).reshape((ph, pw, 3))[::-1]
            img = wx.Image(pw, ph, np.ascontiguousarray(arr, dtype=np.uint8).tobytes())
            return bool(img.SaveFile(filepath, wx.BITMAP_TYPE_PNG))
        except Exception:
            return False

    # -------------------------------------------------------------------------
    # Rendering Pipeline (Gradient Backdrop, GLSL Lighting, Depth-Primed Glass, SolidWorks Styles)
    # -------------------------------------------------------------------------

    def _draw_gradient_background(self):
        """Draw exact KiCad 3D Viewer vertical backdrop gradient (from user's KiCad config) or Dark Studio."""
        if self.background_theme == "light":
            top_c = _KICAD_BG_TOP
            bot_c = _KICAD_BG_BOT
        else:
            top_c = (0.14, 0.16, 0.20)
            bot_c = (0.24, 0.27, 0.33)

        self._unbind_shader()
        glDisable(GL_DEPTH_TEST)
        glDepthMask(GL_FALSE)
        glDisable(GL_LIGHTING)
        glDisable(GL_CLIP_PLANE0)

        glMatrixMode(GL_PROJECTION)
        glPushMatrix()
        glLoadIdentity()
        glOrtho(-1.0, 1.0, -1.0, 1.0, -1.0, 1.0)
        glMatrixMode(GL_MODELVIEW)
        glPushMatrix()
        glLoadIdentity()

        glBegin(GL_QUADS)
        glColor3f(*bot_c)
        glVertex2f(-1.0, -1.0)
        glColor3f(*bot_c)
        glVertex2f(1.0, -1.0)
        glColor3f(*top_c)
        glVertex2f(1.0, 1.0)
        glColor3f(*top_c)
        glVertex2f(-1.0, 1.0)
        glEnd()

        glPopMatrix()
        glMatrixMode(GL_PROJECTION)
        glPopMatrix()
        glMatrixMode(GL_MODELVIEW)

        glDepthMask(GL_TRUE)
        glEnable(GL_DEPTH_TEST)
        glEnable(GL_LIGHTING)

    def _bind_studio_shader(self, alpha: float, mat_mode: int, clip_eq):
        if self._shader is None:
            if clip_eq is not None:
                glEnable(GL_CLIP_PLANE0)
            return False
        # Fragment shader performs exact world-space discard; disable hardware GL_CLIP_PLANE0
        # during shader draws to avoid redundant double-clipping across GPU drivers.
        glDisable(GL_CLIP_PLANE0)
        sh = self._shader
        glUseProgram(sh["program"])
        glUniform1f(sh["u_alpha"], float(alpha))
        glUniform1i(sh["u_mat_mode"], int(mat_mode))
        glUniform1i(sh["u_is_ortho"], 1 if self.orthographic else 0)
        if clip_eq is not None:
            glUniform1i(sh["u_clip_enabled"], 1)
            glUniform4f(sh["u_clip_plane"], float(clip_eq[0]), float(clip_eq[1]), float(clip_eq[2]), float(clip_eq[3]))
        else:
            glUniform1i(sh["u_clip_enabled"], 0)
        return True

    def _unbind_shader(self):
        if self._shader is not None:
            glUseProgram(0)

    def _draw_translucent_glass(
        self,
        buf: _GLBufferSet,
        alpha: float,
        mat_mode: int,
        clip_eq,
        draw_edges: bool,
        *,
        single_layer: bool = True,
        stencil_ref: int = 0,
    ):
        """
        Render a translucent layer cleanly:
          - Single translucent layer (`X-Ray PCB`, `Ghost ICs`, or 1 enclosure over opaque PCB):
            Depth-Primed Glass (Pass A closest-Z prepass + Pass B `GL_LEQUAL` blend).
          - Multiple overlapping translucent layers (`All Ghost` or translucent enclosure + Ghost PCB/ICs):
            Keep `glDepthMask(GL_FALSE)` against Pass 1 opaque Z so outer/earlier shells never occlude
            inner/later translucent layers, while culling back faces (`GL_CW` outward winding under Y-flip)
            with a per-layer stencil single-hit guard so closed solids never double-stack internally.
        """
        if buf.vcount <= 0 or alpha <= 0.015:
            return

        if single_layer:
            if draw_edges and buf.ecount > 0:
                glEnable(GL_POLYGON_OFFSET_FILL)
                glPolygonOffset(1.0, 1.0)

            used_sh = self._bind_studio_shader(1.0, mat_mode, clip_eq)
            glColorMask(GL_FALSE, GL_FALSE, GL_FALSE, GL_FALSE)
            glDepthMask(GL_TRUE)
            glDepthFunc(GL_LESS)
            glDisable(GL_BLEND)
            buf.draw_fill(alpha=1.0, use_shader=used_sh)

            glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE)
            glDepthMask(GL_FALSE)
            glDepthFunc(GL_LEQUAL)
            glEnable(GL_BLEND)
            glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
            used_sh = self._bind_studio_shader(alpha, mat_mode, clip_eq)
            buf.draw_fill(alpha=alpha, use_shader=used_sh)
            self._unbind_shader()
            if clip_eq is not None:
                glEnable(GL_CLIP_PLANE0)

            if draw_edges and buf.ecount > 0:
                glDisable(GL_POLYGON_OFFSET_FILL)
                glDisable(GL_LIGHTING)
                edge_alpha = min(0.78, alpha + 0.28)
                ec = (0.14, 0.18, 0.24, edge_alpha) if self.background_theme == "light" else (0.76, 0.84, 0.94, edge_alpha)
                buf.draw_edges(ec, line_width=1.05)
                glEnable(GL_LIGHTING)

            glDepthMask(GL_TRUE)
            glDisable(GL_BLEND)
            return

        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE)
        glDepthMask(GL_FALSE)
        glDepthFunc(GL_LEQUAL)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)

        use_stencil = (stencil_ref > 0 and self._stencil_bits > 0)
        if use_stencil:
            glEnable(GL_STENCIL_TEST)
            glStencilMask(0xFF)
            glStencilFunc(GL_NOTEQUAL, int(stencil_ref), 0xFF)
            glStencilOp(GL_KEEP, GL_KEEP, GL_REPLACE)

        glFrontFace(GL_CW)
        glEnable(GL_CULL_FACE)
        used_sh = self._bind_studio_shader(alpha, mat_mode, clip_eq)
        glCullFace(GL_BACK)
        buf.draw_fill(alpha=alpha, use_shader=used_sh)
        if use_stencil:
            glCullFace(GL_FRONT)
            buf.draw_fill(alpha=alpha, use_shader=used_sh)
        self._unbind_shader()
        glDisable(GL_CULL_FACE)
        glFrontFace(GL_CCW)

        if use_stencil:
            glDisable(GL_STENCIL_TEST)
        if clip_eq is not None:
            glEnable(GL_CLIP_PLANE0)

        if draw_edges and buf.ecount > 0:
            glDisable(GL_LIGHTING)
            edge_alpha = min(0.72, alpha + 0.24)
            ec = (0.14, 0.18, 0.24, edge_alpha) if self.background_theme == "light" else (0.76, 0.84, 0.94, edge_alpha)
            buf.draw_edges(ec, line_width=1.05)
            glEnable(GL_LIGHTING)

        glDepthMask(GL_TRUE)
        glDisable(GL_BLEND)

    def _render_solidworks_wireframe_mode(self, clip_eq):
        """Render SolidWorks Hidden Lines Removed (HLR) or Hidden Lines Visible (HLV / Wireframe)."""
        active_bufs: list[_GLBufferSet] = []
        if self._buf_copper.vcount > 0:
            active_bufs.append(self._buf_copper)
        if self.board_opacity > 0.015 and self._buf_substrate.vcount > 0:
            active_bufs.append(self._buf_substrate)
        if self.models_opacity > 0.015 and self._buf_models.vcount > 0:
            active_bufs.append(self._buf_models)
        for item in self._ext_buffers:
            if item.get("enabled", True) and item["opacity"] > 0.015 and item["buf"].vcount > 0:
                active_bufs.append(item["buf"])

        self._unbind_shader()
        glDisable(GL_LIGHTING)

        # Step 1: Invisible depth-only occlusion pass (polygon offset pushes faces behind edges)
        glColorMask(GL_FALSE, GL_FALSE, GL_FALSE, GL_FALSE)
        glDepthMask(GL_TRUE)
        glEnable(GL_POLYGON_OFFSET_FILL)
        glPolygonOffset(1.6, 2.0)
        for b in active_bufs:
            b.draw_depth_only()
        glDisable(GL_POLYGON_OFFSET_FILL)
        glColorMask(GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE)

        is_light = (self.background_theme == "light")
        vis_col = (0.10, 0.14, 0.20, 0.96) if is_light else (0.90, 0.94, 0.99, 0.95)
        hid_col = (0.40, 0.46, 0.55, 0.34) if is_light else (0.48, 0.56, 0.68, 0.34)

        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
        glDepthMask(GL_FALSE)

        # Step 2 (Wireframe / HLV only): dashed subtle hidden edges behind the depth surface
        if self.display_style == "wireframe":
            glDepthFunc(GL_GREATER)
            glEnable(GL_LINE_STIPPLE)
            glLineStipple(1, 0xAAAA)
            for b in active_bufs:
                b.draw_edges(hid_col, line_width=0.95)
            glDisable(GL_LINE_STIPPLE)

        # Step 3: crisp visible front CAD feature edges
        glDepthFunc(GL_LEQUAL)
        for b in active_bufs:
            b.draw_edges(vis_col, line_width=1.3)

        glDepthMask(GL_TRUE)
        glDepthFunc(GL_LEQUAL)
        glDisable(GL_BLEND)
        glEnable(GL_LIGHTING)

    def _draw_section_frame(self):
        if not self.section_enabled:
            return
        bounds = self.get_scene_bounds()
        if bounds is None:
            return
        (x0, y0, z0), (x1, y1, z1) = bounds
        pad = max(2.0, max(x1 - x0, y1 - y0, z1 - z0) * 0.05)
        x0, x1 = x0 - pad, x1 + pad
        y0, y1 = y0 - pad, y1 + pad
        z0, z1 = z0 - pad, z1 + pad
        p = float(self.section_pos)

        if self.section_axis == "X":
            quad = [(p, y0, z0), (p, y1, z0), (p, y1, z1), (p, y0, z1)]
        elif self.section_axis == "Y":
            quad = [(x0, p, z0), (x1, p, z0), (x1, p, z1), (x0, p, z1)]
        else:
            quad = [(x0, y0, p), (x1, y0, p), (x1, y1, p), (x0, y1, p)]

        self._unbind_shader()
        glDisable(GL_LIGHTING)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
        glDepthMask(GL_FALSE)
        glColor4f(0.10, 0.62, 0.95, 0.08)
        glBegin(GL_QUADS)
        for v in quad:
            glVertex3f(v[0], v[1], v[2])
        glEnd()
        glDepthMask(GL_TRUE)
        glLineWidth(1.6)
        glColor4f(0.08, 0.56, 0.92, 0.80)
        glBegin(GL_LINE_LOOP)
        for v in quad:
            glVertex3f(v[0], v[1], v[2])
        glEnd()
        glDisable(GL_BLEND)
        glEnable(GL_LIGHTING)

    def _draw_highlights(self):
        if not self._highlight_loops:
            return
        self._unbind_shader()
        glDisable(GL_LIGHTING)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
        r, g, b = self._highlight_color
        glLineWidth(3.0)
        glColor4f(r, g, b, 0.96)
        for loop in self._highlight_loops:
            if len(loop) < 2:
                continue
            glBegin(GL_LINE_LOOP)
            for pt in loop:
                glVertex3f(pt[0], pt[1], pt[2])
            glEnd()
        glLineWidth(1.0)
        glDisable(GL_BLEND)
        glEnable(GL_LIGHTING)

    def _draw_pick_entity(
        self,
        ent: PickEntity,
        color_rgb: tuple[float, float, float],
        is_hover: bool = False,
        clip_eq=None,
    ):
        r, g, b = color_rgb
        alpha_fill = 0.24 if is_hover else 0.36
        alpha_line = 0.78 if is_hover else 1.0

        self._unbind_shader()
        glDisable(GL_LIGHTING)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)

        if ent.kind == "point":
            glDisable(GL_DEPTH_TEST)
            glPointSize(9.0 if not is_hover else 7.0)
            glColor4f(r, g, b, alpha_line)
            glBegin(GL_POINTS)
            glVertex3f(float(ent.point[0]), float(ent.point[1]), float(ent.point[2]))
            glEnd()
            s = max(0.35, self.camera_distance * 0.012)
            px, py, pz = float(ent.point[0]), float(ent.point[1]), float(ent.point[2])
            glLineWidth(2.0)
            glBegin(GL_LINES)
            glVertex3f(px - s, py, pz)
            glVertex3f(px + s, py, pz)
            glVertex3f(px, py - s, pz)
            glVertex3f(px, py + s, pz)
            glVertex3f(px, py, pz - s)
            glVertex3f(px, py, pz + s)
            glEnd()
            glEnable(GL_DEPTH_TEST)

        elif ent.kind == "line" and ent.p0 is not None and ent.p1 is not None:
            glDisable(GL_DEPTH_TEST)
            glLineWidth(3.5 if not is_hover else 2.5)
            glColor4f(r, g, b, alpha_line)
            glBegin(GL_LINES)
            glVertex3f(float(ent.p0[0]), float(ent.p0[1]), float(ent.p0[2]))
            glVertex3f(float(ent.p1[0]), float(ent.p1[1]), float(ent.p1[2]))
            glEnd()
            glPointSize(6.5)
            glBegin(GL_POINTS)
            glVertex3f(float(ent.p0[0]), float(ent.p0[1]), float(ent.p0[2]))
            glVertex3f(float(ent.p1[0]), float(ent.p1[1]), float(ent.p1[2]))
            glEnd()
            glEnable(GL_DEPTH_TEST)

        elif ent.kind == "plane" and ent.patch_tris is not None and len(ent.patch_tris) > 0:
            if clip_eq is not None:
                glEnable(GL_CLIP_PLANE0)
            glEnable(GL_POLYGON_OFFSET_FILL)
            glPolygonOffset(-2.0, -2.0)
            glDepthMask(GL_FALSE)
            glColor4f(r, g, b, alpha_fill)
            glEnableClientState(GL_VERTEX_ARRAY)
            flat = np.ascontiguousarray(ent.patch_tris.reshape(-1, 3), dtype=np.float32)
            glVertexPointer(3, GL_FLOAT, 0, flat)
            glDrawArrays(GL_TRIANGLES, 0, len(flat))
            glDisableClientState(GL_VERTEX_ARRAY)
            glDepthMask(GL_TRUE)
            glDisable(GL_POLYGON_OFFSET_FILL)
            if clip_eq is not None:
                glDisable(GL_CLIP_PLANE0)

            if ent.normal is not None:
                nlen = max(1.0, self.camera_distance * 0.04)
                p0 = ent.point
                p1 = p0 + ent.normal * nlen
                glLineWidth(2.0)
                glColor4f(r, g, b, alpha_line)
                glBegin(GL_LINES)
                glVertex3f(float(p0[0]), float(p0[1]), float(p0[2]))
                glVertex3f(float(p1[0]), float(p1[1]), float(p1[2]))
                glEnd()

        elif ent.kind == "axis" and ent.direction is not None:
            if ent.patch_tris is not None and len(ent.patch_tris) > 0:
                if clip_eq is not None:
                    glEnable(GL_CLIP_PLANE0)
                glEnable(GL_POLYGON_OFFSET_FILL)
                glPolygonOffset(-2.0, -2.0)
                glDepthMask(GL_FALSE)
                glColor4f(r, g, b, alpha_fill * 0.8)
                glEnableClientState(GL_VERTEX_ARRAY)
                flat = np.ascontiguousarray(ent.patch_tris.reshape(-1, 3), dtype=np.float32)
                glVertexPointer(3, GL_FLOAT, 0, flat)
                glDrawArrays(GL_TRIANGLES, 0, len(flat))
                glDisableClientState(GL_VERTEX_ARRAY)
                glDepthMask(GL_TRUE)
                glDisable(GL_POLYGON_OFFSET_FILL)
                if clip_eq is not None:
                    glDisable(GL_CLIP_PLANE0)

            glDisable(GL_DEPTH_TEST)
            ext = max(2.5, ent.length * 0.6, self.camera_distance * 0.06)
            pa = ent.point - ent.direction * ext
            pb = ent.point + ent.direction * ext
            glLineWidth(2.8 if not is_hover else 2.0)
            glColor4f(r, g, b, alpha_line)
            glEnable(GL_LINE_STIPPLE)
            glLineStipple(2, 0xF0F0)
            glBegin(GL_LINES)
            glVertex3f(float(pa[0]), float(pa[1]), float(pa[2]))
            glVertex3f(float(pb[0]), float(pb[1]), float(pb[2]))
            glEnd()
            glDisable(GL_LINE_STIPPLE)

            if ent.radius > 0.05:
                d = ent.direction
                ref = np.array([1.0, 0.0, 0.0]) if abs(d[0]) < 0.85 else np.array([0.0, 1.0, 0.0])
                u = np.cross(d, ref)
                u /= np.linalg.norm(u)
                v = np.cross(d, u)
                glLineWidth(2.0)
                glBegin(GL_LINE_LOOP)
                for k in range(28):
                    ang = 2.0 * math.pi * k / 28.0
                    pt = ent.point + ent.radius * (math.cos(ang) * u + math.sin(ang) * v)
                    glVertex3f(float(pt[0]), float(pt[1]), float(pt[2]))
                glEnd()
            glEnable(GL_DEPTH_TEST)

        glLineWidth(1.0)
        glPointSize(1.0)
        glDisable(GL_BLEND)
        glEnable(GL_LIGHTING)

    def _draw_measure_overlays(self, width: int, height: int, clip_eq=None):
        if not self.measure_active and self._measure_e1 is None and self._measure_e2 is None:
            return
        if self._measure_hover is not None and self.measure_active:
            self._draw_pick_entity(self._measure_hover, (0.05, 0.72, 0.95), is_hover=True, clip_eq=clip_eq)
        if self._measure_e1 is not None:
            self._draw_pick_entity(self._measure_e1, (0.05, 0.56, 0.95), is_hover=False, clip_eq=clip_eq)
        if self._measure_e2 is not None:
            self._draw_pick_entity(self._measure_e2, (0.96, 0.48, 0.06), is_hover=False, clip_eq=clip_eq)

        callouts: list[tuple[float, float, str, tuple[int, int, int], bool]] = []
        proj = self.make_project_fn()
        res = self._measure_result

        # Single-entity quick SolidWorks badge after 1st click
        if self._measure_e1 is not None and self._measure_e2 is None:
            e1 = self._measure_e1
            sp = proj(e1.point)
            if sp is not None:
                if e1.kind == "axis" and e1.radius > 0:
                    lbl = f"Ø {e1.radius * 2.0:.3f} mm  (R {e1.radius:.3f})"
                elif e1.kind == "line":
                    lbl = f"L = {e1.length:.3f} mm"
                elif e1.kind == "plane":
                    lbl = f"Area = {e1.area:.2f} mm²"
                else:
                    lbl = f"({e1.point[0]:.2f}, {e1.point[1]:.2f}, {e1.point[2]:.2f})"
                callouts.append((sp[0], sp[1], lbl, (22, 130, 220), True))

        if res is not None and res.dim_p1 is not None and res.dim_p2 is not None:
            p1 = np.asarray(res.dim_p1, dtype=np.float64)
            p2 = np.asarray(res.dim_p2, dtype=np.float64)
            dv = p2 - p1
            dist_3d = float(np.linalg.norm(dv))
            dx, dy, dz = abs(float(dv[0])), abs(float(dv[1])), abs(float(dv[2]))

            self._unbind_shader()
            glDisable(GL_LIGHTING)
            glDisable(GL_DEPTH_TEST)

            # 1. SolidWorks Orthogonal dX (Red), dY (Green), dZ (Blue) step triad!
            if self.measure_show_xyz and dist_3d > 1e-4:
                c_x = np.array([p2[0], p1[1], p1[2]], dtype=np.float64)
                c_xy = np.array([p2[0], p2[1], p1[2]], dtype=np.float64)

                # Dashed axis-aligned projection legs
                glEnable(GL_LINE_STIPPLE)
                glLineStipple(1, 0xF0F0)
                glLineWidth(2.2)

                if dx > 0.005:
                    glColor3f(0.88, 0.16, 0.16)
                    glBegin(GL_LINES)
                    glVertex3f(float(p1[0]), float(p1[1]), float(p1[2]))
                    glVertex3f(float(c_x[0]), float(c_x[1]), float(c_x[2]))
                    glEnd()
                    sp = proj(0.5 * (p1 + c_x))
                    if sp is not None:
                        callouts.append((sp[0], sp[1], f"dX: {dx:.3f}", (215, 38, 38), False))

                if dy > 0.005:
                    glColor3f(0.10, 0.66, 0.24)
                    glBegin(GL_LINES)
                    glVertex3f(float(c_x[0]), float(c_x[1]), float(c_x[2]))
                    glVertex3f(float(c_xy[0]), float(c_xy[1]), float(c_xy[2]))
                    glEnd()
                    sp = proj(0.5 * (c_x + c_xy))
                    if sp is not None:
                        callouts.append((sp[0], sp[1], f"dY: {dy:.3f}", (20, 150, 62), False))

                if dz > 0.005:
                    glColor3f(0.14, 0.44, 0.94)
                    glBegin(GL_LINES)
                    glVertex3f(float(c_xy[0]), float(c_xy[1]), float(c_xy[2]))
                    glVertex3f(float(p2[0]), float(p2[1]), float(p2[2]))
                    glEnd()
                    sp = proj(0.5 * (c_xy + p2))
                    if sp is not None:
                        callouts.append((sp[0], sp[1], f"dZ: {dz:.3f}", (34, 102, 224), False))

                glDisable(GL_LINE_STIPPLE)

                # Small corner vertices on the dX/dY/dZ polyline
                glPointSize(5.0)
                glColor3f(0.45, 0.48, 0.55)
                glBegin(GL_POINTS)
                if dx > 0.005 and (dy > 0.005 or dz > 0.005):
                    glVertex3f(float(c_x[0]), float(c_x[1]), float(c_x[2]))
                if dy > 0.005 and dz > 0.005:
                    glVertex3f(float(c_xy[0]), float(c_xy[1]), float(c_xy[2]))
                glEnd()

            # 2. Primary direct dimension line + 3D arrowheads
            is_light = (self.background_theme == "light")
            main_col = (0.12, 0.14, 0.18) if is_light else (1.0, 0.92, 0.22)
            glLineWidth(2.8)
            glColor3f(*main_col)
            glBegin(GL_LINES)
            glVertex3f(float(p1[0]), float(p1[1]), float(p1[2]))
            glVertex3f(float(p2[0]), float(p2[1]), float(p2[2]))
            glEnd()

            # Draw crisp endpoint arrowheads perpendicular to camera view
            if dist_3d > 0.2:
                u_dir = dv / dist_3d
                _, _, cam_back = self._camera_basis_world()
                side = np.cross(u_dir, cam_back)
                sn = float(np.linalg.norm(side))
                if sn > 1e-6:
                    side /= sn
                    arr_l = min(dist_3d * 0.28, max(0.55, self.camera_distance * 0.018))
                    arr_w = arr_l * 0.42
                    glLineWidth(2.2)
                    glBegin(GL_LINES)
                    for end_p, sgn in ((p1, 1.0), (p2, -1.0)):
                        b1 = end_p + sgn * arr_l * u_dir + arr_w * side
                        b2 = end_p + sgn * arr_l * u_dir - arr_w * side
                        glVertex3f(float(end_p[0]), float(end_p[1]), float(end_p[2]))
                        glVertex3f(float(b1[0]), float(b1[1]), float(b1[2]))
                        glVertex3f(float(end_p[0]), float(end_p[1]), float(end_p[2]))
                        glVertex3f(float(b2[0]), float(b2[1]), float(b2[2]))
                    glEnd()

            # Right-angle perpendicular tick at foot point (Point-Face / Face-Face / Point-Edge)
            if res.right_angle_at is not None and dist_3d > 0.2:
                foot = np.asarray(res.right_angle_at, dtype=np.float64)
                other = p1 if float(np.linalg.norm(foot - p2)) < float(np.linalg.norm(foot - p1)) else p2
                n_vec = (other - foot) / max(1e-9, float(np.linalg.norm(other - foot)))
                t_vec = None
                if res.aux_axis is not None:
                    aux = np.asarray(res.aux_axis, dtype=np.float64)
                    cand = aux - float(np.dot(aux, n_vec)) * n_vec
                    cn = float(np.linalg.norm(cand))
                    if cn > 1e-6:
                        t_vec = cand / cn
                if t_vec is None:
                    ref = np.array([1.0, 0.0, 0.0]) if abs(n_vec[0]) < 0.85 else np.array([0.0, 1.0, 0.0])
                    t_vec = np.cross(n_vec, ref)
                    t_vec /= max(1e-9, float(np.linalg.norm(t_vec)))
                sq = min(dist_3d * 0.25, max(0.45, self.camera_distance * 0.014))
                c1 = foot + sq * n_vec
                c2 = foot + sq * n_vec + sq * t_vec
                c3 = foot + sq * t_vec
                glLineWidth(1.6)
                glColor3f(0.85, 0.52, 0.05)
                glBegin(GL_LINE_STRIP)
                glVertex3f(float(c1[0]), float(c1[1]), float(c1[2]))
                glVertex3f(float(c2[0]), float(c2[1]), float(c2[2]))
                glVertex3f(float(c3[0]), float(c3[1]), float(c3[2]))
                glEnd()

            glPointSize(7.5)
            glColor3f(*main_col)
            glBegin(GL_POINTS)
            glVertex3f(float(p1[0]), float(p1[1]), float(p1[2]))
            glVertex3f(float(p2[0]), float(p2[1]), float(p2[2]))
            glEnd()

            glLineWidth(1.0)
            glPointSize(1.0)
            glEnable(GL_DEPTH_TEST)
            glEnable(GL_LIGHTING)

            # Primary callout badge on the direct dimension midpoint!
            if self._measure_e2 is not None:
                mid = 0.5 * (p1 + p2)
                sp = proj(mid)
                if sp is not None:
                    ang_parts = [p.strip() for p in res.headline.split("|") if "Angle:" in p]
                    if ang_parts and "Parallel" not in res.headline and dist_3d < 1e-4:
                        main_lbl = ang_parts[0].replace("Angle:", "∠").strip()
                    elif "Parallel" in res.headline:
                        main_lbl = f"D = {dist_3d:.3f} mm (∥)"
                    elif ang_parts:
                        ang_txt = f" · {ang_parts[0].replace('Angle:', '∠').strip()}"
                        main_lbl = f"D = {dist_3d:.3f} mm{ang_txt}"
                    else:
                        main_lbl = f"D = {dist_3d:.3f} mm"
                    callouts.append((sp[0], sp[1], main_lbl, (218, 148, 12), True))

        if callouts:
            self._draw_screen_callouts(callouts, width, height)

    def _draw_orbit_pivot(self):
        """Draw subtle SolidWorks-style 3D orbit center marker while actively rotating."""
        if (
            self.mouse_mode != "rotate"
            or not self._dragged
            or self._orbit_pivot is None
            or not _NUMPY_AVAILABLE
        ):
            return
        px, py, pz = float(self._orbit_pivot[0]), float(self._orbit_pivot[1]), float(self._orbit_pivot[2])
        right, up, _ = self._camera_basis_world()
        arm = max(0.35, self.camera_distance * 0.014)

        self._unbind_shader()
        glDisable(GL_LIGHTING)
        glDisable(GL_DEPTH_TEST)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)

        # Crisp SolidWorks-style magenta-orange crosshair + center dot at active rotation pivot
        glLineWidth(1.8)
        glColor4f(0.96, 0.36, 0.14, 0.90)
        glBegin(GL_LINES)
        for vec in (right, up):
            a = self._orbit_pivot - vec * arm
            b = self._orbit_pivot + vec * arm
            glVertex3f(float(a[0]), float(a[1]), float(a[2]))
            glVertex3f(float(b[0]), float(b[1]), float(b[2]))
        glEnd()

        glPointSize(7.5)
        glColor4f(0.98, 0.32, 0.12, 0.95)
        glBegin(GL_POINTS)
        glVertex3f(px, py, pz)
        glEnd()

        glPointSize(3.5)
        glColor4f(1.0, 0.96, 0.92, 0.98)
        glBegin(GL_POINTS)
        glVertex3f(px, py, pz)
        glEnd()

        glPointSize(1.0)
        glLineWidth(1.0)
        glDisable(GL_BLEND)
        glEnable(GL_DEPTH_TEST)
        glEnable(GL_LIGHTING)

    def _draw_hud_triad(self, phys_width: int, phys_height: int, scale: float | None = None):
        if scale is None:
            scale = self._fb_scale()
        base_sz = max(72, min(96, int(min(phys_width, phys_height) / max(1.0, scale)) // 5))
        triad_sz = max(48, min(min(phys_width, phys_height) // 3, int(round(base_sz * scale))))
        margin = max(6, int(round(8 * scale)))
        glViewport(margin, margin, triad_sz, triad_sz)
        # Scope depth clear strictly to the triad box so the main scene depth buffer stays intact
        # for instant <0.05ms SolidWorks orbit-pivot surface picking!
        glEnable(GL_SCISSOR_TEST)
        glScissor(margin, margin, triad_sz, triad_sz)
        glClear(GL_DEPTH_BUFFER_BIT)
        glDisable(GL_SCISSOR_TEST)

        self._unbind_shader()
        glMatrixMode(GL_PROJECTION)
        glPushMatrix()
        glLoadIdentity()
        glOrtho(-1.65, 1.65, -1.65, 1.65, -10.0, 10.0)

        glMatrixMode(GL_MODELVIEW)
        glPushMatrix()
        glLoadIdentity()
        if _NUMPY_AVAILABLE:
            glMultMatrixd(self._cam_gl_matrix4())
        else:
            glRotatef(self._rot_x_deg, 1.0, 0.0, 0.0)
            glRotatef(self._rot_z_deg, 0.0, 0.0, 1.0)
        glScalef(1.0, -1.0, 1.0)

        glDisable(GL_LIGHTING)
        glLineWidth(2.4)
        axes_spec = (
            ("X", (1.0, 0.0, 0.0), (0.86, 0.18, 0.18)),
            ("Y", (0.0, 1.0, 0.0), (0.14, 0.68, 0.24)),
            ("Z", (0.0, 0.0, 1.0), (0.16, 0.44, 0.92)),
        )
        glBegin(GL_LINES)
        for _, vec, col in axes_spec:
            glColor3f(*col)
            glVertex3f(0.0, 0.0, 0.0)
            glVertex3f(vec[0] * 1.05, vec[1] * 1.05, vec[2] * 1.05)
        glEnd()

        glPointSize(5.0)
        glBegin(GL_POINTS)
        for _, vec, col in axes_spec:
            glColor3f(*col)
            glVertex3f(vec[0] * 1.05, vec[1] * 1.05, vec[2] * 1.05)
        glEnd()
        glPointSize(1.0)

        right, up, _ = self._camera_basis_world()
        glLineWidth(1.8)
        gs = 0.19
        for lbl, vec, col in axes_spec:
            tip = np.array(vec, dtype=np.float64) * 1.32
            glColor3f(*col)
            glBegin(GL_LINES)
            for (x0, y0), (x1, y1) in _HUD_GLYPHS[lbl]:
                p0 = tip + (x0 * gs) * right + (y0 * gs) * up
                p1 = tip + (x1 * gs) * right + (y1 * gs) * up
                glVertex3f(float(p0[0]), float(p0[1]), float(p0[2]))
                glVertex3f(float(p1[0]), float(p1[1]), float(p1[2]))
            glEnd()

        glLineWidth(1.0)
        glEnable(GL_LIGHTING)
        glPopMatrix()
        glMatrixMode(GL_PROJECTION)
        glPopMatrix()
        glMatrixMode(GL_MODELVIEW)
        glViewport(0, 0, phys_width, phys_height)

    def _render_scene(self, width: int, height: int):
        if width <= 0 or height <= 0:
            return
        if not self.initialized:
            self.init_gl()
        self._flush_retired_vbos()
        if self._gl_dirty:
            self._upload_mesh_buffers()
            self._gl_dirty = False
        self._upload_dirty_ext_buffers()

        glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
        scale = self._fb_scale()
        phys_w = max(1, int(round(width * scale)))
        phys_h = max(1, int(round(height * scale)))
        glViewport(0, 0, phys_w, phys_h)

        # Studio Gradient Backdrop
        self._draw_gradient_background()

        aspect = width / float(height)
        near, far = self._compute_near_far()
        glMatrixMode(GL_PROJECTION)
        glLoadIdentity()
        if self.orthographic:
            half_h = self.camera_distance * math.tan(math.radians(22.5))
            half_w = half_h * aspect
            glOrtho(-half_w, half_w, -half_h, half_h, near, far)
        else:
            gluPerspective(45.0, aspect, near, far)

        glMatrixMode(GL_MODELVIEW)
        glLoadIdentity()
        glTranslatef(0.0, 0.0, -self.camera_distance)
        if _NUMPY_AVAILABLE:
            glMultMatrixd(self._cam_gl_matrix4())
        else:
            glRotatef(self._rot_x_deg, 1.0, 0.0, 0.0)
            glRotatef(self._rot_z_deg, 0.0, 0.0, 1.0)
        glScalef(1.0, -1.0, 1.0)
        glTranslatef(-self.camera_target[0], -self.camera_target[1], -self.camera_target[2])

        clip_eq = self.get_clip_plane_equation()
        if clip_eq is not None:
            glClipPlane(GL_CLIP_PLANE0, clip_eq)
            glEnable(GL_CLIP_PLANE0)
        else:
            glDisable(GL_CLIP_PLANE0)

        if self.display_style in ("hlr", "wireframe"):
            self._render_solidworks_wireframe_mode(clip_eq)
        else:
            show_edges = (self.display_style == "shaded_edges")
            edge_col_opaque = (0.10, 0.13, 0.17, 0.72) if self.background_theme == "light" else (0.06, 0.08, 0.10, 0.78)

            # Pass 1: Opaque geometry with KiCad-matched GLSL shader
            glDisable(GL_BLEND)
            glDepthMask(GL_TRUE)
            glDepthFunc(GL_LEQUAL)
            if show_edges:
                glEnable(GL_POLYGON_OFFSET_FILL)
                glPolygonOffset(1.0, 1.0)

            opaque_edge_bufs: list[_GLBufferSet] = []
            # Copper traces, ENIG pads, pours, stiffeners (always opaque)
            if self._buf_copper.vcount > 0:
                used = self._bind_studio_shader(1.0, 0, clip_eq)
                self._buf_copper.draw_fill(alpha=1.0, use_shader=used)
            # Board substrate (when opaque)
            if self.board_opacity >= 0.995 and self._buf_substrate.vcount > 0:
                used = self._bind_studio_shader(1.0, 1, clip_eq)
                self._buf_substrate.draw_fill(alpha=1.0, use_shader=used)
                opaque_edge_bufs.append(self._buf_substrate)
            # 3D component models (when opaque)
            if self.models_opacity >= 0.995 and self._buf_models.vcount > 0:
                used = self._bind_studio_shader(1.0, 2, clip_eq)
                self._buf_models.draw_fill(alpha=1.0, use_shader=used)
                opaque_edge_bufs.append(self._buf_models)
            # External STEP models (when opaque)
            for item in self._ext_buffers:
                if item.get("enabled", True) and item["opacity"] >= 0.995 and item["buf"].vcount > 0:
                    used = self._bind_studio_shader(1.0, 2, clip_eq)
                    item["buf"].draw_fill(alpha=1.0, use_shader=used)
                    opaque_edge_bufs.append(item["buf"])

            self._unbind_shader()
            if clip_eq is not None:
                glEnable(GL_CLIP_PLANE0)
            if show_edges:
                glDisable(GL_POLYGON_OFFSET_FILL)
                glDisable(GL_LIGHTING)
                glEnable(GL_BLEND)
                glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
                for eb in opaque_edge_bufs:
                    eb.draw_edges(edge_col_opaque, line_width=1.05)
                glDisable(GL_BLEND)
                glEnable(GL_LIGHTING)

            # Pass 2: Translucent layers sorted back-to-front along camera view (O(1) cached bounds)
            translucent_jobs: list[tuple[float, float, _GLBufferSet, float, int]] = []
            _, _, cam_back = self._camera_basis_world()
            t_arr = np.asarray(self.camera_target, dtype=np.float64)

            def _view_depth(buf: _GLBufferSet) -> float:
                if buf.center is not None:
                    return float(np.dot(buf.center - t_arr, cam_back))
                return 0.0

            if 0.015 < self.board_opacity < 0.995 and self._buf_substrate.vcount > 0:
                translucent_jobs.append((
                    _view_depth(self._buf_substrate),
                    self._buf_substrate.diag,
                    self._buf_substrate,
                    self.board_opacity,
                    1,
                ))
            if 0.015 < self.models_opacity < 0.995 and self._buf_models.vcount > 0:
                translucent_jobs.append((
                    _view_depth(self._buf_models),
                    self._buf_models.diag,
                    self._buf_models,
                    self.models_opacity,
                    2,
                ))
            for item in self._ext_buffers:
                if item.get("enabled", True) and 0.015 < item["opacity"] < 0.995 and item["buf"].vcount > 0:
                    ebuf = item["buf"]
                    translucent_jobs.append((
                        _view_depth(ebuf),
                        ebuf.diag,
                        ebuf,
                        item["opacity"],
                        2,
                    ))

            # Ascending dot(c - target, cam_back): farthest layer first, smaller inner shell before concentric outer shell
            translucent_jobs.sort(key=lambda j: (round(j[0], 2), j[1]))
            if len(translucent_jobs) == 1:
                _, _, t_buf, t_op, t_mode = translucent_jobs[0]
                self._draw_translucent_glass(t_buf, t_op, t_mode, clip_eq, draw_edges=show_edges, single_layer=True)
            elif len(translucent_jobs) > 1:
                if self._stencil_bits > 0:
                    glClearStencil(0)
                    glClear(GL_STENCIL_BUFFER_BIT)
                for idx, (_, _, t_buf, t_op, t_mode) in enumerate(translucent_jobs):
                    sref = (idx % 254) + 1
                    if idx > 0 and sref == 1 and self._stencil_bits > 0:
                        glClear(GL_STENCIL_BUFFER_BIT)
                    self._draw_translucent_glass(
                        t_buf,
                        t_op,
                        t_mode,
                        clip_eq,
                        draw_edges=show_edges,
                        single_layer=False,
                        stencil_ref=sref,
                    )

        # Selection highlight (respects section clip plane)
        self._draw_highlights()

        # Disable clip plane for section indicator frame, measure overlays, orbit pivot & HUD triad
        glDisable(GL_CLIP_PLANE0)
        self._draw_section_frame()
        self._draw_measure_overlays(width, height, clip_eq=clip_eq)
        self._draw_orbit_pivot()
        self._draw_hud_triad(phys_w, phys_h, scale=scale)

    def on_paint(self, event):
        if self.IsBeingDeleted():
            return
        wx.PaintDC(self)
        if self._closing or not self.IsShownOnScreen():
            return
        w, h = self.GetClientSize()
        if w <= 0 or h <= 0:
            return
        if not self.SetCurrent(self.context):
            return
        self._render_scene(w, h)
        self.SwapBuffers()

    def on_size(self, event):
        self.Refresh()
        event.Skip()

    def _on_capture_lost(self, event):
        was_rot = (self.mouse_mode == "rotate" and self._dragged)
        self.mouse_mode = None
        self.last_mouse_pos = None
        self.mouse_down_pos = None
        self._dragged = False
        self._orbit_pivot = None
        self._orbit_pivot_eye = None
        if was_rot:
            self.Refresh()

    # -------------------------------------------------------------------------
    # Mouse Interaction (SolidWorks Dynamic-Pivot Orbit, Screen Pan, Measure)
    # -------------------------------------------------------------------------

    def on_mouse(self, event):
        if self._closing or self.IsBeingDeleted():
            return

        if event.MiddleDClick() and self.mouse_mode is None:
            self.frame_camera()
            return

        if (event.LeftDown() or event.LeftDClick()) and self.mouse_mode is None:
            self.SetFocus()
            pos = event.GetPosition()
            self.last_mouse_pos = pos
            self.mouse_down_pos = pos
            self._dragged = False
            self.mouse_mode = "rotate"
            if _NUMPY_AVAILABLE:
                self._orbit_pivot = self._compute_orbit_pivot(pos.x, pos.y)
                R_eff = self._camera_rot_eff()
                t_arr = np.asarray(self.camera_target, dtype=np.float64)
                eye = t_arr + self.camera_distance * R_eff[2]
                self._orbit_pivot_eye = R_eff @ (self._orbit_pivot - eye)
            else:
                self._orbit_pivot = None
                self._orbit_pivot_eye = None
            if not self.HasCapture():
                self.CaptureMouse()
        elif event.MiddleDown() and self.mouse_mode is None:
            self.SetFocus()
            self.last_mouse_pos = event.GetPosition()
            self.mouse_down_pos = event.GetPosition()
            self._dragged = False
            self.mouse_mode = "pan"
            if not self.HasCapture():
                self.CaptureMouse()
        elif event.RightDown() and self.mouse_mode is None:
            self.SetFocus()
            self.last_mouse_pos = event.GetPosition()
            self.mouse_down_pos = event.GetPosition()
            self._dragged = False
            self.mouse_mode = "zoom"
            if not self.HasCapture():
                self.CaptureMouse()
        elif (
            (self.mouse_mode == "rotate" and event.LeftUp())
            or (self.mouse_mode == "pan" and event.MiddleUp())
            or (self.mouse_mode == "zoom" and event.RightUp())
        ):
            was_left_click = (self.mouse_mode == "rotate") and event.LeftUp() and (not self._dragged)
            was_orbit_drag = (self.mouse_mode == "rotate") and event.LeftUp() and self._dragged and (self._orbit_pivot is not None)
            self.mouse_mode = None
            self._dragged = False
            self._orbit_pivot = None
            self._orbit_pivot_eye = None
            if self.HasCapture():
                self.ReleaseMouse()
            if was_left_click and self.measure_active:
                pos = event.GetPosition()
                self._handle_measure_click(pos.x, pos.y)
            elif was_orbit_drag:
                self.Refresh()
        elif event.Dragging() and self.last_mouse_pos is not None:
            pos = event.GetPosition()
            dx = pos.x - self.last_mouse_pos.x
            dy = pos.y - self.last_mouse_pos.y
            if self.mouse_down_pos is not None:
                if abs(pos.x - self.mouse_down_pos.x) + abs(pos.y - self.mouse_down_pos.y) > 4:
                    self._dragged = True
            if self.mouse_mode == "rotate":
                self._orbit_by_screen_delta(dx, dy)
            elif self.mouse_mode == "pan":
                _, h = self.GetClientSize()
                world_per_px = (2.0 * self.camera_distance * math.tan(math.radians(22.5))) / max(1, h)
                right, up, _ = self._camera_basis_world()
                delta = (-dx * world_per_px) * right + (dy * world_per_px) * up
                self.camera_target[0] += float(delta[0])
                self.camera_target[1] += float(delta[1])
                self.camera_target[2] += float(delta[2])
            elif self.mouse_mode == "zoom":
                self.camera_distance *= 1.0 + dy * 0.01
                self.camera_distance = max(1.5, min(10000.0, self.camera_distance))
            self.last_mouse_pos = pos
            self.Refresh()
        elif event.Moving() and self.measure_active and _NUMPY_AVAILABLE:
            now = time.perf_counter()
            if now - self._last_hover_ts >= 0.045:
                self._last_hover_ts = now
                pos = event.GetPosition()
                self._handle_measure_hover(pos.x, pos.y)

    def _handle_measure_hover(self, mx: float, my: float):
        if (
            self._measure_scene is None
            or self._measure_scene_dirty
            or not getattr(self._measure_scene, "_adj_built", False)
        ):
            # Don't stall mouse motion on UI thread; kick off async BVH+topology build instead
            self.prewarm_measure_scene_async(prebuild_topology=True)
            return
        scene = self._measure_scene
        ro, rd = self.unproject_ray(mx, my)
        proj = self.make_project_fn()
        ent = scene.pick(
            ro, rd, proj, (mx, my),
            mode=self.measure_mode,
            clip_plane=self.get_clip_plane_equation(),
            is_hover=True,
        )
        prev_k = self._measure_hover.cache_key if self._measure_hover is not None else None
        new_k = ent.cache_key if ent is not None else None
        self._measure_hover = ent
        if new_k != prev_k:
            self.Refresh()

    def _handle_measure_click(self, mx: float, my: float):
        if not _NUMPY_AVAILABLE:
            return
        scene = self._ensure_measure_scene()
        ro, rd = self.unproject_ray(mx, my)
        proj = self.make_project_fn()
        ent = scene.pick(ro, rd, proj, (mx, my), mode=self.measure_mode, clip_plane=self.get_clip_plane_equation())
        if ent is None:
            return
        if self._measure_e1 is None or self._measure_e2 is not None:
            self._measure_e1 = ent
            self._measure_e2 = None
            self._measure_result = describe_single_entity(ent)
        else:
            self._measure_e2 = ent
            self._measure_result = measure_entities(self._measure_e1, self._measure_e2)
        if self._on_measure_update:
            self._on_measure_update(self._measure_e1, self._measure_e2, self._measure_result)
        self.Refresh()

    def on_wheel(self, event):
        if self._closing or self.IsBeingDeleted():
            return
        if event.GetWheelAxis() != wx.MOUSE_WHEEL_VERTICAL:
            event.Skip()
            return
        rotation = event.GetWheelRotation()
        if rotation == 0:
            return
        delta = event.GetWheelDelta() or 120
        steps = max(-6.0, min(6.0, float(rotation) / float(delta)))
        self.camera_distance *= math.pow(0.88, steps)
        self.camera_distance = max(1.5, min(10000.0, self.camera_distance))
        self.Refresh()

    def cleanup_gl(self):
        """Release GPU VBOs, textures, and shader while GL context is still valid."""
        self._closing = True
        self._measure_build_gen += 1
        self._measure_inflight = None
        if self.HasCapture():
            try:
                self.ReleaseMouse()
            except Exception:
                pass
        if self.initialized:
            try:
                if self.IsShownOnScreen() and self.SetCurrent(self.context):
                    self._flush_retired_vbos()
                    self._buf_copper.delete_vbos()
                    self._buf_substrate.delete_vbos()
                    self._buf_models.delete_vbos()
                    for item in self._ext_buffers:
                        item["buf"].delete_vbos()
                    self._clear_label_textures()
                    if self._shader is not None:
                        glDeleteProgram(self._shader["program"])
                        self._shader = None
            except Exception:
                pass
        self._retired_vbos.clear()
        self._buf_copper.detach_vbo_ids()
        self._buf_substrate.detach_vbo_ids()
        self._buf_models.detach_vbo_ids()
        for item in self._ext_buffers:
            item["buf"].detach_vbo_ids()
            item["dirty"] = True
        self._label_tex_cache.clear()
        self._shader = None
        self._gl_dirty = True
        self.initialized = False

    def on_destroy(self, event):
        self.cleanup_gl()
        event.Skip()


# =============================================================================
# Simple Dialogs & Controls (100% English)
# =============================================================================


def _block_mouse_wheel(*controls):
    """Prevent accidental mouse-wheel edits on input controls; forward scroll to parent ScrolledWindow."""
    for ctrl in controls:
        accum = [0.0]

        def _on_wheel(evt, widget=ctrl, acc=accum):
            if evt.GetWheelAxis() != wx.MOUSE_WHEEL_VERTICAL:
                return
            rot = evt.GetWheelRotation()
            if rot == 0:
                return
            delta = evt.GetWheelDelta() or 120
            lines_per = evt.GetLinesPerAction() or 3
            acc[0] += (float(rot) / float(delta)) * float(lines_per)
            whole_lines = int(acc[0])
            if whole_lines == 0:
                return
            acc[0] -= whole_lines
            parent = widget.GetParent()
            while parent is not None:
                if isinstance(parent, wx.ScrolledWindow):
                    parent.ScrollLines(-whole_lines)
                    break
                parent = parent.GetParent()

        ctrl.Bind(wx.EVT_MOUSEWHEEL, _on_wheel)


def _ui_palette(window=None) -> dict:
    """Compute light/dark-adaptive UI colors from the native wx theme."""
    bg = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
    fg = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT)
    if window is not None:
        w_bg = window.GetBackgroundColour()
        w_fg = window.GetForegroundColour()
        if w_bg.IsOk():
            bg = w_bg
        if w_fg.IsOk():
            fg = w_fg
    if not bg.IsOk():
        bg = wx.Colour(245, 247, 250)
    if not fg.IsOk():
        fg = wx.Colour(24, 24, 28)

    luma = bg.Red() * 0.2126 + bg.Green() * 0.7152 + bg.Blue() * 0.0722
    is_dark = luma < 128

    def _mix(c1: wx.Colour, c2: wx.Colour, ratio: float) -> wx.Colour:
        r = int(round(c1.Red() * (1.0 - ratio) + c2.Red() * ratio))
        g = int(round(c1.Green() * (1.0 - ratio) + c2.Green() * ratio))
        b = int(round(c1.Blue() * (1.0 - ratio) + c2.Blue() * ratio))
        return wx.Colour(max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)))

    if is_dark:
        return {
            "is_dark": True,
            "bg": bg,
            "fg": fg,
            "muted": _mix(fg, bg, 0.36),
            "card_bg": _mix(bg, wx.Colour(255, 255, 255), 0.055),
            "card_border": _mix(bg, wx.Colour(255, 255, 255), 0.14),
            "sel_bg": wx.Colour(37, 56, 78),
            "sel_border": wx.Colour(84, 152, 232),
            "sel_accent": wx.Colour(96, 168, 252),
            "accent": wx.Colour(114, 184, 255),
            "green": wx.Colour(92, 214, 138),
            "yellow": wx.Colour(245, 194, 72),
            "red": wx.Colour(255, 112, 112),
            "disabled": wx.Colour(138, 144, 152),
        }
    return {
        "is_dark": False,
        "bg": bg,
        "fg": fg,
        "muted": _mix(fg, bg, 0.44),
        "card_bg": _mix(bg, wx.Colour(15, 23, 42), 0.03),
        "card_border": _mix(bg, fg, 0.16),
        "sel_bg": wx.Colour(229, 240, 253),
        "sel_border": wx.Colour(52, 122, 218),
        "sel_accent": wx.Colour(37, 108, 208),
        "accent": wx.Colour(24, 98, 182),
        "green": wx.Colour(22, 148, 72),
        "yellow": wx.Colour(192, 128, 0),
        "red": wx.Colour(206, 46, 46),
        "disabled": wx.Colour(152, 158, 166),
    }


class _SidebarCard(wx.Panel):
    """Theme-adaptive rounded card surface with subtle border and left selection accent stripe."""

    def __init__(self, parent):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self._palette = _ui_palette(parent)
        self._highlighted = False
        self.SetBackgroundColour(self._palette["card_bg"])
        self.Bind(wx.EVT_PAINT, self._on_card_paint)

    def _status_color(self, status: str) -> wx.Colour:
        return self._palette.get(status, self._palette["green"])

    def set_highlighted(self, highlighted: bool):
        highlighted = bool(highlighted)
        if highlighted == self._highlighted:
            return
        self._highlighted = highlighted
        self.SetBackgroundColour(self._palette["sel_bg"] if highlighted else self._palette["card_bg"])
        self.Refresh()

    def _on_card_paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        parent_bg = self.GetParent().GetBackgroundColour()
        if not parent_bg.IsOk():
            parent_bg = self._palette["bg"]
        dc.SetBackground(wx.Brush(parent_bg))
        dc.Clear()

        w, h = self.GetClientSize()
        if w <= 2 or h <= 2:
            return
        fill = self._palette["sel_bg"] if self._highlighted else self._palette["card_bg"]
        border = self._palette["sel_border"] if self._highlighted else self._palette["card_border"]
        radius = 6.0

        gc = wx.GraphicsContext.Create(dc)
        if gc:
            gc.SetBrush(gc.CreateBrush(wx.Brush(fill)))
            gc.SetPen(gc.CreatePen(wx.Pen(border, 1)))
            gc.DrawRoundedRectangle(0.5, 0.5, w - 1.0, h - 1.0, radius)
            if self._highlighted:
                gc.SetBrush(gc.CreateBrush(wx.Brush(self._palette["sel_accent"])))
                gc.SetPen(wx.TRANSPARENT_PEN)
                gc.DrawRoundedRectangle(1.5, 4.0, 3.0, max(2.0, h - 8.0), 1.5)
        else:
            dc.SetBrush(wx.Brush(fill))
            dc.SetPen(wx.Pen(border, 1))
            dc.DrawRoundedRectangle(0, 0, w, h, int(radius))
            if self._highlighted:
                dc.SetBrush(wx.Brush(self._palette["sel_accent"]))
                dc.SetPen(wx.TRANSPARENT_PEN)
                dc.DrawRectangle(1, 4, 3, max(2, h - 8))


class FoldControl(_SidebarCard):
    """Compact interactive fold control with PCB/3D cross-probing, rename, spinbox, and presets."""

    def __init__(
        self,
        parent,
        fold_index: int,
        initial_angle: float,
        on_angle,
        on_rename=None,
        on_select=None,
        label_text: str = None,
    ):
        super().__init__(parent)
        self.fold_index = fold_index
        self.on_angle = on_angle
        self.on_rename = on_rename
        self.on_select = on_select
        self._updating = False

        root = wx.BoxSizer(wx.VERTICAL)
        top = wx.BoxSizer(wx.HORIZONTAL)

        self.status_indicator = wx.StaticText(self, label="●", size=(13, -1))
        self.status_indicator.SetForegroundColour(self._status_color("green"))
        top.Add(self.status_indicator, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        self.label = wx.StaticText(
            self,
            label="",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.label.SetLabelText(label_text or f"Fold {fold_index + 1}")
        self.label.SetMinSize((40, -1))
        self.label.SetCursor(wx.Cursor(wx.CURSOR_HAND))
        top.Add(self.label, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        if on_select is not None:
            btn_loc = wx.Button(self, label="◎", style=wx.BU_EXACTFIT)
            btn_loc.SetMinSize((28, -1))
            btn_loc.SetToolTip("Highlight bend zone in 3D view & KiCad PCB Editor")
            btn_loc.Bind(wx.EVT_BUTTON, lambda evt: self._trigger_select(force=True))
            top.Add(btn_loc, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        if on_rename is not None:
            btn_ren = wx.Button(self, label="✎", style=wx.BU_EXACTFIT)
            btn_ren.SetMinSize((28, -1))
            btn_ren.SetToolTip("Rename bend zone")
            btn_ren.Bind(wx.EVT_BUTTON, lambda evt: (self._trigger_select(), self.on_rename(self.fold_index)))
            top.Add(btn_ren, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        self.spin = wx.SpinCtrlDouble(self, value=str(initial_angle), min=-360.0, max=360.0, inc=5.0)
        self.spin.SetDigits(1)
        self.spin.SetToolTip("Bend angle in degrees (+ toward F.Cu, - toward B.Cu)")
        _block_mouse_wheel(self.spin)
        top.Add(self.spin, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)
        top.Add(wx.StaticText(self, label="°"), 0, wx.ALIGN_CENTER_VERTICAL)
        root.Add(top, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 0)

        preset_row = wx.BoxSizer(wx.HORIZONTAL)
        presets = (-180, -90, 0, 90, 180)
        for idx, ang in enumerate(presets):
            lbl = f"{ang:+d}°" if ang != 0 else "0°"
            b = wx.Button(self, label=lbl, style=wx.BU_EXACTFIT)
            b.Bind(wx.EVT_BUTTON, lambda evt, a=float(ang): self._apply_preset(a))
            preset_row.Add(b, 1, wx.RIGHT if idx < len(presets) - 1 else 0, 3)
        root.Add(preset_row, 0, wx.EXPAND | wx.TOP, 5)

        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(root, 1, wx.EXPAND | wx.LEFT, 9)
        wrap = wx.BoxSizer(wx.VERTICAL)
        wrap.Add(outer, 1, wx.EXPAND | wx.TOP | wx.BOTTOM | wx.RIGHT, 6)
        self.SetSizer(wrap)
        self.spin.Bind(wx.EVT_SPINCTRLDOUBLE, self._on_spin)

        for w in (self, self.label, self.status_indicator):
            w.Bind(wx.EVT_LEFT_DOWN, self._on_click_select)

    def _trigger_select(self, force: bool = False):
        if self.on_select is not None:
            self.on_select(self.fold_index, force=force)

    def _on_click_select(self, event):
        self._trigger_select()
        event.Skip()

    def _apply_preset(self, angle: float):
        self.set_angle(angle)
        self.on_angle(self.fold_index, angle)
        self._trigger_select()

    def _on_spin(self, event):
        if self._updating:
            return
        self.on_angle(self.fold_index, self.spin.GetValue())
        self._trigger_select()

    def get_angle(self) -> float:
        return self.spin.GetValue()

    def set_angle(self, angle: float):
        self._updating = True
        try:
            self.spin.SetValue(angle)
        finally:
            self._updating = False

    def set_status(self, status: str, tooltip: str = "", subtitle: str = None):
        self.status_indicator.SetForegroundColour(self._status_color(status))
        if subtitle is not None:
            self.label.SetLabelText(subtitle)
        if tooltip:
            tip = f"{tooltip}\n(Click to highlight in 3D view & KiCad PCB Editor)"
            self.status_indicator.SetToolTip(tip)
            self.label.SetToolTip(tip)
        self.Refresh()


class CavityControl(_SidebarCard):
    """Compact interactive controlled-depth cavity control matching FoldControl."""

    def __init__(
        self,
        parent,
        cavity_index: int,
        zone: RemovalZone,
        board_thickness: float,
        on_change,
        on_rename=None,
        on_select=None,
    ):
        super().__init__(parent)
        self.cavity_index = cavity_index
        self.side = "bottom" if (zone.side or "").lower() == "bottom" else "top"
        self.board_thickness = max(0.02, float(board_thickness or 1.6))
        self.on_change = on_change
        self.on_rename = on_rename
        self.on_select = on_select
        self._updating = False

        default_max_d = max(0.01, self.board_thickness - min(0.02, self.board_thickness * 0.1))
        raw_d = float(zone.depth_mm if (zone.depth_mm is not None and zone.depth_mm > 0) else self.board_thickness * 0.4)
        min_d = min(0.02, default_max_d, raw_d)
        max_d = max(default_max_d, raw_d)
        init_d = max(min_d, raw_d)
        self._min_depth = min_d
        self._max_depth = max_d

        root = wx.BoxSizer(wx.VERTICAL)
        top = wx.BoxSizer(wx.HORIZONTAL)

        self.cb_enabled = wx.CheckBox(self, label="")
        self.cb_enabled.SetValue(bool(zone.enabled))
        self.cb_enabled.SetToolTip("Enable or disable this controlled-depth cavity")
        top.Add(self.cb_enabled, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        self.status_indicator = wx.StaticText(self, label="●", size=(13, -1))
        self.status_indicator.SetForegroundColour(self._status_color("green"))
        top.Add(self.status_indicator, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        side_tag = "F" if self.side == "top" else "B"
        self.label = wx.StaticText(
            self,
            label="",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.label.SetLabelText(f"[{side_tag}] {zone.name}")
        self.label.SetMinSize((40, -1))
        self.label.SetCursor(wx.Cursor(wx.CURSOR_HAND))
        top.Add(self.label, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        if on_select is not None:
            btn_loc = wx.Button(self, label="◎", style=wx.BU_EXACTFIT)
            btn_loc.SetMinSize((28, -1))
            btn_loc.SetToolTip("Highlight cavity in 3D view & KiCad PCB Editor")
            btn_loc.Bind(wx.EVT_BUTTON, lambda evt: self._trigger_select(force=True))
            top.Add(btn_loc, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        if on_rename is not None:
            btn_ren = wx.Button(self, label="✎", style=wx.BU_EXACTFIT)
            btn_ren.SetMinSize((28, -1))
            btn_ren.SetToolTip("Rename cavity")
            btn_ren.Bind(wx.EVT_BUTTON, lambda evt: (self._trigger_select(), self.on_rename(self.cavity_index)))
            top.Add(btn_ren, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        self.spin_depth = wx.SpinCtrlDouble(self, value=f"{init_d:.3f}", min=min_d, max=max_d, inc=0.05)
        self.spin_depth.SetDigits(3)
        _block_mouse_wheel(self.spin_depth)
        self.spin_depth.SetToolTip(
            f"Milling depth inward from {'top (F.Cu)' if self.side == 'top' else 'bottom (B.Cu)'} "
            f"(Board: {self.board_thickness:.2f} mm)"
        )
        top.Add(self.spin_depth, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)
        top.Add(wx.StaticText(self, label="mm"), 0, wx.ALIGN_CENTER_VERTICAL)
        root.Add(top, 0, wx.EXPAND)

        bottom_row = wx.BoxSizer(wx.HORIZONTAL)
        self.cb_is_flex = wx.CheckBox(self, label="PI (Flex)")
        self.cb_is_flex.SetValue(bool(zone.is_flex))
        self.cb_is_flex.SetToolTip("Rigid-Flex polyimide (amber); unchecked = milled FR4 (green)")
        bottom_row.Add(self.cb_is_flex, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)

        self._preset_btns: list[wx.Button] = []
        depth_presets = ((0.25, "25%"), (0.50, "50%"), (0.75, "75%"))
        for idx, (frac, pct_lbl) in enumerate(depth_presets):
            depth_val = min(default_max_d, max(min_d, round(self.board_thickness * frac, 3)))
            rem_val = max(0.0, self.board_thickness - depth_val)
            b = wx.Button(self, label=pct_lbl, style=wx.BU_EXACTFIT)
            b.SetToolTip(f"{pct_lbl} of board thickness: {depth_val:.2f} mm depth ({rem_val:.2f} mm remaining)")
            b.Bind(wx.EVT_BUTTON, lambda evt, d=depth_val: self._apply_depth_preset(d))
            self._preset_btns.append(b)
            bottom_row.Add(b, 1, wx.RIGHT if idx < len(depth_presets) - 1 else 0, 3)
        root.Add(bottom_row, 0, wx.EXPAND | wx.TOP, 5)

        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(root, 1, wx.EXPAND | wx.LEFT, 9)
        wrap = wx.BoxSizer(wx.VERTICAL)
        wrap.Add(outer, 1, wx.EXPAND | wx.TOP | wx.BOTTOM | wx.RIGHT, 6)
        self.SetSizer(wrap)
        self.cb_enabled.Bind(wx.EVT_CHECKBOX, self._on_enabled_changed)
        self.spin_depth.Bind(wx.EVT_SPINCTRLDOUBLE, self._on_param_changed)
        self.cb_is_flex.Bind(wx.EVT_CHECKBOX, self._on_param_changed)

        for w in (self, self.label, self.status_indicator):
            w.Bind(wx.EVT_LEFT_DOWN, self._on_click_select)

        self._sync_enabled_widgets()

    def _trigger_select(self, force: bool = False):
        if self.on_select is not None:
            self.on_select(self.cavity_index, force=force)

    def _on_click_select(self, event):
        self._trigger_select()
        event.Skip()

    def _sync_enabled_widgets(self):
        active = self.cb_enabled.GetValue()
        self.spin_depth.Enable(active)
        self.cb_is_flex.Enable(active)
        for b in self._preset_btns:
            b.Enable(active)

    def _emit_change(self):
        self.on_change(
            self.cavity_index,
            enabled=self.cb_enabled.GetValue(),
            depth_mm=round(self.spin_depth.GetValue(), 4),
            is_flex=self.cb_is_flex.GetValue(),
        )

    def _on_enabled_changed(self, event):
        if self._updating:
            return
        self._sync_enabled_widgets()
        self._emit_change()
        self._trigger_select()

    def _on_param_changed(self, event):
        if self._updating:
            return
        self._emit_change()
        self._trigger_select()

    def _apply_depth_preset(self, depth_mm: float):
        self._updating = True
        try:
            self.spin_depth.SetValue(min(self._max_depth, max(self._min_depth, depth_mm)))
        finally:
            self._updating = False
        self._emit_change()
        self._trigger_select()

    def set_status(self, status: str, tooltip: str = "", subtitle: str = None):
        self.status_indicator.SetForegroundColour(self._status_color(status))
        if subtitle is not None:
            self.label.SetLabelText(subtitle)
        if tooltip:
            tip = f"{tooltip}\n(Click to highlight in 3D view & KiCad PCB Editor)"
            self.status_indicator.SetToolTip(tip)
            self.label.SetToolTip(tip)
        self.Refresh()


class StiffenerControl(_SidebarCard):
    """Compact interactive stiffener plate card matching FoldControl and CavityControl."""

    def __init__(
        self,
        parent,
        stiffener_index: int,
        stiffener: StiffenerRegion,
        on_change,
        on_rename=None,
        on_select=None,
    ):
        super().__init__(parent)
        self.stiffener_index = stiffener_index
        self.side = "bottom" if (stiffener.side or "").lower() == "bottom" else "top"
        self.on_change = on_change
        self.on_rename = on_rename
        self.on_select = on_select
        self._updating = False

        raw_t = float(stiffener.thickness if (stiffener.thickness is not None and stiffener.thickness > 0) else 0.2)
        min_t = min(0.02, raw_t)
        max_t = max(5.0, raw_t)
        init_t = max(min_t, raw_t)

        root = wx.BoxSizer(wx.VERTICAL)
        top = wx.BoxSizer(wx.HORIZONTAL)

        self.cb_enabled = wx.CheckBox(self, label="")
        self.cb_enabled.SetValue(bool(stiffener.enabled))
        self.cb_enabled.SetToolTip("Enable or disable this external stiffener plate")
        top.Add(self.cb_enabled, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        self.status_indicator = wx.StaticText(self, label="●", size=(13, -1))
        self.status_indicator.SetForegroundColour(self._status_color("green"))
        top.Add(self.status_indicator, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        side_tag = "F" if self.side == "top" else "B"
        self.label = wx.StaticText(
            self,
            label="",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.label.SetLabelText(f"[{side_tag}] {stiffener.name}")
        self.label.SetMinSize((40, -1))
        self.label.SetCursor(wx.Cursor(wx.CURSOR_HAND))
        top.Add(self.label, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        if on_select is not None:
            btn_loc = wx.Button(self, label="◎", style=wx.BU_EXACTFIT)
            btn_loc.SetMinSize((28, -1))
            btn_loc.SetToolTip("Highlight stiffener in 3D view & KiCad PCB Editor")
            btn_loc.Bind(wx.EVT_BUTTON, lambda evt: self._trigger_select(force=True))
            top.Add(btn_loc, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        if on_rename is not None:
            btn_ren = wx.Button(self, label="✎", style=wx.BU_EXACTFIT)
            btn_ren.SetMinSize((28, -1))
            btn_ren.SetToolTip("Rename stiffener")
            btn_ren.Bind(wx.EVT_BUTTON, lambda evt: (self._trigger_select(), self.on_rename(self.stiffener_index)))
            top.Add(btn_ren, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        self.spin_thick = wx.SpinCtrlDouble(self, value=f"{init_t:.3f}", min=min_t, max=max_t, inc=0.05)
        self.spin_thick.SetDigits(3)
        self.spin_thick.SetToolTip("Stiffener plate thickness in mm")
        _block_mouse_wheel(self.spin_thick)
        top.Add(self.spin_thick, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)
        top.Add(wx.StaticText(self, label="mm"), 0, wx.ALIGN_CENTER_VERTICAL)
        root.Add(top, 0, wx.EXPAND)

        bottom_row = wx.BoxSizer(wx.HORIZONTAL)
        self._preset_btns: list[wx.Button] = []
        thick_presets = ((0.15, "0.15"), (0.20, "0.2"), (0.30, "0.3"), (0.50, "0.5"), (1.00, "1.0"))
        for idx, (val, lbl) in enumerate(thick_presets):
            b = wx.Button(self, label=f"{lbl}mm", style=wx.BU_EXACTFIT)
            b.SetToolTip(f"Set stiffener thickness to {lbl} mm")
            b.Bind(wx.EVT_BUTTON, lambda evt, t=val: self._apply_thickness_preset(t))
            self._preset_btns.append(b)
            bottom_row.Add(b, 1, wx.RIGHT if idx < len(thick_presets) - 1 else 0, 3)
        root.Add(bottom_row, 0, wx.EXPAND | wx.TOP, 5)

        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(root, 1, wx.EXPAND | wx.LEFT, 9)
        wrap = wx.BoxSizer(wx.VERTICAL)
        wrap.Add(outer, 1, wx.EXPAND | wx.TOP | wx.BOTTOM | wx.RIGHT, 6)
        self.SetSizer(wrap)
        self.cb_enabled.Bind(wx.EVT_CHECKBOX, self._on_enabled_changed)
        self.spin_thick.Bind(wx.EVT_SPINCTRLDOUBLE, self._on_param_changed)

        for w in (self, self.label, self.status_indicator):
            w.Bind(wx.EVT_LEFT_DOWN, self._on_click_select)

        self._sync_enabled_widgets()

    def _trigger_select(self, force: bool = False):
        if self.on_select is not None:
            self.on_select(self.stiffener_index, force=force)

    def _on_click_select(self, event):
        self._trigger_select()
        event.Skip()

    def _sync_enabled_widgets(self):
        active = self.cb_enabled.GetValue()
        self.spin_thick.Enable(active)
        for b in self._preset_btns:
            b.Enable(active)

    def _emit_change(self):
        self.on_change(
            self.stiffener_index,
            enabled=self.cb_enabled.GetValue(),
            thickness_mm=round(self.spin_thick.GetValue(), 4),
        )

    def _on_enabled_changed(self, event):
        if self._updating:
            return
        self._sync_enabled_widgets()
        self._emit_change()
        self._trigger_select()

    def _on_param_changed(self, event):
        if self._updating:
            return
        self._emit_change()
        self._trigger_select()

    def _apply_thickness_preset(self, thickness_mm: float):
        self._updating = True
        try:
            self.spin_thick.SetValue(thickness_mm)
        finally:
            self._updating = False
        self._emit_change()
        self._trigger_select()

    def set_status(self, status: str, tooltip: str = "", subtitle: str = None):
        self.status_indicator.SetForegroundColour(self._status_color(status))
        if subtitle is not None:
            self.label.SetLabelText(subtitle)
        if tooltip:
            tip = f"{tooltip}\n(Click to highlight in 3D view & KiCad PCB Editor)"
            self.status_indicator.SetToolTip(tip)
            self.label.SetToolTip(tip)
        self.Refresh()


class ExternalModelControl(_SidebarCard):
    """Compact interactive external STEP/VRML model card matching FoldControl and CavityControl."""

    def __init__(
        self,
        parent,
        model_index: int,
        entry: dict,
        on_toggle,
        on_opacity,
        on_center,
        on_rename,
        on_transform,
        on_remove,
        on_select=None,
    ):
        super().__init__(parent)
        self.model_index = model_index
        self.on_toggle = on_toggle
        self.on_opacity = on_opacity
        self.on_center = on_center
        self.on_rename = on_rename
        self.on_transform = on_transform
        self.on_remove = on_remove
        self.on_select = on_select
        self._updating = False

        init_enabled = bool(entry.get("enabled", True))
        init_pct = int(round(max(5.0, min(100.0, float(entry.get("opacity", 1.0)) * 100.0))))

        root = wx.BoxSizer(wx.VERTICAL)
        top = wx.BoxSizer(wx.HORIZONTAL)

        self.cb_enabled = wx.CheckBox(self, label="")
        self.cb_enabled.SetValue(init_enabled)
        self.cb_enabled.SetToolTip("Show or hide this external model")
        top.Add(self.cb_enabled, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        self.status_indicator = wx.StaticText(self, label="●", size=(13, -1))
        self.status_indicator.SetForegroundColour(self._status_color("green"))
        top.Add(self.status_indicator, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        self.label = wx.StaticText(
            self,
            label="",
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.label.SetLabelText(str(entry.get("name", "Model")))
        self.label.SetMinSize((40, -1))
        self.label.SetCursor(wx.Cursor(wx.CURSOR_HAND))
        top.Add(self.label, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)

        self.btn_center = wx.Button(self, label="◎", style=wx.BU_EXACTFIT)
        self.btn_center.SetMinSize((28, -1))
        self.btn_center.SetToolTip("Center model on PCB in one click")
        self.btn_center.Bind(wx.EVT_BUTTON, lambda evt: (self._trigger_select(), self.on_center(self.model_index)))
        top.Add(self.btn_center, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        btn_ren = wx.Button(self, label="✎", style=wx.BU_EXACTFIT)
        btn_ren.SetMinSize((28, -1))
        btn_ren.SetToolTip("Rename model")
        btn_ren.Bind(wx.EVT_BUTTON, lambda evt: (self._trigger_select(), self.on_rename(self.model_index)))
        top.Add(btn_ren, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        self.btn_transform = wx.Button(self, label="⚙", style=wx.BU_EXACTFIT)
        self.btn_transform.SetMinSize((28, -1))
        self.btn_transform.SetToolTip("Transform: adjust X/Y/Z offset, Rx/Ry/Rz rotation, and scale")
        self.btn_transform.Bind(
            wx.EVT_BUTTON, lambda evt: (self._trigger_select(), self.on_transform(self.model_index))
        )
        top.Add(self.btn_transform, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        btn_rm = wx.Button(self, label="✕", style=wx.BU_EXACTFIT)
        btn_rm.SetMinSize((28, -1))
        btn_rm.SetToolTip("Remove external model")
        btn_rm.Bind(wx.EVT_BUTTON, lambda evt: self.on_remove(self.model_index))
        top.Add(btn_rm, 0, wx.ALIGN_CENTER_VERTICAL)
        root.Add(top, 0, wx.EXPAND)

        bottom_row = wx.BoxSizer(wx.HORIZONTAL)
        self.spin_opacity = wx.SpinCtrl(
            self, value=str(init_pct), min=5, max=100, initial=init_pct,
        )
        self.spin_opacity.SetToolTip("Model opacity in percent (5%–100%)")
        _block_mouse_wheel(self.spin_opacity)
        bottom_row.Add(self.spin_opacity, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)
        bottom_row.Add(wx.StaticText(self, label="%"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)

        self._preset_btns: list[wx.Button] = []
        opacity_presets = (20, 40, 70, 100)
        for idx, pct in enumerate(opacity_presets):
            b = wx.Button(self, label=f"{pct}%", style=wx.BU_EXACTFIT)
            b.SetToolTip(f"Set opacity to {pct}%")
            b.Bind(wx.EVT_BUTTON, lambda evt, p=pct: self._apply_opacity_preset(p))
            self._preset_btns.append(b)
            bottom_row.Add(b, 1, wx.RIGHT if idx < len(opacity_presets) - 1 else 0, 3)
        root.Add(bottom_row, 0, wx.EXPAND | wx.TOP, 5)

        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(root, 1, wx.EXPAND | wx.LEFT, 9)
        wrap = wx.BoxSizer(wx.VERTICAL)
        wrap.Add(outer, 1, wx.EXPAND | wx.TOP | wx.BOTTOM | wx.RIGHT, 6)
        self.SetSizer(wrap)
        self.cb_enabled.Bind(wx.EVT_CHECKBOX, self._on_enabled_changed)
        self.spin_opacity.Bind(wx.EVT_SPINCTRL, self._on_spin)

        for w in (self, self.label, self.status_indicator):
            w.Bind(wx.EVT_LEFT_DOWN, self._on_click_select)

        self._sync_enabled_widgets()

    def _trigger_select(self):
        if self.on_select is not None:
            self.on_select(self.model_index)

    def _on_click_select(self, event):
        self._trigger_select()
        event.Skip()

    def _sync_enabled_widgets(self):
        active = self.cb_enabled.GetValue()
        self.spin_opacity.Enable(active)
        self.btn_center.Enable(active)
        self.btn_transform.Enable(active)
        for b in self._preset_btns:
            b.Enable(active)

    def _on_enabled_changed(self, event):
        if self._updating:
            return
        self._sync_enabled_widgets()
        self._trigger_select()
        self.on_toggle(self.model_index, self.cb_enabled.GetValue())

    def _on_spin(self, event):
        if self._updating:
            return
        self._trigger_select()
        self.on_opacity(self.model_index, self.spin_opacity.GetValue())

    def _apply_opacity_preset(self, pct: int):
        self._trigger_select()
        self._updating = True
        try:
            self.spin_opacity.SetValue(pct)
        finally:
            self._updating = False
        self.on_opacity(self.model_index, pct)

    def set_status(self, status: str, tooltip: str = "", subtitle: str = None):
        self.status_indicator.SetForegroundColour(self._status_color(status))
        if subtitle is not None:
            self.label.SetLabelText(subtitle)
        if tooltip:
            self.status_indicator.SetToolTip(tooltip)
            self.label.SetToolTip(tooltip)
        self.Refresh()


class ExternalModelDialog(wx.Dialog):
    """Configure an external mechanical STEP/WRL model's name, offset, rotation, and scale."""

    def __init__(self, parent, entry: dict, pcb_center=None, model_raw_center=None):
        super().__init__(parent, title=f"Transform 3D Model — {entry.get('name', '')}", style=wx.DEFAULT_DIALOG_STYLE)
        self.entry = copy.deepcopy(entry)
        self._pcb_center = pcb_center
        self._raw_center = model_raw_center

        root = wx.BoxSizer(wx.VERTICAL)
        grid = wx.FlexGridSizer(cols=2, hgap=10, vgap=8)
        grid.AddGrowableCol(1, 1)

        grid.Add(wx.StaticText(self, label="Name:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.txt_name = wx.TextCtrl(self, value=str(entry.get("name", "")), size=(240, -1))
        grid.Add(self.txt_name, 1, wx.EXPAND)

        grid.Add(wx.StaticText(self, label="File:"), 0, wx.ALIGN_CENTER_VERTICAL)
        lbl_path = wx.StaticText(self, label="")
        lbl_path.SetLabelText(os.path.basename(str(entry.get("path", ""))))
        lbl_path.SetToolTip(str(entry.get("path", "")))
        lbl_path.SetForegroundColour(_ui_palette(self)["muted"])
        grid.Add(lbl_path, 1, wx.ALIGN_CENTER_VERTICAL)

        off = entry.get("offset", [0.0, 0.0, 0.0])
        grid.Add(wx.StaticText(self, label="Offset X/Y/Z (mm):"), 0, wx.ALIGN_CENTER_VERTICAL)
        off_row = wx.BoxSizer(wx.HORIZONTAL)
        self.spin_ox = wx.SpinCtrlDouble(self, value=f"{off[0]:.2f}", min=-5000.0, max=5000.0, inc=1.0)
        self.spin_oy = wx.SpinCtrlDouble(self, value=f"{off[1]:.2f}", min=-5000.0, max=5000.0, inc=1.0)
        self.spin_oz = wx.SpinCtrlDouble(self, value=f"{off[2]:.2f}", min=-5000.0, max=5000.0, inc=1.0)
        for sp in (self.spin_ox, self.spin_oy, self.spin_oz):
            sp.SetDigits(2)
            _block_mouse_wheel(sp)
            off_row.Add(sp, 1, wx.RIGHT, 4)
        grid.Add(off_row, 1, wx.EXPAND)

        rot = entry.get("rotate", [0.0, 0.0, 0.0])
        grid.Add(wx.StaticText(self, label="Rotate Rx/Ry/Rz (°):"), 0, wx.ALIGN_CENTER_VERTICAL)
        rot_row = wx.BoxSizer(wx.HORIZONTAL)
        self.spin_rx = wx.SpinCtrlDouble(self, value=f"{rot[0]:.1f}", min=-360.0, max=360.0, inc=15.0)
        self.spin_ry = wx.SpinCtrlDouble(self, value=f"{rot[1]:.1f}", min=-360.0, max=360.0, inc=15.0)
        self.spin_rz = wx.SpinCtrlDouble(self, value=f"{rot[2]:.1f}", min=-360.0, max=360.0, inc=15.0)
        for sp in (self.spin_rx, self.spin_ry, self.spin_rz):
            sp.SetDigits(1)
            _block_mouse_wheel(sp)
            rot_row.Add(sp, 1, wx.RIGHT, 4)
        grid.Add(rot_row, 1, wx.EXPAND)

        grid.Add(wx.StaticText(self, label="Scale:"), 0, wx.ALIGN_CENTER_VERTICAL)
        sc_row = wx.BoxSizer(wx.HORIZONTAL)
        self.spin_scale = wx.SpinCtrlDouble(
            self, value=f"{float(entry.get('scale', 1.0)):.3f}", min=0.001, max=1000.0, inc=0.1
        )
        self.spin_scale.SetDigits(3)
        _block_mouse_wheel(self.spin_scale)
        sc_row.Add(self.spin_scale, 0, wx.RIGHT, 10)
        btn_center = wx.Button(self, label="Center on PCB")
        btn_center.SetToolTip("Compute X/Y/Z offset so this 3D model centers on the PCB")
        btn_center.Bind(wx.EVT_BUTTON, self._on_center_on_pcb)
        if pcb_center is None:
            btn_center.Disable()
        sc_row.Add(btn_center, 0)
        grid.Add(sc_row, 1, wx.EXPAND)

        root.Add(grid, 0, wx.EXPAND | wx.ALL, 12)
        root.Add(self.CreateButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 8)
        self.SetSizerAndFit(root)
        self.Centre()

    def _on_center_on_pcb(self, event):
        if self._pcb_center is None:
            return
        px, py, pz = self._pcb_center
        if self._raw_center is not None and _NUMPY_AVAILABLE:
            sc = self.spin_scale.GetValue()
            R_tot = _euler_yflip_matrix((self.spin_rx.GetValue(), self.spin_ry.GetValue(), self.spin_rz.GetValue()))
            rc = R_tot @ (np.array(self._raw_center, dtype=np.float64) * sc)
            self.spin_ox.SetValue(round(px - float(rc[0]), 2))
            self.spin_oy.SetValue(round(py - float(rc[1]), 2))
            self.spin_oz.SetValue(round(pz - float(rc[2]), 2))
        else:
            self.spin_ox.SetValue(round(px, 2))
            self.spin_oy.SetValue(round(py, 2))
            self.spin_oz.SetValue(round(pz, 2))

    def get_entry(self) -> dict:
        out = dict(self.entry)
        out["name"] = self.txt_name.GetValue().strip() or self.entry.get("name", "Model")
        out["offset"] = [
            round(self.spin_ox.GetValue(), 3),
            round(self.spin_oy.GetValue(), 3),
            round(self.spin_oz.GetValue(), 3),
        ]
        out["rotate"] = [
            round(self.spin_rx.GetValue(), 2),
            round(self.spin_ry.GetValue(), 2),
            round(self.spin_rz.GetValue(), 2),
        ]
        out["scale"] = round(self.spin_scale.GetValue(), 4)
        return out


class LayerMappingDialog(wx.Dialog):
    """Allow users to map any KiCad user/technical layer without renaming board layers."""

    _ROLES = [
        ("marker_layer", "Bend Zones:", DEFAULT_MARKER_LAYER),
        ("cavity_layer_top", "Top Cavity:", DEFAULT_CAVITY_LAYER_TOP),
        ("cavity_layer_bottom", "Bottom Cavity:", DEFAULT_CAVITY_LAYER_BOTTOM),
        ("stiffener_layer_top", "Top Stiffener:", DEFAULT_STIFFENER_LAYER_TOP),
        ("stiffener_layer_bottom", "Bottom Stiffener:", DEFAULT_STIFFENER_LAYER_BOTTOM),
    ]

    def __init__(self, parent, config: Viewer2Config, pcb: KiCadPCB | None):
        super().__init__(parent, title="Layer Mapping", style=wx.DEFAULT_DIALOG_STYLE)
        self.config = config
        self.pcb = pcb
        self._base_options = self._collect_board_layer_options(pcb)
        self._row_choices: dict[str, wx.Choice] = {}
        self._row_values: dict[str, list[str]] = {}

        root = wx.BoxSizer(wx.VERTICAL)
        tip = wx.StaticText(
            self,
            label=(
                "Select any KiCad layer for each role — no need to rename board layers.\n"
                "Saved per project in viewer2-config.json."
            ),
        )
        tip.SetForegroundColour(_ui_palette(self)["muted"])
        root.Add(tip, 0, wx.ALL, 12)

        grid = wx.FlexGridSizer(cols=2, hgap=10, vgap=8)
        grid.AddGrowableCol(1, 1)

        for field_name, label, _default in self._ROLES:
            grid.Add(wx.StaticText(self, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            ch = wx.Choice(self, size=(250, -1))
            _block_mouse_wheel(ch)
            self._row_choices[field_name] = ch
            self._populate_choice(field_name, getattr(config, field_name, ""))
            grid.Add(ch, 1, wx.EXPAND)

        root.Add(grid, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_reset = wx.Button(self, label="Reset Defaults")
        btn_reset.SetToolTip("Restore default aliases: Flex.Fold, F.Cavity, B.Cavity, F.Stiffener, B.Stiffener")
        btn_reset.Bind(wx.EVT_BUTTON, self._on_reset_defaults)
        btn_row.Add(btn_reset, 0, wx.ALIGN_CENTER_VERTICAL)
        btn_row.AddStretchSpacer()
        btn_cancel = wx.Button(self, wx.ID_CANCEL, "Cancel")
        btn_ok = wx.Button(self, wx.ID_OK, "OK")
        btn_ok.SetDefault()
        btn_row.Add(btn_cancel, 0, wx.RIGHT, 6)
        btn_row.Add(btn_ok, 0)
        root.Add(btn_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 12)

        self.SetSizerAndFit(root)
        self.Centre()

    @staticmethod
    def _collect_board_layer_options(pcb: KiCadPCB | None) -> list[tuple[str, str, str]]:
        """
        Return ordered list of `(display_label, stored_value, canonical_name)` for
        non-copper, non-Edge.Cuts technical/user layers in the board.
        """
        options: list[tuple[str, str, str]] = [("(Disabled)", "", "")]
        if pcb is None:
            for u in range(1, 10):
                name = f"User.{u}"
                options.append((name, name, name))
            for name in ("Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Margin", "F.Fab", "B.Fab"):
                options.append((name, name, name))
            return options

        info = pcb.get_board_info()
        aliases = getattr(info, "layer_aliases", {}) or {}
        layers = list(getattr(info, "layers", []) or [])

        skip_exact = {"Edge.Cuts", "F.Mask", "B.Mask", "F.Paste", "B.Paste"}
        user_layers: list[str] = []
        other_tech: list[str] = []
        priority_tech = ("Dwgs.User", "Cmts.User", "Eco1.User", "Eco2.User", "Margin", "F.Fab", "B.Fab")

        for lyr in layers:
            if not lyr or lyr.endswith(".Cu") or lyr in skip_exact:
                continue
            if lyr.startswith("User."):
                user_layers.append(lyr)
            else:
                other_tech.append(lyr)

        def _user_sort_key(name: str):
            tail = name.split(".", 1)[1] if "." in name else ""
            return (0, int(tail), name) if tail.isdigit() else (1, 0, name)

        user_layers.sort(key=_user_sort_key)
        other_tech.sort(key=lambda n: (priority_tech.index(n) if n in priority_tech else 999, n))

        for canon in user_layers + other_tech:
            alias = (aliases.get(canon) or "").strip()
            if alias and alias != canon:
                options.append((f"{canon}  ({alias})", alias, canon))
            else:
                options.append((canon, canon, canon))
        return options

    def _populate_choice(self, field_name: str, current_val: str):
        ch = self._row_choices[field_name]
        cur = (current_val or "").strip()
        cur_low = cur.lower()

        match_idx = -1
        if cur == "":
            match_idx = 0
        else:
            for idx, (_disp, stored, canon) in enumerate(self._base_options):
                if idx == 0:
                    continue
                if cur == stored or cur == canon:
                    match_idx = idx
                    break
            if match_idx < 0:
                for idx, (_disp, stored, canon) in enumerate(self._base_options):
                    if idx == 0:
                        continue
                    if cur_low == stored.lower() or cur_low == canon.lower():
                        match_idx = idx
                        break

        labels: list[str] = []
        values: list[str] = []
        if match_idx >= 0:
            for disp, stored, _canon in self._base_options:
                labels.append(disp)
                values.append(stored)
            sel_idx = match_idx
        else:
            # Show missing configured alias clearly so user sees why it didn't match any board layer
            labels.append(self._base_options[0][0])
            values.append(self._base_options[0][1])
            labels.append(f"{cur}  (not in board)")
            values.append(cur)
            for disp, stored, _canon in self._base_options[1:]:
                labels.append(disp)
                values.append(stored)
            sel_idx = 1

        ch.Clear()
        ch.AppendItems(labels)
        ch.SetSelection(sel_idx)
        self._row_values[field_name] = values

    def _on_reset_defaults(self, event):
        for field_name, _label, default_val in self._ROLES:
            self._populate_choice(field_name, default_val)

    def get_mapping(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for field_name, _label, _default in self._ROLES:
            ch = self._row_choices[field_name]
            vals = self._row_values.get(field_name, [])
            sel = ch.GetSelection()
            out[field_name] = vals[sel] if 0 <= sel < len(vals) else ""
        return out


class Viewer2ConfigDialog(wx.Dialog):
    """View and edit `<pcb_dir>/viewer2-config.json` directly."""

    def __init__(self, parent, config: Viewer2Config, config_path: str | None = None):
        super().__init__(
            parent,
            title="Edit viewer2-config.json",
            size=(680, 560),
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self.config_path = config_path
        self.result_config: Viewer2Config | None = None

        root = wx.BoxSizer(wx.VERTICAL)
        path_label = wx.StaticText(self, label="")
        path_label.SetLabelText(
            f"File: {config_path}" if config_path else "File: (unsaved in memory)"
        )
        root.Add(path_label, 0, wx.ALL | wx.EXPAND, 8)

        self.txt_json = wx.TextCtrl(
            self,
            value=json.dumps(config.to_dict(), indent=2, ensure_ascii=False),
            style=wx.TE_MULTILINE | wx.TE_DONTWRAP,
        )
        self.txt_json.SetFont(wx.Font(10, wx.FONTFAMILY_TELETYPE, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL))
        root.Add(self.txt_json, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_fmt = wx.Button(self, label="Format JSON")
        btn_fmt.Bind(wx.EVT_BUTTON, self._on_format)
        btn_row.Add(btn_fmt, 0, wx.RIGHT, 8)

        btn_row.AddStretchSpacer()
        btn_save = wx.Button(self, wx.ID_OK, "Save && Apply")
        btn_cancel = wx.Button(self, wx.ID_CANCEL, "Close")
        btn_save.Bind(wx.EVT_BUTTON, self._on_save)
        btn_row.Add(btn_save, 0, wx.RIGHT, 6)
        btn_row.Add(btn_cancel, 0)
        root.Add(btn_row, 0, wx.EXPAND | wx.ALL, 8)

        self.SetSizer(root)
        self.Centre()

    def _on_format(self, event):
        try:
            data = json.loads(self.txt_json.GetValue())
            self.txt_json.SetValue(json.dumps(data, indent=2, ensure_ascii=False))
        except Exception as e:
            wx.MessageBox(f"Invalid JSON syntax:\n{e}", "Invalid JSON", wx.OK | wx.ICON_ERROR)

    def _on_save(self, event):
        try:
            data = json.loads(self.txt_json.GetValue())
            cfg = Viewer2Config.from_dict(data)
            if self.config_path:
                cfg.save(self.config_path)
            self.result_config = cfg
            self.EndModal(wx.ID_OK)
        except Exception as e:
            wx.MessageBox(f"Failed to save config:\n{e}", "Save Error", wx.OK | wx.ICON_ERROR)


class ExportStepDialog(wx.Dialog):
    """WYSIWYG STEP AP214 export dialog: Output, Lite/Full mode, Coordinate Origin, and Flat toggle."""

    def __init__(
        self,
        parent,
        base_stem: str,
        default_flat: bool = False,
        default_drill_origin: bool = False,
        aux_origin: tuple[float, float] = (0.0, 0.0),
        wysiwyg_summary: str = "",
    ):
        super().__init__(
            parent,
            title="Export STEP (AP214)",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER,
        )
        self._auto_lite = f"{base_stem}_lite.step"
        self._auto_full = f"{base_stem}_full.step"

        root = wx.BoxSizer(wx.VERTICAL)

        file_row = wx.BoxSizer(wx.HORIZONTAL)
        file_row.Add(wx.StaticText(self, label="Output:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.txt_path = wx.TextCtrl(self, value=self._auto_lite, size=(360, -1))
        file_row.Add(self.txt_path, 1, wx.RIGHT, 4)
        btn_browse = wx.Button(self, label="Browse...")
        btn_browse.Bind(wx.EVT_BUTTON, self._on_browse)
        file_row.Add(btn_browse, 0)
        root.Add(file_row, 0, wx.EXPAND | wx.ALL, 12)

        mode_box = wx.StaticBox(self, label="Export Mode")
        mode_sizer = wx.StaticBoxSizer(mode_box, wx.VERTICAL)
        self.rb_lite = wx.RadioButton(
            self,
            label="Lite — Board, cavities, stiffeners && 3D component models (recommended)",
            style=wx.RB_GROUP,
        )
        self.rb_full = wx.RadioButton(
            self,
            label="Full — Lite + copper pads, traces && copper pours",
        )
        self.rb_lite.SetValue(True)
        mode_sizer.Add(self.rb_lite, 0, wx.ALL, 4)
        mode_sizer.Add(self.rb_full, 0, wx.ALL, 4)
        root.Add(mode_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        origin_box = wx.StaticBox(self, label="Coordinate Origin")
        origin_sizer = wx.StaticBoxSizer(origin_box, wx.VERTICAL)
        self.rb_sheet_origin = wx.RadioButton(self, label="PCB Sheet Origin (0, 0)", style=wx.RB_GROUP)
        ox, oy = float(aux_origin[0]), float(aux_origin[1])
        self.rb_drill_origin = wx.RadioButton(self, label=f"Drill && Place Origin ({ox:g}, {oy:g} mm)")
        if default_drill_origin:
            self.rb_drill_origin.SetValue(True)
        else:
            self.rb_sheet_origin.SetValue(True)
        origin_sizer.Add(self.rb_sheet_origin, 0, wx.ALL, 4)
        origin_sizer.Add(self.rb_drill_origin, 0, wx.ALL, 4)
        root.Add(origin_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        self.cb_flat = wx.CheckBox(self, label="Export flat (unbent)")
        self.cb_flat.SetValue(bool(default_flat))
        root.Add(self.cb_flat, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        summary_text = wysiwyg_summary or (
            "WYSIWYG: exports current fold angles, enabled cavities/stiffeners, external models, "
            "and View visibility toggles."
        )
        self.lbl_wysiwyg = wx.StaticText(self, label="")
        self.lbl_wysiwyg.SetLabelText(summary_text)
        self.lbl_wysiwyg.Wrap(440)
        self.lbl_wysiwyg.SetForegroundColour(_ui_palette(self)["muted"])
        root.Add(self.lbl_wysiwyg, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        root.Add(self.CreateButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 8)

        self.rb_lite.Bind(wx.EVT_RADIOBUTTON, self._on_mode_changed)
        self.rb_full.Bind(wx.EVT_RADIOBUTTON, self._on_mode_changed)

        self.SetSizerAndFit(root)
        self.Centre()

    def _on_mode_changed(self, event):
        is_full = self.rb_full.GetValue()
        cur = self.txt_path.GetValue().strip()
        if cur in ("", self._auto_lite, self._auto_full):
            self.txt_path.SetValue(self._auto_full if is_full else self._auto_lite)

    def _on_browse(self, event):
        cur = self.txt_path.GetValue()
        with wx.FileDialog(
            self,
            "Save STEP File",
            defaultDir=os.path.dirname(cur) if cur else "",
            defaultFile=os.path.basename(cur) if cur else "board.step",
            wildcard="STEP files (*.step;*.stp)|*.step;*.stp",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        ) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                path = dlg.GetPath()
                if not path.lower().endswith((".step", ".stp")):
                    path += ".step"
                self.txt_path.SetValue(path)

    def get_options(self) -> dict:
        is_full = self.rb_full.GetValue()
        return {
            "profile": "full" if is_full else "lite",
            "output_path": self.txt_path.GetValue().strip(),
            "include_pads": is_full,
            "include_traces": is_full,
            "include_copper_pours": is_full,
            "use_drill_origin": self.rb_drill_origin.GetValue(),
            "flat": self.cb_flat.GetValue(),
        }


# =============================================================================
# Main 3D Viewer Window (Clean Tabbed CAD Layout + Pinned Bottom Bar)
# =============================================================================

class Viewer2Frame(wx.Frame):
    """Main Studio 3D Viewer window for Cavities, Stiffeners, Rigid-Flex & Mechanical STEP Assemblies."""

    def __init__(
        self,
        parent=None,
        board_geometry: BoardGeometry = None,
        fold_markers: list = None,
        config: Viewer2Config = None,
        pcb: KiCadPCB = None,
        pcb_filepath: str = None,
        async_init: bool = True,
        pcb_unsaved: bool = False,
    ):
        title = "3D-Viewer2"
        if pcb_filepath:
            title = f"3D-Viewer2 — {os.path.basename(pcb_filepath)}"
        super().__init__(parent, title=title, size=(1360, 800), style=wx.DEFAULT_FRAME_STYLE)

        self.board_geometry = board_geometry
        self.pcb = pcb
        self.pcb_filepath = pcb_filepath
        self._pcb_unsaved = bool(pcb_unsaved) or _is_live_pcb_modified(pcb_filepath)
        self._closing_event = threading.Event()
        self._loaded_pcb_stat: tuple[int, int] | None = None

        if config is not None:
            self.config = config
        elif pcb_filepath and not async_init:
            self.config = Viewer2Config.load_for_pcb(pcb_filepath)
        else:
            self.config = Viewer2Config()

        if not async_init:
            if self.pcb is None and self.pcb_filepath and os.path.isfile(self.pcb_filepath):
                self._loaded_pcb_stat = self._stat_pcb_file(self.pcb_filepath)
                self.pcb = KiCadPCB.load(self.pcb_filepath)
            if self.pcb is not None and self.board_geometry is None:
                self.board_geometry = extract_geometry(self.pcb)
            if self.pcb is not None and fold_markers is None:
                fold_markers = (
                    detect_fold_markers(self.pcb, layer=self.config.marker_layer)
                    if self.config.marker_layer
                    else []
                )
        if self.pcb is not None and self._loaded_pcb_stat is None:
            self._loaded_pcb_stat = self._stat_pcb_file(self.pcb_filepath)

        if self.pcb:
            board_info = self.pcb.get_board_info()
            if board_info.thickness > 0:
                self.config.board_thickness = board_info.thickness

        self.stackup = (
            BoardStackup.from_pcb(self.pcb, self.config)
            if self.pcb
            else BoardStackup(total_thickness=self.config.board_thickness)
        )
        self.removal_zones: list[RemovalZone] = (
            extract_removal_zones(self.pcb, self.stackup, self.config) if self.pcb else []
        )
        self.stiffener_regions: list[StiffenerRegion] = (
            extract_stiffeners(self.pcb, self.config) if self.pcb else []
        )
        self.fold_markers = list(fold_markers or [])
        self._apply_saved_fold_params()
        self._ensure_items_in_config()
        self.fold_controls: list[FoldControl] = []
        self.cavity_controls: list[CavityControl] = []
        self.stiffener_controls: list[StiffenerControl] = []
        self.model_controls: list[ExternalModelControl] = []
        self._active_highlight: tuple[str, int] | None = None

        self._ext_raw_cache: dict = {}
        self._ext_load_gen: int = 0

        self._load_gen: int = 0
        self._mesh_gen: int = 0
        self._active_loads: set[str] = set()

        self._save_timer = wx.Timer(self)
        self._pulse_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_save_timer, self._save_timer)
        self.Bind(wx.EVT_TIMER, self._on_pulse_timer, self._pulse_timer)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)

        self.init_ui()
        self.set_pcb_unsaved_warning(self._pcb_unsaved)
        self.Centre()

        if async_init:
            if self.pcb is None and self.pcb_filepath:
                self._set_loading_state(True, "Loading PCB and 3D models...", source="pcb")
                wx.CallAfter(self.start_async_pcb_load, True)
            elif self.board_geometry is not None:
                self._set_loading_state(True, "Building 3D mesh and loading models...", source="mesh")
                wx.CallAfter(self.start_async_mesh_build, True)
        elif self.board_geometry is not None:
            self.update_mesh(reset_camera=True)
            if self.config.external_models:
                self.start_async_load_external_models()

    # -------------------------------------------------------------------------
    # Loading Indicator & Timers
    # -------------------------------------------------------------------------

    def set_pcb_unsaved_warning(self, unsaved: bool):
        self._pcb_unsaved = bool(unsaved)
        if hasattr(self, "unsaved_bar"):
            if self.unsaved_bar.IsShown() != self._pcb_unsaved:
                self.unsaved_bar.Show(self._pcb_unsaved)
                self.left_panel.Layout()

    def _set_loading_state(self, loading: bool, message: str = "", source: str = "mesh"):
        if loading:
            self._active_loads.add(source)
        else:
            self._active_loads.discard(source)
        if not hasattr(self, "gauge_loading"):
            return
        if self._active_loads:
            self.gauge_loading.Show()
            self.gauge_loading.Pulse()
            if not self._pulse_timer.IsRunning():
                self._pulse_timer.Start(60)
            if message:
                self.lbl_bbox.SetLabelText(message)
                self.lbl_bbox.SetForegroundColour(self.palette["accent"])
        else:
            if self._pulse_timer.IsRunning():
                self._pulse_timer.Stop()
            self.gauge_loading.Hide()
            self.lbl_bbox.SetForegroundColour(self.palette["muted"])
        self.left_panel.Layout()

    def _on_pulse_timer(self, event):
        if self._active_loads and hasattr(self, "gauge_loading"):
            self.gauge_loading.Pulse()

    @staticmethod
    def _stat_pcb_file(filepath: str | None) -> tuple[int, int] | None:
        if not filepath:
            return None
        try:
            st = os.stat(filepath)
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def _save_config_now(self):
        if self.pcb_filepath:
            try:
                self.config.save_for_pcb(self.pcb_filepath)
            except Exception as exc:
                print(
                    f"3D-Viewer2 warning: failed to save config for {self.pcb_filepath}: {exc}",
                    file=sys.stderr,
                )
                if hasattr(self, "lbl_bbox") and self and not self.IsBeingDeleted():
                    try:
                        self.lbl_bbox.SetLabelText(f"Config save failed: {exc}")
                        self.lbl_bbox.SetForegroundColour(self.palette["red"])
                        self.left_panel.Layout()
                    except Exception:
                        pass

    def _flush_pending_save(self):
        if self._save_timer.IsRunning():
            self._save_timer.Stop()
            self._save_config_now()

    def _on_save_timer(self, event):
        self._save_config_now()

    def _on_close(self, event):
        self._closing_event.set()
        self._load_gen += 1
        self._mesh_gen += 1
        self._ext_load_gen += 1
        self._flush_pending_save()
        if self._pulse_timer.IsRunning():
            self._pulse_timer.Stop()
        if hasattr(self, "canvas") and self.canvas is not None:
            self.canvas.cleanup_gl()
        event.Skip()

    # -------------------------------------------------------------------------
    # Keyboard Shortcuts (SolidWorks + KiCad 3D Viewer Conventions)
    # -------------------------------------------------------------------------

    def _on_char_hook(self, event):
        focus = wx.Window.FindFocus()
        if isinstance(focus, (wx.TextCtrl, wx.SpinCtrl, wx.SpinCtrlDouble)):
            event.Skip()
            return
        if event.ControlDown() or event.AltDown():
            event.Skip()
            return

        code = event.GetKeyCode()
        shift = event.ShiftDown()
        if code == wx.WXK_SPACE and isinstance(
            focus,
            (
                wx.Button,
                wx.ToggleButton,
                wx.CheckBox,
                wx.RadioButton,
                wx.Choice,
                wx.ComboBox,
                wx.ListBox,
                wx.CheckListBox,
                wx.Slider,
            ),
        ):
            event.Skip()
            return
        if code in (ord("F"), ord("f"), wx.WXK_HOME):
            self.canvas.frame_camera()
            return
        if code == wx.WXK_SPACE:
            self.canvas.frame_camera(-55.0, -35.0)
            return
        if code in (ord("O"), ord("o")):
            new_val = not self.btn_ortho.GetValue()
            self.btn_ortho.SetValue(new_val)
            self.canvas.set_orthographic(new_val)
            return
        if code in (ord("M"), ord("m")):
            new_val = not self.btn_measure.GetValue()
            self.btn_measure.SetValue(new_val)
            self.on_measure_toggle(None)
            return
        if code == wx.WXK_ESCAPE:
            if self.canvas._measure_e1 is not None or self.canvas._measure_e2 is not None:
                self.canvas.clear_measurement()
            elif self.btn_measure.GetValue():
                self.btn_measure.SetValue(False)
                self.on_measure_toggle(None)
            else:
                self._active_highlight = None
                self._set_active_fold(-1)
                self._set_active_cavity(-1)
                self._set_active_stiffener(-1)
                self._set_active_model(-1)
                self.canvas.set_highlight_loops([])
            return
        if code in (ord("Z"), ord("z")):
            self.canvas.frame_camera(180.0 if shift else 0.0, 0.0)
            return
        if code in (ord("X"), ord("x")):
            self.canvas.frame_camera(-90.0, 90.0 if shift else -90.0)
            return
        if code in (ord("Y"), ord("y")):
            self.canvas.frame_camera(-90.0, 180.0 if shift else 0.0)
            return
        event.Skip()

    # -------------------------------------------------------------------------
    # Non-Blocking Async PCB Load & 3D Mesh + Smooth Normals/Edges Generation
    # -------------------------------------------------------------------------

    @staticmethod
    def _prepack_mesh_gl(mesh: Mesh) -> tuple:
        (cu_p, cu_n, cu_c), (sub_p, sub_n, sub_c), (mod_p, mod_n, mod_c) = mesh.to_gl_arrays_grouped()
        sub_cad_edges = _pack_cad_edge_list(getattr(mesh, "substrate_cad_edges", None))
        p_cu = _prepare_gl_group(cu_p, cu_n, cu_c, smooth_angle=30.0, feature_angle=35.0, compute_smooth=False)
        p_sub = _prepare_gl_group(
            sub_p, sub_n, sub_c, smooth_angle=20.0, feature_angle=26.0,
            compute_smooth=True, keep_nonmanifold_edges=False, weld_grid=100.0,
            override_edges=sub_cad_edges,
        )
        p_mod = _prepare_gl_group(mod_p, mod_n, mod_c, smooth_angle=35.0, feature_angle=24.0, compute_smooth=True)
        return (p_cu, p_sub, p_mod)

    def start_async_pcb_load(self, reset_camera: bool = False):
        if not self or self.IsBeingDeleted() or not self.pcb_filepath:
            return
        self._flush_pending_save()
        self._mesh_gen += 1
        self._load_gen += 1
        gen = self._load_gen
        pcb_path = self.pcb_filepath
        self._set_loading_state(True, "Parsing PCB and stackup...", source="pcb")

        def _worker():
            try:
                if self._closing_event.is_set() or gen != self._load_gen:
                    return
                pcb_stat = self._stat_pcb_file(pcb_path)
                pcb = KiCadPCB.load(pcb_path)
                if self._closing_event.is_set() or gen != self._load_gen:
                    return
                geom = extract_geometry(pcb)
                cfg = Viewer2Config.load_for_pcb(pcb_path)
                board_info = pcb.get_board_info()
                if board_info.thickness > 0:
                    cfg.board_thickness = board_info.thickness
                stackup = BoardStackup.from_pcb(pcb, cfg)
                zones = extract_removal_zones(pcb, stackup, cfg)
                stiffs = extract_stiffeners(pcb, cfg)
                markers = detect_fold_markers(pcb, layer=cfg.marker_layer) if cfg.marker_layer else []
                if self._closing_event.is_set() or gen != self._load_gen:
                    return
                wx.CallAfter(
                    self._on_pcb_loaded,
                    gen, pcb, pcb_stat, geom, cfg, stackup, zones, stiffs, markers, reset_camera,
                )
            except Exception as exc:
                if not self._closing_event.is_set():
                    wx.CallAfter(self._on_async_error, gen, f"Failed to load PCB:\n{exc}", source="pcb")

        threading.Thread(target=_worker, daemon=True, name="viewer2-pcb-load").start()

    def _on_pcb_loaded(self, gen, pcb, pcb_stat, geom, cfg, stackup, zones, stiffs, markers, reset_camera: bool):
        if not self or self.IsBeingDeleted() or self._closing_event.is_set() or gen != self._load_gen:
            return
        self._set_loading_state(False, source="pcb")
        self.pcb = pcb
        self._loaded_pcb_stat = pcb_stat
        self.board_geometry = geom
        self.config = cfg
        self.stackup = stackup
        self.removal_zones = zones
        self.stiffener_regions = stiffs
        self.fold_markers = markers
        self._apply_saved_fold_params()
        self._ensure_items_in_config()
        self._active_highlight = None
        self.canvas.set_highlight_loops([])

        self._update_layer_box_labels()
        self._populate_cavity_controls()
        self._populate_stiffener_controls()
        self._populate_fold_controls()
        self._populate_model_controls()
        self._sync_controls_from_config()
        self.tab_flex.FitInside()
        self.tab_flex.Layout()
        self.tab_models.FitInside()
        self.tab_models.Layout()

        self.start_async_mesh_build(reset_camera=reset_camera)
        self.start_async_load_external_models()

    def _collect_mesh_snapshot(self):
        for i, ctrl in enumerate(self.fold_controls):
            angle_deg = ctrl.get_angle()
            if i < len(self.fold_markers):
                self.fold_markers[i].angle_degrees = angle_deg
                rad = abs(math.radians(angle_deg))
                self.fold_markers[i].radius = self.fold_markers[i].zone_width / rad if rad > 1e-6 else float("inf")

        show_stiffeners = self.cb_stiffeners.GetValue()
        active_stiffeners = (
            [copy.deepcopy(s) for s in self.stiffener_regions if s.enabled and s.thickness > 0]
            if show_stiffeners
            else None
        )
        return {
            "board": self.board_geometry,
            "markers": copy.deepcopy(self.fold_markers),
            "include_traces": self.cb_traces.GetValue(),
            "include_pads": self.cb_pads.GetValue(),
            "num_bend_subdivisions": self.config.bend_subdivisions,
            "stiffeners": active_stiffeners or None,
            "apply_bend": self.cb_bend.GetValue(),
            "include_3d_models": self.cb_3d_models.GetValue(),
            "include_dnp_models": self.cb_dnp_models.GetValue(),
            "include_unspecified_models": self.cb_unspecified_models.GetValue(),
            "pcb_dir": os.path.dirname(self.pcb_filepath) if self.pcb_filepath else None,
            "pcb": self.pcb,
            "stackup": self.stackup,
            "removal_zones": copy.deepcopy(self.removal_zones),
            "include_copper_zones": self.cb_copper_zones.GetValue(),
        }

    @staticmethod
    def _collect_component_step_paths(snap: dict) -> list[str]:
        if not snap.get("include_3d_models") or not snap.get("pcb_dir") or snap.get("board") is None:
            return []
        board = snap["board"]
        pcb_dir = snap["pcb_dir"]
        pcb = snap.get("pcb")
        inc_dnp = bool(snap.get("include_dnp_models", False))
        inc_unspec = bool(snap.get("include_unspecified_models", True))
        paths: list[str] = []
        seen: set[str] = set()
        for comp in getattr(board, "components", []) or []:
            if not (inc_dnp or not getattr(comp, "dnp", False)):
                continue
            if not (inc_unspec or not getattr(comp, "unspecified", False)):
                continue
            for mref in getattr(comp, "models", []) or []:
                if getattr(mref, "hide", False):
                    continue
                resolved = expand_kicad_vars(mref.path, pcb_dir, pcb)
                if resolved and resolved not in seen and os.path.splitext(resolved)[1].lower() in (".step", ".stp"):
                    seen.add(resolved)
                    paths.append(resolved)
        return paths

    def start_async_mesh_build(self, reset_camera: bool = False):
        if not self or self.IsBeingDeleted() or self._closing_event.is_set() or self.board_geometry is None:
            return
        self._mesh_gen += 1
        gen = self._mesh_gen
        load_gen = self._load_gen
        snap = self._collect_mesh_snapshot()
        msg = "Loading 3D models & building geometry..." if snap["include_3d_models"] else "Building 3D mesh..."
        self._set_loading_state(True, msg, source="mesh")

        def _cancel_step():
            return self._closing_event.is_set() or (load_gen != self._load_gen)

        def _cancel_mesh():
            return self._closing_event.is_set() or (gen != self._mesh_gen)

        def _worker():
            try:
                if _cancel_mesh():
                    return
                # Preload & cache STEP models BEFORE acquiring _BUILD_LOCK so slow initial STEP
                # tessellation never blocks subsequent interactive fold/cavity mesh updates!
                step_paths = self._collect_component_step_paths(snap)
                if step_paths:
                    _call_preload_step_models(step_paths, cancel_check=_cancel_step)
                if _cancel_mesh():
                    return
                with _BUILD_LOCK:
                    if _cancel_mesh():
                        return
                    mesh = _call_create_board_mesh(snap, cancel_check=_cancel_mesh)
                    if _cancel_mesh():
                        return
                    prepacked = self._prepack_mesh_gl(mesh)
                if _cancel_mesh():
                    return
                wx.CallAfter(self._on_mesh_ready, gen, mesh, prepacked, snap["stiffeners"], reset_camera)
            except Exception as exc:
                if not _cancel_mesh():
                    wx.CallAfter(self._on_async_error, gen, f"3D mesh build failed:\n{exc}", source="mesh")

        threading.Thread(target=_worker, daemon=True, name="viewer2-mesh-build").start()

    def _update_status_readouts(self, mesh: Mesh | None):
        if mesh is None:
            return
        tri_count = len(mesh.faces) + sum(int(f.shape[0]) for _, f, _ in mesh.np_batches)
        bounds = self.canvas.get_scene_bounds()
        if bounds is not None:
            (x0, y0, z0), (x1, y1, z1) = bounds
            self.lbl_bbox.SetLabelText(f"{x1 - x0:.1f} × {y1 - y0:.1f} × {z1 - z0:.1f} mm")
        else:
            self.lbl_bbox.SetLabelText("")
        self.lbl_footer_right.SetLabelText(f"{self._format_stackup_summary()}  |  {tri_count:,} faces")
        self.left_panel.Layout()

    def _on_mesh_ready(self, gen: int, mesh: Mesh, prepacked: tuple, stiffeners, reset_camera: bool):
        if not self or self.IsBeingDeleted() or gen != self._mesh_gen:
            return
        self.canvas.set_mesh(mesh, reset_camera=reset_camera, prepacked=prepacked)
        self._set_loading_state(False, source="mesh")
        self._refresh_active_highlight()
        self._update_status_readouts(mesh)
        self._sync_section_range()
        self.run_validation(stiffeners)

    def _on_async_error(self, gen: int, message: str, source: str = "pcb"):
        if not self or self.IsBeingDeleted():
            return
        expected = {
            "pcb": self._load_gen,
            "mesh": self._mesh_gen,
            "ext": self._ext_load_gen,
        }.get(source, self._load_gen)
        if gen != expected:
            return
        self._set_loading_state(False, source=source)
        self.lbl_bbox.SetLabelText("Load error")
        wx.MessageBox(message, "3D-Viewer2 Error", wx.OK | wx.ICON_ERROR)

    def update_mesh(self, reset_camera: bool = False):
        if self.board_geometry is None or self._closing_event.is_set():
            return
        snap = self._collect_mesh_snapshot()
        step_paths = self._collect_component_step_paths(snap)
        if step_paths:
            _call_preload_step_models(step_paths, cancel_check=self._closing_event.is_set)
        with _BUILD_LOCK:
            mesh = _call_create_board_mesh(snap, cancel_check=self._closing_event.is_set)
            prepacked = self._prepack_mesh_gl(mesh)
        self.canvas.set_mesh(mesh, reset_camera=reset_camera, prepacked=prepacked)
        self._refresh_active_highlight()
        self._update_status_readouts(mesh)
        self._sync_section_range()
        self.run_validation(snap["stiffeners"])

    # -------------------------------------------------------------------------
    # External Multi-STEP Mechanical Model Loading (Isolated & Crash-Proof)
    # -------------------------------------------------------------------------

    def _resolve_ext_path(self, raw_path: str) -> str:
        raw_str = str(raw_path or "").strip()
        if not raw_str:
            return ""
        pcb_dir = os.path.dirname(self.pcb_filepath) if self.pcb_filepath else None
        expanded = expand_kicad_vars(raw_str, pcb_dir=pcb_dir, pcb=self.pcb, allow_missing=True)
        cand = os.path.expanduser(expanded if expanded else raw_str)
        p = Path(cand)
        if p.is_absolute():
            return str(p)
        if pcb_dir:
            return str((Path(pcb_dir) / p).resolve())
        return str(p.resolve())

    @staticmethod
    def _ext_cache_key(abs_p: str) -> tuple[str, int, int] | None:
        try:
            st = os.stat(abs_p)
            return (abs_p, int(st.st_size), int(st.st_mtime_ns))
        except OSError:
            return None

    def start_async_load_external_models(self):
        if not self or self.IsBeingDeleted():
            return
        entries = copy.deepcopy(self.config.external_models)
        self._ext_load_gen += 1
        gen = self._ext_load_gen
        if not entries:
            self.canvas.set_external_models([])
            self._set_loading_state(False, source="ext")
            self._update_status_readouts(self.canvas.mesh)
            self._sync_section_range()
            return

        cache_snap = dict(self._ext_raw_cache)
        resolved_entries: list[tuple[dict, str, tuple[str, int, int] | None]] = []
        missing_step_paths: list[str] = []
        seen_step: set[str] = set()
        for entry in entries:
            abs_p = self._resolve_ext_path(entry["path"])
            ckey = self._ext_cache_key(abs_p)
            resolved_entries.append((entry, abs_p, ckey))
            if ckey is not None and ckey not in cache_snap:
                if os.path.splitext(abs_p)[1].lower() in (".step", ".stp") and abs_p not in seen_step:
                    seen_step.add(abs_p)
                    missing_step_paths.append(abs_p)

        if missing_step_paths:
            self._set_loading_state(True, f"Loading {len(missing_step_paths)} external STEP model(s)...", source="ext")

        def _cancel_ext():
            return self._closing_event.is_set() or (gen != self._ext_load_gen)

        def _worker():
            try:
                if _cancel_ext():
                    return
                new_cache: dict[tuple[str, int, int], object] = {}
                step_loaded = (
                    _call_preload_step_models(missing_step_paths, cancel_check=_cancel_ext)
                    if missing_step_paths
                    else {}
                )
                if _cancel_ext():
                    return
                for _entry, abs_p, ckey in resolved_entries:
                    if ckey is not None and ckey not in cache_snap and ckey not in new_cache:
                        lm = step_loaded.get(abs_p)
                        if lm is None:
                            lm = load_model(abs_p)
                        if lm is not None:
                            new_cache[ckey] = lm
                combined_cache = dict(cache_snap)
                combined_cache.update(new_cache)
                rendered = []
                for entry, _abs_p, ckey in resolved_entries:
                    lm = combined_cache.get(ckey) if ckey is not None else None
                    packed = (
                        _transform_external_model(
                            lm,
                            offset=entry.get("offset", [0.0, 0.0, 0.0]),
                            rotate_deg=entry.get("rotate", [0.0, 0.0, 0.0]),
                            scale=float(entry.get("scale", 1.0)),
                        )
                        if lm is not None
                        else None
                    )
                    rendered.append({
                        "id": entry["id"],
                        "enabled": bool(entry.get("enabled", True)),
                        "opacity": float(entry.get("opacity", 1.0)),
                        "packed": packed,
                    })
                wx.CallAfter(self._on_external_models_loaded, gen, new_cache, rendered)
            except Exception as exc:
                wx.CallAfter(
                    self._on_async_error,
                    gen,
                    f"Failed to load external 3D models:\n{exc}",
                    source="ext",
                )

        threading.Thread(target=_worker, daemon=True, name="viewer2-ext-step").start()

    def _on_external_models_loaded(self, gen: int, new_cache: dict, rendered: list[dict]):
        if not self or self.IsBeingDeleted() or gen != self._ext_load_gen:
            return
        self._ext_raw_cache.update(new_cache)
        self.canvas.set_external_models(rendered)
        self._set_loading_state(False, source="ext")
        self._refresh_model_control_statuses()
        self._update_status_readouts(self.canvas.mesh)
        self._sync_section_range()

    def _rebuild_external_gl_buffers(self):
        self._ext_load_gen += 1
        rendered = []
        for entry in self.config.external_models:
            abs_p = self._resolve_ext_path(entry["path"])
            ckey = self._ext_cache_key(abs_p)
            lm = self._ext_raw_cache.get(ckey) if ckey is not None else None
            packed = (
                _transform_external_model(
                    lm,
                    offset=entry.get("offset", [0.0, 0.0, 0.0]),
                    rotate_deg=entry.get("rotate", [0.0, 0.0, 0.0]),
                    scale=float(entry.get("scale", 1.0)),
                )
                if lm is not None
                else None
            )
            rendered.append({
                "id": entry["id"],
                "enabled": bool(entry.get("enabled", True)),
                "opacity": float(entry.get("opacity", 1.0)),
                "packed": packed,
            })
        self.canvas.set_external_models(rendered)
        self._update_status_readouts(self.canvas.mesh)

    # -------------------------------------------------------------------------
    # UI Construction (Clean Heads-Up Bar + 3-Tab Sidebar + Pinned Footer)
    # -------------------------------------------------------------------------

    def _apply_saved_fold_params(self):
        for i, m in enumerate(self.fold_markers):
            params = self.config.get_fold_params(
                uuid=getattr(m, "uuid", ""), label=getattr(m, "label", ""), index=i
            )
            if params and "angle_degrees" in params:
                ang = float(params["angle_degrees"])
                m.angle_degrees = ang
                rad = abs(math.radians(ang))
                m.radius = m.zone_width / rad if rad > 1e-6 else float("inf")
                if params.get("name"):
                    m.label = str(params["name"])

    def init_ui(self):
        self.palette = _ui_palette(self)
        splitter = wx.SplitterWindow(self, style=wx.SP_LIVE_UPDATE)

        # =====================================================================
        # LEFT PANE: Heads-Up Toolbar + Inline Section/Measure + GLCanvas + Footer
        # =====================================================================
        self.left_panel = wx.Panel(splitter)
        left_sizer = wx.BoxSizer(wx.VERTICAL)

        # Row 1: Uniform SolidWorks / KiCad Heads-Up View Toolbar (aligned heights & widths!)
        view_bar = wx.BoxSizer(wx.HORIZONTAL)
        self.ch_style = wx.Choice(self.left_panel, choices=[lbl for _, lbl in DISPLAY_STYLES])
        _block_mouse_wheel(self.ch_style)
        btn_h = max(28, int(self.ch_style.GetBestSize().height))
        self.ch_style.SetMinSize((136, btn_h))
        self.ch_style.SetMaxSize((-1, btn_h))
        self.ch_style.SetToolTip("SolidWorks Display Style: Shaded / Shaded + Edges / Hidden Lines / Wireframe")
        self.ch_style.Bind(wx.EVT_CHOICE, self.on_style_choice)

        for label, rx, rz, tip in (
            ("Iso", -55.0, -35.0, "Isometric view (Space)"),
            ("Top", 0.0, 0.0, "Top view (Z)"),
            ("Bot", 180.0, 0.0, "Bottom view (Shift+Z)"),
            ("Front", -90.0, 0.0, "Front view (Y)"),
            ("Side", -90.0, -90.0, "Side view (X)"),
        ):
            btn = wx.Button(self.left_panel, label=label, size=(54, btn_h))
            btn.SetMinSize((54, btn_h))
            btn.SetToolTip(tip)
            btn.Bind(wx.EVT_BUTTON, lambda evt, a=rx, b=rz: self.canvas.frame_camera(a, b))
            view_bar.Add(btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)

        view_bar.Add(wx.StaticLine(self.left_panel, style=wx.LI_VERTICAL, size=(2, btn_h - 4)), 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, 5)
        view_bar.Add(self.ch_style, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 2)
        view_bar.Add(wx.StaticLine(self.left_panel, style=wx.LI_VERTICAL, size=(2, btn_h - 4)), 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, 5)

        self.btn_ortho = wx.ToggleButton(self.left_panel, label="Ortho", size=(74, btn_h))
        self.btn_ortho.SetMinSize((74, btn_h))
        self.btn_ortho.SetToolTip("Toggle Orthographic / Perspective projection (O)")
        self.btn_ortho.Bind(wx.EVT_TOGGLEBUTTON, self.on_ortho_toggle)
        view_bar.Add(self.btn_ortho, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)

        self.btn_section = wx.ToggleButton(self.left_panel, label="Section", size=(74, btn_h))
        self.btn_section.SetMinSize((74, btn_h))
        self.btn_section.SetToolTip("Toggle real-time X/Y/Z Section View clipping plane")
        self.btn_section.Bind(wx.EVT_TOGGLEBUTTON, self.on_section_toggle)
        view_bar.Add(self.btn_section, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)

        self.btn_measure = wx.ToggleButton(self.left_panel, label="Measure", size=(74, btn_h))
        self.btn_measure.SetMinSize((74, btn_h))
        self.btn_measure.SetToolTip("Toggle SolidWorks-grade 3D CAD Measure: Point, Edge, Face, Axis (M)")
        self.btn_measure.Bind(wx.EVT_TOGGLEBUTTON, self.on_measure_toggle)
        view_bar.Add(self.btn_measure, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)

        view_bar.Add(wx.StaticLine(self.left_panel, style=wx.LI_VERTICAL, size=(2, btn_h - 4)), 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, 4)

        btn_snap = wx.Button(self.left_panel, label="Snapshot", size=(86, btn_h))
        btn_snap.SetMinSize((86, btn_h))
        btn_snap.SetToolTip("Save current 3D view as PNG image")
        btn_snap.Bind(wx.EVT_BUTTON, self.on_snapshot)
        view_bar.Add(btn_snap, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)

        view_bar.AddStretchSpacer()
        self.gauge_loading = wx.Gauge(self.left_panel, range=100, size=(84, 15), style=wx.GA_HORIZONTAL | wx.GA_SMOOTH)
        self.gauge_loading.Hide()
        view_bar.Add(self.gauge_loading, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)

        self.lbl_bbox = wx.StaticText(self.left_panel, label="")
        self.lbl_bbox.SetForegroundColour(self.palette["muted"])
        view_bar.Add(self.lbl_bbox, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        left_sizer.Add(view_bar, 0, wx.EXPAND | wx.ALL, 5)

        # Non-blocking notice when the live KiCad PCB has unsaved edits not yet written to disk
        self.unsaved_bar = wx.Panel(self.left_panel)
        unsaved_sz = wx.BoxSizer(wx.HORIZONTAL)
        self.lbl_unsaved = wx.StaticText(self.unsaved_bar, label="")
        self.lbl_unsaved.SetLabelText(
            "Note: PCB has unsaved edits in KiCad — press Ctrl+S then Refresh PCB"
        )
        self.lbl_unsaved.SetFont(self.lbl_unsaved.GetFont().Bold())
        self.lbl_unsaved.SetForegroundColour(self.palette["yellow"])
        unsaved_sz.Add(self.lbl_unsaved, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, 6)
        self.unsaved_bar.SetSizer(unsaved_sz)
        self.unsaved_bar.Hide()
        left_sizer.Add(self.unsaved_bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)

        sub_h = max(26, btn_h - 2)

        # Collapsible Inline Section Bar
        self.section_bar = wx.Panel(self.left_panel)
        sec_sz = wx.BoxSizer(wx.HORIZONTAL)
        sec_sz.Add(wx.StaticText(self.section_bar, label="Section:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.rb_sec_x = wx.RadioButton(self.section_bar, label="X", style=wx.RB_GROUP)
        self.rb_sec_y = wx.RadioButton(self.section_bar, label="Y")
        self.rb_sec_z = wx.RadioButton(self.section_bar, label="Z")
        self.rb_sec_x.SetValue(True)
        for rb in (self.rb_sec_x, self.rb_sec_y, self.rb_sec_z):
            rb.Bind(wx.EVT_RADIOBUTTON, self.on_section_axis_changed)
            sec_sz.Add(rb, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)

        self.sld_section = wx.Slider(self.section_bar, value=500, minValue=0, maxValue=1000)
        _block_mouse_wheel(self.sld_section)
        self.sld_section.Bind(wx.EVT_SLIDER, self.on_section_slider)
        sec_sz.Add(self.sld_section, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)

        self.lbl_section_val = wx.StaticText(self.section_bar, label="0.00 mm", size=(72, -1))
        sec_sz.Add(self.lbl_section_val, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)

        self.btn_sec_flip = wx.ToggleButton(self.section_bar, label="Flip", size=(52, sub_h))
        self.btn_sec_flip.SetMinSize((52, sub_h))
        self.btn_sec_flip.Bind(wx.EVT_TOGGLEBUTTON, self.on_section_flip)
        sec_sz.Add(self.btn_sec_flip, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)

        btn_sec_mid = wx.Button(self.section_bar, label="Mid", size=(52, sub_h))
        btn_sec_mid.SetMinSize((52, sub_h))
        btn_sec_mid.Bind(wx.EVT_BUTTON, self.on_section_mid)
        sec_sz.Add(btn_sec_mid, 0, wx.ALIGN_CENTER_VERTICAL)
        self.section_bar.SetSizer(sec_sz)
        self.section_bar.Hide()
        left_sizer.Add(self.section_bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)

        # Collapsible Inline Measure Bar
        self.measure_bar = wx.Panel(self.left_panel)
        m_root = wx.BoxSizer(wx.VERTICAL)
        m_top = wx.BoxSizer(wx.HORIZONTAL)
        m_top.Add(wx.StaticText(self.measure_bar, label="Pick:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self._measure_mode_btns: dict[str, wx.ToggleButton] = {}
        for mode_id, lbl, tip in (
            ("auto", "Auto", "Smart SolidWorks pick (Hole Axis / Vertex / Edge / Cylinder / Face)"),
            ("point", "Point", "Pick Point (vertex, midpoint, hole center, or surface)"),
            ("line", "Edge", "Pick Straight Feature Edge / Line"),
            ("plane", "Face", "Pick Planar Face"),
            ("axis", "Axis", "Pick Cylindrical / Drill Hole / Bend Axis"),
        ):
            tb = wx.ToggleButton(self.measure_bar, label=lbl, size=(58, sub_h))
            tb.SetMinSize((58, sub_h))
            tb.SetToolTip(tip)
            tb.SetValue(mode_id == "auto")
            tb.Bind(wx.EVT_TOGGLEBUTTON, lambda evt, m=mode_id: self.on_measure_mode_selected(m))
            self._measure_mode_btns[mode_id] = tb
            m_top.Add(tb, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 3)

        m_top.AddStretchSpacer()
        self.cb_measure_xyz = wx.CheckBox(self.measure_bar, label="Show dX/dY/dZ")
        self.cb_measure_xyz.SetValue(True)
        self.cb_measure_xyz.SetToolTip("Show SolidWorks color-coded dX (red), dY (green), dZ (blue) legs & 3D labels")
        self.cb_measure_xyz.Bind(wx.EVT_CHECKBOX, lambda evt: self.canvas.set_measure_show_xyz(self.cb_measure_xyz.GetValue()))
        m_top.Add(self.cb_measure_xyz, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)

        btn_m_clear = wx.Button(self.measure_bar, label="Clear", size=(58, sub_h))
        btn_m_clear.SetMinSize((58, sub_h))
        btn_m_clear.Bind(wx.EVT_BUTTON, lambda evt: self.canvas.clear_measurement())
        m_top.Add(btn_m_clear, 0, wx.ALIGN_CENTER_VERTICAL)
        m_root.Add(m_top, 0, wx.EXPAND | wx.BOTTOM, 3)

        self.lbl_measure_readout = wx.StaticText(self.measure_bar, label="")
        self.lbl_measure_readout.SetLabelText(
            "Click two entities in 3D view (Point, Edge, Face, or Axis) — Esc to clear"
        )
        self.lbl_measure_readout.SetFont(self.lbl_measure_readout.GetFont().Bold())
        self.lbl_measure_readout.SetForegroundColour(self.palette["accent"])
        m_root.Add(self.lbl_measure_readout, 0, wx.EXPAND | wx.LEFT, 2)
        self.measure_bar.SetSizer(m_root)
        self.measure_bar.Hide()
        left_sizer.Add(self.measure_bar, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)

        # OpenGL 3D Canvas
        self.canvas = GLCanvas(self.left_panel, on_measure_update=self._on_measure_updated)
        left_sizer.Add(self.canvas, 1, wx.EXPAND)

        # Slim Footer Status Strip under Canvas
        footer = wx.BoxSizer(wx.HORIZONTAL)
        lbl_keys = wx.StaticText(
            self.left_panel,
            label="L: Rotate | M: Pan (2x: Fit) | R/Wheel: Zoom | Keys: F Fit · Space Iso · O Ortho · M Measure · Z/X/Y",
        )
        lbl_keys.SetForegroundColour(self.palette["muted"])
        footer.Add(lbl_keys, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        self.lbl_footer_right = wx.StaticText(self.left_panel, label="")
        self.lbl_footer_right.SetLabelText(self._format_stackup_summary())
        self.lbl_footer_right.SetForegroundColour(self.palette["muted"])
        footer.Add(self.lbl_footer_right, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        left_sizer.Add(footer, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, 3)

        self.left_panel.SetSizer(left_sizer)

        # =====================================================================
        # RIGHT PANE: Clean 3-Tab Notebook + Pinned Bottom Actions
        # =====================================================================
        self.right_panel = wx.Panel(splitter)
        right_root = wx.BoxSizer(wx.VERTICAL)

        self.notebook = wx.Notebook(self.right_panel)

        # --- TAB 1: Flex & Cavity (Primary PCB Design Workflow) ---
        self.tab_flex = wx.ScrolledWindow(self.notebook, style=wx.VSCROLL)
        self.tab_flex.SetScrollRate(0, 12)
        flex_sz = wx.BoxSizer(wx.VERTICAL)

        # 1.0 Layer Mapping & Config quick utility strip
        util_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_layers = wx.Button(self.tab_flex, label="Layer Mapping...")
        btn_layers.SetToolTip(
            "Map Bend, Cavity, and Stiffener roles to any KiCad layer without renaming board layers"
        )
        btn_layers.Bind(wx.EVT_BUTTON, self.on_edit_layer_mapping)
        util_row.Add(btn_layers, 1, wx.RIGHT, 4)

        btn_cfg = wx.Button(self.tab_flex, label="Config JSON...")
        btn_cfg.SetToolTip("View or edit project viewer2-config.json directly")
        btn_cfg.Bind(wx.EVT_BUTTON, self.on_view_config)
        util_row.Add(btn_cfg, 1)
        flex_sz.Add(util_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 5)

        # 1a. Bend Zones (top priority)
        self.fold_box = wx.StaticBox(
            self.tab_flex,
            label=_esc_mnemonic(f"Bend Zones ({self.config.marker_layer or 'Disabled'})"),
        )
        self.fold_sizer = wx.StaticBoxSizer(self.fold_box, wx.VERTICAL)
        self._populate_fold_controls()
        flex_sz.Add(self.fold_sizer, 0, wx.EXPAND | wx.ALL, 5)

        # 1b. Cavities
        self.cav_box = wx.StaticBox(
            self.tab_flex,
            label=_esc_mnemonic(
                f"Cavities ({self.config.cavity_layer_top or '—'} / {self.config.cavity_layer_bottom or '—'})"
            ),
        )
        self.cav_sizer = wx.StaticBoxSizer(self.cav_box, wx.VERTICAL)
        self._populate_cavity_controls()
        flex_sz.Add(self.cav_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        # 1c. Stiffeners (auto-hidden when 0)
        self.stiff_panel = wx.Panel(self.tab_flex)
        stiff_outer = wx.BoxSizer(wx.VERTICAL)
        self.stiff_box = wx.StaticBox(
            self.stiff_panel,
            label=_esc_mnemonic(
                f"Stiffeners ({self.config.stiffener_layer_top or '—'} / {self.config.stiffener_layer_bottom or '—'})"
            ),
        )
        self.stiff_sizer = wx.StaticBoxSizer(self.stiff_box, wx.VERTICAL)
        self._populate_stiffener_controls()
        stiff_outer.Add(self.stiff_sizer, 0, wx.EXPAND)
        self.stiff_panel.SetSizer(stiff_outer)
        flex_sz.Add(self.stiff_panel, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        # 1d. Validation
        val_box = wx.StaticBox(self.tab_flex, label="Validation")
        val_sizer = wx.StaticBoxSizer(val_box, wx.VERTICAL)
        self.validation_text = wx.StaticText(self.tab_flex, label="")
        self.validation_text.SetLabelText("✓ No issues detected")
        self.validation_text.SetFont(self.validation_text.GetFont().Bold())
        self.validation_text.SetForegroundColour(self.palette["green"])
        val_sizer.Add(self.validation_text, 0, wx.ALL, 5)
        self.validation_details = wx.TextCtrl(
            self.tab_flex, style=wx.TE_MULTILINE | wx.TE_READONLY, size=(-1, 78)
        )
        self._bind_validation_wheel_forward()
        self.validation_details.Hide()
        val_sizer.Add(self.validation_details, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)
        flex_sz.Add(val_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        self.tab_flex.SetSizer(flex_sz)
        self.notebook.AddPage(self.tab_flex, "Flex && Cavity")

        # --- TAB 2: Models (Inline Per-Model Cards) ---
        self.tab_models = wx.ScrolledWindow(self.notebook, style=wx.VSCROLL)
        self.tab_models.SetScrollRate(0, 12)
        mod_sz = wx.BoxSizer(wx.VERTICAL)

        btn_add_step = wx.Button(self.tab_models, label="Add STEP / VRML...")
        btn_add_step.SetToolTip("Import one or more STEP / VRML enclosures, brackets, or mechanical parts")
        btn_add_step.Bind(wx.EVT_BUTTON, self.on_add_ext_models)
        mod_sz.Add(btn_add_step, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 5)

        ext_box = wx.StaticBox(self.tab_models, label="External STEP / VRML Models")
        self.ext_sizer = wx.StaticBoxSizer(ext_box, wx.VERTICAL)
        self._populate_model_controls()
        mod_sz.Add(self.ext_sizer, 0, wx.EXPAND | wx.ALL, 5)

        mod_tip = wx.StaticText(
            self.tab_models,
            label="Tip: Each model renders with live Depth-Primed glass transparency "
                  "and supports Section View, Display Styles, and CAD Measure.",
        )
        mod_tip.Wrap(355)
        mod_tip.SetForegroundColour(self.palette["muted"])
        mod_sz.Add(mod_tip, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)

        self.tab_models.SetSizer(mod_sz)
        self.notebook.AddPage(self.tab_models, "Models")

        # --- TAB 3: View (KiCad 3D Viewer Transparency + SolidWorks Display Styles) ---
        self.tab_view = wx.ScrolledWindow(self.notebook, style=wx.VSCROLL)
        self.tab_view.SetScrollRate(0, 12)
        view_sz = wx.BoxSizer(wx.VERTICAL)

        # 3a. KiCad 3D-style Independent Transparency
        tr_box = wx.StaticBox(self.tab_view, label="Transparency (Live 60 FPS)")
        tr_sizer = wx.StaticBoxSizer(tr_box, wx.VERTICAL)

        bop_row = wx.BoxSizer(wx.HORIZONTAL)
        bop_row.Add(wx.StaticText(self.tab_view, label="Board Body:", size=(86, -1)), 0, wx.ALIGN_CENTER_VERTICAL)
        self.sld_board_opacity = wx.Slider(self.tab_view, value=100, minValue=0, maxValue=100)
        _block_mouse_wheel(self.sld_board_opacity)
        self.sld_board_opacity.SetToolTip("FR4/PI board substrate opacity (0% hides board to inspect pure copper)")
        self.sld_board_opacity.Bind(wx.EVT_SLIDER, self.on_board_opacity_slider)
        bop_row.Add(self.sld_board_opacity, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.lbl_board_opacity = wx.StaticText(
            self.tab_view, label="100%", size=(40, -1), style=wx.ALIGN_RIGHT | wx.ST_NO_AUTORESIZE,
        )
        bop_row.Add(self.lbl_board_opacity, 0, wx.ALIGN_CENTER_VERTICAL)
        tr_sizer.Add(bop_row, 0, wx.EXPAND | wx.ALL, 5)

        mop_row = wx.BoxSizer(wx.HORIZONTAL)
        mop_row.Add(wx.StaticText(self.tab_view, label="3D Models:", size=(86, -1)), 0, wx.ALIGN_CENTER_VERTICAL)
        self.sld_models_opacity = wx.Slider(self.tab_view, value=100, minValue=0, maxValue=100)
        _block_mouse_wheel(self.sld_models_opacity)
        self.sld_models_opacity.SetToolTip("3D component models opacity (ghost connectors/ICs to inspect pads underneath)")
        self.sld_models_opacity.Bind(wx.EVT_SLIDER, self.on_models_opacity_slider)
        mop_row.Add(self.sld_models_opacity, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 4)
        self.lbl_models_opacity = wx.StaticText(
            self.tab_view, label="100%", size=(40, -1), style=wx.ALIGN_RIGHT | wx.ST_NO_AUTORESIZE,
        )
        mop_row.Add(self.lbl_models_opacity, 0, wx.ALIGN_CENTER_VERTICAL)
        tr_sizer.Add(mop_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        tr_pre_row = wx.BoxSizer(wx.HORIZONTAL)
        opacity_presets = (
            ("Solid", 100, 100),
            ("X-Ray PCB", 30, 100),
            ("Ghost ICs", 100, 30),
            ("All Ghost", 30, 35),
        )
        for idx, (lbl, bo, mo) in enumerate(opacity_presets):
            bp = wx.Button(self.tab_view, label=lbl, style=wx.BU_EXACTFIT)
            bp.Bind(wx.EVT_BUTTON, lambda evt, b=bo, m=mo: self._apply_opacity_preset(b, m))
            tr_pre_row.Add(bp, 1, wx.RIGHT if idx < len(opacity_presets) - 1 else 0, 3)
        tr_sizer.Add(tr_pre_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)
        view_sz.Add(tr_sizer, 0, wx.EXPAND | wx.ALL, 5)

        # 3b. SolidWorks Display Style + Studio Theme
        st_box = wx.StaticBox(self.tab_view, label="Display Style && Studio")
        st_sizer = wx.StaticBoxSizer(st_box, wx.VERTICAL)
        st_grid = wx.FlexGridSizer(cols=2, hgap=8, vgap=4)
        self._style_radios: dict[str, wx.RadioButton] = {}
        for idx, (sid, slbl) in enumerate(DISPLAY_STYLES):
            rb = wx.RadioButton(self.tab_view, label=slbl, style=wx.RB_GROUP if idx == 0 else 0)
            rb.Bind(wx.EVT_RADIOBUTTON, lambda evt, s=sid: self._set_display_style(s))
            self._style_radios[sid] = rb
            st_grid.Add(rb, 0)
        st_sizer.Add(st_grid, 0, wx.ALL, 5)

        bg_row = wx.BoxSizer(wx.HORIZONTAL)
        bg_row.Add(wx.StaticText(self.tab_view, label="Backdrop:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.rb_bg_light = wx.RadioButton(self.tab_view, label="KiCad Light", style=wx.RB_GROUP)
        self.rb_bg_dark = wx.RadioButton(self.tab_view, label="Dark Studio")
        self.rb_bg_light.Bind(wx.EVT_RADIOBUTTON, lambda evt: self._set_bg_theme("light"))
        self.rb_bg_dark.Bind(wx.EVT_RADIOBUTTON, lambda evt: self._set_bg_theme("dark"))
        bg_row.Add(self.rb_bg_light, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        bg_row.Add(self.rb_bg_dark, 0, wx.ALIGN_CENTER_VERTICAL)
        st_sizer.Add(bg_row, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)
        view_sz.Add(st_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        # 3c. Geometry & Layers
        disp_box = wx.StaticBox(self.tab_view, label="Geometry && Layers")
        disp_sizer = wx.StaticBoxSizer(disp_box, wx.VERTICAL)
        disp_grid = wx.FlexGridSizer(cols=2, hgap=14, vgap=4)

        self.cb_bend = wx.CheckBox(self.tab_view, label="Apply Bend")
        self.cb_bend.SetValue(True)
        self.cb_3d_models = wx.CheckBox(self.tab_view, label="3D Models")
        self.cb_3d_models.SetValue(bool(self.config.show_3d_models))
        self.cb_dnp_models = wx.CheckBox(self.tab_view, label="DNP Models")
        self.cb_dnp_models.SetValue(bool(self.config.show_dnp_models))
        self.cb_dnp_models.SetToolTip("Show 3D models of footprints marked Do Not Populate (DNP)")
        self.cb_unspecified_models = wx.CheckBox(self.tab_view, label="Unspecified Models")
        self.cb_unspecified_models.SetValue(bool(self.config.show_unspecified_models))
        self.cb_unspecified_models.SetToolTip(
            "Show 3D models of footprints with Unspecified fabrication type (fiducials, mechanical hardware, shields)"
        )
        self.cb_traces = wx.CheckBox(self.tab_view, label="Traces")
        self.cb_traces.SetValue(True)
        self.cb_copper_zones = wx.CheckBox(self.tab_view, label="Copper Pours")
        self.cb_copper_zones.SetValue(bool(self.config.show_copper_zones))
        self.cb_pads = wx.CheckBox(self.tab_view, label="Pads")
        self.cb_pads.SetValue(True)
        self.cb_stiffeners = wx.CheckBox(self.tab_view, label="Stiffeners")
        self.cb_stiffeners.SetValue(True)

        for cb in (
            self.cb_bend, self.cb_3d_models,
            self.cb_dnp_models, self.cb_unspecified_models,
            self.cb_traces, self.cb_copper_zones,
            self.cb_pads, self.cb_stiffeners,
        ):
            cb.Bind(wx.EVT_CHECKBOX, self.on_display_option_changed)
            disp_grid.Add(cb, 0)
        disp_sizer.Add(disp_grid, 0, wx.ALL, 5)
        view_sz.Add(disp_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 5)

        self.tab_view.SetSizer(view_sz)
        self.notebook.AddPage(self.tab_view, "View")

        right_root.Add(self.notebook, 1, wx.EXPAND | wx.ALL, 4)

        # Pinned Bottom Actions (always visible regardless of active tab!)
        pin_row = wx.BoxSizer(wx.HORIZONTAL)
        btn_refresh = wx.Button(self.right_panel, label="Refresh PCB")
        btn_refresh.SetToolTip("Reload .kicad_pcb and viewer2-config.json from disk")
        btn_refresh.Bind(wx.EVT_BUTTON, self.on_refresh)
        pin_row.Add(btn_refresh, 0, wx.RIGHT, 5)

        btn_export_step = wx.Button(self.right_panel, label="Export STEP (AP214)...")
        btn_export_step.SetFont(btn_export_step.GetFont().Bold())
        btn_export_step.SetToolTip("Export PCB assembly + native 3D component models to STEP")
        btn_export_step.Bind(wx.EVT_BUTTON, self.on_export_step)
        pin_row.Add(btn_export_step, 1)
        right_root.Add(pin_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        self.right_panel.SetSizer(right_root)
        self._sync_controls_from_config()

        splitter.SplitVertically(self.left_panel, self.right_panel, -420)
        splitter.SetSashGravity(1.0)
        splitter.SetMinimumPaneSize(385)

    def _bind_validation_wheel_forward(self):
        """Forward vertical wheel events to `tab_flex` when `validation_details` fits without scrolling."""
        accum = [0.0]

        def _on_val_wheel(evt):
            if evt.GetWheelAxis() != wx.MOUSE_WHEEL_VERTICAL:
                evt.Skip()
                return
            rot = evt.GetWheelRotation()
            if rot == 0:
                return
            line_h = max(14, int(self.validation_details.GetCharHeight()))
            client_h = max(1, int(self.validation_details.GetClientSize().height))
            if self.validation_details.GetNumberOfLines() * line_h > client_h:
                evt.Skip()
                return
            delta = evt.GetWheelDelta() or 120
            lines_per = evt.GetLinesPerAction() or 3
            accum[0] += (float(rot) / float(delta)) * float(lines_per)
            whole = int(accum[0])
            if whole != 0:
                accum[0] -= whole
                self.tab_flex.ScrollLines(-whole)

        self.validation_details.Bind(wx.EVT_MOUSEWHEEL, _on_val_wheel)

    # -------------------------------------------------------------------------
    # Sidebar List Populators
    # -------------------------------------------------------------------------

    def _format_stackup_summary(self) -> str:
        if self.pcb is None:
            return "Loading stackup..."
        n_cu = len(self.stackup.copper_layers)
        return f"{n_cu}-Layer · {self.stackup.total_thickness:.2f} mm"

    def _update_layer_box_labels(self):
        if hasattr(self, "fold_box"):
            self.fold_box.SetLabel(_esc_mnemonic(f"Bend Zones ({self.config.marker_layer or 'Disabled'})"))
        if hasattr(self, "cav_box"):
            t_lbl = self.config.cavity_layer_top or "—"
            b_lbl = self.config.cavity_layer_bottom or "—"
            self.cav_box.SetLabel(_esc_mnemonic(f"Cavities ({t_lbl} / {b_lbl})"))
        if hasattr(self, "stiff_box"):
            t_lbl = self.config.stiffener_layer_top or "—"
            b_lbl = self.config.stiffener_layer_bottom or "—"
            self.stiff_box.SetLabel(_esc_mnemonic(f"Stiffeners ({t_lbl} / {b_lbl})"))

    def _populate_fold_controls(self):
        self.fold_sizer.Clear(delete_windows=True)
        self.fold_controls = []

        for i, marker in enumerate(self.fold_markers):
            base_lbl = getattr(marker, "label", "") or f"Fold {i + 1}"
            r_str = f"R={marker.radius:.2f} mm" if math.isfinite(marker.radius) else "flat"
            ctrl = FoldControl(
                self.tab_flex,
                i,
                marker.angle_degrees,
                on_angle=self.on_fold_angle_changed,
                on_rename=self.on_rename_fold,
                on_select=self.on_fold_selected,
                label_text=base_lbl,
            )
            ctrl.set_status("green", f"W={marker.zone_width:.2f} mm, {r_str}")
            self.fold_controls.append(ctrl)
            self.fold_sizer.Add(ctrl, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

        if self.fold_markers:
            self.fold_sizer.AddSpacer(4)
        else:
            if self.pcb is None:
                txt = "Loading bend zones..."
            elif not self.config.marker_layer:
                txt = "Bend zones layer disabled."
            else:
                txt = f"No bend zones on {self.config.marker_layer}."
            msg = wx.StaticText(self.tab_flex, label="")
            msg.SetLabelText(txt)
            msg.SetForegroundColour(self.palette["muted"])
            self.fold_sizer.Add(msg, 0, wx.ALL, 6)

    def _populate_cavity_controls(self):
        self.cav_sizer.Clear(delete_windows=True)
        self.cavity_controls = []

        board_t = float(getattr(self.stackup, "total_thickness", 0.0) or self.config.board_thickness or 1.6)
        for i, zone in enumerate(self.removal_zones):
            ctrl = CavityControl(
                self.tab_flex,
                i,
                zone,
                board_thickness=board_t,
                on_change=self.on_cavity_changed,
                on_rename=self.on_rename_cavity,
                on_select=self.on_cavity_selected,
            )
            self.cavity_controls.append(ctrl)
            self.cav_sizer.Add(ctrl, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

        if self.removal_zones:
            self.cav_sizer.AddSpacer(4)
        else:
            if self.pcb is None:
                txt = "Loading cavities..."
            elif not self.config.cavity_layer_top and not self.config.cavity_layer_bottom:
                txt = "Cavity layers disabled."
            else:
                layers = " / ".join(l for l in (self.config.cavity_layer_top, self.config.cavity_layer_bottom) if l)
                txt = f"No cavities on {layers}."
            msg = wx.StaticText(self.tab_flex, label="")
            msg.SetLabelText(txt)
            msg.SetForegroundColour(self.palette["muted"])
            self.cav_sizer.Add(msg, 0, wx.ALL, 6)

    def _populate_stiffener_controls(self):
        self.stiff_sizer.Clear(delete_windows=True)
        self.stiffener_controls = []

        for i, stiffener in enumerate(self.stiffener_regions):
            ctrl = StiffenerControl(
                self.stiff_panel,
                i,
                stiffener,
                on_change=self.on_stiffener_changed,
                on_rename=self.on_rename_stiffener,
                on_select=self.on_stiffener_selected,
            )
            self.stiffener_controls.append(ctrl)
            self.stiff_sizer.Add(ctrl, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

        if self.stiffener_regions:
            self.stiff_sizer.AddSpacer(4)
        self.stiff_panel.Show(bool(self.stiffener_regions))

    def _populate_model_controls(self, active_index: int = wx.NOT_FOUND):
        self.ext_sizer.Clear(delete_windows=True)
        self.model_controls = []

        for i, entry in enumerate(self.config.external_models):
            ctrl = ExternalModelControl(
                self.tab_models,
                i,
                entry,
                on_toggle=self.on_ext_model_toggled,
                on_opacity=self.on_ext_model_opacity_changed,
                on_center=self.on_quick_center_ext_model,
                on_rename=self.on_rename_ext_model,
                on_transform=self.on_edit_ext_model,
                on_remove=self.on_remove_ext_model,
                on_select=self._set_active_model,
            )
            self.model_controls.append(ctrl)
            self.ext_sizer.Add(ctrl, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

        if not self.config.external_models:
            msg = wx.StaticText(
                self.tab_models,
                label="No external models. Click Add STEP / VRML... above.",
            )
            msg.SetForegroundColour(self.palette["muted"])
            self.ext_sizer.Add(msg, 0, wx.ALL, 6)
        else:
            self.ext_sizer.AddSpacer(4)
            self._refresh_model_control_statuses()
            if 0 <= active_index < len(self.model_controls):
                self._set_active_model(active_index)

        self.tab_models.FitInside()
        self.tab_models.Layout()

    def _set_active_model(self, model_index: int):
        for i, ctrl in enumerate(self.model_controls):
            ctrl.set_highlighted(i == model_index)

    def _refresh_model_control_statuses(self):
        for i, ctrl in enumerate(self.model_controls):
            if i >= len(self.config.external_models):
                break
            entry = self.config.external_models[i]
            raw_path = str(entry.get("path", ""))
            abs_p = self._resolve_ext_path(raw_path)
            ckey = self._ext_cache_key(abs_p)
            off = entry.get("offset", [0.0, 0.0, 0.0])
            rot = entry.get("rotate", [0.0, 0.0, 0.0])
            sc = float(entry.get("scale", 1.0))
            detail = (
                f"File: {raw_path}\n"
                f"Offset: ({off[0]:.2f}, {off[1]:.2f}, {off[2]:.2f}) mm | "
                f"Rotate: ({rot[0]:.1f}°, {rot[1]:.1f}°, {rot[2]:.1f}°) | Scale: {sc:g}"
            )
            if not entry.get("enabled", True):
                status = "disabled"
                tip = f"Hidden\n{detail}"
            elif ckey is None:
                status = "red"
                tip = f"File not found: {abs_p}\n{detail}"
            elif ckey in self._ext_raw_cache:
                status = "green"
                tip = detail
            else:
                status = "yellow"
                tip = f"Loading model...\n{detail}"
            ctrl.set_status(status, tip, subtitle=str(entry.get("name", "Model")))

    # -------------------------------------------------------------------------
    # Display Style, Background & Transparency Handlers
    # -------------------------------------------------------------------------

    def _set_display_style(self, style_id: str, save: bool = True):
        self.config.display_style = style_id
        for idx, (sid, _) in enumerate(DISPLAY_STYLES):
            if sid == style_id:
                self.ch_style.SetSelection(idx)
                break
        if style_id in self._style_radios:
            self._style_radios[style_id].SetValue(True)
        self.canvas.set_display_style(style_id)
        if save:
            self._save_timer.StartOnce(350)

    def on_style_choice(self, event):
        idx = self.ch_style.GetSelection()
        if 0 <= idx < len(DISPLAY_STYLES):
            self._set_display_style(DISPLAY_STYLES[idx][0])

    def _set_bg_theme(self, theme: str, save: bool = True):
        self.config.background_theme = theme
        self.rb_bg_light.SetValue(theme == "light")
        self.rb_bg_dark.SetValue(theme == "dark")
        self.canvas.set_background_theme(theme)
        if save:
            self._save_timer.StartOnce(350)

    def _apply_opacity_preset(self, board_pct: int, models_pct: int):
        self.sld_board_opacity.SetValue(board_pct)
        self.sld_models_opacity.SetValue(models_pct)
        self.lbl_board_opacity.SetLabel(f"{board_pct}%")
        self.lbl_models_opacity.SetLabel(f"{models_pct}%")
        self.config.board_opacity = round(board_pct / 100.0, 3)
        self.config.models_opacity = round(models_pct / 100.0, 3)
        self.canvas.set_board_opacity(self.config.board_opacity)
        self.canvas.set_models_opacity(self.config.models_opacity)
        self._save_timer.StartOnce(350)

    def on_board_opacity_slider(self, event):
        pct = self.sld_board_opacity.GetValue()
        op = round(pct / 100.0, 3)
        self.config.board_opacity = op
        self.lbl_board_opacity.SetLabel(f"{pct}%")
        self.canvas.set_board_opacity(op)
        self._save_timer.StartOnce(350)

    def on_models_opacity_slider(self, event):
        pct = self.sld_models_opacity.GetValue()
        op = round(pct / 100.0, 3)
        self.config.models_opacity = op
        self.lbl_models_opacity.SetLabel(f"{pct}%")
        self.canvas.set_models_opacity(op)
        self._save_timer.StartOnce(350)

    def on_ortho_toggle(self, event):
        self.canvas.set_orthographic(self.btn_ortho.GetValue())

    def on_display_option_changed(self, event):
        models_on = bool(self.cb_3d_models.GetValue())
        dnp_on = bool(self.cb_dnp_models.GetValue())
        unspec_on = bool(self.cb_unspecified_models.GetValue())
        zones_on = bool(self.cb_copper_zones.GetValue())
        self.cb_dnp_models.Enable(models_on)
        self.cb_unspecified_models.Enable(models_on)
        cfg_changed = (
            bool(self.config.show_3d_models) != models_on
            or bool(self.config.show_dnp_models) != dnp_on
            or bool(self.config.show_unspecified_models) != unspec_on
            or bool(self.config.show_copper_zones) != zones_on
        )
        if cfg_changed:
            self.config.show_3d_models = models_on
            self.config.show_dnp_models = dnp_on
            self.config.show_unspecified_models = unspec_on
            self.config.show_copper_zones = zones_on
            self._save_timer.StartOnce(350)
        self.start_async_mesh_build(reset_camera=False)

    def _sync_controls_from_config(self):
        models_on = bool(self.config.show_3d_models)
        self.cb_3d_models.SetValue(models_on)
        self.cb_dnp_models.SetValue(bool(self.config.show_dnp_models))
        self.cb_unspecified_models.SetValue(bool(self.config.show_unspecified_models))
        self.cb_dnp_models.Enable(models_on)
        self.cb_unspecified_models.Enable(models_on)
        self.cb_copper_zones.SetValue(bool(self.config.show_copper_zones))
        bpct = int(round(max(0.0, min(1.0, float(self.config.board_opacity))) * 100))
        mpct = int(round(max(0.0, min(1.0, float(self.config.models_opacity))) * 100))
        self.sld_board_opacity.SetValue(bpct)
        self.lbl_board_opacity.SetLabel(f"{bpct}%")
        self.sld_models_opacity.SetValue(mpct)
        self.lbl_models_opacity.SetLabel(f"{mpct}%")
        self.canvas.set_board_opacity(bpct / 100.0)
        self.canvas.set_models_opacity(mpct / 100.0)
        self._set_display_style(self.config.display_style, save=False)
        self._set_bg_theme(self.config.background_theme, save=False)

    # -------------------------------------------------------------------------
    # Section View, Measure & Snapshot Handlers
    # -------------------------------------------------------------------------

    def _get_section_axis_bounds(self, axis: str) -> tuple[float, float]:
        bounds = self.canvas.get_scene_bounds()
        if bounds is None:
            return (-50.0, 50.0)
        idx = {"X": 0, "Y": 1, "Z": 2}[axis]
        lo, hi = bounds[0][idx], bounds[1][idx]
        pad = max(0.5, (hi - lo) * 0.04)
        return (lo - pad, hi + pad)

    def _sync_section_range(self):
        if not hasattr(self, "sld_section"):
            return
        axis = "X" if self.rb_sec_x.GetValue() else ("Y" if self.rb_sec_y.GetValue() else "Z")
        lo, hi = self._get_section_axis_bounds(axis)
        frac = self.sld_section.GetValue() / 1000.0
        pos = lo + frac * (hi - lo)
        self.lbl_section_val.SetLabel(f"{pos:.2f} mm")
        if self.canvas.section_enabled:
            self.canvas.set_section(True, axis=axis, pos=pos, flip=self.btn_sec_flip.GetValue())

    def on_section_toggle(self, event):
        active = self.btn_section.GetValue()
        self.section_bar.Show(active)
        self.left_panel.Layout()
        if active:
            axis = "X" if self.rb_sec_x.GetValue() else ("Y" if self.rb_sec_y.GetValue() else "Z")
            lo, hi = self._get_section_axis_bounds(axis)
            pos = lo + (self.sld_section.GetValue() / 1000.0) * (hi - lo)
            self.lbl_section_val.SetLabel(f"{pos:.2f} mm")
            self.canvas.set_section(True, axis=axis, pos=pos, flip=self.btn_sec_flip.GetValue())
        else:
            self.canvas.set_section(False)

    def on_section_axis_changed(self, event):
        self.sld_section.SetValue(500)
        self._sync_section_range()

    def on_section_slider(self, event):
        self._sync_section_range()

    def on_section_flip(self, event):
        self._sync_section_range()

    def on_section_mid(self, event):
        self.sld_section.SetValue(500)
        self._sync_section_range()

    def on_measure_toggle(self, event):
        active = self.btn_measure.GetValue()
        self.measure_bar.Show(active)
        self.left_panel.Layout()
        self.canvas.set_measure_active(active)
        if active:
            self.canvas.prewarm_measure_scene_async()

    def on_measure_mode_selected(self, mode_id: str):
        for k, tb in self._measure_mode_btns.items():
            tb.SetValue(k == mode_id)
        self.canvas.set_measure_mode(mode_id)

    def _on_measure_updated(self, e1: PickEntity | None, e2: PickEntity | None, res: MeasureResult | None):
        if res is None:
            self.lbl_measure_readout.SetLabelText(
                "Click two entities in 3D view (Point, Edge, Face, or Axis) — Esc to clear"
            )
        else:
            self.lbl_measure_readout.SetLabelText(res.headline)
        self.measure_bar.Layout()

    def on_snapshot(self, event):
        default_dir = os.path.dirname(self.pcb_filepath) if self.pcb_filepath else ""
        stem = os.path.splitext(os.path.basename(self.pcb_filepath))[0] if self.pcb_filepath else "viewer2"
        with wx.FileDialog(
            self,
            "Save 3D Snapshot (PNG)",
            defaultDir=default_dir,
            defaultFile=f"{stem}_3d.png",
            wildcard="PNG image (*.png)|*.png",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            out_path = dlg.GetPath()
            if not out_path.lower().endswith(".png"):
                out_path += ".png"
        if self.canvas.capture_png(out_path):
            self.lbl_bbox.SetLabelText(f"Saved: {os.path.basename(out_path)}")
            self.left_panel.Layout()
        else:
            wx.MessageBox("Failed to capture 3D snapshot.", "Snapshot Error", wx.OK | wx.ICON_ERROR)

    # -------------------------------------------------------------------------
    # Interactive PCB Cross-Probing + 3D Viewport Highlight
    # -------------------------------------------------------------------------

    def _highlight_polygon_in_3d(
        self,
        polygon: list[tuple[float, float]],
        side: str,
        color,
        z_extra: float = 0.05,
    ):
        if self.board_geometry is None or not polygon:
            self.canvas.set_highlight_loops([])
            return
        loops = build_highlight_polylines(
            polygon,
            board=self.board_geometry,
            markers=self.fold_markers,
            removal_zones=self.removal_zones,
            stackup=self.stackup,
            num_bend_subdivisions=self.config.bend_subdivisions,
            side=side,
            apply_bend=self.cb_bend.GetValue(),
            z_extra=z_extra,
        )
        self.canvas.set_highlight_loops(loops, color=color)

    def _refresh_active_highlight(self):
        if not self._active_highlight:
            return
        kind, idx = self._active_highlight
        if kind == "cavity" and 0 <= idx < len(self.removal_zones):
            z = self.removal_zones[idx]
            self._highlight_polygon_in_3d(z.polygon, side=z.side or "top", color=(0.0, 0.72, 1.0))
        elif kind == "stiffener" and 0 <= idx < len(self.stiffener_regions):
            s = self.stiffener_regions[idx]
            z_ex = (s.thickness + 0.05) if (s.enabled and self.cb_stiffeners.GetValue()) else 0.05
            self._highlight_polygon_in_3d(s.outline, side=s.side, color=(0.15, 0.85, 0.35), z_extra=z_ex)
        elif kind == "fold" and 0 <= idx < len(self.fold_markers):
            m = self.fold_markers[idx]
            poly = [m.line_a_start, m.line_a_end, m.line_b_end, m.line_b_start]
            self._highlight_polygon_in_3d(poly, side="both", color=(0.98, 0.62, 0.05))
        else:
            self._active_highlight = None
            self.canvas.set_highlight_loops([])

    def _set_active_fold(self, fold_index: int):
        for i, ctrl in enumerate(self.fold_controls):
            ctrl.set_highlighted(i == fold_index)

    def _set_active_cavity(self, cavity_index: int):
        for i, ctrl in enumerate(self.cavity_controls):
            ctrl.set_highlighted(i == cavity_index)

    def _set_active_stiffener(self, stiffener_index: int):
        for i, ctrl in enumerate(self.stiffener_controls):
            ctrl.set_highlighted(i == stiffener_index)

    def on_cavity_selected(self, cavity_index: int, force: bool = False):
        if 0 <= cavity_index < len(self.removal_zones):
            already = (self._active_highlight == ("cavity", cavity_index))
            self._set_active_fold(-1)
            self._set_active_cavity(cavity_index)
            self._set_active_stiffener(-1)
            self._active_highlight = ("cavity", cavity_index)
            if force or not already:
                z = self.removal_zones[cavity_index]
                select_pcb_item_by_uuid(self.pcb_filepath, z.uuid)
            self._refresh_active_highlight()

    def on_stiffener_selected(self, stiffener_index: int, force: bool = False):
        if 0 <= stiffener_index < len(self.stiffener_regions):
            already = (self._active_highlight == ("stiffener", stiffener_index))
            self._set_active_fold(-1)
            self._set_active_cavity(-1)
            self._set_active_stiffener(stiffener_index)
            self._active_highlight = ("stiffener", stiffener_index)
            if force or not already:
                s = self.stiffener_regions[stiffener_index]
                select_pcb_item_by_uuid(self.pcb_filepath, s.uuid)
            self._refresh_active_highlight()

    def on_fold_selected(self, fold_index: int, force: bool = False):
        if 0 <= fold_index < len(self.fold_markers):
            already = (self._active_highlight == ("fold", fold_index))
            self._set_active_fold(fold_index)
            self._set_active_cavity(-1)
            self._set_active_stiffener(-1)
            self._active_highlight = ("fold", fold_index)
            if force or not already:
                m = self.fold_markers[fold_index]
                select_pcb_item_by_uuid(self.pcb_filepath, m.uuid)
            self._refresh_active_highlight()

    # -------------------------------------------------------------------------
    # External STEP Model Handlers
    # -------------------------------------------------------------------------

    def on_add_ext_models(self, event):
        default_dir = os.path.dirname(self.pcb_filepath) if self.pcb_filepath else ""
        with wx.FileDialog(
            self,
            "Add External STEP / VRML Models",
            defaultDir=default_dir,
            wildcard="3D CAD Models (*.step;*.stp;*.wrl)|*.step;*.stp;*.wrl|All files (*.*)|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            paths = dlg.GetPaths()

        if not paths:
            return

        pcb_dir = Path(self.pcb_filepath).parent if self.pcb_filepath else None
        last_idx = wx.NOT_FOUND
        for p in paths:
            store_path = p
            if pcb_dir is not None:
                try:
                    rel = os.path.relpath(p, str(pcb_dir))
                    if not rel.startswith(".."):
                        store_path = rel
                except Exception:
                    pass
            entry = {
                "id": str(_uuid_mod.uuid4())[:8],
                "name": Path(p).stem,
                "path": store_path,
                "enabled": True,
                "opacity": 0.40,
                "offset": [0.0, 0.0, 0.0],
                "rotate": [0.0, 0.0, 0.0],
                "scale": 1.0,
            }
            self.config.external_models.append(entry)
            last_idx = len(self.config.external_models) - 1

        self._save_config_now()
        self._populate_model_controls(active_index=last_idx)
        self.start_async_load_external_models()

    def on_ext_model_toggled(self, model_index: int, enabled: bool):
        if not (0 <= model_index < len(self.config.external_models)):
            return
        self.config.external_models[model_index]["enabled"] = bool(enabled)
        enabled_map = {e["id"]: bool(e.get("enabled", True)) for e in self.config.external_models}
        self._save_timer.StartOnce(350)
        self.canvas.set_external_models_enabled(enabled_map)
        self._refresh_model_control_statuses()
        self._update_status_readouts(self.canvas.mesh)
        self._sync_section_range()

    def on_ext_model_opacity_changed(self, model_index: int, pct: int):
        if not (0 <= model_index < len(self.config.external_models)):
            return
        op = round(max(5, min(100, int(pct))) / 100.0, 3)
        entry = self.config.external_models[model_index]
        entry["opacity"] = op
        self.canvas.update_external_model_opacity(entry["id"], op)
        self._save_timer.StartOnce(350)

    def on_rename_ext_model(self, model_index: int):
        if not (0 <= model_index < len(self.config.external_models)):
            return
        entry = self.config.external_models[model_index]
        cur_name = str(entry.get("name", "Model"))
        with wx.TextEntryDialog(self, "External model name:", "Rename Model", cur_name) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                new_name = dlg.GetValue().strip()
                if new_name:
                    entry["name"] = new_name
                    self._save_config_now()
                    self._refresh_model_control_statuses()

    def on_quick_center_ext_model(self, model_index: int):
        if not (0 <= model_index < len(self.config.external_models)) or self.canvas.mesh is None:
            return
        pcb_bounds = self.canvas.mesh.get_bounds()
        if pcb_bounds is None:
            return
        px = 0.5 * (pcb_bounds[0][0] + pcb_bounds[1][0])
        py = 0.5 * (pcb_bounds[0][1] + pcb_bounds[1][1])
        pz = 0.5 * (pcb_bounds[0][2] + pcb_bounds[1][2])
        entry = self.config.external_models[model_index]
        ckey = self._ext_cache_key(self._resolve_ext_path(entry["path"]))
        lm = self._ext_raw_cache.get(ckey) if ckey is not None else None
        if lm is not None and lm.vertices_np is not None and len(lm.vertices_np) > 0 and _NUMPY_AVAILABLE:
            raw_c = 0.5 * (lm.vertices_np.min(axis=0) + lm.vertices_np.max(axis=0))
            sc = float(entry.get("scale", 1.0))
            rot = entry.get("rotate", [0.0, 0.0, 0.0])
            R_tot = _euler_yflip_matrix(rot)
            rc = R_tot @ (raw_c.astype(np.float64) * sc)
            entry["offset"] = [round(px - float(rc[0]), 2), round(py - float(rc[1]), 2), round(pz - float(rc[2]), 2)]
        else:
            entry["offset"] = [round(px, 2), round(py, 2), round(pz, 2)]
        self._save_config_now()
        self._refresh_model_control_statuses()
        self._rebuild_external_gl_buffers()
        self._sync_section_range()

    def on_edit_ext_model(self, model_index: int):
        if not (0 <= model_index < len(self.config.external_models)):
            return
        entry = self.config.external_models[model_index]
        pcb_bounds = self.canvas.mesh.get_bounds() if self.canvas.mesh is not None else None
        pcb_center = (
            (
                0.5 * (pcb_bounds[0][0] + pcb_bounds[1][0]),
                0.5 * (pcb_bounds[0][1] + pcb_bounds[1][1]),
                0.5 * (pcb_bounds[0][2] + pcb_bounds[1][2]),
            )
            if pcb_bounds is not None
            else None
        )
        ckey = self._ext_cache_key(self._resolve_ext_path(entry["path"]))
        lm = self._ext_raw_cache.get(ckey) if ckey is not None else None
        raw_center = None
        if lm is not None and lm.vertices_np is not None and len(lm.vertices_np) > 0:
            c = 0.5 * (lm.vertices_np.min(axis=0) + lm.vertices_np.max(axis=0))
            raw_center = (float(c[0]), float(c[1]), float(c[2]))

        dlg = ExternalModelDialog(self, entry, pcb_center=pcb_center, model_raw_center=raw_center)
        if dlg.ShowModal() == wx.ID_OK:
            self.config.external_models[model_index] = dlg.get_entry()
            self._save_config_now()
            self._refresh_model_control_statuses()
            self._rebuild_external_gl_buffers()
            self._sync_section_range()
        dlg.Destroy()

    def on_remove_ext_model(self, model_index: int):
        if not (0 <= model_index < len(self.config.external_models)):
            return
        self.config.external_models.pop(model_index)
        self._save_config_now()
        nxt = min(model_index, len(self.config.external_models) - 1) if self.config.external_models else wx.NOT_FOUND
        self._populate_model_controls(active_index=nxt)
        self._rebuild_external_gl_buffers()
        self._sync_section_range()

    # -------------------------------------------------------------------------
    # Config Sync & Event Handlers
    # -------------------------------------------------------------------------

    @staticmethod
    def _fold_config_key(marker, fold_index: int) -> str:
        return getattr(marker, "uuid", "") or str(fold_index)

    def _sync_zone_record_in_config(self, z: RemovalZone):
        self.config.set_cavity_params(
            z.uuid or z.id,
            side=z.side or "top",
            name=z.name,
            depth_mm=z.depth_mm,
            is_flex=z.is_flex,
            enabled=bool(z.enabled),
        )

    def _sync_stiffener_record_in_config(self, s: StiffenerRegion):
        self.config.set_stiffener_params(
            s.uuid or getattr(s, "id", "") or s.name,
            side=s.side,
            name=s.name,
            thickness_mm=s.thickness,
            enabled=bool(s.enabled),
        )

    def _sync_fold_record_in_config(self, m, fold_index: int):
        key = self._fold_config_key(m, fold_index)
        if key:
            self.config.set_fold_params(
                key,
                angle_degrees=float(getattr(m, "angle_degrees", 90.0)),
                name=getattr(m, "label", "") or f"Fold {fold_index + 1}",
            )

    def _ensure_items_in_config(self):
        for z in self.removal_zones:
            key = z.uuid or z.id
            if key and key not in self.config.cavities:
                self._sync_zone_record_in_config(z)
        for s in self.stiffener_regions:
            key = s.uuid or getattr(s, "id", "") or s.name
            if key and key not in self.config.stiffeners:
                self._sync_stiffener_record_in_config(s)
        for i, m in enumerate(getattr(self, "fold_markers", None) or []):
            key = self._fold_config_key(m, i)
            if key and key not in self.config.folds:
                self._sync_fold_record_in_config(m, i)

    def on_rename_fold(self, fold_index: int):
        if fold_index >= len(self.fold_markers):
            return
        m = self.fold_markers[fold_index]
        cur_name = m.label or f"Fold {fold_index + 1}"
        with wx.TextEntryDialog(self, "Bend zone name:", "Rename Bend Zone", cur_name) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                new_name = dlg.GetValue().strip()
                if new_name:
                    m.label = new_name
                    key = self._fold_config_key(m, fold_index)
                    self.config.set_fold_params(key, angle_degrees=m.angle_degrees, name=new_name)
                    self._save_config_now()
                    self.run_validation()

    def on_rename_cavity(self, cavity_index: int):
        if cavity_index >= len(self.removal_zones):
            return
        z = self.removal_zones[cavity_index]
        with wx.TextEntryDialog(self, "Cavity name:", "Rename Cavity", z.name) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                new_name = dlg.GetValue().strip()
                if new_name:
                    z.name = new_name
                    self._sync_zone_record_in_config(z)
                    self._save_config_now()
                    self.run_validation()

    def on_cavity_changed(self, cavity_index: int, *, enabled: bool, depth_mm: float, is_flex: bool):
        if cavity_index >= len(self.removal_zones):
            return
        z = self.removal_zones[cavity_index]
        z.enabled = bool(enabled)
        z.depth_mm = float(depth_mm)
        z.is_flex = bool(is_flex)
        z.kind = "FLEX" if z.is_flex else "CAVITY"
        self._sync_zone_record_in_config(z)
        self._save_timer.StartOnce(350)
        self.start_async_mesh_build(reset_camera=False)

    def on_rename_stiffener(self, stiffener_index: int):
        if stiffener_index >= len(self.stiffener_regions):
            return
        s = self.stiffener_regions[stiffener_index]
        with wx.TextEntryDialog(self, "Stiffener name:", "Rename Stiffener", s.name) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                new_name = dlg.GetValue().strip()
                if new_name:
                    s.name = new_name
                    self._sync_stiffener_record_in_config(s)
                    self._save_config_now()
                    self.run_validation()

    def on_stiffener_changed(self, stiffener_index: int, *, enabled: bool, thickness_mm: float):
        if stiffener_index >= len(self.stiffener_regions):
            return
        s = self.stiffener_regions[stiffener_index]
        s.enabled = bool(enabled)
        s.thickness = float(thickness_mm)
        self._sync_stiffener_record_in_config(s)
        self._save_timer.StartOnce(350)
        self.start_async_mesh_build(reset_camera=False)

    def on_fold_angle_changed(self, fold_index: int, angle: float):
        if fold_index < len(self.fold_markers):
            m = self.fold_markers[fold_index]
            m.angle_degrees = angle
            rad = abs(math.radians(angle))
            m.radius = m.zone_width / rad if rad > 1e-6 else float("inf")
            key = self._fold_config_key(m, fold_index)
            self.config.set_fold_params(key, angle_degrees=angle, name=m.label)

        self._save_timer.StartOnce(350)
        self.start_async_mesh_build(reset_camera=False)

    def run_validation(self, stiffeners: list = None):
        if not hasattr(self, "validation_text") or self.board_geometry is None:
            return
        if stiffeners is None:
            stiffeners = [s for s in self.stiffener_regions if s.enabled and s.thickness > 0]

        result = validate_design(
            self.fold_markers,
            self.board_geometry,
            stiffeners,
            self.config,
            removal_zones=self.removal_zones,
            stackup=self.stackup,
        )

        for i, ctrl in enumerate(self.fold_controls):
            if i < len(self.fold_markers):
                m = self.fold_markers[i]
                status = get_fold_radius_status(
                    m, self.config, removal_zones=self.removal_zones, stackup=self.stackup,
                )
                hard_errors = [
                    w for w in result.warnings
                    if w.category in ("stiffener", "rigid_flex") and w.details.get("fold_index") == i
                ]
                if hard_errors:
                    status = "red"
                    tooltip = hard_errors[0].message
                else:
                    r_warn = [
                        w for w in result.get_by_category("bend_radius")
                        if w.details.get("fold_index") == i
                    ]
                    r_str = f"R={m.radius:.2f} mm" if math.isfinite(m.radius) else "flat"
                    tooltip = r_warn[0].message if r_warn else f"W={m.zone_width:.2f} mm, {r_str}"
                base_lbl = m.label or f"Fold {i + 1}"
                ctrl.set_status(status, tooltip, subtitle=base_lbl)

        board_t = float(getattr(self.stackup, "total_thickness", 0.0) or self.config.board_thickness or 1.6)
        cav_errors = result.get_by_category("cavity")
        for i, ctrl in enumerate(self.cavity_controls):
            if i < len(self.removal_zones):
                z = self.removal_zones[i]
                side_tag = "F" if (z.side or "").lower() == "top" else "B"
                mat_tag = "PI" if z.is_flex else "FR4"
                rem_t = max(0.0, board_t - float(z.depth_mm))
                hit = next(
                    (
                        w for w in cav_errors
                        if z.name in (w.details.get("top_zone"), w.details.get("bottom_zone"))
                    ),
                    None,
                )
                if not z.enabled:
                    status = "disabled"
                    tooltip = f"Disabled ({mat_tag}, {z.depth_mm:.2f} mm)"
                elif hit is not None:
                    status = "red"
                    tooltip = hit.message
                else:
                    status = "green"
                    tooltip = f"Depth {z.depth_mm:.2f} mm / Board {board_t:.2f} mm ({rem_t:.2f} mm remaining, {mat_tag})"
                ctrl.set_status(status, tooltip, subtitle=f"[{side_tag}] {z.name}")

        stiff_errors = result.get_by_category("stiffener")
        conflict_by_stiff: dict[int, str] = {}
        for w in stiff_errors:
            s_idx = w.details.get("stiffener_index")
            if isinstance(s_idx, int) and 0 <= s_idx < len(stiffeners):
                hit_s = stiffeners[s_idx]
                for orig_i, orig_s in enumerate(self.stiffener_regions):
                    if (orig_s.uuid and orig_s.uuid == hit_s.uuid) or orig_s.name == hit_s.name:
                        conflict_by_stiff.setdefault(orig_i, w.message)
        for i, ctrl in enumerate(self.stiffener_controls):
            if i < len(self.stiffener_regions):
                s = self.stiffener_regions[i]
                side_tag = "F" if (s.side or "").lower() == "top" else "B"
                side_name = "Top" if side_tag == "F" else "Bottom"
                if not s.enabled:
                    status = "disabled"
                    tooltip = f"Disabled ({side_name}, {s.thickness:.2f} mm)"
                elif i in conflict_by_stiff:
                    status = "red"
                    tooltip = conflict_by_stiff[i]
                else:
                    status = "green"
                    tooltip = f"{side_name} stiffener, thickness {s.thickness:.2f} mm"
                ctrl.set_status(status, tooltip, subtitle=f"[{side_tag}] {s.name}")

        if result.has_errors or result.has_warnings:
            if result.error_count > 0:
                self.validation_text.SetLabelText(
                    f"⚠ {result.error_count} error(s), {result.warning_count} warning(s)"
                )
                self.validation_text.SetForegroundColour(self.palette["red"])
            else:
                self.validation_text.SetLabelText(f"⚠ {result.warning_count} warning(s)")
                self.validation_text.SetForegroundColour(self.palette["yellow"])
            details = [
                f"{'❌' if w.severity == 'error' else '⚠'} {w.message}"
                for w in result.warnings if w.severity != "info"
            ]
            self.validation_details.SetValue("\n".join(details))
            self.validation_details.Show()
        else:
            self.validation_text.SetLabelText("✓ No issues detected")
            self.validation_text.SetForegroundColour(self.palette["green"])
            self.validation_details.Hide()
        self.tab_flex.FitInside()
        self.tab_flex.Layout()

    def on_edit_layer_mapping(self, event):
        self._flush_pending_save()
        dlg = LayerMappingDialog(self, self.config, self.pcb)
        if dlg.ShowModal() == wx.ID_OK:
            mapping = dlg.get_mapping()
            changed = any(getattr(self.config, k, "") != v for k, v in mapping.items())
            if changed:
                for k, v in mapping.items():
                    setattr(self.config, k, v)
                self._active_highlight = None
                self.canvas.set_highlight_loops([])
                if self.pcb:
                    self.removal_zones = extract_removal_zones(self.pcb, self.stackup, self.config)
                    self.stiffener_regions = extract_stiffeners(self.pcb, self.config)
                    self.fold_markers = (
                        detect_fold_markers(self.pcb, layer=self.config.marker_layer)
                        if self.config.marker_layer
                        else []
                    )
                    self._apply_saved_fold_params()
                    self._ensure_items_in_config()
                    self._populate_cavity_controls()
                    self._populate_stiffener_controls()
                    self._populate_fold_controls()
                self._update_layer_box_labels()
                self._save_config_now()
                self.tab_flex.FitInside()
                self.tab_flex.Layout()
                self.start_async_mesh_build(reset_camera=False)
        dlg.Destroy()

    def on_view_config(self, event):
        self._flush_pending_save()
        self._ensure_items_in_config()
        cfg_path = str(Viewer2Config.config_path_for_pcb(self.pcb_filepath)) if self.pcb_filepath else None
        dlg = Viewer2ConfigDialog(self, self.config, cfg_path)
        if dlg.ShowModal() == wx.ID_OK and dlg.result_config is not None:
            self._load_gen += 1
            self.config = dlg.result_config
            self._active_highlight = None
            self.canvas.set_highlight_loops([])
            if self.pcb:
                board_info = self.pcb.get_board_info()
                if board_info.thickness > 0:
                    self.config.board_thickness = board_info.thickness
                self.stackup = BoardStackup.from_pcb(self.pcb, self.config)
                self.removal_zones = extract_removal_zones(self.pcb, self.stackup, self.config)
                self.stiffener_regions = extract_stiffeners(self.pcb, self.config)
                self.fold_markers = (
                    detect_fold_markers(self.pcb, layer=self.config.marker_layer)
                    if self.config.marker_layer
                    else []
                )
                self._apply_saved_fold_params()
                self._ensure_items_in_config()
                self._populate_cavity_controls()
                self._populate_stiffener_controls()
                self._populate_fold_controls()
            self._update_layer_box_labels()
            self._populate_model_controls()
            self._sync_controls_from_config()
            self.tab_flex.FitInside()
            self.tab_flex.Layout()
            self.tab_models.FitInside()
            self.tab_models.Layout()
            self.start_async_mesh_build(reset_camera=False)
            self.start_async_load_external_models()
        dlg.Destroy()

    def on_refresh(self, event):
        self._ext_raw_cache.clear()
        self.set_pcb_unsaved_warning(_is_live_pcb_modified(self.pcb_filepath))
        if self.pcb_filepath:
            self.start_async_pcb_load(reset_camera=False)
        elif self.board_geometry is not None:
            self.start_async_mesh_build(reset_camera=False)
            if self.config.external_models:
                self.start_async_load_external_models()

    def _reload_pcb_synchronously(self) -> bool:
        """Reload `.kicad_pcb` + `viewer2-config.json` synchronously so live state matches disk."""
        if not self.pcb_filepath or not os.path.isfile(self.pcb_filepath):
            return False
        try:
            self._flush_pending_save()
            self._load_gen += 1
            self._mesh_gen += 1
            pcb_stat = self._stat_pcb_file(self.pcb_filepath)
            pcb = KiCadPCB.load(self.pcb_filepath)
            geom = extract_geometry(pcb)
            cfg = Viewer2Config.load_for_pcb(self.pcb_filepath)
            board_info = pcb.get_board_info()
            if board_info.thickness > 0:
                cfg.board_thickness = board_info.thickness
            stackup = BoardStackup.from_pcb(pcb, cfg)
            zones = extract_removal_zones(pcb, stackup, cfg)
            stiffs = extract_stiffeners(pcb, cfg)
            markers = detect_fold_markers(pcb, layer=cfg.marker_layer) if cfg.marker_layer else []

            self.pcb = pcb
            self._loaded_pcb_stat = pcb_stat
            self.board_geometry = geom
            self.config = cfg
            self.stackup = stackup
            self.removal_zones = zones
            self.stiffener_regions = stiffs
            self.fold_markers = markers
            self._apply_saved_fold_params()
            self._ensure_items_in_config()
            self._active_highlight = None
            self.canvas.set_highlight_loops([])

            self._update_layer_box_labels()
            self._populate_cavity_controls()
            self._populate_stiffener_controls()
            self._populate_fold_controls()
            self._populate_model_controls()
            self._sync_controls_from_config()
            self.tab_flex.FitInside()
            self.tab_flex.Layout()
            self.tab_models.FitInside()
            self.tab_models.Layout()
            self.start_async_mesh_build(reset_camera=False)
            self.start_async_load_external_models()
            return True
        except Exception as exc:
            wx.MessageBox(f"Failed to reload PCB:\n{exc}", "3D-Viewer2 Error", wx.OK | wx.ICON_ERROR)
            return False

    def on_export_step(self, event):
        if not self.pcb_filepath or not os.path.exists(self.pcb_filepath):
            wx.MessageBox(
                "Please save the .kicad_pcb file first before exporting STEP.",
                "Export STEP",
                wx.OK | wx.ICON_WARNING,
            )
            return

        is_mod = _is_live_pcb_modified(self.pcb_filepath)
        self.set_pcb_unsaved_warning(is_mod)
        if is_mod:
            ans = wx.MessageBox(
                "The PCB has unsaved changes in KiCad PCB Editor.\n"
                "STEP export reads the saved .kicad_pcb file from disk, so unsaved edits will not be included.\n\n"
                "Export the last saved PCB anyway?",
                "Unsaved PCB Changes",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                self,
            )
            if ans != wx.YES:
                return

        if self.pcb is None:
            if not self._reload_pcb_synchronously():
                return
        else:
            cur_stat = self._stat_pcb_file(self.pcb_filepath)
            if (
                self._loaded_pcb_stat is not None
                and cur_stat is not None
                and cur_stat != self._loaded_pcb_stat
            ):
                ans_reload = wx.MessageBox(
                    "The .kicad_pcb file on disk has been modified since 3D-Viewer2 loaded it.\n"
                    "Exporting without reloading may cause bend zones, cavities, or stiffeners to be out of sync.\n\n"
                    "Reload PCB now before exporting?",
                    "PCB Modified on Disk",
                    wx.YES_NO | wx.CANCEL | wx.YES_DEFAULT | wx.ICON_WARNING,
                    self,
                )
                if ans_reload == wx.CANCEL:
                    return
                if ans_reload == wx.YES:
                    if not self._reload_pcb_synchronously():
                        return

        self._flush_pending_save()

        base_stem = os.path.splitext(self.pcb_filepath)[0]
        aux_origin = (
            getattr(self.board_geometry, "aux_axis_origin", (0.0, 0.0))
            if self.board_geometry is not None
            else (0.0, 0.0)
        )
        models_state = "off"
        if self.cb_3d_models.GetValue():
            sub_flags = []
            if self.cb_dnp_models.GetValue():
                sub_flags.append("+DNP")
            if self.cb_unspecified_models.GetValue():
                sub_flags.append("+Unspecified")
            else:
                sub_flags.append("no Unspecified")
            models_state = f"on ({', '.join(sub_flags)})"
        stiff_state = "on" if self.cb_stiffeners.GetValue() else "off"
        wysiwyg_summary = (
            "WYSIWYG: exports current fold angles, enabled cavities/stiffeners, external models, "
            f"and View visibility toggles (3D Models: {models_state}, Stiffeners: {stiff_state})."
        )
        dlg = ExportStepDialog(
            self,
            base_stem=base_stem,
            default_flat=not self.cb_bend.GetValue(),
            default_drill_origin=bool(self.config.step_drill_origin),
            aux_origin=aux_origin,
            wysiwyg_summary=wysiwyg_summary,
        )
        if dlg.ShowModal() != wx.ID_OK:
            dlg.Destroy()
            return
        opts = dlg.get_options()
        dlg.Destroy()

        output_path = opts["output_path"]
        if not output_path:
            return

        plugin_dir = os.path.dirname(os.path.abspath(__file__))
        cli_script = os.path.join(plugin_dir, "step_export_cli.py")
        py_exe = _call_find_external_python(require_ocp=True)
        if not py_exe or not os.path.exists(cli_script):
            wx.MessageBox(
                "Could not locate an external Python interpreter with OpenCascade (cadquery-ocp) "
                "or step_export_cli.py.",
                "Export STEP Error",
                wx.OK | wx.ICON_ERROR,
            )
            return

        for i, ctrl in enumerate(self.fold_controls):
            if i < len(self.fold_markers):
                ang = ctrl.get_angle()
                m = self.fold_markers[i]
                m.angle_degrees = ang
                rad = abs(math.radians(ang))
                m.radius = m.zone_width / rad if rad > 1e-6 else float("inf")
                self.config.set_fold_params(self._fold_config_key(m, i), angle_degrees=ang, name=m.label)
        for z in self.removal_zones:
            self._sync_zone_record_in_config(z)
        for s in self.stiffener_regions:
            self._sync_stiffener_record_in_config(s)
        self.config.step_drill_origin = bool(opts["use_drill_origin"])
        self._save_config_now()

        live_state = {
            "config": self.config.to_dict(),
            "flat": opts["flat"],
            "include_3d_models": self.cb_3d_models.GetValue(),
            "include_dnp_models": self.cb_dnp_models.GetValue(),
            "include_unspecified_models": self.cb_unspecified_models.GetValue(),
            "include_stiffeners": self.cb_stiffeners.GetValue(),
            "include_pads": opts["include_pads"],
            "include_traces": opts["include_traces"],
            "include_copper_pours": opts["include_copper_pours"] and self.cb_copper_zones.GetValue(),
            "use_drill_origin": opts["use_drill_origin"],
            "markers": [
                {
                    "line_a_start": list(m.line_a_start),
                    "line_a_end": list(m.line_a_end),
                    "line_b_start": list(m.line_b_start),
                    "line_b_end": list(m.line_b_end),
                    "angle_degrees": m.angle_degrees,
                    "zone_width": m.zone_width,
                    "radius": m.radius if math.isfinite(m.radius) else 1e9,
                    "axis": list(m.axis),
                    "center": list(m.center),
                    "label": m.label,
                    "uuid": m.uuid,
                }
                for m in self.fold_markers
            ],
        }

        state_file = None
        prog = None
        proc = None
        try:
            fd, state_file = tempfile.mkstemp(prefix="viewer2_step_", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(live_state, f, indent=2)

            env = get_sanitized_subprocess_env()

            cmd = [
                py_exe,
                cli_script,
                self.pcb_filepath,
                output_path,
                "--profile",
                opts["profile"],
                "--state-json",
                state_file,
            ]
            prog = wx.ProgressDialog(
                "Exporting STEP (AP214)",
                "Starting isolated STEP export worker...",
                maximum=100,
                parent=self,
                style=wx.PD_APP_MODAL | wx.PD_AUTO_HIDE | wx.PD_CAN_ABORT,
            )

            popen_kwargs: dict = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "env": env,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(cmd, **popen_kwargs)

            line_q: queue.Queue[str | None] = queue.Queue()

            def _drain_stdout():
                try:
                    if proc.stdout is not None:
                        for raw_line in proc.stdout:
                            line_q.put(raw_line)
                except Exception:
                    pass
                finally:
                    line_q.put(None)

            reader_t = threading.Thread(target=_drain_stdout, daemon=True, name="viewer2-step-log")
            reader_t.start()

            logs: list[str] = []
            cancelled = False
            eof = False
            last_status = "Exporting STEP assembly..."
            while not eof:
                if not self or self.IsBeingDeleted():
                    cancelled = True
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    break

                got_line = False
                try:
                    item = line_q.get(timeout=0.08)
                    if item is None:
                        eof = True
                    else:
                        txt = item.strip()
                        if txt:
                            logs.append(txt)
                            last_status = txt[:90]
                        got_line = True
                except queue.Empty:
                    if proc.poll() is not None and not reader_t.is_alive():
                        eof = True

                if prog is not None and self and not self.IsBeingDeleted():
                    keep, _ = prog.Pulse(last_status if got_line else "")
                    if not self or self.IsBeingDeleted() or not keep:
                        cancelled = True
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        break

            try:
                ret = proc.wait(timeout=3.0 if cancelled else None)
            except subprocess.TimeoutExpired:
                proc.kill()
                ret = proc.wait()

            if prog is not None:
                prog.Destroy()
                prog = None

            if not self or self.IsBeingDeleted():
                return

            if cancelled:
                wx.MessageBox("STEP export cancelled.", "Export STEP", wx.OK | wx.ICON_INFORMATION)
            elif ret == 0 and os.path.exists(output_path):
                size_mb = os.path.getsize(output_path) / (1024 * 1024)
                wx.MessageBox(
                    f"STEP AP214 assembly exported successfully!\n\n"
                    f"File: {output_path}\n"
                    f"Size: {size_mb:.2f} MB",
                    "Export STEP Complete",
                    wx.OK | wx.ICON_INFORMATION,
                )
            else:
                tail = "\n".join(logs[-15:])
                wx.MessageBox(
                    f"STEP export failed (exit code {ret}):\n\n{tail}",
                    "Export STEP Error",
                    wx.OK | wx.ICON_ERROR,
                )
        except Exception as e:
            if prog is not None:
                try:
                    prog.Destroy()
                except Exception:
                    pass
                prog = None
            if self and not self.IsBeingDeleted():
                wx.MessageBox(f"Export STEP error:\n{e}", "Export STEP Error", wx.OK | wx.ICON_ERROR)
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                except Exception:
                    pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass
            if prog is not None:
                try:
                    prog.Destroy()
                except Exception:
                    pass
            if state_file and os.path.exists(state_file):
                try:
                    os.remove(state_file)
                except OSError:
                    pass


def show_viewer(
    board_geometry: BoardGeometry = None,
    fold_markers: list = None,
    standalone: bool = False,
    config: Viewer2Config = None,
    pcb: KiCadPCB = None,
    pcb_filepath: str = None,
):
    if standalone:
        if (
            sys.platform.startswith("linux")
            and os.environ.get("WAYLAND_DISPLAY")
            and not os.environ.get("GDK_BACKEND")
            and os.environ.get("DISPLAY")
            and _is_wx_glcanvas_glx_only()
        ):
            os.environ["GDK_BACKEND"] = "x11"
        app = wx.App()
        if not check_opengl_available():
            return
        frame = Viewer2Frame(
            None, board_geometry, fold_markers, config=config, pcb=pcb, pcb_filepath=pcb_filepath,
            async_init=True,
        )
        frame.Show()
        app.MainLoop()
    else:
        if not check_opengl_available():
            return
        frame = Viewer2Frame(
            None, board_geometry, fold_markers, config=config, pcb=pcb, pcb_filepath=pcb_filepath,
            async_init=True,
        )
        frame.Show()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 viewer.py <board.kicad_pcb>")
        sys.exit(1)
    target = sys.argv[1]
    if not os.path.isfile(target):
        print(f"PCB file not found: {target}", file=sys.stderr)
        sys.exit(1)
    show_viewer(standalone=True, pcb_filepath=target)
