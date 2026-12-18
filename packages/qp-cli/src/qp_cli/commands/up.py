"""`qp up` / `qp up --web-only` / `qp down` / `qp down --web` (doc/06 §1.1, §1.2).

- `qp up --web-only` only makes sure qp-web runs; it never requests a qp-exec start (login item / "repair console").
- `qp up` makes sure qp-web runs, then launches `qp exec run` detached (no parent/child lifetime coupling) unless
  a qp-exec instance is already alive or a launch attempt is still in flight (attempts merge, never queue).
- `qp up` first evaluates the unified accept gate (`qp_cli.commands.config_accept`): exec-scope changes nobody accepted
  yet (account onboarding/rollback, web-made 2-X overrides) or a hand-edited qp.managed.toml are listed and refused
  unless `--accept-config` is given (which records the acceptance); `qp exec run` refuses them on its own as well and
  writes run/boot_refusal.json. With `[web].config_management = "web_accept"` qp-web starts the platform through
  `qp up --no-web --wait 0`, passing its launch key as QP_LAUNCH_KEY.
- `qp down` asks qp-exec for a drained `shutdown` over qp-ctl; qp-web keeps running. `qp down --web` also stops the
  qp-web process this tool launched. `qp down --web-only` stops only that qp-web process and never asks qp-exec to
  shut down (e.g. to relaunch qp-web with new arguments while trading continues).

The only arbiter of "may qp-exec start" is qp-exec's own `<exec_db>.lock`: nothing here kills qp-exec, deletes the
lock, or offers a "force" path. Liveness is always PID + creation time.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from qp_cli import exitcodes
from qp_cli.bootrefusal import LAUNCH_KEY_ENV, launch_key_from_env, write_boot_refusal
from qp_cli.config import PlatformConfig
from qp_cli.ctlclient import CtlCallError, CtlSession, CtlTimeout, CtlUnavailable, new_request_key
from qp_cli.deploy.locks import FileLock
from qp_cli.output import emit, note
from qp_cli.procs import is_alive, spawn_detached, terminate_verified
from qp_cli.runstate import (
    ExecStatusFile,
    LaunchRecord,
    attempt_in_progress,
    classify_exec,
    new_launch_key,
    read_json,
    wall_us,
    write_json_atomic,
)
from qp_contracts.ctl.actions import ShutdownParams


def web_state_path(cfg: PlatformConfig) -> Path:
    return cfg.run_dir / "web.json"


def default_web_argv(cfg: PlatformConfig) -> list[str]:
    exe = Path(sys.executable).parent / ("qp-web.exe" if sys.platform == "win32" else "qp-web")
    return [str(exe)]


def account_command(cfg: PlatformConfig) -> list[str]:
    """`qp account` prefix qp-web runs for the account onboarding page (only with `[web].account_onboarding`)."""
    return [sys.executable, "-I", "-m", "qp_cli", "account", "--config", str(cfg.path)]


def exec_delegate_command(cfg: PlatformConfig) -> list[str]:
    """What qp-web runs for "start platform" with `web_accept`: this CLI's own launch path (launch.lock, launch.json,
    log redirect, QP_LAUNCH_KEY), never with --accept-config."""
    return [sys.executable, "-I", "-m", "qp_cli", "up", "--no-web", "--wait", "0", "--config", str(cfg.path)]


def config_command(cfg: PlatformConfig) -> list[str]:
    """`qp config` prefix qp-web runs for the config overview (only when `[web].config_management` is not "off")."""
    return [sys.executable, "-I", "-m", "qp_cli", "config", "--config", str(cfg.path)]


def web_argv(cfg: PlatformConfig) -> list[str]:
    base = list(cfg.web.argv) if cfg.web.argv else default_web_argv(cfg)
    argv = [
        *base,
        "--port",
        str(cfg.web.port),
        "--env",
        cfg.env,
        "--execution-group",
        cfg.execution_group,
        "--qp-home",
        str(cfg.home),
    ]
    if cfg.web.account_onboarding:
        argv += ["--account-command", json.dumps(account_command(cfg))]
    if cfg.web.config_management != "off":
        argv += ["--config-command", json.dumps(config_command(cfg))]
        argv += ["--config-management", cfg.web.config_management]
    if cfg.web.config_management == "web_accept":
        argv += ["--exec-command", json.dumps(exec_delegate_command(cfg))]
    return argv


def exec_argv(cfg: PlatformConfig) -> list[str]:
    return [sys.executable, "-I", "-m", "qp_cli", "exec", "run", "--config", str(cfg.path)]


def web_running(cfg: PlatformConfig) -> dict[str, Any] | None:
    rec = read_json(web_state_path(cfg))
    if rec is None:
        return None
    pid, create = rec.get("pid"), rec.get("proc_create_us")
    if isinstance(pid, int) and is_alive(pid, create if isinstance(create, int) else None):
        return rec
    return None


def ensure_web(cfg: PlatformConfig, *, required: bool) -> int:
    with FileLock.acquire(cfg.run_dir / "web.lock", timeout_s=30):
        running = web_running(cfg)
        if running is not None:
            emit({"web": "RUNNING", "pid": running["pid"], "port": running.get("port")})
            return exitcodes.OK
        argv = web_argv(cfg)
        if not Path(argv[0]).exists() and not cfg.web.argv:
            note(f"qp-web executable not found at {argv[0]}; the CLI remains fully usable")
            emit({"web": "NOT_INSTALLED"})
            return exitcodes.FAILED if required else exitcodes.OK
        try:
            launched = spawn_detached(argv, log_path=cfg.log_dir / "qp-web.log", cwd=cfg.home)
        except OSError as exc:
            note(f"cannot launch qp-web: {exc}")
            return exitcodes.FAILED if required else exitcodes.OK
        time.sleep(0.3)
        rc = launched.proc.poll()
        if rc is not None:
            reason = "port in use" if rc == exitcodes.PORT_IN_USE else f"exit code {rc}"
            note(f"qp-web exited immediately ({reason}); see logs/qp-web.log")
            emit({"web": "EXITED", "exit_code": rc})
            return exitcodes.FAILED if required else exitcodes.OK
        launched.release()
        write_json_atomic(
            web_state_path(cfg),
            {
                "pid": launched.pid,
                "proc_create_us": launched.create_us,
                "port": cfg.web.port,
                "argv": argv,
                "started_us": wall_us(),
            },
        )
        emit({"web": "STARTED", "pid": launched.pid, "port": cfg.web.port})
        return exitcodes.OK


def request_exec_start(cfg: PlatformConfig, *, wait_s: float, argv: list[str] | None = None) -> int:
    """Launch qp-exec detached unless one is alive or an attempt is in flight; record the attempt in launch.json."""
    record = LaunchRecord(cfg.run_dir / "launch.json")
    with FileLock.acquire(cfg.run_dir / "launch.lock", timeout_s=30):
        status = ExecStatusFile.load(cfg.status_path)
        if status is not None and status.process_alive():
            view = "RUNNING" if status.ctl_addr else "STARTING"
            emit({"exec": view, "pid": status.pid, "boot_seq": status.boot_seq, "lifecycle": status.lifecycle_state})
            return exitcodes.OK
        latest = record.latest()
        if latest is not None and attempt_in_progress(latest, status):
            emit({"exec": "LAUNCH_IN_PROGRESS", "launch_key": latest.get("launch_key"), "pid": latest.get("pid")})
            return exitcodes.OK
        # A launch through the web console carries its own key, so a boot refusal can be matched to that click.
        key = launch_key_from_env() or new_launch_key()
        cmd = argv or exec_argv(cfg)
        attempt: dict[str, Any] = {
            "launch_key": key,
            "by": "qp-cli",
            "requested_us": wall_us(),
            "observed_boot_seq": None if status is None else status.boot_seq,
            "argv": cmd,
        }
        try:
            launched = spawn_detached(
                cmd, log_path=cfg.log_dir / "qp-exec.log", cwd=cfg.home, env={**os.environ, LAUNCH_KEY_ENV: key}
            )
        except OSError as exc:
            attempt.update(result="SPAWN_FAILED", error=type(exc).__name__)
            record.append(attempt)
            note(f"cannot launch qp-exec: {exc}")
            return exitcodes.FAILED
        attempt.update(result="SPAWNED", pid=launched.pid, proc_create_us=launched.create_us)
        record.append(attempt)
    try:
        return _await_exec(cfg, record, key, launched.proc, launched.pid, wait_s)
    finally:
        launched.release()


def _await_exec(cfg: PlatformConfig, record: LaunchRecord, key: str, proc: Any, pid: int, wait_s: float) -> int:
    deadline = time.monotonic() + wait_s
    while True:
        rc = proc.poll()
        if rc is not None:
            record.update_latest(key, result="EXITED", exit_code=rc)
            reasons = {
                exitcodes.LOCK_HELD: "another qp-exec holds exec.db.lock",
                exitcodes.OUTER_JOB: "started inside an outer Job",
                exitcodes.BOOT_REFUSED: "boot refused (identity/schema/secrets)",
                exitcodes.PORT_IN_USE: "qp-ctl port in use",
            }
            note(f"qp-exec exited during start-up: {reasons.get(rc, f'exit code {rc}')} (see logs/qp-exec.log)")
            emit({"exec": "EXITED", "launch_key": key, "exit_code": rc})
            return exitcodes.FAILED
        status = ExecStatusFile.load(cfg.status_path)
        if status is not None and status.pid == pid and status.ctl_addr is not None:
            emit(
                {"exec": "RUNNING", "launch_key": key, "pid": pid, "boot_seq": status.boot_seq, "ctl": status.ctl_addr}
            )
            return exitcodes.OK
        if time.monotonic() >= deadline:
            emit({"exec": "LAUNCHED", "launch_key": key, "pid": pid})
            return exitcodes.OK
        time.sleep(0.2)


def accept_config_precheck(cfg: PlatformConfig, *, accept: bool) -> int | None:
    """None when qp-exec may be started; otherwise the exit code (exec-scope change still awaiting acceptance).

    `--accept-config` is the operator's explicit terminal acceptance: it covers pending changes and hand edits of
    qp.managed.toml alike (`qp config accept --manual`).
    """
    from qp_cli.commands.config_accept import accept_terminal, describe, gate_state, public_change
    from qp_cli.commands.config_write import ConfigWriteError

    state = gate_state(cfg)
    if state.code is None:
        return None
    changes = [public_change(r) for r in state.pending]
    summary: dict[str, Any] = {
        "config": "ACCEPT_REQUIRED",
        "code": state.code,
        "sha256": cfg.raw_sha256,
        "exec_config_sha256": cfg.exec_config_sha256,
        "upto_seq": state.upto_seq,
        "changes": changes,
    }
    if not accept:
        reason = describe(state)
        note(reason)
        write_boot_refusal(cfg, state.code, reason, changes)
        emit(summary)
        return exitcodes.REFUSED
    try:
        _, result = accept_terminal(cfg.path, manual=True)
    except ConfigWriteError as exc:
        note(f"the config changed while `qp up` was running ({exc.code}); re-run `qp up`")
        emit(exc.payload())
        return exitcodes.REFUSED
    emit({**summary, "config": "ACCEPTED", "audit_ids": [r.get("audit_id") for r in state.pending],
          "accept_audit_id": None if result is None else result["audit_id"]})
    return None


def run_up(cfg: PlatformConfig, args: argparse.Namespace) -> int:
    cfg.run_dir.mkdir(parents=True, exist_ok=True)
    if not args.no_web:
        rc = ensure_web(cfg, required=args.web_only)
        if args.web_only:
            return rc
    elif args.web_only:
        note("--web-only and --no-web are mutually exclusive")
        return exitcodes.USAGE
    refused = accept_config_precheck(cfg, accept=getattr(args, "accept_config", False))
    if refused is not None:
        return refused
    return request_exec_start(cfg, wait_s=args.wait)


def stop_web(cfg: PlatformConfig) -> bool:
    rec = web_running(cfg)
    if rec is None:
        emit({"web": "NOT_RUNNING"})
        return True
    pid, create = rec["pid"], rec.get("proc_create_us")
    ok = terminate_verified(pid, create if isinstance(create, int) else None)
    emit({"web": "STOPPING" if ok else "STOP_FAILED", "pid": pid})
    return ok


async def _shutdown_exec(cfg: PlatformConfig, status: ExecStatusFile, *, reason: str, wait_s: float) -> int:
    addr = status.ctl_addr
    if addr is None:
        return exitcodes.UNREACHABLE
    try:
        sess = await CtlSession.connect(addr, env=cfg.env, execution_group=cfg.execution_group)
    except CtlUnavailable:
        emit({"exec": classify_exec(status, ctl_ok=False)})
        note("qp-ctl unreachable: qp-exec was NOT stopped (never kill qp-exec or delete exec.db.lock; investigate)")
        return exitcodes.UNREACHABLE
    rk = new_request_key()
    try:
        note(f"shutdown: request_key={rk}")
        res = await sess.write("shutdown", ShutdownParams(reason=reason), request_key=rk, timeout_s=30.0)
        emit({"exec": "SHUTDOWN_ACCEPTED", "request_key": rk, "result": res})
        if wait_s > 0:
            closed = await sess.wait_closed(wait_s)
            final = ExecStatusFile.load(cfg.status_path)
            state = final.lifecycle_state if final is not None else None
            emit({"exec": "STOPPED" if closed and state == "STOPPED_CLEAN" else "DRAINING", "lifecycle": state})
        return exitcodes.OK
    except CtlTimeout:
        note(f"no response: outcome UNKNOWN; check `qp admin operation --request-key {rk}`")
        return exitcodes.OUTCOME_UNKNOWN
    except CtlCallError as exc:
        emit({"ok": False, "action": "shutdown", "code": exc.code, "field": exc.field})
        return exitcodes.REFUSED
    finally:
        await sess.close()


def run_down(cfg: PlatformConfig, args: argparse.Namespace) -> int:
    if args.web_only:
        return exitcodes.OK if stop_web(cfg) else exitcodes.FAILED
    status = ExecStatusFile.load(cfg.status_path)
    rc = exitcodes.OK
    if status is None or not status.process_alive():
        emit({"exec": classify_exec(status, ctl_ok=False)})
    elif status.ctl_addr is None:
        emit({"exec": "STARTING", "pid": status.pid})
        note("qp-exec has not opened qp-ctl yet; retry `qp down` once it is up")
        rc = exitcodes.UNREACHABLE
    else:
        rc = asyncio.run(_shutdown_exec(cfg, status, reason=args.reason, wait_s=args.wait))
    if args.web and not stop_web(cfg):
        rc = rc or exitcodes.FAILED
    return rc


def add_parsers(sub: Any) -> None:
    up = sub.add_parser("up", help="ensure qp-web runs and (unless --web-only) start qp-exec detached")
    up.add_argument("--web-only", action="store_true", help="only ensure qp-web runs; never start qp-exec")
    up.add_argument("--no-web", action="store_true", help="do not touch qp-web")
    up.add_argument("--wait", type=float, default=15.0, help="seconds to wait for qp-exec's qp-ctl to come up")
    up.add_argument(
        "--accept-config",
        action="store_true",
        help="accept a qp.toml written by `qp account onboard`/`rollback` (audited) before starting qp-exec",
    )
    down = sub.add_parser("down", help="drained qp-exec shutdown over qp-ctl (qp-web keeps running)")
    which = down.add_mutually_exclusive_group()
    which.add_argument("--web", action="store_true", help="also stop the qp-web process launched by `qp up`")
    which.add_argument(
        "--web-only", action="store_true", help="only stop the qp-web launched by `qp up`; qp-exec keeps running"
    )
    down.add_argument("--wait", type=float, default=0.0, help="seconds to wait for qp-exec to finish draining")
    down.add_argument("--reason", default="qp down")
