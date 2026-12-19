"""`data.source = "sim"`: config validation, the qp-data clock offset, and the exec sim driver on one synthetic path."""

from __future__ import annotations

import asyncio
import json
import time
import types
from pathlib import Path
from typing import Any

import pytest
from tests.unit.cli.conftest import LIVE_EDIT

from qp_cli import exitcodes
from qp_cli.bootrefusal import BOOT_REFUSAL_FILE
from qp_cli.commands.data import run_data
from qp_cli.commands.exec import build_ports, build_sim, run_exec
from qp_cli.config import ConfigError, config_tree, load_config, today_exchange_day
from qp_cli.main import build_parser
from qp_contracts.enums import OrderBiz
from qp_contracts.model.facts import BrokerFact, TradeFact
from qp_contracts.model.order import OrderRequest
from qp_contracts.rules import at_us

DAY = "20260401"
SYM = "600519.SH"
SYM2 = "000001.SZ"
SECOND_INSTRUMENT = """
[[sim.instruments]]
symbol = "000001.SZ"
exchange = "SZ"
inst_class = "MAIN"
tick_e4 = 100
up_limit_e4 = 132000
down_limit_e4 = 108000
lot = 100
ref_px_e4 = 120000
"""


def _sim_source(
    tmp_path: Path,
    write_sim_config: Any,
    *,
    day: str = DAY,
    start: str = "09:30:00",
    data: str = "",
    market: str = "",
    extra: str = "",
) -> Path:
    path: Path = write_sim_config(tmp_path, day=day, start=start)
    body = path.read_text() + extra
    body += f'\n[sim.market]\n{market}\n[data]\nsource = "sim"\nsymbols = ["{SYM}"]\n{data}\n'
    path.write_text(body)
    return path


# ---------------------------------------------------------------------------------------------- config


def test_sim_source_is_refused_outside_the_sim_env(tmp_path: Path, write_sim_config: Any) -> None:
    path = _sim_source(tmp_path, write_sim_config)
    path.write_text(path.read_text().replace('env = "sim"', 'env = "live"').replace(*LIVE_EDIT, 1))
    with pytest.raises(ConfigError, match="data.source 'sim' is only valid with platform.env = 'sim'"):
        load_config(path)


def test_sim_source_symbols_must_be_priced_sim_instruments(tmp_path: Path, write_sim_config: Any) -> None:
    path = _sim_source(tmp_path, write_sim_config)
    path.write_text(path.read_text().replace(f'symbols = ["{SYM}"]', f'symbols = ["{SYM}", "{SYM2}"]'))
    with pytest.raises(ConfigError, match="'000001.SZ' is not a \\[\\[sim.instruments\\]\\] symbol with ref_px_e4"):
        load_config(path)
    path.write_text(path.read_text().replace("ref_px_e4 = 100000\n", ""))
    with pytest.raises(ConfigError, match="'600519.SH' is not a"):
        load_config(path)


def test_sim_source_needs_the_sim_calendar(tmp_path: Path, write_sim_config: Any) -> None:
    path = _sim_source(tmp_path, write_sim_config, data='calendar = ["20260331", "20260401"]')
    with pytest.raises(ConfigError, match="data.calendar must equal sim.calendar"):
        load_config(path)


def test_sim_market_ranges(tmp_path: Path, write_sim_config: Any) -> None:
    for bad, msg in (("max_dev_bp = 2001", "max_dev_bp must be in 1..2000"), ("quote_interval_ms = 99", "100..60000")):
        path = _sim_source(tmp_path, write_sim_config, market=bad)
        with pytest.raises(ConfigError, match=msg):
            load_config(path)


def test_wall_start_needs_trading_day_today(tmp_path: Path, write_sim_config: Any) -> None:
    with pytest.raises(ConfigError, match="sim.start = 'wall'.*must be today"):
        load_config(write_sim_config(tmp_path, day=DAY, start="wall"))
    cfg = load_config(write_sim_config(tmp_path, day=today_exchange_day(), start="wall"))
    assert cfg.sim is not None and cfg.sim.start == "wall"
    with pytest.raises(ConfigError, match="HH:MM:SS or 'wall'"):
        load_config(write_sim_config(tmp_path, start="9:30"))


def test_data_config_sha256_tracks_every_sim_source_input(tmp_path: Path, write_sim_config: Any) -> None:
    base = load_config(_sim_source(tmp_path / "a", write_sim_config, market="seed = 7"))
    reseeded = load_config(_sim_source(tmp_path / "b", write_sim_config, market="seed = 8"))
    assert base.data_config_sha256 != reseeded.data_config_sha256
    assert base.exec_config_sha256 != reseeded.exec_config_sha256  # the exec sim exchange walks the same path
    # An instrument qp-data does not serve leaves the data fingerprint alone.
    extra = load_config(_sim_source(tmp_path / "c", write_sim_config, market="seed = 7", extra=SECOND_INSTRUMENT))
    assert extra.data_config_sha256 == base.data_config_sha256
    data_sim = config_tree(base)["data"]["sim"]
    assert {k: data_sim[k] for k in ("seed", "max_dev_bp", "quote_interval_ms", "calendar")} == {
        "seed": 7,
        "max_dev_bp": 500,
        "quote_interval_ms": 1000,
        "calendar": [DAY],
    }
    assert [i["symbol"] for i in data_sim["instruments"]] == [SYM]
    # Other sources carry no data.sim subtree: their fingerprint is unchanged by [sim.market].
    plain_a = load_config(write_sim_config(tmp_path / "d"))
    path = write_sim_config(tmp_path / "e")
    path.write_text(path.read_text() + "\n[sim.market]\nseed = 9\n")
    assert load_config(path).data_config_sha256 == plain_a.data_config_sha256


# ---------------------------------------------------------------------------------------------- build_ports


def test_real_source_in_sim_env_without_wall_start_is_a_boot_refusal(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    path: Path = write_sim_config(tmp_path)
    path.write_text(path.read_text() + '\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "secret://data/tf"\n')
    cfg = load_config(path)  # load_config itself stays usable (e.g. for `qp data run` alone)
    assert asyncio.run(run_exec(cfg, resolver=None)) == exitcodes.BOOT_REFUSED
    rec = json.loads((cfg.run_dir / BOOT_REFUSAL_FILE).read_text())
    assert rec["code"] == "E_PORTS" and "sim.start = 'wall'" in rec["reason"]

    wall: Path = write_sim_config(tmp_path / "wall", day=today_exchange_day(), start="wall")
    wall.write_text(wall.read_text() + '\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "secret://data/tf"\n')
    ports, *_ = build_ports(load_config(wall), None, {}, launcher=object(), with_data=True)
    assert ports.data_launch is not None
    assert not any(a.startswith("--clock-offset-us") for a in ports.data_launch.argv)  # real quotes: wall clock


def test_negative_clock_offset_reaches_qp_data_run_intact(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(_sim_source(tmp_path, write_sim_config, start="10:00:00"))
    ports, clock, _drivers, _ = build_ports(cfg, None, {}, launcher=object(), with_data=True)
    assert ports.data_launch is not None and clock is not None
    argv = list(ports.data_launch.argv)
    flag = argv[-1]
    assert flag.startswith("--clock-offset-us=-")
    offset = int(flag.split("=", 1)[1])
    # qp-exec's sim clock starts at t0 = 10:00:00 on the (past) trading day: offset = t0 - wall0, fixed once.
    assert clock() == at_us(DAY, "10:00:00")
    assert abs(time.time_ns() // 1000 + offset - clock()) < 60_000_000
    args = build_parser().parse_args(argv[argv.index("qp_cli") + 1 :] + ["--run-id", "3:1"])
    assert (args.cmd, args.data_cmd, args.clock_offset_us, args.run_id) == ("data", "run", offset, "3:1")


def test_offset_is_refused_for_a_real_source(tmp_path: Path, write_sim_config: Any) -> None:
    path: Path = write_sim_config(tmp_path)
    path.write_text(path.read_text() + '\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "secret://data/tf"\n')
    cfg = load_config(path)
    from qp_cli.commands.data import main_run

    assert main_run(cfg, clock_offset_us=-5) == exitcodes.BOOT_REFUSED


# ---------------------------------------------------------------------------------------------- qp data run


def test_data_run_sim_source_on_a_past_day_turns_ok_and_seals_a_minute(tmp_path: Path, write_sim_config: Any) -> None:
    from qp_data.service import HealthFrame, ReadyFrame, StdioFrameDecoder

    cfg = load_config(
        _sim_source(tmp_path, write_sim_config, market="quote_interval_ms = 100", data="allowed_lateness_ms = 100")
    )
    target = at_us(DAY, "09:31:58")

    async def main() -> list[Any]:
        stop = asyncio.Event()
        raw = bytearray()
        offset = target - time.time_ns() // 1000
        task = asyncio.get_running_loop().create_task(
            run_data(cfg, resolver=None, write_fn=raw.extend, stop=stop, tick_s=0.05, clock_offset_us=offset)
        )
        deadline = asyncio.get_running_loop().time() + 15
        frames: list[Any] = []
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.2)
            frames = StdioFrameDecoder().feed(bytes(raw))
            health = [f for f in frames if isinstance(f, HealthFrame)]
            if health and any(s.sealed_deadline + s.sealed_watermark > 0 for s in health[-1].sources):
                break
        stop.set()
        assert await asyncio.wait_for(task, 10) == exitcodes.OK
        return frames

    frames = asyncio.run(main())
    assert isinstance(frames[0], ReadyFrame)
    health = [f for f in frames if isinstance(f, HealthFrame)]
    last = health[-1]
    (src,) = last.sources
    assert src.health.source_id == "sim_signal" and src.health.status == "OK"
    assert src.sealed_deadline + src.sealed_watermark >= 1
    # Every clock of the process runs on the sim day, not the wall clock.
    assert at_us(DAY, "09:31:58") <= last.sampled_us < at_us(DAY, "09:33:00")


# ---------------------------------------------------------------------------------------------- exec sim driver


def _record_schedules(monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    from qp_broker_sim import SimExchange

    calls: list[list[Any]] = []
    original = SimExchange.schedule_bars

    def spy(self: Any, bars: Any) -> None:
        calls.append(list(bars))
        original(self, bars)

    monkeypatch.setattr(SimExchange, "schedule_bars", spy)
    return calls


def test_exec_sim_schedules_every_remaining_bar_of_the_day_once(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_schedules(monkeypatch)
    cfg = load_config(_sim_source(tmp_path, write_sim_config, start="10:00:00", extra=SECOND_INSTRUMENT))
    wiring = build_sim(cfg)
    assert len(calls) == 1
    bars = calls[0]
    t0 = at_us(DAY, "10:00:00")
    for sym in (SYM, SYM2):
        mine = [b for b in bars if b.symbol == sym]
        expected = [b for b in wiring.market.minute_bars(sym, DAY) if b.bar_end_us > t0]
        assert len(mine) == len(expected) == 210  # 240 session minutes minus the 30 that ended by 10:00
        assert [(b.bar_end_us, b.high_e4, b.volume) for b in mine] == [
            (b.bar_end_us, b.high_e4, b.volume) for b in expected
        ]
    assert all(b.complete and b.period == "1m" for b in bars)


def test_exec_sim_other_sources_keep_flat_quotes_and_no_bars(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _record_schedules(monkeypatch)
    wiring = build_sim(load_config(write_sim_config(tmp_path, start="10:00:00")))
    assert calls == [] and wiring.market is None
    (q,) = wiring.quotes(at_us(DAY, "10:00:05"))
    assert (q.last_e4, q.bid_px_e4, q.ask_px_e4) == (100_000, (100_000,), (100_100,))


def test_resting_buy_at_the_minute_high_fills_at_that_minute_end(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(_sim_source(tmp_path, write_sim_config, start="10:00:00"))
    wiring = build_sim(cfg)
    clk = wiring.sim_clock
    minute = next(b for b in wiring.market.minute_bars(SYM, DAY) if b.bar_start_us == at_us(DAY, "10:01:00"))
    facts: list[BrokerFact] = []

    class Sink:
        async def on_fact(self, fact: BrokerFact) -> None:
            facts.append(fact)

    async def main() -> None:
        await wiring.broker.open(Sink(), ["a1"], "EARLIEST")
        await clk.run_until(at_us(DAY, "10:00:30"))  # after the 10:00 bar started: only 10:01 onwards may match
        tok = wiring.broker.current_session()
        req = OrderRequest(
            cid=f"{DAY}:1:000001", account_id="a1", biz=OrderBiz.BUY, symbol=SYM, qty=100, price_e4=minute.high_e4
        )
        await wiring.broker.place(req, session=tok)
        await clk.run_until(minute.bar_end_us)

    asyncio.run(main())
    trades = [f for f in facts if isinstance(f, TradeFact)]
    assert len(trades) == 1
    assert trades[0].trade_us == minute.bar_end_us
    assert trades[0].price_e4 == min(minute.high_e4, minute.open_e4)


def test_exec_reference_quotes_follow_the_synthetic_market(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(_sim_source(tmp_path, write_sim_config, start="09:35:00", extra=SECOND_INSTRUMENT))
    wiring = build_sim(cfg)
    assert wiring.quotes(at_us(DAY, "09:29:55")) == []  # no trade revealed yet: nothing forged
    now = at_us(DAY, "10:15:20")
    quotes = wiring.quotes(now)
    assert [q.symbol for q in quotes] == [SYM, SYM2]
    for q, tick in zip(quotes, (100, 100), strict=True):
        st = wiring.market.state_at(q.symbol, now)
        assert (q.last_e4, q.exch_ts_ms, q.volume, q.amount_e4) == (
            st.last_e4,
            st.exch_us // 1000,
            st.cum_volume,
            st.cum_amount_e4,
        )
        assert q.bid_px_e4 == (st.last_e4,) and q.ask_px_e4 == (st.last_e4 + tick,) and q.recv_us == now

    # The driver pushes exactly these quotes to the REFERENCE chain.
    pushed: list[Any] = []

    async def on_quote(q: Any) -> None:
        pushed.append(q)

    async def noop(_s: Any) -> None:
        return None

    ref = types.SimpleNamespace(on_quote=on_quote, ensure_instruments=noop, subscribe=noop)
    rt = types.SimpleNamespace(started=True, c=types.SimpleNamespace(ref=ref))

    async def drive() -> None:
        task = asyncio.get_running_loop().create_task(wiring.drivers[0](rt))  # type: ignore[arg-type]
        while not pushed:
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(drive(), 10))
    for q in pushed:
        expected = wiring.market.state_at(q.symbol, q.recv_us)
        assert expected is not None and q.last_e4 == expected.last_e4
