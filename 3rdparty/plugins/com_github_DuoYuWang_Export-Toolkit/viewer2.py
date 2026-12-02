"""Optional isolated STEP AP214 export bridge to sibling plugin 3D-Viewer2."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

from .errors import ExportError
from .fs_utils import require_file
from .process import run_process

PLUGIN_NAME = 'com_github_DuoYuWang_3D-Viewer2'
_PYTHON_ENV_VARS = ('EXPORT_TOOLKIT_VIEWER2_PYTHON', 'VIEWER2_PYTHON')
_STRIPPED_ENV_VARS = frozenset({
    'PYTHONHOME',
    'PYTHONPATH',
    'PYTHONSTARTUP',
    'PYTHONINSPECT',
    'PYTHONUSERBASE',
    '__PYVENV_LAUNCHER__',
    'LD_LIBRARY_PATH',
    'LD_PRELOAD',
    'DYLD_LIBRARY_PATH',
    'DYLD_INSERT_LIBRARIES',
    'KICAD_RUN_FROM_BUILD_DIR',
})
_PROTECTED_OS_ENV_VARS = frozenset({
    'PATH',
    'HOME',
    'USER',
    'LOGNAME',
    'SHELL',
    'TMPDIR',
    'TEMP',
    'TMP',
    'DISPLAY',
    'WAYLAND_DISPLAY',
    'XAUTHORITY',
    'XDG_RUNTIME_DIR',
    'XDG_CACHE_HOME',
    'XDG_CONFIG_HOME',
    'XDG_DATA_HOME',
    'LANG',
    'LC_ALL',
    'SYSTEMROOT',
    'APPDATA',
    'LOCALAPPDATA',
})
_SYSTEM_APP_PARENTS = frozenset({
    'applications',
    'program files',
    'program files (x86)',
    'opt',
    'usr',
    'lib',
    'lib64',
    'libexec',
})


def find_step_cli():
    """Locate 3D-Viewer2's standalone step_export_cli.py script, if installed."""
    override = os.environ.get('EXPORT_TOOLKIT_VIEWER2', '').strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_dir():
            candidate = candidate / 'step_export_cli.py'
        return candidate if candidate.is_file() else None
    candidate = Path(__file__).resolve().parent.parent / PLUGIN_NAME / 'step_export_cli.py'
    return candidate if candidate.is_file() else None


def _has_path_sep(value):
    return os.sep in value or (os.altsep is not None and os.altsep in value)


def _is_executable_file(path):
    return path.is_file() and os.access(path, os.X_OK)


def _is_kicad_or_stub_python(path):
    """Reject Windows Store stubs and KiCad's bundled Python without rejecting user workspaces."""
    for view in (path, path.resolve()):
        parts_lower = [part.lower() for part in view.parts]
        if 'windowsapps' in parts_lower or 'kicad.app' in parts_lower:
            return True
        name_lower = view.name.lower()
        if 'pcbnew' in name_lower or name_lower.startswith('kicad'):
            return True
        for idx, part in enumerate(parts_lower[:-1]):
            if part == 'kicad' and any(parent in _SYSTEM_APP_PARENTS for parent in parts_lower[:idx]):
                return True

    if 'pcbnew' in sys.modules and 'kicad' in sys.prefix.lower():
        try:
            resolved = path.resolve()
            if resolved == Path(sys.executable).resolve():
                return True
            if resolved.is_relative_to(Path(sys.prefix).resolve()):
                return True
        except OSError:
            pass
    return False


def _external_python_candidates():
    """Return (explicit_error_or_None, ordered_executable_paths)."""
    for var in _PYTHON_ENV_VARS:
        val = os.environ.get(var, '').strip()
        if not val:
            continue
        expanded = os.path.expanduser(val)
        if not _has_path_sep(expanded):
            found = shutil.which(expanded)
            target = Path(found) if found else None
        else:
            target = Path(expanded)
        if target is None or not _is_executable_file(target):
            return f'Configured {var} executable not found: {val}', []
        if _is_kicad_or_stub_python(target):
            return (
                f'Configured {var} points to KiCad or Windows Store stub Python '
                f'(must be a standalone external Python 3): {val}',
                [],
            )
        return None, [str(target)]

    raw_candidates = []
    venv = os.environ.get('VIRTUAL_ENV', '').strip()
    if venv:
        venv_root = Path(venv).expanduser()
        if sys.platform == 'win32':
            raw_candidates.append(str(venv_root / 'Scripts' / 'python.exe'))
        else:
            raw_candidates.append(str(venv_root / 'bin' / 'python3'))
            raw_candidates.append(str(venv_root / 'bin' / 'python'))
    raw_candidates.extend((
        shutil.which('python3'),
        '/opt/homebrew/bin/python3',
        '/usr/local/bin/python3',
        '/usr/bin/python3',
        shutil.which('python'),
    ))
    valid = []
    seen = set()
    for cand in raw_candidates:
        if not cand:
            continue
        p = Path(cand).expanduser()
        key = os.path.abspath(str(p))
        if key in seen:
            continue
        seen.add(key)
        if not _is_executable_file(p) or _is_kicad_or_stub_python(p):
            continue
        valid.append(str(p))
    return None, valid


def find_external_python():
    """Locate an external Python 3 interpreter separate from KiCad's embedded runtime."""
    explicit_error, candidates = _external_python_candidates()
    if explicit_error or not candidates:
        return None
    return candidates[0]


def sanitized_env(extra_vars=None):
    """Strip KiCad's OCCT/Python loader vars and merge safe project/path variables."""
    env = os.environ.copy()
    for var in _STRIPPED_ENV_VARS:
        env.pop(var, None)
    if extra_vars:
        for key, val in extra_vars.items():
            key_str = str(key)
            if (not key_str or key_str in _STRIPPED_ENV_VARS
                    or key_str in _PROTECTED_OS_ENV_VARS or val is None):
                continue
            val_str = str(val)
            if '\x00' in key_str or '\x00' in val_str:
                continue
            env[key_str] = val_str
    env['PYTHONUTF8'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def is_available():
    return find_step_cli() is not None and find_external_python() is not None


def check_viewer2_step(*, project_vars=None, heartbeat=None, log=print):
    """Verify 3D-Viewer2 CLI and external Python + OCP + numpy before starting export."""
    cli_script = find_step_cli()
    if cli_script is None:
        raise ExportError(
            f'3D-Viewer2 STEP export selected, but {PLUGIN_NAME}/step_export_cli.py '
            'was not found. Install 3D-Viewer2 beside Export-Toolkit or set EXPORT_TOOLKIT_VIEWER2.'
        )
    explicit_error, candidates = _external_python_candidates()
    if explicit_error:
        raise ExportError(explicit_error)
    if not candidates:
        raise ExportError(
            '3D-Viewer2 STEP export requires an external Python 3 interpreter (separate from KiCad). '
            'Install system python3 or set EXPORT_TOOLKIT_VIEWER2_PYTHON.'
        )
    env = sanitized_env(project_vars)
    failures = []
    for py_exe in candidates:
        try:
            probe = run_process(
                [py_exe, '-c', 'import OCP, numpy'],
                env=env, text=True, timeout=15, heartbeat=heartbeat,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if len(candidates) == 1:
                raise ExportError(f'Cannot probe external Python for 3D-Viewer2 STEP export: {exc}') from exc
            failures.append(f'{py_exe}: {exc}')
            continue
        if probe.returncode == 0:
            return py_exe, cli_script
        detail = (probe.stdout + probe.stderr).strip() or f'exit code {probe.returncode}'
        failures.append(f'{py_exe}: {detail}')
    details = '\n'.join(failures)
    raise ExportError(
        f'3D-Viewer2 STEP export requires cadquery-ocp (OCP) and numpy:\n{details}'
    )


def export_step_via_viewer2(board_path, destination, kind, *, project_vars=None,
                             prechecked=None, log=print, heartbeat=None, timeout=1800):
    """Run 3D-Viewer2's isolated STEP AP214 exporter with live logging and timeout."""
    if kind == 'full':
        copper_flags = ['--traces', '--pads', '--copper-pours']
    elif kind == 'lite':
        copper_flags = ['--no-traces', '--no-pads', '--no-copper-pours']
    else:
        raise ExportError(f'Unsupported STEP profile: {kind!r}')
    if prechecked is not None:
        py_exe, cli_script = prechecked
    else:
        py_exe, cli_script = check_viewer2_step(
            project_vars=project_vars, heartbeat=heartbeat, log=log,
        )
    log(f'3D-Viewer2: exporting STEP {kind} (Rigid-Flex, cavities, stiffeners & 3D models).')

    def output_chunk(message):
        for line in message.splitlines():
            if line.rstrip():
                log(line.rstrip())

    def status(elapsed, silent):
        log(f'Running 3D-Viewer2 STEP ({kind}): {elapsed:.0f}s elapsed; '
            f'{max(0, silent):.0f}s without output.')

    args = [
        py_exe, str(cli_script), str(board_path), str(destination),
        '--profile', kind, '--3d-models', '--no-dnp', '--no-unspecified', '--drill-origin',
        *copper_flags,
    ]
    try:
        result = run_process(
            args, env=sanitized_env(project_vars), heartbeat=heartbeat, timeout=timeout,
            text=True, on_output=output_chunk, on_status=status,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExportError(f'Cannot run 3D-Viewer2 STEP export ({kind}): {exc}') from exc
    if result.returncode:
        output = (result.stdout + result.stderr).strip()
        raise ExportError(f'3D-Viewer2 STEP export ({kind}) failed ({result.returncode}):\n{output}')
    require_file(destination)
