"""qp-data inspection DTOs, the 8-byte block digest id type and the data_maint write action."""

from __future__ import annotations

import hashlib
from typing import Any

import msgspec
import pytest

from qp_contracts.ctl.actions import (
    ACTIONS,
    RECEIPT_FIELD_BY_ACTION,
    AcceptedOpResult,
    DataMaintParams,
    expected_scope_key,
)
from qp_contracts.ctl.messages import CTL_CAPABILITIES
from qp_contracts.ids import is_valid
from qp_contracts.model.caps import DataCaps
from qp_contracts.model.ctl_views import DataCacheBriefView, ObsStatus, RuntimeDataView
from qp_contracts.model.data_inspect import (
    DATA_MAINT_OP_ID_PATTERN,
    CachedDayMeta,
    CachedRowsView,
    DataMaintCounts,
    DataMaintDayView,
    DataMaintResultView,
    DataSeriesPage,
    HistoryBlockRow,
    HistorySeriesRow,
    LiveSeriesRow,
    StagingBlockRow,
    data_caps_view,
    maint_range_error,
)
from qp_contracts.model.market import BarBatch

OP_ID = "dm-" + "ab" * 12


def _digest(payload: bytes) -> str:
    # The history store keeps the first 8 bytes of a SHA-256 as a block digest.
    return hashlib.sha256(payload).digest()[:8].hex()


def _strict(obj: msgspec.Struct) -> Any:
    """JSON wire roundtrip followed by a strict convert, as qp-web does with every DataFeed answer."""
    raw = msgspec.json.decode(msgspec.json.encode(obj))
    return msgspec.convert(raw, type(obj), strict=True)


def _params(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "run_id": "3:2",
        "feed_instance": "qpd-4242-0a1b2c3d",
        "op": "VERIFY",
        "source_id": "tickflow",
        "symbol": "600519.SH",
        "period": "1m",
        "adjust_mode": "NONE",
        "start_day": "20260401",
        "end_day": "20260410",
        "reason": "verify",
    }
    base.update(over)
    return base


def _batch(rows: int, *, adjust_mode: str = "NONE", anchor_day: str | None = None) -> BarBatch:
    cols = {c: tuple(range(1, rows + 1)) for c in ("bar_start_us", "bar_end_us", "close_e4")}
    return BarBatch(
        symbol="600519.SH",
        period="1m",
        columns=cols,
        sources=("tickflow",) * rows,
        derivations=("NATIVE",) * rows,
        segments=(),
        adjust_mode=adjust_mode,  # type: ignore[arg-type]
        anchor_day=anchor_day,
    )


# ---------------------------------------------------------------- Hex8 block digests


def test_hex8_is_exactly_an_8_byte_lowercase_hex_digest() -> None:
    real = _digest(b"600519.SH|1m|20260401")
    assert len(real) == 16 and is_valid("hex8", real)
    assert not is_valid("hex8", real.upper())
    assert not is_valid("hex8", real[:-1])
    assert not is_valid("hex8", real * 2)  # a Hex16 (16-byte) id is not a block digest
    assert not is_valid("hex8", real + "\n")


def test_block_digest_views_roundtrip_strictly_with_real_digests() -> None:
    cached, upstream = _digest(b"cached"), _digest(b"upstream")
    block = HistoryBlockRow(day="20260401", state="CACHED", rows=240, gaps=0, digest_hex=cached)
    evicted = HistoryBlockRow(day="20260402", state="EVICTED", digest_hex=upstream)
    day = DataMaintDayView(day="20260401", outcome="CONFLICT", cached_digest=cached, upstream_digest=upstream, rows=240)
    staged = StagingBlockRow(
        source_id="tickflow",
        symbol="600519.SH",
        period="1m",
        adjust_mode="NONE",
        day="20260401",
        rows=1,
        gaps=0,
        digest_hex=cached,
    )
    meta = CachedDayMeta(day="20260401", state="CACHED", digest_hex=cached, rows=240, gaps=0)
    for obj in (block, evicted, day, staged, meta):
        assert _strict(obj) == obj
    assert "rows" not in msgspec.to_builtins(evicted)


@pytest.mark.parametrize("bad", ["0123456789abcdef" * 2, "0123456789ABCDEF", "0123456789abcde"])
def test_block_digest_fields_reject_anything_but_hex8(bad: str) -> None:
    for tp, raw in (
        (HistoryBlockRow, {"day": "20260401", "state": "CACHED", "digest_hex": bad}),
        (DataMaintDayView, {"day": "20260401", "outcome": "MATCH", "cached_digest": bad}),
    ):
        with pytest.raises(msgspec.ValidationError):
            msgspec.convert(raw, tp, strict=True)


# ---------------------------------------------------------------- inspection views


def test_series_page_is_a_tier_tagged_union_and_keeps_one_tier() -> None:
    row = HistorySeriesRow(
        source_id="tickflow",
        symbol="600519.SH",
        period="1d",
        adjust_mode="FRONT_RATIO",
        cached_days=0,
        evicted_days=3,
        rows=0,
        gaps=0,
    )
    page = DataSeriesPage(
        tier="HISTORY", items=(row,), next_cursor="tickflow|600519.SH|1d|FRONT_RATIO", total_matched=1
    )
    wire = msgspec.to_builtins(page)
    assert wire["items"][0]["tier"] == "HISTORY"
    assert _strict(page) == page
    live = LiveSeriesRow(symbol="600519.SH", period="1m", rows=1, gaps=0)
    with pytest.raises(ValueError, match="HISTORY"):
        DataSeriesPage(tier="HISTORY", items=(live,))
    with pytest.raises(ValueError, match="LRU rank"):
        HistorySeriesRow(
            source_id="tickflow",
            symbol="600519.SH",
            period="1d",
            adjust_mode="NONE",
            cached_days=0,
            evicted_days=1,
            rows=0,
            gaps=0,
            lru_rank=0,
        )


def test_cached_rows_view_shape_per_tier() -> None:
    live = CachedRowsView(tier="LIVE", symbol="600519.SH", period="1m", batch=_batch(2), publish_seqs=(4, 4))
    assert _strict(live) == live
    with pytest.raises(ValueError, match="one publish_seq per batch row"):
        CachedRowsView(tier="LIVE", symbol="600519.SH", period="1m", batch=_batch(2), publish_seqs=(4,))
    with pytest.raises(ValueError, match="LIVE rows only"):
        CachedRowsView(
            tier="HISTORY",
            symbol="600519.SH",
            period="1m",
            start_day="20260401",
            end_day="20260401",
            batch=_batch(0),
            publish_seqs=(),
        )
    with pytest.raises(ValueError, match="need start_day"):
        CachedRowsView(tier="HISTORY", symbol="600519.SH", period="1m", batch=_batch(0))
    with pytest.raises(ValueError, match="echo"):
        CachedRowsView(
            tier="HISTORY",
            symbol="600519.SH",
            period="1m",
            adjust_mode="FRONT_RATIO",
            start_day="20260401",
            end_day="20260401",
            batch=_batch(0),
        )
    hist = CachedRowsView(
        tier="HISTORY",
        source_id="tickflow",
        symbol="600519.SH",
        period="1m",
        adjust_mode="FRONT_RATIO",
        start_day="20260401",
        end_day="20260401",
        days=(CachedDayMeta(day="20260401", state="EVICTED", digest_hex=_digest(b"d")),),
        batch=_batch(0, adjust_mode="FRONT_RATIO", anchor_day="20260410"),
    )
    assert _strict(hist) == hist
    with pytest.raises(ValueError, match="cut_us"):
        CachedRowsView(tier="PREFIX", source_id="tickflow", symbol="600519.SH", period="1m", batch=_batch(0))


def test_maint_result_tallies_outcomes_and_restricts_them_per_op() -> None:
    days = (
        DataMaintDayView(day="20260401", outcome="MATCH", cached_digest=_digest(b"a"), upstream_digest=_digest(b"a")),
        DataMaintDayView(day="20260402", outcome="UNAVAILABLE", code="E_HISTORY_UNAVAILABLE"),
    )
    base: dict[str, Any] = {
        "op_id": OP_ID,
        "op": "VERIFY",
        "state": "SUCCEEDED",
        "source_id": "tickflow",
        "symbol": "600519.SH",
        "period": "1m",
        "adjust_mode": "NONE",
        "start_day": "20260401",
        "end_day": "20260402",
        "days": days,
        "counts": DataMaintCounts(match=1, unavailable=1),
        "summary": "VERIFY d=2 m=1 c=0 u=0 x=1",
        "started_us": 1,
        "finished_us": 2,
    }
    res = DataMaintResultView(**base)
    assert _strict(res) == res
    with pytest.raises(ValueError, match="tally"):
        DataMaintResultView(**{**base, "counts": DataMaintCounts(match=2)})
    with pytest.raises(ValueError, match="VERIFY produces"):
        loaded = (DataMaintDayView(day="20260401", outcome="LOADED"),)
        DataMaintResultView(**{**base, "days": loaded, "counts": DataMaintCounts(loaded=1)})
    with pytest.raises(ValueError, match="anchor_day"):
        DataMaintResultView(**{**base, "adjust_mode": "FRONT_RATIO"})
    with pytest.raises(ValueError, match="finished_us"):
        DataMaintResultView(**{**base, "state": "RUNNING"})
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({**msgspec.to_builtins(res), "op_id": "dm-" + "ab" * 8}, DataMaintResultView, strict=True)
    assert DATA_MAINT_OP_ID_PATTERN == r"^dm-[0-9a-f]{24}$"


def test_data_caps_view_is_the_sorted_wire_form_of_data_caps() -> None:
    caps = DataCaps(
        source_id="tickflow",
        roles=frozenset({"SIGNAL"}),
        heavy_gate=False,
        max_symbols_per_call=500,
        native_bar_periods=frozenset({"5m", "1m", "1d"}),
        rollup_pairs=frozenset({("120m", "60m")}),
        supported_adjust_modes=frozenset({"NONE", "FRONT_RATIO"}),
    )
    view = data_caps_view(caps)
    assert view.native_bar_periods == ("1d", "1m", "5m")
    assert view.supported_adjust_modes == ("FRONT_RATIO", "NONE")
    assert _strict(view) == view


def test_runtime_data_view_new_fields_stay_off_the_wire_until_set() -> None:
    bare = RuntimeDataView(obs=ObsStatus(state="OK"), proc_state="LIVE")
    assert not {"feed_instance", "cache", "maint_ops"} & set(msgspec.to_builtins(bare))
    full = RuntimeDataView(
        obs=ObsStatus(state="OK"),
        proc_state="LIVE",
        feed_instance="qpd-1-abcd",
        cache=DataCacheBriefView(
            history_rows=1,
            history_max_rows=4_000_000,
            digests=0,
            max_digests=1_000_000,
            live_series=7,
            staging_blocks=0,
            loader_inflight=0,
        ),
        maint_ops=("PREFETCH", "VERIFY"),
    )
    assert _strict(full) == full


# ---------------------------------------------------------------- data_maint action


def test_data_maint_is_a_global_cas_long_operation_with_an_accepted_receipt() -> None:
    spec = ACTIONS["data_maint"]
    assert (spec.kind, spec.idempotency, spec.long_op) == ("write", "cas", True)
    assert spec.params_type is DataMaintParams and spec.result_type is AcceptedOpResult
    assert spec.scope_kinds == frozenset({"GLOBAL"}) and spec.scope_source == "FIXED_GLOBAL"
    assert spec.web_allowed is False  # opened to qp-web together with its write route
    assert expected_scope_key("data_maint", msgspec.convert(_params(), DataMaintParams)) == "GLOBAL"
    assert RECEIPT_FIELD_BY_ACTION["data_maint"] == "accepted"
    assert "data_maint" in CTL_CAPABILITIES


def test_data_maint_params_accept_only_verify_and_prefetch() -> None:
    for op in ("VERIFY", "PREFETCH"):
        assert msgspec.convert(_params(op=op), DataMaintParams, strict=True).op == op
    for bad in ({"op": "EVICT"}, {"adjust_mode": "FRONT"}, {"period": "tick"}, {"source_id": "Tick Flow"}):
        with pytest.raises(msgspec.ValidationError):
            msgspec.convert(_params(**bad), DataMaintParams, strict=True)
    with pytest.raises(msgspec.ValidationError):
        msgspec.convert({**_params(), "force": True}, DataMaintParams, strict=True)


@pytest.mark.parametrize(
    ("period", "start", "end", "ok"),
    [
        ("1m", "20260401", "20260501", True),  # 31 calendar days inclusive
        ("1m", "20260401", "20260502", False),
        ("120m", "20260401", "20260502", False),
        ("1d", "20250101", "20260101", True),  # 366 calendar days inclusive
        ("1d", "20250101", "20260102", False),
        ("1m", "20260402", "20260401", False),
        ("1m", "20260230", "20260301", False),  # not a calendar day
        ("1d", "20261301", "20261301", False),
    ],
)
def test_data_maint_day_range_rules(period: str, start: str, end: str, ok: bool) -> None:
    raw = _params(period=period, start_day=start, end_day=end)
    assert (maint_range_error(period, start, end) is None) is ok
    if ok:
        msgspec.convert(raw, DataMaintParams, strict=True)
    else:
        with pytest.raises(msgspec.ValidationError):
            msgspec.convert(raw, DataMaintParams, strict=True)
