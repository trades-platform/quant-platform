"""Exclusive `<exec_db>.lock` process fence (doc/04 §1.1).

POSIX uses `fcntl.flock(LOCK_EX | LOCK_NB)`; Windows uses `msvcrt.locking(LK_NBLCK)`. Both are paired with
an in-process registry so a second acquisition inside the same interpreter is refused as well.

The lockfile is never deleted, truncated or replaced -- not on release, not on "stale" detection. Any
failure to obtain or validate the lock is a B5 boot refusal (`LockConflictError`).
"""

from __future__ import annotations

import os
import stat
import sys
import threading
from pathlib import Path
from types import TracebackType

from qp_exec.journal.errors import LockConflictError

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


_REGISTRY_GUARD = threading.Lock()
_HELD_IN_PROCESS: set[str] = set()


def lock_path_for(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".lock")


def _registry_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _open_lockfile(path: Path) -> int:
    if path.is_symlink():
        raise LockConflictError(f"lockfile {path} is a symlink; refusing to follow it")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise LockConflictError(f"cannot open lockfile {path}: {exc}") from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise LockConflictError(f"lockfile {path} is not a regular file")
    return fd


def _same_file(fd: int, path: Path) -> bool:
    try:
        on_disk = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    held = os.fstat(fd)
    return (held.st_dev, held.st_ino) == (on_disk.st_dev, on_disk.st_ino)


class ExecDbLock:
    """Held exclusive lock; release only unlocks and closes the descriptor."""

    def __init__(self, path: Path, fd: int, key: str) -> None:
        self._path = path
        self._fd: int | None = fd
        self._key = key

    @property
    def path(self) -> Path:
        return self._path

    @property
    def held(self) -> bool:
        return self._fd is not None

    @classmethod
    def acquire(cls, db_path: Path) -> ExecDbLock:
        path = lock_path_for(db_path)
        if not path.parent.is_dir():
            raise LockConflictError(f"lock directory {path.parent} does not exist")
        key = _registry_key(path)
        with _REGISTRY_GUARD:
            if key in _HELD_IN_PROCESS:
                raise LockConflictError(f"{path} is already held by this process")
            fd = _open_lockfile(path)
            try:
                _try_lock(fd)
            except OSError as exc:
                os.close(fd)
                raise LockConflictError(f"{path} is held by another process: {exc}") from exc
            if not _same_file(fd, path):
                _unlock(fd)
                os.close(fd)
                raise LockConflictError(f"lockfile {path} was replaced while acquiring")
            _HELD_IN_PROCESS.add(key)
        return cls(path, fd, key)

    def verify(self) -> None:
        """Re-check that the descriptor still guards the on-disk lockfile (identity fencing)."""
        if self._fd is None or not _same_file(self._fd, self._path):
            raise LockConflictError(f"lockfile {self._path} identity changed or lock not held")

    def release(self) -> None:
        with _REGISTRY_GUARD:
            fd, self._fd = self._fd, None
            if fd is None:
                return
            try:
                _unlock(fd)
            finally:
                os.close(fd)
                _HELD_IN_PROCESS.discard(self._key)

    def __enter__(self) -> ExecDbLock:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
