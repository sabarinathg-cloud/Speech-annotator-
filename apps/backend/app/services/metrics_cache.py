"""Bounded, process-local snapshots; authorization always runs before lookup."""
from collections import OrderedDict
from concurrent.futures import Future
from threading import Lock
from time import monotonic
from typing import Callable, Hashable

from app.schemas.metrics import AdminMetricsResponse


class MetricsSnapshotCache:
    def __init__(self, ttl_seconds: float, max_entries: int = 32, clock=monotonic):
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.clock = clock
        self._lock = Lock()
        self._entries: OrderedDict[Hashable, tuple[float, AdminMetricsResponse]] = OrderedDict()
        self._pending: dict[Hashable, Future] = {}

    def get(self, key: Hashable, compute: Callable[[], AdminMetricsResponse]) -> AdminMetricsResponse:
        if self.ttl_seconds <= 0:
            return compute()
        with self._lock:
            entry = self._entries.get(key)
            if entry and entry[0] > self.clock():
                self._entries.move_to_end(key)
                return entry[1]
            pending = self._pending.get(key)
            producer = pending is None
            if producer:
                pending = Future()
                self._pending[key] = pending
        if not producer:
            return pending.result()
        try:
            value = compute()
        except BaseException as exc:
            with self._lock:
                self._pending.pop(key, None)
                pending.set_exception(exc)
            raise
        with self._lock:
            self._entries[key] = (self.clock() + self.ttl_seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            self._pending.pop(key, None)
            pending.set_result(value)
        return value
