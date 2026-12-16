"""Server-sent events fan-out: at most `max_clients` streams, each with a bounded coalescing queue.

Coalescing keeps one pending `upd` per key, one `fresh`, one `link` and one `job` per job id; `stale` events merge
their key sets. A client whose queue exceeds `queue_max` distinct entries is disconnected (it reconnects and
re-fetches everything) so a slow browser never back-pressures qp-web or qp-exec.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any


def sse_frame(event: str, data: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'), ensure_ascii=False)}\n\n".encode()


@dataclass
class SseClient:
    client_id: str
    queue_max: int
    pending: OrderedDict[str, tuple[str, Any]] = field(default_factory=OrderedDict)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    overflowed: bool = False
    closed: bool = False

    def push(self, event: str, data: Any, slot: str | None = None) -> None:
        if self.closed:
            return
        key = "stale" if event == "stale" else slot or f"{event}:{len(self.pending)}:{secrets.token_hex(4)}"
        if event == "stale" and "stale" in self.pending:
            _, prev = self.pending["stale"]
            if prev.get("all") or data.get("all"):
                data = {"all": True}
            else:
                data = {"keys": sorted(set(prev["keys"]) | set(data["keys"]))}
            self.pending["stale"] = ("stale", data)
        else:
            if key in self.pending:
                self.pending.move_to_end(key)
            self.pending[key] = (event, data)
        if len(self.pending) > self.queue_max:
            self.overflowed = True
        self.wake.set()

    def drain(self) -> list[tuple[str, Any]]:
        items = list(self.pending.values())
        self.pending.clear()
        self.wake.clear()
        return items


class SseHub:
    def __init__(
        self,
        *,
        max_clients: int = 4,
        queue_max: int = 256,
        ping_interval_s: float = 15.0,
        hello: Callable[[str], dict[str, Any]],
        ping: Callable[[], dict[str, Any]],
        on_disconnect: Callable[[str], None],
        retry_after_s: int = 30,
    ) -> None:
        self.max_clients = max_clients
        self.queue_max = queue_max
        self.ping_interval_s = ping_interval_s
        self.retry_after_s = retry_after_s
        self._hello = hello
        self._ping = ping
        self._on_disconnect = on_disconnect
        self.clients: dict[str, SseClient] = {}

    def has_client(self, client_id: str) -> bool:
        return client_id in self.clients

    def broadcast(self, event: str, data: Any, slot: str | None = None) -> None:
        for c in list(self.clients.values()):
            c.push(event, data, slot)

    def send_to(self, client_id: str, event: str, data: Any, slot: str | None = None) -> None:
        c = self.clients.get(client_id)
        if c is not None:
            c.push(event, data, slot)

    def upd(self, key: str, ver: int, cache_epoch: int, client_id: str | None = None) -> None:
        payload = {"key": key, "ver": str(ver), "cache_epoch": str(cache_epoch)}
        if client_id is None:
            self.broadcast("upd", payload, f"upd:{key}")
        else:
            self.send_to(client_id, "upd", payload, f"upd:{key}")

    def stale(self, keys: list[str] | None) -> None:
        self.broadcast("stale", {"all": True} if keys is None else {"keys": sorted(keys)}, "stale")

    def rehello(self) -> None:
        for cid in list(self.clients):
            self.send_to(cid, "hello", self._hello(cid), "hello")

    async def stream(self, is_disconnected: Callable[[], Any]) -> AsyncIterator[bytes]:
        if len(self.clients) >= self.max_clients:
            yield sse_frame(
                "capacity", {"max_clients": str(self.max_clients), "retry_after_s": str(self.retry_after_s)}
            )
            return
        client = SseClient(client_id=secrets.token_hex(16), queue_max=self.queue_max)
        self.clients[client.client_id] = client
        try:
            yield b"retry: 2000\n\n"
            yield sse_frame("hello", self._hello(client.client_id))
            while True:
                try:
                    await asyncio.wait_for(client.wake.wait(), timeout=self.ping_interval_s)
                except TimeoutError:
                    yield sse_frame("ping", self._ping())
                    if await is_disconnected():
                        return
                    continue
                if client.overflowed:
                    return
                for event, data in client.drain():
                    yield sse_frame(event, data)
                if await is_disconnected():
                    return
        finally:
            client.closed = True
            self.clients.pop(client.client_id, None)
            self._on_disconnect(client.client_id)
