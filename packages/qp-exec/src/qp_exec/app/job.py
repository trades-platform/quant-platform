"""Process-tree root guards: refuse an outer Job, own a KILL_ON_JOB_CLOSE Job (doc/06 §1.1, doc/03 §1).

Windows: `IsProcessInJob` must be false (we are never launched inside someone else's Job), then qp-exec creates its
own Job with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` and assigns itself, so `qp-data` and every strategy-host child inherit
it and die with qp-exec. POSIX has no Job objects: the guard is a no-op and children are reaped explicitly.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any


class OuterJobError(RuntimeError):
    """qp-exec was started inside a foreign Job object (refuse to run as the process-tree root)."""


def kernel32_signatures() -> dict[str, tuple[tuple[Any, ...], Any]]:
    """Exact prototypes of every kernel32 call below: ctypes defaults to 32-bit `int`, truncating 64-bit HANDLEs."""
    handle, ok, lpfiletime = wintypes.HANDLE, wintypes.BOOL, wintypes.LPFILETIME
    return {
        "GetCurrentProcess": ((), handle),
        "IsProcessInJob": ((handle, handle, ctypes.POINTER(wintypes.BOOL)), ok),
        "CreateJobObjectW": ((wintypes.LPVOID, wintypes.LPCWSTR), handle),
        "SetInformationJobObject": ((handle, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD), ok),
        "AssignProcessToJobObject": ((handle, handle), ok),
        "CloseHandle": ((handle,), ok),
        "GetProcessTimes": ((handle, lpfiletime, lpfiletime, lpfiletime, lpfiletime), ok),
    }


def bind_signatures(lib: Any, table: dict[str, tuple[tuple[Any, ...], Any]]) -> Any:
    for name, (argtypes, restype) in table.items():
        fn = getattr(lib, name)
        fn.argtypes = list(argtypes)
        fn.restype = restype
    return lib


if sys.platform == "win32":
    _k32 = bind_signatures(ctypes.WinDLL("kernel32", use_last_error=True), kernel32_signatures())
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimit),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def in_outer_job() -> bool:
        result = wintypes.BOOL(False)
        if not _k32.IsProcessInJob(_k32.GetCurrentProcess(), None, ctypes.byref(result)):
            raise OSError(ctypes.get_last_error(), "IsProcessInJob failed")
        return bool(result.value)

    def _create_kill_on_close_job() -> int:
        handle = _k32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _k32.SetInformationJobObject(
            handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok or not _k32.AssignProcessToJobObject(handle, _k32.GetCurrentProcess()):
            err = ctypes.get_last_error()
            _k32.CloseHandle(handle)
            raise OSError(err, "configuring the qp-exec Job object failed")
        return int(handle)

    def _close_handle(handle: int) -> None:
        _k32.CloseHandle(handle)

    def process_create_us() -> int | None:
        creation, exit_t, kernel, user = (wintypes.FILETIME() for _ in range(4))
        ok = _k32.GetProcessTimes(
            _k32.GetCurrentProcess(),
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel),
            ctypes.byref(user),
        )
        if not ok:
            return None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        return (ticks - 116_444_736_000_000_000) // 10
else:

    def in_outer_job() -> bool:
        return False

    def _create_kill_on_close_job() -> int:
        return 0

    def _close_handle(handle: int) -> None:
        return None

    def process_create_us() -> int | None:
        """Linux: `/proc/self/stat` start time (clock ticks since boot) + `btime`; None elsewhere."""
        try:
            stat = Path("/proc/self/stat").read_text(encoding="ascii")
            btime_line = next(
                ln for ln in Path("/proc/stat").read_text(encoding="ascii").splitlines() if ln.startswith("btime ")
            )
            ticks = int(stat.rsplit(")", 1)[1].split()[19])
            hz = os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, StopIteration):
            return None
        return int(btime_line.split()[1]) * 1_000_000 + ticks * 1_000_000 // hz


class JobGuard:
    """Holds qp-exec's own KILL_ON_JOB_CLOSE Job handle for the whole lifetime of the process tree."""

    def __init__(self, handle: int) -> None:
        self._handle = handle

    @property
    def active(self) -> bool:
        return self._handle != 0

    @classmethod
    def establish(cls, *, refuse_outer: bool = True) -> JobGuard:
        if refuse_outer and in_outer_job():
            raise OuterJobError("qp exec run must not start inside an outer Job object")
        return cls(_create_kill_on_close_job())

    def release(self) -> None:
        """Close the Job handle. On Windows this kills every process still in the Job, qp-exec included."""
        if self._handle:
            _close_handle(self._handle)
            self._handle = 0
