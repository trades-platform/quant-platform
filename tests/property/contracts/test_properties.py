"""Hypothesis property-based tests for money, fee upper bounds, wire framing, and ctl coalescing."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

import msgspec
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from qp_contracts.ctl.messages import CtlEvent
from qp_contracts.ctl.server import CtlServerConn, CtlServerIdentity
from qp_contracts.enums import ExecLifecycleState, ExecState
from qp_contracts.ids import INT64_MAX, INT64_MIN
from qp_contracts.link.messages import ServerHeartbeat
from qp_contracts.money import E4, MoneyError, to_e4, trunc_div
from qp_contracts.rules import FeeComponent, FeeSchedule, fee_est_e4, fee_upper_bound_e4
from qp_contracts.wire.errors import WireError
from qp_contracts.wire.frame import FrameDecoder, decode_envelope, encode_frame
from qp_contracts.wire.prescan import check as prescan_check


@given(st.integers(min_value=INT64_MIN, max_value=INT64_MAX))
def test_to_e4_exact_roundtrip_all_int64(val_e4: int) -> None:
    dec = Decimal(val_e4) / Decimal(E4)
    assert to_e4(dec) == val_e4
    assert to_e4(format(dec, "f")) == val_e4


@given(
    st.integers(min_value=-(10**9), max_value=10**9),
    st.integers(min_value=1, max_value=9),
)
def test_to_e4_rejects_fifth_fractional_digit(whole: int, fifth: int) -> None:
    s = f"{whole}.0000{fifth}"
    with pytest.raises(MoneyError) as exc:
        to_e4(s)
    assert exc.value.kind == "PRECISION"


@given(
    st.integers(min_value=-(10**12), max_value=10**12),
    st.integers(min_value=1, max_value=10**9),
)
def test_trunc_div_sign_symmetry(n: int, d: int) -> None:
    assert trunc_div(-n, d) == -trunc_div(n, d)
    assert trunc_div(n, -d) == -trunc_div(n, d)


@settings(max_examples=200)
@given(
    side=st.sampled_from(["BUY", "SELL"]),
    px_e4=st.integers(min_value=100, max_value=5000 * E4),
    slices=st.lists(st.integers(min_value=1, max_value=50_000), min_size=1, max_size=10),
    extra_orders=st.integers(min_value=0, max_value=4),
    comps=st.lists(
        st.tuples(
            st.sampled_from(["COMMISSION", "STAMP_DUTY", "TRANSFER_FEE", "REG_FEE"]),
            st.sampled_from(["BUY", "SELL", "BOTH"]),
            st.integers(min_value=0, max_value=500_000),
            st.integers(min_value=0, max_value=20 * E4),
        ),
        min_size=1,
        max_size=4,
    ),
)
def test_fee_upper_bound_dominates_every_slice_partition(
    side: Literal["BUY", "SELL"],
    px_e4: int,
    slices: list[int],
    extra_orders: int,
    comps: list[
        tuple[
            Literal["COMMISSION", "STAMP_DUTY", "TRANSFER_FEE", "REG_FEE"],
            Literal["BUY", "SELL", "BOTH"],
            int,
            int,
        ]
    ],
) -> None:
    sched = FeeSchedule(
        schedule_id="prop",
        components=tuple(FeeComponent(name=n, side=s, rate_e8=r, min_e4=m) for n, s, r, m in comps),
    )
    total_qty = sum(slices)
    n_orders = len(slices) + extra_orders
    ub = fee_upper_bound_e4(sched, side, px_e4, total_qty, n_orders=n_orders)
    actual_sum = sum(fee_est_e4(sched, side, px_e4, q) for q in slices)
    assert ub >= actual_sum, f"upper bound {ub} < actual split sum {actual_sum}"


@given(
    seqs=st.lists(st.integers(min_value=1, max_value=10**9), min_size=1, max_size=8),
    chunk_sizes=st.lists(st.integers(min_value=1, max_value=32), min_size=1, max_size=20),
)
def test_frame_decoder_arbitrary_chunking_roundtrip(seqs: list[int], chunk_sizes: list[int]) -> None:
    wire = b"".join(
        encode_frame("hb", ServerHeartbeat(server_us=s, exec_state=ExecState.READY, active_generation=1), ts_us=s)
        for s in seqs
    )
    dec = FrameDecoder()
    bodies: list[bytes] = []
    pos = 0
    idx = 0
    while pos < len(wire):
        step = chunk_sizes[idx % len(chunk_sizes)]
        bodies.extend(dec.feed(wire[pos : pos + step]))
        pos += step
        idx += 1
    assert len(bodies) == len(seqs)
    assert [decode_envelope(b).ts_us for b in bodies] == seqs


@settings(max_examples=200)
@given(st.binary(min_size=0, max_size=256))
def test_prescan_fuzz_only_raises_wire_error(raw: bytes) -> None:
    try:
        prescan_check(raw)
    except WireError:
        pass


@given(
    batches=st.lists(
        st.lists(st.text(alphabet="abcdef0123456789", min_size=1, max_size=6), min_size=0, max_size=6),
        min_size=1,
        max_size=10,
    )
)
def test_ctl_event_coalescing_preserves_key_union_and_latest_ver(batches: list[list[str]]) -> None:
    ident = CtlServerIdentity(
        env="paper",
        execution_group="g1",
        db_id="0123456789abcdef0123456789abcdef",
        boot_seq=1,
        exec_boot_id="fedcba9876543210fedcba9876543210",
        lifecycle_state=ExecLifecycleState.RUNNING,
    )
    srv = CtlServerConn(ident)
    srv.state = "OPEN"
    expected_keys: set[str] = set()
    for ver, keys in enumerate(batches, start=1):
        expected_keys.update(keys)
        srv.queue_event(
            CtlEvent(
                sub_id=1,
                topic="ledger_changed",
                boot_seq=1,
                topic_ver=ver,
                ts_us=ver * 10,
                keys=tuple(keys),
            )
        )
    raw = srv.data_to_send(now_us=9999)
    bodies = FrameDecoder().feed(raw)
    assert len(bodies) == 1
    ev = decode_envelope(bodies[0])
    decoded = msgspec.msgpack.decode(ev.p, type=CtlEvent)
    assert decoded.topic_ver == len(batches)
    if not decoded.full_topic:
        assert set(decoded.keys) == expected_keys
