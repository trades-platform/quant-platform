"""Offline semantics from <qp_home>/run/exec.status.json and run/launch.json (doc/06 §1.2, WEB-UI-ARCH-FINAL §5.1).

These files are only "last known, timestamped" display inputs; they never decide a cold start. Process liveness is
judged by (pid, creation time), never by pid alone; when it cannot be judged the answer is None (not "alive").
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qp_contracts.ids import HEX16_PATTERN

_HEX16 = re.compile(HEX16_PATTERN)
_CREATE_TOLERANCE_US = 2_000_000


@dataclass(frozen=True, slots=True)
class StatusFile:
    env: str
    execution_group: str
    db_id: str | None
    boot_seq: int | None
    pid: int | None
    proc_create_us: int | None
    ctl_addr: str | None
    lifecycle_state: str | None
    status_ver: int | None
    sampled_us: int | None


def _opt_int(raw: dict[str, Any], key: str) -> int | None:
    v = raw.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int | str):
        raise ValueError(key)
    return int(v)


def read_status(path: Path) -> StatusFile | None | str:
    """None when absent; the string "UNREADABLE" when present but not decodable (identity uncertain)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return "UNREADABLE"
    try:
        raw = json.loads(text)
        if not isinstance(raw, dict):
            return "UNREADABLE"
        db_id = raw.get("db_id")
        if db_id is not None and (not isinstance(db_id, str) or not _HEX16.fullmatch(db_id)):
            return "UNREADABLE"
        env, group = raw.get("env"), raw.get("execution_group")
        if not isinstance(env, str) or not isinstance(group, str):
            return "UNREADABLE"
        ctl_addr = raw.get("ctl_addr")
        state = raw.get("lifecycle_state")
        return StatusFile(
            env=env,
            execution_group=group,
            db_id=db_id,
            boot_seq=_opt_int(raw, "boot_seq"),
            pid=_opt_int(raw, "pid"),
            proc_create_us=_opt_int(raw, "proc_create_us"),
            ctl_addr=ctl_addr if isinstance(ctl_addr, str) else None,
            lifecycle_state=state if isinstance(state, str) else None,
            status_ver=_opt_int(raw, "status_ver"),
            sampled_us=_opt_int(raw, "sampled_us"),
        )
    except (ValueError, TypeError):
        return "UNREADABLE"


def _linux_create_us(pid: int) -> int | None:
    sysconf = getattr(os, "sysconf", None)  # POSIX-only
    if sysconf is None:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        btime = next(
            int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime ")
        )
    except (OSError, StopIteration, ValueError):
        return None
    fields = stat[stat.rindex(")") + 2 :].split()
    ticks = int(fields[19])
    hz = int(sysconf("SC_CLK_TCK"))
    return btime * 1_000_000 + ticks * 1_000_000 // hz


def kernel32_signatures() -> dict[str, tuple[tuple[Any, ...], Any]]:
    """Exact prototypes of every kernel32 call below: ctypes defaults to 32-bit `int`, truncating 64-bit HANDLEs."""
    from ctypes import wintypes

    handle, lpfiletime = wintypes.HANDLE, wintypes.LPFILETIME
    return {
        "OpenProcess": ((wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), handle),
        "GetProcessTimes": ((handle, lpfiletime, lpfiletime, lpfiletime, lpfiletime), wintypes.BOOL),
        "CloseHandle": ((handle,), wintypes.BOOL),
    }


def _windows_create_us(pid: int) -> int | None | bool:
    import ctypes
    from ctypes import wintypes

    if pid > 0xFFFFFFFF:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    for name, (argtypes, restype) in kernel32_signatures().items():
        fn = getattr(kernel32, name)
        fn.argtypes, fn.restype = list(argtypes), restype
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER (87): no such pid
        return False if ctypes.get_last_error() == 87 else None  # type: ignore[attr-defined,unused-ignore]
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return None
        ft = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return (ft - 116_444_736_000_000_000) // 10
    finally:
        kernel32.CloseHandle(handle)


def process_create_us(pid: int) -> int | None:
    """Creation time (epoch µs) of a live pid, or None when it cannot be read."""
    got = _windows_create_us(pid) if sys.platform == "win32" else _linux_create_us(pid)
    return None if got is None or isinstance(got, bool) else got


def process_alive(pid: int | None, create_us: int | None) -> bool | None:
    """True/False when (pid, creation time) can be checked; None when liveness cannot be established."""
    if pid is None or pid <= 0 or create_us is None:
        return None
    if sys.platform == "win32":
        got: int | None | bool = _windows_create_us(pid)
        if got is False:
            return False
    else:
        if not Path(f"/proc/{pid}").exists():
            return False if Path("/proc/self").exists() else None
        got = _linux_create_us(pid)
    if got is None or isinstance(got, bool):
        return None
    return abs(got - create_us) <= _CREATE_TOLERANCE_US


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


@dataclass(frozen=True, slots=True)
class Observed:
    """Inputs for the offline decision, gathered by the qp-exec link."""

    connected: bool
    responsive: bool
    attempted: bool
    connected_boot_seq: int | None
    connected_db_id: str | None
    last_welcome_boot_seq: int | None
    last_welcome_db_id: str | None
    launch_in_flight: bool


def resolve_exec(
    obs: Observed,
    expected_env: str,
    expected_group: str,
    expected_db_id: str | None,
    status: StatusFile | None | str,
) -> tuple[str, int | None, dict[str, Any] | None, str | None]:
    """Return (state, observed_boot_seq, last_known_payload_raw, start_reason)."""
    uncertain = status == "UNREADABLE"
    st = status if isinstance(status, StatusFile) else None
    ref_db = obs.connected_db_id or obs.last_welcome_db_id or expected_db_id or (st.db_id if st else None)
    if st is not None and (st.env != expected_env or st.execution_group != expected_group):
        uncertain = True
        st = None
    if st is not None and ref_db is not None and st.db_id is not None and st.db_id != ref_db:
        uncertain = True
        st = None
    if obs.connected_db_id and obs.last_welcome_db_id and obs.connected_db_id != obs.last_welcome_db_id:
        uncertain = True

    candidates = [b for b in (obs.connected_boot_seq, obs.last_welcome_boot_seq) if b is not None]
    if st is not None and st.boot_seq is not None and not uncertain:
        candidates.append(st.boot_seq)
    observed = max(candidates) if candidates else None

    alive = process_alive(st.pid, st.proc_create_us) if st is not None else None
    last_known: dict[str, Any] | None = None
    if st is not None:
        same_boot: bool | None = None
        if obs.last_welcome_boot_seq is not None:
            same_boot = st.boot_seq == obs.last_welcome_boot_seq
        last_known = {
            "env": st.env,
            "execution_group": st.execution_group,
            "db_id": st.db_id,
            "boot_seq": st.boot_seq,
            "pid": st.pid,
            "proc_create_us": st.proc_create_us,
            "lifecycle_state": st.lifecycle_state,
            "status_ver": st.status_ver,
            "sampled_us": st.sampled_us,
            "process_alive": alive,
            "same_boot_as_last_welcome": same_boot,
        }

    if obs.connected:
        state = "live" if obs.responsive else "unresponsive"
    elif not obs.attempted:
        state = "connecting"
    elif alive is True:
        state = "lost"
    elif (
        alive is False
        and st is not None
        and st.lifecycle_state == "STOPPED_CLEAN"
        and (last_known or {}).get("same_boot_as_last_welcome") in (True, None)
    ):
        state = "stopped_clean"
    else:
        state = "not_running"

    reason: str | None
    if state == "connecting":
        reason = "CONNECTING"
    elif state in ("live", "unresponsive"):
        reason = "EXEC_LIVE"
    elif state == "lost":
        reason = "EXEC_LOST"
    elif obs.launch_in_flight:
        reason = "LAUNCH_IN_FLIGHT"
    elif uncertain:
        reason = "IDENTITY_UNCERTAIN"
    else:
        reason = None
    if uncertain:
        observed = max((b for b in (obs.connected_boot_seq, obs.last_welcome_boot_seq) if b is not None), default=None)
    return state, observed, last_known, reason
