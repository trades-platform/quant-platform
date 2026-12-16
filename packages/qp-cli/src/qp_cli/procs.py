"""Process identity (`pid` + creation time) and detached launches (doc/06 §1.1, §1.4).

A PID alone is never trusted: liveness is "a process with this PID exists *and* its creation time equals the
recorded one", so a reused PID never masquerades as the old qp-exec / qp-web / build job.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def kernel32_signatures() -> dict[str, tuple[tuple[Any, ...], Any]]:
    """Exact prototypes of every kernel32 call below: ctypes defaults to 32-bit `int`, truncating 64-bit HANDLEs."""
    handle, ok, lpfiletime = wintypes.HANDLE, wintypes.BOOL, wintypes.LPFILETIME
    return {
        "OpenProcess": ((wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), handle),
        "GetExitCodeProcess": ((handle, wintypes.LPDWORD), ok),
        "GetProcessTimes": ((handle, lpfiletime, lpfiletime, lpfiletime, lpfiletime), ok),
        "TerminateProcess": ((handle, wintypes.UINT), ok),
        "CloseHandle": ((handle,), ok),
        "GetCurrentProcess": ((), handle),
        "SetPriorityClass": ((handle, wintypes.DWORD), ok),
    }


def bind_signatures(lib: Any, table: dict[str, tuple[tuple[Any, ...], Any]]) -> Any:
    for name, (argtypes, restype) in table.items():
        fn = getattr(lib, name)
        fn.argtypes = list(argtypes)
        fn.restype = restype
    return lib


if sys.platform == "win32":
    _k32 = bind_signatures(ctypes.WinDLL("kernel32", use_last_error=True), kernel32_signatures())
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_TERMINATE = 0x0001
    _STILL_ACTIVE = 259
    _DETACHED_PROCESS = 0x00000008
    _CREATE_NEW_PROCESS_GROUP = 0x00000200
    _PROCESS_MODE_BACKGROUND_BEGIN = 0x00100000

    def _open(pid: int, access: int) -> int:
        if pid <= 0 or pid > 0xFFFFFFFF:
            return 0
        return int(_k32.OpenProcess(access, False, pid) or 0)

    def process_create_us(pid: int) -> int | None:
        handle = _open(pid, _PROCESS_QUERY_LIMITED_INFORMATION)
        if not handle:
            return None
        try:
            code = wintypes.DWORD()
            if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
                return None
            creation, exit_t, kernel, user = (wintypes.FILETIME() for _ in range(4))
            ok = _k32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel), ctypes.byref(user)
            )
            if not ok:
                return None
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return (ticks - 116_444_736_000_000_000) // 10
        finally:
            _k32.CloseHandle(handle)

    def process_exists(pid: int) -> bool:
        return process_create_us(pid) is not None

    def terminate_pid(pid: int) -> bool:
        handle = _open(pid, _PROCESS_TERMINATE)
        if not handle:
            return False
        try:
            return bool(_k32.TerminateProcess(handle, 1))
        finally:
            _k32.CloseHandle(handle)

    def lower_priority_background() -> None:
        _k32.SetPriorityClass(_k32.GetCurrentProcess(), _PROCESS_MODE_BACKGROUND_BEGIN)

    _DETACH_KW: dict[str, object] = {"creationflags": _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP}

else:
    import signal

    def process_create_us(pid: int) -> int | None:
        """Linux `/proc/<pid>/stat` start time + `btime` (same formula as qp_exec.app.job); None if unknown."""
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
            btime_line = next(
                ln for ln in Path("/proc/stat").read_text(encoding="ascii").splitlines() if ln.startswith("btime ")
            )
            fields = raw.rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return None
            ticks = int(fields[19])
            hz = os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, StopIteration):
            return None
        return int(btime_line.split()[1]) * 1_000_000 + ticks * 1_000_000 // hz

    def process_exists(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return process_create_us(pid) is not None or not Path("/proc").is_dir()

    def terminate_pid(pid: int) -> bool:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False
        return True

    def lower_priority_background() -> None:
        try:
            os.nice(10)
        except OSError:
            return

    _DETACH_KW = {"start_new_session": True}


def is_alive(pid: int | None, create_us: int | None) -> bool:
    """True only when `pid` exists and (if both are known) its creation time matches `create_us`."""
    if pid is None or pid <= 0 or not process_exists(pid):
        return False
    if create_us is None:
        return True
    actual = process_create_us(pid)
    if actual is None:
        return True
    # Linux clock-tick granularity is 10 ms; Windows FILETIME is exact. Allow one tick of rounding.
    return abs(actual - create_us) <= 10_000


def wait_gone(pid: int, create_us: int | None, timeout_s: float = 10.0, poll_s: float = 0.05) -> bool:
    """Poll until the exact recorded process instance is gone; works for non-child / detached PIDs on every OS."""
    deadline = time.monotonic() + timeout_s
    while is_alive(pid, create_us):
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)
    return True


def terminate_verified(pid: int, create_us: int | None) -> bool:
    """Terminate only the exact recorded process instance (never a reused PID)."""
    if create_us is None or not is_alive(pid, create_us):
        return False
    return terminate_pid(pid)


@dataclass(frozen=True, slots=True)
class Launched:
    pid: int
    create_us: int | None
    proc: subprocess.Popen[bytes]

    def release(self) -> None:
        """Stop tracking a detached child we will never wait for (no ResourceWarning; the OS reparents it)."""
        if self.proc.poll() is None:
            self.proc.returncode = 0


def spawn_detached(
    argv: Sequence[str],
    *,
    log_path: Path,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Launched:
    """Start `argv` detached from our console/session, inheriting no handles; output appends to `log_path`."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(  # noqa: S603 -- argv is built internally from absolute paths, never a shell
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=cwd,
            env=dict(env) if env is not None else None,
            close_fds=True,
            **_DETACH_KW,  # type: ignore[call-overload]
        )
    return Launched(proc.pid, process_create_us(proc.pid), proc)
