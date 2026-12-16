"""On-disk deploy job state: `<qp_home>/jobs/<job_id>/state.json` + `log.txt` (doc/06 §5.2).

The tool (not qp-web) owns the state; callers only read it or drop a `cancel` marker. A job still marked
RUNNING whose recorded process (PID + creation time) is gone reads back as `ABANDONED`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from qp_cli.procs import is_alive, process_create_us

JobStateName = Literal["RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "ABANDONED"]
TERMINAL: frozenset[str] = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _wall_us() -> int:
    return time.time_ns() // 1000


def new_job_id() -> str:
    return f"j{time.strftime('%Y%m%d%H%M%S', time.gmtime())}-{secrets.token_hex(4)}"


def job_dir(home: Path, job_id: str) -> Path:
    if JOB_ID_RE.match(job_id) is None:
        raise ValueError(f"invalid job id {job_id!r}")
    return home / "jobs" / job_id


def _write_json_atomic(path: Path, obj: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


class JobRecorder:
    def __init__(
        self,
        home: Path,
        job_id: str,
        kind: str,
        *,
        clock: Callable[[], int] = _wall_us,
        min_interval_s: float = 0.5,
    ) -> None:
        self.dir = job_dir(home, job_id)
        self.dir.mkdir(parents=True, exist_ok=False)
        self._clock = clock
        self._min_interval = min_interval_s
        self._last_write = 0.0
        pid = os.getpid()
        self.state: dict[str, Any] = {
            "job_id": job_id,
            "kind": kind,
            "state": "RUNNING",
            "stage": None,
            "stages_done": [],
            "progress": None,
            "pid": pid,
            "proc_create_us": process_create_us(pid),
            "started_us": clock(),
            "updated_us": clock(),
            "result": None,
            "error": None,
        }
        self._write(force=True)

    @property
    def job_id(self) -> str:
        return str(self.state["job_id"])

    def _write(self, *, force: bool) -> None:
        now = time.monotonic()
        if not force and now - self._last_write < self._min_interval:
            return
        wait = self._min_interval - (now - self._last_write)
        if force and wait > 0 and self.state["state"] == "RUNNING":
            time.sleep(wait)
        self.state["updated_us"] = self._clock()
        _write_json_atomic(self.dir / "state.json", self.state)
        self._last_write = time.monotonic()

    def log(self, msg: str) -> None:
        with open(self.dir / "log.txt", "a", encoding="utf-8") as fh:
            fh.write(f"{self._clock()} {msg}\n")

    def stage(self, name: str) -> None:
        prev = self.state["stage"]
        if prev is not None:
            self.state["stages_done"].append(prev)
        self.state["stage"] = name
        self.log(f"stage {name}")
        self._write(force=True)

    def progress(self, detail: str) -> None:
        self.state["progress"] = detail
        self._write(force=False)

    def set(self, **fields: Any) -> None:
        self.state.update(fields)

    def finish(self, state: JobStateName, *, result: dict[str, Any] | None = None, error: str | None = None) -> None:
        if self.state["stage"] is not None and state == "SUCCEEDED":
            self.state["stages_done"].append(self.state["stage"])
        self.state.update(state=state, result=result, error=error)
        self.log(f"finish {state}" + (f": {error}" if error else ""))
        self._write(force=True)

    def cancelled(self) -> bool:
        return (self.dir / "cancel").exists()


def request_cancel(home: Path, job_id: str) -> bool:
    d = job_dir(home, job_id)
    if not (d / "state.json").is_file():
        return False
    (d / "cancel").write_text(str(_wall_us()), encoding="utf-8")
    return True


def read_job(home: Path, job_id: str) -> dict[str, Any] | None:
    path = job_dir(home, job_id) / "state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("state") == "RUNNING" and not is_alive(data.get("pid"), data.get("proc_create_us")):
        data["state"] = "ABANDONED"
    return data
