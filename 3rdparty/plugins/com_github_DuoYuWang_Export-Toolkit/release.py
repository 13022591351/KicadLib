"""Editable release notes and checksums of final delivered files."""
import hashlib
from pathlib import Path
from datetime import datetime

from .config import last_check_label
from .errors import ExportError
from .fs_utils import atomic_write_text

NOTES_FILE = 'RELEASE_NOTES.md'
TEMP_PREFIX = '.release-notes-'
CHANGES = "\n## What's Changed\n"
CHECKSUMS = '\n## File Checksums — SHA-256\n'


def load_notes(directory):
    path = Path(directory) / NOTES_FILE
    if not path.exists():
        return ''
    return extract_notes(path.read_text(encoding='utf-8-sig'))


def extract_notes(text):
    """Extract only the What's Changed body; headers and checksums are regenerated."""
    head_idx = text.find(CHANGES)
    chk_idx = text.rfind(CHECKSUMS)
    if head_idx != -1 and chk_idx != -1 and head_idx + len(CHANGES) <= chk_idx:
        return text[head_idx + len(CHANGES):chk_idx].strip('\n')
    return text


def save_user_notes(directory, text):
    """The project file contains only user-maintained change text."""
    path = Path(directory) / NOTES_FILE
    if text and not text.endswith('\n'):
        text += '\n'
    atomic_write_text(path, text, prefix=TEMP_PREFIX)


def sha256(path, *, heartbeat=None):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            if heartbeat:
                heartbeat()
            digest.update(chunk)
    return digest.hexdigest()


def write_notes(directory, project, notes, version, kicad_version, last_check=None, *, heartbeat=None):
    """Write RELEASE_NOTES.md and return output metadata so callers compute SHA-256 once."""
    directory = Path(directory)
    lines = ['# Release Notes', '', f'- Project: {project.name}',
             f'- Schematic Revision: {project.sch_revision}', f'- PCB Revision: {project.pcb_revision}',
             f'- Generated At: {datetime.now().astimezone().isoformat(timespec="seconds")}',
             f'- Export-Toolkit: {version}', f'- KiCad: {kicad_version}',
             f'- Git Commit: {project.commit or "Unavailable"}',
             f'- {last_check_label(last_check)}',
             '', "## What's Changed", '',
             notes.rstrip(), '', '## File Checksums — SHA-256', '',
             '| File | SHA-256 |', '| --- | --- |']
    outputs = []
    for path in sorted(directory.iterdir()):
        if path.name == NOTES_FILE or path.name.startswith(TEMP_PREFIX):
            continue
        if path.is_file() and not path.is_symlink():
            digest = sha256(path, heartbeat=heartbeat)
            outputs.append({'name': path.name, 'bytes': path.stat().st_size, 'sha256': digest})
            escaped_name = path.name.replace('|', '\\|')
            lines.append(f'| {escaped_name} | `{digest}` |')
    (directory / NOTES_FILE).write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return outputs


def refresh_manifest(directory, *, heartbeat=None):
    """Atomically refresh delivered-file checksums, preserving all note text."""
    directory = Path(directory)
    path = directory / NOTES_FILE
    if directory.is_symlink() or path.is_symlink():
        raise ExportError('Refusing to refresh a symlinked release or manifest.')
    if not path.is_file():
        raise ExportError(f'Release manifest not found: {path}')
    original = path.read_text(encoding='utf-8-sig')
    if original.count(CHECKSUMS) != 1:
        raise ExportError('Release notes must contain exactly one Toolkit checksum section.')
    header = original.split(CHECKSUMS, 1)[0]
    lines = ['| File | SHA-256 |', '| --- | --- |']
    for item in sorted(directory.iterdir()):
        if item.name == NOTES_FILE or item.name.startswith(TEMP_PREFIX):
            continue
        # Check symlink BEFORE is_file() so broken or directory symlinks are rejected.
        if item.is_symlink():
            raise ExportError(f'Release artifact must not be a symlink: {item}')
        if item.is_file():
            name = item.name.replace('|', '\\|')
            lines.append(f'| {name} | `{sha256(item, heartbeat=heartbeat)}` |')
    save_user_notes(directory, header + CHECKSUMS + '\n' + '\n'.join(lines) + '\n')
