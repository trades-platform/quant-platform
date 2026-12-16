"""Peer run-state files under `<qp_home>/run/` (doc/06 §1.1-1.2).

- `exec.status.json` — written only by qp-exec (display-only "last known" state; never a cold-start input).
- `launch.json`    — launch attempts by whoever acts as the launcher (CLI here; qp-web uses the same shape).
- `web.json`       — the qp-web process launched by `qp up` (pid + creation time + port).

Liveness is always "PID + creation time"; nothing here ever deletes `<exec_db>.lock` or kills qp-exec.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from qp_cli.procs import is_alive

MAX_ATTEMPTS = 20
ExecLiveness = Literal["LIVE", "UNREACHABLE", "STOPPED_CLEAN", "NOT_RUNNING", "NEVER_STARTED"]


def wall_us() -> int:
    return time.time_ns() // 1000


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json_atomic(path: Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, sort_keys=True, separators=(",", ":"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


@dataclass(frozen=True, slots=True)
class ExecStatusFile:
    env: str | None
    execution_group: str | None
    db_id: str | None
    boot_seq: int | None
    pid: int | None
    proc_create_us: int | None
    ctl_addr: str | None
    lifecycle_state: str | None
    status_ver: int
    sampled_us: int

    @classmethod
    def load(cls, path: Path) -> ExecStatusFile | None:
        d = read_json(path)
        if d is None:
            return None

        def opt_int(key: str) -> int | None:
            v = d.get(key)
            return v if isinstance(v, int) and not isinstance(v, bool) else None

        def opt_str(key: str) -> str | None:
            v = d.get(key)
            return v if isinstance(v, str) else None

        return cls(
            env=opt_str("env"),
            execution_group=opt_str("execution_group"),
            db_id=opt_str("db_id"),
            boot_seq=opt_int("boot_seq"),
            pid=opt_int("pid"),
            proc_create_us=opt_int("proc_create_us"),
            ctl_addr=opt_str("ctl_addr"),
            lifecycle_state=opt_str("lifecycle_state"),
            status_ver=opt_int("status_ver") or 0,
            sampled_us=opt_int("sampled_us") or 0,
        )

    def process_alive(self) -> bool:
        return is_alive(self.pid, self.proc_create_us)


def classify_exec(status: ExecStatusFile | None, *, ctl_ok: bool) -> ExecLiveness:
    """Offline semantics (doc/06 §1.2): live only via qp-ctl; otherwise last-known from the status file."""
    if ctl_ok:
        return "LIVE"
    if status is None:
        return "NEVER_STARTED"
    if status.process_alive():
        return "UNREACHABLE"
    if status.lifecycle_state == "STOPPED_CLEAN":
        return "STOPPED_CLEAN"
    return "NOT_RUNNING"


def new_launch_key() -> str:
    return f"lk-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{secrets.token_hex(6)}"


class LaunchRecord:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> list[dict[str, Any]]:
        d = read_json(self.path)
        attempts = d.get("attempts") if d else None
        return [a for a in attempts if isinstance(a, dict)] if isinstance(attempts, list) else []

    def latest(self) -> dict[str, Any] | None:
        attempts = self.load()
        return attempts[-1] if attempts else None

    def append(self, attempt: dict[str, Any]) -> None:
        attempts = [*self.load(), attempt][-MAX_ATTEMPTS:]
        write_json_atomic(self.path, {"attempts": attempts})

    def update_latest(self, launch_key: str, **fields: Any) -> None:
        attempts = self.load()
        for a in reversed(attempts):
            if a.get("launch_key") == launch_key:
                a.update(fields)
                break
        write_json_atomic(self.path, {"attempts": attempts})


def attempt_in_progress(attempt: Mapping[str, Any] | None, status: ExecStatusFile | None) -> bool:
    """A spawned attempt whose process is alive but which has not yet produced a newer status file."""
    if attempt is None or attempt.get("result") != "SPAWNED":
        return False
    pid, create = attempt.get("pid"), attempt.get("proc_create_us")
    if not isinstance(pid, int) or not is_alive(pid, create if isinstance(create, int) else None):
        return False
    return status is None or status.pid != pid or status.ctl_addr is None
