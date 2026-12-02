"""Core runtime tools; PDF-only dependencies are checked for selected outputs."""
import importlib
import importlib.util
import os
import re
import shutil
import subprocess
from .errors import ExportError
from .worksheets import zstd_library
from .process import run_process
from .progress import prepare


def check_dependencies(gui=False, *, heartbeat=None, log=print):
    if os.name != 'posix':
        raise ExportError('Export-Toolkit supports Unix-like systems only.')
    problems = []
    try:
        zstd_library()
    except ExportError as exc:
        problems.append(str(exc))
    for module in ('pcbnew', 'wx') if gui else ('pcbnew',):
        if importlib.util.find_spec(module) is None:
            problems.append(f'Missing {module}: use the Python interpreter supplied with KiCad.')
        else:
            try:
                loaded = importlib.import_module(module)
                if module == 'pcbnew' and not loaded.GetBuildVersion().startswith('10.'):
                    problems.append('The pcbnew Python module must also be from KiCad 10.')
            except (ImportError, OSError) as exc:
                problems.append(f'Cannot load {module} and its native libraries: {exc}')
    explicit_cli = os.environ.get('EXPORT_TOOLKIT_KICAD_CLI', '').strip()
    if explicit_cli:
        cli = shutil.which(os.path.expanduser(explicit_cli))
        if not cli:
            problems.append(f'Configured EXPORT_TOOLKIT_KICAD_CLI executable not found: {explicit_cli}')
    else:
        cli = shutil.which('kicad-cli')
        if not cli:
            problems.append('Missing kicad-cli. Install KiCad 10 and add its executable to PATH.')
    version = ''
    if cli:
        try:
            result = prepare('Checking kicad-cli version',
                             lambda: run_process([cli, 'version'], text=True, timeout=15,
                                                 heartbeat=heartbeat), log, heartbeat)
            result.check_returncode()
            version = result.stdout.strip()
            if not re.match(r'10\.', version):
                problems.append(f'KiCad 10 is required; found {version}.')
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f'Cannot run kicad-cli: {exc}')
    explicit_7z = os.environ.get('EXPORT_TOOLKIT_7Z', '').strip()
    if explicit_7z:
        sevenzip = shutil.which(os.path.expanduser(explicit_7z))
        if not sevenzip:
            problems.append(f'Configured EXPORT_TOOLKIT_7Z executable not found: {explicit_7z}')
    else:
        sevenzip = next((shutil.which(p) for p in ('7zz', '7z') if shutil.which(p)), None)
        if not sevenzip:
            problems.append('Missing 7zz/7z. Install 7zip or set EXPORT_TOOLKIT_7Z to its executable.')
    if sevenzip:
        try:
            result = prepare('Checking 7z codecs',
                             lambda: run_process([sevenzip, 'i'], timeout=15,
                                                 heartbeat=heartbeat), log, heartbeat)
            result.check_returncode()
        except (OSError, subprocess.SubprocessError) as exc:
            problems.append(f'Cannot run 7z / load its codecs: {exc}')
    if problems:
        raise ExportError('\n'.join(problems))
    return {'kicad_cli': cli, 'sevenzip': sevenzip, 'kicad_version': version}
