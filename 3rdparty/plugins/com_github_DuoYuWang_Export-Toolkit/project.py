"""Read KiCad project metadata; never rewrite the user's source files."""
from datetime import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from .errors import ExportError
from .process import run_process


def parse_sexpr(text):
    """Read lists, atoms and KiCad quoted strings, including escaped quotes.

    Embedded base64 data is treated as atoms. We only read this representation;
    all board/schematic exports and board serialization belong to KiCad.
    """
    root, stack, i = [], [], 0
    current = root
    while i < len(text):
        c = text[i]
        if c.isspace():
            i += 1
        elif c == '(':
            node = []
            current.append(node)
            stack.append(current)
            current = node
            i += 1
        elif c == ')':
            if not stack:
                raise ExportError('Unexpected closing parenthesis in KiCad file')
            current = stack.pop()
            i += 1
        elif c == '"':
            value = []
            i += 1
            while i < len(text) and text[i] != '"':
                if text[i] == '\\':
                    i += 1
                    if i == len(text):
                        raise ExportError('Incomplete KiCad string escape')
                    value.append({'n': '\n', 'r': '\r', 't': '\t'}.get(text[i], text[i]))
                else:
                    value.append(text[i])
                i += 1
            if i == len(text):
                raise ExportError('Unclosed KiCad string')
            current.append(''.join(value))
            i += 1
        else:
            end = i
            while end < len(text) and not text[end].isspace() and text[end] not in '()"':
                end += 1
            current.append(text[i:end])
            i = end
    if stack or len(root) != 1:
        raise ExportError('Incomplete KiCad S-expression')
    return root[0]


def children(node, key):
    return [item for item in node if isinstance(item, list) and item and item[0] == key]


def child(node, key, default=None):
    values = children(node, key)
    return values[0] if values else default


STRUCTURE = re.compile(r'"(?:\\.|[^"\\])*"|"|[()]')
SECTION_KEY = re.compile(r'\(\s*([^\s()]+)')


def top_level_sections(text, heartbeat=None):
    """Yield direct child lists without constructing the entire PCB parse tree.

    Quoted parentheses and escaped quotes do not affect nesting. Native KiCad
    still validates the complete design when loading/exporting it.
    """
    depth, start = 0, None
    for index, token in enumerate(STRUCTURE.finditer(text)):
        if heartbeat and index % 8192 == 0:
            heartbeat()
        value = token.group()
        if value == '"':
            raise ExportError('Unclosed KiCad string')
        if value == '(':
            depth += 1
            if depth == 2:
                start = token.start()
        elif value == ')':
            if depth == 2 and start is not None:
                section = text[start:token.end()]
                match = SECTION_KEY.match(section)
                if match:
                    yield match[1], section
            depth -= 1
            if depth < 0:
                raise ExportError('Unexpected closing parenthesis in KiCad file')
    if depth:
        raise ExportError('Incomplete KiCad S-expression')


def read_sections(path, key, heartbeat=None):
    text = Path(path).read_text(encoding='utf-8-sig')
    for name, section in top_level_sections(text, heartbeat):
        if name == key:
            yield parse_sexpr(section)


_UNSAFE_FILENAME_CHARS = frozenset('/\\:*?"<>|\x00\n\r\t')


def safe_component(value, label):
    value = value.strip()
    if (not value or value in ('.', '..')
            or any(c in _UNSAFE_FILENAME_CHARS or ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ExportError(
            f'{label} must be non-empty and contain no path separators, '
            'control characters, or reserved filename characters.'
        )
    return value


def git_commit(directory, heartbeat=None):
    try:
        result = run_process(['git', '-C', str(directory), 'rev-parse', 'HEAD'],
                             text=True, timeout=10, heartbeat=heartbeat)
        result.check_returncode()
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def kicad_config_home():
    explicit = os.environ.get('KICAD_CONFIG_HOME', '').strip()
    if explicit:
        return Path(explicit).expanduser()
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Preferences' / 'kicad'
    xdg = os.environ.get('XDG_CONFIG_HOME', '').strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / '.config'
    return base / 'kicad'


def _builtin_kicad_paths():
    """Locate built-in KiCad 10 installation directories (templates, 3D models, libraries)."""
    roots = []
    cli_name = os.environ.get('EXPORT_TOOLKIT_KICAD_CLI', '').strip() or 'kicad-cli'
    cli = shutil.which(os.path.expanduser(cli_name))
    if cli:
        prefix = Path(cli).resolve().parent.parent
        roots.extend([prefix / 'share' / 'kicad', prefix / 'SharedSupport'])
    roots.extend([Path('/usr/share/kicad'), Path('/usr/local/share/kicad')])
    values = {}
    mapping = (
        ('template', ('KICAD10_TEMPLATE_DIR', 'KICAD_TEMPLATE_DIR')),
        (
            '3dmodels',
            (
                'KICAD10_3DMODEL_DIR',
                'KICAD9_3DMODEL_DIR',
                'KICAD8_3DMODEL_DIR',
                'KICAD7_3DMODEL_DIR',
                'KICAD6_3DMODEL_DIR',
                'KICAD_3DMODEL_DIR',
            ),
        ),
        ('footprints', ('KICAD10_FOOTPRINT_DIR',)),
        ('symbols', ('KICAD10_SYMBOL_DIR',)),
    )
    for subdir, keys in mapping:
        for root in roots:
            candidate = root / subdir
            if candidate.is_dir():
                for key in keys:
                    values.setdefault(key, str(candidate))
                break
    xdg_data = os.environ.get('XDG_DATA_HOME', '').strip()
    data_home = Path(xdg_data).expanduser() if xdg_data else Path.home() / '.local' / 'share'
    user_templates = data_home / 'kicad' / '10.0' / 'template'
    if user_templates.is_dir():
        values['KICAD_USER_TEMPLATE_DIR'] = str(user_templates)
    return values


def path_variables():
    """Read KiCad Configure Paths without writing the user's global settings."""
    values = _builtin_kicad_paths()
    common = kicad_config_home() / '10.0' / 'kicad_common.json'
    if common.is_file():
        try:
            parsed = json.loads(common.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as exc:
            raise ExportError(f'Cannot read KiCad settings {common}: {exc}') from exc
        if isinstance(parsed, dict):
            env = parsed.get('environment')
            if isinstance(env, dict):
                env_vars = env.get('vars')
                if isinstance(env_vars, dict):
                    for key, val in env_vars.items():
                        if val is not None:
                            values[str(key)] = str(val)
    values.update(os.environ)
    return values


_DATE_DELIMITED = re.compile(r'^\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s*$')
_DATE_COMPACT = re.compile(r'^\s*(\d{4})(\d{2})(\d{2})\s*$')


def normalize_title_block_date(raw):
    """Normalize a KiCad title_block date to YYYYMMDD, or '' if empty/placeholder."""
    if not isinstance(raw, str):
        return ''
    match = _DATE_DELIMITED.match(raw) or _DATE_COMPACT.match(raw)
    if not match:
        return ''
    year, month, day = (int(part) for part in match.groups())
    try:
        datetime(year, month, day)
    except ValueError:
        return ''
    return f'{year:04d}{month:02d}{day:02d}'


@dataclass
class Project:
    file: Path
    board: Path
    schematic: Path
    name: str
    pcb_revision: str
    sch_revision: str
    data: dict
    variables: dict
    commit: str
    pcb_date: str = ''

    @classmethod
    def open(cls, project_file, board=None, schematic=None, *, heartbeat=None):
        file = Path(project_file).expanduser().resolve()
        if file.suffix != '.kicad_pro' or not file.is_file():
            raise ExportError(f'Project file not found: {file}')
        try:
            data = json.loads(file.read_text(encoding='utf-8-sig'))
        except (OSError, json.JSONDecodeError) as exc:
            raise ExportError(f'Invalid project JSON in {file}: {exc}') from exc
        if not isinstance(data, dict):
            raise ExportError(f'Project file must contain a JSON object: {file}')
        board = (Path(board).expanduser() if board else file.with_suffix('.kicad_pcb')).resolve()
        schematic = (Path(schematic).expanduser() if schematic else file.with_suffix('.kicad_sch')).resolve()
        # Native exporters discover settings using the input's directory and
        # filename stem. This binding is required even when ERC/DRC is not run.
        for label, item, suffix in (('PCB', board, '.kicad_pcb'),
                                    ('Root schematic', schematic, '.kicad_sch')):
            expected = file.with_suffix(suffix)
            if item != expected:
                raise ExportError(f'{label} must share the selected project\'s directory and filename stem.\n'
                                  f'Selected: {item}\nExpected: {expected}\n'
                                  'Select a matching project or input file so KiCad loads the correct settings.')
            if not item.is_file():
                raise ExportError(f'Input file not found: {item}')
        variables = path_variables()
        text_vars = data.get('text_variables')
        if isinstance(text_vars, dict):
            for key, val in text_vars.items():
                if val is not None:
                    variables[str(key)] = str(val)
        commit = git_commit(file.parent, heartbeat)
        variables.update(KIPRJMOD=str(file.parent), PROJECTNAME=file.stem,
                         VCSHASH=commit or 'no hash', VCSSHORTHASH=commit[:8] or 'no hash')

        def expand_vars(raw):
            for _ in range(10):
                expanded = re.sub(r'\$\{([^}]+)\}', lambda m: str(variables.get(m[1], m[0])), raw)
                if raw == expanded:
                    break
                raw = expanded
            return raw

        def title_block_meta(path):
            block = next(read_sections(path, 'title_block', heartbeat), [])
            rev_node = child(block, 'rev', [])
            raw_rev = expand_vars(rev_node[1] if len(rev_node) > 1 and isinstance(rev_node[1], str) else '')
            if '${' in raw_rev:
                raise ExportError(f'Unresolved Revision variable in {path}: {raw_rev}')
            date_node = child(block, 'date', [])
            raw_date = expand_vars(date_node[1] if len(date_node) > 1 and isinstance(date_node[1], str) else '')
            return safe_component(raw_rev, f'Revision in {path.name}'), normalize_title_block_date(raw_date)

        pcb_rev, pcb_date = title_block_meta(board)
        sch_rev, _ = title_block_meta(schematic)
        return cls(file, board, schematic, safe_component(file.stem, 'Project name'),
                   pcb_rev, sch_rev, data, variables, commit, pcb_date)

    @property
    def release_dir(self):
        return self.file.parent / 'Export' / f'{self.name}-{self.sch_revision}'

    def expand_path(self, value, base=None):
        lookup = dict(self.variables)
        text_vars = self.data.get('text_variables') if isinstance(self.data, dict) else None
        if isinstance(text_vars, dict):
            for key, val in text_vars.items():
                if val is not None:
                    lookup[str(key)] = str(val)
        for _ in range(10):
            expanded = re.sub(r'\$\{([^}]+)\}', lambda m: str(lookup.get(m[1], m[0])), value)
            if expanded == value:
                break
            value = expanded
        path = Path(value).expanduser()
        return path if path.is_absolute() else (base or self.file.parent) / path

    def worksheet(self, kind):
        section = 'pcbnew' if kind == 'pcb' else 'schematic'
        section_data = self.data.get(section)
        value = section_data.get('page_layout_descr_file', '') if isinstance(section_data, dict) else ''
        if not isinstance(value, str) or not value or value.startswith('kicad-embed://'):
            return None
        path = self.expand_path(value)
        if not path.is_file():
            raise ExportError(f'Drawing sheet not found: {path}')
        return path.resolve()
