"""Launch seam: how this process starts its children (doc/01 §4.2).

Under `tools/qp_boot.py` (production `app/<ver>`), `qp_boot` calls `_set()` right before running a `qp_cli` /
`qp_cli.winsvc` entry, and every child is started the same way: `<base python> -I -S <qp_boot> --root
app:<dir>|env:<dir> <entry> ...`, with one verified load root per process. In dev/venv runs `boot_context()` is None
and the argv are exactly the historical ones (`<venv python> -I -m ...`).

Never imported by the strategy host or qp-web: those entries carry no launch authority.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ENV_ENTRIES: frozenset[str] = frozenset({"qp_cli.host", "qp_cli.deploy.describe"})


@dataclass(frozen=True, slots=True)
class BootContext:
    base_python: str
    qp_boot: str
    app_root: str


_CTX: BootContext | None = None


def _set(base_python: str, qp_boot: str, app_root: str) -> None:
    """Called by `qp_boot` only (app roots running `qp_cli` / `qp_cli.winsvc`)."""
    global _CTX
    _CTX = BootContext(base_python=base_python, qp_boot=qp_boot, app_root=app_root)


def boot_context() -> BootContext | None:
    return _CTX


def _boot_head(ctx: BootContext, root: str, entry: str) -> list[str]:
    return [ctx.base_python, "-I", "-S", ctx.qp_boot, "--root", root, entry]


def cli_argv(*args: str) -> list[str]:
    """`qp_cli` with `args`, from the same app root (or this venv's interpreter in dev)."""
    ctx = _CTX
    if ctx is None:
        return [sys.executable, "-I", "-m", "qp_cli", *args]
    return [*_boot_head(ctx, "app:" + ctx.app_root, "qp_cli"), *args]


def web_argv_head(default: Sequence[str]) -> list[str]:
    """qp-web's argv head: the app root's `qp_web` entry under qp_boot, else `default` (configured / venv script)."""
    ctx = _CTX
    if ctx is None:
        return list(default)
    return _boot_head(ctx, "app:" + ctx.app_root, "qp_web")


def env_argv(env_root: Path, entry: str, *args: str) -> list[str]:
    """`entry` (strategy host or describe) with the sealed environment `env_root` as its only load root."""
    if entry not in ENV_ENTRIES:
        raise ValueError(f"{entry!r} cannot run from a strategy environment")
    ctx = _CTX
    if ctx is None:
        from qp_cli.deploy.builder import env_python

        return [str(env_python(env_root)), "-I", "-m", entry, *args]
    return [*_boot_head(ctx, "env:" + str(env_root), entry), *args]
