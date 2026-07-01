# ADR-007 — Outbound Throttling and Resilience

**Status:** Accepted (Design) · **Date:** 2026-06-30
**Implements:** ADR-005 Connector Runtime Layer; gap items B1, B2, C2, C7
**Refs:** research Theme 5 & 7; GAP-ANALYSIS §2 B1/B2; ADR-001 §Compute; ADR-005 §Resilience

---

## Context

ADR-005 specifies that the Connector Runtime Layer owns rate-limiting, retry/backoff, and circuit
breaking. GAP-ANALYSIS B1 and B2 document that the prototype has **none of these implemented**:
`base.py` docstrings claim retry and circuit-breaker behaviour but neither is present in code.

Each upstream source has distinct throttling semantics:

| Source | Limit semantics |
|--------|----------------|
| **Salesforce** | Per-org daily API calls (Edition-dependent); `/limits` REST resource returns `Max`/`Remaining` per limit type; `X-Salesforce-Limit-Info` header on every response |
| **Genesys Cloud** | 300 req/min per client-credentials token; org-wide daily limit; new graduated page-size-based limits on `/analytics` and `/conversations` endpoints; `X-RateLimit-Remaining`, `Retry-After` headers on 429 |
| **Jira Cloud** | Burst rate limit per tenant per REST endpoint; `Retry-After` header on 429; no published per-tenant quota (contact-support only); reads more generous than writes |
| **Microsoft Graph** | Per-app-per-tenant throttling; app-level service limits; `Retry-After` on 429; `x-ms-throttle-scope` hints |

Multi-layer throttling is required at three points: APIM edge (consumer-facing), broker internal
services, and the connector Runtime Layer (source-facing). These layers operate independently but
must not compound — e.g. an APIM backpressure burst must not also saturate a Genesys token bucket.

The C2 gap requires real change-data-capture subscriptions (SF Pub/Sub API, Genesys Notifications,
Jira webhooks, Graph delta/change-notifications) with a delta-sweep backstop for silent expiry. All
four `subscribe()` stubs must be replaced in production; the sweeper is the safety net.

---

## Decision

### 1. Dynamic per-source token buckets (Runtime Layer)

The Runtime Layer maintains one **token bucket** per source. Bucket capacity and refill rate are
seeded from the source's published limits but are dynamically **adjusted** at runtime:

- **Salesforce**: poll `/limits` every 10 min; set bucket ceiling to `min(orgMax, remaining * 0.8)`
  so the broker never consumes the last 20% of the org's daily quota. Parse
  `X-Salesforce-Limit-Info: api-usage=NNN/MMM` on every response for low-latency updates.
- **Genesys**: interpret `X-RateLimit-Remaining` and `X-RateLimit-Reset` headers on every 200/429;
  shrink emission rate when remaining < 60 (20% of 300/min). For analytics/conversations endpoints
  with page-size-based limits, enforce a **maximum page size of 100** per request.
- **Jira**: interpret `X-Ratelimit-Remaining` and `Retry-After`; implement per-endpoint
  sub-buckets for write operations (lower ceiling) vs. reads.
- **Graph**: honour `Retry-After`; separate buckets per resource type (Users, Mail, Calendar).

Bucket state is stored in Redis (key: `ratelimit:{source}:{scope}`) and shared across all
Container Apps ingest-worker instances so horizontal scaling does not multiply requests.

### 2. Multi-layer rate limiting

```
Consumer request
  └─ APIM edge policy: per-consumer quota + rate-limit (429 + Retry-After to consumer)
       └─ Broker API / worker: internal token bucket per domain operation
            └─ Connector Runtime: per-source token bucket (dynamic, Redis-backed)
                 └─ Source API
```

APIM policies enforce consumer-facing limits; the internal broker layer acts as a buffer absorbing
bursts before they reach connectors; the Runtime Layer enforces source limits independently so that
a badly-behaved internal service cannot exhaust an upstream quota.

### 3. Retry and backoff

On a 429 or 503 from any source:

1. Check `Retry-After` header; if present, sleep **exactly** that duration plus 100 ms jitter.
2. If absent, apply exponential backoff: base 2 s, multiplier 2×, cap 120 s, jitter ±25%.
3. Maximum 5 attempts per request before returning a `BrokerUpstreamError(retryable=True)`.
4. Log each retry with `source`, `attempt`, `wait_ms`, `http_status` at WARN level, emitting
   the `outbound.retry` OpenTelemetry counter metric.

### 4. Circuit breaker (per source)

Each source has an independent circuit breaker with three states:

| State | Trigger | Behaviour |
|-------|---------|-----------|
| CLOSED | — | normal operation |
| OPEN | ≥5 consecutive errors OR error rate > 50% in a 60 s window | block all calls; return from cache or raise `CircuitOpenError` |
| HALF-OPEN | after 30 s in OPEN | allow one probe request; CLOSED on success, OPEN on failure |

Circuit state is stored in Redis (`circuit:{source}:state`) and shared across workers.
On OPEN, the connector serves **cached data from the canonical store** (stale-while-revalidate up
to the entity TTL defined in ADR-008); if no cache entry exists, the API returns 503 with
`X-Broker-Source-Circuit: open` to allow smart consumers to degrade gracefully.

### 5. CDC ingestion + delta-sweep backstop

Production connectors implement `subscribe()` using source-native push channels:

| Source | Push mechanism | Expiry / renewal |
|--------|---------------|-----------------|
| Salesforce | Pub/Sub API (gRPC + Avro); `change-data-capture` event channels | indefinite; reconnect on INVALID_REPLAY_ID |
| Genesys Cloud | Notifications API (WebSocket); topic per entity type | re-subscribe on 4001 close code |
| Jira | Webhooks (HTTPS POST to broker ingress path, registered via REST API) | 30-day auto-expiry; broker re-registers at T-3 days |
| Microsoft Graph | Change notifications (REST subscription + resource URL); delta query for catch-up | 3-day expiry; broker renews at T-6 h; delta link as long-lived cursor |

The **delta-sweep backstop** is a scheduled job (cron: `*/30 * * * *`) that queries each source
for changes since the last seen cursor and reconciles against the canonical store. It ensures no
event is permanently missed if a subscription lapses silently. Sweep frequency is configurable
per source; the cursor is persisted in PostgreSQL (`connector_cursors` table, not ephemeral Redis).

---

## What Tranche B (B1/B2) implements vs. what this ADR designs for production

| Capability | Tranche B prototype | This ADR (production target) |
|------------|--------------------|-----------------------------|
| Outbound rate limiting | None (B1 gap) | Dynamic per-source token buckets, Redis-shared |
| Circuit breaker | None (B2 gap) | Per-source CB with cached fallback |
| Retry/backoff | Docstring claim only | Configurable exponential + Retry-After |
| `subscribe()` | All stubs | Real Pub/Sub / Notifications / Webhook / Graph delta |
| Delta sweep | Not present | 30-min cron, cursor in PostgreSQL |
| Salesforce Limits API | Not called | Polled every 10 min; adjusts bucket ceiling |
| Genesys page-size limits | Not respected | Max 100 per analytics request |

---

## Consequences

- **+** Broker cannot exhaust source quotas regardless of consumer burst patterns.
- **+** CDC reduces ingest latency from poll-interval (minutes) to near-real-time (seconds).
- **+** Circuit breaker prevents cascading failures; cached fallback maintains read availability
  during source outages.
- **−** Redis is now a runtime dependency for rate-limit and circuit state; Redis failure degrades
  to conservative per-instance buckets (safe but uncoordinated).
- **−** Each source's `subscribe()` implementation requires source-specific SDK/protocol knowledge
  (gRPC Avro for SF, WebSocket for Genesys, HTTPS for Jira, REST subscription for Graph).
- **−** Jira and Graph subscription renewal requires the broker to expose a publicly reachable
  HTTPS callback path; in the VNet topology (ADR-001) this requires an APIM inbound route for
  webhook delivery, with HMAC signature validation.

## Alternatives considered

1. **Single global retry wrapper** — simpler, but cannot express per-source limits or serve
   cached data on circuit open.
2. **No CDC; polling only** — eliminates subscription complexity, but polling frequency is bounded
   by source rate limits; near-real-time requirements (interaction events) cannot be met.
3. **Outsource to Azure API Management backend circuit breaker** — APIM Premium supports backend
   circuit breaking for *inbound* consumer calls; it does not govern *outbound* connector calls
   where source-specific knowledge is required. Complementary, not a replacement.

## References

- Research doc §"Multi-Layered Rate Limiting" and §"Genesys Cloud integration patterns"
- Salesforce REST API Limits resource: `GET /services/data/vXX.0/limits`
- Genesys Cloud API Rate Limiting: developer.genesys.cloud/api/rest/rate_limits
- Graph change notifications subscription lifecycle: learn.microsoft.com/graph/api/resources/subscription
- ADR-001 §Compute; ADR-005 §Resilience; GAP-ANALYSIS B1, B2, C2, C7
