"""An atomic file write and a non-blocking OS file lock.

``write_atomic`` publishes a whole file at once: a reader sees the old file or the new
one, and the new bytes are on disk (fsync) before the file takes its name. The paid-task
runtime keeps its outcomes this way (``human_emulator/tasks/abandoned.py``), and the
providers write their clients' configs and their state this way (``supervisor.py``).

``try_lock`` takes an exclusive lock on a file or answers None at once when another
process holds it: a solver slot (``human_emulator/tasks/slots.py``) or one Hub per state
folder (``vpn_hub/runtime.py``). The lock ends when the returned file is closed or its
process dies. Windows locks the file's first byte, so the file gets one when empty.
"""
import errno
import os
from pathlib import Path
import tempfile


def write_atomic(path, data, *, mode=None):
    """Write ``data`` (bytes, or text as UTF-8) to ``path`` atomically, making its folder
    if needed, ``mode`` its permissions when given. A failed write leaves the old file
    and no temporary one."""
    path = Path(path)
    raw = data if isinstance(data, bytes) else data.encode('utf-8')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.snapshot-', delete=False) as output:
            temporary = output.name
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def try_lock(path):
    """The open lock file at ``path``, locked for this process; None when another holds it."""
    handle = open(path, 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt

            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b'\0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return None
        raise
    except BaseException:
        handle.close()
        raise
