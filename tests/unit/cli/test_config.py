"""`load_config` validation of fee components and simulator instruments, and its non-fatal warnings."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.unit.cli.conftest import LIVE_EDIT

from qp_cli.config import ConfigError, load_config
from qp_cli.main import main


def _write(home: Path, write_sim_config: Any, old: str, new: str) -> Path:
    path: Path = write_sim_config(home)
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('name = "COMMISSION"', 'name = "BROKERAGE"', r"exec\.fees\.components\[0\]"),
        ('side = "BOTH"', 'side = "EITHER"', r"exec\.fees\.components\[0\]"),
        ("rate_e8 = 25000", "rate_e8 = -1", r"exec\.fees\.components\[0\]"),
        ("min_e4 = 50000", "min_e4 = -1", r"exec\.fees\.components\[0\]"),
        ("tick_e4 = 100", "tick_e4 = 0", r"sim\.instruments\[0\]\.tick_e4 must be > 0"),
        ("lot = 100", "lot = 0", r"sim\.instruments\[0\]\.lot must be > 0"),
        ("down_limit_e4 = 90000", "down_limit_e4 = 110001", r"sim\.instruments\[0\]\.down_limit_e4 must be <="),
    ],
    ids=["fee-name", "fee-side", "fee-rate", "fee-min", "tick", "lot", "limits"],
)
def test_invalid_fee_components_and_instruments_are_refused(
    tmp_path: Path, write_sim_config: Any, old: str, new: str, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(_write(tmp_path, write_sim_config, old, new))


def test_valid_config_loads_without_warnings(tmp_path: Path, write_sim_config: Any) -> None:
    cfg = load_config(_write(tmp_path, write_sim_config, "down_limit_e4 = 90000", "down_limit_e4 = 110000"))
    assert cfg.warnings == ()
    assert cfg.sim is not None and cfg.sim.instruments[0].down_limit_e4 == cfg.sim.instruments[0].up_limit_e4


def test_sim_section_in_live_config_is_a_warning_not_an_error(
    tmp_path: Path, write_sim_config: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, write_sim_config, 'env = "sim"', 'env = "live"')
    path.write_text(path.read_text().replace(*LIVE_EDIT, 1))
    cfg = load_config(path)
    assert len(cfg.warnings) == 1 and "[sim]" in cfg.warnings[0]
    assert main(["down", "--config", str(path), "--web-only"]) == 0
    assert "config warning: [sim]" in capsys.readouterr().err
