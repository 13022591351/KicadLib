"""Native KiCad exporters, with small KiCad 10 capability checks."""
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

from .errors import ExportError
from .fs_utils import require_file, safe_rmtree
from .process import run_process
from .project import kicad_config_home
from .worksheets import VCS_ALIASES

_VALUE_FLAGS = frozenset({
    '--output', '--define-var', '--layers', '--common-layers', '--drawing-sheet',
    '--min-distance', '--drill-shape-opt', '--side', '--format', '--units',
    '--scale', '--theme',
})


def _copy_kicad_config(source, destination):
    """Copy readable regular files from live KiCad settings, skipping sockets/dangling links."""
    destination.mkdir(parents=True, exist_ok=True)
    visited = set()

    def copy_dir(src_dir, dst_dir):
        try:
            st = src_dir.stat()
        except OSError:
            return
        dir_id = (st.st_dev, st.st_ino)
        if dir_id in visited:
            return
        visited.add(dir_id)
        try:
            entries = list(src_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            try:
                st = entry.stat()  # Follow symlinks so CLI never writes back to user settings.
            except OSError:
                continue  # Ignore dangling symlinks or transient files disappearing mid-copy.
            target = dst_dir / entry.name
            if stat.S_ISDIR(st.st_mode):
                target.mkdir(exist_ok=True)
                copy_dir(entry, target)
            elif stat.S_ISREG(st.st_mode):
                try:
                    shutil.copyfile(entry, target)
                except OSError:
                    continue

    copy_dir(source, destination)


def english_environment(directory):
    """Use English CLI messages with a private copy of the user's KiCad settings."""
    directory = Path(directory).resolve()
    source = kicad_config_home() / '10.0'
    destination = directory / '10.0'
    if source.is_dir():
        _copy_kicad_config(source, destination)
    else:
        destination.mkdir(parents=True, exist_ok=True)
    common = destination / 'kicad_common.json'
    settings = {}
    if common.is_file():
        try:
            parsed = json.loads(common.read_text(encoding='utf-8-sig'))
            if isinstance(parsed, dict):
                settings = parsed
        except (OSError, ValueError):
            settings = {}
    system = settings.get('system')
    if not isinstance(system, dict):
        system = {}
        settings['system'] = system
    # KiCad's saved language takes precedence over LANG/LC_ALL.
    system['language'] = 'English'
    common.write_text(json.dumps(settings, indent=2) + '\n', encoding='utf-8')
    return {'KICAD_CONFIG_HOME': str(directory), 'LANGUAGE': 'en'}


class Native:
    def __init__(self, executable, project, log=print, *, env=None, heartbeat=None, step_timeout=1800):
        self.executable = executable
        self.project = project
        self.log = log
        self.heartbeat = heartbeat
        self.step_timeout = step_timeout
        self._help = {}
        self.env = os.environ.copy()
        # KiCad's saved path variables must also be available to a headless worker.
        self.env.update({k: str(v) for k, v in project.variables.items()
                         if k.startswith('KICAD') or k == 'SPICE_LIB_DIR'})
        self.env.update(env or {})

    def _invoke(self, command, args, **kwargs):
        executable = [self.executable]
        # Ask libc-based native messages to flush promptly; absence of stdbuf
        # must not prevent export. Internal KiCad silent stages remain silent.
        if kwargs.get('on_output'):
            stdbuf = shutil.which('stdbuf')
            if stdbuf:
                executable = [stdbuf, '-oL', '-eL', self.executable]
        try:
            return run_process([*executable, *command, *map(str, args)], heartbeat=self.heartbeat,
                               env=self.env, text=True, capture_output=True, **kwargs)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ExportError(f'Cannot run KiCad {" ".join(command)}: {exc}') from exc

    def _help_flags(self, command):
        key = tuple(command)
        if key not in self._help:
            help_result = self._invoke(command, ['--help'], timeout=30)
            help_text = help_result.stdout + help_result.stderr
            if help_result.returncode:
                raise ExportError(f'Cannot read KiCad {" ".join(command)} options:\n{help_text}')
            self._help[key] = set(re.findall(r'--[A-Za-z0-9][A-Za-z0-9-]*', help_text))
        return self._help[key]

    def supports(self, command, flag):
        return flag in self._help_flags(command)

    def run(self, command, args, cwd=None):
        key = tuple(command)
        supported = self._help_flags(command)
        skip_next = False
        for arg in args:
            if skip_next:
                skip_next = False
                continue
            text = str(arg)
            if isinstance(arg, str) and text.startswith('--'):
                flag = text.split('=', 1)[0]
                if flag not in supported:
                    raise ExportError(
                        f'This KiCad build lacks {" ".join(command)} {flag}. '
                        'Please use a KiCad 10 build that provides this native option.')
                if flag in _VALUE_FLAGS and '=' not in text:
                    skip_next = True
        self.log('KiCad: ' + ' '.join(command))

        def output_chunk(message):
            for line in message.splitlines():
                if line.rstrip():
                    self.log(line.rstrip())

        def status(elapsed, silent):
            self.log(f'Running {" ".join(command)}: {elapsed:.0f}s elapsed; '
                     f'{max(0, silent):.0f}s without native output.')

        timeout = self.step_timeout if key == ('pcb', 'export', 'step') else None
        result = self._invoke(command, args, cwd=cwd, timeout=timeout,
                              on_output=output_chunk, on_status=status)
        output = (result.stdout + result.stderr).strip()
        if result.returncode:
            raise ExportError(f'KiCad {" ".join(command)} failed ({result.returncode}):\n{output}')
        return output

    def definitions(self):
        args = []
        # KiCad 10 CLI rejects --define-var values containing '=' with exit code 1.
        # When PROJECTNAME contains '=', it is substituted into the staged worksheet instead.
        project_name = self.project.variables.get('PROJECTNAME', '')
        if '=' not in project_name:
            args += ['--define-var', f'PROJECTNAME={project_name}']
        # Native VCSHASH/VCSSHORTHASH take precedence over --define-var in
        # KiCad 10. Export worksheets use ordinary variables instead.
        for builtin, alias in VCS_ALIASES.items():
            value = self.project.variables[builtin]
            if '=' not in value:
                args += ['--define-var', f'{alias}={value}']
        return args

    def pdf(self, board, destination, layers, *, worksheet=None,
            common_layers=None, single_page=False):
        args = ['--output', destination, '--layers', ','.join(layers),
                '--mode-single' if single_page else '--mode-multipage',
                '--black-and-white', '--drill-shape-opt', '2',
                '--crossout-DNP-footprints-on-fab-layers']
        common = ['Edge.Cuts'] if common_layers is None else common_layers
        if common:
            args += ['--common-layers', ','.join(common)]
        args += ['--include-border-title', '--scale', '1']
        if worksheet:
            args += ['--drawing-sheet', worksheet]
        self.run(['pcb', 'export', 'pdf'], [*args, *self.definitions(), board])
        # Some KiCad 10 builds interpret multipage --output as a directory.
        # Relocate the one native PDF, without modifying or rendering its contents.
        destination = Path(destination)
        if destination.is_dir():
            files = list(destination.glob('*.pdf'))
            if len(files) != 1:
                raise ExportError(f'Expected one native PDF in {destination}; got {len(files)}')
            moved = destination.with_name(destination.name + '.native')
            files[0].rename(moved)
            safe_rmtree(destination)
            moved.rename(destination)
        require_file(destination)


def pdf_merge_tool():
    executable = shutil.which('pdfunite')
    if not executable or not shutil.which('pdfinfo'):
        raise ExportError('Missing pdfunite/pdfinfo: install Poppler (poppler-utils on Debian/Ubuntu) '
                          'to assemble the PCB PDF and framed drill map pages.')
    return executable


def pdf_info(path, *, kind='PCB PDF', heartbeat=None):
    """Validate physical page dimensions and return the native PDF page count."""
    try:
        result = run_process(['pdfinfo', str(path)], heartbeat=heartbeat, text=True,
                             env={**os.environ, 'LC_ALL': 'C'}, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExportError(f'Cannot inspect {kind}: {exc}') from exc
    pages = re.search(r'^Pages:\s+(\d+)', result.stdout, re.MULTILINE)
    size = re.search(r'^Page size:\s+([\d.]+) x ([\d.]+) pts', result.stdout, re.MULTILINE)
    if result.returncode or not pages or not size:
        raise ExportError(f'Cannot read {kind} page count/size: {result.stdout}\n{result.stderr}')
    return int(pages[1])


def merge_pdfs(sources, destination, *, kind='PCB PDF', heartbeat=None):
    sources = list(sources)
    if not sources:
        raise ExportError(f'Cannot assemble {kind} from an empty source list.')
    for path in sources:
        require_file(path)
    if len(sources) == 1:
        shutil.copyfile(sources[0], destination)
        require_file(destination)
        return
    try:
        result = run_process([pdf_merge_tool(), *map(str, sources), str(destination)],
                             heartbeat=heartbeat, text=True, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ExportError(f'Cannot assemble {kind}: {exc}') from exc
    if result.returncode:
        raise ExportError(f'{kind} assembly failed ({result.returncode}):\n'
                          f'{result.stdout}\n{result.stderr}')
    require_file(destination)


def archive(sevenzip, source, destination, log=print, *, heartbeat=None):
    if not any(Path(source).iterdir()):
        raise ExportError(f'Cannot archive empty directory: {source}')
    for args in ([sevenzip, 'a', '-t7z', '-mx=5', '-y', str(destination), '.'],
                 [sevenzip, 't', str(destination)]):
        try:
            result = run_process(args, heartbeat=heartbeat, cwd=source,
                                 text=True, capture_output=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ExportError(f'Cannot run 7z: {exc}') from exc
        if result.returncode:
            raise ExportError(f'7z failed ({result.returncode}):\n{result.stdout}\n{result.stderr}')
    require_file(destination)
    log(f'Archive verified: {Path(destination).name}')


__all__ = ['Native', 'archive', 'english_environment', 'merge_pdfs',
           'pdf_info', 'pdf_merge_tool', 'require_file', 'run_process']
