# ADR-010 — Observability: Structured Logging, Tracing, Metrics, and SLOs

**Status:** Accepted (Design) · **Date:** 2026-06-30
**Implements:** ADR-001 §Observability; gap item B6
**Refs:** research §"Latency and Availability Considerations"; GAP-ANALYSIS B6; ADR-001; ADR-003 §WORM audit; ADR-007

---

## Context

GAP-ANALYSIS B6: the prototype emits stdout INFO lines only. The research (§"Latency and Availability
Considerations") cites p95/p99 latency monitoring, PII-access counters, and rate-limit dashboards
as production requirements. ADR-001 lists Log Analytics as the observability backing store.

Three distinct concerns must be addressed:

1. **Structured logging** — machine-readable, correlation-ID-threaded, PII-safe log records.
2. **Distributed tracing** — end-to-end request trace from consumer through APIM, broker API,
   connector runtime, to source (and back), with span-level latency breakdowns.
3. **Metrics and SLOs** — numeric signals for alerting, capacity planning, and SLO reporting.

The prototype runs entirely locally (stdout). Production targets Azure Monitor (Log Analytics
workspace + Application Insights) and OpenTelemetry as the instrumentation standard.

---

## Decision

### 1. Structured JSON logging

Every log record is emitted as a single-line JSON object with a mandatory schema:

```json
{
  "timestamp": "2026-06-30T12:34:56.789Z",
  "level": "INFO",
  "logger": "broker.api.contacts",
  "message": "contact read authorized",
  "correlation_id": "req-abc123",
  "request_id": "rqst-xyz789",
  "tenant_id": "t-acme",
  "consumer_client_id": "app-salesops",
  "entity_type": "BrokerContact",
  "entity_id": "db:contact:uuid",
  "operation": "GET /contacts/{id}",
  "scope_level": 2,
  "pii_accessed": true,
  "source_calls": ["salesforce"],
  "duration_ms": 43,
  "http_status": 200
}
```

**PII safety in logs**: log records must **never** contain plaintext PII field values. The logging
middleware replaces any value in a known-PII field path with `[REDACTED:{tier}]` before emission.
`entity_id` (broker URN) is not PII. `consumer_client_id` is logged for audit. `pii_accessed` is
a boolean flag, not the value.

Log records are shipped to **Azure Log Analytics** via the OpenTelemetry Log Exporter (OTLP/HTTPS)
from within the VNet (private endpoint). The `worm_audit` table (ADR-003) is the authoritative
audit record; Log Analytics is the operational search and alerting surface.

**Tranche B (local)**: Python `structlog` to stdout JSON. No Azure sink.
**Production target**: same structlog pipeline, OTLP exporter to Application Insights / Log
Analytics workspace.

### 2. Distributed tracing (OpenTelemetry)

The broker uses **OpenTelemetry Python SDK** with automatic instrumentation for FastAPI, SQLAlchemy,
Redis, and HTTP clients (httpx / aiohttp):

- Every inbound request to the broker API creates a root span with `correlation_id` and
  `request_id` as span attributes.
- APIM injects `X-Correlation-ID` and `X-Request-ID` headers; the broker propagates these as
  `traceparent` (W3C Trace Context) to all downstream calls.
- Connector Runtime creates child spans per source call: `span.name = "{source}.{method}"`,
  attributes include `http.url` (host only, no PII in path), `http.status_code`,
  `ratelimit.remaining`, `retry.attempt`.

Traces are exported to **Azure Application Insights** (OTLP exporter) where they appear in the
end-to-end transaction search and Application Map.

Key custom spans:

| Span | Attributes |
|------|-----------|
| `broker.pii.detect` | `detector_layer` (L1/L2/L3), `entity_type`, `fields_tagged` |
| `broker.pii.mask` | `scope_level`, `fields_masked` |
| `broker.cache.read` | `cache_tier` (redis/pg), `cache_hit` (bool) |
| `connector.request` | `source`, `resource`, `http.status_code`, `retry.attempt`, `circuit.state` |
| `broker.authz.evaluate` | `decision` (allow/deny), `consumer_role`, `scope` |

### 3. Metrics and SLO targets

All metrics are emitted as **OpenTelemetry metrics** (OTLP) to Application Insights / Azure Monitor
and surfaced as Azure Monitor metrics for dashboards and alerting rules.

#### Core broker metrics

| Metric name | Type | Labels | Description |
|-------------|------|--------|-------------|
| `broker.request.duration_ms` | Histogram | `operation`, `tenant_id`, `status_code` | Request latency |
| `broker.pii.access.count` | Counter | `scope_level`, `entity_type`, `consumer_client_id` | PII access events |
| `broker.pii.detection.count` | Counter | `detector_layer`, `entity_type` | PII detections per layer |
| `broker.authz.decision.count` | Counter | `decision`, `scope`, `consumer_client_id` | Allow/deny decisions |
| `broker.cache.hit.ratio` | Gauge | `cache_tier`, `entity_type` | Cache effectiveness |
| `outbound.ratelimit.remaining` | Gauge | `source` | Source token bucket level |
| `outbound.retry.count` | Counter | `source`, `http_status` | Outbound retries |
| `outbound.circuit.state` | Gauge (0/1/2) | `source` | CLOSED/HALF-OPEN/OPEN |
| `broker.ingest.lag_ms` | Histogram | `source`, `entity_type` | CDC event-to-canonical latency |
| `broker.quota.utilisation` | Gauge | `consumer_client_id` | Per-consumer quota % used |

#### SLO targets

| SLO | Target | Measurement window |
|-----|--------|--------------------|
| API read p95 latency | ≤ 200 ms | 5-min rolling |
| API read p99 latency | ≤ 500 ms | 5-min rolling |
| API write p95 latency | ≤ 400 ms | 5-min rolling |
| API availability (non-5xx) | ≥ 99.9% | 30-day rolling |
| PII detection coverage | 100% on synthetic fixture | per-deploy gate |
| Ingest lag p95 (CDC) | ≤ 30 s | 1-h rolling |
| Source circuit OPEN duration | ≤ 60 s per incident | incident window |

#### Rate-limit and PII dashboards

Two Azure Monitor workbooks are specified (JSON templates under `infra/dashboards/`):

1. **Rate Limit Dashboard** — tiles for `outbound.ratelimit.remaining` per source, retry rate,
   circuit state history, consumer quota utilisation top-10.
2. **PII Access Dashboard** — tiles for `broker.pii.access.count` by scope level / consumer,
   detection counts by layer, authz allow/deny ratio.

#### Alerting rules

| Alert | Condition | Action |
|-------|-----------|--------|
| API p99 > 1 s | `broker.request.duration_ms` p99 > 1000 ms for 5 min | PagerDuty P2 |
| Source circuit OPEN | `outbound.circuit.state` == 2 for > 60 s | PagerDuty P1 |
| Source rate-limit near-exhaustion | `outbound.ratelimit.remaining` < 10% for 5 min | Slack warning |
| PII access anomaly | `broker.pii.access.count` (scope 3) > baseline + 3σ in 10 min | Security alert |
| Consumer quota > 90% | `broker.quota.utilisation` > 0.9 | Consumer notification |

### 4. Local (Tranche B) vs. production mapping

| Capability | Tranche B prototype | Production (this ADR) |
|------------|--------------------|-----------------------|
| Log format | structlog stdout JSON | Same format + OTLP to Log Analytics |
| Distributed tracing | Not implemented | OTel SDK auto-instrumentation + APIM headers |
| Metrics | Not implemented | OTel metrics → Application Insights |
| PII-access counter | Not implemented | `broker.pii.access.count` metric |
| Rate-limit dashboard | Not implemented | Azure Monitor workbook |
| SLO tracking | Not implemented | Azure Monitor SLO queries |
| WORM audit | Append-only by convention | Enforced PG row security + Blob immutability |

---

## Consequences

- **+** Correlation IDs thread log, trace, and audit records together; any request can be
  reconstructed end-to-end from Log Analytics.
- **+** PII-access counters satisfy GDPR audit trail requirements beyond the WORM audit (which
  records decisions; metrics record aggregate patterns for anomaly detection).
- **+** SLO targets give the ops team clear thresholds; Azure Monitor alert rules are IaC-defined.
- **−** OTel SDK adds ~3-5 ms per request for trace context propagation; negligible against the
  200 ms p95 target.
- **−** Log Analytics ingestion cost scales with log volume; PII-tag logging must remain boolean
  flags, not field values, to avoid cost and compliance risk.
- **−** Tranche B (local) diverges from production on sink (stdout vs. OTLP); CI should validate
  log schema against the mandatory JSON schema, not the sink.

## Alternatives considered

1. **Azure-native Application Insights SDK only** — tighter Azure integration but vendor-specific
   instrumentation API; OTel is the portable standard and is natively supported by App Insights
   via OTLP. OTel chosen for portability.
2. **Datadog / Elastic** — strong APM products; no cost justification for a greenfield Azure-native
   broker. Log Analytics + App Insights cover the required surface area.
3. **Prometheus + Grafana** — viable in a self-managed Kubernetes deployment; not warranted for
   Container Apps where Azure Monitor is the managed alternative.

## References

- Research §"Latency and Availability Considerations" (p95/p99, circuit breakers, dashboards)
- OpenTelemetry Python SDK: opentelemetry-python.readthedocs.io
- Azure Monitor OTLP ingestion: learn.microsoft.com/azure/azure-monitor/app/opentelemetry-enable
- ADR-001 §Observability; ADR-003 §WORM audit; ADR-007 §Retry metrics; GAP-ANALYSIS B6
