"""Unit tests for declarative triggers, CN_A bar windows, UTC+8 conversion, and capabilities."""

from __future__ import annotations

import inspect
import os
import subprocess
import sys

import msgspec
import pytest

from qp_contracts.algo import ExecAlgo
from qp_contracts.link.messages import Hello, HostHeartbeat
from qp_contracts.model.market import Bar
from qp_contracts.model.target import StrategyTarget, TargetLeg
from qp_contracts.model.trigger import (
    BarCloseEvent,
    Missing,
    PeriodSlice,
    ScheduleSpec,
    TriggerCounters,
    TriggerPlan,
    TriggerPlanLimits,
    WindowSpec,
)
from qp_contracts.ports.datafeed import Clock, DataFeed, SessionCalendar, WindowFeed
from qp_contracts.rules import (
    CN_A_SESSION_TEMPLATE_VER,
    at_us,
    bar_windows,
    check_bar_close_invariants,
    normalize_trigger_plan,
    trigger_plan_summary,
    trigger_plan_warnings,
    window_for_event_us,
)
from qp_contracts.strategy_api import (
    STRATEGY_API_VERSION,
    IncompleteWindowError,
    Strategy,
    StrategyBase,
    StrategyContext,
    TriggerCapabilityError,
    check_incomplete_window_target,
    resolve_trigger_plan,
)
from qp_contracts.wire.frame import FrameDecoder, decode_envelope, encode_frame

_SHA = "a" * 64


def test_bar_windows_cn_a_boundaries_and_event_routing() -> None:
    day = "20260401"
    w5 = bar_windows(day, "5m")
    w60 = bar_windows(day, "60m")
    assert len(w5) == 48
    assert len(w60) == 4

    ends_60 = [end for _, end in w60]
    assert ends_60 == [
        at_us(day, "10:30:00"),
        at_us(day, "11:30:00"),
        at_us(day, "14:00:00"),
        at_us(day, "15:00:00"),
    ]

    # No window spans lunch (11:30..13:00) or midnight; 11:35, 12:00, 13:00 are not window ends.
    ends_5 = {end for _, end in w5}
    for non_end in ("11:35:00", "12:00:00", "13:00:00"):
        assert at_us(day, non_end) not in ends_5
    for start, end in (*w5, *w60):
        assert not (start < at_us(day, "11:30:00") and end > at_us(day, "11:30:00"))
        assert not (start < at_us(day, "13:00:00") and end > at_us(day, "13:00:00"))

    # Regular windows are [start, end): exact 10:30:00.000 belongs to the NEXT window.
    t_1030 = at_us(day, "10:30:00")
    assert window_for_event_us(day, "5m", t_1030) == (t_1030, at_us(day, "10:35:00"))
    assert window_for_event_us(day, "60m", t_1030) == (t_1030, at_us(day, "11:30:00"))
    assert window_for_event_us(day, "5m", t_1030 - 1) == (at_us(day, "10:25:00"), t_1030)

    # Tail windows (11:30 and 15:00) are closed [start, end] so closing trades belong once.
    t_1130 = at_us(day, "11:30:00")
    t_1500 = at_us(day, "15:00:00")
    assert window_for_event_us(day, "5m", t_1130) == (at_us(day, "11:25:00"), t_1130)
    assert window_for_event_us(day, "60m", t_1130) == (t_1030, t_1130)
    assert window_for_event_us(day, "5m", t_1500) == (at_us(day, "14:55:00"), t_1500)
    assert window_for_event_us(day, "60m", t_1500) == (at_us(day, "14:00:00"), t_1500)
    assert window_for_event_us(day, "5m", t_1130 + 1) is None
    assert window_for_event_us(day, "5m", t_1500 + 1) is None

    for bad_period in ("2m", "10m", "90m", "1w", "1M", "tick", ""):
        with pytest.raises(ValueError, match="unsupported trigger period"):
            bar_windows(day, bad_period)


def test_at_us_leap_year_boundaries_and_tz_env_invariance() -> None:
    # 2024-01-01 00:00:00+08:00 == 2023-12-31 16:00:00 UTC == 1704038400 s
    assert at_us("20240101", "00:00:00") == 1_704_038_400_000_000
    # 2024-02-29 leap day valid; 2026-02-29 rejected
    assert at_us("20240229", "14:50:00") == at_us("20240228", "14:50:00") + 86_400_000_000
    assert at_us("20251231", "23:59:59") + 1_000_000 == at_us("20260101", "00:00:00")
    with pytest.raises(ValueError):
        at_us("20260229", "14:50:00")
    with pytest.raises(ValueError):
        at_us("20260401", "24:00:00")

    code = (
        "from qp_contracts.rules import at_us, bar_windows\n"
        "print(at_us('20260701', '14:50:00'), bar_windows('20260701', '60m'))\n"
    )
    outputs = set()
    for tz in ("UTC", "America/New_York", "Asia/Tokyo", "Pacific/Honolulu"):
        env = dict(os.environ)
        env["TZ"] = tz
        proc = subprocess.run([sys.executable, "-I", "-c", code], env=env, capture_output=True, text=True, check=True)  # noqa: S603
        outputs.add(proc.stdout.strip())
    assert len(outputs) == 1


def test_normalize_trigger_plan_sorting_and_counterexamples() -> None:
    # Empty plan is valid
    norm_empty, errs_empty = normalize_trigger_plan(TriggerPlan())
    assert norm_empty == TriggerPlan() and errs_empty == []

    # Numeric period sort ("5m" before "60m"), canonical symbol sort, schedule sort by time
    raw = TriggerPlan(
        schedules=(
            ScheduleSpec(id="late", at="14:50:00"),
            ScheduleSpec(id="early", at="09:25:00", max_delay_ms=10_000),
        ),
        windows=(WindowSpec(id="main", symbols=("600519.SH", "000001.SZ"), periods=("60m", "5m")),),
    )
    norm, errs = normalize_trigger_plan(raw)
    assert errs == []
    assert [s.id for s in norm.schedules] == ["early", "late"]
    assert norm.windows[0].symbols == ("000001.SZ", "600519.SH")
    assert norm.windows[0].periods == ("5m", "60m")
    # 09:25:00 produces outside-continuous-session warning; 14:50:00 does not
    warns = trigger_plan_warnings(norm)
    assert len(warns) == 1 and "09:25:00" in warns[0]

    # Counterexamples
    cases = [
        # duplicate id across schedule & window
        TriggerPlan(
            schedules=(ScheduleSpec(id="dup", at="14:50:00"),),
            windows=(WindowSpec(id="dup", symbols=("600519.SH",), periods=("5m",)),),
        ),
        # duplicate schedule at
        TriggerPlan(schedules=(ScheduleSpec(id="a", at="14:50:00"), ScheduleSpec(id="b", at="14:50:00"))),
        # duplicate period
        TriggerPlan(windows=(WindowSpec(id="w", symbols=("600519.SH",), periods=("5m", "5m")),)),
        # duplicate symbol
        TriggerPlan(windows=(WindowSpec(id="w", symbols=("600519.SH", "600519.SH"), periods=("5m",)),)),
        # empty symbols
        TriggerPlan(windows=(WindowSpec(id="w", symbols=(), periods=("5m",)),)),
        # unknown period (bypassing msgspec validation at runtime)
        TriggerPlan(windows=(WindowSpec(id="w", symbols=("600519.SH",), periods=("2m",)),)),  # type: ignore[arg-type]
        # duplicate (symbols, periods) focus set across two groups
        TriggerPlan(
            windows=(
                WindowSpec(id="g1", symbols=("600519.SH", "000001.SZ"), periods=("5m", "60m")),
                WindowSpec(id="g2", symbols=("000001.SZ", "600519.SH"), periods=("60m", "5m")),
            )
        ),
        # delay out of bounds
        TriggerPlan(schedules=(ScheduleSpec(id="fast", at="14:50:00", max_delay_ms=500),)),
        TriggerPlan(schedules=(ScheduleSpec(id="slow", at="14:50:00", max_delay_ms=700_000),)),
    ]
    for bad in cases:
        _, bad_errs = normalize_trigger_plan(bad)
        assert bad_errs, f"expected normalization errors for {bad!r}"

    # Capacity limits
    tight = TriggerPlanLimits(max_schedules=1, max_windows=1, max_total_symbols=1)
    _, cap_errs = normalize_trigger_plan(raw, limits=tight)
    assert len(cap_errs) >= 2


class _P(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    at: str = "14:50:00"


class _CoreOnly(StrategyBase[_P]):
    pass


class _SchedOnly(StrategyBase[_P]):
    async def on_schedule(self, ctx: StrategyContext[_P], ev: object) -> None:
        return None


class _Both(StrategyBase[_P]):
    async def on_schedule(self, ctx: StrategyContext[_P], ev: object) -> None:
        return None

    async def on_bar_close(self, ctx: StrategyContext[_P], ev: object) -> None:
        return None


def test_capability_checks_and_resolve_trigger_plan() -> None:
    class _NoPlanEP:
        Params = _P

        def create(self) -> Strategy[_P]:
            return _CoreOnly()

    r0 = resolve_trigger_plan(_NoPlanEP(), _P())
    assert r0.plan == TriggerPlan() and r0.capabilities == () and r0.session_template_ver == CN_A_SESSION_TEMPLATE_VER

    class _MissingSchedEP:
        Params = _P

        def trigger_plan(self, p: _P) -> TriggerPlan:
            return TriggerPlan(schedules=(ScheduleSpec(id="reb", at=p.at),))

        def create(self) -> Strategy[_P]:
            return _CoreOnly()

    with pytest.raises(TriggerCapabilityError) as exc_s:
        resolve_trigger_plan(_MissingSchedEP(), _P())
    assert exc_s.value.code == "E_TRIGGER_CAPABILITY" and exc_s.value.missing == "on_schedule"

    class _MissingBarEP:
        Params = _P

        def trigger_plan(self, p: _P) -> TriggerPlan:
            return TriggerPlan(windows=(WindowSpec(id="main", symbols=("600519.SH",), periods=("5m",)),))

        def create(self) -> Strategy[_P]:
            return _SchedOnly()

    with pytest.raises(TriggerCapabilityError) as exc_b:
        resolve_trigger_plan(_MissingBarEP(), _P())
    assert exc_b.value.code == "E_TRIGGER_CAPABILITY" and exc_b.value.missing == "on_bar_close"

    class _BrokenPlanEP:
        Params = _P

        def trigger_plan(self, p: _P) -> TriggerPlan:
            raise RuntimeError("boom")

        def create(self) -> Strategy[_P]:
            return _Both()

    with pytest.raises(TriggerCapabilityError) as exc_r:
        resolve_trigger_plan(_BrokenPlanEP(), _P())
    assert exc_r.value.code == "E_INVALID_TRIGGER_PLAN"

    class _FutureApiEP:
        Params = _P
        required_api_version = STRATEGY_API_VERSION + 1

        def create(self) -> Strategy[_P]:
            return _CoreOnly()

    with pytest.raises(TriggerCapabilityError) as exc_v:
        resolve_trigger_plan(_FutureApiEP(), _P())
    assert exc_v.value.code == "E_API_VERSION"

    class _OkEP:
        Params = _P
        required_api_version = STRATEGY_API_VERSION

        def trigger_plan(self, p: _P) -> TriggerPlan:
            return TriggerPlan(
                schedules=(ScheduleSpec(id="reb", at=p.at),),
                windows=(WindowSpec(id="main", symbols=("600519.SH",), periods=("60m", "5m")),),
            )

        def create(self) -> Strategy[_P]:
            return _Both()

    resolved = resolve_trigger_plan(_OkEP(), _P())
    assert resolved.plan.windows[0].periods == ("5m", "60m")
    assert resolved.capabilities == ("on_schedule", "on_bar_close")
    assert len(resolved.plan_hash) == 64


def test_protocol_surface_and_bar_close_invariants() -> None:
    strat_methods = {n for n, _ in inspect.getmembers(Strategy, inspect.isfunction) if not n.startswith("_")}
    assert strat_methods == {"on_start", "on_target_status", "on_data_status", "on_stop"}

    df_methods = {n for n, _ in inspect.getmembers(DataFeed, inspect.isfunction) if not n.startswith("_")}
    assert df_methods == {"bars", "history"}

    algo_methods = {n for n, _ in inspect.getmembers(ExecAlgo, inspect.isfunction) if not n.startswith("_")}
    assert "on_timer" in algo_methods

    clock_methods = {n for n, _ in inspect.getmembers(Clock, inspect.isfunction) if not n.startswith("_")}
    assert clock_methods == {"now_us"}

    assert hasattr(StrategyContext, "calendar") and hasattr(StrategyContext, "triggers")
    assert hasattr(SessionCalendar, "windows") and hasattr(WindowFeed, "subscribe_windows")

    day = "20260401"
    s0, e0 = bar_windows(day, "5m")[0]
    b1 = Bar(
        symbol="000001.SZ",
        period="5m",
        bar_start_us=s0,
        bar_end_us=e0,
        open_e4=100_000,
        high_e4=101_000,
        low_e4=99_000,
        close_e4=100_500,
        volume=1000,
        amount_e4=100_000_000,
        source="tickflow",
        src_gen=1,
        derivation="AGGREGATED",
        final=True,
        complete=True,
    )
    ev_inc = BarCloseEvent(
        id="main",
        trading_day=day,
        end_us=e0,
        released_us=e0 + 3_000_000,
        dispatched_us=e0 + 3_005_000,
        visible_seq=5,
        visible_until_us=e0 + 3_000_000,
        slices=(
            PeriodSlice(
                period="5m",
                start_us=s0,
                end_us=e0,
                bars=(b1,),
                missing=(Missing(symbol="600519.SH", reason="NO_DATA"),),
                complete=False,
                seal_reason="DEADLINE",
            ),
        ),
        complete=False,
    )
    assert check_bar_close_invariants(ev_inc, ("000001.SZ", "600519.SH")) == []
    # Released_us == end_us violates strict > end_us
    assert check_bar_close_invariants(msgspec.structs.replace(ev_inc, released_us=e0), ("000001.SZ", "600519.SH"))

    # FULL target omitting missing symbol 600519.SH is blocked (independent of book_view)
    t_missing = StrategyTarget(
        strategy_id="alpha",
        book="main",
        generation=1,
        target_id=1,
        mode="FULL",
        legs=(TargetLeg(symbol="000001.SZ", qty=100),),
        asof_us=e0,
        ttl_ms=5000,
    )
    assert check_incomplete_window_target(ev_inc, t_missing) == ("600519.SH",)
    # Empty legs flatten is also blocked when incomplete
    t_flat = msgspec.structs.replace(t_missing, legs=(), allow_flatten=True)
    assert check_incomplete_window_target(ev_inc, t_flat) == ("600519.SH",)
    # Explicit leg (even qty=0) passes
    t_explicit = msgspec.structs.replace(
        t_missing,
        legs=(TargetLeg(symbol="000001.SZ", qty=100), TargetLeg(symbol="600519.SH", qty=0)),
    )
    assert check_incomplete_window_target(ev_inc, t_explicit) == ()
    err = IncompleteWindowError(("600519.SH",))
    assert err.missing_symbols == ("600519.SH",)

    # Optional Hello & HostHeartbeat fields round-trip cleanly
    plan = TriggerPlan(schedules=(ScheduleSpec(id="reb", at="14:50:00"),))
    hello = Hello(
        strategy_id="alpha",
        book="main",
        run_id="1:1",
        generation=1,
        spec_hash=_SHA,
        host_ver="0.1.0.dev0",
        api_version=STRATEGY_API_VERSION,
        plan_hash=_SHA,
        plan_summary=trigger_plan_summary(plan),
    )
    raw = encode_frame("hello", hello, ts_us=10)
    env = decode_envelope(FrameDecoder().feed(raw)[0])
    dec_hello = msgspec.msgpack.decode(env.p, type=Hello)
    assert dec_hello == hello

    from qp_contracts.enums import HostState

    hb = HostHeartbeat(
        state=HostState.READY,
        loop_lag_ms=1,
        data_lag_ms=2,
        triggers=TriggerCounters(dispatched=3, missed_start=1, last_callback="on_schedule", last_callback_ms=4),
    )
    raw_hb = encode_frame("hb", hb, ts_us=20)
    dec_hb = msgspec.msgpack.decode(decode_envelope(FrameDecoder().feed(raw_hb)[0]).p, type=HostHeartbeat)
    assert dec_hb == hb
