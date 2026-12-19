"""Target intake: idempotent ACK, conflict/stale/fence rejects, profile white-list, single-actor fan-out rule."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable
from typing import Any

import msgspec

from qp_contracts.model.target import DirectLimitParams, ExecProfile, StrategyTarget, TargetLeg, TwapFixedParams
from qp_exec.app.intake import IntakeDeps, TargetIntake
from qp_exec.journal import barriers
from qp_exec.link import LinkSessionInfo

SYM = "600519.SH"
INFO = LinkSessionInfo(strategy_id="s1", book="main", generation=1, run_id="1:1", conn_gen="", session_id="1:1")


def _target(now_us: int, target_id: int, qty: int = 200, **kw: Any) -> StrategyTarget:
    base: dict[str, Any] = {
        "strategy_id": "s1",
        "book": "main",
        "generation": 1,
        "target_id": target_id,
        "mode": "FULL",
        "legs": (TargetLeg(symbol=SYM, qty=qty, limit_px_e4=100_000),),
        "asof_us": now_us,
        "ttl_ms": 60_000,
    }
    base.update(kw)
    return StrategyTarget(**base)


def _run(stack_factory: Any, body: Callable[[Any, LinkSessionInfo, TargetIntake], Awaitable[None]], **kw: Any) -> None:
    st = stack_factory(**kw)

    async def main() -> None:
        rt = st.runtime
        await rt.start()
        st.start_driver()
        try:
            accounts = kw.get("accounts", ("a1",))
            st.deploy_and_activate(accounts=accounts)
            await rt.c.ref.ensure_instruments([SYM])
            await rt.c.ref.subscribe([SYM])
            for host in rt.c.hosts.values():
                await host.refresh_cash(rt.broker)
            await asyncio.sleep(0.05)
            conn_gen = rt.c.hub._leases.acquire("s1")  # stand-in for a live strategy-host session holding the lease
            assert isinstance(conn_gen, str)
            deps = IntakeDeps(
                rt.journal,
                rt.c.hosts,
                rt.c.ref,
                rt.broker.caps,
                st.clk.now_us,
                rt.c.hub.lease_lookup,
                trading_day="20260401",
            )
            await body(st, dataclasses.replace(INFO, conn_gen=conn_gen), TargetIntake(deps))
        finally:
            await st.stop_driver()
            await rt.close()

    asyncio.run(main())


def _orders(st: Any) -> list[tuple[Any, ...]]:
    return st.runtime.journal.conn.execute("SELECT account_id, qty FROM outbound_orders ORDER BY 1").fetchall()


def test_ack_is_idempotent_and_reuse_or_regression_is_rejected(stack_factory: Any) -> None:
    async def body(st: Any, info: LinkSessionInfo, intake: TargetIntake) -> None:
        t1 = _target(st.clk.now_us(), 1)
        first = await intake.submit(info, t1)
        assert first.ack.status == "ACCEPTED" and first.status is not None
        assert _orders(st) == [("a1", 200)]

        again = await intake.submit(info, t1)
        assert again.ack.status == "ACCEPTED" and again.ack.payload_sha256 == first.ack.payload_sha256
        assert again.ack.abs_deadline_us == first.ack.abs_deadline_us and _orders(st) == [("a1", 200)]

        other = await intake.submit(info, msgspec.structs.replace(t1, legs=(TargetLeg(symbol=SYM, qty=300),)))
        assert (other.ack.status, other.ack.code) == ("REJECTED", "E_CONFLICT")
        stale = await intake.submit(info, _target(st.clk.now_us(), 1, qty=100, ttl_ms=30_000))
        assert stale.ack.code == "E_CONFLICT"

        fenced = await intake.submit(info, _target(st.clk.now_us(), 5, generation=2))
        assert fenced.ack.code == "E_FENCED"
        ttl = await intake.submit(info, _target(st.clk.now_us(), 5, ttl_ms=600_000))
        assert ttl.ack.code == "E_TTL_INVALID"
        twap = ExecProfile(name="twap", params=TwapFixedParams(duration_ms=60_000, num_slices=2))
        prof = await intake.submit(info, _target(st.clk.now_us(), 5, exec=twap))
        assert (prof.ack.code, prof.ack.field) == ("E_UNSUPPORTED", "exec.name")
        wide = ExecProfile(name="dl", params=DirectLimitParams(price_anchor="LIMIT", offset_ticks=50))
        assert (await intake.submit(info, _target(st.clk.now_us(), 5, exec=wide))).ack.code == "E_INVALID_TARGET"
        lease = await intake.submit(dataclasses.replace(info, conn_gen="cg:old"), _target(st.clk.now_us(), 5))
        assert lease.ack.code == "E_NOT_LEASE_HOLDER"

        superseding = await intake.submit(info, _target(st.clk.now_us(), 6, qty=200))
        assert superseding.ack.status == "ACCEPTED"
        regress = await intake.submit(info, _target(st.clk.now_us(), 4))
        assert regress.ack.code == "E_STALE_TARGET"

    _run(stack_factory, body)


def test_target_engaging_two_account_actors_is_rejected_whole(stack_factory: Any) -> None:
    async def body(st: Any, info: LinkSessionInfo, intake: TargetIntake) -> None:
        res = await intake.submit(info, _target(st.clk.now_us(), 1, qty=400))
        assert (res.ack.status, res.ack.code, res.ack.feature) == ("REJECTED", "E_UNSUPPORTED", "multi_account_fanout")
        assert _orders(st) == []
        rows = st.runtime.journal.conn.execute("SELECT COUNT(*) FROM strategy_targets").fetchone()
        assert rows == (0,)

        with st.runtime.journal.transaction() as uow:
            barriers.open_barrier(uow, barriers.BarrierSpec("a2", "manual", "MANUAL_HOLD"))
        single = await intake.submit(info, _target(st.clk.now_us(), 1, qty=400))
        assert single.ack.status == "ACCEPTED" and _orders(st) == [("a1", 200)]
        assert single.status is not None and "ACCOUNT_GATE_CLOSED" in single.status.blocked

    _run(stack_factory, body, accounts=("a1", "a2"))


def test_busy_book_engages_the_actor_even_without_a_plannable_leg(stack_factory: Any) -> None:
    async def body(st: Any, info: LinkSessionInfo, intake: TargetIntake) -> None:
        first = await intake.submit(info, _target(st.clk.now_us(), 1))
        assert first.ack.status == "ACCEPTED" and _orders(st) == [("a1", 200)]
        host = st.runtime.c.hosts["a1"]
        # The order is broker-terminal with a fill whose TradeFact has not arrived yet: no open order, but the book
        # still has live work, so a flat target must reach the actor (old rule: no open order -> recorded only).
        with st.runtime.journal.transaction() as uow:
            uow.conn.execute(
                "UPDATE outbound_orders SET is_closed = 1, gateway_state = 'FILLED', gateway_state_source = 'BROKER',"
                " filled_qty = 100, filled_amount_e4 = 10000000"
            )
        assert host.open_orders("s1", "main") == [] and host.book_busy("s1", "main")
        flat = await intake.submit(info, _target(st.clk.now_us(), 2, qty=0))
        assert flat.ack.status == "ACCEPTED"
        assert ("s1", "main") in host.actor._replan  # SUPERSEDING: re-planned once the fill settles
        state = st.runtime.journal.conn.execute("SELECT state FROM strategy_targets WHERE target_id = 1").fetchone()
        assert state == ("SUPERSEDED",)

    _run(stack_factory, body)
