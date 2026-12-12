"""Monotonic clocks: wall time for live runs, a controllable one for replay and tests."""

import heapq
import itertools
import time


class Clock:
    """Wall-clock adapter; the only place that reads the real monotonic clock or sleeps."""

    def now_ms(self):
        return time.monotonic_ns() // 1_000_000

    def sleep(self, ms):
        time.sleep(ms / 1000)


class VirtualClock:
    """Replay clock: time only moves through advance(), so a trajectory is reproducible."""

    def __init__(self):
        self._now = 0
        self._order = itertools.count()
        self._queue = []  # [due_ms, order, callback, cancelled]

    def now_ms(self):
        return self._now

    def call_later(self, delay_ms, callback):
        entry = [self._now + delay_ms, next(self._order), callback, False]
        heapq.heappush(self._queue, entry)
        return entry

    def cancel(self, entry):
        entry[3] = True

    def advance(self, ms):
        due = self._now + ms
        while self._queue and self._queue[0][0] <= due:
            at, _, callback, cancelled = heapq.heappop(self._queue)
            if not cancelled:
                self._now = at
                callback()
        self._now = due

    def sleep(self, ms):
        self.advance(ms)
