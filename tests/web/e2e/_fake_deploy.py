"""Controllable fake `qp deploy` CLI used exclusively by the `wizard` E2E harness scenario."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any


def _jobs_dir() -> Path:
    raw = os.environ.get("QP_E2E_JOBS_DIR")
    if raw:
        return Path(raw)
    return Path.cwd() / "jobs"


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main(argv: list[str]) -> int:
    # argv mirrors `qp deploy [--config ...] <subcmd> ...`
    args = list(argv)
    if args and args[0] == "deploy":
        args = args[1:]
    if len(args) >= 2 and args[0] == "--config":
        args = args[2:]
    if not args:
        _emit({"ok": False, "error": "missing subcommand"})
        return 2

    cmd = args[0]
    if cmd == "list":
        _emit(
            {
                "wheels": [
                    {
                        "filename": "alpha_meanrev-1.2.0-py3-none-any.whl",
                        "sha256": "e1" * 32,
                        "entry_points": ["alpha_meanrev:run"],
                    }
                ]
            }
        )
        return 0

    if cmd == "gc":
        _emit(
            {
                "envs": [
                    {
                        "env_id": "f1" * 32,
                        "wheel_sha256": "e1" * 32,
                        "python": "3.12",
                        "state": "READY",
                    }
                ]
            }
        )
        return 0

    if cmd == "check-params":
        _emit({"ok": True, "errors": [], "warnings": []})
        return 0

    if cmd == "build-env":
        job_id = "job-0"
        if "--job-id" in args:
            job_id = args[args.index("--job-id") + 1]
        jdir = _jobs_dir() / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        now_us = time.time_ns() // 1000
        state = {
            "job_id": job_id,
            "kind": "build-env",
            "state": "SUCCEEDED",
            "phase": "DONE",
            "env_id": "f1" * 32,
            "created_us": now_us,
            "updated_us": now_us,
        }
        (jdir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (jdir / "log.txt").write_text("[wizard-e2e] build-env completed OK\n", encoding="utf-8")
        _emit(state)
        return 0

    if cmd == "job-status":
        job_id = args[1] if len(args) > 1 else ""
        st_path = _jobs_dir() / job_id / "state.json"
        if not st_path.is_file():
            return 1
        _emit(json.loads(st_path.read_text(encoding="utf-8")))
        return 0

    if cmd == "cancel":
        job_id = args[1] if len(args) > 1 else ""
        jdir = _jobs_dir() / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "cancel").write_text("1", encoding="utf-8")
        _emit({"job_id": job_id, "cancel_requested": True})
        return 0

    _emit({"ok": False, "error": f"unknown subcommand {cmd}"})
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
