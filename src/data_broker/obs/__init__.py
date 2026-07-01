"""
B6 — Observability package: structured JSON logging, correlation-ID middleware,
in-process metrics (ADR-010).

Exports:
  RequestIDMiddleware   — reads/generates X-Request-ID, binds to log context
  get_metrics()        — returns current counter snapshot
  inc_*()              — increment named counters
  record_latency()     — record a request latency sample
  setup_json_logging() — install JSON formatter on the root logger
"""
from data_broker.obs.logging import setup_json_logging
from data_broker.obs.metrics import (
    get_metrics,
    inc_errors,
    inc_pii_access,
    inc_rate_limit_events,
    inc_requests,
    record_latency,
)
from data_broker.obs.middleware import RequestIDMiddleware

__all__ = [
    "RequestIDMiddleware",
    "setup_json_logging",
    "get_metrics",
    "inc_requests",
    "inc_errors",
    "inc_pii_access",
    "inc_rate_limit_events",
    "record_latency",
]
