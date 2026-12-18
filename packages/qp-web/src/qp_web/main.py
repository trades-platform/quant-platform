"""qp-web console entry point: serve the static console on 127.0.0.1 only."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

LISTEN_HOST: Final[str] = "127.0.0.1"
DEFAULT_PORT: Final[int] = 8780
EXIT_USAGE: Final[int] = 2
EXIT_SERVER_EXTRA_MISSING: Final[int] = 3


def _port(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("port must be in 1..65535")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qp-web", description="Local quant-platform console (loopback only).")
    parser.add_argument("--port", type=_port, default=DEFAULT_PORT, help=f"TCP port on {LISTEN_HOST}")
    parser.add_argument("--env", required=True, help="expected qp-exec environment")
    parser.add_argument("--execution-group", required=True, help="expected qp-exec execution group")
    parser.add_argument("--db-id", default=None, help="expected qp-exec db_id (32 lowercase hex)")
    parser.add_argument("--qp-home", type=Path, default=None, help="platform home (run/ status files, jobs/)")
    parser.add_argument("--ctl-port", type=_port, default=None, help="qp-ctl port on 127.0.0.1 (default: status file)")
    parser.add_argument(
        "--exec-command", type=_argv, default=None, help='JSON argv that starts qp-exec, e.g. ["qp","exec","run"]'
    )
    parser.add_argument(
        "--deploy-command",
        type=_argv,
        default=None,
        help='JSON argv of the `qp deploy` prefix, e.g. ["qp","deploy","--config","qp.toml"]',
    )
    parser.add_argument(
        "--account-command",
        type=_argv,
        default=None,
        help='JSON argv of the `qp account` prefix, e.g. ["qp","account","--config","qp.toml"] (onboarding page)',
    )
    parser.add_argument(
        "--config-command",
        type=_argv,
        default=None,
        help='JSON argv of the `qp config` prefix, e.g. ["qp","config","--config","qp.toml"] (config overview)',
    )
    parser.add_argument(
        "--config-management",
        choices=("off", "terminal_accept", "web_accept"),
        default="off",
        help='[web].config_management of qp.toml; "web_accept" exposes the web acceptance of exec-scope changes',
    )
    parser.add_argument("--gateway-url", default=None, help="external Gateway workbench URL (plain link)")
    return parser


def _argv(text: str) -> tuple[str, ...]:
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a JSON array of strings") from exc
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        raise argparse.ArgumentTypeError("must be a non-empty JSON array of strings")
    return tuple(value)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    from qp_web.meta import Expected

    try:
        expected = Expected(env=args.env, execution_group=args.execution_group, db_id=args.db_id)
    except ValueError as exc:
        sys.stderr.write(f"qp-web: {exc}\n")
        return EXIT_USAGE

    try:
        import uvicorn

        from qp_web.runtime import WebConfig
        from qp_web.server import create_app
    except ImportError as exc:
        sys.stderr.write(f"qp-web: server dependencies missing ({exc.name}); install qp-web[server]\n")
        return EXIT_SERVER_EXTRA_MISSING

    if args.gateway_url is not None and not args.gateway_url.startswith(("http://", "https://")):
        sys.stderr.write("qp-web: --gateway-url must be an http(s) URL\n")
        return EXIT_USAGE
    config = WebConfig(
        port=args.port,
        expected=expected,
        qp_home=args.qp_home,
        ctl_port=args.ctl_port,
        launch_command=args.exec_command,
        deploy_command=args.deploy_command,
        account_command=args.account_command,
        config_command=args.config_command,
        config_management=args.config_management,
        gateway_url=args.gateway_url,
    )
    app = create_app(port=args.port, expected=expected, config=config)
    uvicorn.run(
        app,
        host=LISTEN_HOST,
        port=args.port,
        workers=1,
        reload=False,
        http="h11",
        loop="asyncio",
        lifespan="on",
        proxy_headers=False,
        server_header=False,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
