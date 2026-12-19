"""TickFlow live quotes: the background poll a subscription starts, its pacing, failures and shutdown."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Any

import pytest

from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.market import Quote, TradingCalendar
from qp_contracts.rules import at_us
from qp_data.service import SourceRouter
from qp_data.sources import DataSourceError, TickFlowConfig, TickFlowSource

DAY: TradingDay = "20261216"
SYM: Symbol = "600000.SH"
ETF: Symbol = "510880.SH"
TS_MS = at_us(DAY, "10:15:03") // 1000

# A `GET /v1/quotes` answer as TickFlow documents it, decoded the way the stdlib transport decodes it
# (`json.loads(..., parse_float=str)`): doubles arrive as their source text, `timestamp` is epoch milliseconds.
REAL_BODY = (
    '{"data": [{"symbol": "600000.SH", "region": "CN", "last_price": 10.15, "prev_close": 10.0, "open": 10.02,'
    ' "high": 10.2, "low": 9.98, "volume": 123456700, "amount": 1253086214.35, "timestamp": TS,'
    ' "session": "regular", "ext": {"type": "cn_equity", "name": "x", "change_pct": 0.015, "amplitude": null}},'
    ' {"symbol": "510880.SH", "region": "CN", "last_price": 3.125, "prev_close": 3.1, "open": 3.1, "high": 3.13,'
    ' "low": 3.098, "volume": 0, "amount": 0, "timestamp": TS, "session": "closed", "ext": null}]}'
).replace("TS", str(TS_MS))


def real_payload() -> dict[str, Any]:
    out: dict[str, Any] = json.loads(REAL_BODY, parse_float=str)
    return out


class Transport:
    """Scripted `/v1/quotes` transport: each call takes the next step (a payload or an exception to raise)."""

    def __init__(self, *steps: Any, gate: asyncio.Event | None = None) -> None:
        self.steps = list(steps)
        self.gate = gate
        self.calls: list[Mapping[str, str]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.called = asyncio.Event()

    async def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        assert path == "v1/quotes"
        self.calls.append(dict(params))
        self.called.set()
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                await self.gate.wait()
            await asyncio.sleep(0)
            step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
            if isinstance(step, BaseException):
                raise step
            return dict(step)
        finally:
            self.in_flight -= 1


def source(transport: Transport, **cfg: Any) -> TickFlowSource:
    cfg.setdefault("poll_interval_ms", 10)
    cfg.setdefault("poll_backoff_s", (0.02, 0.05))
    return TickFlowSource(TickFlowConfig(**cfg), transport=transport, now_us_fn=lambda: TS_MS * 1000 + 7)


async def until(cond: Any, timeout: float = 2.0) -> None:
    async def wait() -> None:
        while not cond():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), timeout)


def test_parse_quote_matches_the_documented_quotes_payload() -> None:
    src = TickFlowSource(TickFlowConfig(), transport=Transport({"data": []}))
    rows = real_payload()["data"]
    q = src.parse_quote(rows[0], recv_us=5)
    assert (q.symbol, q.exch_ts_ms, q.recv_us, q.source, q.src_gen, q.src_seq, q.stale) == (
        SYM,
        TS_MS,
        5,
        "tickflow",
        1,
        None,
        False,
    )
    assert (q.last_e4, q.prev_close_e4, q.open_e4, q.high_e4, q.low_e4) == (101_500, 100_000, 100_200, 102_000, 99_800)
    assert q.volume == 123_456_700 and q.amount_e4 == 12_530_862_143_500
    etf = src.parse_quote(rows[1], recv_us=5)
    assert (etf.last_e4, etf.low_e4, etf.volume, etf.amount_e4) == (31_250, 30_980, 0, 0)
    with pytest.raises(DataSourceError) as bad:
        src.parse_quote({**rows[0], "timestamp": str(TS_MS)})
    assert bad.value.code == "E_BAD_DATA"


def test_subscribing_starts_polling_at_the_interval_and_closing_the_last_subscription_stops_it() -> None:
    transport = Transport(real_payload())
    src = source(transport)
    seen: list[Quote] = []

    async def on_quote(q: Quote) -> None:
        seen.append(q)

    async def scenario() -> None:
        assert not src.polling
        sub = await src.subscribe_quotes([SYM, ETF], on_quote)
        assert src.polling
        await until(lambda: len(transport.calls) >= 3)
        assert transport.calls[0] == {"symbols": f"{ETF},{SYM}"}
        # Quotes are delivered as TickFlow stamped them: exchange time untouched, never marked fresh by the adapter.
        assert {q.exch_ts_ms for q in seen} == {TS_MS} and not any(q.stale for q in seen)
        # A make-before-break resubscribe keeps the single poll task.
        task = src._poll_task
        sub2 = await src.subscribe_quotes([SYM], on_quote)
        sub.close()
        assert src._poll_task is task and src.polling
        await until(lambda: transport.calls[-1] == {"symbols": SYM})
        sub2.close()
        await until(lambda: not src.polling)
        polls = len(transport.calls)
        await asyncio.sleep(0.05)
        assert len(transport.calls) == polls and transport.max_in_flight == 1
        await src.close()

    asyncio.run(scenario())


def test_polls_never_overlap_even_with_a_manual_poll() -> None:
    gate = asyncio.Event()
    transport = Transport(real_payload(), gate=gate)
    src = source(transport, poll_interval_ms=1)

    async def on_quote(q: Quote) -> None:
        return None

    async def scenario() -> None:
        await src.subscribe_quotes([SYM], on_quote)
        await asyncio.wait_for(transport.called.wait(), 1)
        manual = asyncio.ensure_future(src.poll_quotes_once())
        await asyncio.sleep(0.05)
        # The background poll is stuck upstream: neither it nor the manual poll starts another request.
        assert len(transport.calls) == 1 and transport.in_flight == 1
        gate.set()
        assert len(await manual) == 2
        await until(lambda: len(transport.calls) >= 5)
        assert transport.max_in_flight == 1
        await src.close()

    asyncio.run(scenario())


def test_failed_polls_back_off_report_a_code_and_recover_without_leaking_secrets(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = "tf-api-key-value"
    transport = Transport(
        DataSourceError("E_UPSTREAM_HTTP", "TickFlow HTTP 503 on v1/quotes"),
        DataSourceError("E_UPSTREAM_HTTP", "TickFlow HTTP 503 on v1/quotes"),
        RuntimeError(f"x-api-key: {marker}"),
        real_payload(),
    )
    src = source(transport, poll_backoff_s=(0.05, 0.1))
    delays: list[float] = []
    orig_delay = src._poll_delay_s

    def record_delay(failures: int) -> float:
        delay = orig_delay(failures)
        if failures > 0:
            delays.append(delay)
        return delay

    monkeypatch.setattr(src, "_poll_delay_s", record_delay)
    codes: list[str] = []
    src.add_poll_error_listener(codes.append)
    src.add_poll_error_listener(lambda code: (_ for _ in ()).throw(ValueError("listener bug")))
    seen: list[Quote] = []

    async def on_quote(q: Quote) -> None:
        seen.append(q)

    async def scenario() -> float:
        loop = asyncio.get_running_loop()
        started = loop.time()
        await src.subscribe_quotes([SYM], on_quote)
        await until(lambda: len(seen) >= 1)
        elapsed = loop.time() - started
        assert src.polling
        await src.close()
        return elapsed

    with caplog.at_level(logging.INFO, logger="qp.data.tickflow"):
        elapsed = asyncio.run(scenario())
    assert codes == ["E_UPSTREAM_HTTP", "E_UPSTREAM_HTTP", "RuntimeError"]
    assert src.poll_failures == 3
    # Three failures wait 0.05 + 0.1 + 0.1 s (the last backoff repeats), never the 10 ms poll interval;
    # keep a margin on elapsed time for Windows' 15.625 ms monotonic clock tick.
    assert delays == [0.05, 0.1, 0.1]
    assert elapsed >= 0.20
    text = caplog.text
    assert marker not in text
    # One warning per distinct failure streak / code, one recovery note.
    assert text.count("quote poll failed (E_UPSTREAM_HTTP)") == 1 and "quote poll failed (RuntimeError)" in text
    assert "recovered after 3 failure(s)" in text


def test_close_cancels_and_awaits_an_in_flight_poll() -> None:
    gate = asyncio.Event()
    transport = Transport(real_payload(), gate=gate)
    src = source(transport)

    async def on_quote(q: Quote) -> None:
        return None

    async def scenario() -> None:
        await src.subscribe_quotes([SYM], on_quote)
        await asyncio.wait_for(transport.called.wait(), 1)
        task = src._poll_task
        assert task is not None and not task.done()
        await src.close()
        assert task.done() and not src.polling
        assert {t for t in asyncio.all_tasks() if t is not asyncio.current_task()} == set()
        with pytest.raises(DataSourceError):
            await src.subscribe_quotes([SYM], on_quote)

    asyncio.run(scenario())


class _Clock:
    def __init__(self, t: int) -> None:
        self.t = t

    def now_us(self) -> int:
        return self.t


def test_router_turns_ok_only_with_a_real_quote_and_closes_the_poll() -> None:
    cal = TradingCalendar(market="CN_A", days=(DAY,))
    router = SourceRouter(calendar=cal, clock=_Clock(at_us(DAY, "10:15:04")))
    transport = Transport(DataSourceError("E_UPSTREAM_IO", "down"), real_payload())
    src = source(transport)
    router.register_source(src, is_external=True, role="SIGNAL", make_active=True)
    src.add_poll_error_listener(lambda code: router.mark_source_stale("tickflow", f"quotes: {code}"))
    router.mark_source_stale("tickflow", "awaiting subscription")
    states: list[tuple[str, str | None]] = []

    async def scenario() -> None:
        await router.subscribe_signal_quotes([SYM])
        reg = router.get_registration("tickflow")
        await until(lambda: reg.last_error == "quotes: E_UPSTREAM_IO")
        states.append((reg.status, reg.last_error))
        await until(lambda: reg.status == "OK")
        states.append((reg.status, reg.last_recv_us is not None and reg.lag_ms == 1000))
        await router.close()
        assert not src.polling

    asyncio.run(scenario())
    assert states == [("STALE", "quotes: E_UPSTREAM_IO"), ("OK", True)]
