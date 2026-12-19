"""TickFlow external SIGNAL-only market data source adapter (doc/05 §2.1-§2.2, stdlib + qp_contracts only).

Live REST API (authenticated with the `x-api-key` header):
- `GET /v1/klines?symbol&period&start_time&end_time&count&adjust` (times in epoch ms, `count` <= 10000,
  `adjust` in none / forward / backward / forward_additive / backward_additive; the service defaults to forward,
  so `adjust` is always sent). The answer is columnar:
  `{"data": {"timestamp": [...], "open": [...], "high": [...], "low": [...], "close": [...], "volume": [...],
  "amount": [...]}}`. Native periods include 1m/5m/15m/30m/60m/1d; 120m is not native (rolled up from 60m).
  A minute bar is stamped with its window start; a daily bar with 00:00 (UTC+8) of its trading day. Rows that
  do not map onto a session window are rejected, so a different stamping convention fails closed.
- `GET /v1/quotes?symbols` -> `{"data": [{symbol, region, last_price, prev_close, open, high, low, volume, amount,
  timestamp, session?, ext?}]}` (prices / amount are JSON doubles in yuan, `volume` an integer, `timestamp` epoch
  ms). Polled every `poll_interval_ms` by a background task that runs while a subscription is open; the streaming
  `/v1/ws/stream` endpoint needs a WebSocket client and is not used by this stdlib-only adapter.
- `GET /v1/klines/ex-factors?symbols&start_time&end_time` -> `{"data": {symbol: [{ex_factor, timestamp}]}}`
  (read-only reference; qp-data never applies factors).
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import time
import urllib.parse
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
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
from qp_contracts.rules import (
    TICKFLOW_SDK_ADJUST_TYPE,
    TRIGGER_PERIOD_MINUTES,
    at_us,
    bar_windows,
    check_adjust_mode,
    is_bar_period,
    trading_day_of_us,
)
from qp_data.sources.base import (
    DataSourceError,
    ExternalSignalSourceMixin,
    SourceRole,
    ensure_signal_only_roles,
)
from qp_data.store.memory import build_bar_batch

_LOG = logging.getLogger("qp.data.tickflow")
PollErrorListener = Callable[[str], None]


def _default_now_us() -> int:
    return time.time_ns() // 1000


def _e4_verbatim(val: Any, field_name: str) -> int:
    """A field already in integer e4 units (`*_e4` keys): taken as-is, never rescaled."""
    if isinstance(val, bool) or not isinstance(val, int):
        raise DataSourceError("E_BAD_DATA", f"{field_name} must be an integer e4 value, got {val!r}")
    return val


def _yuan_to_e4(val: Any, field_name: str, *, round_half_up: bool) -> int:
    """A decimal yuan field of the REST API (`last_price`, `prev_close`, `amount`, ...), whether the JSON carried an
    integer (`10`) or a decimal (`10.15`, handed over as its source text): always scaled by 10_000.
    Prices must be exact at 4 places; amounts are rounded half-up."""
    dec = _decimal(val, field_name)
    scaled = dec * _E4
    if round_half_up:
        scaled = scaled.to_integral_value(rounding=ROUND_HALF_UP)
    elif scaled != scaled.to_integral_value():
        raise DataSourceError("E_BAD_DATA", f"{field_name}: {val!r} has more than 4 decimal places")
    if scaled < 0 or scaled > _INT64_MAX:
        raise DataSourceError("E_BAD_DATA", f"{field_name}: {val!r} out of range")
    return int(scaled)


def _opt_e4(
    raw: Mapping[str, Any], key_e4: str, key_dec: str | None = None, *, round_half_up: bool = False
) -> int | None:
    if key_e4 in raw and raw[key_e4] is not None:
        return _e4_verbatim(raw[key_e4], key_e4)
    if key_dec is not None and key_dec in raw and raw[key_dec] is not None:
        return _yuan_to_e4(raw[key_dec], key_dec, round_half_up=round_half_up)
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


def _int_tuple(raw: Mapping[str, Any], key: str) -> tuple[int, ...]:
    vals = raw.get(key)
    if vals is None:
        return ()
    if not isinstance(vals, (list, tuple)):
        raise DataSourceError("E_BAD_DATA", f"field '{key}' must be sequence")
    out: list[int] = []
    for x in vals:
        if isinstance(x, bool) or not isinstance(x, int):
            raise DataSourceError("E_BAD_DATA", f"field '{key}[]' must be int")
        out.append(x)
    return tuple(out)


_INT64_MAX = (1 << 63) - 1
_E4 = Decimal(10_000)
_E8 = Decimal(100_000_000)
_TICKFLOW_NATIVE: frozenset[str] = frozenset({"1m", "5m", "15m", "30m", "60m", "1d"})
_KLINE_COLUMNS = ("timestamp", "open", "high", "low", "close", "volume")


def _decimal(val: Any, what: str) -> Decimal:
    """Exact decimal of a JSON number (floats arrive as their source text); NaN / Inf / bool / null rejected."""
    if isinstance(val, bool) or val is None or isinstance(val, float):
        raise DataSourceError("E_BAD_DATA", f"{what}: invalid number {val!r}")
    try:
        dec = Decimal(val) if isinstance(val, (int, str)) else None
    except InvalidOperation as exc:
        raise DataSourceError("E_BAD_DATA", f"{what}: invalid number {val!r}") from exc
    if dec is None or not dec.is_finite():
        raise DataSourceError("E_BAD_DATA", f"{what}: invalid number {val!r}")
    return dec


def _price_e4(val: Any, what: str, *, adjusted: bool) -> int:
    """Prices as integer e4. Unadjusted prices must be exact at 4 places; adjusted ones are rounded half-up.

    Non-positive or out-of-range prices are `E_BAD_DATA` for raw prices and `E_ADJUST_RANGE` for adjusted ones.
    """
    dec = _decimal(val, what)
    if adjusted:
        scaled = (dec * _E4).to_integral_value(rounding=ROUND_HALF_UP)
    else:
        scaled = dec * _E4
        if scaled != scaled.to_integral_value():
            raise DataSourceError("E_BAD_DATA", f"{what}: {val!r} has more than 4 decimal places")
    code = "E_ADJUST_RANGE" if adjusted else "E_BAD_DATA"
    if scaled < 1 or scaled > _INT64_MAX:
        raise DataSourceError(code, f"{what}: price {val!r} out of range")
    return int(scaled)


def _amount_e4(val: Any, what: str) -> int:
    scaled = (_decimal(val, what) * _E4).to_integral_value(rounding=ROUND_HALF_UP)
    if scaled < 0 or scaled > _INT64_MAX:
        raise DataSourceError("E_BAD_DATA", f"{what}: amount {val!r} out of range")
    return int(scaled)


def _volume(val: Any, what: str) -> int:
    dec = _decimal(val, what)
    if dec != dec.to_integral_value() or dec < 0 or dec > _INT64_MAX:
        raise DataSourceError("E_BAD_DATA", f"{what}: volume {val!r} must be a non-negative integer")
    return int(dec)


def _kline_window(period: str, ts_ms: Any) -> tuple[int, int]:
    """Session window of a kline stamp: minute bars by their start, daily bars by their trading date."""
    if isinstance(ts_ms, bool) or not isinstance(ts_ms, int):
        raise DataSourceError("E_BAD_DATA", f"kline timestamp must be integer ms, got {ts_ms!r}")
    if not is_bar_period(period):
        raise DataSourceError("E_UNSUPPORTED", f"{period} is not a bar period")
    ts_us = ts_ms * 1000
    day = trading_day_of_us(ts_us)
    windows = bar_windows(day, period)
    if period == "1d":
        return windows[0]
    window = (ts_us, ts_us + TRIGGER_PERIOD_MINUTES[period] * 60_000_000)
    if window not in windows:
        raise DataSourceError("E_BAD_DATA", f"kline stamped {ts_ms} is not the start of a {period} window")
    return window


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
                headers["x-api-key"] = tok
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
    base_url: str = "https://api.tickflow.org"
    roles: frozenset[SourceRole] = field(default_factory=lambda: frozenset({"SIGNAL"}))
    max_symbols_per_call: int = 500
    has_native_seq: bool = False
    supports_tick_history: bool = False
    poll_interval_ms: int = 1000
    # Delay after the n-th consecutive failed quote poll (the last entry repeats); never shorter than the interval.
    poll_backoff_s: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)
    timeout_s: float = 5.0
    # Verified live: 1m/5m/15m/30m/60m/1d are native with adjust=forward; 120m is rolled up from 60m.
    native_bar_periods: frozenset[BarPeriod] = frozenset({"1m", "5m", "15m", "30m", "60m", "1d"})
    rollup_pairs: frozenset[tuple[BarPeriod, BarPeriod]] = frozenset({("120m", "60m")})
    supported_adjust_modes: frozenset[AdjustMode] = frozenset({"NONE", "FRONT_RATIO"})
    # A bar of the current day counts as finalised this long after its window ends; earlier days are final.
    final_lag_us: int = 60_000_000
    kline_count: int = 10_000

    def __post_init__(self) -> None:
        if not is_valid("source_id", self.source_id):
            raise ValueError(f"invalid source_id: {self.source_id!r}")
        ensure_signal_only_roles(self.source_id, self.roles)
        if self.max_symbols_per_call < 1:
            raise ValueError("max_symbols_per_call must be >= 1")
        if self.poll_interval_ms < 1:
            raise ValueError("poll_interval_ms must be >= 1")
        if not self.poll_backoff_s or any(not d > 0 for d in self.poll_backoff_s):
            raise ValueError("poll_backoff_s must be a non-empty sequence of positive delays")
        if not self.native_bar_periods <= _TICKFLOW_NATIVE:
            raise ValueError(f"TickFlow serves natively only {sorted(_TICKFLOW_NATIVE)}")
        if not 1 <= self.kline_count <= 10_000:
            raise ValueError("kline_count must be in [1, 10000]")
        if self.final_lag_us < 0:
            raise ValueError("final_lag_us must be >= 0")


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
        if not self.closed:
            self.closed = True
            self._owner._on_subscription_closed()


class TickFlowSource(ExternalSignalSourceMixin):
    """External TickFlow SIGNAL adapter implementing qp_contracts.ports.data_source.MarketDataSource.

    Strictly SIGNAL-only: refuses REFERENCE configuration and fails closed on calendar/instrument/snapshot.

    Live quotes: `subscribe_quotes` starts one background poll task (if none runs) that calls `poll_quotes_once`
    every `poll_interval_ms` (measured from the start of the previous poll; polls never overlap) and stops on its
    own once no subscription is open; `close()` cancels and awaits it. A failed poll never raises out of the task:
    it is logged (error code only, never request headers), reported to the `add_poll_error_listener` hooks and
    retried after `poll_backoff_s`. Quotes are delivered exactly as TickFlow stamped them; nothing is synthesised.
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
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._poll_wake = asyncio.Event()
        self._poll_error_listeners: list[PollErrorListener] = []
        self.poll_failures = 0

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
            supported_adjust_modes=self._config.supported_adjust_modes,
        )
        return DataCaps(**fields)

    def _check_open(self) -> None:
        if self._closed:
            raise DataSourceError("E_CLOSED", f"source {self._source_id!r} is closed")

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        """`GET /v1/klines` for one symbol, answered with exactly the requested adjustment and window range."""
        self._check_open()
        if len(req.symbols) != 1:
            raise DataSourceError("E_BAD_REQUEST", "history() serves one symbol per request")
        symbol = req.symbols[0]
        if check_adjust_mode(self.caps(), req.period, req.adjust_mode) is not None:
            raise DataSourceError("E_ADJUST_UNSUPPORTED", f"{req.period} history as {req.adjust_mode} is not served")
        if req.period == "tick":
            raise DataSourceError("E_UNSUPPORTED", "TickFlow has no tick history endpoint")
        if req.period not in self._config.native_bar_periods:
            raise DataSourceError("E_UNSUPPORTED", f"TickFlow has no native {req.period} klines")
        if req.end_us <= req.start_us:
            raise DataSourceError("E_BAD_REQUEST", "history end_us must be > start_us")
        payload = await self._transport.get_json(
            "v1/klines",
            {
                "symbol": symbol,
                "period": req.period,
                # Daily klines are stamped 00:00 (UTC+8) of their trading day: ask from that day's midnight.
                "start_time": str(
                    (at_us(trading_day_of_us(req.start_us), "00:00:00") if req.period == "1d" else req.start_us) // 1000
                ),
                "end_time": str((req.end_us - 1) // 1000),
                "count": str(self._config.kline_count),
                "adjust": TICKFLOW_SDK_ADJUST_TYPE[req.adjust_mode],
            },
        )
        data = payload.get("data")
        if not isinstance(data, Mapping):
            # A missing payload is a failed load, never an empty answer.
            raise DataSourceError("E_BAD_DATA", "klines response lacks the 'data' object")
        missing = [c for c in _KLINE_COLUMNS if not isinstance(data.get(c), list)]
        if missing:
            raise DataSourceError("E_BAD_DATA", f"klines response lacks columns {missing}")
        n = len(data["timestamp"])
        amount = data.get("amount")
        if amount is not None and not isinstance(amount, list):
            raise DataSourceError("E_BAD_DATA", "klines 'amount' must be a list")
        if any(len(data[c]) != n for c in _KLINE_COLUMNS) or (amount is not None and len(amount) != n):
            raise DataSourceError("E_BAD_DATA", "klines columns differ in length")
        if n > 0 and n >= self._config.kline_count:
            raise DataSourceError("E_BAD_DATA", f"klines answer hit the count limit {n}: the page may be partial")

        adjusted = req.adjust_mode != "NONE"
        now = self._now_us()
        today = trading_day_of_us(now)
        bars: list[Bar] = []
        for i in range(n):
            start, end = _kline_window(req.period, data["timestamp"][i])
            if not req.start_us <= start < req.end_us:
                continue
            if bars and start <= bars[-1].bar_start_us:
                raise DataSourceError("E_BAD_DATA", "klines rows must be strictly increasing")
            row = f"{symbol} {req.period} row {i}"
            day = trading_day_of_us(start)
            bars.append(
                Bar(
                    symbol=symbol,
                    period=req.period,
                    bar_start_us=start,
                    bar_end_us=end,
                    open_e4=_price_e4(data["open"][i], f"{row} open", adjusted=adjusted),
                    high_e4=_price_e4(data["high"][i], f"{row} high", adjusted=adjusted),
                    low_e4=_price_e4(data["low"][i], f"{row} low", adjusted=adjusted),
                    close_e4=_price_e4(data["close"][i], f"{row} close", adjusted=adjusted),
                    volume=_volume(data["volume"][i], f"{row} volume"),
                    amount_e4=0 if amount is None else _amount_e4(amount[i], f"{row} amount"),
                    source=self._source_id,
                    src_gen=self._src_gen,
                    derivation="NATIVE",
                    final=day < today or end + self._config.final_lag_us <= now,
                )
            )
        return build_bar_batch(
            symbol,
            req.period,
            bars,
            adjust_mode=req.adjust_mode,
            anchor_day=today if req.adjust_mode in ("FRONT", "FRONT_RATIO") else None,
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
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.get_running_loop().create_task(
                self._poll_loop(), name=f"tickflow-quotes-{self._source_id}"
            )
        return sub

    def add_poll_error_listener(self, listener: PollErrorListener) -> None:
        """`listener(code)` after every failed background quote poll (`code` is a short error code, no secrets)."""
        self._poll_error_listeners.append(listener)

    @property
    def polling(self) -> bool:
        return self._poll_task is not None and not self._poll_task.done()

    def _on_subscription_closed(self) -> None:
        self._subs = [s for s in self._subs if not s.closed]
        self._poll_wake.set()

    def _report_poll_error(self, code: str) -> None:
        for listener in tuple(self._poll_error_listeners):
            try:
                listener(code)
            except Exception as exc:
                _LOG.warning("%s quote poll error listener failed: %s", self._source_id, type(exc).__name__)

    def _poll_delay_s(self, failures: int) -> float:
        interval = self._config.poll_interval_ms / 1000
        if failures == 0:
            return interval
        backoff = self._config.poll_backoff_s
        return max(interval, backoff[min(failures, len(backoff)) - 1])

    async def _poll_loop(self) -> None:
        loop = asyncio.get_running_loop()
        failures = 0
        last_code: str | None = None
        while not self._closed:
            self._poll_wake.clear()
            if not any(not s.closed for s in self._subs):
                return
            started = loop.time()
            code: str | None = None
            try:
                await self.poll_quotes_once()
            except Exception as exc:
                # Only the code leaves this block: upstream exception texts are never logged or forwarded.
                code = exc.code if isinstance(exc, DataSourceError) else type(exc).__name__
            if code is None:
                if failures:
                    _LOG.info("%s quote poll recovered after %d failure(s)", self._source_id, failures)
                failures, last_code = 0, None
                delay = max(0.0, self._poll_delay_s(0) - (loop.time() - started))
            else:
                failures += 1
                self.poll_failures += 1
                if failures == 1 or code != last_code:
                    _LOG.warning("%s quote poll failed (%s), retrying with backoff", self._source_id, code)
                last_code = code
                self._report_poll_error(code)
                delay = self._poll_delay_s(failures)
            # A closed subscription wakes the wait early so the task ends without waiting out the interval.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._poll_wake.wait(), timeout=delay)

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
            exch_ts_ms=_req_int(raw, "exch_ts_ms" if "exch_ts_ms" in raw else "timestamp"),
            recv_us=self._now_us() if recv_us is None else recv_us,
            last_e4=_opt_e4(raw, "last_e4", "last_price" if "last_price" in raw else "last"),
            open_e4=_opt_e4(raw, "open_e4", "open"),
            high_e4=_opt_e4(raw, "high_e4", "high"),
            low_e4=_opt_e4(raw, "low_e4", "low"),
            prev_close_e4=_opt_e4(raw, "prev_close_e4", "prev_close"),
            volume=_opt_int(raw, "volume"),
            amount_e4=_opt_e4(raw, "amount_e4", "amount", round_half_up=True),
            bid_px_e4=_int_tuple(raw, "bid_px_e4"),
            bid_vol=_int_tuple(raw, "bid_vol"),
            ask_px_e4=_int_tuple(raw, "ask_px_e4"),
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
        """Fetch one batch of latest quotes for active subscribed symbols via transport (one poll at a time)."""
        async with self._poll_lock:
            return await self._poll_quotes()

    async def _poll_quotes(self) -> tuple[Quote, ...]:
        self._check_open()
        wanted = sorted({sym for s in self._subs if not s.closed for sym in s.symbols})
        if not wanted:
            return ()
        payload = await self._transport.get_json("v1/quotes", {"symbols": ",".join(wanted)})
        raw_quotes = payload.get("data")
        if not isinstance(raw_quotes, list):
            raise DataSourceError("E_BAD_DATA", "quotes payload 'data' must be list")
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
            "v1/klines/ex-factors",
            {
                "symbols": ",".join(symbols),
                "start_time": str(at_us(start_day, "00:00:00") // 1000),
                "end_time": str(at_us(end_day, "23:59:59") // 1000),
            },
        )
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise DataSourceError("E_BAD_DATA", "ex-factors payload 'data' must be an object")
        factors: list[DividendFactor] = []
        for sym, entries in sorted(data.items()):
            if not isinstance(sym, str) or not isinstance(entries, list):
                raise DataSourceError("E_BAD_DATA", "ex-factors entries must be lists keyed by symbol")
            for item in entries:
                if not isinstance(item, Mapping):
                    raise DataSourceError("E_BAD_DATA", "ex-factor entry must be object")
                ts = item.get("timestamp")
                if isinstance(ts, bool) or not isinstance(ts, int):
                    raise DataSourceError("E_BAD_DATA", "ex-factor entry lacks an integer timestamp")
                factor_e8 = int((_decimal(item.get("ex_factor"), "ex_factor") * _E8).to_integral_value(ROUND_HALF_UP))
                if factor_e8 < 1:
                    raise DataSourceError("E_BAD_DATA", "ex_factor must be positive")
                ex_date = trading_day_of_us(ts * 1000)
                if start_day <= ex_date <= end_day:
                    factors.append(
                        DividendFactor(symbol=sym, ex_date=ex_date, factor_e8=factor_e8, source=self._source_id)
                    )
        return tuple(factors)

    async def close(self) -> None:
        self._closed = True
        for sub in self._subs:
            sub.closed = True
        self._subs.clear()
        task, self._poll_task = self._poll_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
