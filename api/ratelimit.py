"""In-process rate limiter: per client IP, per bucket, 60 second sliding window.

The API runs as a single process, so a dict of timestamps is enough. Buckets are
kept separately for booking creation and code lookups so polling one does not
consume the other's budget. ``per_minute <= 0`` disables the limit.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable

from fastapi import HTTPException, Request


class RateLimiter:
    def __init__(self, per_minute: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.per_minute = per_minute
        self.window_s = window_s
        self._clock = clock
        self._hits: dict[tuple[str, str], deque[float]] = {}

    def check(self, request: Request, bucket: str) -> None:
        if self.per_minute <= 0:
            return
        client = request.client.host if request.client else "unknown"
        hits = self._hits.setdefault((bucket, client), deque())
        now = self._clock()
        while hits and hits[0] <= now - self.window_s:
            hits.popleft()
        if len(hits) >= self.per_minute:
            retry_after = max(1, int(self.window_s - (now - hits[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail="Too many requests, slow down",
                headers={"Retry-After": str(retry_after)},
            )
        hits.append(now)
