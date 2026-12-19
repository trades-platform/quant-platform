"""`qp deploy ...`: wheelhouse listing, immutable environment build, job status/cancel, read-only gc, check-params.

Web and CLI both run this tool as a subprocess; qp-exec never builds environments. In production (`env != sim`),
while qp-exec runs with any account gate OPEN or any open intent, building a *new* environment is refused (reuse of
an already-sealed environment is always allowed); if qp-exec is alive but its state cannot be read, the build is
refused as well (doc/06 §5.2).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import subprocess
import sys
from pathlib import Path
from typing import Any

from qp_cli import exitcodes
from qp_cli.bootctx import env_argv
from qp_cli.config import PlatformConfig
from qp_cli.ctlclient import CtlCallError, CtlSession, CtlUnavailable
from qp_cli.deploy.builder import BuildError, BuildRequest, EnvBuilder, verify_env
from qp_cli.deploy.gc import list_candidates
from qp_cli.deploy.jobs import JobRecorder, read_job, request_cancel
from qp_cli.deploy.wheelhouse import scan_wheelhouse
from qp_cli.output import emit, note
from qp_cli.procs import lower_priority_background
from qp_cli.runstate import ExecStatusFile
from qp_contracts.ctl.actions import AccountOptParams, AccountReqParams, EnvRefsParams


async def _trading_activity(cfg: PlatformConfig, addr: str) -> str | None:
    sess = await CtlSession.connect(addr, env=cfg.env, execution_group=cfg.execution_group)
    try:
        gates = await sess.read("account_gates", AccountOptParams())
        open_gates = [g.account_id for g in gates.items if g.gate_open]
        if open_gates:
            return f"account gate OPEN: {', '.join(open_gates)}"
        for g in gates.items:
            intents = await sess.read("open_intents", AccountReqParams(account_id=g.account_id))
            if intents.items:
                return f"open intents on {g.account_id}"
        return None
    finally:
        await sess.close()


def production_guard(cfg: PlatformConfig) -> str | None:
    """None = building allowed; otherwise the refusal reason."""
    if cfg.is_sim:
        return None
    status = ExecStatusFile.load(cfg.status_path)
    if status is None or not status.process_alive():
        return None
    if status.ctl_addr is None:
        return "qp-exec is starting and its trading state is unknown"
    try:
        return asyncio.run(_trading_activity(cfg, status.ctl_addr))
    except (CtlUnavailable, CtlCallError, OSError, TimeoutError) as exc:
        return f"qp-exec is running but its trading state is unreadable ({type(exc).__name__})"


def lower_io_priority() -> None:
    """Best effort: build in the background so qp-exec's FULL commits keep the disk."""
    lower_priority_background()


def _resolve_wheel(cfg: PlatformConfig, name: str) -> Path:
    p = Path(name)
    if p.is_file():
        return p.resolve()
    cand = cfg.deploy.wheelhouse / name
    if cand.is_file():
        return cand.resolve()
    raise FileNotFoundError(f"wheel {name} not found in {cfg.deploy.wheelhouse}")


async def _env_refs(cfg: PlatformConfig) -> dict[str, tuple[str, ...]] | None:
    status = ExecStatusFile.load(cfg.status_path)
    if status is None or status.ctl_addr is None or not status.process_alive():
        return None
    try:
        sess = await CtlSession.connect(status.ctl_addr, env=cfg.env, execution_group=cfg.execution_group)
    except CtlUnavailable:
        return None
    try:
        view = await sess.read("env_refs", EnvRefsParams())
        return {item.env_id: tuple(item.refs) for item in view.items}
    except CtlCallError:
        return None
    finally:
        await sess.close()


def run_check_params(cfg: PlatformConfig, env_id: str, entry_point: str, params_file: Path) -> int:
    root = cfg.home / "envs" / env_id
    problems = verify_env(root, env_id)
    if problems:
        note(f"environment {env_id} failed verification: {'; '.join(problems)}")
        return exitcodes.MANIFEST_MISMATCH
    argv = env_argv(
        root, "qp_cli.deploy.describe", "--root", str(root),
        "--check-params", "--entry-point", entry_point, "--params-file", str(params_file.resolve()),
    )  # fmt: skip
    proc = subprocess.run(argv, capture_output=True, timeout=300, check=False)  # noqa: S603
    sys.stdout.write(proc.stdout.decode("utf-8", "replace"))
    if proc.stderr:
        note(proc.stderr.decode("utf-8", "replace"))
    return proc.returncode


def run_deploy(cfg: PlatformConfig, args: argparse.Namespace) -> int:
    cmd = args.deploy_cmd
    if cmd == "list":
        emit([w.to_json() for w in scan_wheelhouse(cfg.deploy.wheelhouse)])
        return exitcodes.OK
    if cmd == "job-status":
        state = read_job(cfg.home, args.job_id)
        if state is None:
            note(f"job {args.job_id} not found")
            return exitcodes.FAILED
        emit(state)
        return exitcodes.OK
    if cmd == "cancel":
        ok = request_cancel(cfg.home, args.job_id)
        emit({"job_id": args.job_id, "cancel_requested": ok})
        return exitcodes.OK if ok else exitcodes.FAILED
    if cmd == "gc":
        if not args.list:
            note("M1 never deletes environments: only `qp deploy gc --list` is available")
            return exitcodes.USAGE
        refs = asyncio.run(_env_refs(cfg))
        entries = list_candidates(cfg.home / "envs", refs)
        emit({"refs_known": refs is not None, "envs": [e.to_json() for e in entries]})
        return exitcodes.OK
    if cmd == "check-params":
        return run_check_params(cfg, args.env_id, args.entry_point, args.params_file)
    if cmd == "build-env":
        return _build(cfg, args)
    note(f"unknown deploy command {cmd!r}")
    return exitcodes.USAGE


E_DEPLOY_MODE_LOCKED = "E_DEPLOY_MODE_LOCKED"


def _build(cfg: PlatformConfig, args: argparse.Namespace) -> int:
    if args.mode == "online" and cfg.deploy.mode == "offline":
        error = f"{E_DEPLOY_MODE_LOCKED}: [deploy].mode is offline; an online build cannot be requested"
        note(error)
        if args.job_id is not None:
            # qp-web only follows jobs/<id>/state.json: record the refusal there so the code reaches it verbatim.
            with contextlib.suppress(OSError, ValueError):
                JobRecorder(cfg.home, args.job_id, "build-env").finish("FAILED", error=error)
        return exitcodes.REFUSED
    try:
        wheel = _resolve_wheel(cfg, args.wheel)
    except FileNotFoundError as exc:
        note(str(exc))
        return exitcodes.FAILED
    hosts = tuple(Path(p).resolve() for p in args.host_wheel) or tuple(sorted(cfg.deploy.host_wheels.glob("*.whl")))
    if not hosts:
        note(f"no host runtime wheels found in {cfg.deploy.host_wheels}")
        return exitcodes.FAILED
    if not args.foreground_io:
        lower_io_priority()
    mode: Any = args.mode or cfg.deploy.mode
    builder = EnvBuilder(cfg.home, guard=lambda: production_guard(cfg))
    try:
        res = builder.build(
            BuildRequest(strategy_wheel=wheel, host_wheels=hosts, mode=mode, wheelhouse=cfg.deploy.wheelhouse),
            job_id=args.job_id,
        )
    except BuildError as exc:
        note(f"build failed: {exc}")
        return exitcodes.FAILED
    emit({"env_id": res.env_id, "path": str(res.path), "reused": res.reused, "job_id": res.job_id})
    return exitcodes.OK


def add_parser(sub: Any) -> None:
    p = sub.add_parser("deploy", help="strategy wheelhouse and immutable environments")
    d = p.add_subparsers(dest="deploy_cmd", required=True)
    d.add_parser("list", help="scan the wheelhouse (metadata only; strategy code is never executed)")
    b = d.add_parser("build-env", help="6-stage immutable environment build (or reuse)")
    b.add_argument("--wheel", required=True, help="wheel file name in the wheelhouse (or a path)")
    b.add_argument("--host-wheel", action="append", default=[], help="host runtime wheel (repeatable)")
    b.add_argument("--mode", choices=("online", "offline"), default=None)
    b.add_argument("--job-id", default=None)
    b.add_argument("--foreground-io", action="store_true", help="do not lower the I/O priority")
    js = d.add_parser("job-status", help="read a build job state (RUNNING/SUCCEEDED/FAILED/CANCELLED/ABANDONED)")
    js.add_argument("--job-id", required=True)
    cj = d.add_parser("cancel", help="request cancellation of a running build job")
    cj.add_argument("--job-id", required=True)
    g = d.add_parser("gc", help="read-only listing of unreferenced environments")
    g.add_argument("--list", action="store_true", required=True)
    cp = d.add_parser("check-params", help="validate params + trigger plan inside a sealed environment")
    cp.add_argument("--env-id", required=True)
    cp.add_argument("--entry-point", required=True)
    cp.add_argument("--params-file", type=Path, required=True)
