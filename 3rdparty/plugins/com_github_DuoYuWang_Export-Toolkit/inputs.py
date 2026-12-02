"""Read-only fingerprints of design inputs; reject mixed-version releases."""
import os
from pathlib import Path

from .errors import ExportError, ExportCancelled
from .project import read_sections, children
from .release import sha256

SUFFIXES = {'.kicad_pcb', '.kicad_pro', '.kicad_sch', '.kicad_dru', '.kicad_prl'}


def input_paths(project, heartbeat=None, *, strict=True):
    paths = {project.file, project.board, project.schematic}
    for directory, folders, files in os.walk(project.file.parent):
        if heartbeat:
            heartbeat()
        folders[:] = [name for name in folders if name not in ('Export', '.git')]
        paths.update(Path(directory) / name for name in files
                     if Path(name).suffix in SUFFIXES and not name.startswith('_autosave-'))
    # KiCad can create/update/remove autosave siblings while exporting even
    # when the saved design is unchanged. They are not exporter inputs. Filter
    # only directory discovery: explicitly selected or referenced inputs below
    # must remain guarded even if their names happen to use this prefix.
    paths.update(project.file.parent / name for name in
                 ('export-toolkit-options.json', 'RELEASE_NOTES.md'))
    viewer2_cfg = project.board.parent / 'viewer2-config.json'
    if viewer2_cfg.is_file():
        paths.add(viewer2_cfg)
    # Follow external hierarchical sheets too, with cycle detection. The
    # project remains the base for KIPRJMOD; plain relative paths follow sheets.
    pending = [(project.schematic, None, None)]
    visited = set()
    while pending:
        raw_sheet, parent_name, raw_ref = pending.pop()
        schematic = raw_sheet.resolve()
        if schematic in visited:
            continue
        visited.add(schematic)
        paths.add(schematic)
        if not schematic.is_file():
            if strict:
                origin = f' referenced in {parent_name}' if parent_name else ''
                label = f' ({raw_ref!r})' if raw_ref is not None else ''
                raise ExportError(f'Schematic sheet not found{origin}{label}: {schematic}')
            continue
        for sheet in read_sections(schematic, 'sheet', heartbeat):
            for prop in children(sheet, 'property'):
                if len(prop) > 2 and isinstance(prop[1], str) and prop[1].lower() == 'sheetfile':
                    sheet_ref = prop[2] if isinstance(prop[2], str) else ''
                    if not sheet_ref.strip():
                        if strict:
                            raise ExportError(f'Empty Sheetfile property in {schematic.name}')
                        continue
                    target = project.expand_path(sheet_ref, schematic.parent)
                    pending.append((target, schematic.name, sheet_ref))
    for kind in ('pcb', 'sch'):
        try:
            worksheet = project.worksheet(kind)
        except ExportError:
            if strict:
                raise
            worksheet = None
        if worksheet is not None:
            paths.add(worksheet)
    return sorted({p.resolve() for p in paths})


def fingerprint(project, heartbeat=None):
    result = {}
    for path in input_paths(project, heartbeat):
        if heartbeat:
            heartbeat()
        result[str(path)] = sha256(path) if path.is_file() else None
    return result


class InputGuard:
    def __init__(self, project, heartbeat=None):
        self.project = project
        self.heartbeat = heartbeat
        self.before = fingerprint(project, heartbeat)

    def verify(self):
        try:
            after = fingerprint(self.project, self.heartbeat)
        except ExportCancelled:
            raise
        except (OSError, ValueError, ExportError) as exc:
            raise ExportError(f'Cannot verify source inputs; release not published: {exc}') from exc
        changed = [path for path in sorted(self.before.keys() | after.keys())
                   if path not in self.before or path not in after
                   or self.before.get(path) != after.get(path)]
        if changed:
            raise ExportError('Source inputs changed during export; release not published. '
                              'Save the design and rerun export:\n' + '\n'.join(changed))
