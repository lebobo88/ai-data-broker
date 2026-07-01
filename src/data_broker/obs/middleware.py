"""
B6 — Correlation-ID / Request-ID middleware (ADR-010 §2).

Reads X-Request-ID from the incoming request (or generates a UUID4 if absent).
Binds the ID to the request state and to a logging ContextVar so that all log
records emitted during the request carry correlation_id.
Echoes the ID in the X-Request-ID response header.

PII safety: only the opaque UUID is logged, never request path parameters or
body content that might contain PII.
"""
from __future__ import annotations

import logging
import time
import uuid
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from data_broker.obs.metrics import inc_errors, inc_requests, record_latency

logger = logging.getLogger(__name__)

# ContextVar so correlation_id flows through async call chains
_correlation_id_var: ContextVar[str] = ContextVar("correlation_id", default="")


def get_correlation_id() -> str:
    return _correlation_id_var.get()


class RequestIDMiddleware(BaseHTTPMiddleware):
    """
    ASGI middleware that:
      1. Reads X-Request-ID (or generates UUID4)
      2. Stores it on request.state.correlation_id
      3. Sets the ContextVar for log propagation
      4. Echoes it in the response X-Request-ID header
      5. Increments requests_total / errors_total metrics
      6. Records latency
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        correlation_id = (
            request.headers.get("X-Request-ID")
            or request.headers.get("X-Correlation-ID")
            or str(uuid.uuid4())
        )

        # Bind to request state (readable by route handlers)
        request.state.correlation_id = correlation_id

        # Bind to ContextVar (readable by logger filter / async tasks)
        token = _correlation_id_var.set(correlation_id)

        inc_requests()
        start = time.perf_counter()

        try:
            response = await call_next(request)
        except Exception as exc:
            inc_errors()
            raise exc
        finally:
            duration_ms = (time.perf_counter() - start) * 1000
            record_latency(request.url.path, duration_ms)
            _correlation_id_var.reset(token)

        if response.status_code >= 500:
            inc_errors()

        response.headers["X-Request-ID"] = correlation_id
        return response
