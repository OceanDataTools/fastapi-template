"""A small in-process rate limiter for public endpoints.

Counts requests per client address in a sliding one-minute window. State lives
in this process, so with several workers each enforces its own limit. That is
enough to slow down probing of public endpoints without adding a dependency.
"""

import threading
import time
from collections import defaultdict, deque
from typing import Callable, Deque, Dict

from fastapi import HTTPException, Request, status

WINDOW_SECONDS = 60.0
# Above this many tracked clients, idle ones are dropped on the next request.
MAX_TRACKED_CLIENTS = 10_000


class RateLimiter:
    def __init__(
        self,
        limit_per_minute: Callable[[], int],
        clock: Callable[[], float] = time.monotonic,
    ):
        # A callable, so the limit follows settings changed at runtime (tests).
        self._limit = limit_per_minute
        self._clock = clock
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, request: Request) -> None:
        """Raise 429 if this client has used up its requests for the window."""
        client = request.client.host if request.client else "unknown"
        now = self._clock()
        with self._lock:
            if len(self._hits) > MAX_TRACKED_CLIENTS:
                self._forget_idle_clients(now)
            hits = self._hits[client]
            while hits and now - hits[0] >= WINDOW_SECONDS:
                hits.popleft()
            if len(hits) >= self._limit():
                retry_after = int(WINDOW_SECONDS - (now - hits[0])) + 1
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many requests",
                    headers={"Retry-After": str(retry_after)},
                )
            hits.append(now)

    def _forget_idle_clients(self, now: float) -> None:
        """Drop clients with no requests in the window, so memory stays bounded."""
        for client in [
            c for c, h in self._hits.items() if not h or now - h[-1] >= WINDOW_SECONDS
        ]:
            del self._hits[client]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
