"""In-memory PCB font edits through KiCad; only explicit overrides are logged.

No schematic, project, worksheet or library text is rewritten by this action.
"""
import json
from pathlib import Path
import subprocess
from .errors import ExportError
from .process import run_process
from .workspace import project_lock


def list_installed_fonts(heartbeat=None):
    """Return sorted font families installed via fontconfig, with KiCad Font first."""
    families = {}
    try:
        result = run_process(['fc-list', '--format=%{family}\n'], text=True,
                             timeout=10, heartbeat=heartbeat)
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                for raw in line.split(','):
                    family = raw.strip()
                    if family:
                        families.setdefault(family.casefold(), family)
    except (OSError, subprocess.SubprocessError):
        pass
    ordered = ['KiCad Font']
    preferred = families.pop('sarasa fixed sc', None)
    if preferred:
        ordered.append(preferred)
    ordered.extend(sorted(families.values(), key=str.casefold))
    return ordered


def installed_font(name, heartbeat=None):
    name = name.strip()
    if not name or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name):
        raise ExportError('Enter a non-empty font family name without control characters.')
    if name.casefold() == 'kicad font':
        return 'KiCad Font'
    try:
        result = run_process(['fc-list', '--format=%{family}\n'], text=True,
                             timeout=15, heartbeat=heartbeat)
        result.check_returncode()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExportError(f'Cannot enumerate installed fonts (fontconfig/fc-list required): {exc}') from exc
    exact = set()
    canonical = {}
    for line in result.stdout.splitlines():
        for raw in line.split(','):
            family = raw.strip()
            if not family:
                continue
            exact.add(family)
            canonical.setdefault(family.casefold(), family)
    key = name.casefold()
    if key not in canonical:
        raise ExportError(f'Font is not installed: {name}. No PCB changes made.')
    return name if name in exact else canonical[key]


def text_items(board):
    """Include hidden fields, all layers, dimensions, barcodes and native table cells."""
    def visit(item, owner='Board'):
        if hasattr(item, 'SetFontProp'):
            yield item, owner
        if hasattr(item, 'Text') and callable(item.Text):
            try:
                embedded = item.Text()
            except TypeError:
                embedded = None
            if embedded is not None and embedded is not item and hasattr(embedded, 'SetFontProp'):
                yield embedded, owner + '/barcode'
        if hasattr(item, 'GetRowCount') and hasattr(item, 'GetColCount') and hasattr(item, 'GetCell'):
            rows = item.GetRowCount()
            cols = item.GetColCount()
            for r in range(rows):
                for c in range(cols):
                    cell = item.GetCell(r, c)
                    if cell is None:
                        continue
                    if not hasattr(cell, 'SetFontProp'):
                        raise ExportError('This KiCad Python build cannot edit table-cell fonts; '
                                          'no PCB fonts have been changed.')
                    yield from visit(cell, owner + '/table')
        elif hasattr(item, 'GetCells'):
            try:
                cells = list(item.GetCells())
            except TypeError as exc:
                raise ExportError('This KiCad Python build does not expose table cells; '
                                  'no PCB fonts have been changed.') from exc
            for cell in cells:
                if not hasattr(cell, 'SetFontProp'):
                    raise ExportError('This KiCad Python build cannot edit table-cell fonts; '
                                      'no PCB fonts have been changed.')
                yield from visit(cell, owner + '/table')
    for item in board.GetDrawings():
        yield from visit(item)
    for footprint in board.GetFootprints():
        owner = footprint.GetReference()
        for item in footprint.GetFields():
            yield from visit(item, owner)
        for item in footprint.GraphicalItems():
            yield from visit(item, owner)


def plan_fonts(board, name, replace_all=False):
    changes, details = [], []
    target = '' if name == 'KiCad Font' else name
    for item, owner in text_items(board):
        old = item.GetFontName()
        if (not old or replace_all) and old != target:
            changes.append((item, item.GetFontProp()))
            if old:
                details.append(dict(owner=owner, layer=board.GetLayerName(item.GetLayer()),
                                    text=item.GetText(), before=old, after=name))
    return changes, details


def restore_changes(changes):
    for item, previous in reversed(changes):
        item.SetFontProp(previous)


def apply_changes(changes, name):
    applied = []
    try:
        for item, previous in changes:
            item.SetFontProp(name)
            applied.append((item, previous))
    except BaseException:
        try:
            restore_changes(applied)
        except Exception:
            pass
        raise


def set_pcb_fonts(project, name, replace_all=False, *, editor_board=None,
                  log=print, heartbeat=None, persist=None):
    """Edit the current board, including existing unsaved edits; never save it.

    The GUI remains inside the native action-plugin Run() until its modal dialog
    closes, allowing KiCad to record the normal undo/modified state. Preferences
    may be cached, but no design, backup or report files are created here.
    """
    if editor_board is None:
        raise ExportError('PCB font changes require the current editor board.')
    if Path(editor_board.GetFileName()).resolve() != project.board.resolve():
        raise ExportError('The editor is not displaying the selected PCB.')
    name = installed_font(name, heartbeat)
    with project_lock(project.file):
        changes, details = plan_fonts(editor_board, name, replace_all)
        if heartbeat:
            heartbeat()
        if persist:
            persist()
        if not changes:
            return dict(changed=0, overwritten=0, changes=[], saved=False)
        # Apply as a single non-yielding operation, rolling back setters on error.
        apply_changes(changes, name)
        try:
            editor_board.SetModified()
        except BaseException:
            try:
                restore_changes(changes)
            except Exception:
                pass
            raise
        if details:
            log('\n'.join('Fonts: overwritten ' + json.dumps(row, ensure_ascii=False) for row in details))
        return dict(changed=len(changes), overwritten=len(details), changes=details, saved=False)
