"""qp-web console entry point: serve the static console on 127.0.0.1 only."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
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
    parser.add_argument("--env", required=True, help="expected L2 environment")
    parser.add_argument("--execution-group", required=True, help="expected L2 execution group")
    parser.add_argument("--db-id", default=None, help="expected L2 db_id (32 lowercase hex)")
    return parser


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

        from qp_web.server import create_app
    except ImportError as exc:
        sys.stderr.write(f"qp-web: server dependencies missing ({exc.name}); install qp-web[server]\n")
        return EXIT_SERVER_EXTRA_MISSING

    app = create_app(port=args.port, expected=expected)
    uvicorn.run(
        app,
        host=LISTEN_HOST,
        port=args.port,
        workers=1,
        reload=False,
        http="h11",
        loop="asyncio",
        lifespan="off",
        proxy_headers=False,
        server_header=False,
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
