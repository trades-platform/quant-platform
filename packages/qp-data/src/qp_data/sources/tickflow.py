"""TickFlow external SIGNAL-only market data source adapter (doc/05 §2.1-§2.2, stdlib + qp_contracts only)."""

from __future__ import annotations

import asyncio
import http.client
import json
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol

from qp_contracts.enums import AdjustMode, BarPeriod
from qp_contracts.ids import SourceId, Symbol, TradingDay, is_valid
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import (
    Bar,
    BarBatch,
    DividendFactor,
    HistoryRequest,
    Quote,
    TickBatch,
)
from qp_contracts.money import to_e4
from qp_contracts.rules import bar_windows, check_adjust_mode, is_bar_period, trading_day_of_us
from qp_data.sources.base import (
    DataSourceError,
    ExternalSignalSourceMixin,
    SourceRole,
    ensure_signal_only_roles,
)
from qp_data.store.memory import build_bar_batch, build_tick_batch


def _default_now_us() -> int:
    return time.time_ns() // 1000


def _parse_e4(val: Any, field_name: str) -> int:
    if isinstance(val, bool):
        raise DataSourceError("E_BAD_DATA", f"{field_name} must not be bool")
    if isinstance(val, int):
        return val
    if isinstance(val, (str, Decimal)):
        try:
            return to_e4(val)
        except Exception as exc:
            raise DataSourceError("E_BAD_DATA", f"invalid decimal for {field_name}: {exc}") from exc
    raise DataSourceError("E_BAD_DATA", f"unsupported type for {field_name}: {type(val).__name__}")


def _opt_e4(raw: Mapping[str, Any], key_e4: str, key_dec: str | None = None) -> int | None:
    if key_e4 in raw and raw[key_e4] is not None:
        return _parse_e4(raw[key_e4], key_e4)
    if key_dec is not None and key_dec in raw and raw[key_dec] is not None:
        return _parse_e4(raw[key_dec], key_dec)
    return None


def _opt_int(raw: Mapping[str, Any], key: str) -> int | None:
    val = raw.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise DataSourceError("E_BAD_DATA", f"field '{key}' must be int")
    return val


def _req_int(raw: Mapping[str, Any], key: str) -> int:
    val = _opt_int(raw, key)
    if val is None:
        raise DataSourceError("E_BAD_DATA", f"missing required int field '{key}'")
    return val


def _int_tuple(raw: Mapping[str, Any], key: str, *, parse_e4: bool = False) -> tuple[int, ...]:
    vals = raw.get(key)
    if vals is None:
        return ()
    if not isinstance(vals, (list, tuple)):
        raise DataSourceError("E_BAD_DATA", f"field '{key}' must be sequence")
    if parse_e4:
        return tuple(_parse_e4(x, f"{key}[]") for x in vals)
    out: list[int] = []
    for x in vals:
        if isinstance(x, bool) or not isinstance(x, int):
            raise DataSourceError("E_BAD_DATA", f"field '{key}[]' must be int")
        out.append(x)
    return tuple(out)


def _req_bool(raw: Mapping[str, Any], key: str) -> bool:
    """Strict boolean: a missing key or any non-bool (e.g. the string "false") is malformed, never True."""
    if key not in raw:
        raise DataSourceError("E_BAD_DATA", f"missing required bool field '{key}'")
    val = raw[key]
    if not isinstance(val, bool):
        raise DataSourceError("E_BAD_DATA", f"field '{key}' must be a JSON boolean")
    return val


def _opt_bool(raw: Mapping[str, Any], key: str, *, default: bool) -> bool:
    if key not in raw:
        return default
    return _req_bool(raw, key)


def _check_bar_rows(period: str, bars: Sequence[Bar]) -> None:
    """Rows strictly increasing without duplicates; seven-period rows exactly on their session windows."""
    for prev, cur in zip(bars, bars[1:], strict=False):
        if cur.bar_start_us <= prev.bar_start_us:
            raise DataSourceError("E_BAD_DATA", "bar rows must be strictly increasing by bar_start_us")
    if not is_bar_period(period):
        return
    for bar in bars:
        day = trading_day_of_us(bar.bar_start_us)
        if (bar.bar_start_us, bar.bar_end_us) not in bar_windows(day, period):
            raise DataSourceError(
                "E_BAD_DATA", f"bar row ({bar.bar_start_us}, {bar.bar_end_us}) is not a {period} window"
            )


class TickFlowTransport(Protocol):
    """Injectable transport seam for TickFlow API calls (unit tests inject fake transports)."""

    async def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]: ...


class StdlibHttpTransport:
    """Pure stdlib http.client transport with explicit http/https validation and redacted errors."""

    def __init__(
        self,
        base_url: str,
        *,
        token_provider: Callable[[], str] | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"base_url must be http:// or https://, got {base_url!r}")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("base_url must not contain embedded credentials")
        self._scheme = parsed.scheme
        self._host = parsed.hostname or ""
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._token_provider = token_provider
        self._timeout_s = timeout_s

    def _sync_get(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        query = urllib.parse.urlencode(sorted(params.items()))
        full_path = f"{self._base_path}/{path.lstrip('/')}"
        if query:
            full_path = f"{full_path}?{query}"
        headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "qp-data-tickflow/1"}
        if self._token_provider is not None:
            tok = self._token_provider()
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
        conn: http.client.HTTPConnection
        if self._scheme == "https":
            conn = http.client.HTTPSConnection(self._host, self._port, timeout=self._timeout_s)
        else:
            conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout_s)
        try:
            conn.request("GET", full_path, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                raise DataSourceError("E_UPSTREAM_HTTP", f"TickFlow HTTP {resp.status} on {path}")
        except DataSourceError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise DataSourceError("E_UPSTREAM_IO", f"TickFlow request failed on {path}: {exc}") from exc
        finally:
            conn.close()
        try:
            parsed = json.loads(body.decode("utf-8"), parse_float=str)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DataSourceError("E_BAD_DATA", f"invalid JSON from TickFlow {path}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise DataSourceError("E_BAD_DATA", f"TickFlow {path} payload must be JSON object")
        return parsed

    async def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        return await asyncio.to_thread(self._sync_get, path, params)


@dataclass(frozen=True, slots=True)
class TickFlowConfig:
    source_id: SourceId = "tickflow"
    base_url: str = "https://api.tickflow.invalid"
    roles: frozenset[SourceRole] = field(default_factory=lambda: frozenset({"SIGNAL"}))
    max_symbols_per_call: int = 500
    has_native_seq: bool = True
    supports_tick_history: bool = True
    poll_interval_ms: int = 1000
    timeout_s: float = 5.0
    # History capabilities stay closed until verified against the live service.
    native_bar_periods: frozenset[BarPeriod] = frozenset()
    rollup_pairs: frozenset[tuple[BarPeriod, BarPeriod]] = frozenset()
    stable_final_history: bool = False
    supported_adjust_modes: frozenset[AdjustMode] = frozenset({"NONE"})

    def __post_init__(self) -> None:
        if not is_valid("source_id", self.source_id):
            raise ValueError(f"invalid source_id: {self.source_id!r}")
        ensure_signal_only_roles(self.source_id, self.roles)
        if self.max_symbols_per_call < 1:
            raise ValueError("max_symbols_per_call must be >= 1")
        if self.poll_interval_ms < 1:
            raise ValueError("poll_interval_ms must be >= 1")
        if self.supported_adjust_modes != frozenset({"NONE"}):
            # REST v1/history has no verified adjustment parameter yet: never label unadjusted rows as adjusted.
            raise ValueError("TickFlow serves only NONE until its REST adjustment parameter is verified")


class _TickFlowSubscription:
    def __init__(
        self,
        owner: TickFlowSource,
        symbols: frozenset[Symbol],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> None:
        self._owner = owner
        self.symbols = symbols
        self.on_quote = on_quote
        self.closed = False

    def close(self) -> None:
        self.closed = True


class TickFlowSource(ExternalSignalSourceMixin):
    """External TickFlow SIGNAL adapter implementing qp_contracts.ports.data_source.MarketDataSource.

    Strictly SIGNAL-only: refuses REFERENCE configuration and fails closed on calendar/instrument/snapshot.
    """

    def __init__(
        self,
        config: TickFlowConfig,
        *,
        transport: TickFlowTransport | None = None,
        token_provider: Callable[[], str] | None = None,
        now_us_fn: Callable[[], int] | None = None,
    ) -> None:
        ensure_signal_only_roles(config.source_id, config.roles)
        self._config = config
        self._source_id: SourceId = config.source_id
        self._transport: TickFlowTransport = transport or StdlibHttpTransport(
            config.base_url,
            token_provider=token_provider,
            timeout_s=config.timeout_s,
        )
        self._now_us = now_us_fn or _default_now_us
        self._src_gen: int = 1
        self._subs: list[_TickFlowSubscription] = []
        self._closed: bool = False

    @property
    def src_gen(self) -> int:
        return self._src_gen

    def bump_src_gen(self) -> int:
        """Increment source generation upon upstream stream reconnect."""
        self._src_gen += 1
        return self._src_gen

    def caps(self) -> DataCaps:
        base = self._make_signal_caps(
            max_symbols_per_call=self._config.max_symbols_per_call,
            has_native_seq=self._config.has_native_seq,
            supports_tick_history=self._config.supports_tick_history,
        )
        fields: dict[str, Any] = {name: getattr(base, name) for name in DataCaps.__struct_fields__}
        fields.update(
            native_bar_periods=self._config.native_bar_periods,
            rollup_pairs=self._config.rollup_pairs,
            stable_final_history=self._config.stable_final_history,
            supported_adjust_modes=self._config.supported_adjust_modes,
        )
        return DataCaps(**fields)

    def _check_open(self) -> None:
        if self._closed:
            raise DataSourceError("E_CLOSED", f"source {self._source_id!r} is closed")

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        self._check_open()
        if not req.symbols or len(req.symbols) > self._config.max_symbols_per_call:
            raise DataSourceError(
                "E_BAD_REQUEST",
                f"symbols count {len(req.symbols)} outside [1, {self._config.max_symbols_per_call}]",
            )
        if len(req.symbols) != 1:
            raise DataSourceError("E_BAD_REQUEST", "history() serves one symbol per BarBatch/TickBatch request")
        symbol = req.symbols[0]
        if req.period == "tick" and not self._config.supports_tick_history:
            raise DataSourceError("E_UNSUPPORTED", "tick history disabled in TickFlowConfig")
        if check_adjust_mode(self.caps(), req.period, req.adjust_mode) is not None:
            raise DataSourceError("E_ADJUST_UNSUPPORTED", f"{req.period} history as {req.adjust_mode} is not served")

        payload = await self._transport.get_json(
            "v1/history",
            {
                "symbol": symbol,
                "period": req.period,
                "start_us": str(req.start_us),
                "end_us": str(req.end_us),
            },
        )
        raw_gaps = payload.get("gaps", [])
        gaps = tuple((int(g[0]), int(g[1])) for g in raw_gaps) if isinstance(raw_gaps, list) else ()
        if req.period == "tick":
            rows = payload.get("ticks", [])
            if not isinstance(rows, list):
                raise DataSourceError("E_BAD_DATA", "tick history 'ticks' must be list")
            ts_list: list[int] = []
            px_list: list[int] = []
            vol_list: list[int] = []
            amt_list: list[int] = []
            for row in rows:
                if not isinstance(row, Mapping):
                    raise DataSourceError("E_BAD_DATA", "tick row must be object")
                ts_list.append(_req_int(row, "exch_ts_ms"))
                px_val = _opt_e4(row, "last_e4", "last")
                if px_val is None:
                    raise DataSourceError("E_BAD_DATA", "tick row missing last price")
                px_list.append(px_val)
                vol_list.append(_req_int(row, "volume"))
                amt_val = _opt_e4(row, "amount_e4", "amount")
                amt_list.append(0 if amt_val is None else amt_val)
            cols: dict[str, tuple[int, ...]] = {
                "exch_ts_ms": tuple(ts_list),
                "last_e4": tuple(px_list),
                "volume": tuple(vol_list),
                "amount_e4": tuple(amt_list),
            }
            return build_tick_batch(
                symbol,
                cols,
                [self._source_id] * len(ts_list),
                derivation="NATIVE",
                gaps=gaps,
            )

        if "bars" not in payload:
            # A missing key is a failed load, never an empty answer.
            raise DataSourceError("E_BAD_DATA", "bar history response lacks 'bars'")
        raw_bars = payload["bars"]
        if not isinstance(raw_bars, list):
            raise DataSourceError("E_BAD_DATA", "bar history 'bars' must be list")
        bars: list[Bar] = []
        for row in raw_bars:
            if not isinstance(row, Mapping):
                raise DataSourceError("E_BAD_DATA", "bar row must be object")
            bars.append(self._bar_row(symbol, req.period, row))
        _check_bar_rows(req.period, bars)
        return build_bar_batch(symbol, req.period, bars, gaps=gaps)

    def _bar_row(self, symbol: Symbol, period: str, row: Mapping[str, Any]) -> Bar:
        open_e4 = _opt_e4(row, "open_e4", "open")
        high_e4 = _opt_e4(row, "high_e4", "high")
        low_e4 = _opt_e4(row, "low_e4", "low")
        close_e4 = _opt_e4(row, "close_e4", "close")
        if open_e4 is None or high_e4 is None or low_e4 is None or close_e4 is None:
            raise DataSourceError("E_BAD_DATA", "bar row missing OHLC price")
        if min(open_e4, high_e4, low_e4, close_e4) < 1:
            raise DataSourceError("E_BAD_DATA", "bar row has a non-positive OHLC price")
        amt_e4 = _opt_e4(row, "amount_e4", "amount")
        return Bar(
            symbol=symbol,
            period=period,
            bar_start_us=_req_int(row, "bar_start_us"),
            bar_end_us=_req_int(row, "bar_end_us"),
            open_e4=open_e4,
            high_e4=high_e4,
            low_e4=low_e4,
            close_e4=close_e4,
            volume=_req_int(row, "volume"),
            amount_e4=0 if amt_e4 is None else amt_e4,
            source=self._source_id,
            src_gen=self._src_gen,
            derivation="NATIVE",
            final=_req_bool(row, "final"),
            complete=_opt_bool(row, "complete", default=True),
        )

    async def subscribe_quotes(
        self,
        symbols: Sequence[Symbol],
        on_quote: Callable[[Quote], Awaitable[None]],
    ) -> _TickFlowSubscription:
        self._check_open()
        if not symbols or len(symbols) > self._config.max_symbols_per_call:
            raise DataSourceError(
                "E_BAD_REQUEST",
                f"symbols count {len(symbols)} outside [1, {self._config.max_symbols_per_call}]",
            )
        sub = _TickFlowSubscription(self, frozenset(symbols), on_quote)
        self._subs.append(sub)
        return sub

    def parse_quote(self, raw: Mapping[str, Any], *, recv_us: int | None = None) -> Quote:
        """Convert a raw TickFlow JSON quote dict into a strict Quote DTO with native (src_gen, src_seq)."""
        symbol = raw.get("symbol")
        if not isinstance(symbol, str) or not is_valid("symbol", symbol):
            raise DataSourceError("E_BAD_DATA", f"invalid symbol in quote: {symbol!r}")
        seq = _opt_int(raw, "seq") if self._config.has_native_seq else None
        gen = _opt_int(raw, "src_gen")
        effective_gen = self._src_gen if gen is None else gen
        return Quote(
            symbol=symbol,
            exch_ts_ms=_req_int(raw, "exch_ts_ms"),
            recv_us=self._now_us() if recv_us is None else recv_us,
            last_e4=_opt_e4(raw, "last_e4", "last"),
            open_e4=_opt_e4(raw, "open_e4", "open"),
            high_e4=_opt_e4(raw, "high_e4", "high"),
            low_e4=_opt_e4(raw, "low_e4", "low"),
            prev_close_e4=_opt_e4(raw, "prev_close_e4", "prev_close"),
            volume=_opt_int(raw, "volume"),
            amount_e4=_opt_e4(raw, "amount_e4", "amount"),
            bid_px_e4=_int_tuple(raw, "bid_px_e4", parse_e4=True),
            bid_vol=_int_tuple(raw, "bid_vol"),
            ask_px_e4=_int_tuple(raw, "ask_px_e4", parse_e4=True),
            ask_vol=_int_tuple(raw, "ask_vol"),
            source=self._source_id,
            src_gen=effective_gen,
            src_seq=seq,
            stale=bool(raw.get("stale", False)),
        )

    async def ingest_raw_quote(self, raw: Mapping[str, Any], *, recv_us: int | None = None) -> Quote:
        """Parse and fan out an upstream raw quote payload to active subscribers."""
        self._check_open()
        quote = self.parse_quote(raw, recv_us=recv_us)
        for sub in tuple(self._subs):
            if not sub.closed and quote.symbol in sub.symbols:
                await sub.on_quote(quote)
        return quote

    async def poll_quotes_once(self) -> tuple[Quote, ...]:
        """Fetch one batch of latest quotes for active subscribed symbols via transport."""
        self._check_open()
        wanted = sorted({sym for s in self._subs if not s.closed for sym in s.symbols})
        if not wanted:
            return ()
        payload = await self._transport.get_json("v1/quotes", {"symbols": ",".join(wanted)})
        raw_quotes = payload.get("quotes", [])
        if not isinstance(raw_quotes, list):
            raise DataSourceError("E_BAD_DATA", "quotes payload 'quotes' must be list")
        out: list[Quote] = []
        now = self._now_us()
        for raw in raw_quotes:
            if not isinstance(raw, Mapping):
                raise DataSourceError("E_BAD_DATA", "quote entry must be object")
            out.append(await self.ingest_raw_quote(raw, recv_us=now))
        return tuple(out)

    async def dividend_factors(
        self,
        *,
        symbols: Sequence[Symbol],
        start_day: TradingDay,
        end_day: TradingDay,
    ) -> tuple[DividendFactor, ...]:
        self._check_open()
        if not symbols or len(symbols) > self._config.max_symbols_per_call:
            raise DataSourceError("E_BAD_REQUEST", "invalid symbols count for dividend_factors")
        payload = await self._transport.get_json(
            "v1/dividends",
            {"symbols": ",".join(symbols), "start_day": start_day, "end_day": end_day},
        )
        raw_items = payload.get("factors", [])
        if not isinstance(raw_items, list):
            raise DataSourceError("E_BAD_DATA", "dividend payload 'factors' must be list")
        factors: list[DividendFactor] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                raise DataSourceError("E_BAD_DATA", "dividend row must be object")
            sym = item.get("symbol")
            ex_date = item.get("ex_date")
            if not isinstance(sym, str) or not isinstance(ex_date, str):
                raise DataSourceError("E_BAD_DATA", "dividend row missing symbol or ex_date")
            factors.append(
                DividendFactor(
                    symbol=sym,
                    ex_date=ex_date,
                    factor_e8=_req_int(item, "factor_e8"),
                    source=self._source_id,
                )
            )
        return tuple(factors)

    async def close(self) -> None:
        self._closed = True
        for sub in self._subs:
            sub.close()
        self._subs.clear()
