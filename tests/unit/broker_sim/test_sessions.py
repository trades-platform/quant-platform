"""Session fences (auth metadata before replay; session-bound sends), dedup, and the query/stream surface."""

from __future__ import annotations

from types import ModuleType

import pytest

from qp_broker_sim import SimAccountConfig, SimBrokerPort, SimSessionError
from qp_contracts.enums import AccountType, OrderBiz, OrderState
from qp_contracts.model.account import PageReq
from qp_contracts.model.facts import BrokerFact, OrderFact, ReadinessFact, ReplayDoneFact, SessionFact
from qp_contracts.model.order import CancelAck, NotSent, OrderRequest, Placed


def test_auth_metadata_and_session_fact_precede_replay(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        await env.broker.place(kit.buy(1), session=env.token())
        await env.broker.place(kit.buy(2), session=env.token())
        late = SimBrokerPort(env.ex)
        sink = kit.RecordingSink()
        seen: list[tuple[object, object, object]] = []

        async def hook(fact: BrokerFact) -> None:
            if isinstance(fact, OrderFact):
                seen.append((late.session_metadata(), late.current_session(), late.current_session(require_live=False)))
                if len(seen) == 1:  # emergency cancel allowed on an authenticated (not yet live) session
                    tok = late.current_session(require_live=False)
                    assert tok is not None and tok.authenticated_only
                    refused = await late.place(kit.buy(9), session=tok)
                    assert isinstance(refused, NotSent) and refused.code == "E_SESSION_NOT_LIVE"
                    assert isinstance(await late.cancel(kit.cancel_req(2), session=tok), CancelAck)

        sink.hook = hook
        await late.open(sink, [kit.ACC], "EARLIEST")
        kinds = sink.kinds()
        assert kinds[0] == "SessionFact" and sink.facts[0].state == "AUTHENTICATED"
        first_replay = kinds.index("OrderFact")
        done = kinds.index("ReplayDoneFact")
        assert 0 < first_replay < done < kinds.index("ReadinessFact") < len(kinds)
        live_idx = next(i for i, f in enumerate(sink.facts) if isinstance(f, SessionFact) and f.state == "LIVE")
        assert live_idx > done
        meta, live_tok, auth_tok = seen[0]
        assert meta is not None and meta.seq_epoch == "e1" and meta.gateway_id == "gw-sim" and not meta.observe_all
        assert live_tok is None and auth_tok is not None
        replay_done = sink.facts[done]
        assert isinstance(replay_done, ReplayDoneFact) and replay_done.start_cursor_seq == 0
        assert isinstance(sink.facts[done + 1], ReadinessFact)
        assert late.current_session() is not None

    kit.run(scenario())


def test_session_bound_send_refuses_stale_tokens_across_reconnects(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        old = env.token()
        coro = env.broker.place(kit.buy(1), session=old)
        with pytest.raises(StopIteration) as done:  # validated and committed with no suspension point
            coro.send(None)
        assert isinstance(done.value.value, Placed)
        env.broker.disconnect()
        assert env.broker.current_session(require_live=False) is None
        for res in (
            await env.broker.place(kit.buy(2), session=old),
            await env.broker.cancel(kit.cancel_req(1), session=old),
        ):
            assert isinstance(res, NotSent) and res.code == "E_SESSION_STALE" and res.retryable
        await env.broker.reconnect()
        new = env.token()
        assert new.session_gen != old.session_gen and new.conn_instance != old.conn_instance
        stale = await env.broker.place(kit.buy(3), session=old)
        assert isinstance(stale, NotSent) and stale.code == "E_SESSION_STALE"
        assert isinstance(await env.broker.place(kit.buy(3), session=new), Placed)
        assert env.ex.find_order(kit.ACC, kit.cid(2)) is None

    kit.run(scenario())


def test_place_dedup_by_cid(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        first = await env.broker.place(kit.buy(1), session=env.token())
        again = await env.broker.place(kit.buy(1, qty=900), session=env.token())
        assert isinstance(first, Placed) and isinstance(again, Placed)
        assert not first.duplicate and again.duplicate and again.order.order_key == first.order.order_key
        assert again.order.qty == 100 and len(env.ex.orders) == 1

    kit.run(scenario())


def test_lookup_scan_read_stream_and_account_view(kit: ModuleType) -> None:
    env = kit.make_env(stream_page_limit=2)

    async def scenario() -> None:
        with pytest.raises(SimSessionError):
            await env.broker.read_stream(account_id=kit.ACC, after_seq=0, limit=5)
        await env.open()
        for n in (1, 2, 3):
            await env.broker.place(kit.buy(n), session=env.token())
        found = await env.broker.lookup_order(account_id=kit.ACC, cid=kit.cid(2), trading_days=[kit.DAY])
        assert found.status == "FOUND" and found.order is not None and found.order.cid == kit.cid(2)
        assert found.scope.owner == "qpx-g1"
        miss = await env.broker.lookup_order(account_id=kit.ACC, cid=kit.cid(2), trading_days=[kit.NEXT_DAY])
        assert miss.status == "NOT_FOUND_IN_SCOPE" and miss.order is None
        page = await env.broker.scan_orders(account_id=kit.ACC, trading_day=kit.DAY, page=PageReq(offset=0, limit=2))
        assert [o.cid for o in page.items] == [kit.cid(1), kit.cid(2)] and page.truncated and page.next_offset == 2
        last = await env.broker.scan_orders(account_id=kit.ACC, trading_day=kit.DAY, page=PageReq(offset=2, limit=2))
        assert [o.cid for o in last.items] == [kit.cid(3)] and not last.truncated and last.next_offset is None
        s1 = await env.broker.read_stream(account_id=kit.ACC, after_seq=0, limit=100)
        assert len(s1.facts) == 2 and s1.truncated and s1.next_seq == 3
        seqs = []
        after = 0
        while True:
            pg = await env.broker.read_stream(account_id=kit.ACC, after_seq=after, limit=100)
            seqs += [f.coord.seq for f in pg.facts]  # type: ignore[union-attr]
            if pg.next_seq is None:
                break
            after = pg.next_seq - 1
        assert seqs == list(range(1, env.ex.logs["broker"][kit.ACC].last_seq + 1))
        view = await env.broker.account_view(account_id=kit.ACC, max_age_ms=1000)
        assert view.asset.freshness == "FRESH" and view.asset.value is not None
        assert view.asset.value.frozen_cash_e4 == 3 * (100 * kit.PX + 50_000)
        env.ex.faults.account_obs_us = env.clock.now_us() - 5_000_000
        stale = await env.broker.account_view(account_id=kit.ACC, max_age_ms=1000)
        assert stale.positions.freshness == "CACHED"

    kit.run(scenario())


def test_open_twice_and_unknown_account_refused(kit: ModuleType) -> None:
    env = kit.make_env()

    async def scenario() -> None:
        await env.open()
        with pytest.raises(SimSessionError, match="E_ALREADY_OPEN"):
            await env.broker.open(env.sink, [kit.ACC], "STORED")
        other = SimBrokerPort(env.ex)
        with pytest.raises(SimSessionError, match="E_UNKNOWN_ACCOUNT"):
            await other.open(kit.RecordingSink(), ["nobody"], "STORED")
        orders = [f for f in env.sink.facts if isinstance(f, OrderFact)]
        assert orders == [] and env.broker.current_session() is not None
        assert all(o.state is not OrderState.UNKNOWN for o in orders)

    kit.run(scenario())


def test_account_view_reports_available_cash_and_credit_collateral(kit: ModuleType) -> None:
    credit = SimAccountConfig(account_id="acc_c", cash_e4=kit.CASH, account_type=AccountType.CREDIT)
    stock = SimAccountConfig(account_id=kit.ACC, cash_e4=kit.CASH)
    env = kit.make_env(accounts=(stock, credit))

    async def scenario() -> None:
        await env.broker.open(env.sink, [kit.ACC, "acc_c"], "EARLIEST")
        await env.broker.place(kit.buy(1), session=env.token())
        req = OrderRequest(
            cid=kit.cid(2), account_id="acc_c", biz=OrderBiz.COLLATERAL_BUY, symbol=kit.SYM, qty=100, price_e4=kit.PX
        )
        await env.broker.place(req, session=env.token())
        frozen = 100 * kit.PX + 50_000
        sv = (await env.broker.account_view(account_id=kit.ACC, max_age_ms=1000)).asset.value
        cv = (await env.broker.account_view(account_id="acc_c", max_age_ms=1000)).asset.value
        assert sv is not None and cv is not None
        assert (sv.cash_e4, sv.frozen_cash_e4, sv.collateral_buy_available_e4) == (kit.CASH - frozen, frozen, None)
        assert (cv.cash_e4, cv.frozen_cash_e4, cv.collateral_buy_available_e4) == (
            kit.CASH - frozen,
            None,
            kit.CASH - frozen,
        )
        assert sv.cash_e4 == env.ex.available_cash_e4(kit.ACC)

    kit.run(scenario())
