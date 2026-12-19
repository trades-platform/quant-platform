"""Sample strategy `qp_strategies.sma_cross`: plan, params, crossover targets and committed-state discipline."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

import msgspec
import pytest

from qp_contracts.enums import TargetState
from qp_contracts.model.market import BarBatch, HistoryRequest, TickBatch
from qp_contracts.model.target import BookView, StrategyTarget, TargetAck, TargetLeg, TargetStatus
from qp_contracts.model.trigger import BarCloseEvent, TriggerPlan, WindowSpec
from qp_contracts.ports.datafeed import Clock, DataFeed, SessionCalendar
from qp_contracts.strategy_api import (
    BoundedKV,
    ReadOnlyFiles,
    Rng,
    StrategyContext,
    StrategyLogger,
    TriggerState,
    check_strategy_capabilities,
    resolve_trigger_plan,
    validate_strategy_params,
)
from qp_strategies.sma_cross import COMMITTED_KEY, ENTRY, Params, SmaCross

A, B = "600519.SH", "000001.SZ"
RISING = tuple(100_000 + 1_000 * i for i in range(5))  # fast(2) SMA above slow(5) SMA
FALLING = tuple(reversed(RISING))


class _KV:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def get(self, key: str) -> bytes | None:
        return self.data.get(key)

    def put(self, key: str, value: bytes) -> None:
        self.data[key] = value

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def keys(self) -> tuple[str, ...]:
        return tuple(self.data)


class _Log:
    def info(self, msg: str, **fields: Any) -> None:
        return None

    def warning(self, msg: str, **fields: Any) -> None:
        return None

    def error(self, msg: str, **fields: Any) -> None:
        return None


class _Feed:
    """Columnar `BarBatch` reads over scripted closes (the last `count` of them)."""

    def __init__(self, closes: dict[str, tuple[int, ...]]) -> None:
        self.closes = closes
        self.calls: list[tuple[str, str, int]] = []

    async def bars(
        self,
        *,
        symbol: str,
        period: str,
        count: int,
        require_single_source: bool = False,
        adjust_mode: Any = "NONE",
    ) -> BarBatch:
        self.calls.append((symbol, period, count))
        closes = self.closes[symbol][-count:]
        n = len(closes)
        cols = {"open_e4": closes, "high_e4": closes, "low_e4": closes, "close_e4": closes, "volume": (100,) * n}
        return BarBatch(
            symbol=symbol,
            period=period,
            columns=cols,
            sources=("sim",) * n,
            derivations=tuple("NATIVE" for _ in closes),
            segments=(),
        )

    async def history(self, req: HistoryRequest) -> BarBatch | TickBatch:
        raise NotImplementedError


class FakeCtx:
    """Static `StrategyContext[Params]` stand-in: records submits and answers with a scripted ack status."""

    def __init__(self, params: Params, closes: dict[str, tuple[int, ...]]) -> None:
        self._params = params
        self.feed = _Feed(closes)
        self.kv = _KV()
        self.ack: Literal["ACCEPTED", "REJECTED"] = "ACCEPTED"
        self.submitted: list[StrategyTarget] = []
        self.last_target_id = 7

    @property
    def strategy_id(self) -> str:
        return "s1"

    @property
    def book(self) -> str:
        return "main"

    @property
    def generation(self) -> int:
        return 3

    @property
    def params(self) -> Params:
        return self._params

    @property
    def clock(self) -> Clock:
        raise NotImplementedError

    @property
    def calendar(self) -> SessionCalendar:
        raise NotImplementedError

    @property
    def triggers(self) -> TriggerState:
        raise NotImplementedError

    @property
    def rng(self) -> Rng:
        raise NotImplementedError

    @property
    def data(self) -> DataFeed:
        return self.feed

    @property
    def state(self) -> BoundedKV:
        return self.kv

    @property
    def files(self) -> ReadOnlyFiles:
        raise NotImplementedError

    @property
    def logger(self) -> StrategyLogger:
        return _Log()

    def book_view(self) -> BookView:
        raise NotImplementedError

    def next_target_id(self) -> int:
        return self.last_target_id + 1

    async def submit(self, target: StrategyTarget) -> TargetAck:
        self.submitted.append(target)
        self.last_target_id = max(self.last_target_id, target.target_id)
        return TargetAck(target_id=target.target_id, status=self.ack, payload_sha256="d" * 64, book_ver=1)

    async def withdraw(self, reason: str) -> None:
        return None


def _params(**over: Any) -> Params:
    return msgspec.convert({"symbols": [A, B], "period": "1m", "fast": 2, "slow": 5, "lots": 3, **over}, Params)


def _ev(*, complete: bool = True) -> BarCloseEvent:
    return BarCloseEvent(
        id="sig",
        trading_day="20261216",
        end_us=1_000,
        released_us=2_000,
        dispatched_us=2_100,
        visible_seq=9,
        visible_until_us=2_000,
        slices=(),
        complete=complete,
    )


def _committed(ctx: FakeCtx) -> dict[str, int] | None:
    raw = ctx.kv.get(COMMITTED_KEY)
    return None if raw is None else msgspec.json.decode(raw, type=dict[str, int])


def _close(strategy: SmaCross, ctx: FakeCtx, *, complete: bool = True) -> None:
    asyncio.run(strategy.on_bar_close(ctx, _ev(complete=complete)))


def _status(strategy: SmaCross, ctx: FakeCtx, target_id: int, state: TargetState) -> None:
    status = TargetStatus(target_id=target_id, state=state, state_ver=2, blocked=(), legs=())
    asyncio.run(strategy.on_target_status(ctx, status))


def test_plan_capabilities_and_params_validation() -> None:
    assert ENTRY.trigger_plan(_params()) == TriggerPlan(
        windows=(WindowSpec(id="sig", symbols=(A, B), periods=("1m",)),)
    )
    resolved = resolve_trigger_plan(ENTRY, _params())
    assert resolved.plan.windows[0].symbols == (B, A)  # normalized order
    assert resolved.capabilities == ("on_bar_close",)
    assert check_strategy_capabilities(ENTRY, ENTRY.create(), resolved.plan) == []

    obj, canon, _sha = validate_strategy_params(Params, '{"symbols": ["600519.SH"]}')
    assert (obj.period, obj.fast, obj.slow, obj.lots, obj.ttl_ms) == ("5m", 5, 20, 1, None)
    assert '"symbols":["600519.SH"]' in canon
    bad: dict[str, Any]
    for bad in (
        {"symbols": [A], "fast": 5, "slow": 5},
        {"symbols": [A], "fast": 6, "slow": 5},
        {"symbols": [A], "slow": 121},
        {"symbols": [A, A]},
        {"symbols": []},
        {"symbols": [A], "period": "60m"},
        {"symbols": [A], "extra": 1},
    ):
        with pytest.raises(msgspec.ValidationError):
            validate_strategy_params(Params, bad)


def test_crossover_submits_one_full_target_with_exact_legs_then_nothing_while_unchanged() -> None:
    ctx = FakeCtx(_params(), {A: (1, 2, *RISING), B: FALLING})
    s = ENTRY.create()
    _close(s, ctx)
    assert ctx.feed.calls == [(A, "1m", 5), (B, "1m", 5)]
    assert ctx.submitted == [
        StrategyTarget(
            strategy_id="s1",
            book="main",
            generation=3,
            target_id=8,
            mode="FULL",
            legs=(
                TargetLeg(symbol=A, qty=300, limit_px_e4=RISING[-1]),
                TargetLeg(symbol=B, qty=0, limit_px_e4=FALLING[-1]),
            ),
            asof_us=2_000,
            ttl_ms=180_000,
        )
    ]
    assert _committed(ctx) == {A: 300, B: 0}

    _close(s, ctx)
    assert len(ctx.submitted) == 1

    ctx.feed.closes = {A: FALLING, B: FALLING}
    _close(s, ctx)
    assert [(t.target_id, [leg.qty for leg in t.legs]) for t in ctx.submitted[1:]] == [(9, [0, 0])]
    assert _committed(ctx) == {A: 0, B: 0}


def test_ttl_defaults_to_three_bars_of_the_period_and_explicit_ttl_passes_through() -> None:
    for over, ttl in (({"period": "5m"}, 900_000), ({"period": "15m"}, 2_700_000), ({"ttl_ms": 45_000}, 45_000)):
        ctx = FakeCtx(_params(**over), {A: (1, 2, *RISING), B: FALLING})
        _close(ENTRY.create(), ctx)
        assert [t.ttl_ms for t in ctx.submitted] == [ttl], over


def test_equal_smas_are_flat() -> None:
    ctx = FakeCtx(_params(), {A: (100_000,) * 5, B: (100_000,) * 5})
    _close(ENTRY.create(), ctx)
    assert [leg.qty for leg in ctx.submitted[0].legs] == [0, 0]


def test_warm_up_and_incomplete_window_submit_nothing() -> None:
    ctx = FakeCtx(_params(), {A: RISING, B: RISING[:4]})
    s = ENTRY.create()
    _close(s, ctx)
    assert ctx.submitted == [] and _committed(ctx) is None

    ctx.feed.closes = {A: RISING, B: RISING}
    _close(s, ctx, complete=False)
    assert ctx.submitted == [] and ctx.feed.calls == [(A, "1m", 5), (B, "1m", 5)]


def test_rejected_ack_leaves_committed_unchanged() -> None:
    ctx = FakeCtx(_params(), {A: RISING, B: RISING})
    s = ENTRY.create()
    _close(s, ctx)
    assert _committed(ctx) == {A: 300, B: 300}

    ctx.feed.closes = {A: FALLING, B: FALLING}
    ctx.ack = "REJECTED"
    _close(s, ctx)
    assert len(ctx.submitted) == 2 and _committed(ctx) == {A: 300, B: 300}
    # A status for the rejected target must not touch the still-pending accepted one.
    _status(s, ctx, 9, TargetState.REJECTED)
    assert _committed(ctx) == {A: 300, B: 300}


@pytest.mark.parametrize("state", [TargetState.EXPIRED, TargetState.ABORTED, TargetState.SUPERSEDED])
def test_terminal_non_done_status_clears_committed_so_the_next_window_resubmits(state: TargetState) -> None:
    ctx = FakeCtx(_params(), {A: RISING, B: RISING})
    s = ENTRY.create()
    _close(s, ctx)
    _status(s, ctx, 8, TargetState.WORKING)
    _status(s, ctx, 99, state)
    assert _committed(ctx) == {A: 300, B: 300}

    _status(s, ctx, 8, state)
    assert _committed(ctx) is None
    _close(s, ctx)
    assert [t.target_id for t in ctx.submitted] == [8, 9]


def test_done_status_keeps_committed() -> None:
    ctx = FakeCtx(_params(), {A: RISING, B: RISING})
    s = ENTRY.create()
    _close(s, ctx)
    _status(s, ctx, 8, TargetState.DONE)
    _status(s, ctx, 8, TargetState.ABORTED)
    assert _committed(ctx) == {A: 300, B: 300}
    _close(s, ctx)
    assert len(ctx.submitted) == 1


def test_fake_ctx_satisfies_the_protocol() -> None:
    ctx: StrategyContext[Params] = FakeCtx(_params(), {})
    assert (ctx.book, ctx.generation, ctx.next_target_id()) == ("main", 3, 8)
