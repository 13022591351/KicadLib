"""Read-only Git summaries for the project's tracked working files."""
import json
import subprocess

from .process import run_process


def log_git_diff(directory, log=print, *, heartbeat=None):
    """Include staged and unstaged changes against HEAD, scoped to this project."""
    args = ['git', '-C', str(directory), '--no-pager', 'diff', '--numstat', '-z',
            '--no-renames', '--no-ext-diff', '--no-textconv', '--relative', 'HEAD', '--', '.']
    try:
        result = run_process(args, heartbeat=heartbeat, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f'Git diff unavailable: {exc}')
        return []
    if result.returncode:
        log('Git diff unavailable: no readable Git repository with a HEAD commit.')
        return []
    entries = []
    for row in result.stdout.split(b'\0'):
        if not row:
            continue
        parts = row.split(b'\t', 2)
        if len(parts) != 3:
            continue
        added, deleted, name = parts
        try:
            added_count = None if added == b'-' else int(added)
            deleted_count = None if deleted == b'-' else int(deleted)
        except ValueError:
            continue
        entries.append({
            'file': name.decode('utf-8', errors='replace'),
            'added': added_count,
            'deleted': deleted_count,
        })
    log('Git diff against HEAD (tracked files in this project, staged and unstaged):')
    if not entries:
        log('No tracked file changes.')
    for entry in entries:
        name = json.dumps(entry['file'], ensure_ascii=False)
        counts = ('binary' if entry['added'] is None else
                  f'+{entry["added"]}  -{entry["deleted"]}')
        log(f'  {name}  {counts}')
    return entries
