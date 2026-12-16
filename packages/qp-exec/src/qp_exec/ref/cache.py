"""Exec-only REFERENCE market data cache backed by MarketDataSource (doc/03 §5)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from qp_contracts.ids import Symbol
from qp_contracts.model.market import InstrumentMeta, Quote, TradingCalendar
from qp_contracts.ports.data_source import MarketDataSource, Subscription


class RefSourceError(RuntimeError):
    """Raised when a non-REFERENCE adapter is wired into RefCache."""


@dataclass(frozen=True, slots=True)
class RefEntry:
    symbol: Symbol
    meta: InstrumentMeta | None
    quote: Quote | None
    quote_ref_gen: int
    ref_gen: int
    healthy: bool


class RefCache:
    """In-process REFERENCE cache for qp-exec pricing, limits, and calendar (isolated from qp-data/SIGNAL).

    `ref_gen` increments independently of `conn_instance` on:
    - session reconnect (`on_reconnect`)
    - same-connection snapshot refresh (`refresh_snapshot`)
    - resubscribe (`subscribe`)
    - outer `Quote.stale == True` (`on_quote`)
    """

    def __init__(self, source: MarketDataSource, *, max_symbols: int = 500) -> None:
        caps = source.caps()
        if "REFERENCE" not in caps.roles:
            raise RefSourceError(f"source {caps.source_id!r} does not declare REFERENCE role")
        if max_symbols < 1:
            raise ValueError(f"max_symbols must be >= 1, got {max_symbols}")
        self._source = source
        self._max_symbols = max_symbols
        self._ref_gen: int = 0
        self._healthy: bool = False
        self._calendar: TradingCalendar | None = None
        self._instruments: dict[str, InstrumentMeta] = {}
        self._quotes: dict[str, tuple[Quote, int]] = {}
        self._subscribed: tuple[Symbol, ...] = ()
        self._sub: Subscription | None = None

    @property
    def ref_gen(self) -> int:
        return self._ref_gen

    @property
    def healthy(self) -> bool:
        return self._healthy

    @property
    def calendar(self) -> TradingCalendar | None:
        return self._calendar

    @property
    def subscribed_symbols(self) -> tuple[Symbol, ...]:
        return self._subscribed

    def _bump_ref_gen(self) -> int:
        self._ref_gen += 1
        return self._ref_gen

    async def load_calendar(self, market: str = "CN_A") -> TradingCalendar:
        cal = await self._source.calendar(market=market)
        self._calendar = cal
        return cal

    async def ensure_instruments(self, symbols: Sequence[Symbol]) -> tuple[Symbol, ...]:
        """Fetch missing InstrumentMeta up to max_symbols capacity; overflow symbols remain uncached."""
        loaded: list[Symbol] = []
        for sym in symbols:
            if sym in self._instruments:
                loaded.append(sym)
                continue
            if len(self._instruments) >= self._max_symbols:
                continue
            self._instruments[sym] = await self._source.instrument(symbol=sym)
            loaded.append(sym)
        return tuple(loaded)

    async def subscribe(self, symbols: Sequence[Symbol]) -> int:
        """Subscribe to REFERENCE quotes (capped at max_symbols) and bump ref_gen on resubscribe."""
        unique = tuple(dict.fromkeys(symbols))[: self._max_symbols]
        if self._sub is not None:
            self._sub.close()
            self._sub = None
        self._bump_ref_gen()
        self._quotes.clear()
        self._subscribed = unique
        if unique:
            self._sub = await self._source.subscribe_quotes(unique, self.on_quote)
            self._healthy = True
        else:
            self._healthy = False
        return self._ref_gen

    async def refresh_snapshot(self, symbols: Sequence[Symbol]) -> int:
        """Same-connection snapshot refresh: bumps ref_gen to invalidate all prior quotes."""
        capped = tuple(dict.fromkeys(symbols))[: self._max_symbols]
        gen = self._bump_ref_gen()
        self._quotes.clear()
        if not capped:
            return gen
        snaps = await self._source.snapshot(symbols=capped)
        any_stale = False
        for q in snaps:
            self._quotes[q.symbol] = (q, gen)
            if q.stale:
                any_stale = True
        self._healthy = not any_stale
        if any_stale:
            self._bump_ref_gen()
        return self._ref_gen

    def on_reconnect(self) -> int:
        """Invalidate all cached quotes on session reconnect and bump ref_gen."""
        self._healthy = False
        self._quotes.clear()
        return self._bump_ref_gen()

    async def on_quote(self, quote: Quote) -> None:
        """Ingest a live REFERENCE quote; `stale=True` bumps ref_gen to invalidate prior prices."""
        if quote.stale:
            gen = self._bump_ref_gen()
            self._quotes[quote.symbol] = (quote, gen)
            self._healthy = False
            return
        self._healthy = True
        self._quotes[quote.symbol] = (quote, self._ref_gen)

    def get_meta(self, symbol: str) -> InstrumentMeta | None:
        return self._instruments.get(symbol)

    def get_quote(self, symbol: str) -> tuple[Quote | None, int]:
        entry = self._quotes.get(symbol)
        if entry is None:
            return None, self._ref_gen
        return entry

    def snapshot_for(self, symbol: Symbol) -> RefEntry:
        quote, qgen = self.get_quote(symbol)
        return RefEntry(
            symbol=symbol,
            meta=self._instruments.get(symbol),
            quote=quote,
            quote_ref_gen=qgen,
            ref_gen=self._ref_gen,
            healthy=self._healthy,
        )

    def check_fresh(
        self,
        symbol: str,
        *,
        now_us: int,
        max_age_ms: int,
        expected_ref_gen: int | None = None,
    ) -> tuple[bool, str | None]:
        """Validate reference health, ref_gen stability, non-stale flag, and quote age."""
        if not self._healthy or symbol not in self._quotes:
            return False, "REF_UNAVAILABLE"
        if expected_ref_gen is not None and self._ref_gen != expected_ref_gen:
            return False, "QUOTE_STALE"
        quote, qgen = self._quotes[symbol]
        max_age_us = max_age_ms * 1000
        is_stale = (
            qgen != self._ref_gen
            or quote.stale
            or now_us - quote.recv_us > max_age_us
            or (quote.age_ms is not None and quote.age_ms > max_age_ms)
        )
        return (False, "QUOTE_STALE") if is_stale else (True, None)

    def close(self) -> None:
        if self._sub is not None:
            self._sub.close()
            self._sub = None
        self._healthy = False
