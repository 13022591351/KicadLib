"""Shared atomic file I/O and read-only-safe directory cleanup utilities."""
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

from .errors import ExportError


def _current_umask():
    """Read current process umask without mutating process-global state when /proc is available."""
    try:
        status = Path('/proc/self/status').read_text(encoding='ascii', errors='replace')
        for line in status.splitlines():
            if line.startswith('Umask:'):
                return int(line.split(':', 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass
    mask = os.umask(0o022)
    os.umask(mask)
    return mask


def file_mode(existing_path=None):
    """Preserve existing file permissions, or derive default mode from current umask."""
    if existing_path is not None and existing_path.exists():
        return existing_path.stat().st_mode & 0o777
    return 0o666 & ~_current_umask()


def atomic_write_bytes(path, data, *, prefix=None, suffix='', reject_symlink=True):
    """Write bytes atomically with fsync and umask/existing-file permission preservation."""
    path = Path(path)
    if reject_symlink and path.is_symlink():
        raise ExportError(f'Refusing to write through a symlink: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = file_mode(path if path.exists() else None)
    tmp_prefix = prefix if prefix is not None else f'.{path.name}.'
    fd, tmp = tempfile.mkstemp(prefix=tmp_prefix, suffix=suffix, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def atomic_write_text(path, text, *, prefix=None, suffix='', encoding='utf-8', reject_symlink=True):
    """Write UTF-8 text atomically with fsync and preserved permissions."""
    atomic_write_bytes(
        path,
        text.encode(encoding),
        prefix=prefix,
        suffix=suffix,
        reject_symlink=reject_symlink,
    )


def _handle_readonly(func, path, _exc):
    """Make read-only files/directories removable (never following symlinks)."""
    target = Path(path)
    parent = target.parent
    try:
        if parent.exists() and not parent.is_symlink():
            parent.chmod(parent.stat().st_mode | stat.S_IRWXU)
    except OSError:
        pass
    try:
        if not target.is_symlink() and target.exists():
            mode = target.stat().st_mode
            target.chmod(mode | (stat.S_IRWXU if stat.S_ISDIR(mode) else stat.S_IWUSR | stat.S_IRUSR))
    except OSError:
        pass
    func(path)


def safe_rmtree(path):
    """Remove a directory tree even when copied subtrees contain read-only entries."""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_readonly)
    else:
        shutil.rmtree(path, onerror=_handle_readonly)


def require_file(path):
    path = Path(path)
    if not path.is_file() or not path.stat().st_size:
        raise ExportError(f'KiCad did not produce a non-empty output: {path}')
