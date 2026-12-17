"""Unit tests for the seven-period BarAggregator, anti-mixing, WATERMARK/DEADLINE, and Missing reasons."""

from __future__ import annotations

import pytest

from qp_contracts.ids import Symbol, TradingDay
from qp_contracts.model.market import Bar, Quote, TradingCalendar
from qp_contracts.rules import at_us, bar_windows
from qp_data.service import BarAggregator

DAY: TradingDay = "20261216"
SYM_A: Symbol = "600000.SH"
SYM_B: Symbol = "000001.SZ"
SYM_C: Symbol = "300750.SZ"
SYM_D: Symbol = "688001.SH"
SYM_E: Symbol = "601318.SH"
CAL = TradingCalendar(market="CN_A", days=(DAY, "20261217"))


def _q(
    sym: Symbol,
    hms: str,
    last_e4: int,
    vol: int | None,
    amt_e4: int | None = None,
    *,
    source: str = "tickflow",
    src_gen: int = 1,
    src_seq: int | None = None,
    stale: bool = False,
    offset_ms: int = 0,
) -> Quote:
    exch_ms = at_us(DAY, hms) // 1000 + offset_ms
    return Quote(
        symbol=sym,
        exch_ts_ms=exch_ms,
        recv_us=exch_ms * 1000 + 50_000,
        last_e4=last_e4,
        volume=vol,
        amount_e4=amt_e4 if amt_e4 is not None else (0 if vol is None else vol * last_e4),
        source=source,
        src_gen=src_gen,
        src_seq=src_seq,
        stale=stale,
    )


def test_5m_and_60m_session_anchored_windows_regular_vs_tail_and_filtering() -> None:
    assert len(bar_windows(DAY, "5m")) == 48
    assert len(bar_windows(DAY, "60m")) == 4

    agg = BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=3_000_000)
    agg.bind_active_source("tickflow", 1)

    agg.on_quote(_q(SYM_A, "09:29:50", 99_000, 50))
    stale_evs = agg.on_quote(_q(SYM_A, "09:30:10", 120_000, 100, stale=True))
    assert [e.kind for e in stale_evs] == ["STALE"]

    rec_evs = agg.on_quote(_q(SYM_A, "09:30:20", 100_000, 200, 20_000_000))
    assert [e.kind for e in rec_evs] == ["RECOVERED"]
    agg.on_quote(_q(SYM_A, "09:34:59", 102_000, 500, 50_600_000))
    # Exact 09:35:00 belongs to NEXT regular window [09:35, 09:40)
    agg.on_quote(_q(SYM_A, "09:35:00", 103_000, 700, 71_200_000))
    agg.on_quote(_q(SYM_A, "12:00:00", 200_000, 999))
    # Exact 11:30:00 tail belongs to [11:25, 11:30] and 60m [10:30, 11:30]
    agg.on_quote(_q(SYM_A, "11:26:00", 104_000, 900, 92_000_000))
    agg.on_quote(_q(SYM_A, "11:30:00", 105_000, 1000, 102_500_000))

    sealed = agg.check_deadline_seals(at_us(DAY, "11:30:00") + 3_000_000)
    by_key = {(sw.period, sw.start_us, sw.end_us): sw for sw in sealed}

    w1 = by_key[("5m", at_us(DAY, "09:30:00"), at_us(DAY, "09:35:00"))]
    b1 = w1.bars[SYM_A]
    assert (b1.open_e4, b1.high_e4, b1.low_e4, b1.close_e4) == (100_000, 102_000, 100_000, 102_000)
    assert b1.volume == 500 and b1.amount_e4 == 50_600_000 and b1.complete and b1.final
    assert w1.released_us > w1.end_us

    w2 = by_key[("5m", at_us(DAY, "09:35:00"), at_us(DAY, "09:40:00"))]
    assert w2.bars[SYM_A].open_e4 == 103_000 and w2.bars[SYM_A].volume == 200

    wt = by_key[("5m", at_us(DAY, "11:25:00"), at_us(DAY, "11:30:00"))]
    assert wt.seal_reason == "DEADLINE"
    assert wt.bars[SYM_A].open_e4 == 104_000 and wt.bars[SYM_A].close_e4 == 105_000 and wt.bars[SYM_A].volume == 300

    w60_tail = by_key[("60m", at_us(DAY, "10:30:00"), at_us(DAY, "11:30:00"))]
    assert w60_tail.bars[SYM_A].close_e4 == 105_000 and w60_tail.released_us > w60_tail.end_us


def test_source_switch_four_step_anti_mixing_and_60m_truncation() -> None:
    agg = BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=3_000_000)
    agg.bind_active_source("vendor_a", 1)

    agg.on_quote(_q(SYM_A, "09:30:10", 100_000, 100, 10_000_000, source="vendor_a", src_gen=1))
    agg.on_quote(_q(SYM_A, "09:31:00", 101_000, 300, 30_200_000, source="vendor_a", src_gen=1))

    evs = agg.interrupt(
        kind="SOURCE_CHANGED",
        new_source="vendor_b",
        new_src_gen=2,
        ts_us=at_us(DAY, "09:32:00"),
    )
    assert [e.kind for e in evs] == ["SOURCE_CHANGED", "GAP"]

    agg.on_quote(_q(SYM_A, "09:33:00", 150_000, 50_000, 500_000_000, source="vendor_b", src_gen=2))
    agg.on_quote(_q(SYM_A, "09:36:00", 102_000, 50_400, 504_080_000, source="vendor_b", src_gen=2))
    agg.on_quote(_q(SYM_A, "09:41:00", 102_500, 50_700, 507_155_000, source="vendor_b", src_gen=2))
    agg.on_quote(_q(SYM_A, "10:31:00", 103_000, 51_000, 510_245_000, source="vendor_b", src_gen=2))

    sealed = agg.check_deadline_seals(at_us(DAY, "11:30:00") + 3_000_000)
    by_key = {(sw.period, sw.start_us): sw for sw in sealed}

    b_5m_0 = by_key[("5m", at_us(DAY, "09:30:00"))].bars[SYM_A]
    assert b_5m_0.source == "vendor_a" and b_5m_0.volume == 300 and b_5m_0.high_e4 == 101_000
    assert b_5m_0.complete is False and b_5m_0.source_changed is False

    b_5m_1 = by_key[("5m", at_us(DAY, "09:35:00"))].bars[SYM_A]
    assert b_5m_1.source == "vendor_b" and b_5m_1.volume == 400 and b_5m_1.complete is True
    assert b_5m_1.source_changed is True

    b_5m_2 = by_key[("5m", at_us(DAY, "09:40:00"))].bars[SYM_A]
    assert b_5m_2.source_changed is False and b_5m_2.volume == 300

    b_60m_0 = by_key[("60m", at_us(DAY, "09:30:00"))].bars[SYM_A]
    assert b_60m_0.source == "vendor_a" and b_60m_0.volume == 300 and b_60m_0.complete is False

    b_60m_1 = by_key[("60m", at_us(DAY, "10:30:00"))].bars[SYM_A]
    assert b_60m_1.source == "vendor_b" and b_60m_1.complete is True and b_60m_1.source_changed is True


def test_same_source_reconnect_emits_gap_only_and_never_sets_source_changed() -> None:
    agg = BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=3_000_000)
    agg.bind_active_source("tickflow", 1)

    agg.on_quote(_q(SYM_A, "09:30:10", 100_000, 100, source="tickflow", src_gen=1))
    evs = agg.on_quote(_q(SYM_A, "09:32:00", 101_000, 200, source="tickflow", src_gen=2))
    assert [e.kind for e in evs] == ["GAP"]

    assert agg.on_quote(_q(SYM_A, "09:36:00", 999_000, 999, source="tickflow", src_gen=1)) == []

    agg.on_quote(_q(SYM_A, "09:36:00", 102_000, 350, source="tickflow", src_gen=2))
    sealed = agg.check_deadline_seals(at_us(DAY, "09:40:00") + 3_000_000)
    by_start = {sw.start_us: sw for sw in sealed if sw.period == "5m"}
    assert by_start[at_us(DAY, "09:30:00")].bars[SYM_A].complete is False
    b_clean = by_start[at_us(DAY, "09:35:00")].bars[SYM_A]
    assert b_clean.complete is True and b_clean.source_changed is False and b_clean.volume == 150


def test_watermark_seal_regular_vs_tail_inclusive_and_late_drop() -> None:
    agg = BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=5_000_000)
    agg.bind_active_source("tickflow", 1)
    agg.set_watermark_capability("tickflow", supports_watermark=True)

    agg.on_quote(_q(SYM_A, "09:31:00", 100_000, 100))
    w_sealed = agg.check_watermark_seals(
        "tickflow", 1, at_us(DAY, "09:35:00"), covers_inclusive=False, now_us=at_us(DAY, "09:35:00") + 10_000
    )
    # 1m 09:30..09:35 and 5m 09:30-09:35 are proven by the regular-boundary watermark.
    assert {(sw.period, sw.end_us) for sw in w_sealed} == {("5m", at_us(DAY, "09:35:00"))} | {
        ("1m", at_us(DAY, hms)) for hms in ("09:31:00", "09:32:00", "09:33:00", "09:34:00", "09:35:00")
    }
    assert all(sw.seal_reason == "WATERMARK" and sw.released_us > sw.end_us for sw in w_sealed)

    agg.on_quote(_q(SYM_A, "09:34:00", 200_000, 500))
    assert agg.stats_for("tickflow").late_count == 1
    assert agg.stats_for("tickflow").sealed_watermark == 6

    agg.on_quote(_q(SYM_A, "11:28:00", 101_000, 600))
    excl = agg.check_watermark_seals(
        "tickflow", 1, at_us(DAY, "11:30:00"), covers_inclusive=False, now_us=at_us(DAY, "11:30:00") + 1_000
    )
    assert all(sw.end_us < at_us(DAY, "11:30:00") for sw in excl)

    incl = agg.check_watermark_seals(
        "tickflow", 1, at_us(DAY, "11:30:00"), covers_inclusive=True, now_us=at_us(DAY, "11:30:00") + 2_000
    )
    assert {(sw.period, sw.end_us, sw.seal_reason) for sw in incl} == {
        (p, at_us(DAY, "11:30:00"), "WATERMARK") for p in ("1m", "5m", "15m", "30m", "60m", "120m")
    }


def test_all_five_missing_reasons_and_seq_drop_gap() -> None:
    agg = BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=3_000_000)
    agg.bind_active_source("tickflow", 1)
    agg.set_suspended(SYM_B, True)
    # SYM_E enters the quote subscription mid-session: its first window is PARTIAL_START for every subscriber.
    agg.observe([SYM_E], at_us(DAY, "09:31:00"))
    agg.on_quote(_q(SYM_E, "09:33:00", 300_000, 5_000))

    agg.on_quote(_q(SYM_A, "09:31:00", 100_000, 100, src_seq=1))
    agg.on_quote(_q(SYM_C, "09:31:00", 200_000, 50, src_seq=1))
    gap_evs = agg.on_quote(_q(SYM_C, "09:32:00", 201_000, 80, src_seq=3))
    assert [e.kind for e in gap_evs] == ["GAP"]

    agg.on_quote(_q(SYM_A, "09:36:00", 100_000, 100, src_seq=2))

    sealed = agg.check_deadline_seals(at_us(DAY, "09:40:00") + 3_000_000)
    by_start = {sw.start_us: sw for sw in sealed if sw.period == "5m"}

    sl_partial = agg.build_slice(by_start[at_us(DAY, "09:30:00")], symbols=[SYM_E])
    assert [(m.symbol, m.reason) for m in sl_partial.missing] == [(SYM_E, "PARTIAL_START")]
    assert sl_partial.complete is False
    assert agg.build_slice(by_start[at_us(DAY, "09:35:00")], symbols=[SYM_E]).missing[0].reason == "NO_DATA"

    sl1 = agg.build_slice(
        by_start[at_us(DAY, "09:30:00")],
        symbols=[SYM_A, SYM_B, SYM_C, SYM_D],
        effective_from_us=at_us(DAY, "09:29:00"),
    )
    bars1 = {b.symbol: b for b in sl1.bars}
    miss1 = {m.symbol: m.reason for m in sl1.missing}
    assert bars1[SYM_A].complete is True and bars1[SYM_C].complete is False
    assert miss1 == {SYM_B: "SUSPENDED", SYM_D: "NO_DATA"}

    sl2 = agg.build_slice(
        by_start[at_us(DAY, "09:35:00")],
        symbols=[SYM_A, SYM_B, SYM_D],
        effective_from_us=at_us(DAY, "09:29:00"),
    )
    assert {m.symbol: m.reason for m in sl2.missing} == {
        SYM_A: "NO_TRADE",
        SYM_B: "SUSPENDED",
        SYM_D: "NO_DATA",
    }

    agg2 = BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=3_000_000)
    agg2.bind_active_source("tickflow", 1)
    agg2.interrupt(kind="RECONNECT", new_source="tickflow", new_src_gen=2, ts_us=at_us(DAY, "09:32:00"))
    sealed2 = agg2.check_deadline_seals(at_us(DAY, "09:35:00") + 3_000_000)
    sw_gap = next(sw for sw in sealed2 if sw.period == "5m")
    # 1m windows before the reconnect are untouched; from 09:32 on (rule B, still open) they are GAP too.
    by_1m = {sw.end_us: sw for sw in sealed2 if sw.period == "1m"}
    assert agg2.build_slice(by_1m[at_us(DAY, "09:32:00")], symbols=[SYM_A]).missing[0].reason == "NO_DATA"
    assert agg2.build_slice(by_1m[at_us(DAY, "09:33:00")], symbols=[SYM_A]).missing[0].reason == "GAP"
    sl_gap = agg2.build_slice(sw_gap, symbols=[SYM_A], effective_from_us=at_us(DAY, "09:29:00"))
    assert [(m.symbol, m.reason) for m in sl_gap.missing] == [(SYM_A, "GAP")]


def test_native_bar_continuity_gap_and_invalid_lateness() -> None:
    with pytest.raises(ValueError):
        BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=0)

    agg = BarAggregator(calendar=CAL, started_us=at_us(DAY, "09:29:00"), allowed_lateness_us=3_000_000)
    agg.bind_active_source("tickflow", 1)
    b1 = Bar(
        symbol=SYM_A,
        period="5m",
        bar_start_us=at_us(DAY, "09:30:00"),
        bar_end_us=at_us(DAY, "09:35:00"),
        open_e4=100_000,
        high_e4=101_000,
        low_e4=100_000,
        close_e4=101_000,
        volume=100,
        amount_e4=10_100_000,
        source="tickflow",
        src_gen=1,
        derivation="NATIVE",
    )
    b3 = Bar(
        symbol=SYM_A,
        period="5m",
        bar_start_us=at_us(DAY, "09:40:00"),
        bar_end_us=at_us(DAY, "09:45:00"),
        open_e4=102_000,
        high_e4=102_000,
        low_e4=101_000,
        close_e4=101_500,
        volume=120,
        amount_e4=12_180_000,
        source="tickflow",
        src_gen=1,
        derivation="NATIVE",
    )
    assert agg.on_bar(b1) == []
    evs = agg.on_bar(b3)
    assert [e.kind for e in evs] == ["GAP"]
    assert evs[0].gap_start_us == at_us(DAY, "09:35:00") and evs[0].gap_end_us == at_us(DAY, "09:40:00")
