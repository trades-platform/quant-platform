"""`[data.tickflow]` settings: strict parsing in `load_config` and passthrough to TickFlowConfig."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import qp_data.sources
from qp_cli.commands.data import _register_sources
from qp_cli.config import ConfigError, load_config
from qp_contracts.model.market import TradingCalendar
from qp_data.service import SourceRouter
from qp_data.sources import TickFlowConfig, TickFlowSource

TICKFLOW = '\n[data]\nsource = "tickflow"\n[data.tickflow]\ntoken = "secret://data/tickflow_token"\n'


class _Token:
    def reveal(self) -> str:
        return "k-test"


class _Resolver:
    def resolve(self, ref: str) -> _Token:
        assert ref == "secret://data/tickflow_token"
        return _Token()


def _config(tmp_path: Path, write_sim_config: Any, extra: str = "") -> Path:
    path: Path = write_sim_config(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + TICKFLOW + extra, encoding="utf-8")
    return path


def _registered(path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TickFlowConfig, SourceRouter]:
    seen: list[TickFlowConfig] = []

    class Spy(TickFlowSource):
        def __init__(self, config: TickFlowConfig, **kw: Any) -> None:
            seen.append(config)
            super().__init__(config, **kw)

    monkeypatch.setattr(qp_data.sources, "TickFlowSource", Spy)
    cfg = load_config(path)
    router = SourceRouter(calendar=TradingCalendar(market="CN_A", days=("20260401",)), clock=_Clock())
    assert _register_sources(cfg, router, _Resolver())  # type: ignore[arg-type]
    return seen[0], router


class _Clock:
    def now_us(self) -> int:
        return 0


def test_defaults(tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _config(tmp_path, write_sim_config)
    data = load_config(path).data
    assert data.tickflow_final_lag_ms == 60_000 and data.tickflow_adjust_modes is None
    tf, router = _registered(path, monkeypatch)
    assert tf.final_lag_us == 60_000_000
    assert tf.supported_adjust_modes == frozenset({"NONE", "FRONT_RATIO"})
    src = router.signal_source()
    assert src is not None and src[0] == "tickflow"
    assert src[1].caps().supported_adjust_modes == frozenset({"NONE", "FRONT_RATIO"})


def test_explicit_settings_pass_through(tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    extra = 'final_lag_ms = 0\nadjust_modes = ["NONE"]\nbase_url = "http://127.0.0.1:9"\n'
    tf, router = _registered(_config(tmp_path, write_sim_config, extra), monkeypatch)
    assert tf.final_lag_us == 0
    assert tf.supported_adjust_modes == frozenset({"NONE"}) and tf.base_url == "http://127.0.0.1:9"
    assert tf.roles == frozenset({"SIGNAL"}) and router.get_registration("tickflow").role == "SIGNAL"
    caps = router.signal_source()[1].caps()  # type: ignore[index]
    assert caps.supported_adjust_modes == frozenset({"NONE"})


@pytest.mark.parametrize(
    "leftover", ['stable_final_history = "true"', "stable_final_history = 1", "stable_final_history = false"]
)
def test_leftover_retired_key_is_ignored(
    tmp_path: Path, write_sim_config: Any, monkeypatch: pytest.MonkeyPatch, leftover: str
) -> None:
    path = _config(tmp_path, write_sim_config, leftover + "\n")
    assert load_config(path).data.tickflow_final_lag_ms == 60_000
    tf, _ = _registered(path, monkeypatch)
    assert tf.supported_adjust_modes == frozenset({"NONE", "FRONT_RATIO"})


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ("final_lag_ms = -1", "final_lag_ms must be >= 0"),
        ("final_lag_ms = true", "final_lag_ms must be an integer"),
        ("adjust_modes = []", "adjust_modes must not be empty"),
        ('adjust_modes = "NONE"', "adjust_modes must be a list of strings"),
        ('adjust_modes = ["FRONT_RATIO"]', "adjust_modes must include NONE"),
        ('adjust_modes = ["NONE", "BACK_RATIO"]', "allows only NONE and FRONT_RATIO"),
    ],
)
def test_invalid_settings_are_rejected(tmp_path: Path, write_sim_config: Any, extra: str, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        load_config(_config(tmp_path, write_sim_config, extra + "\n"))
