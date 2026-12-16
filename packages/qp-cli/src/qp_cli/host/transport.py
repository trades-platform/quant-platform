"""Byte transports for the host side of qp-link/1: private pipe fds (production) or asyncio streams (tests)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import queue
import threading
from typing import Protocol


class LinkTransport(Protocol):
    async def read(self) -> bytes:
        """Next chunk; `b""` on EOF."""
        ...

    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...

    def close(self) -> None: ...


class FdTransport:
    """Blocking pipe fds serviced by one reader and one writer thread (portable: works for Windows pipes)."""

    def __init__(self, rx_fd: int, tx_fd: int, *, chunk: int = 65536) -> None:
        self._rx_fd = rx_fd
        self._tx_fd = tx_fd
        self._chunk = chunk
        self._loop: asyncio.AbstractEventLoop | None = None
        self._inbox: asyncio.Queue[bytes] | None = None
        self._outbox: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._closed = False
        self._write_error: OSError | None = None
        self._reader: threading.Thread | None = None
        self._writer = threading.Thread(target=self._write_loop, name="qp-link-tx", daemon=True)
        self._writer.start()

    def _ensure_reader(self) -> asyncio.Queue[bytes]:
        if self._inbox is None:
            self._loop = asyncio.get_running_loop()
            self._inbox = asyncio.Queue()
            self._reader = threading.Thread(target=self._read_loop, name="qp-link-rx", daemon=True)
            self._reader.start()
        return self._inbox

    def _read_loop(self) -> None:
        loop, inbox = self._loop, self._inbox
        if loop is None or inbox is None:
            return
        while True:
            try:
                data = os.read(self._rx_fd, self._chunk)
            except OSError:
                data = b""
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(inbox.put_nowait, data)
            if not data:
                return

    def _write_loop(self) -> None:
        while True:
            data = self._outbox.get()
            if data is None:
                return
            view = memoryview(data)
            try:
                while view:
                    n = os.write(self._tx_fd, view)
                    view = view[n:]
            except OSError as exc:
                self._write_error = exc
                return

    async def read(self) -> bytes:
        return await self._ensure_reader().get()

    def write(self, data: bytes) -> None:
        if data and not self._closed:
            self._outbox.put(data)

    async def drain(self) -> None:
        if self._write_error is not None:
            raise self._write_error

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._outbox.put(None)
        self._writer.join(timeout=5)
        with contextlib.suppress(OSError):
            os.close(self._tx_fd)


class StreamTransport:
    """asyncio StreamReader/StreamWriter pair (used by tests and in-process harnesses)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    async def read(self) -> bytes:
        try:
            return await self._reader.read(65536)
        except (ConnectionError, OSError):
            return b""

    def write(self, data: bytes) -> None:
        if data and not self._writer.is_closing():
            self._writer.write(data)

    async def drain(self) -> None:
        with contextlib.suppress(ConnectionError, OSError):
            await self._writer.drain()

    def close(self) -> None:
        self._writer.close()
