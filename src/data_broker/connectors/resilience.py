"""
Connector Runtime Resilience Layer — ADR-007 B1 + B2.

B1  Outbound dynamic throttling: async per-source token-bucket limiter.
    - Seeded from source-specific published limits (research-05 / ADR-007 §1).
    - Dynamically adapts to provider headers (X-RateLimit-Remaining, Retry-After,
      X-Salesforce-Limit-Info).
    - HTTP 429: drain bucket + honour Retry-After; empty bucket WAITS (bounded).

B2  Circuit breaker + retry + cached fallback.
    - Per-source CLOSED/OPEN/HALF_OPEN state machine (ADR-007 §4).
    - Retry with exponential back-off + jitter on transient/429.
    - OPEN → serves cached canonical-store entities (Contact / Interaction) from DB.

Wiring: ResilientConnector wraps any live SourceConnector.
        registry.get_connector() applies it automatically in live mode.
        Mock mode is NOT wrapped (mocks are fast, deterministic, no quotas).
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from data_broker.connectors.base import DeleteResult, Page, Subscription

logger = logging.getLogger(__name__)

# ── Exceptions ─────────────────────────────────────────────────────────────────


class CircuitOpenError(Exception):
    """Raised when circuit is OPEN and no cached fallback is available."""

    def __init__(self, source: str) -> None:
        super().__init__(f"Circuit breaker OPEN for source {source!r} — no cached fallback")
        self.source = source


class BrokerUpstreamError(Exception):
    """Upstream source call failed after exhausting retries."""

    def __init__(self, msg: str, *, retryable: bool = False) -> None:
        super().__init__(msg)
        self.retryable = retryable


# ── Token Bucket (B1) ──────────────────────────────────────────────────────────


@dataclass
class RateLimitConfig:
    """Per-source token-bucket parameters."""

    capacity: float = 100.0  # max tokens (burst ceiling)
    refill_rate: float = 5.0  # tokens / second
    max_wait_secs: float = 60.0  # give up if queue would wait longer
    max_queue: int = 100  # bounded in-flight waiter count


class TokenBucket:
    """
    Async token-bucket rate limiter.

    Refills continuously at ``refill_rate`` tokens/sec up to ``capacity``.
    ``acquire()`` blocks until tokens are available; raises if the wait
    would exceed ``max_wait_secs`` or the queue depth exceeds ``max_queue``.

    ``notify_headers()`` and ``notify_429()`` are synchronous and adjust
    the bucket state based on provider response headers (safe under GIL —
    only simple float assignments; the async lock in ``acquire()`` protects
    the check-and-deduct).

    Parameters
    ----------
    config:
        Bucket capacity / refill rate.
    time_fn:
        ``() -> float`` returning monotonic seconds (injectable for tests).
    sleep_fn:
        ``async (secs: float) -> None`` (injectable for tests).
    """

    def __init__(
        self,
        config: RateLimitConfig,
        *,
        time_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._cfg = config
        self._time_fn = time_fn or time.monotonic
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._tokens: float = config.capacity
        self._last_refill: float = self._time_fn()
        self._lock = asyncio.Lock()
        self._pending: int = 0
        self._forced_wait_until: float = 0.0  # monotonic; set by 429 / Retry-After

    # ── Public API ─────────────────────────────────────────────────────────────

    async def acquire(self, n: float = 1.0) -> None:
        """Consume *n* tokens, waiting (and retrying) if the bucket is low."""
        if self._pending >= self._cfg.max_queue:
            raise BrokerUpstreamError(
                f"Outbound rate-limit queue full ({self._cfg.max_queue} pending) "
                f"for source bucket",
                retryable=True,
            )
        self._pending += 1
        try:
            waited: float = 0.0
            while True:
                # First drain any forced Retry-After wait.
                now = self._time_fn()
                remaining_forced = self._forced_wait_until - now
                if remaining_forced > 0:
                    if waited + remaining_forced > self._cfg.max_wait_secs:
                        raise BrokerUpstreamError(
                            f"Rate-limit forced wait {remaining_forced:.1f}s would exceed "
                            f"max_wait_secs={self._cfg.max_wait_secs}",
                            retryable=True,
                        )
                    await self._sleep_fn(remaining_forced)
                    waited += remaining_forced
                    continue  # recheck after forced wait

                async with self._lock:
                    self._refill()
                    if self._tokens >= n:
                        self._tokens -= n
                        return
                    deficit = n - self._tokens
                    token_wait = deficit / max(self._cfg.refill_rate, 1e-9)

                if waited + token_wait > self._cfg.max_wait_secs:
                    raise BrokerUpstreamError(
                        f"Rate-limit token wait {token_wait:.1f}s would exceed "
                        f"max_wait_secs={self._cfg.max_wait_secs}",
                        retryable=True,
                    )
                await self._sleep_fn(token_wait)
                waited += token_wait
        finally:
            self._pending -= 1

    def notify_429(self, retry_after_secs: float | None = None) -> None:
        """
        Called on HTTP 429 response. Drains the bucket and sets a forced-wait
        period so the next ``acquire()`` pauses before hitting the source again.
        """
        self._tokens = 0.0
        if retry_after_secs is not None and retry_after_secs > 0:
            deadline = self._time_fn() + retry_after_secs
            if deadline > self._forced_wait_until:
                self._forced_wait_until = deadline

    def notify_headers(self, headers: dict[str, str]) -> None:
        """
        Adapt bucket from provider rate-limit response headers.

        Supports:
        - ``X-RateLimit-Remaining`` / ``X-Ratelimit-Remaining`` (Genesys, Jira)
        - ``X-Salesforce-Limit-Info: api-usage=N/M``
        - ``Retry-After`` (any source)
        - ``x-ms-throttle-scope`` (Graph — logged only)
        """
        # ── Genesys / Jira style ───────────────────────────────────────────────
        for hdr in ("X-RateLimit-Remaining", "X-Ratelimit-Remaining", "x-ratelimit-remaining"):
            val = headers.get(hdr)
            if val is not None:
                try:
                    remaining = float(val)
                    # Shrink emission if < 20% of capacity remaining (ADR-007 §1 Genesys)
                    threshold = self._cfg.capacity * 0.2
                    if remaining < threshold:
                        # Clamp current tokens to remaining to avoid over-spending
                        self._tokens = min(self._tokens, max(remaining, 0.0))
                        logger.debug(
                            "rate-limit header: remaining=%s < 20%% capacity — tokens clamped",
                            remaining,
                        )
                except ValueError:
                    pass
                break

        # ── Salesforce: X-Salesforce-Limit-Info: api-usage=N/M ────────────────
        sf_info = headers.get("X-Salesforce-Limit-Info", "")
        if "api-usage=" in sf_info:
            try:
                usage_part = sf_info.split("api-usage=")[1].split(";")[0].split(",")[0]
                used_s, max_s = usage_part.split("/")
                remaining = float(max_s) - float(used_s)
                # Set ceiling to 80% of remaining (ADR-007 §1 Salesforce)
                safe_ceiling = max(remaining * 0.8, 10.0)
                self._cfg.capacity = safe_ceiling
                self._tokens = min(self._tokens, safe_ceiling)
                logger.debug(
                    "SF api-usage header: remaining=%.0f → capacity=%.0f",
                    remaining,
                    safe_ceiling,
                )
            except (ValueError, IndexError):
                pass

        # ── Retry-After (any source) ───────────────────────────────────────────
        ra = headers.get("Retry-After") or headers.get("retry-after")
        if ra is not None:
            try:
                self.notify_429(float(ra))
            except ValueError:
                pass

        # ── Graph throttle hint (informational) ────────────────────────────────
        scope = headers.get("x-ms-throttle-scope") or headers.get("X-Ms-Throttle-Scope")
        if scope:
            logger.info("Graph throttle scope hint: %s", scope)

    def _refill(self) -> None:
        """Add tokens based on elapsed time. Called while holding ``_lock``."""
        now = self._time_fn()
        elapsed = now - self._last_refill
        if elapsed > 0:
            self._tokens = min(
                self._cfg.capacity,
                self._tokens + elapsed * self._cfg.refill_rate,
            )
            self._last_refill = now


# ── Circuit Breaker (B2) ───────────────────────────────────────────────────────


class BreakerState(Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass
class BreakerConfig:
    failure_threshold: int = 5  # consecutive failures before OPEN (ADR-007 §4)
    open_duration_secs: float = 30.0  # time before half-open probe (ADR-007 §4)


class CircuitBreaker:
    """
    Per-source three-state circuit breaker.

    States (ADR-007 §4):
    - CLOSED   normal operation
    - OPEN     blocks all calls; transitions to HALF_OPEN after open_duration_secs
    - HALF_OPEN  allows one probe; CLOSED on success, OPEN on failure

    Parameters
    ----------
    config:
        Failure threshold + open duration.
    time_fn:
        ``() -> float`` returning monotonic seconds (injectable for tests).
    """

    def __init__(
        self,
        config: BreakerConfig | None = None,
        *,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self._cfg = config or BreakerConfig()
        self._time_fn = time_fn or time.monotonic
        self._state = BreakerState.CLOSED
        self._consecutive_failures: int = 0
        self._opened_at: float | None = None

    # ── Public API ─────────────────────────────────────────────────────────────

    def can_attempt(self) -> bool:
        """Return True if the circuit allows an attempt."""
        if self._state == BreakerState.CLOSED:
            return True
        if self._state == BreakerState.OPEN:
            now = self._time_fn()
            if self._opened_at is not None and (now - self._opened_at) >= self._cfg.open_duration_secs:
                self._state = BreakerState.HALF_OPEN
                logger.info("circuit HALF_OPEN — probe attempt allowed")
                return True
            return False
        # HALF_OPEN: allow the one probe
        return True

    def record_success(self) -> None:
        """Record a successful call; resets to CLOSED."""
        if self._state != BreakerState.CLOSED:
            logger.info("circuit CLOSED after successful probe")
        self._state = BreakerState.CLOSED
        self._consecutive_failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        """Record a failed call; may transition to OPEN."""
        if self._state == BreakerState.HALF_OPEN:
            # Probe failed → back to OPEN
            self._state = BreakerState.OPEN
            self._opened_at = self._time_fn()
            logger.warning("circuit OPEN after failed half-open probe")
            return

        self._consecutive_failures += 1
        if self._consecutive_failures >= self._cfg.failure_threshold:
            self._state = BreakerState.OPEN
            self._opened_at = self._time_fn()
            logger.warning(
                "circuit OPEN after %d consecutive failures",
                self._consecutive_failures,
            )

    @property
    def state(self) -> BreakerState:
        return self._state

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures


# ── Resilience Config ──────────────────────────────────────────────────────────


@dataclass
class ResilienceConfig:
    """Combined rate-limit + breaker + retry config for one source."""

    rate_limit: RateLimitConfig = field(default_factory=RateLimitConfig)
    breaker: BreakerConfig = field(default_factory=BreakerConfig)
    max_retries: int = 5  # ADR-007 §3 — max 5 attempts
    base_delay_secs: float = 2.0  # ADR-007 §3 — exponential base
    max_delay_secs: float = 120.0  # ADR-007 §3 — cap at 120s
    jitter_factor: float = 0.25  # ±25% jitter (ADR-007 §3)


# Per-source defaults from ADR-007 §1 + research-05
SOURCE_DEFAULTS: dict[str, ResilienceConfig] = {
    # Salesforce: org-wide daily pool ~100K (Enterprise); conservative refill
    "salesforce": ResilienceConfig(
        rate_limit=RateLimitConfig(capacity=500.0, refill_rate=1.5),
    ),
    # Genesys: 300 req/min per client-credentials token → 5/s
    "genesys": ResilienceConfig(
        rate_limit=RateLimitConfig(capacity=300.0, refill_rate=5.0),
    ),
    # Jira: burst-based; reads generous, writes lower
    "jira": ResilienceConfig(
        rate_limit=RateLimitConfig(capacity=200.0, refill_rate=3.0),
    ),
    # Graph: per-app-per-tenant; conservative
    "m365": ResilienceConfig(
        rate_limit=RateLimitConfig(capacity=100.0, refill_rate=2.0),
    ),
}


# ── Transient-error helpers ────────────────────────────────────────────────────

_TRANSIENT_STATUSES = frozenset({429, 502, 503, 504})


def _is_transient(exc: Exception) -> bool:
    """Return True if the exception represents a retryable transient error."""
    # httpx HTTPStatusError
    try:
        import httpx  # noqa: PLC0415

        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code in _TRANSIENT_STATUSES
        if isinstance(exc, (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError)):
            return True
    except ImportError:
        pass
    # Test / custom exception with status_code attribute
    sc = getattr(exc, "status_code", None)
    if sc is not None:
        return int(sc) in _TRANSIENT_STATUSES
    if isinstance(exc, BrokerUpstreamError):
        return exc.retryable
    # Network errors
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    return False


def _extract_retry_after(exc: Exception) -> float | None:
    """Return Retry-After seconds from a 429 exception, or None."""
    try:
        import httpx  # noqa: PLC0415

        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
            ra = exc.response.headers.get("Retry-After")
            if ra:
                try:
                    return float(ra)
                except ValueError:
                    pass
    except ImportError:
        pass
    ra = getattr(exc, "retry_after", None)
    if ra is not None:
        try:
            return float(ra)
        except (TypeError, ValueError):
            pass
    return None


def _extract_status(exc: Exception) -> int | str:
    """Extract HTTP status code from an exception (for logging)."""
    try:
        import httpx  # noqa: PLC0415

        if isinstance(exc, httpx.HTTPStatusError):
            return exc.response.status_code
    except ImportError:
        pass
    return getattr(exc, "status_code", "unknown")


# ── Resilient Connector Wrapper ────────────────────────────────────────────────


class ResilientConnector:
    """
    Wraps a live SourceConnector with B1 rate limiting and B2 circuit breaking.

    Applied to ``list`` / ``get`` / ``query`` / ``bulk_export``.
    ``subscribe`` is passed through without rate limiting (push channels are
    not quota-bounded in the same way).

    Parameters
    ----------
    inner:
        A live SourceConnector instance (SalesforceLiveConnector, etc.).
    config:
        Per-source ResilienceConfig; falls back to SOURCE_DEFAULTS.
    db_session_factory:
        Callable returning a context-manager SQLAlchemy session.
        Used for cached fallback when circuit is OPEN.
        If None, the wrapper lazily imports ``get_session_factory`` at fallback time.
    time_fn, sleep_fn:
        Injectable for deterministic unit tests.
    """

    def __init__(
        self,
        inner: Any,
        config: ResilienceConfig | None = None,
        *,
        db_session_factory: Any = None,
        time_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.source: str = inner.source
        self._inner = inner
        cfg = config or SOURCE_DEFAULTS.get(inner.source, ResilienceConfig())
        self._cfg = cfg
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._bucket = TokenBucket(cfg.rate_limit, time_fn=time_fn, sleep_fn=self._sleep_fn)
        self._breaker = CircuitBreaker(cfg.breaker, time_fn=time_fn)
        self._db_session_factory = db_session_factory

    # ── Introspection ──────────────────────────────────────────────────────────

    @property
    def breaker_state(self) -> BreakerState:
        return self._breaker.state

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        return self._breaker

    @property
    def token_bucket(self) -> TokenBucket:
        return self._bucket

    # ── SourceConnector interface ──────────────────────────────────────────────

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,  # noqa: A002
        since: datetime | None = None,
    ) -> Page:
        async def _call() -> Page:
            return await self._inner.list(resource, cursor=cursor, filter=filter, since=since)

        return await self._call_with_resilience(
            _call,
            fallback_fn=self._make_list_fallback(resource),
        )

    async def get(self, resource: str, id: str) -> dict[str, Any]:  # noqa: A002
        async def _call() -> dict[str, Any]:
            return await self._inner.get(resource, id)

        return await self._call_with_resilience(
            _call,
            fallback_fn=self._make_get_fallback(resource, id),
        )

    async def query(self, resource: str, native_query: str) -> Page:
        async def _call() -> Page:
            return await self._inner.query(resource, native_query)

        return await self._call_with_resilience(
            _call,
            fallback_fn=self._make_list_fallback(resource),
        )

    async def bulk_export(self, resource: str, filter: dict) -> str:  # noqa: A002
        async def _call() -> str:
            return await self._inner.bulk_export(resource, filter)

        # No cached fallback for bulk export — raise CircuitOpenError on OPEN
        return await self._call_with_resilience(_call, fallback_fn=None)

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        # Subscribe (push channel setup) passes through without resilience wrapping
        return await self._inner.subscribe(resource, events, handler)

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """B5: Pass-through deletion to the inner connector (best-effort, no resilience wrapping)."""
        if not hasattr(self._inner, "delete"):
            return DeleteResult(source=getattr(self._inner, "source", "unknown"), resource=resource, external_id=external_id, ok=False, detail="delete_not_implemented")
        return await self._inner.delete(resource, external_id)

    # ── Core resilience orchestration ──────────────────────────────────────────

    async def _call_with_resilience(
        self,
        coro_fn: Callable[[], Awaitable[Any]],
        fallback_fn: Callable[[], Awaitable[Any]] | None,
    ) -> Any:
        """
        Resilience pipeline:
        1. Circuit-breaker gate — OPEN → serve fallback
        2. Acquire rate-limit token
        3. Retry loop (max_retries) with exponential back-off + jitter on transient errors
        4. Record CB success / failure
        5. On last-retry failure that opens the CB → serve fallback
        """
        # ── 1. Circuit breaker gate ────────────────────────────────────────────
        if not self._breaker.can_attempt():
            logger.warning(
                "outbound.circuit_open source=%r — serving cached fallback", self.source
            )
            if fallback_fn is not None:
                return await fallback_fn()
            raise CircuitOpenError(self.source)

        # ── 2. Rate limit token ────────────────────────────────────────────────
        await self._bucket.acquire()

        # ── 3. Retry loop ──────────────────────────────────────────────────────
        for attempt in range(1, self._cfg.max_retries + 1):
            try:
                result = await coro_fn()
                self._breaker.record_success()
                return result

            except Exception as exc:
                if not _is_transient(exc):
                    # Non-transient: record failure immediately, do not retry
                    self._breaker.record_failure()
                    raise

                # Transient error (429, 502, 503, timeout, ...)
                retry_after = _extract_retry_after(exc)
                if retry_after is not None:
                    self._bucket.notify_429(retry_after)
                    wait = retry_after + random.uniform(0.0, 0.1)
                else:
                    # Exponential back-off + jitter
                    base = self._cfg.base_delay_secs * (2.0 ** (attempt - 1))
                    capped = min(base, self._cfg.max_delay_secs)
                    jitter = capped * self._cfg.jitter_factor
                    wait = capped + random.uniform(-jitter, jitter)
                    wait = max(wait, 0.0)

                logger.warning(
                    "outbound.retry source=%r attempt=%d/%d wait_ms=%d http_status=%s",
                    self.source,
                    attempt,
                    self._cfg.max_retries,
                    int(wait * 1000),
                    _extract_status(exc),
                )

                if attempt < self._cfg.max_retries:
                    await self._sleep_fn(wait)
                else:
                    # Final attempt failed
                    self._breaker.record_failure()
                    # If CB just opened, serve cached fallback
                    if not self._breaker.can_attempt() and fallback_fn is not None:
                        logger.warning(
                            "outbound.circuit_open source=%r after %d retries — cached fallback",
                            self.source,
                            self._cfg.max_retries,
                        )
                        return await fallback_fn()
                    raise BrokerUpstreamError(
                        f"Upstream {self.source!r} failed after {self._cfg.max_retries} retries: {exc}",
                        retryable=True,
                    ) from exc

        # Should not reach here
        raise BrokerUpstreamError("Exhausted retry loop", retryable=True)

    # ── Cached DB fallback helpers ─────────────────────────────────────────────

    def _get_session_factory(self) -> Any:
        if self._db_session_factory is not None:
            return self._db_session_factory
        from data_broker.database import get_session_factory  # noqa: PLC0415

        return get_session_factory()

    def _make_list_fallback(self, resource: str) -> Callable[[], Awaitable[Page]]:
        """Return a fallback coroutine that queries the canonical store for this source."""

        async def _fallback() -> Page:
            try:
                factory = self._get_session_factory()
                from data_broker.models.db import Contact, Interaction  # noqa: PLC0415

                with factory() as db:
                    items: list[dict[str, Any]] = []
                    resource_lower = resource.lower()
                    if resource_lower in (
                        "contact",
                        "contacts",
                        "account",
                        "accounts",
                        "lead",
                        "leads",
                    ):
                        rows = (
                            db.query(Contact)
                            .filter(
                                Contact.source == self.source,
                                Contact.tombstoned == False,  # noqa: E712
                            )
                            .limit(200)
                            .all()
                        )
                        items = [
                            {
                                "id": r.id,
                                "source": r.source,
                                "external_ids": r.external_ids,
                                **(r.extensions or {}),
                            }
                            for r in rows
                        ]
                    elif resource_lower in (
                        "interaction",
                        "interactions",
                        "conversation",
                        "conversations",
                    ):
                        rows = (
                            db.query(Interaction)
                            .filter(
                                Interaction.source == self.source,
                                Interaction.tombstoned == False,  # noqa: E712
                            )
                            .limit(200)
                            .all()
                        )
                        items = [
                            {
                                "id": r.id,
                                "source": r.source,
                                "external_ids": r.external_ids,
                                **(r.extensions or {}),
                            }
                            for r in rows
                        ]
                    logger.info(
                        "cached fallback list source=%r resource=%r returned %d items",
                        self.source,
                        resource,
                        len(items),
                    )
                    return Page(items=items, next_cursor=None, total=len(items))
            except Exception as exc:
                logger.error(
                    "cached list fallback failed for source=%r resource=%r: %s",
                    self.source,
                    resource,
                    exc,
                )
                raise CircuitOpenError(self.source) from exc

        return _fallback

    def _make_get_fallback(
        self, resource: str, entity_id: str
    ) -> Callable[[], Awaitable[dict[str, Any]]]:
        """Return a fallback coroutine that looks up a single entity from the canonical store."""

        async def _fallback() -> dict[str, Any]:
            try:
                factory = self._get_session_factory()
                from data_broker.models.db import Contact  # noqa: PLC0415

                with factory() as db:
                    # Search by broker ID first, then by external_ids values
                    rows = (
                        db.query(Contact)
                        .filter(
                            Contact.source == self.source,
                            Contact.tombstoned == False,  # noqa: E712
                        )
                        .all()
                    )
                    for row in rows:
                        if row.id == entity_id:
                            return {
                                "id": row.id,
                                "source": row.source,
                                "external_ids": row.external_ids,
                                **(row.extensions or {}),
                            }
                        if entity_id in (row.external_ids or {}).values():
                            return {
                                "id": row.id,
                                "source": row.source,
                                "external_ids": row.external_ids,
                                **(row.extensions or {}),
                            }
                    logger.info(
                        "cached get fallback source=%r resource=%r id=%r — not found",
                        self.source,
                        resource,
                        entity_id,
                    )
                    return {}
            except Exception as exc:
                logger.error(
                    "cached get fallback failed for source=%r resource=%r id=%r: %s",
                    self.source,
                    resource,
                    entity_id,
                    exc,
                )
                raise CircuitOpenError(self.source) from exc

        return _fallback
