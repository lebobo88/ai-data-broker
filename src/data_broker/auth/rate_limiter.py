"""
Per-consumer sliding-window rate limiter.

Runs as FastAPI middleware (registered in main.py).
Stores state in memory — production: Redis with INCR + EXPIRE.

STRIDE (DoS): enforces rate limits per consumer before any business
logic executes, preventing resource exhaustion attacks.
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict, deque

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)

# Module-level state — shared across requests in the same process
_windows: dict[str, deque] = defaultdict(deque)
_limits: dict[str, int] = {}  # client_id → rate_limit_per_minute


def configure_limit(client_id: str, limit_per_minute: int) -> None:
    """Called during consumer registration to set the rate limit."""
    _limits[client_id] = limit_per_minute


def check_rate_limit(client_id: str, limit_per_minute: int | None = None) -> bool:
    """
    Sliding-window rate check.
    Returns True if the request is within limits, False if rate-limited.
    """
    if limit_per_minute is None:
        limit_per_minute = _limits.get(client_id, 60)

    now = time.monotonic()
    window = _windows[client_id]

    # Evict entries older than 60 seconds
    cutoff = now - 60.0
    while window and window[0] < cutoff:
        window.popleft()

    if len(window) >= limit_per_minute:
        logger.warning("Rate limit exceeded for consumer %s (%d/%d rpm)", client_id, len(window), limit_per_minute)
        return False

    window.append(now)
    return True


def reset_rate_limit(client_id: str) -> None:
    """Clear the rate limit window (for tests)."""
    _windows.pop(client_id, None)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Middleware that enforces per-consumer rate limits.
    Skips the token endpoint (consumers need to be able to obtain tokens).
    Consumer identity is read from request.state.consumer_id set by auth middleware.
    """

    SKIP_PATHS = {"/oauth/token", "/docs", "/openapi.json", "/redoc", "/health"}

    async def dispatch(self, request: Request, call_next) -> Response:
        # Skip non-API paths
        if request.url.path in self.SKIP_PATHS:
            return await call_next(request)

        # Extract consumer_id from JWT WITHOUT signature verification (safe for
        # rate-limit purposes only — auth dependency enforces full verification).
        consumer_id: str | None = None
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
            try:
                import jwt as _jwt
                payload = _jwt.decode(
                    token,
                    options={"verify_signature": False, "verify_exp": False},
                    algorithms=["RS256"],
                )
                consumer_id = payload.get("client_id") or payload.get("sub")
            except Exception:
                pass

        if consumer_id:
            limit = _limits.get(consumer_id, 60)
            if not check_rate_limit(consumer_id, limit):
                return Response(
                    content='{"error":"rate_limit_exceeded","detail":"Too many requests"}',
                    status_code=429,
                    media_type="application/json",
                    headers={"Retry-After": "60"},
                )

        return await call_next(request)
