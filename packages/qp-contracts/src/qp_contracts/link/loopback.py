"""In-memory loopback shuttle for deterministic backtesting and G2/G3 tests (doc/02 §8.1)."""

from __future__ import annotations

from qp_contracts.link.connection import LinkConnection, LinkEvent


def shuttle(
    a: LinkConnection,
    b: LinkConnection,
    *,
    now_us: int,
    max_rounds: int = 64,
) -> tuple[list[LinkEvent], list[LinkEvent]]:
    """Pump all pending outbound bytes between two LinkConnections until quiescent."""
    ev_a: list[LinkEvent] = []
    ev_b: list[LinkEvent] = []
    for _ in range(max_rounds):
        to_b = a.data_to_send()
        to_a = b.data_to_send()
        if not to_b and not to_a:
            break
        if to_b:
            ev_b.extend(b.receive_data(to_b, now_us=now_us))
        if to_a:
            ev_a.extend(a.receive_data(to_a, now_us=now_us))
    return ev_a, ev_b
