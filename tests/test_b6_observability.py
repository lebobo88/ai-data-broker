"""
B6 — Observability tests.
- Request gets/propagates a correlation ID
- /metrics increments after calls
- Logs are JSON-shaped
"""
from __future__ import annotations

import json
import logging

import pytest

from data_broker.obs.metrics import get_metrics, inc_errors, inc_requests, reset_metrics
from data_broker.obs.logging import setup_json_logging, _JsonFormatter


class TestCorrelationIDMiddleware:
    def test_response_has_request_id_header(self, client, auth_header_reader):
        """Every response carries X-Request-ID."""
        resp = client.get("/health")
        assert "x-request-id" in resp.headers or "X-Request-ID" in resp.headers

    def test_provided_request_id_is_echoed(self, client):
        """If the caller sends X-Request-ID, the same value is echoed back."""
        custom_id = "test-correlation-abc123"
        resp = client.get("/health", headers={"X-Request-ID": custom_id})
        echo = resp.headers.get("x-request-id") or resp.headers.get("X-Request-ID")
        assert echo == custom_id

    def test_generated_request_id_is_uuid_like(self, client):
        """If no X-Request-ID is provided, the middleware generates one."""
        resp = client.get("/health")
        rid = resp.headers.get("x-request-id") or resp.headers.get("X-Request-ID")
        assert rid is not None
        assert len(rid) > 8  # some non-trivial UUID-like string

    def test_correlation_id_on_auth_failure(self, client):
        """Correlation ID is present even on 401 responses."""
        resp = client.get("/v1/contacts")
        assert resp.status_code == 401
        rid = resp.headers.get("x-request-id") or resp.headers.get("X-Request-ID")
        assert rid is not None


class TestMetrics:
    def test_metrics_endpoint_returns_200(self, client):
        """GET /metrics is accessible (no auth required)."""
        resp = client.get("/metrics")
        assert resp.status_code == 200

    def test_metrics_has_counters(self, client):
        """Metrics response contains counter fields."""
        resp = client.get("/metrics")
        data = resp.json()
        assert "counters" in data
        counters = data["counters"]
        assert "requests_total" in counters
        assert "pii_access_total" in counters
        assert "rate_limit_events_total" in counters
        assert "errors_total" in counters

    def test_metrics_has_latency(self, client):
        """Metrics response contains latency section."""
        resp = client.get("/metrics")
        data = resp.json()
        assert "latency" in data
        assert "sample_count" in data["latency"]

    def test_requests_counter_increments(self, client):
        """requests_total counter increases after making requests."""
        # Read current value
        before = client.get("/metrics").json()["counters"]["requests_total"]
        # Make a few requests
        client.get("/health")
        client.get("/health")
        after = client.get("/metrics").json()["counters"]["requests_total"]
        # Should have incremented (at least the /health calls + /metrics calls themselves)
        assert after > before

    def test_unit_counter_increment(self):
        """Unit test: counter functions work correctly."""
        reset_metrics()
        inc_requests(5)
        inc_errors(2)
        snap = get_metrics()
        assert snap["counters"]["requests_total"] == 5
        assert snap["counters"]["errors_total"] == 2
        reset_metrics()

    def test_metrics_non_pii(self, client):
        """Metrics response contains no string values that look like PII."""
        resp = client.get("/metrics")
        data = resp.json()
        # All counter values must be numeric, not strings with email/name
        for v in data["counters"].values():
            assert isinstance(v, int), f"Counter value {v!r} is not an integer"


class TestJsonLogging:
    def test_json_formatter_produces_valid_json(self):
        """_JsonFormatter emits parseable JSON for a log record."""
        formatter = _JsonFormatter()
        record = logging.LogRecord(
            name="test.logger",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="test message",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        parsed = json.loads(output)
        assert parsed["level"] == "INFO"
        assert parsed["message"] == "test message"
        assert parsed["logger"] == "test.logger"
        assert "timestamp" in parsed

    def test_json_formatter_no_pii_fields(self):
        """JSON log records have no email/name/phone in standard fields."""
        formatter = _JsonFormatter()
        record = logging.LogRecord(
            name="broker.api.contacts",
            level=logging.INFO,
            pathname="contacts.py",
            lineno=42,
            msg="contact read authorized",
            args=(),
            exc_info=None,
        )
        output = formatter.format(record)
        parsed = json.loads(output)
        # Ensure no raw email addresses or phone numbers leak into the structured fields
        for key in ("email", "phone", "name"):
            assert key not in parsed

    def test_setup_json_logging_idempotent(self):
        """setup_json_logging() can be called multiple times without duplication."""
        root = logging.getLogger()
        initial_count = len(root.handlers)
        setup_json_logging()
        setup_json_logging()
        # Handler count should not grow
        assert len(root.handlers) <= max(initial_count, 1)
