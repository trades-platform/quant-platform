"""`qp` console entry point.

Subcommand modules are imported lazily so that `qp strat host` (the strategy host, run inside a sealed
strategy environment) isolates its inherited stdio before anything else is imported, and so that commands
that never touch the execution core do not load it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any


def _descendants(parser: argparse.ArgumentParser) -> list[argparse.ArgumentParser]:
    out: list[argparse.ArgumentParser] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                out.append(child)
                out.extend(_descendants(child))
    return out


def _has_option(parser: argparse.ArgumentParser, flag: str) -> bool:
    return any(flag in a.option_strings for a in parser._actions)


def propagate_option(parser: argparse.ArgumentParser, flag: str, **kw: Any) -> None:
    """Accept `flag` on every nested subcommand too (`qp exec run --config X`, `qp admin operation --request-key K`).

    Leaves use `default=SUPPRESS`, so the value given at any level wins and the top-level default is kept
    when the option is omitted (argparse would otherwise let a leaf default clobber a parent value).
    """
    for child in _descendants(parser):
        if not _has_option(child, flag):
            child.add_argument(flag, default=argparse.SUPPRESS, **kw)


class _ConfigSub:
    """Subparser factory adding the shared `--config` option to every config-driven subcommand."""

    def __init__(self, sub: Any) -> None:
        self._sub = sub
        self._parent = argparse.ArgumentParser(add_help=False)
        self._parent.add_argument(
            "--config", type=Path, default=Path("qp.toml"), help="platform config (default ./qp.toml)"
        )

        self.parsers: list[argparse.ArgumentParser] = []

    def add_parser(self, name: str, **kw: Any) -> argparse.ArgumentParser:
        parser: argparse.ArgumentParser = self._sub.add_parser(name, parents=[self._parent], **kw)
        self.parsers.append(parser)
        return parser


def _run_id(value: str) -> str:
    from qp_contracts.ids import is_valid

    if not is_valid("run_id", value):
        raise argparse.ArgumentTypeError(f"invalid run id {value!r} (expected <boot_seq>:<n>)")
    return value


def build_parser() -> argparse.ArgumentParser:
    from qp_cli.commands import account, admin, config_cmd, deploy, ops, up

    parser = argparse.ArgumentParser(prog="qp", description="quant-platform operations CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    wrapped = _ConfigSub(sub)
    up.add_parsers(wrapped)
    ops.add_parsers(wrapped)
    admin.add_parser(wrapped)
    deploy.add_parser(wrapped)
    account.add_parser(wrapped)
    config_cmd.add_parser(wrapped)

    exec_p = wrapped.add_parser("exec", help="execution process (qp-exec)")
    exec_sub = exec_p.add_subparsers(dest="exec_cmd", required=True)
    exec_sub.add_parser("run", help="run qp-exec in the foreground (normally launched detached by `qp up`)")
    exec_sub.add_parser("init", help="create a fresh exec.db once (never implicit on boot)")

    data = wrapped.add_parser("data", help="qp-data process")
    ds = data.add_subparsers(dest="data_cmd", required=True)
    data_run = ds.add_parser("run", help="run qp-data (normally spawned by qp-exec; stdout is its control channel)")
    data_run.add_argument(
        "--run-id",
        type=_run_id,
        default=None,
        help="instance id given by the supervising qp-exec (<boot_seq>:<n>); default <pid>:1",
    )
    data_run.add_argument(
        "--clock-offset-us",
        type=int,
        default=0,
        help="sim env: run every clock at wall + offset (us); passed by qp-exec as --clock-offset-us=<n>",
    )

    sec = wrapped.add_parser("secrets", help="manage secrets.toml entries (value read from stdin, never argv)")
    ss = sec.add_subparsers(dest="secrets_cmd", required=True)
    sset = ss.add_parser("set", help="store one secret (DPAPI on Windows, owner-only file on POSIX)")
    sset.add_argument("--section", required=True, choices=("exec", "data"))
    sset.add_argument("--name", required=True)
    sls = ss.add_parser("list", help="list entry names of one section (values are never shown)")
    sls.add_argument("--section", required=True, choices=("exec", "data"))

    for top in wrapped.parsers:
        propagate_option(top, "--config", type=Path, help="platform config (default ./qp.toml)")
        if top.prog.endswith(" admin"):
            propagate_option(top, "--ctl", help="qp-ctl address 127.0.0.1:<port>")
            propagate_option(top, "--request-key", help="reuse a request key (safe idempotent retry)")

    strat = sub.add_parser("strat", help="strategy process helpers")
    sts = strat.add_subparsers(dest="strat_cmd", required=True)
    sts.add_parser("host", help="strategy host (spawned by qp-exec over inherited stdio)")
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
    from qp_cli.config import ConfigError, describe_managed_errors, load_config, load_config_layers
    from qp_cli.output import note

    # Repair paths run on the qp.toml layer even when qp.managed.toml is broken: `qp config *` (inspect, revert,
    # rollback, ...), the read-only `qp status`/`qp logs`, and `qp up/down --web-only` ([web] is never overridden),
    # so the platform can always be inspected and the console brought up.
    if args.cmd in ("config", "status", "logs") or (args.cmd in ("up", "down") and getattr(args, "web_only", False)):
        try:
            layers = load_config_layers(args.config)
        except ConfigError as exc:
            note(f"config error: {exc}")
            return exitcodes.USAGE
        for warning in layers.cfg.warnings:
            note(f"config warning: {warning}")
        if layers.managed_errors:
            note(f"config warning: qp.managed.toml is not applied: {describe_managed_errors(layers.managed_errors)}")
        if args.cmd == "config":
            from qp_cli.commands.config_cmd import run_config

            return run_config(layers, args)
        if args.cmd in ("status", "logs"):
            from qp_cli.commands.ops import run_logs, run_status

            return run_status(layers, args) if args.cmd == "status" else run_logs(layers.cfg, args)
        from qp_cli.commands.up import run_down, run_up

        return run_up(layers.base_cfg, args) if args.cmd == "up" else run_down(layers.base_cfg, args)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        note(f"config error: {exc}")
        starting = args.cmd == "up" or (args.cmd == "exec" and args.exec_cmd == "run")
        if starting:
            # The web console's "start platform" shows run/boot_refusal.json; qp.toml itself must load to find run/.
            try:
                from qp_cli.bootrefusal import write_boot_refusal

                write_boot_refusal(load_config_layers(args.config).base_cfg, "E_CONFIG_INVALID", str(exc))
            except ConfigError:
                pass
        if args.cmd == "exec" and args.exec_cmd == "run":
            return exitcodes.BOOT_REFUSED
        # qp-exec supervises qp-data and shows `rc=<code>` as its last exit reason: make a refused config visible.
        return exitcodes.BOOT_REFUSED if args.cmd == "data" else exitcodes.USAGE
    for warning in cfg.warnings:
        note(f"config warning: {warning}")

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
    if args.cmd == "account":
        from qp_cli.commands.account import run_account

        return run_account(cfg, args)
    if args.cmd == "exec":
        from qp_cli.commands import exec as exec_commands

        return exec_commands.init_db(cfg) if args.exec_cmd == "init" else exec_commands.main_run(cfg)
    if args.cmd == "data":
        from qp_cli.commands import data

        return data.main_run(cfg, run_id=args.run_id, clock_offset_us=args.clock_offset_us)
    if args.cmd == "secrets":
        return _secrets(args, cfg.home)
    note(f"unknown command {args.cmd}")
    return exitcodes.USAGE


if __name__ == "__main__":
    sys.exit(main())
