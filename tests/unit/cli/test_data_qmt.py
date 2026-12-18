"""`[data] source = "qmt"`: config/identity rules, SIGNAL-only assembly and the background subscribe loop."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from qp_broker_qmt.data_source import QPD_NATIVE_BAR_PERIODS, QPD_ROLLUP_PAIRS, QmtMarketDataSource
from qp_cli.commands.data import SignalSubscriber, data_secrets, subscribe_backoff_s
from qp_cli.config import ConfigError, PlatformConfig, load_config, reference_identity_of, today_exchange_day
from qp_cli.factories import qmt as qmt_factory
from qp_cli.secrets import SecretError, SecretValue, put_secret
from qp_contracts.ids import SourceId
from qp_contracts.model.market import TradingCalendar
from qp_contracts.rules import check_adjust_mode
from qp_data.service import SourceRouter

SYM = "600519.SH"
SIGNAL_KEY = "synthetic-qpd-data-val-01"
QMT_DATA = """
[data]
enabled = true
source = "qmt"
symbols = ["600519.SH"]
calendar = ["{today}"]
[data.qmt]
url = "tcp://127.0.0.1:9"
secret = "secret://data/qmt_signal_secret"
accounts = ["a1"]
"""


def _cfg_path(
    home: Path, write_sim_config: Any, *, data: str = QMT_DATA, replace: dict[str, str] | None = None
) -> Path:
    path: Path = write_sim_config(home)
    text = path.read_text(encoding="utf-8")
    for old, new in (replace or {}).items():
        assert old in text
        text = text.replace(old, new)
    path.write_text(text + data.replace("{today}", today_exchange_day()), encoding="utf-8")
    return path


def _load(home: Path, write_sim_config: Any, **kw: Any) -> PlatformConfig:
    return load_config(_cfg_path(home, write_sim_config, **kw))


def _write_secrets(cfg: PlatformConfig) -> None:
    # The production writer: DPAPI blobs on Windows (plaintext is refused there), owner-only plaintext on POSIX.
    put_secret(cfg.secrets_path, "exec", "qmt_ref", "synthetic-exec-val")
    put_secret(cfg.secrets_path, "data", "qmt_signal_secret", SIGNAL_KEY)


class _Resolver:
    def resolve(self, ref: str) -> SecretValue:
        return SecretValue(f"resolved:{ref}")


# ---------------------------------------------------------------------------
# configuration and identities
# ---------------------------------------------------------------------------


def test_qmt_data_section_defaults_and_reference_identity(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = _load(tmp_path, write_sim_config)
    q = cfg.data.qmt
    assert cfg.data.source == "qmt" and q is not None
    assert (q.identity, q.gateway_id, q.accounts, q.secret) == (
        "qpd-data-g1",
        "gw1",
        ("a1",),
        "secret://data/qmt_signal_secret",
    )
    assert (q.adjust_modes, q.stable_final_history, q.max_symbols_per_call) == (("NONE",), False, 50)
    assert cfg.exec.reference_identity is None and reference_identity_of(cfg) == "qpd-g1"
    declared = _load(
        tmp_path / "b",
        write_sim_config,
        data=QMT_DATA + '\n[exec.reference]\nidentity = "qpd-ref-g1"\n',
    )
    assert reference_identity_of(declared) == "qpd-ref-g1"


@pytest.mark.parametrize(
    ("data", "replace", "match"),
    [
        (QMT_DATA.replace("secret://data/", "secret://exec/"), None, r"secret://data/"),
        (QMT_DATA.replace('accounts = ["a1"]', "accounts = []"), None, "exactly one account"),
        (QMT_DATA.replace('accounts = ["a1"]', 'accounts = ["a1", "a2"]'), None, "exactly one account"),
        (QMT_DATA + 'identity = "qpd-g1x"\n', None, "qpd-data-"),
        (QMT_DATA + 'adjust_modes = ["NONE", "BACK"]\n', None, "adjust_modes"),
        (QMT_DATA + 'adjust_modes = ["FRONT_RATIO"]\n', None, "adjust_modes"),
        (QMT_DATA.split("[data.qmt]")[0], None, r"\[data.qmt\]"),
        (QMT_DATA, {'execution_group = "g1"': 'execution_group = "data-g1"'}, "execution_group"),
        (QMT_DATA + '\n[exec.reference]\nidentity = "qpd-data-x"\n', None, "reserved for qp-data"),
        (QMT_DATA + '\n[exec.reference]\nidentity = "qpx-ref"\n', None, "exec.reference.identity"),
        # three-identity collisions
        (QMT_DATA, {'identity = "qpx-g1"': 'identity = "qpd-data-g1"'}, "collides with exec.identity"),
        (QMT_DATA, {'monitor_identity = "qpm-g1"': 'monitor_identity = "qpd-data-g1"'}, "collides"),
        (QMT_DATA, {'identity = "qpx-g1"': 'identity = "qpd-g1"'}, "collides with exec.identity"),
    ],
)
def test_qmt_data_config_refusals(
    tmp_path: Path, write_sim_config: Any, data: str, replace: dict[str, str] | None, match: str
) -> None:
    with pytest.raises(ConfigError, match=match):
        _load(tmp_path, write_sim_config, data=data, replace=replace)


def test_data_group_prefix_is_refused_in_every_env(tmp_path: Path, write_sim_config: Any) -> None:
    with pytest.raises(ConfigError, match="execution_group"):
        _load(tmp_path, write_sim_config, data="", replace={'execution_group = "g1"': 'execution_group = "data-g1"'})


def test_data_secrets_decrypt_only_the_data_section(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = _load(tmp_path, write_sim_config)
    _write_secrets(cfg)
    resolver = data_secrets(cfg)
    assert resolver is not None
    assert resolver.resolve("secret://data/qmt_signal_secret").reveal() == SIGNAL_KEY
    with pytest.raises(SecretError) as err:
        resolver.resolve("secret://exec/qmt_ref")
    assert err.value.code == "E_SECRET_SECTION"


def test_signal_assembly_is_signal_only_with_seven_periods_and_gated_adjust_modes(
    tmp_path: Path, write_sim_config: Any
) -> None:
    extra = 'adjust_modes = ["NONE", "FRONT_RATIO"]\nstable_final_history = true\nmax_symbols_per_call = 20\n'
    extra += '[data.qmt.tls]\nca_file = "certs/ca.pem"\n[data.qmt.zmq]\nclient_secret_key = "secret://data/zk"\n'
    cfg = _load(tmp_path, write_sim_config, data=QMT_DATA + extra)
    qcfg = qmt_factory.signal_config(cfg, _Resolver())
    assert qcfg.roles == frozenset({"SIGNAL"}) and qcfg.identity == "qpd-data-g1"
    assert qcfg.accounts == ("a1",) and qcfg.secret == _Resolver().resolve("secret://data/qmt_signal_secret").reveal()
    assert qcfg.tls is not None and qcfg.tls.ca_file == str(cfg.home / "certs/ca.pem")
    assert qcfg.zmq is not None and qcfg.zmq.secret_key == _Resolver().resolve("secret://data/zk").reveal()
    caps = QmtMarketDataSource(qcfg).caps()
    assert caps.roles == frozenset({"SIGNAL"}) and caps.max_symbols_per_call == 20 and caps.stable_final_history
    assert caps.native_bar_periods == QPD_NATIVE_BAR_PERIODS and QPD_ROLLUP_PAIRS == frozenset({("120m", "60m")})
    assert caps.supported_adjust_modes == frozenset({"NONE", "FRONT_RATIO"})
    assert check_adjust_mode(caps, "120m", "FRONT_RATIO") is None
    assert check_adjust_mode(caps, "1m", "FRONT") is not None
    default = qmt_factory.signal_config(_load(tmp_path / "d", write_sim_config), _Resolver())
    assert default.supported_adjust_modes == frozenset({"NONE"}) and not default.stable_final_history


def test_builtin_reference_factory_uses_reference_identity_of(tmp_path: Path, write_sim_config: Any) -> None:
    ref_tbl = (
        '\n[exec.reference]\nidentity = "qpd-ref-g1"\nurl = "tcp://127.0.0.1:9"\nsecret = "secret://exec/qmt_ref"\n'
    )
    cfg = _load(tmp_path, write_sim_config, data=QMT_DATA + ref_tbl)
    ref = qmt_factory.reference(cfg, _Resolver())
    assert ref.identity == reference_identity_of(cfg) == "qpd-ref-g1"
    assert ref.caps().roles == frozenset({"REFERENCE"})
    with pytest.raises(ConfigError, match=r"secret://exec/"):
        _load(tmp_path / "x", write_sim_config, data=ref_tbl.replace("secret://exec/", "secret://data/"))
    with pytest.raises(ValueError, match="url"):
        qmt_factory.reference(_load(tmp_path / "y", write_sim_config), _Resolver())


# ---------------------------------------------------------------------------
# background subscribe loop
# ---------------------------------------------------------------------------


def test_subscribe_backoff_schedule_is_1_2_5_10_then_30_capped() -> None:
    assert [subscribe_backoff_s(n) for n in range(1, 8)] == [1.0, 2.0, 5.0, 10.0, 30.0, 30.0, 30.0]


class _WallClock:
    def now_us(self) -> int:
        return time.time_ns() // 1000


class _FlakySource:
    """Minimal SIGNAL MarketDataSource whose first `fail` subscriptions raise (e.g. session still held)."""

    def __init__(self, fail: int) -> None:
        self.fail = fail
        self.calls = 0

    def caps(self) -> Any:
        from qp_contracts.model.caps import DataCaps

        return DataCaps(source_id="qmt_qpd", roles=frozenset({"SIGNAL"}), heavy_gate=False, max_symbols_per_call=50)

    async def subscribe_quotes(self, symbols: Sequence[str], on_quote: Any) -> Any:
        self.calls += 1
        if self.calls <= self.fail:
            raise ConnectionError("gateway session still held by the previous process")

        class _Sub:
            def close(self) -> None:
                return None

        return _Sub()

    async def close(self) -> None:
        return None


def test_restart_race_backoff_retries_until_the_old_session_is_released() -> None:
    async def main() -> tuple[SignalSubscriber, _FlakySource, str]:
        cal = TradingCalendar(market="CN_A", days=(today_exchange_day(),))
        router = SourceRouter(calendar=cal, clock=_WallClock())
        src = _FlakySource(fail=6)
        router.register_source(src, is_external=False, role="SIGNAL", make_active=True)  # type: ignore[arg-type]
        router.mark_source_stale(SourceId("qmt_qpd"), "awaiting subscription")
        sub = SignalSubscriber(router, SourceId("qmt_qpd"), [SYM], backoff_s=(0.01, 0.02, 0.03, 0.04, 0.05))
        stop = asyncio.Event()
        task = asyncio.get_running_loop().create_task(sub.run(stop))
        while sub.successes == 0:
            assert not task.done()
            await asyncio.sleep(0.005)
        status = router.source_metrics()[0].health.status
        stop.set()
        await asyncio.wait_for(task, 2)
        return sub, src, status

    sub, src, status = asyncio.run(main())
    assert sub.delays == [0.01, 0.02, 0.03, 0.04, 0.05, 0.05] and src.calls == 7 and sub.attempts == 7
    assert status == "STALE"  # subscribed, but no quote yet


class _HookedSource:
    """Never fails; `during` runs while the subscribe call is in flight (e.g. RESP + BYE in one read)."""

    def __init__(self) -> None:
        self._inner = _FlakySource(fail=0)
        self.during: Any = None

    def caps(self) -> Any:
        return self._inner.caps()

    async def subscribe_quotes(self, symbols: Sequence[str], on_quote: Any) -> Any:
        if self.during is not None:
            hook, self.during = self.during, None
            hook()
        await asyncio.sleep(0)
        return await self._inner.subscribe_quotes(symbols, on_quote)

    async def close(self) -> None:
        return None


def _subscriber(backoff_s: tuple[float, ...]) -> tuple[SignalSubscriber, _HookedSource, SourceRouter]:
    cal = TradingCalendar(market="CN_A", days=(today_exchange_day(),))
    router = SourceRouter(calendar=cal, clock=_WallClock())
    src = _HookedSource()
    router.register_source(src, is_external=False, role="SIGNAL", make_active=True)  # type: ignore[arg-type]
    return SignalSubscriber(router, SourceId("qmt_qpd"), [SYM], backoff_s=backoff_s), src, router


def test_terminal_state_after_a_live_session_still_waits_the_backoff() -> None:
    async def main() -> tuple[float, SignalSubscriber]:
        sub, src, _router = _subscriber((0.3, 0.6))
        src.during = lambda: sub.on_connection("LIVE", False)  # the session turns LIVE during the first call
        stop = asyncio.Event()
        task = asyncio.get_running_loop().create_task(sub.run(stop))
        await _until_true(lambda: sub.successes >= 1)
        await asyncio.sleep(0.05)
        attempts = sub.attempts
        t0 = time.monotonic()
        sub.on_connection("REPLACED", True)
        await _until_true(lambda: sub.attempts == attempts + 1)
        elapsed = time.monotonic() - t0
        stop.set()
        await asyncio.wait_for(task, 2)
        return elapsed, sub

    elapsed, sub = asyncio.run(main())
    assert elapsed >= 0.25 and sub.delays == [0.3]


def test_terminal_state_while_subscribe_is_in_flight_is_not_lost() -> None:
    async def main() -> tuple[SignalSubscriber, str]:
        sub, src, router = _subscriber((0.02, 0.05))

        def live_then_replaced() -> None:
            sub.on_connection("LIVE", False)
            sub.on_connection("REPLACED", True)

        src.during = live_then_replaced
        stop = asyncio.Event()
        task = asyncio.get_running_loop().create_task(sub.run(stop))
        await _until_true(lambda: sub.attempts == 2)
        status = router.source_metrics()[0].health.status
        stop.set()
        await asyncio.wait_for(task, 2)
        return sub, status

    sub, status = asyncio.run(main())
    assert sub.successes == 2 and sub.delays == [0.02] and status == "STALE"


async def _until_true(pred: Any, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.005)
