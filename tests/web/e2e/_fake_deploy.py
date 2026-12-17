"""Controllable fake `qp deploy` CLI used exclusively by E2E harness scenarios."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any


def _pop_flag(args: list[str], flag: str) -> str | None:
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            val = args[idx + 1]
            del args[idx : idx + 2]
            return val
    return None


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _read_build_mode(jobs_dir: Path) -> str:
    mode_file = jobs_dir / ".fake_build_mode"
    if mode_file.is_file():
        return mode_file.read_text(encoding="utf-8").strip() or "succeed"
    return "succeed"


def main(argv: list[str]) -> int:
    args = list(argv)
    jobs_dir_arg = _pop_flag(args, "--jobs-dir")
    jobs_dir = Path(jobs_dir_arg) if jobs_dir_arg else Path(os.environ.get("QP_E2E_JOBS_DIR") or (Path.cwd() / "jobs"))

    if args and args[0] == "deploy":
        args = args[1:]
    _pop_flag(args, "--config")
    if not args:
        _emit({"ok": False, "error": "missing subcommand"})
        return 2

    cmd = args[0]
    rest = args[1:]

    if cmd == "list":
        _emit(
            {
                "wheels": [
                    {
                        "wheel": "alpha_meanrev-1.2.0-py3-none-any.whl",
                        "filename": "alpha_meanrev-1.2.0-py3-none-any.whl",
                        "dist": "alpha-meanrev",
                        "version": "1.2.0",
                        "sha256": "e1" * 32,
                        "entry_points": [{"name": "run", "value": "alpha_meanrev:run"}],
                        "usable": True,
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
                        "refs": ["alpha_meanrev#4"],
                    }
                ]
            }
        )
        return 0

    if cmd == "check-params":
        params_file = _pop_flag(rest, "--params-file")
        raw_text = "{}"
        if params_file and Path(params_file).is_file():
            raw_text = Path(params_file).read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw_text)
        except ValueError as exc:
            _emit({"ok": False, "errors": [f"params: invalid JSON ({exc})"], "warnings": []})
            return 5
        if not isinstance(parsed, dict):
            _emit({"ok": False, "errors": ["params: top-level must be a JSON object"], "warnings": []})
            return 5
        if parsed.get("force_error"):
            _emit({"ok": False, "errors": ["params.lookback: must be positive"], "warnings": []})
            return 5
        canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        params_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        _emit(
            {
                "ok": True,
                "errors": [],
                "warnings": [],
                "params_canonical": canonical,
                "params_canonical_sha256": params_sha,
                "plan_hash": "d1" * 32,
                "summary": {
                    "schedules": [
                        {"id": "open_rebal", "at": "09:35:00"},
                        {"id": "close_rebal", "at": "14:50:00"},
                    ],
                    "windows": [
                        {"id": "bar_5m", "periods": ["5m", "15m"], "symbol_count": 300},
                    ],
                },
                "capabilities": ["targets.delta"],
            }
        )
        return 0

    if cmd == "build-env":
        job_id = _pop_flag(rest, "--job-id") or "job-0"
        wheel = _pop_flag(rest, "--wheel") or "alpha_meanrev-1.2.0-py3-none-any.whl"
        jdir = jobs_dir / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        now_us = time.time_ns() // 1000
        mode = _read_build_mode(jobs_dir)

        if mode == "fail":
            state: dict[str, Any] = {
                "job_id": job_id,
                "kind": "build-env",
                "state": "FAILED",
                "stage": "INSTALL",
                "phase": "INSTALL",
                "error": "wheelhouse missing dependency foo==9.9.9",
                "request": {"wheel": wheel},
                "created_us": now_us,
                "updated_us": now_us,
            }
            (jdir / "state.json").write_text(json.dumps(state), encoding="utf-8")
            (jdir / "log.txt").write_text(
                "[RESOLVE] ok\n[CREATE] venv created\n[INSTALL] ERROR: missing foo==9.9.9\n",
                encoding="utf-8",
            )
            _emit(state)
            return 1

        if mode == "hold_running":
            state = {
                "job_id": job_id,
                "kind": "build-env",
                "state": "RUNNING",
                "stage": "INSTALL",
                "phase": "INSTALL",
                "progress": "正在安装 wheel 依赖（离线 wheelhouse）…",
                "request": {"wheel": wheel},
                "created_us": now_us,
                "updated_us": now_us,
            }
            (jdir / "state.json").write_text(json.dumps(state), encoding="utf-8")
            (jdir / "log.txt").write_text(
                "[RESOLVE] wheel verified\n[CREATE] venv created\n[INSTALL] installing packages...\n",
                encoding="utf-8",
            )
            release_flag = jobs_dir / ".fake_build_release"
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if (jdir / "cancel").exists():
                    state.update(state="CANCELLED", updated_us=time.time_ns() // 1000)
                    (jdir / "state.json").write_text(json.dumps(state), encoding="utf-8")
                    _emit(state)
                    return 0
                if release_flag.is_file():
                    target = release_flag.read_text(encoding="utf-8").strip()
                    if target == "fail":
                        state.update(
                            state="FAILED",
                            error="build aborted on release",
                            updated_us=time.time_ns() // 1000,
                        )
                        (jdir / "state.json").write_text(json.dumps(state), encoding="utf-8")
                        _emit(state)
                        return 1
                    break
                time.sleep(0.05)

        state = {
            "job_id": job_id,
            "kind": "build-env",
            "state": "SUCCEEDED",
            "stage": "PUBLISH",
            "phase": "PUBLISH",
            "env_id": "f1" * 32,
            "result": {"env_id": "f1" * 32, "reused": False},
            "request": {"wheel": wheel},
            "created_us": now_us,
            "updated_us": time.time_ns() // 1000,
        }
        (jdir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (jdir / "log.txt").write_text(
            "[RESOLVE] ok\n[CREATE] ok\n[INSTALL] ok\n[SEAL_RUNTIME] ok\n[DESCRIBE] ok\n[PUBLISH] env_id="
            + ("f1" * 32)
            + "\n",
            encoding="utf-8",
        )
        _emit(state)
        return 0

    if cmd == "job-status":
        job_id = _pop_flag(rest, "--job-id") or (rest[0] if rest else "")
        st_path = jobs_dir / job_id / "state.json"
        if not st_path.is_file():
            return 1
        _emit(json.loads(st_path.read_text(encoding="utf-8")))
        return 0

    if cmd == "cancel":
        job_id = _pop_flag(rest, "--job-id") or (rest[0] if rest else "")
        jdir = jobs_dir / job_id
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "cancel").write_text("1", encoding="utf-8")
        _emit({"job_id": job_id, "cancel_requested": True})
        return 0

    _emit({"ok": False, "error": f"unknown subcommand {cmd}"})
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
