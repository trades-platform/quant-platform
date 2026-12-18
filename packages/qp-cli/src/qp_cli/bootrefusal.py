"""`<qp_home>/run/boot_refusal.json`: why the last `qp exec run` refused to boot (doc/06 §1.2).

Written atomically on every BOOT_REFUSED path of `qp exec run` (accept gate, secrets, outer Job, boot preflight,
identity/schema, ...) as `{code, reason, details[], exec_config_sha256, launch_key, pid, ts_us}`; `launch_key` comes
from `QP_LAUNCH_KEY`, which `qp up` (and the web console's launch through it) sets for the qp-exec it spawns. Once
qp-exec has started, the record is renamed to `boot_refusal.last.json` so the console only shows a current refusal.
qp-web reads the file; nothing here touches exec.db or exec.status.json.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from qp_cli.config import PlatformConfig
from qp_cli.runstate import wall_us, write_json_atomic

BOOT_REFUSAL_FILE = "boot_refusal.json"
BOOT_REFUSAL_LAST_FILE = "boot_refusal.last.json"
LAUNCH_KEY_ENV = "QP_LAUNCH_KEY"
_LAUNCH_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
MAX_DETAILS = 50


def launch_key_from_env() -> str | None:
    key = os.environ.get(LAUNCH_KEY_ENV)
    return key if key is not None and _LAUNCH_KEY_RE.fullmatch(key) else None


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)  # wire integers are decimal strings
    return str(value)


def write_boot_refusal(cfg: PlatformConfig, code: str, reason: str, details: Sequence[Mapping[str, Any]] = ()) -> None:
    """Best effort: a refusal must never turn into a crash because the run dir is not writable."""
    try:
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(
            cfg.run_dir / BOOT_REFUSAL_FILE,
            {
                "code": code,
                "reason": reason[:2000],
                "details": [_jsonable(d) for d in list(details)[:MAX_DETAILS]],
                "exec_config_sha256": cfg.exec_config_sha256,
                "launch_key": launch_key_from_env(),
                "pid": os.getpid(),
                "ts_us": wall_us(),
            },
        )
    except OSError:
        pass


def archive_boot_refusal(run_dir: Path) -> None:
    """qp-exec is up: keep the previous refusal as boot_refusal.last.json for troubleshooting only."""
    src = run_dir / BOOT_REFUSAL_FILE
    try:
        os.replace(src, run_dir / BOOT_REFUSAL_LAST_FILE)
    except FileNotFoundError:
        pass
    except OSError:
        src.unlink(missing_ok=True)
