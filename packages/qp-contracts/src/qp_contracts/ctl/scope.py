"""Strict colon-delimited scope_key parser and formatter for qp-ctl/1 (doc/04 §2.2, doc/02 §9)."""

from __future__ import annotations

from typing import Literal

from qp_contracts.ids import AccountId, BookId, StrategyId, Symbol, is_valid
from qp_contracts.model.base import QpStruct

ScopeKind = Literal["GLOBAL", "ACCOUNT", "SYMBOL", "STRATEGY", "BOOK"]


class Scope(QpStruct, frozen=True, kw_only=True):
    kind: ScopeKind
    account_id: AccountId | None = None
    symbol: Symbol | None = None
    strategy_id: StrategyId | None = None
    book: BookId | None = None


def parse_scope_key(scope_key: str) -> Scope:
    """Strictly parse GLOBAL / ACCOUNT:<a> / SYMBOL:<a>:<s> / STRATEGY:<s> / BOOK:<s>:<b>."""
    if scope_key == "GLOBAL":
        return Scope(kind="GLOBAL")
    parts = scope_key.split(":")
    head = parts[0]
    if head == "ACCOUNT" and len(parts) == 2 and is_valid("account_id", parts[1]):
        return Scope(kind="ACCOUNT", account_id=parts[1])
    if head == "SYMBOL" and len(parts) == 3 and is_valid("account_id", parts[1]) and is_valid("symbol", parts[2]):
        return Scope(kind="SYMBOL", account_id=parts[1], symbol=parts[2])
    if head == "STRATEGY" and len(parts) == 2 and is_valid("strategy_id", parts[1]):
        return Scope(kind="STRATEGY", strategy_id=parts[1])
    if head == "BOOK" and len(parts) == 3 and is_valid("strategy_id", parts[1]) and is_valid("book", parts[2]):
        return Scope(kind="BOOK", strategy_id=parts[1], book=parts[2])
    raise ValueError(f"invalid scope_key: {scope_key!r}")


def format_scope_key(scope: Scope) -> str:
    """Format Scope back into canonical scope_key such that format(parse(s)) == s."""
    if scope.kind == "GLOBAL":
        return "GLOBAL"
    if scope.kind == "ACCOUNT" and scope.account_id is not None:
        return f"ACCOUNT:{scope.account_id}"
    if scope.kind == "SYMBOL" and scope.account_id is not None and scope.symbol is not None:
        return f"SYMBOL:{scope.account_id}:{scope.symbol}"
    if scope.kind == "STRATEGY" and scope.strategy_id is not None:
        return f"STRATEGY:{scope.strategy_id}"
    if scope.kind == "BOOK" and scope.strategy_id is not None and scope.book is not None:
        return f"BOOK:{scope.strategy_id}:{scope.book}"
    raise ValueError(f"incomplete Scope: {scope!r}")


def cli_scope(scope_kind: str, target: str | None) -> str:
    """Convert CLI (--scope, --target) pair into a canonical scope_key."""
    if scope_kind == "GLOBAL":
        if target is not None:
            raise ValueError("GLOBAL scope must not provide --target")
        return "GLOBAL"
    if target is None or not target:
        raise ValueError(f"{scope_kind} scope requires --target")
    candidate = f"{scope_kind}:{target}"
    return format_scope_key(parse_scope_key(candidate))
