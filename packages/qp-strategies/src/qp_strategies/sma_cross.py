"""Long-only SMA crossover sample strategy.

On every complete bar-close window it reads the last `slow` closes of each symbol, holds `lots` round lots while
the fast SMA is above the slow SMA and is flat otherwise, and submits one FULL target only when that desired map
differs from the last map qp-exec accepted.

Each target lives `ttl_ms`, by default three bars of `period` (1m -> 180 000, 5m -> 900 000, 15m -> 2 700 000 ms):
with no look-ahead an order sent after a window closes can first fill at the end of the next-but-one bar. The
book's `max_ttl_ms` must be at least that value, otherwise qp-exec rejects the target (`E_TTL_INVALID`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Literal, TypeVar

import msgspec

from qp_contracts.ids import Symbol
from qp_contracts.model.target import StrategyTarget, TargetLeg, TargetStatus
from qp_contracts.model.trigger import BarCloseEvent, TriggerPlan, WindowSpec
from qp_contracts.strategy_api import StrategyBase, StrategyContext

if TYPE_CHECKING:
    from typing_extensions import override
else:
    _F = TypeVar("_F")

    def override(fn: _F) -> _F:
        return fn


COMMITTED_KEY = "committed"
LOT = 100
MAX_SLOW = 120
_FAILED_TERMINAL = frozenset({"REJECTED", "EXPIRED", "SUPERSEDED", "WITHDRAWN", "ABORTED"})

QtyMap = dict[str, int]
PERIOD_MS: dict[str, int] = {"1m": 60_000, "5m": 300_000, "15m": 900_000}
TTL_BARS = 3


def default_ttl_ms(period: str) -> int:
    """Target lifetime when `ttl_ms` is not given: `TTL_BARS` bars of `period`."""
    return TTL_BARS * PERIOD_MS[period]


class Params(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    symbols: Annotated[tuple[Symbol, ...], msgspec.Meta(min_length=1, max_length=20)]
    period: Literal["1m", "5m", "15m"] = "5m"
    fast: Annotated[int, msgspec.Meta(ge=1, le=MAX_SLOW - 1)] = 5
    slow: Annotated[int, msgspec.Meta(ge=2, le=MAX_SLOW)] = 20
    lots: Annotated[int, msgspec.Meta(ge=1, le=100_000)] = 1
    # None: 3 bars of `period` (`default_ttl_ms`).
    ttl_ms: Annotated[int, msgspec.Meta(ge=1_000, le=3_600_000)] | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.fast < self.slow <= MAX_SLOW:
            raise ValueError(f"need 1 <= fast < slow <= {MAX_SLOW}, got fast={self.fast} slow={self.slow}")
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("symbols must be unique")


def _load_committed(ctx: StrategyContext[Params]) -> QtyMap | None:
    raw = ctx.state.get(COMMITTED_KEY)
    if raw is None:
        return None
    try:
        return msgspec.json.decode(raw, type=QtyMap)
    except msgspec.DecodeError:
        return None


class SmaCross(StrategyBase[Params]):
    def __init__(self) -> None:
        # The accepted target still in flight, kept until its terminal status: (target_id, desired map).
        self._pending: tuple[int, QtyMap] | None = None

    async def on_bar_close(self, ctx: StrategyContext[Params], ev: BarCloseEvent) -> None:
        p = ctx.params
        if not ev.complete:
            # A FULL target here would have to carry explicit legs for every incomplete symbol; wait for a full one.
            ctx.logger.info("sma_cross: incomplete window, no target", window=ev.id, end_us=ev.end_us)
            return
        desired: QtyMap = {}
        last_close: dict[str, int] = {}
        for sym in p.symbols:
            batch = await ctx.data.bars(symbol=sym, period=p.period, count=p.slow)
            closes = batch.columns.get("close_e4", ())[-p.slow :]
            if len(closes) < p.slow or closes[-1] <= 0:
                ctx.logger.info("sma_cross: warming up", symbol=sym, bars=len(closes), need=p.slow)
                return
            # fast SMA > slow SMA, compared exactly in integers: sum_fast / fast > sum_slow / slow.
            long = sum(closes[-p.fast :]) * p.slow > sum(closes) * p.fast
            desired[sym] = p.lots * LOT if long else 0
            last_close[sym] = closes[-1]
        if desired == _load_committed(ctx):
            return
        target_id = ctx.next_target_id()
        target = StrategyTarget(
            strategy_id=ctx.strategy_id,
            book=ctx.book,
            generation=ctx.generation,
            target_id=target_id,
            mode="FULL",
            legs=tuple(TargetLeg(symbol=s, qty=desired[s], limit_px_e4=last_close[s]) for s in p.symbols),
            asof_us=ev.visible_until_us,
            ttl_ms=p.ttl_ms if p.ttl_ms is not None else default_ttl_ms(p.period),
        )
        ack = await ctx.submit(target)
        if ack.status != "ACCEPTED":
            ctx.logger.warning("sma_cross: target rejected", target_id=target_id, code=ack.code, field=ack.field)
            return
        ctx.state.put(COMMITTED_KEY, msgspec.json.encode(desired))
        self._pending = (target_id, desired)

    @override
    async def on_target_status(self, ctx: StrategyContext[Params], status: TargetStatus) -> None:
        pending = self._pending
        if pending is None or status.target_id != pending[0]:
            return
        if status.state == "DONE":
            self._pending = None
        elif status.state in _FAILED_TERMINAL:
            # The accepted map never fully took effect: forget it so the next complete window resubmits.
            self._pending = None
            ctx.state.delete(COMMITTED_KEY)
            ctx.logger.warning("sma_cross: target ended without DONE", target_id=status.target_id, state=status.state)


_Params = Params


class _Entry:
    Params = _Params

    def create(self) -> SmaCross:
        return SmaCross()

    def trigger_plan(self, params: _Params) -> TriggerPlan:
        return TriggerPlan(windows=(WindowSpec(id="sig", symbols=params.symbols, periods=(params.period,)),))


ENTRY = _Entry()
