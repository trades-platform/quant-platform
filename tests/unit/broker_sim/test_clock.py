"""SimClock: five-step same-timestamp order, tie-breaks, determinism, and tail-window advance."""

from __future__ import annotations

from types import ModuleType

import pytest

from qp_broker_sim import CallbackKind, Phase, SimClock, TieBreak, strategy_callback_rank


def _noop_recorder(out: list[str], label: str):  # type: ignore[no-untyped-def]
    async def act() -> None:
        out.append(label)

    return act


def test_five_step_order_and_tiebreaks(kit: ModuleType) -> None:
    clock = SimClock(kit.t("10:00:00"))
    ts = kit.t("10:05:00")
    out: list[str] = []
    plan = [
        (Phase.EXEC_ENQUEUE, TieBreak("acc_b"), (0, 0, ""), "exec-b"),
        (Phase.EXEC_ENQUEUE, TieBreak("acc_a", "s1", "main", kit.SYM, "c2"), (0, 0, ""), "exec-a-c2"),
        (Phase.EXEC_ENQUEUE, TieBreak("acc_a", "s1", "main", kit.SYM, "c1"), (0, 0, ""), "exec-a-c1"),
        (
            Phase.STRATEGY,
            TieBreak(),
            strategy_callback_rank(CallbackKind.BAR_CLOSE, trigger_id="g", min_period_minutes=60),
            "bar60",
        ),
        (
            Phase.STRATEGY,
            TieBreak(),
            strategy_callback_rank(CallbackKind.BAR_CLOSE, trigger_id="z", min_period_minutes=5),
            "bar5",
        ),
        (Phase.STRATEGY, TieBreak(), strategy_callback_rank(CallbackKind.SCHEDULE, trigger_id="b"), "sched-b"),
        (Phase.STRATEGY, TieBreak(), strategy_callback_rank(CallbackKind.SCHEDULE, trigger_id="a"), "sched-a"),
        (Phase.STRATEGY, TieBreak(), strategy_callback_rank(CallbackKind.TARGET_STATUS), "target"),
        (Phase.STRATEGY, TieBreak(), strategy_callback_rank(CallbackKind.DATA_STATUS), "data"),
        (Phase.TIMER, TieBreak(), (0, 0, ""), "timer"),
        (Phase.MATCH, TieBreak(), (0, 0, ""), "match"),
        (Phase.MARKET, TieBreak(), (0, 0, ""), "market"),
    ]
    for phase, tie, rank, label in plan:
        clock.schedule(ts, phase, _noop_recorder(out, label), label=label, tie=tie, rank=rank)
    kit.run(clock.run_until(ts))
    assert out == [
        "market",
        "match",
        "timer",
        "data",
        "target",
        "sched-a",
        "sched-b",
        "bar5",
        "bar60",
        "exec-a-c1",
        "exec-a-c2",
        "exec-b",
    ]
    assert clock.now_us() == ts


def test_no_past_or_earlier_phase_scheduling(kit: ModuleType) -> None:
    clock = SimClock(kit.t("10:00:00"))
    ts = clock.now_us()
    errors: list[str] = []

    async def strategy_step() -> None:
        with pytest.raises(ValueError, match="earlier phase"):
            clock.schedule(ts, Phase.MARKET, _noop_recorder(errors, "x"), label="late-market")
        clock.schedule(ts, Phase.EXEC_ENQUEUE, _noop_recorder(errors, "exec"), label="exec")

    clock.schedule(ts, Phase.STRATEGY, strategy_step, label="strategy")
    kit.run(clock.run_until(ts))
    assert errors == ["exec"]
    with pytest.raises(ValueError, match="past"):
        clock.schedule(ts - 1, Phase.MARKET, _noop_recorder(errors, "y"), label="past")


def test_deterministic_trace_and_tail_advance(kit: ModuleType) -> None:
    def scenario() -> list[tuple[int, Phase, str]]:
        clock = SimClock(kit.t("14:55:00"))
        seen: list[str] = []
        for i, hms in enumerate(["14:59:00", "14:56:00", "15:00:00", "15:00:03"]):
            clock.schedule(kit.t(hms), Phase(1 + i % 5), _noop_recorder(seen, hms), label=hms)
        kit.run(clock.run_to_tail(kit.DAY, allowed_lateness_us=3_000_000))
        assert clock.now_us() == kit.t("15:00:03")
        assert clock.pending == 0
        return [tuple(e) for e in clock.trace]

    first, second = scenario(), scenario()
    assert first == second
    assert [e[2] for e in first] == ["14:56:00", "14:59:00", "15:00:00", "15:00:03"]
    with pytest.raises(ValueError):
        kit.run(SimClock(0).run_to_tail(kit.DAY, allowed_lateness_us=0))
