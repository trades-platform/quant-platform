"""`qp` console entry point.

Subcommand modules are imported lazily so that `qp strat host` (the L3 strategy host, run inside a sealed
strategy environment) isolates its inherited stdio before anything else is imported, and so that commands
that never touch the execution core do not load it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any


class _ConfigSub:
    """Subparser factory adding the shared `--config` option to every config-driven subcommand."""

    def __init__(self, sub: Any) -> None:
        self._sub = sub
        self._parent = argparse.ArgumentParser(add_help=False)
        self._parent.add_argument(
            "--config", type=Path, default=Path("qp.toml"), help="platform config (default ./qp.toml)"
        )

    def add_parser(self, name: str, **kw: Any) -> argparse.ArgumentParser:
        parser: argparse.ArgumentParser = self._sub.add_parser(name, parents=[self._parent], **kw)
        return parser


def build_parser() -> argparse.ArgumentParser:
    from qp_cli.commands import admin, deploy, up

    parser = argparse.ArgumentParser(prog="qp", description="quant-platform operations CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    wrapped = _ConfigSub(sub)
    up.add_parsers(wrapped)
    admin.add_parser(wrapped)
    deploy.add_parser(wrapped)

    l2 = wrapped.add_parser("l2", help="L2 execution process")
    l2s = l2.add_subparsers(dest="l2_cmd", required=True)
    l2s.add_parser("run", help="run L2 in the foreground (normally launched detached by `qp up`)")
    l2s.add_parser("init", help="create a fresh exec.db once (never implicit on boot)")

    data = wrapped.add_parser("data", help="qp-data process")
    ds = data.add_subparsers(dest="data_cmd", required=True)
    ds.add_parser("run", help="run qp-data (normally spawned by L2; stdout is its control channel)")

    sec = wrapped.add_parser("secrets", help="manage secrets.toml entries (value read from stdin, never argv)")
    ss = sec.add_subparsers(dest="secrets_cmd", required=True)
    sset = ss.add_parser("set", help="store one secret (DPAPI on Windows, owner-only file on POSIX)")
    sset.add_argument("--section", required=True, choices=("exec", "data"))
    sset.add_argument("--name", required=True)
    sls = ss.add_parser("list", help="list entry names of one section (values are never shown)")
    sls.add_argument("--section", required=True, choices=("exec", "data"))

    strat = sub.add_parser("strat", help="strategy process helpers")
    sts = strat.add_subparsers(dest="strat_cmd", required=True)
    sts.add_parser("host", help="L3 strategy host (spawned by L2 over inherited stdio)")
    return parser


def _secrets(args: argparse.Namespace, home: Path) -> int:
    import getpass

    from qp_cli import exitcodes
    from qp_cli.output import emit, note
    from qp_cli.secrets import SecretError, SectionedSecrets, put_secret

    path = home / "secrets.toml"
    try:
        if args.secrets_cmd == "set":
            value = getpass.getpass(f"{args.section}.{args.name}: ") if sys.stdin.isatty() else sys.stdin.readline()
            put_secret(path, args.section, args.name, value.rstrip("\r\n"))
            note(f"stored {args.section}.{args.name} in {path.name}")
            return exitcodes.OK
        names = SectionedSecrets(path, sections={args.section}).names(args.section)
        emit({"section": args.section, "names": list(names)})
        return exitcodes.OK
    except SecretError as exc:
        note(str(exc))
        return exitcodes.FAILED


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list[:2] == ["strat", "host"]:
        from qp_cli.host.entry import main as host_main

        return host_main(args_list[2:])

    parser = build_parser()
    args = parser.parse_args(args_list)

    from qp_cli import exitcodes
    from qp_cli.config import ConfigError, load_config
    from qp_cli.output import note

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        note(f"config error: {exc}")
        return exitcodes.USAGE

    if args.cmd == "up":
        from qp_cli.commands.up import run_up

        return run_up(cfg, args)
    if args.cmd == "down":
        from qp_cli.commands.up import run_down

        return run_down(cfg, args)
    if args.cmd == "admin":
        import asyncio

        from qp_cli.commands.admin import run_admin

        return asyncio.run(run_admin(cfg, args))
    if args.cmd == "deploy":
        from qp_cli.commands.deploy import run_deploy

        return run_deploy(cfg, args)
    if args.cmd == "l2":
        from qp_cli.commands import l2

        return l2.init_db(cfg) if args.l2_cmd == "init" else l2.main_run(cfg)
    if args.cmd == "data":
        from qp_cli.commands import data

        return data.main_run(cfg)
    if args.cmd == "secrets":
        return _secrets(args, cfg.home)
    note(f"unknown command {args.cmd}")
    return exitcodes.USAGE


if __name__ == "__main__":
    sys.exit(main())
