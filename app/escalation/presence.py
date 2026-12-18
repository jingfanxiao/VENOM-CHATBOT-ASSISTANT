"""Which sellers have the chat open: one ``GET /events`` stream per open page.

A seller is online while at least one of their streams is open. The outbox worker runs in
a thread, so ``publish`` hands the event to the event loop that owns the stream
(``call_soon_threadsafe``). One process holds the registry; with several API processes
the same interface would sit on PostgreSQL LISTEN/NOTIFY or Redis pub/sub.
"""

import asyncio
import threading
from typing import Any


class SellerChannels:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streams: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}

    def connect(self, login: str) -> asyncio.Queue:
        """Called from the stream's coroutine: the queue it reads."""
        queue: asyncio.Queue = asyncio.Queue()
        with self._lock:
            self._streams.setdefault(login, []).append((asyncio.get_running_loop(), queue))
        return queue

    def disconnect(self, login: str, queue: asyncio.Queue) -> None:
        with self._lock:
            streams = [s for s in self._streams.get(login, []) if s[1] is not queue]
            if streams:
                self._streams[login] = streams
            else:
                self._streams.pop(login, None)

    def online(self, login: str) -> bool:
        with self._lock:
            return bool(self._streams.get(login))

    def publish(self, login: str, event: str, data: dict[str, Any]) -> bool:
        """Queue the event on every open stream of the seller; False when none could take it."""
        with self._lock:
            streams = list(self._streams.get(login, []))
        delivered = False
        for loop, queue in streams:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (event, data))
                delivered = True
            except RuntimeError:  # the loop is closed: the stream is gone
                continue
        return delivered
