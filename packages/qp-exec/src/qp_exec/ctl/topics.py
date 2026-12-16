"""`watch` topic versions and subscriber fan-out (doc/02 §9.2).

Publishing never blocks the publisher: each sink only coalesces into its connection's per-topic slot
(`CtlServerConn.queue_event`); slow consumers are disconnected by the server, never back-pressured.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import get_args

from qp_contracts.ctl.actions import CtlTopic
from qp_contracts.ctl.messages import CtlEvent

ALL_TOPICS: tuple[CtlTopic, ...] = get_args(CtlTopic)
EventSink = Callable[[CtlEvent], None]


@dataclass(slots=True)
class _Subscription:
    sub_id: int
    owner: object
    topics: frozenset[CtlTopic]
    sink: EventSink


class TopicBus:
    """Monotonic per-topic versions plus subscriptions keyed by `sub_id` (scoped to one boot_seq)."""

    def __init__(self, boot_seq: int, clock: Callable[[], int]) -> None:
        self._boot_seq = boot_seq
        self._clock = clock
        self._vers: dict[CtlTopic, int] = dict.fromkeys(ALL_TOPICS, 0)
        self._subs: dict[int, _Subscription] = {}
        self._next_sub = 1

    def topic_vers(self, topics: Iterable[CtlTopic]) -> dict[CtlTopic, int]:
        return {t: self._vers[t] for t in topics}

    def version(self, topic: CtlTopic) -> int:
        return self._vers[topic]

    def subscribe(self, owner: object, topics: Iterable[CtlTopic], sink: EventSink) -> tuple[int, dict[CtlTopic, int]]:
        wanted = frozenset(topics)
        if not wanted:
            raise ValueError("watch requires at least one topic")
        sub_id = self._next_sub
        self._next_sub += 1
        self._subs[sub_id] = _Subscription(sub_id, owner, wanted, sink)
        return sub_id, self.topic_vers(sorted(wanted))

    def unsubscribe(self, owner: object, sub_id: int) -> bool:
        sub = self._subs.get(sub_id)
        if sub is None or sub.owner is not owner:
            return False
        del self._subs[sub_id]
        return True

    def drop_owner(self, owner: object) -> None:
        for sub_id in [s.sub_id for s in self._subs.values() if s.owner is owner]:
            del self._subs[sub_id]

    def subscriber_count(self) -> int:
        return len(self._subs)

    def publish(self, topic: CtlTopic, keys: Iterable[str] = (), *, full_topic: bool = False) -> int:
        self._vers[topic] += 1
        ver = self._vers[topic]
        key_tuple = tuple(dict.fromkeys(keys))
        now = self._clock()
        for sub in list(self._subs.values()):
            if topic in sub.topics:
                sub.sink(
                    CtlEvent(
                        sub_id=sub.sub_id,
                        topic=topic,
                        boot_seq=self._boot_seq,
                        topic_ver=ver,
                        ts_us=now,
                        keys=key_tuple,
                        full_topic=full_topic or not key_tuple,
                    )
                )
        return ver
