"""Constrained domain identifier types, ASCII validation, and ClientKey formatting (doc/02 §2.1)."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from msgspec import Meta

INT64_MIN: int = -(1 << 63)
INT64_MAX: int = (1 << 63) - 1

STRATEGY_ID_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$"
BOOK_ID_PATTERN = r"^[a-z0-9_]{1,16}$"
PROFILE_NAME_PATTERN = r"^[a-z0-9_]{1,32}$"
BROKER_ID_PATTERN = r"^[a-z0-9_]{1,16}$"
ACCOUNT_ID_PATTERN = r"^[a-z0-9_]{1,32}$"
CLIENT_KEY_PATTERN = r"^[A-Za-z0-9_.:-]{1,64}$"
SYMBOL_PATTERN = r"^[0-9]{6}\.(?:SH|SZ)$"
TRADING_DAY_PATTERN = r"^[0-9]{8}$"
REPAY_SYMBOL_PATTERN = r"^[0-9A-Za-z._]{0,16}$"
SOURCE_ID_PATTERN = r"^[a-z0-9_]{1,32}$"
SHORT_STR_PATTERN = r"^[!-~](?:[ -~]{0,62}[!-~])?$"
# Same shape as ShortStr with a 96-char ceiling: scope_key strings (BOOK:<64>:<16> is 86 chars). Scope syntax itself is
# validated separately by qp_contracts.ctl.scope.parse_scope_key.
SCOPE_KEY_STR_PATTERN = r"^[!-~](?:[ -~]{0,94}[!-~])?$"
SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"
HEX16_PATTERN = r"^[0-9a-f]{32}$"
# 8-byte digest as 16 lowercase hex digits (qp-data history block digests).
HEX8_PATTERN = r"^[0-9a-f]{16}$"
RUN_ID_PATTERN = r"^[1-9][0-9]{0,17}:[1-9][0-9]{0,17}$"
REQUEST_KEY_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"

StrategyId = Annotated[str, Meta(pattern=STRATEGY_ID_PATTERN)]
BookId = Annotated[str, Meta(pattern=BOOK_ID_PATTERN)]
ProfileName = Annotated[str, Meta(pattern=PROFILE_NAME_PATTERN)]
BrokerId = Annotated[str, Meta(pattern=BROKER_ID_PATTERN)]
AccountId = Annotated[str, Meta(pattern=ACCOUNT_ID_PATTERN)]
ClientKey = Annotated[str, Meta(pattern=CLIENT_KEY_PATTERN)]
Symbol = Annotated[str, Meta(pattern=SYMBOL_PATTERN)]
TradingDay = Annotated[str, Meta(pattern=TRADING_DAY_PATTERN)]
RepaySymbol = Annotated[str, Meta(pattern=REPAY_SYMBOL_PATTERN)]
SourceId = Annotated[str, Meta(pattern=SOURCE_ID_PATTERN)]
ShortStr = Annotated[str, Meta(pattern=SHORT_STR_PATTERN)]
ScopeKeyStr = Annotated[str, Meta(pattern=SCOPE_KEY_STR_PATTERN)]
Sha256Hex = Annotated[str, Meta(pattern=SHA256_HEX_PATTERN)]
Hex16 = Annotated[str, Meta(pattern=HEX16_PATTERN)]
Hex8 = Annotated[str, Meta(pattern=HEX8_PATTERN)]
RunId = Annotated[str, Meta(pattern=RUN_ID_PATTERN)]
SessionGen = Annotated[str, Meta(pattern=RUN_ID_PATTERN)]
RequestKey = Annotated[str, Meta(pattern=REQUEST_KEY_PATTERN)]

Generation = Annotated[int, Meta(ge=1, le=INT64_MAX)]
TargetId = Annotated[int, Meta(ge=1, le=INT64_MAX)]
Int64 = Annotated[int, Meta(ge=INT64_MIN, le=INT64_MAX)]
NonNegI64 = Annotated[int, Meta(ge=0, le=INT64_MAX)]
PosI64 = Annotated[int, Meta(ge=1, le=INT64_MAX)]

IdKind = Literal[
    "strategy_id",
    "book",
    "profile",
    "broker_id",
    "account_id",
    "client_key",
    "symbol",
    "trading_day",
    "repay_symbol",
    "source_id",
    "short_str",
    "sha256_hex",
    "hex16",
    "hex8",
    "run_id",
    "session_gen",
    "request_key",
]

_PATTERNS: dict[IdKind, re.Pattern[str]] = {
    "strategy_id": re.compile(STRATEGY_ID_PATTERN, re.ASCII),
    "book": re.compile(BOOK_ID_PATTERN, re.ASCII),
    "profile": re.compile(PROFILE_NAME_PATTERN, re.ASCII),
    "broker_id": re.compile(BROKER_ID_PATTERN, re.ASCII),
    "account_id": re.compile(ACCOUNT_ID_PATTERN, re.ASCII),
    "client_key": re.compile(CLIENT_KEY_PATTERN, re.ASCII),
    "symbol": re.compile(SYMBOL_PATTERN, re.ASCII),
    "trading_day": re.compile(TRADING_DAY_PATTERN, re.ASCII),
    "repay_symbol": re.compile(REPAY_SYMBOL_PATTERN, re.ASCII),
    "source_id": re.compile(SOURCE_ID_PATTERN, re.ASCII),
    "short_str": re.compile(SHORT_STR_PATTERN, re.ASCII),
    "sha256_hex": re.compile(SHA256_HEX_PATTERN, re.ASCII),
    "hex16": re.compile(HEX16_PATTERN, re.ASCII),
    "hex8": re.compile(HEX8_PATTERN, re.ASCII),
    "run_id": re.compile(RUN_ID_PATTERN, re.ASCII),
    "session_gen": re.compile(RUN_ID_PATTERN, re.ASCII),
    "request_key": re.compile(REQUEST_KEY_PATTERN, re.ASCII),
}

_MAX_ACTOR_NO = 9_999
_MAX_SEQ = 10**18
_CID_RE = re.compile(r"^(c:)?([0-9]{8}):([1-9][0-9]{0,3}):([0-9]{6,19})$", re.ASCII)


def is_valid(kind: IdKind, value: object) -> bool:
    """Validate an identifier strictly with ASCII fullmatch (rejects trailing newlines and control chars)."""
    if not isinstance(value, str):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return False
    return _PATTERNS[kind].fullmatch(value) is not None


def format_cid(trading_day: str, actor_no: int, seq: int) -> str:
    """Format a monotonic client order key '{trading_day}:{actor_no}:{seq:06d}' (actor_no >= 1)."""
    if not is_valid("trading_day", trading_day):
        raise ValueError(f"invalid trading_day: {trading_day!r}")
    if isinstance(actor_no, bool) or not (1 <= actor_no <= _MAX_ACTOR_NO):
        raise ValueError(f"actor_no must be in [1, {_MAX_ACTOR_NO}], got {actor_no!r}")
    if isinstance(seq, bool) or not (1 <= seq <= _MAX_SEQ):
        raise ValueError(f"seq must be in [1, {_MAX_SEQ}], got {seq!r}")
    return f"{trading_day}:{actor_no}:{seq:06d}"


def format_cancel_key(trading_day: str, actor_no: int, seq: int) -> str:
    """Format a monotonic cancel key 'c:{trading_day}:{actor_no}:{seq:06d}'."""
    return "c:" + format_cid(trading_day, actor_no, seq)


def parse_client_key(key: str) -> tuple[Literal["cid", "cancel"], str, int, int]:
    """Parse a cid or cancel_key back into (kind, trading_day, actor_no, seq)."""
    if not is_valid("client_key", key):
        raise ValueError(f"invalid client key: {key!r}")
    match = _CID_RE.fullmatch(key)
    if match is None:
        raise ValueError(f"unrecognized client key structure: {key!r}")
    prefix, day, actor_s, seq_s = match.groups()
    actor_no = int(actor_s)
    seq = int(seq_s)
    if not (1 <= actor_no <= _MAX_ACTOR_NO) or not (1 <= seq <= _MAX_SEQ):
        raise ValueError(f"client key bounds exceeded: {key!r}")
    if seq_s != f"{seq:06d}":
        raise ValueError(f"non-canonical seq padding in client key: {key!r}")
    kind: Literal["cid", "cancel"] = "cancel" if prefix == "c:" else "cid"
    return kind, day, actor_no, seq


def format_session_gen(boot_seq: int, n: int) -> str:
    """Format '<boot_seq>:<n>' with both integers >= 1 (used by SessionGen and RunId)."""
    if isinstance(boot_seq, bool) or boot_seq < 1 or boot_seq > INT64_MAX:
        raise ValueError(f"boot_seq must be >= 1, got {boot_seq!r}")
    if isinstance(n, bool) or n < 1 or n > INT64_MAX:
        raise ValueError(f"n must be >= 1, got {n!r}")
    return f"{boot_seq}:{n}"
