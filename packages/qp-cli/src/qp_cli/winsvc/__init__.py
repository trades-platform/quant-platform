"""`python -m qp_cli.winsvc`: the optional H2 host (one native SCM service wrapping qp-exec, doc/00 §4.3).

H1 (login item running `qp up --web-only`, qp-exec started by hand or from the web) is the supported mode; this
package is an opt-in, NOT-FOR-PRODUCTION scaffold until the Windows field checks pass. Nothing outside it imports it.

    install   --config --base-python --boot --app [--name] [--account] [--preshutdown-ms] --i-understand-scaffold
    uninstall [--name | --config]
    query     [--name | --config]
    run       --config          (the SCM binPath only)

Everything but `--help` is Windows-only (rc 2 elsewhere).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from qp_cli import exitcodes
from qp_cli.output import note

WINDOWS_ONLY = "qp_cli.winsvc is Windows-only"


def build_parser() -> argparse.ArgumentParser:
    from qp_cli.winsvc.install import PRESHUTDOWN_MS_MAX, PRESHUTDOWN_MS_MIN
    from qp_cli.winsvc.service import DEFAULT_PRESHUTDOWN_MS

    p = argparse.ArgumentParser(prog="python -m qp_cli.winsvc", description="optional H2 qp-exec service (scaffold)")
    sub = p.add_subparsers(dest="cmd", required=True)
    ins = sub.add_parser("install", help="create the demand-start qp-exec service (refuses to coexist with H1)")
    ins.add_argument("--config", type=Path, required=True, help="absolute path of qp.toml")
    ins.add_argument("--base-python", type=Path, required=True, help="absolute path of the base python.exe")
    ins.add_argument("--boot", type=Path, required=True, help="absolute path of <app>\\qp_boot.py")
    ins.add_argument("--app", type=Path, required=True, help="absolute path of the immutable app/<ver> root")
    ins.add_argument("--name", default=None, help="service name (default qp-exec-<execution_group>)")
    ins.add_argument("--account", default=None, help="service account (default NT SERVICE\\<name>)")
    ins.add_argument(
        "--preshutdown-ms",
        type=int,
        default=DEFAULT_PRESHUTDOWN_MS,
        help=f"preshutdown budget in ms, [{PRESHUTDOWN_MS_MIN}, {PRESHUTDOWN_MS_MAX}]",
    )
    ins.add_argument("--i-understand-scaffold", action="store_true", help="acknowledge the non-production status")
    for cmd, text in (("uninstall", "delete a STOPPED service"), ("query", "read-only service status")):
        q = sub.add_parser(cmd, help=text)
        q.add_argument("--name", default=None)
        q.add_argument("--config", type=Path, default=None, help="derive the default name from qp.toml")
    run = sub.add_parser("run", help="service entry point (SCM binPath only)")
    run.add_argument("--config", type=Path, required=True)
    return p


def _service_name(args: argparse.Namespace) -> str | None:
    if args.name:
        return str(args.name)
    if args.config is None:
        return None
    from qp_cli.config import ConfigError, load_config
    from qp_cli.winsvc.install import default_name

    try:
        return default_name(load_config(args.config).execution_group)
    except ConfigError as exc:
        note(f"config error: {exc}")
        return None


def _redirect_output(log_path: Path) -> None:
    """A service has no console: send stdout/stderr (and their fds) to a log file the operator can read."""
    import os

    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    for target in (1, 2):
        os.dup2(fd, target)
    os.close(fd)
    sys.stdout = open(1, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)  # noqa: SIM115
    sys.stderr = open(2, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)  # noqa: SIM115


def _run_service(config: Path) -> int:
    import logging

    from qp_cli.config import ConfigError, load_config
    from qp_cli.winsvc import scm
    from qp_cli.winsvc.install import default_name
    from qp_cli.winsvc.service import ServiceRunner, exec_shutdown, exec_worker

    try:
        cfg = load_config(config)
    except ConfigError as exc:
        note(f"service refused: config error: {exc}")
        return exitcodes.USAGE
    _redirect_output(cfg.log_dir / "qp-winsvc.log")
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return scm.dispatch(
        default_name(cfg.execution_group),
        lambda set_status: ServiceRunner(set_status=set_status, worker=exec_worker(cfg), shutdown=exec_shutdown(cfg)),
    )


def main(argv: Sequence[str] | None = None, *, platform: str = sys.platform) -> int:
    args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.cmd == "install":
        from qp_cli.winsvc.install import validate_install_args

        rc = validate_install_args(args)
        if rc is not None:
            return rc
    if platform != "win32":
        note(WINDOWS_ONLY)
        return exitcodes.USAGE
    if args.cmd == "run":
        return _run_service(args.config)
    from qp_cli.winsvc import install, scm

    if args.cmd == "install":
        req = install.InstallRequest(
            config=args.config,
            base_python=args.base_python,
            boot=args.boot,
            app=args.app,
            name=args.name,
            account=args.account,
            preshutdown_ms=args.preshutdown_ms,
        )
        return install.run_install(req, scm=scm.default_scm())
    name = _service_name(args)
    if name is None:
        note(f"{args.cmd}: pass --name or --config")
        return exitcodes.USAGE
    if args.cmd == "uninstall":
        return install.run_uninstall(name, scm=scm.default_scm())
    return install.run_query(name, scm=scm.default_scm())
