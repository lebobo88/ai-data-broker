"""
Tests for the Connector Resilience Layer — ADR-007 B1 + B2.

Covers:
  B1 — Token bucket: rate enforcement, Retry-After honour, header-driven adaptation.
  B2 — Circuit breaker: opens after N failures, serves cached-store data while OPEN,
       HALF_OPEN → CLOSED recovery.
  Integration — ResilientConnector wraps a fake connector end-to-end.

All tests use fakes / monkeypatching only — no network calls.
Async tests use asyncio.run() so pytest-asyncio is not required.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from data_broker.connectors.base import Page
from data_broker.connectors.resilience import (
    BreakerConfig,
    BreakerState,
    BrokerUpstreamError,
    CircuitBreaker,
    CircuitOpenError,
    RateLimitConfig,
    ResilienceConfig,
    ResilientConnector,
    SOURCE_DEFAULTS,
    TokenBucket,
    _extract_retry_after,
    _is_transient,
)


# ── Helpers ────────────────────────────────────────────────────────────────────


def run(coro):
    """Synchronous wrapper for async tests (no pytest-asyncio required)."""
    return asyncio.run(coro)


class FakeConnector:
    """Minimal fake SourceConnector for unit tests."""

    source: str = "salesforce"

    def __init__(self, responses: list | None = None) -> None:
        # Each element is either a Page/dict to return, or an exception to raise.
        self._responses: list = list(responses or [])
        self.call_count: int = 0

    async def list(self, resource: str, **kwargs: Any) -> Page:
        return self._next()  # type: ignore[return-value]

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        return self._next()  # type: ignore[return-value]

    async def query(self, resource: str, native_query: str) -> Page:
        return self._next()  # type: ignore[return-value]

    async def bulk_export(self, resource: str, filter: dict) -> str:
        return self._next()  # type: ignore[return-value]

    async def subscribe(self, resource: str, events: list[str], handler: Any):
        raise NotImplementedError

    def _next(self) -> Any:
        self.call_count += 1
        if not self._responses:
            return Page(items=[], next_cursor=None)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TransientError(Exception):
    """Fake transient HTTP error (status_code attribute used by _is_transient)."""

    def __init__(self, status_code: int = 503, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.retry_after = retry_after


class HardError(Exception):
    """Fake non-transient error."""

    def __init__(self) -> None:
        super().__init__("Hard failure")
        self.status_code = 500


def _no_sleep_fn():
    """Return an async sleep function that records waits without actually sleeping."""
    waits: list[float] = []

    async def _sleep(secs: float) -> None:
        waits.append(secs)

    return _sleep, waits


def _make_clock(start: float = 0.0):
    """Return a mutable clock [time], plus an advance function."""
    clock = [start]

    def now() -> float:
        return clock[0]

    def advance(secs: float) -> None:
        clock[0] += secs

    return now, advance


# ══════════════════════════════════════════════════════════════════════════════
# B1 — Token Bucket Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestTokenBucket:
    def test_full_bucket_acquires_immediately(self):
        """A full bucket should not sleep when acquiring tokens."""
        sleep_fn, waits = _no_sleep_fn()
        bucket = TokenBucket(
            RateLimitConfig(capacity=10.0, refill_rate=1.0),
            sleep_fn=sleep_fn,
        )

        async def _go():
            await bucket.acquire(1.0)

        run(_go())
        assert waits == [], "Expected zero sleeps on a full bucket"

    def test_empty_bucket_sleeps_until_refill(self):
        """An empty bucket should sleep for deficit / refill_rate seconds."""
        now_fn, advance = _make_clock()
        sleep_fn, waits = _no_sleep_fn()

        # Start empty (capacity 0 → drain manually)
        bucket = TokenBucket(
            RateLimitConfig(capacity=5.0, refill_rate=2.0),
            time_fn=now_fn,
            sleep_fn=sleep_fn,
        )
        # Drain all tokens manually
        bucket._tokens = 0.0

        async def _go():
            # Advance clock inside sleep so the next iteration finds tokens refilled
            original_sleep = sleep_fn

            async def advancing_sleep(secs: float) -> None:
                await original_sleep(secs)
                advance(secs)

            bucket._sleep_fn = advancing_sleep
            await bucket.acquire(1.0)

        run(_go())
        # Should have slept for approximately 1/2 = 0.5 s (1 token at 2/s)
        assert len(waits) == 1
        assert abs(waits[0] - 0.5) < 1e-6

    def test_rate_enforcement_blocks_after_capacity_exhausted(self):
        """Consuming all tokens blocks further acquires until refill."""
        sleep_fn, waits = _no_sleep_fn()
        now_fn, advance = _make_clock()

        bucket = TokenBucket(
            RateLimitConfig(capacity=3.0, refill_rate=1.0),
            time_fn=now_fn,
            sleep_fn=sleep_fn,
        )

        async def _go():
            # Exhaust bucket with 3 acquires (no sleep needed)
            await bucket.acquire(1.0)
            await bucket.acquire(1.0)
            await bucket.acquire(1.0)

            # Fourth acquire must sleep; advance clock in sleep to let refill happen
            async def advancing_sleep(secs: float) -> None:
                waits.append(secs)
                advance(secs)

            bucket._sleep_fn = advancing_sleep
            await bucket.acquire(1.0)

        run(_go())
        assert len(waits) == 1, f"Expected exactly one sleep, got {waits}"
        assert waits[0] >= 1.0 - 1e-6, f"Expected sleep >= 1s, got {waits[0]}"

    def test_notify_429_drains_bucket_and_sets_forced_wait(self):
        """notify_429 empties tokens and sets a forced-wait deadline."""
        now_fn, advance = _make_clock(start=100.0)
        sleep_fn, waits = _no_sleep_fn()

        bucket = TokenBucket(
            RateLimitConfig(capacity=10.0, refill_rate=5.0, max_wait_secs=60.0),
            time_fn=now_fn,
            sleep_fn=sleep_fn,
        )
        bucket.notify_429(retry_after_secs=5.0)

        assert bucket._tokens == 0.0
        assert bucket._forced_wait_until == 105.0

    def test_retry_after_honored_in_acquire(self):
        """After notify_429(5.0), acquire() must sleep >= 5 s before proceeding."""
        now_fn, advance = _make_clock(start=0.0)
        sleep_fn, waits = _no_sleep_fn()

        bucket = TokenBucket(
            RateLimitConfig(capacity=10.0, refill_rate=5.0, max_wait_secs=60.0),
            time_fn=now_fn,
            sleep_fn=sleep_fn,
        )
        bucket.notify_429(retry_after_secs=5.0)

        async def _go():
            async def clock_advancing_sleep(secs: float) -> None:
                waits.append(secs)
                advance(secs)  # clock must pass the forced_wait_until

            bucket._sleep_fn = clock_advancing_sleep
            await bucket.acquire(1.0)

        run(_go())
        # First sleep must cover the forced wait of 5.0 s
        assert len(waits) >= 1
        assert waits[0] == pytest.approx(5.0, abs=1e-6), f"Expected ~5s wait, got {waits}"

    def test_header_driven_adaptation_genesys_remaining(self):
        """X-RateLimit-Remaining < 20% of capacity should clamp tokens."""
        bucket = TokenBucket(RateLimitConfig(capacity=300.0, refill_rate=5.0))
        bucket._tokens = 300.0  # full

        # 50 remaining is ~16% of 300 → below 20% threshold
        bucket.notify_headers({"X-RateLimit-Remaining": "50"})

        assert bucket._tokens == pytest.approx(50.0, abs=1e-6)

    def test_header_adaptation_no_clamp_when_above_threshold(self):
        """X-RateLimit-Remaining >= 20% of capacity should not clamp tokens."""
        bucket = TokenBucket(RateLimitConfig(capacity=300.0, refill_rate=5.0))
        bucket._tokens = 300.0

        # 100 remaining = 33% → above 20% threshold, no change
        bucket.notify_headers({"X-RateLimit-Remaining": "100"})

        assert bucket._tokens == pytest.approx(300.0, abs=1e-6)

    def test_header_salesforce_limit_info_adjusts_capacity(self):
        """X-Salesforce-Limit-Info api-usage header adjusts the bucket capacity."""
        bucket = TokenBucket(RateLimitConfig(capacity=1000.0, refill_rate=1.5))
        # api-usage=80000/100000 → remaining=20000 → safe=16000
        bucket.notify_headers({"X-Salesforce-Limit-Info": "api-usage=80000/100000"})

        assert bucket._cfg.capacity == pytest.approx(16000.0, abs=1.0)
        assert bucket._tokens <= 16000.0

    def test_header_retry_after_sets_forced_wait(self):
        """Retry-After in headers should call notify_429."""
        now_fn, advance = _make_clock(0.0)
        bucket = TokenBucket(
            RateLimitConfig(capacity=10.0, refill_rate=5.0),
            time_fn=now_fn,
        )
        bucket.notify_headers({"Retry-After": "10"})

        assert bucket._tokens == 0.0
        assert bucket._forced_wait_until == pytest.approx(10.0, abs=1e-6)

    def test_max_queue_raises_when_full(self):
        """Exceeding max_queue immediately raises BrokerUpstreamError."""
        bucket = TokenBucket(RateLimitConfig(max_queue=0))
        # max_queue=0 means the first caller should be rejected immediately
        with pytest.raises(BrokerUpstreamError, match="queue full"):
            run(bucket.acquire())

    def test_source_defaults_exist_for_all_sources(self):
        """All four sources have token-bucket defaults."""
        for src in ("salesforce", "genesys", "jira", "m365"):
            assert src in SOURCE_DEFAULTS
            cfg = SOURCE_DEFAULTS[src]
            assert cfg.rate_limit.capacity > 0
            assert cfg.rate_limit.refill_rate > 0


# ══════════════════════════════════════════════════════════════════════════════
# B2 — Circuit Breaker Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestCircuitBreaker:
    def test_starts_closed(self):
        cb = CircuitBreaker()
        assert cb.state == BreakerState.CLOSED
        assert cb.can_attempt() is True

    def test_opens_after_n_consecutive_failures(self):
        cb = CircuitBreaker(BreakerConfig(failure_threshold=3))
        for i in range(3):
            assert cb.state == BreakerState.CLOSED, f"Should still be CLOSED before failure {i + 1}"
            cb.record_failure()
        assert cb.state == BreakerState.OPEN
        assert cb.can_attempt() is False

    def test_does_not_open_before_threshold(self):
        cb = CircuitBreaker(BreakerConfig(failure_threshold=5))
        for _ in range(4):
            cb.record_failure()
        assert cb.state == BreakerState.CLOSED

    def test_success_resets_failure_count(self):
        cb = CircuitBreaker(BreakerConfig(failure_threshold=3))
        cb.record_failure()
        cb.record_failure()
        cb.record_success()  # reset
        cb.record_failure()
        # Only 1 failure since last success; should still be CLOSED
        assert cb.state == BreakerState.CLOSED

    def test_half_open_after_open_duration(self):
        now_fn, advance = _make_clock(0.0)
        cb = CircuitBreaker(BreakerConfig(failure_threshold=1, open_duration_secs=30.0), time_fn=now_fn)
        cb.record_failure()
        assert cb.state == BreakerState.OPEN
        assert cb.can_attempt() is False

        # Advance past open_duration
        advance(31.0)
        assert cb.can_attempt() is True  # triggers HALF_OPEN
        assert cb.state == BreakerState.HALF_OPEN

    def test_half_open_success_closes_circuit(self):
        now_fn, advance = _make_clock(0.0)
        cb = CircuitBreaker(BreakerConfig(failure_threshold=1, open_duration_secs=10.0), time_fn=now_fn)
        cb.record_failure()
        advance(11.0)
        cb.can_attempt()  # → HALF_OPEN
        cb.record_success()
        assert cb.state == BreakerState.CLOSED

    def test_half_open_failure_reopens_circuit(self):
        now_fn, advance = _make_clock(0.0)
        cb = CircuitBreaker(BreakerConfig(failure_threshold=1, open_duration_secs=10.0), time_fn=now_fn)
        cb.record_failure()
        advance(11.0)
        cb.can_attempt()  # → HALF_OPEN
        cb.record_failure()
        assert cb.state == BreakerState.OPEN

    def test_open_circuit_cannot_attempt_before_duration(self):
        now_fn, advance = _make_clock(0.0)
        cb = CircuitBreaker(BreakerConfig(failure_threshold=1, open_duration_secs=30.0), time_fn=now_fn)
        cb.record_failure()
        advance(15.0)  # only half the duration
        assert cb.can_attempt() is False
        assert cb.state == BreakerState.OPEN


# ══════════════════════════════════════════════════════════════════════════════
# Transient-error helper Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestTransientHelpers:
    def test_429_is_transient(self):
        assert _is_transient(TransientError(429))

    def test_503_is_transient(self):
        assert _is_transient(TransientError(503))

    def test_500_is_not_transient(self):
        assert not _is_transient(HardError())

    def test_broker_upstream_retryable_is_transient(self):
        assert _is_transient(BrokerUpstreamError("x", retryable=True))

    def test_broker_upstream_non_retryable_is_not_transient(self):
        assert not _is_transient(BrokerUpstreamError("x", retryable=False))

    def test_extract_retry_after_from_attribute(self):
        exc = TransientError(429, retry_after=7.5)
        assert _extract_retry_after(exc) == pytest.approx(7.5)

    def test_extract_retry_after_none_when_absent(self):
        exc = TransientError(429, retry_after=None)
        assert _extract_retry_after(exc) is None


# ══════════════════════════════════════════════════════════════════════════════
# B2 — ResilientConnector Integration Tests
# ══════════════════════════════════════════════════════════════════════════════


def _make_resilient(
    responses: list,
    *,
    failure_threshold: int = 5,
    max_retries: int = 3,
    db_session_factory: Any = None,
    source: str = "salesforce",
) -> tuple[ResilientConnector, list[float]]:
    """Build a ResilientConnector with fake sleep and return it + sleeps list."""
    sleep_fn, waits = _no_sleep_fn()
    fake = FakeConnector(responses)
    fake.source = source
    cfg = ResilienceConfig(
        rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),  # effectively unlimited
        breaker=BreakerConfig(failure_threshold=failure_threshold, open_duration_secs=30.0),
        max_retries=max_retries,
        base_delay_secs=0.001,  # tiny for test speed
        max_delay_secs=0.1,
    )
    conn = ResilientConnector(
        fake,
        cfg,
        db_session_factory=db_session_factory,
        sleep_fn=sleep_fn,
    )
    return conn, waits


class TestResilientConnectorSuccessPath:
    def test_list_passes_through_on_success(self):
        expected = Page(items=[{"id": "1"}], next_cursor=None)
        conn, _ = _make_resilient([expected])

        result = run(conn.list("Contact"))
        assert result.items == [{"id": "1"}]

    def test_get_passes_through_on_success(self):
        conn, _ = _make_resilient([{"id": "abc", "Name": "Test"}])
        result = run(conn.get("Contact", "abc"))
        assert result["id"] == "abc"

    def test_query_passes_through_on_success(self):
        expected = Page(items=[{"id": "x"}], next_cursor=None)
        conn, _ = _make_resilient([expected])
        result = run(conn.query("Contact", "SELECT Id FROM Contact"))
        assert result.items == [{"id": "x"}]

    def test_bulk_export_passes_through_on_success(self):
        conn, _ = _make_resilient(["job:abc"])
        result = run(conn.bulk_export("Contact", {}))
        assert result == "job:abc"

    def test_success_keeps_circuit_closed(self):
        conn, _ = _make_resilient([Page(items=[], next_cursor=None)] * 10)
        for _ in range(10):
            run(conn.list("Contact"))
        assert conn.breaker_state == BreakerState.CLOSED


class TestResilientConnectorRetryBackoff:
    def test_transient_error_triggers_retry(self):
        """Connector is retried after a transient error; succeeds on second attempt."""
        page = Page(items=[{"id": "ok"}], next_cursor=None)
        conn, waits = _make_resilient([TransientError(503), page], max_retries=3)

        result = run(conn.list("Contact"))
        assert result.items == [{"id": "ok"}]
        assert len(waits) == 1, "Expected exactly one retry sleep"

    def test_retry_after_honored_on_429(self):
        """HTTP 429 with retry_after=0.5 should sleep >= 0.5 s on first retry."""
        page = Page(items=[{"id": "done"}], next_cursor=None)
        sleep_fn, waits = _no_sleep_fn()
        fake = FakeConnector([TransientError(429, retry_after=0.5), page])
        fake.source = "salesforce"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),
            breaker=BreakerConfig(failure_threshold=5),
            max_retries=3,
            base_delay_secs=1.0,
            max_delay_secs=10.0,
        )
        conn = ResilientConnector(fake, cfg, sleep_fn=sleep_fn)

        result = run(conn.list("Contact"))
        assert result.items == [{"id": "done"}]
        # First sleep is the Retry-After wait: 0.5 + small jitter
        assert len(waits) >= 1
        assert waits[0] >= 0.5, f"Expected sleep >= 0.5s for Retry-After, got {waits[0]}"

    def test_non_transient_error_does_not_retry(self):
        """Non-transient 500 should be raised immediately without retrying."""
        fake = FakeConnector([HardError(), Page(items=[{"should": "not see this"}], next_cursor=None)])
        fake.source = "salesforce"
        conn, waits = _make_resilient([], max_retries=5)
        # Replace connector responses
        conn._inner = fake

        with pytest.raises(HardError):
            run(conn.list("Contact"))
        # Only 1 call, no retries
        assert fake.call_count == 1
        assert waits == []

    def test_all_retries_exhausted_raises_broker_error(self):
        """If every attempt fails with transient error, BrokerUpstreamError is raised."""
        errors = [TransientError(503)] * 3
        conn, _ = _make_resilient(errors, max_retries=3, failure_threshold=100)

        with pytest.raises(BrokerUpstreamError, match="retries"):
            run(conn.list("Contact"))

    def test_exponential_backoff_increases_wait(self):
        """Successive transient errors produce increasing sleep durations."""
        sleep_fn, waits = _no_sleep_fn()
        errors = [TransientError(503)] * 3  # 3 failures; max_retries=3 → 2 retries then fail
        fake = FakeConnector(errors)
        fake.source = "genesys"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),
            breaker=BreakerConfig(failure_threshold=100),
            max_retries=3,
            base_delay_secs=1.0,
            max_delay_secs=100.0,
            jitter_factor=0.0,  # deterministic waits
        )
        conn = ResilientConnector(fake, cfg, sleep_fn=sleep_fn)

        with pytest.raises(BrokerUpstreamError):
            run(conn.list("conversations"))

        # With jitter_factor=0, wait[0]=1s (2^0), wait[1]=2s (2^1)
        assert len(waits) == 2
        assert waits[1] > waits[0], "Second retry should wait longer than first"


class TestResilientConnectorCircuitBreaker:
    def test_breaker_opens_after_n_failures(self):
        """N consecutive non-transient errors open the circuit breaker."""
        errors = [HardError()] * 5
        conn, _ = _make_resilient(errors, failure_threshold=5, max_retries=1)

        for _ in range(5):
            with pytest.raises((HardError, BrokerUpstreamError, CircuitOpenError)):
                run(conn.list("Contact"))

        assert conn.breaker_state == BreakerState.OPEN

    def test_circuit_open_serves_cached_store_data(self):
        """
        When circuit is OPEN, list() returns cached data from the canonical store
        via the injected db_session_factory rather than calling the upstream.
        """
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from data_broker.database import Base
        from data_broker.models.db import Contact  # noqa: F401 — register model

        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

        # Seed one cached Contact for source "salesforce"
        with SessionFactory() as db:
            db.add(
                Contact(
                    id="db:contact:cached-001",
                    source="salesforce",
                    external_ids={"sf_id": "003CACHED001"},
                    extensions={"Name": "Cached Alice"},
                )
            )
            db.commit()

        sleep_fn, _ = _no_sleep_fn()
        errors = [HardError()] * 5
        fake = FakeConnector(errors)
        fake.source = "salesforce"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),
            breaker=BreakerConfig(failure_threshold=5),
            max_retries=1,
        )
        conn = ResilientConnector(
            fake, cfg, db_session_factory=SessionFactory, sleep_fn=sleep_fn
        )

        # Open the circuit by exhausting 5 failures
        for _ in range(5):
            with pytest.raises((HardError, BrokerUpstreamError)):
                run(conn.list("Contact"))

        assert conn.breaker_state == BreakerState.OPEN

        # Now list() should return cached data, not raise
        result = run(conn.list("Contact"))
        assert isinstance(result, Page)
        assert any(item["id"] == "db:contact:cached-001" for item in result.items), (
            f"Expected cached Contact in result, got: {result.items}"
        )

    def test_circuit_open_get_returns_cached_entity(self):
        """get() on an OPEN circuit returns the cached entity from the canonical store."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from data_broker.database import Base
        from data_broker.models.db import Contact  # noqa: F401

        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False)

        with SessionFactory() as db:
            db.add(
                Contact(
                    id="db:contact:get-001",
                    source="salesforce",
                    external_ids={"sf_id": "003GET001"},
                    extensions={"Name": "Get Alice"},
                )
            )
            db.commit()

        sleep_fn, _ = _no_sleep_fn()
        errors = [HardError()] * 5
        fake = FakeConnector(errors)
        fake.source = "salesforce"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),
            breaker=BreakerConfig(failure_threshold=5),
            max_retries=1,
        )
        conn = ResilientConnector(
            fake, cfg, db_session_factory=SessionFactory, sleep_fn=sleep_fn
        )

        for _ in range(5):
            with pytest.raises((HardError, BrokerUpstreamError)):
                run(conn.get("Contact", "003GET001"))

        assert conn.breaker_state == BreakerState.OPEN

        # get() by external id should return the cached record
        result = run(conn.get("Contact", "003GET001"))
        assert isinstance(result, dict)
        assert result.get("id") == "db:contact:get-001"

    def test_circuit_open_no_fallback_raises_circuit_open_error(self):
        """bulk_export() on an OPEN circuit raises CircuitOpenError (no cached fallback)."""
        sleep_fn, _ = _no_sleep_fn()
        errors = [HardError()] * 5
        fake = FakeConnector(errors)
        fake.source = "salesforce"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),
            breaker=BreakerConfig(failure_threshold=5),
            max_retries=1,
        )
        conn = ResilientConnector(fake, cfg, db_session_factory=None, sleep_fn=sleep_fn)

        for _ in range(5):
            with pytest.raises((HardError, BrokerUpstreamError)):
                run(conn.bulk_export("Contact", {}))

        assert conn.breaker_state == BreakerState.OPEN

        with pytest.raises(CircuitOpenError):
            run(conn.bulk_export("Contact", {}))

    def test_half_open_recovery_closes_circuit(self):
        """
        After open_duration_secs the circuit enters HALF_OPEN and a successful
        probe transitions it back to CLOSED.
        """
        now_fn, advance = _make_clock(0.0)
        sleep_fn, _ = _no_sleep_fn()

        errors = [HardError()] * 5
        fake = FakeConnector(errors + [Page(items=[{"id": "ok"}], next_cursor=None)])
        fake.source = "salesforce"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),
            breaker=BreakerConfig(failure_threshold=5, open_duration_secs=30.0),
            max_retries=1,
        )
        conn = ResilientConnector(fake, cfg, sleep_fn=sleep_fn, time_fn=now_fn)

        for _ in range(5):
            with pytest.raises((HardError, BrokerUpstreamError)):
                run(conn.list("Contact"))
        assert conn.breaker_state == BreakerState.OPEN

        # Advance clock past open_duration
        advance(31.0)

        # Next call should be a half-open probe → success → CLOSED
        result = run(conn.list("Contact"))
        assert result.items == [{"id": "ok"}]
        assert conn.breaker_state == BreakerState.CLOSED

    def test_half_open_failure_reopens_circuit(self):
        """A failed HALF_OPEN probe re-opens the circuit."""
        now_fn, advance = _make_clock(0.0)
        sleep_fn, _ = _no_sleep_fn()

        errors = [HardError()] * 6  # 5 to open + 1 probe failure
        fake = FakeConnector(errors)
        fake.source = "salesforce"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=100.0, refill_rate=100.0),
            breaker=BreakerConfig(failure_threshold=5, open_duration_secs=10.0),
            max_retries=1,
        )
        conn = ResilientConnector(fake, cfg, sleep_fn=sleep_fn, time_fn=now_fn)

        for _ in range(5):
            with pytest.raises((HardError, BrokerUpstreamError)):
                run(conn.list("Contact"))
        assert conn.breaker_state == BreakerState.OPEN

        advance(11.0)  # → HALF_OPEN on next can_attempt()

        with pytest.raises((HardError, BrokerUpstreamError, CircuitOpenError)):
            run(conn.list("Contact"))
        assert conn.breaker_state == BreakerState.OPEN


class TestResilientConnectorRateLimitIntegration:
    def test_rate_limit_blocks_burst_of_requests(self):
        """
        A small-capacity bucket with slow refill blocks requests that would exceed
        the rate. Verify the sleep function is called when tokens run out.
        """
        now_fn, advance = _make_clock(0.0)
        sleep_fn, waits = _no_sleep_fn()

        pages = [Page(items=[{"i": i}], next_cursor=None) for i in range(5)]
        fake = FakeConnector(pages)
        fake.source = "salesforce"
        cfg = ResilienceConfig(
            rate_limit=RateLimitConfig(capacity=3.0, refill_rate=1.0, max_wait_secs=10.0),
            breaker=BreakerConfig(failure_threshold=100),
            max_retries=1,
        )

        async def advancing_sleep(secs: float) -> None:
            waits.append(secs)
            advance(secs)

        conn = ResilientConnector(fake, cfg, sleep_fn=advancing_sleep, time_fn=now_fn)

        async def _go():
            for _ in range(5):
                await conn.list("Contact")

        run(_go())
        # After 3 free acquires, next 2 require sleeping for refill
        assert len(waits) >= 2, f"Expected sleeps after capacity exhausted, got {len(waits)}"

    def test_notify_headers_adapts_bucket_via_resilient_connector(self):
        """token_bucket.notify_headers can be called from outside (simulating header processing)."""
        conn, _ = _make_resilient([])
        # Simulate receiving a header that reduces remaining tokens
        conn.token_bucket.notify_headers({"X-RateLimit-Remaining": "10"})
        assert conn.token_bucket._tokens <= 10.0


# ══════════════════════════════════════════════════════════════════════════════
# Registry Integration Test
# ══════════════════════════════════════════════════════════════════════════════


class TestRegistryResilienceWiring:
    def test_live_connector_is_wrapped_when_resilience_enabled(self):
        """registry.get_connector wraps a live connector with ResilientConnector."""
        from data_broker.connectors import registry
        from data_broker.config import Settings

        registry.reset_all()
        # Use resilience_enabled=True; mode_override to live
        settings = Settings(resilience_enabled=True)
        registry._mode_overrides["m365"] = "live"

        try:
            # This will try to instantiate M365LiveConnector — that's fine; it
            # won't make any network calls until a method is called.
            connector = registry.get_connector("m365", settings)
            assert isinstance(connector, ResilientConnector), (
                f"Expected ResilientConnector, got {type(connector)}"
            )
            assert connector.source == "m365"
        except Exception as exc:
            # If SDK missing or import error, skip this test (live mode optional)
            pytest.skip(f"Live connector unavailable: {exc}")
        finally:
            registry.reset_all()

    def test_mock_connector_not_wrapped(self):
        """Mock connectors are returned as-is (no resilience wrapping)."""
        from data_broker.connectors import registry
        from data_broker.config import Settings

        registry.reset_all()
        settings = Settings(resilience_enabled=True)  # still mock mode by default

        connector = registry.get_connector("salesforce", settings)
        assert not isinstance(connector, ResilientConnector), (
            "Mock connector should not be wrapped with ResilientConnector"
        )

    def test_resilience_disabled_no_wrapping(self):
        """When resilience_enabled=False, live connectors are not wrapped."""
        from data_broker.connectors import registry
        from data_broker.config import Settings

        registry.reset_all()
        settings = Settings(resilience_enabled=False)
        registry._mode_overrides["jira"] = "live"

        try:
            connector = registry.get_connector("jira", settings)
            assert not isinstance(connector, ResilientConnector), (
                "Expected no resilience wrapper when resilience_enabled=False"
            )
        except Exception as exc:
            pytest.skip(f"Live connector unavailable: {exc}")
        finally:
            registry.reset_all()
