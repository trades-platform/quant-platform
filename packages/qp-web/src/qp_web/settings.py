"""Tier 1 qp-web settings: `<qp_home>/web/settings.json` (+ `settings_audit.jsonl`), owned by qp-web alone.

Only values qp-web itself consumes live here (the Gateway workbench link and the cached-bar explorer defaults); theme,
density and column preferences stay in the browser's localStorage. Writes are compare-and-swap on an etag, atomic
(`write_json_atomic`) and serialised by an in-process lock; stdlib json only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args
from urllib.parse import urlsplit

from qp_contracts.enums import M1_ADJUST_MODES, BarPeriod
from qp_contracts.ids import SYMBOL_PATTERN
from qp_web.ctlconn import now_us
from qp_web.offline import write_json_atomic

SETTINGS_KEYS: tuple[str, ...] = (
    "gateway_url",
    "bars_default_count",
    "bars_default_period",
    "bars_default_adjust",
    "explorer_symbols",
)
DEFAULTS: dict[str, Any] = {k: None for k in SETTINGS_KEYS} | {"explorer_symbols": []}
GATEWAY_URL_MAX = 512
BARS_COUNT_MAX = 500
EXPLORER_SYMBOLS_MAX = 50
AUDIT_ACTION = "WEB_SETTINGS_SET"

_SYMBOL = re.compile(SYMBOL_PATTERN)
_COUNT = re.compile(r"^[1-9][0-9]{0,2}$")
_PERIODS: frozenset[str] = frozenset(get_args(BarPeriod))
_ADJUST: frozenset[str] = frozenset(M1_ADJUST_MODES)


class SettingsError(Exception):
    def __init__(self, status: int, code: str, field: str | None = None, **extra: Any) -> None:
        super().__init__(code)
        self.status, self.code, self.field, self.extra = status, code, field, extra


def _bad(field: str) -> SettingsError:
    return SettingsError(400, "E_INVALID_PARAMS", field)


def check_gateway_url(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > GATEWAY_URL_MAX:
        raise _bad("settings.gateway_url")
    if any(c.isspace() or ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in value):
        raise _bad("settings.gateway_url")
    try:
        parts = urlsplit(value)
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        raise _bad("settings.gateway_url") from None
    if parts.scheme not in ("http", "https") or not parts.netloc or not parts.hostname:
        raise _bad("settings.gateway_url")
    if parts.username is not None or parts.password is not None:
        raise _bad("settings.gateway_url")
    return value


def validate(raw: Any) -> dict[str, Any]:
    """The normalised settings document, or SettingsError(400) naming the first offending field."""
    if not isinstance(raw, dict) or set(raw) != set(SETTINGS_KEYS):
        raise _bad("settings")
    out: dict[str, Any] = {"gateway_url": check_gateway_url(raw["gateway_url"])}
    count = raw["bars_default_count"]
    if count is not None:
        # Integers travel as decimal strings on the wire (a bare JSON number is accepted from hand-made clients).
        text = str(count) if isinstance(count, int) and not isinstance(count, bool) else count
        if not isinstance(text, str) or not _COUNT.fullmatch(text) or int(text) > BARS_COUNT_MAX:
            raise _bad("settings.bars_default_count")
        count = int(text)
    out["bars_default_count"] = count
    period = raw["bars_default_period"]
    if period is not None and (not isinstance(period, str) or period not in _PERIODS):
        raise _bad("settings.bars_default_period")
    out["bars_default_period"] = period
    adjust = raw["bars_default_adjust"]
    if adjust is not None and (not isinstance(adjust, str) or adjust not in _ADJUST):
        raise _bad("settings.bars_default_adjust")
    out["bars_default_adjust"] = adjust
    symbols = raw["explorer_symbols"]
    if not isinstance(symbols, list):
        raise _bad("settings.explorer_symbols")
    seen: dict[str, None] = {}
    for i, s in enumerate(symbols):
        if not isinstance(s, str) or not _SYMBOL.fullmatch(s):
            raise _bad(f"settings.explorer_symbols[{i}]")
        seen[s] = None
    if len(seen) > EXPLORER_SYMBOLS_MAX:
        raise _bad("settings.explorer_symbols")
    out["explorer_symbols"] = list(seen)
    return out


def etag_of(settings: dict[str, Any]) -> str:
    body = json.dumps(settings, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def to_wire(settings: dict[str, Any]) -> dict[str, Any]:
    count = settings["bars_default_count"]
    return {**settings, "bars_default_count": None if count is None else str(count)}


@dataclass(frozen=True, slots=True)
class Snapshot:
    settings: dict[str, Any]
    etag: str
    updated_us: int | None
    load_error: str | None


class SettingsStore:
    """Reads are cached and re-validated when the file's (mtime, size) changes; writes go through `update`."""

    def __init__(self, qp_home: Path | None) -> None:
        self.dir = None if qp_home is None else qp_home / "web"
        self._lock = threading.Lock()
        self._cache: tuple[tuple[int, int] | None, Snapshot] | None = None

    @property
    def configured(self) -> bool:
        return self.dir is not None

    @property
    def path(self) -> Path:
        assert self.dir is not None  # noqa: S101 - callers check `configured`
        return self.dir / "settings.json"

    @property
    def audit_path(self) -> Path:
        assert self.dir is not None  # noqa: S101 - callers check `configured`
        return self.dir / "settings_audit.jsonl"

    def _stamp(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _load(self) -> Snapshot:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return Snapshot(dict(DEFAULTS), etag_of(DEFAULTS), None, None)
        except (OSError, ValueError):
            return Snapshot(dict(DEFAULTS), etag_of(DEFAULTS), None, "E_SETTINGS_UNREADABLE")
        updated = raw.get("updated_us") if isinstance(raw, dict) else None
        try:
            settings = validate(raw.get("settings") if isinstance(raw, dict) else None)
        except SettingsError:
            return Snapshot(dict(DEFAULTS), etag_of(DEFAULTS), None, "E_SETTINGS_INVALID")
        return Snapshot(settings, etag_of(settings), updated if isinstance(updated, int) else None, None)

    def _snapshot_locked(self) -> Snapshot:
        stamp = self._stamp()
        if self._cache is None or self._cache[0] != stamp:
            self._cache = (stamp, self._load())
        return self._cache[1]

    def snapshot(self) -> Snapshot:
        if self.dir is None:
            return Snapshot(dict(DEFAULTS), etag_of(DEFAULTS), None, None)
        with self._lock:
            return self._snapshot_locked()

    def update(self, expected_etag: Any, raw_settings: Any, *, os_user: str | None = None) -> Snapshot:
        if self.dir is None:
            raise SettingsError(501, "E_SETTINGS_UNCONFIGURED")
        if not isinstance(expected_etag, str):
            raise _bad("expected_etag")
        settings = validate(raw_settings)
        with self._lock:
            cur = self._snapshot_locked()
            if expected_etag != cur.etag:
                raise SettingsError(409, "E_CONFLICT", "expected_etag", etag=cur.etag)
            new_etag = etag_of(settings)
            now = now_us()
            changes = {
                k: {"from": cur.settings.get(k), "to": settings[k]}
                for k in SETTINGS_KEYS
                if cur.settings.get(k) != settings[k]
            }
            write_json_atomic(self.path, {"schema_ver": 1, "settings": settings, "updated_us": now})
            self._append_audit(
                {
                    "ts_us": now,
                    "action": AUDIT_ACTION,
                    "prev_etag": cur.etag,
                    "new_etag": new_etag,
                    "changes": changes,
                    "os_user": os_user,
                }
            )
            self._cache = None
            return self._snapshot_locked()

    def _append_audit(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())


def os_user() -> str | None:
    try:
        import getpass

        return getpass.getuser()
    except Exception:  # noqa: BLE001 - best-effort audit attribution only
        return None
