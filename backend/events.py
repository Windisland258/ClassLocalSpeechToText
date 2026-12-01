"""Thread-safe publish/subscribe bus connecting the recorder threads, the web UI (WebSocket) and the overlay."""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("classscribe.events")

Subscriber = Callable[[dict[str, Any]], None]


class EventBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[int, Subscriber] = {}
        self._next = 1
        self.ui_clients = 0
        self.ui_last_seen = 0.0
        self._sticky: dict[str, dict[str, Any]] = {}  # last event per sticky type, replayed to new subscribers

    def subscribe(self, cb: Subscriber, replay: bool = True) -> int:
        with self._lock:
            sid = self._next
            self._next += 1
            self._subs[sid] = cb
            sticky = list(self._sticky.values()) if replay else []
        for ev in sticky:
            try:
                cb(ev)
            except Exception:
                pass
        return sid

    def unsubscribe(self, sid: int) -> None:
        with self._lock:
            self._subs.pop(sid, None)

    def publish(self, type_: str, sticky: bool = False, **payload: Any) -> None:
        ev = {"type": type_, "ts": time.time(), **payload}
        with self._lock:
            subs = list(self._subs.values())
            if sticky:
                self._sticky[type_] = ev
        for cb in subs:
            try:
                cb(ev)
            except Exception:
                logger.debug("subscriber failed", exc_info=True)

    def clear_sticky(self, type_: str) -> None:
        with self._lock:
            self._sticky.pop(type_, None)

    def ui_connected(self, delta: int) -> None:
        with self._lock:
            self.ui_clients = max(0, self.ui_clients + delta)
            self.ui_last_seen = time.time()


class QueueSubscriber:
    """Bounded queue subscriber for pull-based consumers (Tk overlay). Drops stale level meter events."""

    def __init__(self, bus: EventBus, maxsize: int = 500) -> None:
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.bus = bus
        self.sid = bus.subscribe(self._put)

    def _put(self, ev: dict[str, Any]) -> None:
        try:
            self.q.put_nowait(ev)
        except queue.Full:
            if ev.get("type") != "level":
                try:
                    self.q.get_nowait()
                    self.q.put_nowait(ev)
                except queue.Empty:
                    pass

    def drain(self, limit: int = 200) -> list[dict[str, Any]]:
        out = []
        for _ in range(limit):
            try:
                out.append(self.q.get_nowait())
            except queue.Empty:
                break
        return out

    def close(self) -> None:
        self.bus.unsubscribe(self.sid)


bus = EventBus()
