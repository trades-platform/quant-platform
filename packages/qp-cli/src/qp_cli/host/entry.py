"""`qp strat host` / `python -m qp_cli.host`: isolate stdio first, then import and run the strategy host.

Only stdlib is imported before `isolate_stdio()`; argument parsing happens after the protocol descriptors
are safe, so even `--help` output lands in the log instead of the qp-link channel.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _peek_log_file(argv: list[str]) -> Path | None:
    for i, arg in enumerate(argv):
        if arg == "--log-file" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if arg.startswith("--log-file="):
            return Path(arg.split("=", 1)[1])
    return None


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    from qp_cli.host.stdio import isolate_stdio

    pipes = isolate_stdio(_peek_log_file(args_list))

    import argparse
    import asyncio
    import faulthandler
    import logging

    parser = argparse.ArgumentParser(prog="qp strat host", description="L3 strategy host (spawned by qp-exec)")
    parser.add_argument("--log-file", type=Path, default=None, help="host log (stdout is redirected here)")
    parser.add_argument("--files-root", type=Path, default=None, help="read-only data directory for ctx.files")
    parser.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    faulthandler.enable(sys.stderr)
    logging.basicConfig(
        stream=sys.stdout,
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s pid=" + str(os.getpid()) + " %(message)s",
    )

    from qp_cli.host.runtime import HostOptions, StrategyHost
    from qp_cli.host.transport import FdTransport

    transport = FdTransport(pipes.rx_fd, pipes.tx_fd)
    host = StrategyHost(transport, options=HostOptions(files_root=args.files_root))
    return asyncio.run(host.run())
