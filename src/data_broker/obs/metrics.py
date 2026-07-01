"""
B6 — Lightweight in-process metrics (ADR-010 §3).

Counters (thread-safe via threading.Lock):
  requests_total        — every HTTP request through the middleware
  pii_access_total      — PII field access events (incremented by policy engine)
  rate_limit_events_total — rate-limit hits
  errors_total          — unhandled errors (5xx)

Latency:
  latency_samples       — list of (path, duration_ms) tuples; capped at 10,000

No external deps — stdlib threading + collections.
"""
from __future__ import annotations

import threading
from collections import deque
from typing import NamedTuple

_lock = threading.Lock()

_counters: dict[str, int] = {
    "requests_total": 0,
    "pii_access_total": 0,
    "rate_limit_events_total": 0,
    "errors_total": 0,
}

_MAX_SAMPLES = 10_000
_latency_samples: deque[tuple[str, float]] = deque(maxlen=_MAX_SAMPLES)


class MetricsSnapshot(NamedTuple):
    counters: dict[str, int]
    latency_sample_count: int
    latency_p50_ms: float | None
    latency_p95_ms: float | None


def _inc(key: str, n: int = 1) -> None:
    with _lock:
        _counters[key] = _counters.get(key, 0) + n


def inc_requests(n: int = 1) -> None:
    _inc("requests_total", n)


def inc_pii_access(n: int = 1) -> None:
    _inc("pii_access_total", n)


def inc_rate_limit_events(n: int = 1) -> None:
    _inc("rate_limit_events_total", n)


def inc_errors(n: int = 1) -> None:
    _inc("errors_total", n)


def record_latency(path: str, duration_ms: float) -> None:
    with _lock:
        _latency_samples.append((path, duration_ms))


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    sorted_vals = sorted(values)
    idx = int(len(sorted_vals) * pct / 100)
    idx = min(idx, len(sorted_vals) - 1)
    return sorted_vals[idx]


def get_metrics() -> dict:
    """Return a JSON-serialisable metrics snapshot (non-PII counts only)."""
    with _lock:
        counters_copy = dict(_counters)
        samples = [dur for _, dur in _latency_samples]

    return {
        "counters": counters_copy,
        "latency": {
            "sample_count": len(samples),
            "p50_ms": _percentile(samples, 50),
            "p95_ms": _percentile(samples, 95),
            "p99_ms": _percentile(samples, 99),
        },
    }


def reset_metrics() -> None:
    """Reset all metrics — test utility only."""
    with _lock:
        for k in _counters:
            _counters[k] = 0
        _latency_samples.clear()
