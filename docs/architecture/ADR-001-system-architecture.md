# ADR-001 — System Architecture (Hybrid Broker)

**Status:** Accepted · **Date:** 2026-06-30 · **Supersedes:** — · **Implements:** ADR-000 D1

## Context

The broker must serve unified data from Salesforce, Genesys Cloud, Jira, and M365 to many
consumer apps, "integrate once," under Zero Trust with PII/GDPR governance. Operator locked the
**Hybrid** pattern (ADR-000 D1).

## Decision

Three planes behind a single public surface.

### 1. Read plane — canonical materialized store
Connector pollers + webhook callbacks ingest source records, normalize to the canonical model,
PII-scrub inline, and persist to **Azure PostgreSQL Flexible Server** (private endpoint).
Cross-source reads (e.g. join a Salesforce Contact to its Genesys Interactions) are served from
this store — no live federation hammering source rate limits. Hot reads cached in **Redis (TLS)**.

### 2. Write plane — live façade
Writes and volatile fields pass through with no persistent copy:
`Consumer → APIM → Broker API → Connector(Runtime+Normalization) → Source`.

### 3. Change plane — event bus
Every ingest delta publishes a typed `ChangeEvent` to **Azure Service Bus** (topics per canonical
entity) fanned out via **Event Grid**. Consumers subscribe to entity-scoped topics instead of
polling. Event taxonomy is defined before connectors (Segment lesson): `contact.resolved`,
`interaction.started`, `case.updated`, `<entity>.changed`.

### Public surface
**Azure API Management** is the only ingress: JWT validation (broker AS), scope/PII enforcement,
per-consumer rate limiting + quota, and the OpenAPI 3.1 developer portal.

### Compute & identity
**Azure Container Apps** for the API and the ingest workers, each with a **Managed Identity** for
all Azure resource access (Key Vault, PostgreSQL, Service Bus) — no secrets in env vars.
PostgreSQL, Redis, and Service Bus are **private-endpoint only**.

## C4 — Context

```mermaid
flowchart TB
  subgraph Consumers[Consumer Apps & Internal Tools]
    C1[App A]:::c
    C2[App B]:::c
    C3[Internal Tool]:::c
  end
  APIM[Azure API Management\nJWT • scope/PII • rate limit • OpenAPI portal]:::edge
  subgraph Broker[Data Broker - Container Apps, Managed Identity]
    API[Broker API\nREST + OpenAPI 3.1]:::svc
    AUTHZ[Identity & RBAC\nOAuth2 AS + OPA PEP]:::svc
    PII[PII/GDPR Engine\nPresidio + policy + lineage]:::svc
    NORM[Normalization Layer\ncanonical mappers]:::svc
    RT[Connector Runtime\nauth • paging • retry • rate-limit]:::svc
    WK[Ingest Workers\npoll + webhook + delta-sweep]:::svc
  end
  PG[(Canonical Store\nPostgreSQL - private)]:::data
  RD[(Redis cache + token cache)]:::data
  SB[[Service Bus + Event Grid\nChangeEvent topics]]:::data
  KV[(Key Vault\nper-source secrets)]:::data
  subgraph Sources
    SF[Salesforce]:::ext
    GC[Genesys Cloud]:::ext
    JR[Jira]:::ext
    MS[M365 / Graph]:::ext
  end
  Consumers --> APIM --> API
  API --> AUTHZ --> PII
  API --> NORM --> PG
  API --> RT
  WK --> RT --> SF & GC & JR & MS
  RT --> NORM --> PII --> PG
  PII --> SB
  API --> RD
  RT --> KV
  SB --> Consumers
  classDef c fill:#eef,stroke:#88a;
  classDef edge fill:#fe8,stroke:#a80;
  classDef svc fill:#dfe,stroke:#6a6;
  classDef data fill:#eee,stroke:#999;
  classDef ext fill:#fde,stroke:#a6a;
```

## Azure deployment topology

| Layer | Service | Notes |
|-------|---------|-------|
| Ingress | API Management | sole public endpoint; OpenAPI portal |
| Compute | Container Apps (API + workers) | Managed Identity; scale-to-zero workers |
| Canonical store | PostgreSQL Flexible Server | private endpoint; JSONB `extensions` |
| Cache | Azure Cache for Redis | TLS; hot reads + upstream token cache |
| Events | Service Bus Premium + Event Grid | per-entity topics; consumer subscriptions |
| Secrets | Key Vault Premium (HSM) | per-source namespaces; Event Grid rotation |
| Observability | Log Analytics (append-only) | WORM audit; OPA decision log |
| Network | VNet + Private Link | zero public data-plane endpoints |

## Prototype mapping (mocked, no Azure required to run)

The prototype mirrors this topology with local equivalents so it runs on a laptop and lifts to
Azure by config: PostgreSQL→SQLite/embedded Postgres, Redis→in-process cache, Service Bus→in-process
pub/sub bus, Key Vault→local encrypted secret store, APIM policies→FastAPI middleware, Managed
Identity→injected dev principal. Connectors are mocked behind the real interface (ADR-005).

## Consequences

- **+** Cross-source joins without rate-limit risk; resilient to source outages; clean Zero-Trust seams.
- **+** Lifts to Azure by configuration, not rewrite.
- **−** Data-at-rest in the canonical store creates retention/erasure obligations (handled by ADR-004).
- **−** Eventual consistency on the read plane; volatile fields must route through the live façade.
