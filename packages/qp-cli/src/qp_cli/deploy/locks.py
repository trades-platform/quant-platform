"""OS-level advisory file locks (released by the OS when the holder dies; lock files are never deleted)."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

if sys.platform == "win32":
    import msvcrt

    def _try(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class LockTimeout(TimeoutError):
    pass


class FileLock:
    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    @classmethod
    def try_acquire(cls, path: Path) -> FileLock | None:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags, 0o600)
        if _try(fd):
            return cls(path, fd)
        os.close(fd)
        return None

    @classmethod
    def acquire(
        cls,
        path: Path,
        *,
        timeout_s: float | None = None,
        poll_s: float = 0.2,
        cancelled: Callable[[], bool] | None = None,
    ) -> FileLock:
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while True:
            lock = cls.try_acquire(path)
            if lock is not None:
                return lock
            if cancelled is not None and cancelled():
                raise LockTimeout(f"cancelled while waiting for {path.name}")
            if deadline is not None and time.monotonic() >= deadline:
                raise LockTimeout(f"timed out waiting for {path.name}")
            time.sleep(poll_s)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> FileLock:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.release()
