"""Seven bar periods, window rules A/B, history rollup, adjust-mode gating and the adjusted-read contract."""

from __future__ import annotations

import inspect
from typing import get_args

import msgspec
import pytest

from qp_contracts.enums import M1_ADJUST_MODES, AdjustMode, BarPeriod, DataErrorCode
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.market import Bar, BarBatch, HistoryRequest
from qp_contracts.model.trigger import TriggerPlan, TriggerPlanLimits, WindowSpec
from qp_contracts.ports.datafeed import DataFeed
from qp_contracts.rules import (
    BAR_PERIODS,
    DATA_ERROR_RETRYABLE,
    QMT_DIVIDEND_TYPE,
    TICKFLOW_SDK_ADJUST_TYPE,
    TRIGGER_PERIOD_MINUTES,
    at_us,
    bar_windows,
    check_adjust_mode,
    effective_adjust_modes,
    history_period_source,
    normalize_trigger_plan,
    periods_due_at,
    requires_anchor_day,
    rollup_bar,
    rollup_child,
    trading_day_of_us,
    window_for_event_us,
    windows_enclosing,
    windows_for_event_us,
    windows_touched,
)

DAY = "20260401"


def t(hms: str) -> int:
    return at_us(DAY, hms)


def caps(**kw: object) -> DataCaps:
    base: dict[str, object] = {
        "source_id": "tickflow",
        "roles": frozenset({"SIGNAL"}),
        "heavy_gate": False,
        "max_symbols_per_call": 50,
    }
    base.update(kw)
    return DataCaps(**base)  # type: ignore[arg-type]


# ---------------------------------------------------------------- vocabulary


def test_seven_periods_and_adjust_modes_vocabulary() -> None:
    assert BAR_PERIODS == get_args(BarPeriod) == ("1m", "5m", "15m", "30m", "60m", "120m", "1d")
    assert tuple(TRIGGER_PERIOD_MINUTES) == BAR_PERIODS
    assert get_args(AdjustMode) == ("NONE", "FRONT", "BACK", "FRONT_RATIO", "BACK_RATIO")
    assert frozenset({"NONE", "FRONT_RATIO"}) == M1_ADJUST_MODES
    # 1:1 with QMT DividendType and the TickFlow SDK AdjustType (both bijective).
    assert set(QMT_DIVIDEND_TYPE) == set(get_args(AdjustMode)) == set(TICKFLOW_SDK_ADJUST_TYPE)
    assert set(QMT_DIVIDEND_TYPE.values()) == {"none", "front", "back", "front_ratio", "back_ratio"}
    assert QMT_DIVIDEND_TYPE["FRONT_RATIO"] == "front_ratio" and TICKFLOW_SDK_ADJUST_TYPE["FRONT_RATIO"] == "forward"
    assert len(set(TICKFLOW_SDK_ADJUST_TYPE.values())) == 5
    assert set(DATA_ERROR_RETRYABLE) == set(get_args(DataErrorCode))
    assert {"E_ADJUST_UNSUPPORTED", "E_ADJUST_RANGE", "E_BAD_DATA"} <= set(get_args(DataErrorCode))


# ---------------------------------------------------------------- windows


def test_bar_windows_for_all_seven_periods() -> None:
    counts = {p: len(bar_windows(DAY, p)) for p in BAR_PERIODS}
    assert counts == {"1m": 240, "5m": 48, "15m": 16, "30m": 8, "60m": 4, "120m": 2, "1d": 1}
    assert sum(counts.values()) == 319
    assert len({e for p in BAR_PERIODS for _, e in bar_windows(DAY, p)}) == 240
    assert bar_windows(DAY, "120m") == ((t("09:30:00"), t("11:30:00")), (t("13:00:00"), t("15:00:00")))
    assert bar_windows(DAY, "1d") == ((t("09:30:00"), t("15:00:00")),)
    assert bar_windows(DAY, "30m")[3] == (t("11:00:00"), t("11:30:00"))


def test_event_attribution_checks_the_session_first() -> None:
    def periods_of(hms: str) -> dict[str, tuple[int, int]]:
        return dict(windows_for_event_us(DAY, t(hms)))

    at_1030 = periods_of("10:30:00")
    assert at_1030["1m"] == (t("10:30:00"), t("10:31:00"))
    assert at_1030["60m"] == (t("10:30:00"), t("11:30:00"))
    assert at_1030["120m"] == (t("09:30:00"), t("11:30:00"))
    at_1130 = periods_of("11:30:00")
    assert at_1130["1m"] == (t("11:29:00"), t("11:30:00")) and at_1130["120m"] == (t("09:30:00"), t("11:30:00"))
    assert periods_of("13:00:00")["5m"] == (t("13:00:00"), t("13:05:00"))
    at_1500 = periods_of("15:00:00")
    assert list(at_1500) == list(BAR_PERIODS)
    assert all(end == t("15:00:00") for _, end in at_1500.values())
    # Lunch break and outside sessions belong to no window, not even the daily one.
    assert windows_for_event_us(DAY, t("12:00:00")) == ()
    assert windows_for_event_us(DAY, t("09:29:59")) == ()
    assert window_for_event_us(DAY, "1d", t("12:00:00")) is None
    assert window_for_event_us(DAY, "1d", t("13:00:00")) == (t("09:30:00"), t("15:00:00"))
    assert window_for_event_us(DAY, "120m", t("15:00:00")) == (t("13:00:00"), t("15:00:00"))


def test_rule_a_enclosing_windows() -> None:
    ts = t("10:17:00") + 1
    got = windows_enclosing(DAY, ts)
    assert got == (
        ("1m", (t("10:17:00"), t("10:18:00"))),
        ("5m", (t("10:15:00"), t("10:20:00"))),
        ("15m", (t("10:15:00"), t("10:30:00"))),
        ("30m", (t("10:00:00"), t("10:30:00"))),
        ("60m", (t("09:30:00"), t("10:30:00"))),
        ("120m", (t("09:30:00"), t("11:30:00"))),
        ("1d", (t("09:30:00"), t("15:00:00"))),
    )
    # A lunch-break change breaks only the daily window;
    # a change exactly on a boundary encloses no window starting there.
    assert windows_enclosing(DAY, t("12:10:00")) == (("1d", (t("09:30:00"), t("15:00:00"))),)
    assert all(start != t("10:30:00") for _, (start, _end) in windows_enclosing(DAY, t("10:30:00")))


def test_rule_b_touched_windows() -> None:
    # Lunch reconnect, first afternoon quote exactly at 13:00:00: daily + every intraday first afternoon window.
    touched = windows_touched(DAY, t("12:10:00"), t("13:00:00"))
    assert dict(touched) == {
        "1m": (t("13:00:00"), t("13:01:00")),
        "5m": (t("13:00:00"), t("13:05:00")),
        "15m": (t("13:00:00"), t("13:15:00")),
        "30m": (t("13:00:00"), t("13:30:00")),
        "60m": (t("13:00:00"), t("14:00:00")),
        "120m": (t("13:00:00"), t("15:00:00")),
        "1d": (t("09:30:00"), t("15:00:00")),
    }
    # Last trusted quote exactly at 15:00:00: every tail window is affected (lo inclusive on tails).
    tails = windows_touched(DAY, t("15:00:00"), None)
    assert [p for p, _ in tails] == list(BAR_PERIODS)
    assert all(end == t("15:00:00") for _, (_s, end) in tails)
    # lo on a regular boundary does not touch the window ending there.
    assert ("1m", (t("10:29:00"), t("10:30:00"))) not in windows_touched(DAY, t("10:30:00"), t("10:30:00"))
    # Pending first quote (hi = +inf) since session start: everything from the open onwards.
    assert len(windows_touched(DAY, t("09:30:00"), None)) == 319
    with pytest.raises(ValueError):
        windows_touched(DAY, t("10:00:00"), t("09:00:00"))


def test_periods_due_and_trading_day_of_us() -> None:
    assert periods_due_at(DAY, t("09:31:00")) == ("1m",)
    assert periods_due_at(DAY, t("10:30:00")) == ("1m", "5m", "15m", "30m", "60m")
    assert periods_due_at(DAY, t("11:30:00")) == ("1m", "5m", "15m", "30m", "60m", "120m")
    assert periods_due_at(DAY, t("15:00:00")) == BAR_PERIODS
    assert periods_due_at(DAY, t("12:00:00")) == ()
    assert trading_day_of_us(at_us("20260402", "00:00:00")) == "20260402"
    assert trading_day_of_us(at_us("20260402", "00:00:00") - 1) == "20260401"


# ---------------------------------------------------------------- rollup


def _bar(period: str, start: int, end: int, o: int, h: int, lo: int, c: int, **kw: object) -> Bar:
    fields: dict[str, object] = {
        "symbol": "600519.SH",
        "period": period,
        "bar_start_us": start,
        "bar_end_us": end,
        "open_e4": o,
        "high_e4": h,
        "low_e4": lo,
        "close_e4": c,
        "volume": 100,
        "amount_e4": 10_000,
        "source": "qmt_qpd",
        "src_gen": 1,
        "derivation": "NATIVE",
    }
    fields.update(kw)
    return Bar(**fields)  # type: ignore[arg-type]


def _hourly() -> list[Bar]:
    return [
        _bar("60m", s, e, 100 + i, 110 + i, 90 - i, 105 + i, src_gen=1 + i)
        for i, (s, e) in enumerate(bar_windows(DAY, "60m"))
    ]


def test_rollup_bar_same_day_tiling() -> None:
    kids = _hourly()
    am = rollup_bar(kids[:2], period="120m", start_us=t("09:30:00"), end_us=t("11:30:00"))
    assert (am.open_e4, am.high_e4, am.low_e4, am.close_e4) == (100, 111, 89, 106)
    assert (am.volume, am.amount_e4, am.src_gen, am.derivation) == (200, 20_000, 2, "AGGREGATED")
    day = rollup_bar(kids, period="1d", start_us=t("09:30:00"), end_us=t("15:00:00"))
    assert (day.open_e4, day.close_e4, day.volume) == (100, 108, 400)

    bad_cases = [
        (kids[:1], "120m", t("09:30:00"), t("11:30:00")),  # missing child
        ([kids[1], kids[0]], "120m", t("09:30:00"), t("11:30:00")),  # out of order
        (kids[:2], "120m", t("09:30:00"), t("11:00:00")),  # not a parent window
        (kids[:2], "60m", t("09:30:00"), t("10:30:00")),  # child not shorter
        ([kids[0], msgspec.structs.replace(kids[1], complete=False)], "120m", t("09:30:00"), t("11:30:00")),
        ([kids[0], msgspec.structs.replace(kids[1], source="tickflow")], "120m", t("09:30:00"), t("11:30:00")),
        ([], "120m", t("09:30:00"), t("11:30:00")),
    ]
    for children, period, start, end in bad_cases:
        with pytest.raises(ValueError):
            rollup_bar(children, period=period, start_us=start, end_us=end)


# ---------------------------------------------------------------- caps & adjust gating


def test_data_caps_history_defaults_closed_and_rollup_licences() -> None:
    c = caps()
    assert c.native_bar_periods == frozenset() and c.rollup_pairs == frozenset()
    assert c.stable_final_history is False and c.supported_adjust_modes == frozenset({"NONE"})
    qmt = caps(native_bar_periods=frozenset({"1m", "5m", "60m", "1d"}), rollup_pairs=frozenset({("120m", "60m")}))
    assert history_period_source(qmt, "60m") == "NATIVE" and history_period_source(qmt, "120m") == "ROLLUP"
    assert rollup_child(qmt, "120m") == "60m"
    assert history_period_source(qmt, "15m") is None and history_period_source(qmt, "1w") is None
    # A licence needs a native child; it is never inferred from native children alone.
    assert history_period_source(caps(native_bar_periods=frozenset({"60m"})), "120m") is None
    assert history_period_source(caps(rollup_pairs=frozenset({("120m", "60m")})), "120m") is None

    for bad in (
        {"rollup_pairs": frozenset({("120m", "60m"), ("120m", "30m")})},  # two licences for one target
        {"rollup_pairs": frozenset({("60m", "120m")})},  # child longer than target
        {"rollup_pairs": frozenset({("1d", "1d")})},
        {"supported_adjust_modes": frozenset({"FRONT_RATIO"})},  # NONE is always served
    ):
        with pytest.raises(ValueError):
            caps(**bad)


def test_adjust_mode_hard_ceiling() -> None:
    wide = caps(supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO", "BACK_RATIO", "FRONT"}))
    assert effective_adjust_modes(wide) == M1_ADJUST_MODES
    assert check_adjust_mode(wide, "60m", "FRONT_RATIO") is None
    assert check_adjust_mode(wide, "1d", "NONE") is None
    for mode in ("FRONT", "BACK", "BACK_RATIO", "QFQ"):
        assert check_adjust_mode(wide, "60m", mode) == "E_ADJUST_UNSUPPORTED"
    # Outside the seven periods (ticks, weekly) only NONE.
    assert check_adjust_mode(wide, "tick", "FRONT_RATIO") == "E_ADJUST_UNSUPPORTED"
    assert check_adjust_mode(wide, "1w", "FRONT_RATIO") == "E_ADJUST_UNSUPPORTED"
    assert check_adjust_mode(wide, "1w", "NONE") is None
    # Source not declaring FRONT_RATIO.
    assert check_adjust_mode(caps(), "60m", "FRONT_RATIO") == "E_ADJUST_UNSUPPORTED"
    assert requires_anchor_day("FRONT_RATIO") and requires_anchor_day("FRONT")
    assert not any(requires_anchor_day(m) for m in ("NONE", "BACK", "BACK_RATIO"))


def _batch(**kw: object) -> BarBatch:
    fields: dict[str, object] = {
        "symbol": "600519.SH",
        "period": "1d",
        "columns": {},
        "sources": (),
        "derivations": (),
        "segments": (),
    }
    fields.update(kw)
    return BarBatch(**fields)  # type: ignore[arg-type]


def test_bar_batch_adjust_echo_and_anchor_day() -> None:
    plain = _batch()
    assert plain.adjust_mode == "NONE" and plain.anchor_day is None
    # Defaults are omitted on the wire, so existing NONE batches and requests encode exactly as before.
    assert b"adjust_mode" not in msgspec.json.encode(plain)
    legacy_req = HistoryRequest(symbols=("600519.SH",), period="5m", start_us=0, end_us=1)
    assert b"adjust_mode" not in msgspec.json.encode(legacy_req)

    fr = _batch(adjust_mode="FRONT_RATIO", anchor_day=DAY)
    assert msgspec.json.decode(msgspec.json.encode(fr), type=BarBatch) == fr
    with pytest.raises(ValueError):
        _batch(adjust_mode="FRONT_RATIO")
    with pytest.raises(ValueError):
        _batch(adjust_mode="NONE", anchor_day=DAY)
    with pytest.raises(ValueError):
        _batch(adjust_mode="BACK_RATIO", anchor_day=DAY)
    # A peer echoing FRONT_RATIO without an anchor day, or an unknown mode, fails decoding.
    with pytest.raises(msgspec.ValidationError):
        msgspec.json.decode(msgspec.json.encode(plain)[:-1] + b',"adjust_mode":"FRONT_RATIO"}', type=BarBatch)
    with pytest.raises(msgspec.ValidationError):
        msgspec.json.decode(msgspec.json.encode(plain)[:-1] + b',"adjust_mode":"QFQ"}', type=BarBatch)

    req = HistoryRequest(symbols=("600519.SH",), period="60m", start_us=0, end_us=1, adjust_mode="FRONT_RATIO")
    assert msgspec.json.decode(msgspec.json.encode(req), type=HistoryRequest).adjust_mode == "FRONT_RATIO"


def test_datafeed_bars_takes_adjust_mode_keyword() -> None:
    sig = inspect.signature(DataFeed.bars)
    param = sig.parameters["adjust_mode"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default == "NONE"


# ---------------------------------------------------------------- capacity


def test_max_window_cells_per_group() -> None:
    syms = tuple(f"{600000 + i:06d}.SH" for i in range(2000))
    limits = TriggerPlanLimits()
    assert limits.max_window_cells == 8000

    def errors(n: int, periods: tuple[BarPeriod, ...]) -> list[str]:
        plan = TriggerPlan(windows=(WindowSpec(id="w", symbols=syms[:n], periods=periods),))
        return [e.detail or "" for e in normalize_trigger_plan(plan, limits)[1]]

    assert errors(1142, BAR_PERIODS) == []
    assert any("max_window_cells" in d for d in errors(1143, BAR_PERIODS))
    assert errors(2000, ("1m", "5m", "60m", "1d")) == []
    norm, errs = normalize_trigger_plan(
        TriggerPlan(windows=(WindowSpec(id="w", symbols=("600519.SH",), periods=("1d", "1m", "120m", "15m")),))
    )
    assert not errs and norm.windows[0].periods == ("1m", "15m", "120m", "1d")
