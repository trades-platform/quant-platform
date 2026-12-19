"""`qp status` and `qp logs`: read-only operator views (doc/06 §1.2).

- `qp status` summarises the platform as one `qp-status/1` JSON document: qp-exec liveness (qp-ctl `runtime_info`
  when reachable, otherwise the last-known `run/exec.status.json`), the latest launch attempt, a current boot
  refusal, qp-web and the config accept gate. It takes no lock, writes no file, never loads secrets and never
  starts or stops anything; a failing part is reported in place and never aborts the document.
- `qp logs` prints the tail of one file in `<qp_home>/logs/` as raw bytes (optionally following it). Names are
  confined to that directory: path separators, `..`, drives, symlinks and junctions are refused before any
  `resolve()`, and nothing is ever written, locked, rotated or redacted.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from qp_cli import exitcodes
from qp_cli.output import emit, note

if TYPE_CHECKING:
    from qp_cli.config import LayeredConfig, PlatformConfig
    from qp_cli.runstate import ExecStatusFile
    from qp_contracts.model.ctl_views import RuntimeInfoView

STATUS_SCHEMA = "qp-status/1"

LOG_ALIASES: dict[str, str] = {
    "exec": "qp-exec.log",
    "web": "qp-web.log",
    "web-launch": "qp-web-launch.log",
    "data": "qp-data.crash.log",
}
DEFAULT_LINES = 200
MAX_LINES = 10_000
MAX_TAIL_BYTES = 8 << 20
READ_BLOCK = 64 << 10
FOLLOW_POLL_S = 0.5
_STRATEGY_RUN_LOG = re.compile(r"-([0-9]+)_([0-9]+)\.log")
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


# ---------------------------------------------------------------------------------------------------- parsers


def _lines(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid line count {value!r}") from None
    if not 0 <= n <= MAX_LINES:
        raise argparse.ArgumentTypeError(f"line count must be in [0, {MAX_LINES}], got {n}")
    return n


def add_parsers(sub: Any) -> None:
    st = sub.add_parser("status", help="read-only platform summary (qp-status/1 JSON); rc 0 only when qp-exec is live")
    st.add_argument("--brief", action="store_true", help="also print a one-line summary on stderr")
    lg = sub.add_parser("logs", help="tail a log file in <qp_home>/logs/ (raw bytes; read-only)")
    lg.add_argument(
        "name",
        nargs="?",
        default=None,
        help="exec | web | web-launch | data | strategy:<sid> | strategy:<sid>:crash | a file name in logs/ "
        "(default exec)",
    )
    lg.add_argument("-n", dest="lines", type=_lines, default=DEFAULT_LINES, help=f"last N lines (max {MAX_LINES})")
    lg.add_argument("--follow", action="store_true", help="keep printing appended bytes until Ctrl+C")
    lg.add_argument("--list", action="store_true", help="list the files in logs/ as JSON")


# ---------------------------------------------------------------------------------------------------- qp status


def _plain(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _ctl_error(exc: BaseException) -> str:
    from qp_cli.ctlclient import CtlCallError

    if isinstance(exc, CtlCallError) and exc.code is not None:
        return str(exc.code.value)
    return type(exc).__name__


async def read_runtime_info(cfg: PlatformConfig) -> tuple[RuntimeInfoView | None, str | None]:
    """`(runtime_info, None)` if qp-ctl answers, `(None, error)` on a ctl failure, `(None, None)` without an address."""
    from qp_cli.commands.admin import open_session
    from qp_cli.ctlclient import CtlCallError, CtlTimeout, CtlUnavailable
    from qp_contracts.ctl.actions import EmptyParams

    failures = (CtlTimeout, CtlCallError, CtlUnavailable, OSError, TimeoutError)
    try:
        sess, _ = await open_session(cfg, None)
    except failures as exc:
        return None, _ctl_error(exc)
    if sess is None:
        return None, None
    try:
        info: RuntimeInfoView = await sess.read("runtime_info", EmptyParams())
        return info, None
    except failures as exc:
        return None, _ctl_error(exc)
    finally:
        await sess.close()


def _live_summary(info: RuntimeInfoView) -> dict[str, Any]:
    return {
        "lifecycle": _plain(info.lifecycle.state),
        "boot_seq": info.boot_seq,
        "db_id": info.db_id,
        "data": {"proc_state": _plain(info.data.proc_state), "obs": _plain(info.data.obs.state)},
        "recon": {"obs": _plain(info.recon.obs.state)},
        "accounts_gate_open": sum(1 for a in info.actors if a.gate_open),
        "strategies_running": sum(1 for c in info.children if c.kind == "strategy" and c.proc_state == "LIVE"),
    }


def _last_known(status: ExecStatusFile | None) -> dict[str, Any] | None:
    if status is None:
        return None
    return {
        "boot_seq": status.boot_seq,
        "lifecycle_state": status.lifecycle_state,
        "pid": status.pid,
        "sampled_us": status.sampled_us,
        "stale": True,
    }


def _launch(cfg: PlatformConfig, status: ExecStatusFile | None) -> dict[str, Any]:
    from qp_cli.runstate import LaunchRecord, attempt_in_progress

    latest = LaunchRecord(cfg.run_dir / "launch.json").latest()
    if latest is None:
        return {"latest": None, "in_progress": False}
    view: dict[str, Any] = {
        "launch_key": latest.get("launch_key"),
        "result": latest.get("result"),
        "ts_us": latest.get("requested_us"),
    }
    if "exit_code" in latest:
        view["rc"] = latest.get("exit_code")
    return {"latest": view, "in_progress": attempt_in_progress(latest, status)}


def _boot_refusal(cfg: PlatformConfig, status: ExecStatusFile | None) -> dict[str, Any] | None:
    """A refusal is current only if qp-exec never wrote a status file or the refusal is newer than it."""
    from qp_cli.bootrefusal import BOOT_REFUSAL_FILE
    from qp_cli.runstate import read_json

    rec = read_json(cfg.run_dir / BOOT_REFUSAL_FILE)
    if rec is None:
        return None
    ts = rec.get("ts_us")
    ts_us = ts if isinstance(ts, int) and not isinstance(ts, bool) else None
    if status is not None and (ts_us is None or ts_us <= status.sampled_us):
        return None
    return {"code": rec.get("code"), "reason": rec.get("reason"), "ts_us": ts_us}


def _web(cfg: PlatformConfig) -> dict[str, Any]:
    from qp_cli.commands.up import web_running

    rec = web_running(cfg)
    if rec is None:
        return {"running": False}
    return {"running": True, "pid": rec.get("pid"), "port": rec.get("port")}


def _config(layers: LayeredConfig) -> dict[str, Any]:
    from qp_cli.commands.config_accept import gate_state
    from qp_cli.config import describe_managed_errors

    view: dict[str, Any] = {
        "managed_error": describe_managed_errors(layers.managed_errors) if layers.managed_errors else None
    }
    try:
        gate = gate_state(layers.cfg)
    except OSError as exc:
        view.update(accept_pending=None, pending=None, error=type(exc).__name__)
        return view
    view.update(accept_pending=gate.code is not None, pending=len(gate.pending))
    return view


def status_document(layers: LayeredConfig) -> dict[str, Any]:
    from qp_cli.runstate import ExecStatusFile, classify_exec

    cfg = layers.cfg
    status = ExecStatusFile.load(cfg.status_path)
    info, ctl_error = asyncio.run(read_runtime_info(cfg))
    exec_view: dict[str, Any] = {
        "state": classify_exec(status, ctl_ok=info is not None),
        "last_known": _last_known(status),
        "live": None if info is None else _live_summary(info),
    }
    if ctl_error is not None:
        exec_view["ctl_error"] = ctl_error
    return {
        "schema": STATUS_SCHEMA,
        "env": cfg.env,
        "execution_group": cfg.execution_group,
        "home": str(cfg.home),
        "exec": exec_view,
        "launch": _launch(cfg, status),
        "boot_refusal": _boot_refusal(cfg, status),
        "web": _web(cfg),
        "config": _config(layers),
    }


def brief_line(doc: dict[str, Any]) -> str:
    ex = doc["exec"]
    parts = [f"exec {ex['state']}"]
    live = ex["live"]
    if live is not None:
        parts[0] += f" {live['lifecycle']} boot={live['boot_seq']}"
        parts += [f"data {live['data']['obs']}", f"recon {live['recon']['obs']}"]
    elif ex["last_known"] is not None:
        parts[0] += f" (last {ex['last_known']['lifecycle_state']} boot={ex['last_known']['boot_seq']})"
    parts.append("web up" if doc["web"]["running"] else "web down")
    if doc["boot_refusal"] is not None:
        parts.append(f"boot refused {doc['boot_refusal']['code']}")
    if doc["config"].get("accept_pending"):
        parts.append("config accept pending")
    if doc["config"]["managed_error"] is not None:
        parts.append("qp.managed.toml not applied")
    return " · ".join(parts)


def run_status(layers: LayeredConfig, args: argparse.Namespace) -> int:
    doc = status_document(layers)
    emit(doc)
    if args.brief:
        note(brief_line(doc))
    return exitcodes.OK if doc["exec"]["state"] == "LIVE" else exitcodes.UNREACHABLE


# ---------------------------------------------------------------------------------------------------- qp logs


class LogNameError(ValueError):
    """The NAME is not a plain file name confined to logs/ (rc 2)."""


class LogMissing(FileNotFoundError):
    """The NAME is well formed but no such log exists (rc 1)."""


def is_junction(path: Path) -> bool:
    """`os.path.isjunction` on 3.12+; on 3.11 the mount-point reparse tag via `os.lstat` (False off Windows)."""
    isjunction: Callable[[Path], bool] | None = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    try:
        st = os.lstat(path)
    except OSError:
        return False
    # `st_reparse_tag` only exists on Windows, so this is False elsewhere.
    return getattr(st, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT


def _is_link(path: Path) -> bool:
    return path.is_symlink() or is_junction(path)


def _plain_file_name(name: str) -> bool:
    # No separators, no `..`, no drive or stream (`:`), no NUL: a single entry directly inside logs/.
    return bool(name) and name not in (".", "..") and not any(c in name for c in ("/", "\\", ":", "\x00", ".."))


def _newest_strategy_log(log_dir: Path, sid: str) -> str:
    best: tuple[int, int, str] | None = None
    try:
        with os.scandir(log_dir) as it:
            for entry in it:
                if not entry.name.startswith(f"{sid}-"):
                    continue
                m = _STRATEGY_RUN_LOG.fullmatch(entry.name, len(sid))
                if m is None or not entry.is_file(follow_symlinks=False) or _is_link(Path(entry.path)):
                    continue
                key = (int(m.group(1)), int(m.group(2)), entry.name)
                if best is None or key > best:
                    best = key
    except FileNotFoundError:
        pass
    if best is None:
        raise LogMissing(f"no run log for strategy {sid} in {log_dir}")
    return best[2]


def log_file_name(log_dir: Path, name: str) -> str:
    """Map NAME (alias, `strategy:<sid>[:crash]` or a literal file name) to a file name inside `log_dir`."""
    from qp_contracts.ids import is_valid

    if name in LOG_ALIASES:
        return LOG_ALIASES[name]
    if name.startswith("strategy:"):
        rest = name[len("strategy:") :]
        sid, crash = (rest[: -len(":crash")], True) if rest.endswith(":crash") else (rest, False)
        if not is_valid("strategy_id", sid):
            raise LogNameError(f"invalid strategy id {sid!r}")
        return f"{sid}.crash.log" if crash else _newest_strategy_log(log_dir, sid)
    if not _plain_file_name(name):
        raise LogNameError(f"{name!r} is not a file name inside logs/")
    return name


def resolve_log(log_dir: Path, name: str) -> Path:
    """Fail-closed: the link check runs before any `resolve()`, then the file must sit directly in `log_dir`."""
    candidate = log_dir / log_file_name(log_dir, name)
    if _is_link(candidate):
        raise LogNameError(f"{candidate.name} is a symlink or junction; refusing to follow it")
    if not os.path.lexists(candidate):
        raise LogMissing(f"no such log: {candidate}")
    if candidate.resolve().parent != log_dir.resolve() or not candidate.is_file():
        raise LogNameError(f"{candidate.name} is not a regular file directly inside {log_dir}")
    return candidate


def list_logs(log_dir: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        with os.scandir(log_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except FileNotFoundError:
        return out
    for entry in entries:
        if entry.is_symlink() or is_junction(Path(entry.path)) or not entry.is_file(follow_symlinks=False):
            continue
        st = entry.stat(follow_symlinks=False)
        out.append({"name": entry.name, "size": st.st_size, "mtime_us": st.st_mtime_ns // 1000})
    return out


def tail_window(fh: BinaryIO, size: int, lines: int, *, max_bytes: int = MAX_TAIL_BYTES) -> bytes:
    """The last `lines` lines of the first `size` bytes, read backwards by blocks, never more than `max_bytes`."""
    if lines <= 0 or size <= 0:
        return b""
    floor = max(0, size - max_bytes)
    pos = size
    buf = b""
    while pos > floor:
        step = min(READ_BLOCK, pos - floor)
        pos -= step
        fh.seek(pos)
        buf = fh.read(step) + buf
        body_end = len(buf) - 1 if buf.endswith(b"\n") else len(buf)
        if buf.count(b"\n", 0, body_end) >= lines:
            break
    cut = len(buf) - 1 if buf.endswith(b"\n") else len(buf)
    for _ in range(lines):
        cut = buf.rfind(b"\n", 0, cut)
        if cut < 0:
            return _from_line_start(fh, floor, buf)
    return buf[cut + 1 :]


def _from_line_start(fh: BinaryIO, floor: int, buf: bytes) -> bytes:
    """Fewer lines than asked inside the byte window: drop a leading fragment cut off by the window floor."""
    if floor == 0:
        return buf
    fh.seek(floor - 1)
    if fh.read(1) == b"\n":
        return buf
    first = buf.find(b"\n")
    return buf[first + 1 :] if 0 <= first < len(buf) - 1 else buf


def follow(
    fh: BinaryIO,
    pos: int,
    out: BinaryIO,
    *,
    sleep: Callable[[float], None] = time.sleep,
    keep_going: Callable[[], bool] = lambda: True,
    poll_s: float = FOLLOW_POLL_S,
) -> None:
    """Copy bytes appended after `pos`; a shrunken file (truncation) restarts from offset 0."""
    while keep_going():
        size = os.fstat(fh.fileno()).st_size
        if size < pos:
            pos = 0
        while pos < size:
            fh.seek(pos)
            chunk = fh.read(min(size - pos, READ_BLOCK))
            if not chunk:
                break
            out.write(chunk)
            pos += len(chunk)
        out.flush()
        sleep(poll_s)


def _open_read_only(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LogNameError(f"{path.name} is not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def run_logs(cfg: PlatformConfig, args: argparse.Namespace) -> int:
    log_dir = cfg.log_dir
    if args.list:
        if args.name is not None:
            note("qp logs: --list takes no NAME")
            return exitcodes.USAGE
        emit(list_logs(log_dir))
        return exitcodes.OK
    try:
        path = resolve_log(log_dir, args.name or "exec")
        fh = _open_read_only(path)
    except LogNameError as exc:
        note(f"qp logs: {exc}")
        return exitcodes.USAGE
    except LogMissing as exc:
        note(f"qp logs: {exc}")
        return exitcodes.FAILED
    except OSError as exc:
        note(f"qp logs: cannot open {args.name or 'exec'}: {type(exc).__name__}")
        return exitcodes.FAILED
    out = sys.stdout.buffer
    with fh:
        size = os.fstat(fh.fileno()).st_size
        out.write(tail_window(fh, size, args.lines))
        out.flush()
        if args.follow:
            try:
                follow(fh, size, out)
            except KeyboardInterrupt:
                return exitcodes.OK
    return exitcodes.OK
