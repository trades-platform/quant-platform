"""Read-only inspection of qp-data's caches for the DataFeed `inspect_*` requests (doc/05 §2.6).

Every function here is observational: it never reads through to the upstream source, never touches the history
LRU order (`HistoryStore.peek`, never `get`), never registers a series as recently read and never consults or
advances the FRONT_RATIO anchor guard. Pages are bounded and served from incrementally maintained indexes, so the
cost of one request follows the page size, not the size of the store.
"""

from __future__ import annotations

import bisect
import datetime
import heapq
import itertools
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

import msgspec

from qp_contracts.enums import AdjustMode
from qp_contracts.ids import RunId, SourceId, Symbol, TradingDay, is_valid
from qp_contracts.model.ctl_views import DataCacheBriefView, DataSourceHealthView
from qp_contracts.model.data_inspect import (
    BLOCKS_PAGE_MAX,
    DATA_MAINT_OP_ID_PATTERN,
    MAINT_RECENT_MAX,
    ROWS_DAYS_MAX,
    SERIES_PAGE_MAX,
    SUMMARY_SOURCES_MAX,
    CachedDayMeta,
    CachedRowsView,
    DataBlocksPage,
    DataInspectSummary,
    DataMaintBriefView,
    DataMaintResultView,
    DataScheduleView,
    DataSeriesPage,
    DataSeriesRow,
    DataSeriesTier,
    DataSourceDetailView,
    HistoryBlockRow,
    HistorySeriesRow,
    HistoryStoreStatsView,
    LiveSeriesRow,
    LiveStoreStatsView,
    LoaderStatsView,
    PrefixSeriesRow,
    StagingBlockRow,
    data_caps_view,
)
from qp_contracts.model.market import Bar
from qp_contracts.rules import is_bar_period, requires_anchor_day
from qp_data.client.protocol import ADJUST_MODES
from qp_data.service.router import SourceRouter
from qp_data.store.memory import FRONT_MODES, DayBlock, SeriesKey, build_bar_batch

INSPECT_REQUESTS: frozenset[str] = frozenset(
    {"inspect_summary_req", "inspect_series_req", "inspect_blocks_req", "inspect_rows_req", "maint_result_req"}
)
# Largest encoded inspection answer; anything bigger is refused (`E_CAPACITY`), never truncated.
INSPECT_MAX_FRAME_BYTES = 512 * 1024
SERIES_PAGE_DEFAULT = 100
BLOCKS_PAGE_DEFAULT = 400

_TIERS: frozenset[str] = frozenset({"HISTORY", "LIVE", "STAGING", "PREFIX"})
_SYMBOL_PREFIX = re.compile(r"^[0-9]{1,6}(?:\.(?:SH|SZ))?$")
_OP_ID = re.compile(DATA_MAINT_OP_ID_PATTERN)
_CURSOR_PARTS = {"HISTORY": 4, "LIVE": 2, "STAGING": 4, "PREFIX": 3}
_MAX = "\x7f"


class InspectError(Exception):
    """A refused inspection request with its wire error code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class InspectContext:
    """What the DataFeed server knows about its own instance."""

    router: SourceRouter
    feed_instance: str
    run_id: RunId
    current_seq: int
    t_cut_us: int
    isolated_conns: int
    # The server's clock reading for this answer: the summary's `as_of_us` and the envelope's `as_of_us`.
    now_us: int
    maint: MaintStatus | None = None


class MaintStatus(Protocol):
    """What inspection reads from the maintenance service (read-only)."""

    @property
    def ops(self) -> tuple[str, ...]: ...

    @property
    def active_op_id(self) -> str | None: ...

    def result(self, op_id: str) -> DataMaintResultView | None: ...

    def recent(self, limit: int = 16) -> tuple[DataMaintBriefView, ...]: ...


# ---------------------------------------------------------------------------------------------- request parsing


def _bad(detail: str) -> InspectError:
    return InspectError("E_BAD_REQUEST", detail)


def _opt(p: dict[str, Any], key: str, check: Callable[[str], bool]) -> str | None:
    value = p.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not check(value):
        raise _bad(f"invalid {key}: {value!r}")
    return value


def _req(p: dict[str, Any], key: str, check: Callable[[str], bool]) -> str:
    value = _opt(p, key, check)
    if value is None:
        raise _bad(f"{key} is required")
    return value


def _is_source(v: str) -> bool:
    return is_valid("source_id", v)


def _is_symbol(v: str) -> bool:
    return is_valid("symbol", v)


def _is_short(v: str) -> bool:
    return is_valid("short_str", v)


def _adjust(p: dict[str, Any], *, default: str | None) -> str | None:
    value = _opt(p, "adjust_mode", lambda v: v in ADJUST_MODES)
    return default if value is None else value


def _day(p: dict[str, Any], key: str) -> datetime.date:
    raw = _req(p, key, lambda v: is_valid("trading_day", v))
    try:
        return datetime.date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        raise _bad(f"{key} {raw!r} is not a calendar day") from None


def _limit(p: dict[str, Any], default: int, ceiling: int) -> int:
    value = p.get("limit", default)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= ceiling:
        raise _bad(f"limit must be an integer in [1, {ceiling}]")
    return value


def _cursor(p: dict[str, Any], parts: int) -> tuple[str, ...] | None:
    raw = _opt(p, "after", _is_short)
    if raw is None:
        return None
    fields = tuple(raw.split("|"))
    if len(fields) != parts or not all(fields):
        raise _bad(f"malformed cursor {raw!r}")
    return fields


def _fmt(day: datetime.date) -> TradingDay:
    return day.strftime("%Y%m%d")


# ---------------------------------------------------------------------------------------------- dispatch


def handle(ctx: InspectContext, msg_type: str, p: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Answer one inspection request: `(payload key, builtins DTO)`; raises `InspectError` when refused."""
    feed_instance = p.get("feed_instance")
    if not isinstance(feed_instance, str):
        raise _bad("feed_instance is required")
    if feed_instance != ctx.feed_instance:
        raise InspectError("E_INSTANCE_MISMATCH", f"requested {feed_instance!r} != active {ctx.feed_instance!r}")
    result: tuple[str, msgspec.Struct]
    if msg_type == "inspect_summary_req":
        result = ("summary", summary(ctx))
    elif msg_type == "inspect_series_req":
        result = ("page", series_page(ctx.router, p))
    elif msg_type == "inspect_blocks_req":
        result = ("page", blocks_page(ctx.router, p))
    elif msg_type == "inspect_rows_req":
        result = ("rows", cached_rows(ctx.router, p))
    elif msg_type == "maint_result_req":
        op_id = _req(p, "op_id", lambda v: _OP_ID.fullmatch(v) is not None)
        found = None if ctx.maint is None else ctx.maint.result(op_id)
        if found is None:
            raise InspectError("E_NOT_FOUND", f"no maintenance result for {op_id}")
        result = ("result", found)
    else:
        raise InspectError("E_UNKNOWN_MSG", f"unknown {msg_type!r}")
    key, dto = result
    # Plain JSON builtins (lists, not tuples): exactly what the strict DataFeed codec accepts.
    return key, msgspec.json.decode(msgspec.json.encode(dto))


# ---------------------------------------------------------------------------------------------- summary


def summary(ctx: InspectContext) -> DataInspectSummary:
    router = ctx.router
    hs = router.history_service
    store = hs.store
    cfg = hs.config
    agg = router.aggregator
    bound = router.active_signal_source_id
    sources: list[DataSourceDetailView] = []
    for reg in router.registrations()[:SUMMARY_SOURCES_MAX]:
        st = agg.peek_stats(reg.source_id)
        sources.append(
            DataSourceDetailView(
                source_id=reg.source_id,
                role=reg.role,
                is_external=reg.is_external,
                bound_signal=reg.source_id == bound,
                fallback=reg.source_id == router.fallback_source_id,
                supports_watermark=reg.supports_watermark,
                health=DataSourceHealthView(
                    source_id=reg.source_id,
                    role=reg.role,
                    status=reg.status,
                    src_gen=reg.src_gen,
                    last_recv_us=reg.last_recv_us,
                    lag_ms=reg.lag_ms,
                    reconnects=reg.reconnects,
                    subscribed_symbols=reg.subscribed_symbols,
                    last_error=reg.last_error,
                ),
                sealed_watermark=st.sealed_watermark,
                sealed_deadline=st.sealed_deadline,
                late_count=st.late_count,
                caps=data_caps_view(reg.source.caps()),
            )
        )
    verified, provisional = hs.guard_counts()
    live_series, live_rows, live_gaps = router.cache.totals()
    post_done, pre_done = hs.schedule_days
    return DataInspectSummary(
        feed_instance=ctx.feed_instance,
        run_id=ctx.run_id,
        as_of_us=ctx.now_us,
        day=router.day,
        day_rolls=router.day_rolls,
        epoch_seq=router.epoch_seq,
        current_seq=ctx.current_seq,
        t_cut_us=ctx.t_cut_us,
        allowed_lateness_us=agg.allowed_lateness_us,
        bound_signal_source=bound,
        sources=tuple(sources),
        history=HistoryStoreStatsView(
            rows=store.rows,
            max_rows=store.max_rows,
            digests=store.digest_count,
            max_digests=store.max_digests,
            series=store.series_count,
            evicted_only_series=store.series_count - store.cached_series_count,
            blocks=store.block_count,
            max_read_rows=cfg.max_read_rows,
            staging_blocks=len(hs.staged()),
            prefix_series=len(hs.prefix_entries()),
            guard_verified=verified,
            guard_provisional=provisional,
            guard_failures=hs.guard_failures,
            promoted=hs.promoted,
            stage_rejected=hs.stage_rejected,
        ),
        live=LiveStoreStatsView(
            series=live_series, rows=live_rows, gaps=live_gaps, max_bars_per_series=router.cache.max_bars_per_series
        ),
        loader=LoaderStatsView(
            concurrency=hs.loader.limits.concurrency,
            inflight=hs.loader.inflight,
            upstream_calls=hs.loader.upstream_calls,
        ),
        schedule=DataScheduleView(
            history_warm_days=cfg.history_warm_days,
            post_close_delay_us=cfg.post_close_delay_us,
            pre_open_ready_hms=cfg.pre_open_ready_hms,
            front_warm_series=len(cfg.front_warm_series),
            post_close_done_day=post_done,
            pre_open_done_day=pre_done,
        ),
        subscribed_symbols=router.subscribed_symbol_count,
        observed_symbols=agg.observed_symbols,
        dropped_off_day=router.dropped_off_day,
        isolated_conns=ctx.isolated_conns,
        maint_ops=() if ctx.maint is None else ctx.maint.ops,
        maint_active=None if ctx.maint is None else ctx.maint.active_op_id,
        maint_recent=() if ctx.maint is None else ctx.maint.recent(MAINT_RECENT_MAX),
    )


def cache_brief(router: SourceRouter) -> DataCacheBriefView:
    """The fixed cache counters reported on every 1 Hz health frame."""
    store = router.history_service.store
    live_series, _rows, _gaps = router.cache.totals()
    return DataCacheBriefView(
        history_rows=store.rows,
        history_max_rows=store.max_rows,
        digests=store.digest_count,
        max_digests=store.max_digests,
        live_series=live_series,
        staging_blocks=len(router.history_service.staged()),
        loader_inflight=router.history_service.loader.inflight,
    )


# ---------------------------------------------------------------------------------------------- series pages


@dataclass(frozen=True, slots=True)
class _Filter:
    source_id: SourceId | None
    symbol: Symbol | None
    prefix: str | None
    period: str | None
    adjust_mode: str | None

    def symbol_ok(self, symbol: str) -> bool:
        if self.symbol is not None:
            return symbol == self.symbol
        return self.prefix is None or symbol.startswith(self.prefix)


def _filter(p: dict[str, Any]) -> _Filter:
    symbol = _opt(p, "symbol", _is_symbol)
    prefix = _opt(p, "symbol_prefix", lambda v: _SYMBOL_PREFIX.fullmatch(v) is not None)
    if symbol is not None and prefix is not None:
        raise _bad("symbol and symbol_prefix are mutually exclusive")
    return _Filter(
        _opt(p, "source_id", _is_source), symbol, prefix, _opt(p, "period", _is_short), _adjust(p, default=None)
    )


def series_page(router: SourceRouter, p: dict[str, Any]) -> DataSeriesPage:
    tier = p.get("tier")
    if tier not in _TIERS:
        raise _bad(f"invalid tier {tier!r}")
    tier_ = cast(DataSeriesTier, tier)
    flt = _filter(p)
    limit = _limit(p, SERIES_PAGE_DEFAULT, SERIES_PAGE_MAX)
    after = _cursor(p, _CURSOR_PARTS[tier_])
    if tier_ == "HISTORY":
        return _history_page(router, flt, after, limit)
    if tier_ == "LIVE":
        return _live_page(router, flt, after, limit)
    if tier_ == "STAGING":
        return _staging_page(router, flt, after, limit)
    return _prefix_page(router, flt, after, limit)


def _history_page(router: SourceRouter, flt: _Filter, after: tuple[str, ...] | None, limit: int) -> DataSeriesPage:
    """Merge the sorted `(source, period, adjust_mode)` groups that pass the filter: the cost follows the number of
    groups and the page size, never the number of series."""
    store = router.history_service.store
    cursors: list[Iterator[SeriesKey]] = []
    total = 0
    for (src, period, adjust), group in store.series_by_triple().items():
        if flt.source_id is not None and src != flt.source_id:
            continue
        if (flt.period is not None and period != flt.period) or (
            flt.adjust_mode is not None and adjust != flt.adjust_mode
        ):
            continue
        bounds: tuple[tuple[str, ...], tuple[str, ...]]
        if flt.symbol is not None:
            bounds = (src, flt.symbol), (src, flt.symbol + "\x00")
        elif flt.prefix is not None:
            bounds = (src, flt.prefix), (src, flt.prefix + _MAX)
        else:
            bounds = (src,), (src + "\x00",)
        lo, hi = bisect.bisect_left(group, bounds[0]), bisect.bisect_left(group, bounds[1])
        total += hi - lo
        start = lo if after is None else max(lo, bisect.bisect_right(group, after))
        cursors.append(_slice(group, start, hi))
    window = list(itertools.islice(heapq.merge(*cursors), limit + 1))
    picked, more = window[:limit], len(window) > limit

    hs = router.history_service
    ranks = store.lru_ranks(picked)
    rows: list[DataSeriesRow] = []
    for key in picked:
        st = store.series_stats(key)
        assert st is not None  # noqa: S101 - indexed keys always have stats
        front = key[3] in FRONT_MODES
        guard = hs.guard_state(key[0], key[1]) if front else None
        rows.append(
            HistorySeriesRow(
                source_id=key[0],
                symbol=key[1],
                period=cast(Any, key[2]),
                adjust_mode=cast(AdjustMode, key[3]),
                cached_days=st.cached_days,
                evicted_days=st.evicted_days,
                rows=st.rows,
                gaps=st.gaps,
                first_day=st.first_day,
                last_day=st.last_day,
                anchor_day=router.day if front else None,
                lru_rank=ranks.get(key),
                guard=cast(Literal["VERIFIED", "PROVISIONAL"] | None, guard),
            )
        )
    nxt = "|".join(picked[-1]) if more and picked else None
    return DataSeriesPage(tier="HISTORY", items=tuple(rows), next_cursor=nxt, total_matched=total)


def _slice(seq: Sequence[SeriesKey], start: int, stop: int) -> Iterator[SeriesKey]:
    for i in range(start, stop):
        yield seq[i]


def _paged(keys: Sequence[tuple[str, ...]], after: tuple[str, ...] | None, limit: int) -> tuple[list[Any], bool]:
    start = 0 if after is None else bisect.bisect_right(keys, after)
    window = list(keys[start : start + limit + 1])
    return window[:limit], len(window) > limit


def _live_page(router: SourceRouter, flt: _Filter, after: tuple[str, ...] | None, limit: int) -> DataSeriesPage:
    """Live(D) is not partitioned by source: `source_id` and `adjust_mode` filters do not apply."""
    cache = router.cache
    keys = [
        (sym, per) for sym, per in cache.inventory() if flt.symbol_ok(sym) and (flt.period is None or per == flt.period)
    ]
    picked, more = _paged(keys, after, limit)
    agg = router.aggregator
    rows: list[DataSeriesRow] = []
    for sym, per in picked:
        entries = cache.series_entries(sym, per)
        bars = [b for _, b in entries]
        seqs = [s for s, _ in entries]
        rows.append(
            LiveSeriesRow(
                symbol=sym,
                period=per,
                rows=len(bars),
                gaps=cache.gap_count(sym, per),
                first_start_us=min((b.bar_start_us for b in bars), default=None),
                last_end_us=max((b.bar_end_us for b in bars), default=None),
                min_publish_seq=min(seqs, default=None),
                max_publish_seq=max(seqs, default=None),
                incomplete=sum(1 for b in bars if not b.complete),
                source_changed=sum(1 for b in bars if b.source_changed),
                sources=tuple(sorted({b.source for b in bars})),
                takeover_us=agg.observed_takeover_us(sym),
            )
        )
    nxt = "|".join(picked[-1]) if more and picked else None
    return DataSeriesPage(tier="LIVE", items=tuple(rows), next_cursor=nxt, total_matched=len(keys))


def _staging_page(router: SourceRouter, flt: _Filter, after: tuple[str, ...] | None, limit: int) -> DataSeriesPage:
    """Staging holds NONE blocks only; the cursor is `source|symbol|period|day`."""
    staged = router.history_service.staged()
    keyed = sorted(
        ((k[0], k[1], k[2], k[4]), b)
        for k, b in staged.items()
        if (flt.source_id is None or k[0] == flt.source_id)
        and flt.symbol_ok(k[1])
        and (flt.period is None or k[2] == flt.period)
        and (flt.adjust_mode is None or k[3] == flt.adjust_mode)
    )
    keys = [k for k, _ in keyed]
    blocks = dict(keyed)
    picked, more = _paged(keys, after, limit)
    rows: list[DataSeriesRow] = []
    for key in picked:
        block = blocks[key]
        rows.append(
            StagingBlockRow(
                source_id=block.source_id,
                symbol=block.symbol,
                period=cast(Any, block.period),
                adjust_mode=cast(AdjustMode, block.adjust_mode),
                day=block.day,
                rows=len(block.rows),
                gaps=len(block.gaps),
                digest_hex=block.digest().hex(),
            )
        )
    nxt = "|".join(picked[-1]) if more and picked else None
    return DataSeriesPage(tier="STAGING", items=tuple(rows), next_cursor=nxt, total_matched=len(keys))


def _prefix_page(router: SourceRouter, flt: _Filter, after: tuple[str, ...] | None, limit: int) -> DataSeriesPage:
    """Day prefixes are unadjusted (shared by NONE and FRONT_RATIO reads): an `adjust_mode` filter other than NONE
    matches nothing, like the NONE-only staging tier."""
    if flt.adjust_mode not in (None, "NONE"):
        return DataSeriesPage(tier="PREFIX")
    entries = router.history_service.prefix_entries()
    keys = sorted(
        k
        for k in entries
        if (flt.source_id is None or k[0] == flt.source_id)
        and flt.symbol_ok(k[1])
        and (flt.period is None or k[2] == flt.period)
    )
    picked, more = _paged(keys, after, limit)
    rows: list[DataSeriesRow] = []
    for key in picked:
        block, cut = entries[key]
        rows.append(
            PrefixSeriesRow(
                source_id=key[0],
                symbol=key[1],
                period=cast(Any, key[2]),
                day=block.day,
                cut_us=cut,
                rows=len(block.rows),
                gaps=len(block.gaps),
            )
        )
    nxt = "|".join(picked[-1]) if more and picked else None
    return DataSeriesPage(tier="PREFIX", items=tuple(rows), next_cursor=nxt, total_matched=len(keys))


# ---------------------------------------------------------------------------------------------- blocks


def _series_key(p: dict[str, Any]) -> SeriesKey:
    adjust = _adjust(p, default=None) or "NONE"
    return (_req(p, "source_id", _is_source), _req(p, "symbol", _is_symbol), _req(p, "period", _is_short), adjust)


def blocks_page(router: SourceRouter, p: dict[str, Any]) -> DataBlocksPage:
    series = _series_key(p)
    limit = _limit(p, BLOCKS_PAGE_DEFAULT, BLOCKS_PAGE_MAX)
    after = _opt(p, "after", lambda v: is_valid("trading_day", v))
    store = router.history_service.store
    if store.series_stats(series) is None:
        raise InspectError("E_NOT_FOUND", f"history series {'|'.join(series)} is not known")
    cached, evicted = store.series_days(series)
    days = sorted(cached | evicted)
    start = 0 if after is None else bisect.bisect_right(days, after)
    window = days[start : start + limit + 1]
    anchor = router.day if series[3] in FRONT_MODES else None
    items: list[HistoryBlockRow] = []
    for day in window[:limit]:
        key = (*series, day)
        digest = store.digest_of(key)
        assert digest is not None  # noqa: S101 - every known day has a digest
        block = store.peek(key)
        if block is not None:
            items.append(
                HistoryBlockRow(
                    day=day,
                    state="CACHED",
                    rows=len(block.rows),
                    gaps=len(block.gaps),
                    digest_hex=digest.hex(),
                    anchor_day=block.anchor_day,
                )
            )
        else:
            items.append(HistoryBlockRow(day=day, state="EVICTED", digest_hex=digest.hex(), anchor_day=anchor))
    nxt = window[limit - 1] if len(window) > limit else None
    return DataBlocksPage(items=tuple(items), next_cursor=nxt)


# ---------------------------------------------------------------------------------------------- rows


def cached_rows(router: SourceRouter, p: dict[str, Any]) -> CachedRowsView:
    tier = p.get("tier")
    if tier not in _TIERS:
        raise _bad(f"invalid tier {tier!r}")
    if tier == "LIVE":
        symbol, period = _req(p, "symbol", _is_symbol), _req(p, "period", _is_short)
        bars, seqs, gaps = router.cache.peek_rows(symbol, period)
        batch = build_bar_batch(symbol, period, bars, gaps=tuple(gaps))
        return CachedRowsView(tier="LIVE", symbol=symbol, period=period, batch=batch, publish_seqs=tuple(seqs))
    if tier == "PREFIX":
        source_id = _req(p, "source_id", _is_source)
        symbol, period = _req(p, "symbol", _is_symbol), _req(p, "period", _is_short)
        entry = router.history_service.prefix_entries().get((source_id, symbol, period))
        if entry is None:
            raise InspectError("E_NOT_FOUND", f"no day prefix cached for {source_id}|{symbol}|{period}")
        block, cut = entry
        batch = build_bar_batch(symbol, period, block.rows, gaps=block.gaps)
        return CachedRowsView(tier="PREFIX", source_id=source_id, symbol=symbol, period=period, cut_us=cut, batch=batch)
    return _ranged_rows(router, cast(Literal["HISTORY", "STAGING"], tier), p)


def _ranged_rows(router: SourceRouter, tier: Literal["HISTORY", "STAGING"], p: dict[str, Any]) -> CachedRowsView:
    series = _series_key(p)
    source_id, symbol, period, adjust = series
    if not is_bar_period(period):
        raise _bad(f"{period!r} is not one of the seven bar periods")
    start, end = _day(p, "start_day"), _day(p, "end_day")
    if start > end:
        raise _bad("start_day is after end_day")
    if period != "1d" and start != end:
        raise _bad(f"{period} rows cover exactly one day: start_day must equal end_day")
    if (end - start).days + 1 > ROWS_DAYS_MAX:
        raise _bad(f"1d rows cover at most {ROWS_DAYS_MAX} calendar days")
    lo, hi = _fmt(start), _fmt(end)
    hs = router.history_service
    store = hs.store
    known: set[TradingDay] = set()
    if tier == "HISTORY":
        cached, evicted = store.series_days(series)
        known = {d for d in cached | evicted if lo <= d <= hi}
    else:
        known = {k[4] for k in hs.staged() if k[:4] == series and lo <= k[4] <= hi}
    days = sorted({d for d in router.calendar.days if lo <= d <= hi} | known)
    metas: list[CachedDayMeta] = []
    rows: list[Bar] = []
    gaps: list[tuple[int, int]] = []
    anchor: TradingDay | None = None
    for day in days:
        key = (*series, day)
        block: DayBlock | None = store.peek(key) if tier == "HISTORY" else hs.staged_block(key)
        if block is not None:
            rows.extend(block.rows)
            gaps.extend(block.gaps)
            anchor = anchor or block.anchor_day
            metas.append(
                CachedDayMeta(
                    day=day,
                    state="CACHED" if tier == "HISTORY" else "STAGED",
                    digest_hex=block.digest().hex(),
                    anchor_day=block.anchor_day,
                    rows=len(block.rows),
                    gaps=len(block.gaps),
                )
            )
            continue
        digest = store.digest_of(key) if tier == "HISTORY" else None
        if digest is not None:
            metas.append(CachedDayMeta(day=day, state="EVICTED", digest_hex=digest.hex()))
        else:
            metas.append(CachedDayMeta(day=day, state="ABSENT"))
    mode = cast(AdjustMode, adjust)
    if requires_anchor_day(mode):
        anchor = anchor or router.day
        if anchor is None:
            raise InspectError("E_CALENDAR", "the trading calendar does not cover today: no read anchor day")
    else:
        anchor = None
    rows.sort(key=lambda b: b.bar_start_us)
    batch = build_bar_batch(symbol, period, rows, gaps=tuple(sorted(gaps)), adjust_mode=mode, anchor_day=anchor)
    return CachedRowsView(
        tier=tier,
        source_id=source_id,
        symbol=symbol,
        period=period,
        adjust_mode=mode,
        start_day=lo,
        end_day=hi,
        days=tuple(metas),
        batch=batch,
    )
