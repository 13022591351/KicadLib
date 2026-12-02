"""
3D model loader for KiCad component and external mechanical models.

Crash-proof loading strategy (prevents OCCT ABI collisions inside KiCad):
1. STEP / STP: Batch-tessellated in an isolated external Python worker
   (`step_worker.py` via `cascadio` + `trimesh` or `OCP`) and disk-cached as
   `.npz` under `MODEL_CACHE_DIR`; direct `trimesh` STEP loading is used only
   outside KiCad, with automatic sibling `.wrl` fallback when unavailable.
2. WRL (VRML 1.0 & 2.0): Parsed first by the zero-dependency native scene-graph
   parser (`parse_wrl_native`), with `trimesh` and sibling `.step` fallbacks.
3. Embedded models (`kicad-embed://...`): Extracted to a content-addressed cache
   under `MODEL_CACHE_DIR/embedded/`.
"""

import base64
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Optional

try:
    import numpy as np
    _numpy_available = True
except ImportError:
    np = None
    _numpy_available = False


def _is_in_kicad_process() -> bool:
    """Detect whether code is running inside KiCad's GUI/embedded Python process."""
    if "pcbnew" in sys.modules:
        return True

    try:
        for path_str in (sys.executable or "", sys.prefix or ""):
            low = path_str.lower()
            if "kicad.app" in low or "pcbnew" in low or os.path.basename(low).startswith("kicad"):
                return True
            if sys.platform == "win32" and "\\kicad\\" in low and "\\bin\\" in low:
                return True
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            for dll in ("_pcbnew.kiface", "_pcbnew.pyd", "kicommon.dll"):
                if k32.GetModuleHandleW(dll):
                    return True
        except Exception:
            pass
    else:
        try:
            with open("/proc/self/maps", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    low = line.lower()
                    if "_pcbnew.kiface" in low or "libkicommon" in low or "libkicad" in low:
                        return True
                    if "libtkernel" in low and not any(
                        ext in low for ext in ("site-packages", "dist-packages", "cascadio", "ocp", "cadquery")
                    ):
                        return True
        except OSError:
            pass

    return False


def get_sanitized_subprocess_env() -> dict[str, str]:
    """Return a clean environment dict for isolated external Python subprocesses."""
    env = os.environ.copy()
    for var in (
        "PYTHONHOME",
        "PYTHONPATH",
        "__PYVENV_LAUNCHER__",
        "LD_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
        "KICAD_RUN_FROM_BUILD_DIR",
    ):
        env.pop(var, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


_in_kicad = _is_in_kicad_process()
_trimesh_available = False

try:
    if _in_kicad and "cascadio" not in sys.modules:
        sys.modules["cascadio"] = None
        try:
            import trimesh
        finally:
            if sys.modules.get("cascadio") is None:
                sys.modules.pop("cascadio", None)
    else:
        import trimesh
    _trimesh_available = True
except ImportError:
    pass


@dataclass
class LoadedModel:
    """A loaded 3D model stored as contiguous NumPy arrays in millimeters."""
    source_path: str = ""
    loader_used: str = "unknown"
    min_point: tuple[float, float, float] = (0.0, 0.0, 0.0)
    max_point: tuple[float, float, float] = (0.0, 0.0, 0.0)
    vertices_np: object = None
    faces_np: object = None
    colors_np: object = None


_model_memory_cache: OrderedDict = OrderedDict()
_model_cache_lock = threading.Lock()
_MODEL_CACHE_MAX = 128


def _cache_get(key):
    with _model_cache_lock:
        val = _model_memory_cache.get(key)
        if val is not None:
            _model_memory_cache.move_to_end(key)
        return val


def _cache_put(key, val):
    with _model_cache_lock:
        _model_memory_cache[key] = val
        _model_memory_cache.move_to_end(key)
        while len(_model_memory_cache) > _MODEL_CACHE_MAX:
            _model_memory_cache.popitem(last=False)


_kicad_user_vars_cache: Optional[tuple[tuple, dict[str, str]]] = None
_kicad_pro_vars_cache: dict[str, tuple[int, dict[str, str]]] = {}
_kicad_vars_lock = threading.Lock()

_external_python_cache: dict[tuple[str, bool], Optional[str]] = {}
_external_python_lock = threading.Lock()

MODEL_CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
    "kicad_viewer2",
    "models",
)


def _is_venv_python(cand_abs: str) -> bool:
    """Return True if `cand_abs` resides inside a standard `pyvenv.cfg` virtual environment."""
    parent = os.path.dirname(cand_abs)
    return (
        os.path.isfile(os.path.join(parent, "pyvenv.cfg"))
        or os.path.isfile(os.path.join(os.path.dirname(parent), "pyvenv.cfg"))
    )


def _is_disallowed_override_python(cand: str) -> bool:
    """Return True only when an explicit override binary is literally `kicad`/`pcbnew` or a WindowsApps stub."""
    cand_abs = os.path.normpath(os.path.abspath(cand))
    norm_orig = cand_abs.lower()
    try:
        norm_real = os.path.normpath(os.path.realpath(cand)).lower()
    except OSError:
        norm_real = norm_orig
    if "windowsapps" in norm_orig or "windowsapps" in norm_real:
        return True
    for p in (norm_orig, norm_real):
        stem = os.path.splitext(os.path.basename(p))[0]
        if stem in ("kicad", "pcbnew"):
            return True
    return False


def _is_kicad_embedded_python(cand: str) -> bool:
    """Return True only for KiCad's own bundled Python or Windows Store stub (never system Python or user venvs)."""
    cand_abs = os.path.normpath(os.path.abspath(cand))
    norm_orig = cand_abs.lower()
    try:
        cand_real = os.path.normpath(os.path.realpath(cand))
        norm_real = cand_real.lower()
    except OSError:
        cand_real = cand_abs
        norm_real = norm_orig

    if "windowsapps" in norm_orig or "windowsapps" in norm_real:
        return True
    for p in (norm_orig, norm_real):
        base = os.path.basename(p)
        stem = os.path.splitext(base)[0]
        if stem in ("kicad", "pcbnew") or "pcbnew" in base:
            return True
    if "/kicad.app/contents/" in norm_orig.replace("\\", "/") or "/kicad.app/contents/" in norm_real.replace("\\", "/"):
        return True
    if sys.platform == "win32":
        for p in (norm_orig.replace("/", "\\"), norm_real.replace("/", "\\")):
            if "\\kicad\\" in p and "\\bin\\python" in p:
                return True
    if _in_kicad or _is_in_kicad_process():
        try:
            if sys.executable and "kicad" in os.path.basename(sys.executable).lower():
                exe_abs = os.path.normpath(os.path.abspath(sys.executable))
                if cand_abs == exe_abs:
                    return True
                if not _is_venv_python(cand_abs) and cand_real == os.path.normpath(os.path.realpath(sys.executable)):
                    return True
            if (
                sys.prefix
                and "kicad" in sys.prefix.lower()
                and not os.path.isfile(os.path.join(sys.prefix, "pyvenv.cfg"))
            ):
                pref_abs = os.path.normpath(os.path.abspath(sys.prefix)) + os.sep
                if (cand_abs + os.sep).startswith(pref_abs):
                    return True
                if not _is_venv_python(cand_abs):
                    pref_real = os.path.normpath(os.path.realpath(sys.prefix)) + os.sep
                    if (cand_real + os.sep).startswith(pref_real):
                        return True
        except OSError:
            pass
    return False


def _python_has_cad_backend(py_exe: str, require_ocp: bool = False) -> bool:
    run_kwargs = {
        "capture_output": True,
        "text": True,
        "timeout": 6,
        "env": get_sanitized_subprocess_env(),
    }
    if sys.platform == "win32":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if require_ocp:
        probe = (
            "import importlib.util as u, sys; "
            "sys.exit(0 if (u.find_spec('OCP') is not None and u.find_spec('numpy') is not None) else 1)"
        )
    else:
        probe = (
            "import importlib.util as u, sys; "
            "sys.exit(0 if ((u.find_spec('cascadio') is not None or u.find_spec('OCP') is not None) "
            "and u.find_spec('numpy') is not None) else 1)"
        )
    try:
        proc = subprocess.run([py_exe, "-B", "-c", probe], **run_kwargs)
        return proc.returncode == 0
    except Exception:
        return False


def _find_external_python(require_ocp: bool = False) -> Optional[str]:
    """Find an external Python 3 interpreter, preferring one with `OCP` (when `require_ocp=True`) or `cascadio`/`OCP`."""
    global _external_python_cache

    override_raw = (
        os.environ.get("VIEWER2_PYTHON")
        or os.environ.get("EXPORT_TOOLKIT_VIEWER2_PYTHON")
        or ""
    ).strip()
    cache_key = (override_raw, bool(require_ocp))
    with _external_python_lock:
        if isinstance(_external_python_cache, dict) and cache_key in _external_python_cache:
            return _external_python_cache[cache_key]

    if override_raw:
        ov_cand = override_raw if os.path.isfile(override_raw) else shutil.which(override_raw)
        if ov_cand and os.path.isfile(ov_cand) and os.access(ov_cand, os.X_OK) and not _is_disallowed_override_python(ov_cand):
            with _external_python_lock:
                if not isinstance(_external_python_cache, dict):
                    _external_python_cache = {}
                _external_python_cache[cache_key] = ov_cand
            return ov_cand

    raw_candidates: list[str] = []
    for env_key in ("VIRTUAL_ENV", "CONDA_PREFIX"):
        env_dir = os.environ.get(env_key)
        if env_dir:
            if sys.platform == "win32":
                raw_candidates.append(os.path.join(env_dir, "Scripts", "python.exe"))
                raw_candidates.append(os.path.join(env_dir, "python.exe"))
            else:
                raw_candidates.append(os.path.join(env_dir, "bin", "python3"))
                raw_candidates.append(os.path.join(env_dir, "bin", "python"))
    if not (_in_kicad or _is_in_kicad_process()) and sys.executable:
        raw_candidates.append(sys.executable)

    if sys.platform == "win32":
        for name in ("python3.exe", "python.exe", "py.exe"):
            found = shutil.which(name)
            if found:
                raw_candidates.append(found)
        for base in (
            os.environ.get("LOCALAPPDATA", ""),
            os.environ.get("ProgramFiles", "C:/Program Files"),
        ):
            if base:
                for ver in ("Python313", "Python312", "Python311", "Python310"):
                    raw_candidates.append(os.path.join(base, "Programs", "Python", ver, "python.exe"))
                    raw_candidates.append(os.path.join(base, ver, "python.exe"))
    else:
        for path in (
            shutil.which("python3"),
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
            shutil.which("python"),
        ):
            if path:
                raw_candidates.append(path)

    valid_candidates: list[str] = []
    seen_ident: set[str] = set()
    for cand in raw_candidates:
        if not cand or not os.path.isfile(cand) or not os.access(cand, os.X_OK):
            continue
        if _is_kicad_embedded_python(cand):
            continue
        cand_abs = os.path.normpath(os.path.abspath(cand))
        ident = os.path.normcase(cand_abs if _is_venv_python(cand_abs) else os.path.realpath(cand_abs))
        if ident not in seen_ident:
            seen_ident.add(ident)
            valid_candidates.append(cand)

    chosen: Optional[str] = None
    for cand in valid_candidates:
        if _python_has_cad_backend(cand, require_ocp=bool(require_ocp)):
            chosen = cand
            break
    if chosen is None and valid_candidates:
        chosen = valid_candidates[0]

    with _external_python_lock:
        if not isinstance(_external_python_cache, dict):
            _external_python_cache = {}
        _external_python_cache[cache_key] = chosen
    return chosen


def _load_kicad_common_vars(force_refresh: bool = False) -> dict[str, str]:
    """Read custom KiCad path variables from `kicad_common.json` (`environment.vars`), preferring active/stable configs."""
    global _kicad_user_vars_cache

    config_roots: list[str] = []
    kch = (os.environ.get("KICAD_CONFIG_HOME") or "").strip()
    if kch:
        config_roots.append(os.path.expanduser(kch))

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            config_roots.append(os.path.join(appdata, "kicad"))
    elif sys.platform == "darwin":
        config_roots.append(os.path.expanduser("~/Library/Preferences/kicad"))
    else:
        xdg_cfg = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        config_roots.append(os.path.join(xdg_cfg, "kicad"))

    rel_candidates = (
        ("kicad_common.json", False, 0),
        *(
            (os.path.join(v, "kicad_common.json"), v.endswith(".99"), rank)
            for rank, v in enumerate(("7.0", "8.0", "9.0", "9.99", "10.99", "10.0", "11.99", "11.0"), start=1)
        ),
    )

    cfg_entries: list[tuple[str, int, int, int]] = []
    seen_cfgs: set[str] = set()
    for root in config_roots:
        for rel, is_nightly, ver_rank in rel_candidates:
            cfg_file = os.path.abspath(os.path.join(root, rel))
            if cfg_file in seen_cfgs:
                continue
            try:
                st = os.stat(cfg_file)
                seen_cfgs.add(cfg_file)
                cfg_entries.append((cfg_file, st.st_mtime_ns, 0 if is_nightly else 1, ver_rank))
            except OSError:
                continue

    # Merge oldest/nightly first so newer-mtime and stable releases (e.g. 10.0 over stale 10.99) win
    ordered_entries = sorted(cfg_entries, key=lambda item: (item[1], item[2], item[3]))
    sig = tuple((item[0], item[1]) for item in ordered_entries)
    with _kicad_vars_lock:
        if not force_refresh and _kicad_user_vars_cache is not None and _kicad_user_vars_cache[0] == sig:
            return dict(_kicad_user_vars_cache[1])

        result: dict[str, str] = {}
        for cfg_file, _, _, _ in ordered_entries:
            try:
                with open(cfg_file, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                env_vars = (data.get("environment") or {}).get("vars") or {}
                if isinstance(env_vars, dict):
                    for k, v in env_vars.items():
                        if isinstance(k, str) and isinstance(v, str) and v:
                            result[k] = os.path.expanduser(v)
            except Exception:
                pass

        _kicad_user_vars_cache = (sig, result)
        return dict(result)


_load_kicad_user_env_vars = _load_kicad_common_vars


def _find_kicad_pro_path(pcb_dir: Optional[str] = None, pcb_filepath: Optional[str] = None) -> Optional[str]:
    """Locate `<pcb_stem>.kicad_pro` when `pcb_filepath` is known, or a unique `*.kicad_pro` in `pcb_dir`."""
    if pcb_filepath:
        stem_pro = os.path.splitext(os.path.abspath(pcb_filepath))[0] + ".kicad_pro"
        if os.path.isfile(stem_pro):
            return stem_pro
    if pcb_dir and os.path.isdir(pcb_dir):
        try:
            pros = [
                os.path.abspath(os.path.join(pcb_dir, fn))
                for fn in os.listdir(pcb_dir)
                if fn.lower().endswith(".kicad_pro") and os.path.isfile(os.path.join(pcb_dir, fn))
            ]
            if len(pros) == 1:
                return pros[0]
        except OSError:
            pass
    return None


def _load_kicad_pro_vars(pcb_dir: Optional[str] = None, pcb_filepath: Optional[str] = None) -> dict[str, str]:
    """Load project-local `text_variables` (and `environment.vars`) from `.kicad_pro`, cached by `(path, mtime_ns)`."""
    pro_path = _find_kicad_pro_path(pcb_dir=pcb_dir, pcb_filepath=pcb_filepath)
    if not pro_path:
        return {}
    try:
        mtime_ns = os.stat(pro_path).st_mtime_ns
    except OSError:
        return {}

    with _kicad_vars_lock:
        cached = _kicad_pro_vars_cache.get(pro_path)
        if cached is not None and cached[0] == mtime_ns:
            return dict(cached[1])

        parsed_vars: dict[str, str] = {}
        try:
            with open(pro_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                env_vars = (data.get("environment") or {}).get("vars")
                if isinstance(env_vars, dict):
                    for k, v in env_vars.items():
                        if isinstance(k, str) and isinstance(v, str) and v:
                            parsed_vars[k] = os.path.expanduser(v)
                txt_vars = data.get("text_variables")
                if isinstance(txt_vars, dict):
                    for k, v in txt_vars.items():
                        if isinstance(k, str) and v is not None and not isinstance(v, bool):
                            sv = str(v)
                            if sv:
                                parsed_vars[k] = os.path.expanduser(sv)
        except Exception:
            pass

        if len(_kicad_pro_vars_cache) >= 64:
            _kicad_pro_vars_cache.clear()
        _kicad_pro_vars_cache[pro_path] = (mtime_ns, parsed_vars)
        return dict(parsed_vars)


def _step_cache_path(step_path: str, tol_linear: float, tol_angular: float) -> Optional[str]:
    """Compute deterministic cache .npz path keyed by abs path, size, mtime, and tessellation tol."""
    try:
        abs_path = os.path.abspath(step_path)
        st = os.stat(abs_path)
        key = f"v2|{abs_path}|{st.st_size}|{st.st_mtime_ns}|{tol_linear:.3f}|{tol_angular:.3f}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return os.path.join(MODEL_CACHE_DIR, f"{digest}.npz")
    except OSError:
        return None


def _load_cached_npz(cache_path: str, source_path: str, loader_name: str = "step_worker") -> Optional[LoadedModel]:
    """Load a tessellated model from disk .npz cache."""
    if not _numpy_available or not cache_path or not os.path.isfile(cache_path):
        return None
    try:
        with np.load(cache_path, allow_pickle=False) as data:
            verts = np.ascontiguousarray(data["vertices"], dtype=np.float32)
            faces = np.ascontiguousarray(data["faces"], dtype=np.int32)
            colors = (
                np.ascontiguousarray(data["colors"], dtype=np.uint8)
                if "colors" in data
                else np.full((len(faces), 3), 180, dtype=np.uint8)
            )
        if len(verts) == 0 or len(faces) == 0:
            return None
        vmin = verts.min(axis=0)
        vmax = verts.max(axis=0)
        return LoadedModel(
            source_path=source_path,
            loader_used=loader_name,
            min_point=(float(vmin[0]), float(vmin[1]), float(vmin[2])),
            max_point=(float(vmax[0]), float(vmax[1]), float(vmax[2])),
            vertices_np=verts,
            faces_np=faces,
            colors_np=colors,
        )
    except Exception as e:
        print(f"Failed to read model cache {cache_path}: {e}")
        return None


def _terminate_worker_process(proc: subprocess.Popen) -> None:
    """Cleanly terminate or kill a `step_worker.py` subprocess and its process group."""
    if proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                proc.terminate()
        else:
            proc.terminate()
        proc.wait(timeout=0.5)
    except Exception:
        try:
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass


def preload_step_models(
    step_paths: list[str],
    tol_linear: float = 0.25,
    tol_angular: float = 0.6,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> dict[str, LoadedModel]:
    """Batch-load multiple STEP/STP files safely via `step_worker.py` with memory + disk caching."""
    loaded: dict[str, LoadedModel] = {}
    if not step_paths or not _numpy_available:
        return loaded
    if cancel_check is not None and cancel_check():
        return loaded

    jobs = []
    pending_paths = []
    seen = set()

    for raw_path in step_paths:
        if cancel_check is not None and cancel_check():
            return loaded
        if not raw_path:
            continue
        abs_path = os.path.abspath(raw_path)
        if abs_path in seen or not os.path.isfile(abs_path):
            continue
        seen.add(abs_path)

        ext = os.path.splitext(abs_path)[1].lower()
        if ext not in (".step", ".stp"):
            continue

        cache_path = _step_cache_path(abs_path, tol_linear, tol_angular)
        mem_key = (abs_path, cache_path)
        cached_mem = _cache_get(mem_key)
        if cached_mem is not None:
            loaded[abs_path] = cached_mem
            continue

        if cache_path and os.path.isfile(cache_path):
            model = _load_cached_npz(cache_path, abs_path, "step_cache")
            if model is not None:
                _cache_put(mem_key, model)
                loaded[abs_path] = model
                continue

        if cache_path:
            jobs.append({
                "step_path": abs_path,
                "cache_path": cache_path,
                "tol_linear": tol_linear,
                "tol_angular": tol_angular,
            })
            pending_paths.append((abs_path, cache_path))

    if jobs:
        if cancel_check is not None and cancel_check():
            return loaded
        py_exe = _find_external_python()
        worker_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "step_worker.py")
        if py_exe and os.path.isfile(worker_script):
            os.makedirs(MODEL_CACHE_DIR, exist_ok=True)
            fd, manifest_path = tempfile.mkstemp(prefix="viewer2_step_", suffix=".json")
            os.close(fd)
            cancelled = False
            proc = None
            try:
                with open(manifest_path, "w", encoding="utf-8") as f:
                    json.dump({"jobs": jobs}, f)
                popen_kwargs = {
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "env": get_sanitized_subprocess_env(),
                    "start_new_session": (os.name != "nt"),
                }
                if sys.platform == "win32":
                    popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.Popen([py_exe, "-B", worker_script, manifest_path], **popen_kwargs)
                t_start = time.monotonic()
                stdout_str = ""
                stderr_str = ""
                timed_out = False
                while True:
                    if cancel_check is not None and cancel_check():
                        cancelled = True
                        _terminate_worker_process(proc)
                        break
                    if time.monotonic() - t_start >= 180.0:
                        timed_out = True
                        _terminate_worker_process(proc)
                        break
                    try:
                        out_s, err_s = proc.communicate(timeout=0.05)
                        stdout_str = out_s or ""
                        stderr_str = err_s or ""
                        break
                    except subprocess.TimeoutExpired:
                        continue

                if timed_out:
                    print("step_worker timed out after 180s")
                elif not cancelled:
                    if stdout_str:
                        try:
                            payload = json.loads(stdout_str.strip().splitlines()[-1])
                            for item in payload.get("results", []):
                                if not item.get("ok"):
                                    print(f"step_worker error for {item.get('step_path')}: {item.get('error')}")
                        except Exception:
                            pass
                    if proc.returncode != 0:
                        print(f"step_worker failed (rc={proc.returncode}): {stderr_str[:400]}")
            except BaseException as e:
                if proc is not None and proc.poll() is None:
                    _terminate_worker_process(proc)
                if not isinstance(e, Exception):
                    raise
                print(f"step_worker execution error: {e}")
            finally:
                try:
                    os.unlink(manifest_path)
                except OSError:
                    pass

            if cancelled:
                return loaded

            for abs_path, cache_path in pending_paths:
                if cancel_check is not None and cancel_check():
                    return loaded
                model = _load_cached_npz(cache_path, abs_path, "step_worker")
                if model is not None:
                    _cache_put((abs_path, cache_path), model)
                    loaded[abs_path] = model

    return loaded


_zstd_available = False
try:
    import zstandard as zstd
    _zstd_available = True
except ImportError:
    try:
        import zstd
        _zstd_available = True
    except ImportError:
        pass

_embedded_model_cache: dict[tuple[int, str], str] = {}
_embedded_cache_lock = threading.Lock()


def extract_embedded_model(embed_url: str, pcb, pcb_dir: str = None) -> Optional[str]:
    """
    Extract an embedded 3D model (`kicad-embed://filename`) from top-level or
    footprint-scoped `(embedded_files ...)` into content-addressed cache under `MODEL_CACHE_DIR`.
    """
    if not pcb or not embed_url or not embed_url.startswith("kicad-embed://"):
        return None

    model_name = embed_url[len("kicad-embed://"):]
    if not model_name:
        return None

    cache_key = (id(getattr(pcb, "root", pcb)), model_name)
    with _embedded_cache_lock:
        cached_path = _embedded_model_cache.get(cache_key)
    if cached_path and os.path.isfile(cached_path):
        return cached_path

    def _iter_embedded_containers(root_expr):
        for child in getattr(root_expr, "children", []):
            cname = getattr(child, "name", None)
            if cname == "embedded_files":
                yield child
            elif cname == "footprint":
                for sub in getattr(child, "children", []):
                    if getattr(sub, "name", None) == "embedded_files":
                        yield sub

    try:
        for container in _iter_embedded_containers(pcb.root):
            for file_entry in getattr(container, "children", []):
                if getattr(file_entry, "name", None) != "file":
                    continue

                file_name = None
                raw_data_chunks: list[str] = []
                for item in getattr(file_entry, "children", []):
                    iname = getattr(item, "name", None)
                    if iname == "name" and item.children:
                        file_name = str(item.children[0])
                    elif iname == "data" and item.children:
                        raw_data_chunks.extend(str(c) for c in item.children)

                if file_name != model_name or not raw_data_chunks:
                    continue

                joined = "".join(raw_data_chunks).strip()
                if not joined:
                    continue

                try:
                    is_compressed = joined.startswith("|") or joined.endswith("|")
                    b64_payload = re.sub(r"[\s|]+", "", joined)
                    raw_data = base64.b64decode(b64_payload)
                    if is_compressed:
                        if not _zstd_available:
                            print(
                                f"Cannot extract embedded model {model_name}: "
                                "zstd compression requires `pip install zstandard`"
                            )
                            return None
                        if hasattr(zstd, "decompress"):
                            model_bytes = zstd.decompress(raw_data)
                        else:
                            dctx = zstd.ZstdDecompressor()
                            model_bytes = dctx.decompress(raw_data)
                    else:
                        model_bytes = raw_data
                except Exception as e:
                    print(f"Failed to decode embedded model {model_name}: {e}")
                    continue

                raw_ext = os.path.splitext(os.path.basename(model_name))[1].lower()
                safe_ext = raw_ext if re.fullmatch(r"\.[a-z0-9]{1,8}", raw_ext) else ".bin"
                digest = hashlib.sha256(model_bytes).hexdigest()[:24]
                embed_dir = os.path.join(MODEL_CACHE_DIR, "embedded")
                os.makedirs(embed_dir, exist_ok=True)
                output_path = os.path.join(embed_dir, f"{digest}{safe_ext}")
                if not os.path.isfile(output_path):
                    fd, tmp_path = tempfile.mkstemp(prefix=".emb_", suffix=safe_ext, dir=embed_dir)
                    try:
                        with os.fdopen(fd, "wb") as f:
                            f.write(model_bytes)
                        os.replace(tmp_path, output_path)
                    except Exception:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                        raise
                with _embedded_cache_lock:
                    if len(_embedded_model_cache) >= 256:
                        _embedded_model_cache.clear()
                    _embedded_model_cache[cache_key] = output_path
                return output_path
    except Exception as e:
        print(f"Failed to extract embedded model {model_name}: {e}")

    return None


def _discover_kicad_cli_3dmodel_dirs() -> list[str]:
    """Discover KiCad 3D model installation directories relative to `kicad-cli` on PATH."""
    cli = shutil.which("kicad-cli")
    if not cli:
        return []
    dirs: list[str] = []
    for p in (os.path.abspath(cli), os.path.realpath(cli)):
        prefix = os.path.dirname(os.path.dirname(p))
        for sub in (
            os.path.join(prefix, "share", "kicad", "3dmodels"),
            os.path.join(prefix, "SharedSupport", "3dmodels"),
        ):
            norm = os.path.normpath(sub)
            if norm not in dirs:
                dirs.append(norm)
    return dirs


def _win_kicad_3dmodel_dirs(ver: str) -> list[str]:
    out = [f"C:/Program Files/KiCad/{ver}/share/kicad/3dmodels"]
    for env_k in ("ProgramFiles", "ProgramW6432"):
        pf = os.environ.get(env_k)
        if pf:
            cand = os.path.join(pf, "KiCad", ver, "share", "kicad", "3dmodels")
            if cand not in out:
                out.append(cand)
    la = os.environ.get("LOCALAPPDATA")
    if la:
        cand = os.path.join(la, "Programs", "KiCad", ver, "share", "kicad", "3dmodels")
        if cand not in out:
            out.append(cand)
    return out


KICAD_ENV_VARS = {
    "KICAD10_3DMODEL_DIR": [
        *_discover_kicad_cli_3dmodel_dirs(),
        "/usr/share/kicad/3dmodels",
        "/usr/local/share/kicad/3dmodels",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels",
        os.path.expanduser("~/.local/share/kicad/10.0/3dmodels"),
        *_win_kicad_3dmodel_dirs("10.0"),
    ],
    "KICAD9_3DMODEL_DIR": [
        *_discover_kicad_cli_3dmodel_dirs(),
        "/usr/share/kicad/3dmodels",
        "/usr/local/share/kicad/3dmodels",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels",
        os.path.expanduser("~/.local/share/kicad/9.0/3dmodels"),
        *_win_kicad_3dmodel_dirs("9.0"),
    ],
    "KICAD8_3DMODEL_DIR": [
        *_discover_kicad_cli_3dmodel_dirs(),
        "/usr/share/kicad/3dmodels",
        "/usr/local/share/kicad/3dmodels",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels",
        os.path.expanduser("~/.local/share/kicad/8.0/3dmodels"),
        *_win_kicad_3dmodel_dirs("8.0"),
    ],
    "KICAD7_3DMODEL_DIR": [
        "/usr/share/kicad/3dmodels",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels",
        os.path.expanduser("~/.local/share/kicad/7.0/3dmodels"),
        *_win_kicad_3dmodel_dirs("7.0"),
    ],
    "KICAD6_3DMODEL_DIR": [
        "/usr/share/kicad/3dmodels",
        os.path.expanduser("~/.local/share/kicad/6.0/3dmodels"),
        *_win_kicad_3dmodel_dirs("6.0"),
    ],
    "KICAD_3DMODEL_DIR": [
        *_discover_kicad_cli_3dmodel_dirs(),
        "/usr/share/kicad/3dmodels",
        "/usr/local/share/kicad/3dmodels",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels",
        os.path.expanduser("~/.local/share/kicad/10.0/3dmodels"),
        os.path.expanduser("~/.local/share/kicad/9.0/3dmodels"),
        os.path.expanduser("~/.local/share/kicad/8.0/3dmodels"),
        *_win_kicad_3dmodel_dirs("10.0"),
        *_win_kicad_3dmodel_dirs("9.0"),
        *_win_kicad_3dmodel_dirs("8.0"),
    ],
    "KICAD10_3RD_PARTY": [
        os.path.expanduser("~/.local/share/kicad/10.0/3rdparty"),
    ],
    "KICAD9_3RD_PARTY": [
        os.path.expanduser("~/.local/share/kicad/9.0/3rdparty"),
    ],
    "KICAD_USER_3DMODEL_DIR": [
        os.path.expanduser("~/.local/share/kicad/10.0/3dmodels"),
        os.path.expanduser("~/.local/share/kicad/9.0/3dmodels"),
    ],
    "KISYS3DMOD": [
        *_discover_kicad_cli_3dmodel_dirs(),
        "/usr/share/kicad/3dmodels",
        "/usr/local/share/kicad/3dmodels",
        "/Applications/KiCad/KiCad.app/Contents/SharedSupport/3dmodels",
        os.path.expanduser("~/.local/share/kicad/3dmodels"),
        *_win_kicad_3dmodel_dirs("10.0"),
        *_win_kicad_3dmodel_dirs("9.0"),
        *_win_kicad_3dmodel_dirs("8.0"),
    ],
}

_LEGACY_3DMODEL_VARS = {
    "KICAD6_3DMODEL_DIR",
    "KICAD7_3DMODEL_DIR",
    "KICAD8_3DMODEL_DIR",
    "KICAD9_3DMODEL_DIR",
    "KICAD_3DMODEL_DIR",
    "KISYS3DMOD",
}


def resolve_model_path(candidate: str) -> Optional[str]:
    """Return `candidate` if it exists on disk, else check sibling `.wrl`/`.vrml`/`.step`/`.stp` files."""
    if not candidate:
        return None
    if os.path.isfile(candidate):
        return candidate
    stem, ext = os.path.splitext(candidate)
    ext_low = ext.lower()
    if ext_low in (".wrl", ".vrml"):
        sibs = (".wrl", ".WRL", ".vrml", ".VRML", ".step", ".stp", ".STEP", ".STP")
    elif ext_low in (".step", ".stp"):
        sibs = (".step", ".STEP", ".stp", ".STP", ".wrl", ".WRL", ".vrml", ".VRML")
    else:
        sibs = ()
    for s_ext in sibs:
        sib = stem + s_ext
        if os.path.isfile(sib):
            return sib
    return None


def expand_kicad_vars(
    path: str,
    pcb_dir: str = None,
    pcb=None,
    allow_missing: bool = False,
    pcb_filepath: str = None,
    extra_vars: dict[str, str] = None,
) -> Optional[str]:
    """
    Expand KiCad `${VAR}` and `kicad-embed://` paths into an existing 3D model path,
    automatically locating sibling `.step` <-> `.wrl` files when the exact extension is absent.
    """
    if not path or not isinstance(path, str):
        return None
    raw_path = path.strip()
    if not raw_path:
        return None

    eff_pcb_filepath = pcb_filepath or getattr(pcb, "filepath", None)
    eff_pcb_dir = (
        pcb_dir
        or (os.path.dirname(os.path.abspath(eff_pcb_filepath)) if eff_pcb_filepath else None)
        or (extra_vars or {}).get("KIPRJMOD")
        or os.environ.get("KIPRJMOD")
    )

    if raw_path.startswith("kicad-embed://"):
        return extract_embedded_model(raw_path, pcb, eff_pcb_dir)

    if os.name != "nt":
        raw_path = raw_path.replace("\\", "/")

    if raw_path.startswith("../") or raw_path.startswith("./"):
        if eff_pcb_dir:
            resolved = os.path.normpath(os.path.join(eff_pcb_dir, raw_path))
            found = resolve_model_path(resolved)
            if found:
                return found
            if allow_missing:
                return resolved
        return None

    pattern = re.compile(r"\$\{([^}]+)\}")
    if not pattern.search(raw_path):
        cand = os.path.expanduser(raw_path)
        if os.path.isabs(cand):
            norm_c = os.path.normpath(cand)
            found = resolve_model_path(norm_c)
            if found:
                return found
            return norm_c if allow_missing else None
        if eff_pcb_dir:
            rel_candidate = os.path.normpath(os.path.join(eff_pcb_dir, cand))
            found = resolve_model_path(rel_candidate)
            if found:
                return found
            if allow_missing:
                return rel_candidate
        return None

    common_vars = _load_kicad_common_vars()
    pro_vars = _load_kicad_pro_vars(pcb_dir=eff_pcb_dir, pcb_filepath=eff_pcb_filepath)

    def _lookup_var(var_name: str) -> Optional[str]:
        if extra_vars and var_name in extra_vars and extra_vars[var_name]:
            return os.path.expanduser(str(extra_vars[var_name]))
        if var_name == "KIPRJMOD" and eff_pcb_dir:
            return eff_pcb_dir
        val = os.environ.get(var_name)
        if val:
            return os.path.expanduser(val)
        if var_name in pro_vars:
            return pro_vars[var_name]
        if var_name in common_vars:
            return common_vars[var_name]
        return None

    expanded = raw_path
    for _ in range(8):
        ms = list(pattern.finditer(expanded))
        if not ms:
            break
        changed = False
        for m in ms:
            val = _lookup_var(m.group(1))
            if val:
                if os.name != "nt":
                    val = val.replace("\\", "/")
                expanded = expanded.replace(m.group(0), val)
                changed = True
        if not changed:
            break

    fallback_expanded = None
    if not pattern.search(expanded):
        exp_user = os.path.expanduser(expanded)
        if not os.path.isabs(exp_user) and eff_pcb_dir:
            normalized = os.path.normpath(os.path.join(eff_pcb_dir, exp_user))
        else:
            normalized = os.path.normpath(exp_user)
        found = resolve_model_path(normalized)
        if found:
            return found
        fallback_expanded = normalized

    def _env_var_fallback_dirs(var_name: str) -> list[str]:
        cands: list[str] = []
        seen_c: set[str] = set()

        def _push(p: Optional[str]):
            if not p:
                return
            ep = os.path.expanduser(p)
            if os.name != "nt":
                ep = ep.replace("\\", "/")
            if ep not in seen_c:
                seen_c.add(ep)
                cands.append(ep)

        if var_name in ("KICAD10_3DMODEL_DIR", "KICAD9_3DMODEL_DIR", "KICAD8_3DMODEL_DIR", "KICAD_3DMODEL_DIR", "KISYS3DMOD"):
            for cli_d in _discover_kicad_cli_3dmodel_dirs():
                _push(cli_d)
        for p in KICAD_ENV_VARS.get(var_name, ()):
            _push(p)
        if var_name in _LEGACY_3DMODEL_VARS:
            _push(_lookup_var("KICAD10_3DMODEL_DIR"))
            for cli_d in _discover_kicad_cli_3dmodel_dirs():
                _push(cli_d)
            for p in KICAD_ENV_VARS.get("KICAD10_3DMODEL_DIR", ()):
                _push(p)
        return cands

    rem_matches = list(pattern.finditer(expanded))
    for m in rem_matches:
        var_name, var_token = m.group(1), m.group(0)
        if var_name in KICAD_ENV_VARS or var_name in _LEGACY_3DMODEL_VARS:
            for base_path in _env_var_fallback_dirs(var_name):
                candidate = expanded.replace(var_token, base_path)
                for _ in range(4):
                    sub_ms = list(pattern.finditer(candidate))
                    if not sub_ms:
                        break
                    sub_changed = False
                    for m2 in sub_ms:
                        v2 = _lookup_var(m2.group(1))
                        if v2:
                            if os.name != "nt":
                                v2 = v2.replace("\\", "/")
                            candidate = candidate.replace(m2.group(0), v2)
                            sub_changed = True
                    if not sub_changed:
                        break
                if not pattern.search(candidate):
                    resolved = os.path.normpath(os.path.expanduser(candidate))
                    found = resolve_model_path(resolved)
                    if found:
                        return found
                    if fallback_expanded is None:
                        fallback_expanded = resolved

    if allow_missing and fallback_expanded is not None:
        return fallback_expanded
    return None


def load_model_trimesh(path: str, tol_linear: float = 0.25, tol_angular: float = 0.6) -> Optional[LoadedModel]:
    """Load a 3D model using trimesh (strictly blocks in-process STEP loading inside KiCad)."""
    if not _trimesh_available or not _numpy_available:
        return None

    try:
        ext = os.path.splitext(path)[1].lower()
        is_step = ext in (".step", ".stp")
        if is_step and (_in_kicad or _is_in_kicad_process()):
            return None
        if is_step:
            scene = trimesh.load(path, tol_linear=float(tol_linear), tol_angular=float(tol_angular), merge_primitives=False)
        else:
            scene = trimesh.load(path, process=False)

        unit_scale = 1000.0 if is_step else (2.54 if ext in (".wrl", ".vrml") else 1.0)

        all_verts = []
        all_faces = []
        all_colors = []
        v_offset = 0

        def _arr_to_u8(arr):
            if arr is None or len(arr) < 3:
                return None
            a = np.asarray(arr)
            is_int = np.issubdtype(a.dtype, np.integer)
            r, g, b = float(a[0]), float(a[1]), float(a[2])
            check = a[:4] if len(a) >= 4 else a[:3]
            if (not is_int) and float(np.max(check)) <= 1.0 and float(np.min(check)) >= 0.0:
                r, g, b = r * 255.0, g * 255.0, b * 255.0
            return (
                max(0, min(255, int(round(r)))),
                max(0, min(255, int(round(g)))),
                max(0, min(255, int(round(b)))),
            )

        def _extract_rgb(visual):
            try:
                mat = getattr(visual, "material", None)
                if mat is not None:
                    rgb = _arr_to_u8(getattr(mat, "baseColorFactor", None))
                    if rgb is not None:
                        return rgb
                    rgb = _arr_to_u8(getattr(mat, "diffuse", None))
                    if rgb is not None:
                        return rgb
                rgb = _arr_to_u8(getattr(visual, "main_color", None))
                if rgb is not None:
                    return rgb
            except Exception:
                pass
            return (180, 180, 180)

        if isinstance(scene, trimesh.Scene):
            if len(scene.geometry) == 0:
                return None
            for node_name in scene.graph.nodes_geometry:
                matrix, geom_name = scene.graph[node_name]
                geom = scene.geometry.get(geom_name)
                if geom is None or len(geom.vertices) == 0 or len(geom.faces) == 0:
                    continue
                verts = np.asarray(geom.vertices, dtype=np.float64)
                faces = np.asarray(geom.faces, dtype=np.int32)
                if matrix is not None:
                    mat = np.asarray(matrix, dtype=np.float64)
                    verts = verts @ mat[:3, :3].T + mat[:3, 3]
                    if float(np.linalg.det(mat[:3, :3])) < 0.0:
                        faces = faces[:, [0, 2, 1]]
                verts = (verts * unit_scale).astype(np.float32)
                rgb = _extract_rgb(geom.visual)
                colors = np.empty((len(faces), 3), dtype=np.uint8)
                colors[:, 0], colors[:, 1], colors[:, 2] = rgb
                all_verts.append(verts)
                all_faces.append(faces + v_offset)
                all_colors.append(colors)
                v_offset += len(verts)
        else:
            if len(scene.vertices) == 0 or len(scene.faces) == 0:
                return None
            verts = (np.asarray(scene.vertices, dtype=np.float64) * unit_scale).astype(np.float32)
            faces = np.asarray(scene.faces, dtype=np.int32)
            rgb = _extract_rgb(scene.visual)
            colors = np.empty((len(faces), 3), dtype=np.uint8)
            colors[:, 0], colors[:, 1], colors[:, 2] = rgb
            all_verts.append(verts)
            all_faces.append(faces)
            all_colors.append(colors)

        if not all_verts:
            return None

        verts_arr = np.concatenate(all_verts, axis=0)
        faces_arr = np.concatenate(all_faces, axis=0)
        colors_arr = np.concatenate(all_colors, axis=0)
        vmin = verts_arr.min(axis=0)
        vmax = verts_arr.max(axis=0)

        return LoadedModel(
            source_path=path,
            loader_used="trimesh",
            min_point=(float(vmin[0]), float(vmin[1]), float(vmin[2])),
            max_point=(float(vmax[0]), float(vmax[1]), float(vmax[2])),
            vertices_np=verts_arr,
            faces_np=faces_arr,
            colors_np=colors_arr,
        )

    except Exception as e:
        print(f"trimesh loader failed for {path}: {e}")
        return None


_WRL_TOK_RE = re.compile(
    r'"(?:[^"\\]|\\.)*"|[\{\}\[\]]|[^\s,\{\}\[\]]+'
)


def _strip_wrl_comments(text: str) -> str:
    """Strip VRML `# ...` line comments while preserving quoted strings."""
    out_lines = []
    for line in text.splitlines():
        in_quote = False
        esc = False
        cut = len(line)
        for i, ch in enumerate(line):
            if esc:
                esc = False
                continue
            if ch == "\\" and in_quote:
                esc = True
                continue
            if ch == '"':
                in_quote = not in_quote
            elif ch == "#" and not in_quote:
                cut = i
                break
        out_lines.append(line[:cut])
    return "\n".join(out_lines)


def _wrl_mat4_transform(translation, rotation, scale, center):
    """Build 4x4 VRML Transform matrix: T(translation) * T(center) * R(rotation) * S(scale) * T(-center)."""
    tx, ty, tz = translation
    cx, cy, cz = center
    sx, sy, sz = scale
    ax, ay, az, ang = rotation

    T_tr = np.eye(4, dtype=np.float64)
    T_tr[:3, 3] = [tx, ty, tz]
    T_c = np.eye(4, dtype=np.float64)
    T_c[:3, 3] = [cx, cy, cz]
    T_nc = np.eye(4, dtype=np.float64)
    T_nc[:3, 3] = [-cx, -cy, -cz]
    S = np.diag([sx, sy, sz, 1.0])

    R = np.eye(4, dtype=np.float64)
    alen = math.sqrt(ax * ax + ay * ay + az * az)
    if alen > 1e-12 and abs(ang) > 1e-12:
        ux, uy, uz = ax / alen, ay / alen, az / alen
        c, s = math.cos(ang), math.sin(ang)
        t = 1.0 - c
        R[:3, :3] = [
            [t * ux * ux + c, t * ux * uy - s * uz, t * ux * uz + s * uy],
            [t * ux * uy + s * uz, t * uy * uy + c, t * uy * uz - s * ux],
            [t * ux * uz - s * uy, t * uy * uz + s * ux, t * uz * uz + c],
        ]
    return T_tr @ T_c @ R @ S @ T_nc


def parse_wrl_native(path: str) -> Optional[LoadedModel]:
    """Parse VRML 1.0 & VRML 2.0 (.wrl) files natively without external dependencies."""
    if not _numpy_available:
        return None
    WRL_SCALE = 2.54

    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            raw_content = f.read()

        content = _strip_wrl_comments(raw_content)
        tokens = _WRL_TOK_RE.findall(content)
        if not tokens:
            return None

        n_tok = len(tokens)
        pos = 0
        defs: dict[str, dict] = {}

        def _parse_list() -> list:
            nonlocal pos
            items = []
            if pos >= n_tok:
                return items
            if tokens[pos] == "[":
                pos += 1
                while pos < n_tok and tokens[pos] != "]":
                    t = tokens[pos]
                    if t == "{":
                        items.append(_parse_block("Anon"))
                    elif pos + 1 < n_tok and tokens[pos + 1] == "{":
                        items.append(_parse_node())
                    elif t in ("DEF", "USE"):
                        items.append(_parse_node())
                    else:
                        items.append(t)
                        pos += 1
                if pos < n_tok and tokens[pos] == "]":
                    pos += 1
            else:
                if pos + 1 < n_tok and tokens[pos + 1] == "{":
                    items.append(_parse_node())
                elif tokens[pos] in ("DEF", "USE"):
                    items.append(_parse_node())
                else:
                    items.append(tokens[pos])
                    pos += 1
            return items

        def _parse_block(node_type: str) -> dict:
            nonlocal pos
            node: dict = {"_type": node_type, "_children": []}
            if pos < n_tok and tokens[pos] == "{":
                pos += 1
            while pos < n_tok and tokens[pos] != "}":
                t = tokens[pos]
                if t in ("DEF", "USE"):
                    node["_children"].append(_parse_node())
                elif pos + 1 < n_tok and tokens[pos + 1] == "{":
                    node["_children"].append(_parse_node())
                else:
                    field_name = t
                    pos += 1
                    if pos >= n_tok or tokens[pos] == "}":
                        break
                    nxt = tokens[pos]
                    if nxt == "[":
                        node[field_name] = _parse_list()
                    elif nxt in ("DEF", "USE") or (pos + 1 < n_tok and tokens[pos + 1] == "{"):
                        node[field_name] = _parse_node()
                    else:
                        vals = []
                        while pos < n_tok and tokens[pos] not in ("}", "[", "{"):
                            tok_cur = tokens[pos]
                            if tok_cur in ("DEF", "USE"):
                                break
                            if pos + 1 < n_tok and tokens[pos + 1] in ("{", "["):
                                break
                            if tok_cur.startswith('"') or tok_cur in ("TRUE", "FALSE"):
                                vals.append(tok_cur)
                                pos += 1
                                break
                            try:
                                float(tok_cur)
                                vals.append(tok_cur)
                                pos += 1
                            except ValueError:
                                if not vals:
                                    vals.append(tok_cur)
                                    pos += 1
                                break
                        node[field_name] = vals
            if pos < n_tok and tokens[pos] == "}":
                pos += 1
            return node

        def _parse_node() -> Optional[dict]:
            nonlocal pos
            if pos >= n_tok:
                return None
            t = tokens[pos]
            if t == "USE":
                pos += 1
                if pos < n_tok:
                    name = tokens[pos]
                    pos += 1
                    return defs.get(name)
                return None
            def_name = None
            if t == "DEF":
                pos += 1
                if pos < n_tok:
                    def_name = tokens[pos]
                    pos += 1
            if pos >= n_tok:
                return None
            node_type = tokens[pos]
            pos += 1
            if pos < n_tok and tokens[pos] == "{":
                node = _parse_block(node_type)
            else:
                node = {"_type": node_type, "_children": []}
            if def_name is not None:
                defs[def_name] = node
            return node

        top_nodes = []
        while pos < n_tok:
            if tokens[pos] in ("DEF", "USE") or (pos + 1 < n_tok and tokens[pos + 1] == "{"):
                nd = _parse_node()
                if nd is not None:
                    top_nodes.append(nd)
            else:
                pos += 1

        def _floats(vals, default):
            if not isinstance(vals, list):
                return default
            out = []
            for v in vals:
                try:
                    out.append(float(v))
                except (TypeError, ValueError):
                    pass
            return out if len(out) >= len(default) else default

        def _extract_material_rgb(mat_node) -> Optional[tuple[int, int, int]]:
            if not isinstance(mat_node, dict):
                return None
            dc = mat_node.get("diffuseColor")
            if isinstance(dc, list) and len(dc) >= 3:
                try:
                    r, g, b = float(dc[0]), float(dc[1]), float(dc[2])
                    return (
                        max(0, min(255, int(round(r * 255.0)))),
                        max(0, min(255, int(round(g * 255.0)))),
                        max(0, min(255, int(round(b * 255.0)))),
                    )
                except (TypeError, ValueError):
                    pass
            return None

        def _extract_points(coord_node) -> list[tuple[float, float, float]]:
            if not isinstance(coord_node, dict):
                return []
            raw = coord_node.get("point")
            if not isinstance(raw, list):
                return []
            nums = []
            for s in raw:
                try:
                    nums.append(float(s))
                except (TypeError, ValueError):
                    pass
            return [(nums[i], nums[i + 1], nums[i + 2]) for i in range(0, len(nums) - 2, 3)]

        def _extract_indices(ifs_node) -> list[list[int]]:
            raw = ifs_node.get("coordIndex")
            if not isinstance(raw, list):
                return []
            faces = []
            cur = []
            for s in raw:
                try:
                    idx = int(s)
                except (TypeError, ValueError):
                    continue
                if idx == -1:
                    if len(cur) >= 3:
                        faces.append(cur)
                    cur = []
                else:
                    cur.append(idx)
            if len(cur) >= 3:
                faces.append(cur)
            return faces

        all_verts_list = []
        all_faces_list = []
        all_colors_list = []
        v_offset = 0

        def _emit_ifs(ifs_node, pts_local, mat4, rgb):
            nonlocal v_offset
            if not pts_local:
                return
            polys = _extract_indices(ifs_node)
            if not polys:
                return
            max_i = len(pts_local) - 1
            tris = []
            for poly in polys:
                if not all(0 <= k <= max_i for k in poly):
                    continue
                for k in range(1, len(poly) - 1):
                    tris.append((poly[0], poly[k], poly[k + 1]))
            if not tris:
                return
            v_arr = np.asarray(pts_local, dtype=np.float64)
            v_arr = (v_arr @ mat4[:3, :3].T + mat4[:3, 3]) * WRL_SCALE
            f_arr = np.asarray(tris, dtype=np.int32)
            if float(np.linalg.det(mat4[:3, :3])) < 0.0:
                f_arr = f_arr[:, [0, 2, 1]]
            c_arr = np.empty((len(f_arr), 3), dtype=np.uint8)
            c_arr[:, 0], c_arr[:, 1], c_arr[:, 2] = rgb
            all_verts_list.append(v_arr.astype(np.float32))
            all_faces_list.append(f_arr + v_offset)
            all_colors_list.append(c_arr)
            v_offset += len(v_arr)

        def _walk(node, mat4, state_rgb, state_pts, depth=0):
            if not isinstance(node, dict) or depth > 64:
                return state_rgb, state_pts
            ntype = node.get("_type", "")

            if ntype in ("Transform", "MatrixTransform"):
                tr = _floats(node.get("translation"), [0.0, 0.0, 0.0])[:3]
                rot = _floats(node.get("rotation"), [0.0, 0.0, 1.0, 0.0])[:4]
                sc = _floats(node.get("scale"), [1.0, 1.0, 1.0])[:3]
                ctr = _floats(node.get("center"), [0.0, 0.0, 0.0])[:3]
                sub_m = mat4 @ _wrl_mat4_transform(tr, rot, sc, ctr)
                cur_rgb, cur_pts = state_rgb, state_pts
                for ch in (node.get("children") or []) + node.get("_children", []):
                    if isinstance(ch, dict):
                        cur_rgb, cur_pts = _walk(ch, sub_m, cur_rgb, cur_pts, depth + 1)
                return state_rgb, state_pts

            if ntype in ("Separator", "Group", "Switch", "Collision", "LOD", "Anchor"):
                cur_m = mat4
                cur_rgb, cur_pts = state_rgb, state_pts
                kids = (node.get("children") or []) + node.get("_children", [])
                for ch in kids:
                    if not isinstance(ch, dict):
                        continue
                    ct = ch.get("_type", "")
                    if ct == "Translation":
                        tr = _floats(ch.get("translation"), [0.0, 0.0, 0.0])[:3]
                        cur_m = cur_m @ _wrl_mat4_transform(tr, [0, 0, 1, 0], [1, 1, 1], [0, 0, 0])
                    elif ct == "Scale":
                        sc = _floats(ch.get("scaleFactor"), [1.0, 1.0, 1.0])[:3]
                        cur_m = cur_m @ _wrl_mat4_transform([0, 0, 0], [0, 0, 1, 0], sc, [0, 0, 0])
                    elif ct == "Rotation":
                        rot = _floats(ch.get("rotation"), [0.0, 0.0, 1.0, 0.0])[:4]
                        cur_m = cur_m @ _wrl_mat4_transform([0, 0, 0], rot, [1, 1, 1], [0, 0, 0])
                    elif ct in ("Transform", "MatrixTransform") and not ch.get("children") and not ch.get("_children"):
                        tr = _floats(ch.get("translation"), [0.0, 0.0, 0.0])[:3]
                        rot = _floats(ch.get("rotation"), [0.0, 0.0, 1.0, 0.0])[:4]
                        sc = _floats(ch.get("scaleFactor") or ch.get("scale"), [1.0, 1.0, 1.0])[:3]
                        ctr = _floats(ch.get("center"), [0.0, 0.0, 0.0])[:3]
                        cur_m = cur_m @ _wrl_mat4_transform(tr, rot, sc, ctr)
                    else:
                        cur_rgb, cur_pts = _walk(ch, cur_m, cur_rgb, cur_pts, depth + 1)
                return state_rgb, state_pts

            if ntype == "Material":
                rgb = _extract_material_rgb(node)
                return (rgb if rgb is not None else state_rgb), state_pts

            if ntype in ("Coordinate", "Coordinate3"):
                pts = _extract_points(node)
                return state_rgb, (pts if pts else state_pts)

            if ntype == "Shape":
                rgb = state_rgb
                app = node.get("appearance")
                if isinstance(app, dict):
                    m_rgb = _extract_material_rgb(app.get("material"))
                    if m_rgb is not None:
                        rgb = m_rgb
                geom = node.get("geometry")
                if isinstance(geom, dict):
                    _walk(geom, mat4, rgb, state_pts, depth + 1)
                return state_rgb, state_pts

            if ntype == "IndexedFaceSet":
                coord_nd = node.get("coord")
                pts = _extract_points(coord_nd) if isinstance(coord_nd, dict) else state_pts
                _emit_ifs(node, pts, mat4, state_rgb)
                return state_rgb, state_pts

            for ch in (node.get("children") or []) + node.get("_children", []):
                if isinstance(ch, dict):
                    state_rgb, state_pts = _walk(ch, mat4, state_rgb, state_pts, depth + 1)
            return state_rgb, state_pts

        ident = np.eye(4, dtype=np.float64)
        cur_rgb = (180, 180, 180)
        cur_pts: list[tuple[float, float, float]] = []
        for nd in top_nodes:
            cur_rgb, cur_pts = _walk(nd, ident, cur_rgb, cur_pts, 0)

        if not all_verts_list:
            return None

        verts_arr = np.concatenate(all_verts_list, axis=0)
        faces_arr = np.concatenate(all_faces_list, axis=0)
        colors_arr = np.concatenate(all_colors_list, axis=0)
        vmin = verts_arr.min(axis=0)
        vmax = verts_arr.max(axis=0)

        return LoadedModel(
            source_path=path,
            loader_used="native_wrl",
            min_point=(float(vmin[0]), float(vmin[1]), float(vmin[2])),
            max_point=(float(vmax[0]), float(vmax[1]), float(vmax[2])),
            vertices_np=verts_arr,
            faces_np=faces_arr,
            colors_np=colors_arr,
        )

    except Exception as e:
        print(f"Native WRL parser failed for {path}: {e}")
        return None


def load_model(
    path: str,
    tol_linear: float = 0.25,
    tol_angular: float = 0.6,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Optional[LoadedModel]:
    """Load a 3D model from file using best available loader with thread-safe LRU caching."""
    if not path:
        return None
    if cancel_check is not None and cancel_check():
        return None
    resolved_existing = resolve_model_path(path)
    if not resolved_existing:
        return None

    abs_path = os.path.abspath(resolved_existing)
    ext = os.path.splitext(abs_path)[1].lower()

    if ext in (".step", ".stp"):
        preloaded = preload_step_models(
            [abs_path],
            tol_linear=tol_linear,
            tol_angular=tol_angular,
            cancel_check=cancel_check,
        )
        if abs_path in preloaded:
            return preloaded[abs_path]
        if cancel_check is not None and cancel_check():
            return None

        if _trimesh_available and not (_in_kicad or _is_in_kicad_process()):
            cache_path = _step_cache_path(abs_path, tol_linear, tol_angular)
            mem_key = (abs_path, cache_path)
            cached = _cache_get(mem_key)
            if cached is not None:
                return cached
            result = load_model_trimesh(abs_path, tol_linear=tol_linear, tol_angular=tol_angular)
            if result:
                _cache_put(mem_key, result)
                return result

        stem = os.path.splitext(abs_path)[0]
        for w_ext in (".wrl", ".WRL", ".vrml", ".VRML"):
            if os.path.isfile(stem + w_ext):
                return load_model(stem + w_ext, tol_linear=tol_linear, tol_angular=tol_angular, cancel_check=cancel_check)
        return None

    try:
        st = os.stat(abs_path)
        mem_key = (abs_path, st.st_size, st.st_mtime_ns)
    except OSError:
        mem_key = (abs_path, 0, 0)

    cached = _cache_get(mem_key)
    if cached is not None:
        return cached

    result = None
    if ext in (".wrl", ".vrml"):
        result = parse_wrl_native(abs_path)
        if result is None and _trimesh_available:
            result = load_model_trimesh(abs_path, tol_linear=tol_linear, tol_angular=tol_angular)
        if result is None:
            stem = os.path.splitext(abs_path)[0]
            for s_ext in (".step", ".stp", ".STEP", ".STP"):
                if os.path.isfile(stem + s_ext):
                    return load_model(stem + s_ext, tol_linear=tol_linear, tol_angular=tol_angular, cancel_check=cancel_check)
    elif _trimesh_available:
        result = load_model_trimesh(abs_path, tol_linear=tol_linear, tol_angular=tol_angular)

    if result is not None:
        _cache_put(mem_key, result)

    return result
