# ADR-005 — Connector Abstraction (mocked behind real interfaces)

**Status:** Accepted · **Date:** 2026-06-30 · **Implements:** ADR-000 D3 · **Refs:** research 04, 05

## Decision

Every connector splits into two separately-versioned layers (Nango lesson):

- **Runtime Layer** — infrastructure: auth/token lifecycle, pagination normalization, rate-limit
  guard, retry/backoff+jitter, circuit breaker, webhook/delta ingestion.
- **Normalization Layer** — business logic: source→canonical field mapping, PII tagging hand-off,
  lineage token stamping.

### Connector interface (Python; mocked impls swap to live by config)

```python
class SourceConnector(Protocol):
    source: SourceId  # salesforce | genesys | jira | m365
    async def list(self, resource: str, *, cursor: str | None = None,
                   filter: dict | None = None, since: datetime | None = None) -> Page: ...
    async def get(self, resource: str, id: str) -> dict: ...
    async def query(self, resource: str, native_query: str) -> Page: ...   # SOQL/JQL/OData
    async def subscribe(self, resource: str, events: list[str], handler: Handler) -> Subscription: ...
    async def bulk_export(self, resource: str, filter: dict) -> JobHandle: ...
```

Pagination is normalized to an opaque `cursor` regardless of source mechanism (SF `nextRecordsUrl`,
Jira `startAt`, Genesys `pageNumber`, Graph `@odata.nextLink`).

### Auth per source (Runtime Layer)

| Source | Auth |
|--------|------|
| Salesforce | OAuth2 JWT Bearer (signed RSA assertion → `/oauth2/token`) |
| Genesys Cloud | OAuth2 client_credentials (Basic → `/oauth/token`) |
| Jira | OAuth2 3LO/PKCE or `email:api_token` Basic (service account) |
| M365 / Graph | Entra client_credentials (`scope=.default`, admin consent) |

### Mock strategy

Mock implementations return fixtures shaped like the **real API payloads** (verified shapes from
research 05), exercised through the identical interface. Selection is config-driven
(`CONNECTOR_MODE=mock|live` per source). The mock backs the Runtime Layer's transport only — auth
flow scaffolding, pagination, rate-limit, and retry logic remain real and testable.

### Resilience (Runtime Layer)

Circuit breaker isolates ingest bursts from the live path; token-bucket rate-limit guard per source
(SF org-wide pool, Genesys ~600/min, Jira points-based writes); exponential backoff + jitter on 429;
scheduled **delta-sweep backstop** for silently-expiring subscriptions (Graph 3-day, Jira ~30-day).

## Prototype scope

Real interface + Runtime/Normalization split for all four sources; **Salesforce + Genesys** mocks
wired end-to-end through ingest→canonical; Jira + M365 mocks registered to prove extensibility.

## Consequences

- **+** Live cutover is config, not code; connectors independently versioned/testable.
- **−** Two-layer split is more upfront structure than a monolithic client; justified by churn isolation.
