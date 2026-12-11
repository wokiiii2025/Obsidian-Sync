from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass

from fastapi import HTTPException, Request, status


def client_ip_from_request(request: Request) -> str:
    """Extract client IP safely when behind Cloudflare / OpenResty reverse proxy."""
    for header in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
        raw = request.headers.get(header)
        if raw:
            first = raw.split(",")[0].strip()
            if first:
                return first
    return request.client.host if request.client else "unknown"


@dataclass
class FailureState:
    failures: int = 0
    locked_until: float = 0.0
    last_failure: float = 0.0


class SlidingWindowRateLimiter:
    """Lightweight in-memory sliding-window rate limiter + failure backoff tracker."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._failures: dict[str, FailureState] = {}

    def reset(self) -> None:
        self._hits.clear()
        self._failures.clear()

    def check_rate(self, bucket: str, max_requests: int, window_seconds: int, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        cutoff = ts - window_seconds
        q = self._hits[bucket]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= max_requests:
            retry_after = max(1, int(window_seconds - (ts - q[0])))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded. Retry after {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        q.append(ts)
        # Opportunistic cleanup so idle buckets never grow unbounded
        if len(self._hits) > 10000:
            stale = [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]
            for k in stale[:2000]:
                self._hits.pop(k, None)

    def check_lockout(self, key: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        state = self._failures.get(key)
        if state and state.locked_until > ts:
            retry_after = max(1, int(state.locked_until - ts))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed authentication attempts. Retry after {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    def record_failure(self, key: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        state = self._failures.get(key)
        if state is None or (ts - state.last_failure) > 900:
            state = FailureState()
            self._failures[key] = state
        state.failures += 1
        state.last_failure = ts
        if state.failures >= 10:
            state.locked_until = ts + 300
        elif state.failures >= 5:
            state.locked_until = ts + 60

    def record_success(self, key: str) -> None:
        self._failures.pop(key, None)


rate_limiter = SlidingWindowRateLimiter()
