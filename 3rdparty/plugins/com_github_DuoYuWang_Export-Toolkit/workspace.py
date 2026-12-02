"""Project-specific temporary outputs; callers hold the project export lock."""
import fcntl
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .errors import ExportError
from .fs_utils import safe_rmtree


@contextmanager
def project_lock(project_file):
    """Protect configuration writes as well as checks and export publication."""
    output = Path(project_file).resolve().parent / 'Export'
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ExportError(f'Export directory must be a directory, not a file or symlink: {output}')
    output.mkdir(exist_ok=True)
    lock_path = output / '.export-toolkit.lock'
    if lock_path.is_symlink():
        raise ExportError(f'Lock file must not be a symlink: {lock_path}')
    flags = os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(str(lock_path), flags, 0o644)
    except OSError as exc:
        raise ExportError(f'Cannot open project lock file {lock_path}: {exc}') from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ExportError(f'Lock path must be a regular file: {lock_path}')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ExportError('Another Export-Toolkit job is running for this project.') from exc
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, 'a') as _lock:
        yield output


@contextmanager
def project_workspace(project_file, log=print):
    with project_lock(project_file) as output:
        with export_workspace(project_file, output, log) as work:
            yield work


def workspace_name(project_file):
    return f'Export-Toolkit-{Path(project_file).stem}-work'


@contextmanager
def export_workspace(project_file, output, log=print):
    """Clean this project's interrupted runs, then create a fresh output directory."""
    directory = output / workspace_name(project_file)
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ExportError(f'Work directory must be a directory, not a symlink: {directory}')
    if directory.exists():
        log(f'Removing output from an interrupted job: {directory}')
        safe_rmtree(directory)
    directory.mkdir()
    try:
        yield directory
    finally:
        try:
            safe_rmtree(directory)
        except (OSError, KeyboardInterrupt) as exc:
            # Cleanup must not undo a committed success or mask the original
            # export/cancellation exception. The next run retries this cleanup.
            log(f'WARNING: Temporary export files retained at {directory}: {exc}')


__all__ = ['export_workspace', 'project_lock', 'project_workspace', 'safe_rmtree', 'workspace_name']
