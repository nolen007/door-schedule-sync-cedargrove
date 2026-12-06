"""Per-door mutation locks, shared across processes.

Everything that changes a door's UniFi state or management (manage,
unmanage, delete, the door check that sets or ends unlocks, and the
`release-all` CLI) holds that door's lock, so a check that is already
running can't unlock a door after the admin unmanaged it. The check
re-reads the door after taking the lock.

Each lock is a thread lock plus an exclusive flock() on a file in the data
directory's `locks/` folder, so a CLI command run with `docker compose exec`
(another process) waits for the web app and vice versa. The data directory
lives on one host (SQLite), so file locks cover every process that can
write. Re-entrant within a thread, so a route holding the lock can call
helpers that take it too.

`instance_guard()` keeps a second copy of the web app (and its scheduler)
from starting against the same data directory.
"""

import fcntl
import os
import threading

from . import bootstrap


class ProcessLock:
    def __init__(self, name: str):
        self.name = name
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._file = None

    def acquire(self) -> bool:
        self._thread_lock.acquire()
        try:
            if self._depth == 0:
                path = _lock_path(self.name)
                if path:
                    handle = open(path, "a+")
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX)
                    except BaseException:
                        handle.close()
                        raise
                    self._file = handle
            self._depth += 1
            return True
        except BaseException:
            self._thread_lock.release()
            raise

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0 and self._file is not None:
            handle, self._file = self._file, None
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                handle.close()
        self._thread_lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def _lock_path(name: str) -> str | None:
    if not bootstrap.state.data_dir:
        return None
    folder = os.path.join(bootstrap.state.data_dir, "locks")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return os.path.join(folder, f"{name}.lock")


_guard = threading.Lock()
_locks: dict[int, ProcessLock] = {}


def door_lock(door_id: int) -> ProcessLock:
    with _guard:
        lock = _locks.get(door_id)
        if lock is None:
            lock = _locks[door_id] = ProcessLock(f"door-{int(door_id)}")
        return lock


class AlreadyRunning(RuntimeError):
    pass


def instance_guard():
    """Take the data directory's instance lock for this process's lifetime.
    Returns the open file (keep a reference); raises AlreadyRunning if
    another web app instance holds it."""
    handle = open(_lock_path("instance"), "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise AlreadyRunning(
            f"Another copy of Door Schedule Sync is already running with the data directory "
            f"{bootstrap.state.data_dir}. Run only one copy per data directory."
        ) from None
    return handle
