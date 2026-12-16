"""`<qp_home>/run/exec.status.json` single-queue atomic writer (doc/06 §1.2).

Every change bumps a monotonic `status_ver` and enqueues a full snapshot; one writer thread drains the queue,
keeps only the newest snapshot and replaces the file atomically (temp file + fsync + `os.replace`). The file is
display-only "last known" state for `qp-web`; it never participates in cold-start decisions.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

STARTING = "STARTING"


@dataclass(frozen=True, slots=True)
class ExecStatus:
    env: str
    execution_group: str
    pid: int
    proc_create_us: int | None
    lifecycle_state: str = STARTING
    db_id: str | None = None
    boot_seq: int | None = None
    ctl_addr: str | None = None
    status_ver: int = 0
    sampled_us: int = 0


def write_atomic(path: Path, status: ExecStatus, *, replace_attempts: int = 20, retry_s: float = 0.01) -> None:
    """Write via temp file + `os.replace`.

    Windows refuses to replace a file another process (qp-web, the CLI) has open for reading at that instant, so a
    `PermissionError` from the replace is retried briefly instead of dropping the snapshot.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{status.pid}.tmp")
    body = json.dumps(asdict(status), sort_keys=True, separators=(",", ":")).encode("utf-8")
    with open(tmp, "wb") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    for attempt in range(replace_attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt + 1 == replace_attempts:
                raise
            time.sleep(retry_s)


def read_status(path: Path) -> ExecStatus | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return ExecStatus(**data)
    except TypeError:
        return None


class StatusFileWriter:
    """Monotonic `status_ver` publisher with exactly one background writer thread."""

    def __init__(self, path: Path, base: ExecStatus, *, clock: Callable[[], int]) -> None:
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._current = base
        self._queue: queue.Queue[ExecStatus | None] = queue.Queue()
        self._errors = 0
        self._written_ver = 0
        self._thread = threading.Thread(target=self._run, name="qp-exec-status", daemon=True)
        self._thread.start()

    @property
    def current(self) -> ExecStatus:
        return self._current

    @property
    def errors(self) -> int:
        return self._errors

    @property
    def written_ver(self) -> int:
        return self._written_ver

    def publish(
        self,
        *,
        lifecycle_state: str | None = None,
        db_id: str | None = None,
        boot_seq: int | None = None,
        ctl_addr: str | None = None,
    ) -> int:
        with self._lock:
            cur = self._current
            nxt = replace(
                cur,
                lifecycle_state=lifecycle_state if lifecycle_state is not None else cur.lifecycle_state,
                db_id=db_id if db_id is not None else cur.db_id,
                boot_seq=boot_seq if boot_seq is not None else cur.boot_seq,
                ctl_addr=ctl_addr if ctl_addr is not None else cur.ctl_addr,
                status_ver=cur.status_ver + 1,
                sampled_us=self._clock(),
            )
            self._current = nxt
            self._queue.put(nxt)
            return nxt.status_ver

    def flush(self, timeout_s: float = 5.0) -> bool:
        """Block until every published snapshot has been handled by the writer thread."""
        done = threading.Event()

        def waiter() -> None:
            self._queue.join()
            done.set()

        threading.Thread(target=waiter, name="qp-exec-status-flush", daemon=True).start()
        return done.wait(timeout_s)

    def close(self, timeout_s: float = 5.0) -> None:
        self._queue.put(None)
        self._thread.join(timeout_s)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            batch: list[ExecStatus | None] = [item]
            while True:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            stop = any(b is None for b in batch)
            latest = max((b for b in batch if b is not None), key=lambda s: s.status_ver, default=None)
            if latest is not None and latest.status_ver > self._written_ver:
                try:
                    write_atomic(self._path, latest)
                    self._written_ver = latest.status_ver
                except OSError:
                    self._errors += 1
            for _ in batch:
                self._queue.task_done()
            if stop:
                return
