"""Supply Git values to native plotting without changing source drawing sheets."""
import base64
import ctypes
import ctypes.util
from pathlib import Path
import re
from functools import lru_cache

from .errors import ExportError
from .project import child, children, read_sections

VCS_ALIASES = {'VCSHASH': 'EXPORT_TOOLKIT_VCS_HASH',
               'VCSSHORTHASH': 'EXPORT_TOOLKIT_VCS_ID'}
MAX_WORKSHEET_BYTES = 64 * 1024 * 1024
ZSTD_CANDIDATES = ('libzstd.so.1', 'libzstd.so', 'libzstd.1.dylib', 'libzstd.dylib')


def _escape_sexpr_string(value):
    """Escape a string for KiCad S-expression double-quoted literals (no \\uXXXX)."""
    text = str(value).replace('\x00', '')
    return (text.replace('\\', '\\\\')
                .replace('"', '\\"')
                .replace('\r', '\\r')
                .replace('\n', '\\n')
                .replace('\t', '\\t'))


def _is_legacy_worksheet(contents):
    return bool(re.match(r'\s*\(\s*page_layout\b', contents))


@lru_cache(maxsize=1)
def zstd_library():
    """Use the system library that decodes KiCad's embedded drawing sheets."""
    candidates = []
    found = ctypes.util.find_library('zstd')
    if found:
        candidates.append(found)
    for name in ZSTD_CANDIDATES:
        if name not in candidates:
            candidates.append(name)
    last_error = None
    for name in candidates:
        try:
            library = ctypes.CDLL(name)
            library.ZSTD_getFrameContentSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            library.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
            library.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                                                ctypes.c_void_p, ctypes.c_size_t]
            library.ZSTD_decompress.restype = ctypes.c_size_t
            library.ZSTD_isError.argtypes = [ctypes.c_size_t]
            library.ZSTD_isError.restype = ctypes.c_uint
            return library
        except (OSError, AttributeError) as exc:
            last_error = exc
    if last_error is None:
        raise ExportError('Missing system libzstd, required for embedded KiCad drawing sheets.')
    raise ExportError(f'Cannot load system libzstd: {last_error}') from last_error


def embedded_worksheet(source, name, heartbeat=None):
    sections = read_sections(source, 'embedded_files', heartbeat=heartbeat)
    matches = []
    for files in sections:
        for item in children(files, 'file'):
            name_node = child(item, 'name', [])
            if len(name_node) < 2 or name_node[1] != name:
                continue
            type_node = child(item, 'type', [])
            if len(type_node) >= 2 and type_node[1] != 'worksheet':
                continue
            matches.append(item)
    if len(matches) != 1:
        raise ExportError(f'Embedded drawing sheet {name!r} not found uniquely in {source.name}.')
    data_node = child(matches[0], 'data', [])
    if len(data_node) < 2:
        raise ExportError(f'Embedded drawing sheet has no data payload: {name}')
    encoded = ''.join(part for part in data_node[1:] if isinstance(part, str)).replace('|', '')
    try:
        compressed = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise ExportError(f'Invalid embedded drawing sheet encoding: {name}') from exc
    library = zstd_library()
    source_buffer = ctypes.create_string_buffer(compressed)
    size = library.ZSTD_getFrameContentSize(source_buffer, len(compressed))
    # UNKNOWN/ERROR are unsigned values above the limit. Reject them before
    # allocating, as KiCad itself does for embedded files with unknown sizes.
    if not 0 < size <= MAX_WORKSHEET_BYTES:
        raise ExportError(f'Embedded drawing sheet has an invalid or excessive decoded size: {name}')
    destination = ctypes.create_string_buffer(size)
    written = library.ZSTD_decompress(destination, size, source_buffer, len(compressed))
    if library.ZSTD_isError(written) or written != size:
        raise ExportError(f'Cannot decompress embedded drawing sheet: {name}')
    return destination.raw[:written]


def _rewrite_worksheet_tokens(contents, project):
    updated = contents
    for builtin, alias in VCS_ALIASES.items():
        updated = updated.replace(('${' + builtin + '}').encode(), ('${' + alias + '}').encode())
    # KiCad 10 CLI rejects --define-var values containing '='; bake PROJECTNAME
    # directly into the staged worksheet copy when the project name contains '='.
    project_name = project.variables.get('PROJECTNAME', '')
    if '=' in project_name:
        escaped = _escape_sexpr_string(project_name).encode('utf-8')
        updated = updated.replace(b'${PROJECTNAME}', escaped)
    return updated


def prepare_worksheet(project, kind, work, *, heartbeat=None):
    """Keep the drawing intact, replacing only reserved VCS variable names."""
    section = 'pcbnew' if kind == 'pcb' else 'schematic'
    proj_data = project.data if isinstance(getattr(project, 'data', None), dict) else {}
    sec_data = proj_data.get(section)
    raw_val = sec_data.get('page_layout_descr_file', '') if isinstance(sec_data, dict) else ''
    value = raw_val if isinstance(raw_val, str) else ''
    if not value:
        return None
    original = project.worksheet(kind)
    if original is None:
        source = project.board if kind == 'pcb' else project.schematic
        contents = embedded_worksheet(source, value.removeprefix('kicad-embed://'), heartbeat=heartbeat)
    else:
        contents = original.read_bytes()
    updated = _rewrite_worksheet_tokens(contents, project)
    if updated == contents:
        # Let KiCad load the original external/embedded worksheet when it has
        # no rewritten tokens. No export copy is needed in that case.
        return original
    directory = work / 'drawing-sheets'
    directory.mkdir(exist_ok=True)
    destination = directory / f'{kind}.kicad_wks'
    destination.write_bytes(updated)
    return destination


def document_worksheet(project, work, executable, *, heartbeat=None):
    """Resolve an explicit PCB worksheet so all assembled pages share totals."""
    proj_data = project.data if isinstance(getattr(project, 'data', None), dict) else {}
    pcb_data = proj_data.get('pcbnew')
    raw_val = pcb_data.get('page_layout_descr_file', '') if isinstance(pcb_data, dict) else ''
    value = raw_val if isinstance(raw_val, str) else ''
    raw_bytes = None
    if value:
        original = project.worksheet('pcb')
        if original is None:
            raw_bytes = embedded_worksheet(
                project.board, value.removeprefix('kicad-embed://'), heartbeat=heartbeat)
        else:
            raw_bytes = original.read_bytes()
    else:
        candidates = []
        for key in ('KICAD10_TEMPLATE_DIR', 'KICAD_TEMPLATE_DIR'):
            if project.variables.get(key):
                candidates.append(Path(project.variables[key]).expanduser())
        candidates.extend([
            Path(executable).resolve().parent.parent / 'share/kicad/template',
            Path(executable).resolve().parent.parent / 'SharedSupport/template',
            Path('/usr/share/kicad/template'),
            Path('/usr/local/share/kicad/template'),
        ])
        default = next((p / 'pagelayout_default.kicad_wks' for p in candidates
                        if (p / 'pagelayout_default.kicad_wks').is_file()), None)
        if default is None:
            raise ExportError('Cannot locate KiCad default drawing sheet. '
                              'Select a .kicad_wks drawing sheet in the project page settings.')
        raw_bytes = default.read_bytes()
    updated = _rewrite_worksheet_tokens(raw_bytes, project)
    try:
        return updated.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ExportError(f'Drawing sheet is not valid UTF-8: {exc}') from exc


def numbered_worksheet(contents, work, total, page=None, *, comment1=None, revision=None):
    """Set the document total, and continuation-page numbers for drill maps."""
    legacy = _is_legacy_worksheet(contents)
    if page is not None and page > 1:
        # Every map is a separate native export, but a continuation sheet in
        # the assembled PDF. Respect first-page-only worksheet decorations.
        contents = re.sub(r'\(\s*option\s+notonpage1\s*\)', '', contents)
        contents = re.sub(r'\(\s*option\s+page1only\s*\)', '(option notonpage1)', contents)

    substitutions = {'${##}': str(total)}
    if page is not None:
        substitutions['${#}'] = str(page)
    if comment1 is not None:
        substitutions['${COMMENT1}'] = _escape_sexpr_string(comment1)
    if revision is not None:
        substitutions['${REVISION}'] = _escape_sexpr_string(revision)

    if legacy:
        # Legacy (page_layout ...) format supports % tokens; %% is an escaped literal %.
        substitutions['%%'] = '%%'
        substitutions['%N'] = str(total)
        if page is not None:
            substitutions['%S'] = str(page)
        if comment1 is not None:
            substitutions['%C0'] = _escape_sexpr_string(comment1).replace('%', '%%')
        if revision is not None:
            substitutions['%R'] = _escape_sexpr_string(revision).replace('%', '%%')

    # Substitute in a single pass so tokens inside user values cannot re-expand
    # and legacy %% escapes are never split.
    pattern = re.compile('|'.join(re.escape(token) for token in substitutions))
    contents = pattern.sub(lambda match: substitutions[match[0]], contents)

    directory = work / 'drawing-sheets'
    directory.mkdir(exist_ok=True)
    path = directory / f'pcb-document-{page or "layers"}.kicad_wks'
    path.write_text(contents, encoding='utf-8')
    return path
