"""`qp deploy gc --list`: read-only listing of environment directories vs. `env_refs` (doc/06 §5.2).

M1 deletes nothing: the output only marks each sealed environment REFERENCED / UNREFERENCED (or UNKNOWN
when qp-exec's authoritative `env_refs` view is unavailable) together with its disk usage.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_ENV_ID_RE = re.compile(r"^[0-9a-f]{64}$")
RefState = Literal["REFERENCED", "UNREFERENCED", "UNKNOWN"]


@dataclass(frozen=True, slots=True)
class GcEntry:
    env_id: str
    bytes: int
    refs: tuple[str, ...]
    state: RefState

    def to_json(self) -> dict[str, object]:
        return {"env_id": self.env_id, "bytes": self.bytes, "refs": list(self.refs), "state": self.state}


def dir_bytes(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total


def list_candidates(envs_dir: Path, refs: dict[str, tuple[str, ...]] | None) -> list[GcEntry]:
    """`refs=None` means the authoritative reference set is unknown (nothing is a candidate)."""
    out: list[GcEntry] = []
    if not envs_dir.is_dir():
        return out
    for child in sorted(envs_dir.iterdir()):
        if not child.is_dir() or child.is_symlink() or _ENV_ID_RE.match(child.name) is None:
            continue
        if refs is None:
            state: RefState = "UNKNOWN"
            holders: tuple[str, ...] = ()
        else:
            holders = refs.get(child.name, ())
            state = "REFERENCED" if holders else "UNREFERENCED"
        out.append(GcEntry(child.name, dir_bytes(child), holders, state))
    return out


def refs_from_items(items: Iterable[tuple[str, tuple[str, ...]]]) -> dict[str, tuple[str, ...]]:
    return {env_id: tuple(r) for env_id, r in items}
