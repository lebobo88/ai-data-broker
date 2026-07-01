# ADR-009 — Caching Architecture and Dual-Path Hot/Cold Design

**Status:** Accepted (Design) · **Date:** 2026-06-30
**Implements:** ADR-001 §Read plane; gap items C1, C2
**Refs:** research §"Caching Strategies"; §"Event-Driven and Dual-Path Integration"; GAP-ANALYSIS C1, C2; ADR-001; ADR-007

---

## Context

ADR-001 establishes a canonical materialized store (PostgreSQL + Redis) for the read plane, with
the explicit goal that "cross-source reads are served from this store — no live federation
hammering source rate limits." The current prototype does not implement this separation: every
read ultimately fans out to source connectors through mocked calls.

The external research (§"Dual-Path Design for Rate Limits") formalises a **hot/cold** split: all
raw events are persisted internally (hot store); source SaaS APIs are called only for anomalies,
summaries, or fields that cannot be materialized. This is the production pattern that operationalises
ADR-001's read plane intent.

Three caching tiers are required:
1. **APIM response cache** — short-TTL HTTP-level caching at the edge.
2. **Domain cache** — normalized canonical entities in PostgreSQL (primary) and Redis (hot reads).
3. **Analytical / materialized views** — pre-aggregated query results for reporting and AI consumers.

Cache invalidation is event-driven via the ChangeEvent bus (ADR-001 §Change plane).

---

## Decision

### 1. Dual-path architecture

```mermaid
flowchart LR
    subgraph Sources
        SF[Salesforce]
        GC[Genesys Cloud]
        JR[Jira]
        MS[M365/Graph]
    end

    subgraph HotPath["Hot Path (CDC → Internal Store)"]
        CDC[CDC Subscription\nPub/Sub · Notifications\nWebhooks · Graph Delta]
        NORM[Normalization Layer]
        PG[(PostgreSQL\nCanonical Store)]
        RD[(Redis\nHot Entity Cache)]
        SB[[Service Bus\nChangeEvent topics]]
    end

    subgraph ColdPath["Cold Path (On-Demand via Connector)"]
        RT[Connector Runtime\ntoken bucket · CB · retry]
        LIVE[Live Source Call\nanomaly · summary\n volatile field]
    end

    subgraph Consumers
        API[Broker API]
        ANA[Analytics / AI]
    end

    Sources --> CDC --> NORM --> PG
    NORM --> SB --> RD
    API -->|"entity in cache?"| RD
    RD -->|"HIT: serve cached"| API
    RD -->|"MISS or stale"| PG
    PG -->|"HIT: serve + warm Redis"| API
    PG -->|"MISS or anomaly flag"| RT --> LIVE --> Sources
    LIVE --> NORM
    PG --> ANA
```

**Rule:** The broker API reads from Redis first, falls back to PostgreSQL, and calls the source
connector **only** when:
- The entity is not in the canonical store (first-ever fetch after a new consumer triggers ingest).
- The consumer explicitly requests `?fresh=true` (Scope 3 only; logged and rate-limited).
- The entity carries an `anomaly_flag` set by the analytics layer indicating the cached value
  may be inconsistent with source truth.

This ensures source API calls are driven by CDC lag and anomaly detection, not by read volume.

### 2. Three-tier caching

#### Tier 1 — APIM response cache (edge)

APIM `cache-lookup` / `cache-store` policies on all canonical GET endpoints:

| Endpoint | Cache-Control TTL | Vary |
|----------|-------------------|------|
| `GET /contacts/{id}` | 60 s | Authorization (scope affects masking) |
| `GET /interactions/{id}` | 30 s | Authorization |
| `GET /cases/{id}` | 120 s | Authorization |
| `GET /contacts` (list) | 10 s | Authorization, query params |

APIM cache is **per-consumer** (key includes subscription key + scope hash) so PII masking
variants are cached separately. Cache is purged on receipt of the corresponding `ChangeEvent`
routed to an APIM Event Grid subscription.

#### Tier 2 — Domain cache (PostgreSQL + Redis)

PostgreSQL is the **source of truth** for the canonical store. Redis is a **read-through** cache:

- **Cache population**: whenever the Normalization Layer writes an entity to PostgreSQL, it also
  writes the serialized (masked to Scope 1 minimum) entity to Redis at key
  `entity:{type}:{id}` with TTL = `min(entity_ttl, 300s)`.
- **Cache invalidation**: on receipt of a `ChangeEvent` from Service Bus, the affected entity is
  deleted from Redis and re-populated on the next read.
- **Stale-while-revalidate**: if a source circuit is OPEN (ADR-007 §4), Redis TTL is extended to
  `entity_ttl` so consumers continue to be served from cache during source outages.

Redis key schema:

```
entity:{type}:{broker_id}              → JSON-serialized canonical entity (Scope 1 minimum)
entity:{type}:{broker_id}:scope:{n}   → per-scope variant (populated on first Scope N read)
ratelimit:{source}:{scope}             → token bucket state (ADR-007)
circuit:{source}:state                 → circuit breaker state (ADR-007)
token:{source}:{scopeHash}             → upstream auth token (ADR-003)
```

#### Tier 3 — Materialized views and adaptive indexing

Analyst and AI consumers (reporting, LLM context retrieval) need pre-aggregated views that would
be expensive to compute on demand from raw entities:

- **PostgreSQL materialized views** refreshed on `ChangeEvent` receipt (via Service Bus → worker):
  - `mv_contact_interaction_summary` — per-contact interaction count, last-contact-date, avg
    sentiment score.
  - `mv_case_resolution_metrics` — per-case SLA adherence, agent assignment history.
- **Adaptive index hints**: a background telemetry worker monitors slow-query logs and emits
  `CREATE INDEX CONCURRENTLY` recommendations for columns frequently appearing in WHERE clauses
  that lack indexes. Execution of those recommendations requires a DBA review gate (not automatic).

In production, Azure Data Explorer (ADX) is the preferred analytical store for time-series
interaction data at scale, replacing PostgreSQL materialized views for the analytics plane. ADX
tables are populated from the same Service Bus ChangeEvent stream.

### 3. Cache invalidation via ChangeEvents

The ChangeEvent (ADR-001 §Change plane) is the **single source of cache invalidation truth**:

```
Source change
  → CDC subscription (ADR-007 §5)
  → Normalization + PII pipeline
  → PostgreSQL write
  → ChangeEvent published to Service Bus
    ├─ APIM Event Grid subscription → purge Tier 1 APIM cache entry
    ├─ Cache worker → DELETE Redis key (Tier 2)
    └─ Analytics worker → REFRESH materialized view (Tier 3)
```

This ensures all three cache tiers are invalidated from the same event, preventing stale reads
from one tier not reflected in another.

---

## Consequences

- **+** Source SaaS API calls proportional to change frequency, not read volume; materially reduces
  risk of rate-limit saturation (ADR-007 §1).
- **+** Circuit-open source outages served transparently from cache within `entity_ttl` bounds.
- **+** Three-tier invalidation is consistent; no per-endpoint cache-bust logic required.
- **−** Redis is a runtime dependency for hot reads; Redis failure degrades to direct PostgreSQL
  reads (acceptable but higher latency).
- **−** Materialized view refresh on every ChangeEvent adds write amplification; for high-frequency
  entities (interactions > 10k/day) refresh must be debounced (batch on 30-s window) to avoid
  PostgreSQL lock contention.
- **−** APIM cache is in-memory per-instance; in multi-region deployments, caches are not shared.
  Use Azure Front Door as the outer cache layer for global deployments.

## Alternatives considered

1. **Live federation on every read** — no cache complexity, but hammers source rate limits; directly
   at odds with ADR-001 read-plane rationale. Rejected.
2. **ADX as primary domain cache** — ADX is cost-optimised for analytics but not for low-latency
   (<10 ms) point lookups; PostgreSQL + Redis serve the OLTP read path better. ADX retained as
   analytical overlay.
3. **Cache-aside (consumer manages cache)** — violates the broker's server-side enforcement model;
   consumers must not bypass PII masking by caching unmasked responses. Rejected.

## References

- Research §"Caching Strategies" (APIM response caching, dual-path design, ADX adaptive indexing)
- Research §"Event-Driven and Dual-Path Integration" (hot/cold telemetry pattern)
- ADR-001 §Read plane, §Change plane; ADR-003 §Token flow; ADR-007 §Circuit breaker; GAP-ANALYSIS C1, C2
