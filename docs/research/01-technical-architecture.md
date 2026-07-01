# Data Broker — Technical Architecture Research Brief
**CTO Research Stream | Date: 2026-06-30**

---

## 1. Integration Architecture Shape — Patterns & Trade-offs

### Pattern Landscape

Enterprise integration converges on four dominant patterns. This broker requires all four in layers:

| Pattern | Latency | Data Movement | Best For | Weakness |
|---|---|---|---|---|
| ETL / Batch | High (minutes–hours) | Full copy | Analytics, reporting | Staleness; heavy infra |
| iPaaS (workflow-led) | Medium (seconds) | Event-triggered copy | Business process automation | Low-code ceiling; vendor lock |
| Data Virtualization | Low (real-time) | None — federated query | Ad-hoc cross-source reads | Source rate-limit exposure |
| API Mediation (Gateway) | Very low | None — proxy | Write-path, volatile data | No cross-source aggregation |

**Decision for this broker:** A hybrid that collapses the trade-off. A **canonical materialized store** (Azure SQL / PostgreSQL) holds the cross-source normalized read model, refreshed via connectors on schedule + event push. A **live façade layer** (connector pass-through) handles writes and highly volatile fields (e.g., call queue depth). A **Service Bus / Event Grid event bus** propagates changes to downstream consumers. This aligns with Microsoft's own "queues and events" enterprise integration reference architecture. (Source: [Azure Architecture Center — Queues and Events](https://learn.microsoft.com/en-us/azure/architecture/example-scenario/integration/queues-events))

The data fabric concept — where AI-driven metadata actively routes queries between materialized and live sources — is the 5-year destination; the vertical slice materializes a single domain (Customer + Interaction) to prove the pattern.

---

## 2. Canonical Data Model

### Design Basis

Microsoft's Common Data Model (CDM), published on GitHub and powering Dynamics 365, provides the foundational schema for business entities. It aligns CRM, contact-center, ticketing, and productivity data around shared `Account`, `Contact`, `Activity`, and `Case` roots. (Source: [Microsoft Common Data Model](https://learn.microsoft.com/en-us/common-data-model/))

### Entity List — Broker Canonical Model v0.1

```
BrokerAccount           (≈ Salesforce Account / Jira Organization / M365 Tenant)
  id, externalIds{}, name, domain, industry, tier, piiScrubbed

BrokerContact           (≈ Salesforce Contact / Genesys ExternalContact / AAD User / Jira Reporter)
  id, externalIds{}, firstName, lastName, email[pii], phone[pii],
  accountId, preferredChannel, gdprConsent, lastModifiedUtc

BrokerInteraction       (≈ Genesys Conversation / M365 Meeting / Salesforce Activity)
  id, externalIds{}, type{call|chat|email|meeting}, accountId, contactId[],
  agentId, startUtc, endUtc, durationSec, direction, dispositionCode,
  recordingUrl[pii], sentiment, channel, sourceSystem

BrokerCase              (≈ Jira Issue / Salesforce Case / ServiceNow Incident)
  id, externalIds{}, title, description[pii], status, priority, severity,
  accountId, contactId, assigneeId, createdUtc, resolvedUtc, slaBreached,
  sourceSystem, labels[]

BrokerAgent             (≈ Genesys User / M365 User / Salesforce User / Jira Assignee)
  id, externalIds{}, displayName, email[pii], teams[], skills[], queue,
  presenceStatus, sourceSystem

BrokerActivity          (≈ M365 Calendar Event / Salesforce Task / Jira Comment)
  id, externalIds{}, type{task|meeting|note|email}, subject, body[pii],
  relatedCaseId, relatedContactId, dueUtc, completedUtc, ownerId

ChangeEvent             (internal event bus envelope)
  eventId, eventType, entityType, entityId, sourceSystem,
  changeTs, beforeHash, afterHash, schemaVersion
```

**PII tagging convention:** fields marked `[pii]` pass through Microsoft Presidio scrubbing before entering the materialized store unless the consumer token carries `scope:pii.read`.

**Mapping tables** (held in the broker DB, not the canonical schema) store `externalIds{}` cross-references so a Salesforce AccountId can be resolved to a BrokerAccount without in-flight joins.

---

## 3. C4 Context Diagram (Mermaid)

```mermaid
C4Context
  title Data Broker — System Context

  Person(devConsumer, "Custom App Developer", "Builds apps on top of the broker REST API")
  Person(adminUser, "Platform Admin", "Manages RBAC, connector config, PII policy via broker admin UI")

  System_Boundary(broker, "Enterprise Data Broker") {
    System(apim, "API Gateway (APIM)", "OpenAPI 3.1 surface, OAuth2/Entra auth, rate-limit, PII scope enforcement")
    System(connectorLayer, "Connector Layer (Container Apps)", "Adapter-per-source, circuit breaker, retry/backoff, pagination normalization")
    System(canonicalStore, "Canonical Store (Azure SQL)", "Materialized BrokerAccount/Contact/Interaction/Case/Agent/Activity + mapping tables")
    System(eventBus, "Event Bus (Service Bus + Event Grid)", "Change propagation, dead-letter, fan-out to consumer subscriptions")
    System(piiEngine, "PII Engine (Presidio)", "Field-level detection and redaction at ingest and at query response")
    System(secretsVault, "Secrets & Config (Key Vault + App Config)", "Connector credentials, tenant config, schema versions")
  }

  System_Ext(salesforce, "Salesforce CRM", "Accounts, Contacts, Activities, Cases via REST/Bulk API")
  System_Ext(genesys, "Genesys Cloud", "Conversations, Agents, Queues via PureCloudPlatformClientV2 REST")
  System_Ext(jira, "Jira / Atlassian", "Issues, Projects, Comments via REST v3")
  System_Ext(m365, "Microsoft 365 / Graph", "Users, Calendar, Teams via Microsoft Graph SDK")
  System_Ext(entraId, "Microsoft Entra ID", "Workload identity, token issuance, Zero Trust policy")

  Rel(devConsumer, apim, "REST + OpenAPI 3.1 / Bearer JWT")
  Rel(adminUser, apim, "Admin API / Entra RBAC")
  Rel(apim, connectorLayer, "Internal HTTPS / managed identity")
  Rel(apim, canonicalStore, "Read-path direct via canonical query service")
  Rel(connectorLayer, salesforce, "HTTPS OAuth2")
  Rel(connectorLayer, genesys, "HTTPS OAuth2 Client Credentials")
  Rel(connectorLayer, jira, "HTTPS API Token / OAuth2")
  Rel(connectorLayer, m365, "HTTPS / Graph SDK / workload identity")
  Rel(connectorLayer, canonicalStore, "Write normalized records")
  Rel(connectorLayer, piiEngine, "Scrub before write")
  Rel(connectorLayer, eventBus, "Publish ChangeEvent on delta")
  Rel(eventBus, devConsumer, "Webhook / Event Grid subscription push")
  Rel(entraId, apim, "Token validation")
  Rel(entraId, connectorLayer, "Workload identity for outbound calls")
  Rel(secretsVault, connectorLayer, "Pull connector credentials at runtime")
```

---

## 4. Azure Deployment Topology

```
[Internet / Corporate VNet]
        |
   [Azure API Management — Standard v2]
   - OAuth2 JWT validation (Entra)
   - Rate limiting, quota, PII scope policy
   - OpenAPI 3.1 developer portal
        |  (Private Link / Internal VNet)
   [Azure Container Apps Environment — Consumption + Dedicated]
   ┌────────────────────────────────────────────┐
   │  broker-api       (FastAPI app, 2+ replicas) │
   │  connector-sf     (Salesforce adapter)       │
   │  connector-genesys (Genesys adapter)         │
   │  connector-jira   (Jira adapter)             │
   │  connector-m365   (Graph adapter)            │
   │  pii-engine       (Presidio service)         │
   │  scheduler        (APScheduler / Celery)     │
   └────────────────────────────────────────────┘
        |                         |
   [Azure Service Bus Premium]   [Azure Event Grid System Topic]
   - Topics per entity type      - Fan-out to consumer webhooks
   - Dead-letter queue           - CloudEvents 1.0 envelope
        |
   [Azure Database for PostgreSQL Flexible Server]
   - Canonical model schema
   - Change-tracking / audit tables
   - Private endpoint only (no public access)
        |
   [Azure Key Vault]            [Azure App Configuration]
   - Connector OAuth secrets     - Feature flags, schema versions
   - TLS certificates            - Connector toggle (mock → live)

   [Microsoft Entra ID]
   - Workload identities for each Container App
   - Consumer app registrations with custom scopes
   - Conditional Access: managed devices only for pii.read

   [Azure Monitor + Log Analytics Workspace]
   - Distributed tracing (OpenTelemetry)
   - PII audit log (scrubbed fields, who accessed with pii.read)
   - DORA metrics dashboard
```

**Zero Trust enforcement points:**
1. All inbound traffic terminates at APIM; no direct Container App exposure
2. Container Apps use managed identity for all Azure resource access (no secrets in env vars)
3. PostgreSQL and Service Bus are private-endpoint only
4. `pii.read` scope requires Conditional Access policy (MFA + compliant device)
5. Key Vault access is RBAC-gated per workload identity; no broad "get all secrets" grants

---

## 5. Stack Recommendation — Ranked Analysis

### Evaluation Criteria (weighted 1-10)

| Criterion | Weight | Python / FastAPI | .NET 8 / ASP.NET | Node / NestJS (TypeScript) |
|---|---|---|---|---|
| Connector SDK coverage (4 sources) | 25% | **9** — simple-salesforce, PureCloudPlatformClientV2, atlassian-python-api, msgraph-sdk-python all on PyPI | 6 — official Salesforce / Genesys SDKs thin; MS Graph SDK good | 7 — JS SDKs exist but less mature for Genesys/Jira |
| PII tooling (Presidio) | 20% | **10** — Presidio is Python-native, FastAPI middleware in <30 lines | 5 — must wrap Presidio REST API or rewrite in C# | 5 — must wrap Presidio REST API |
| OpenAPI 3.1 generation | 15% | **9** — automatic via FastAPI + Pydantic v2, zero config | 8 — Swashbuckle; solid but decorator-heavy | 7 — @nestjs/swagger; good but manual annotation burden |
| Azure / Entra integration | 20% | **9** — fastapi-azure-auth; Entra workload identity via azure-identity SDK | 9 — Microsoft-first; MSAL.NET deeply integrated | 7 — @azure/identity exists but less cohesive with NestJS |
| Speed to hackathon prototype | 20% | **9** — 1 file FastAPI app runnable in minutes; async connectors trivial | 6 — project scaffold, NuGet restore overhead | 7 — good but ts-jest / ESM friction slows cold-start |
| **Weighted Score** | | **9.2** | **6.7** | **6.7** |

### Recommendation: Python 3.12 + FastAPI + Pydantic v2

**Single-line rationale:** Every connector has a mature PyPI SDK, Microsoft Presidio is Python-native, `fastapi-azure-auth` wires Entra in under 10 lines, and FastAPI auto-generates the OpenAPI 3.1 spec from type annotations — eliminating the four biggest integration risks simultaneously.

**Runtime stack:**

```
Python 3.12 (official slim Docker image)
FastAPI 0.115+  (ASGI, async, OpenAPI 3.1 auto-gen)
Pydantic v2     (schema validation, canonical model definitions)
SQLAlchemy 2 + asyncpg  (async ORM for PostgreSQL)
azure-servicebus (async) + azure-eventgrid
azure-identity  (DefaultAzureCredential for workload identity)
fastapi-azure-auth  (Entra JWT validation, scope enforcement)
microsoft-presidio  (AnalyzerEngine + AnonymizerEngine)
PureCloudPlatformClientV2  (Genesys connector)
simple-salesforce  (Salesforce connector)
atlassian-python-api  (Jira connector)
msgraph-sdk-python  (M365 / Graph connector)
tenacity        (retry + exponential backoff)
APScheduler     (polling scheduler for batch sync)
pytest + httpx  (async test client)
```

**Kill criteria:** If team headcount shifts to .NET-majority (3+ senior .NET engineers), or if the broker is adopted into a Microsoft-owned product context where MSAL.NET integration matters above SDK convenience, migrate the connector layer to .NET 8. The OpenAPI contract is the thin waist — language is swappable without touching consumers.

---

## 6. Connector Abstraction Pattern

### Port / Adapter Interface (Python abstract base)

Each connector implements a strict port contract. The broker core never knows which source system it talks to.

```python
from abc import ABC, abstractmethod
from typing import AsyncIterator
from datetime import datetime

class ConnectorPort(ABC):
    """Thin-waist interface every source adapter must satisfy."""

    @abstractmethod
    async def health_check(self) -> bool: ...

    @abstractmethod
    async def stream_accounts(self, since: datetime) -> AsyncIterator[dict]: ...

    @abstractmethod
    async def stream_contacts(self, since: datetime) -> AsyncIterator[dict]: ...

    @abstractmethod
    async def stream_interactions(self, since: datetime) -> AsyncIterator[dict]: ...

    @abstractmethod
    async def stream_cases(self, since: datetime) -> AsyncIterator[dict]: ...

    @abstractmethod
    async def write_back(self, entity_type: str, payload: dict) -> dict: ...
```

### Resilience Wrapping

```
ConnectorPort impl
  └── RetryDecorator (tenacity: exponential backoff, max 5 attempts, jitter)
       └── CircuitBreaker (failure threshold 5/10s → OPEN 60s, half-open probe)
            └── RateLimitGuard (per-source token bucket; Salesforce=100 req/20s,
                                Genesys=600 req/min, Jira=200 req/s, Graph=10k req/10min)
                 └── PaginationNormalizer (cursor | offset | nextLink → unified AsyncIterator)
                      └── Source API (live call or mock stub)
```

**Mock-to-live toggle:** Each connector is registered in App Configuration with `connector.salesforce.mode = mock | live`. The factory reads this at startup. Mocks return static JSON fixtures conforming to the canonical schema — no source credentials required for local/CI runs.

### Rate Limit Fingerprints (2026 actuals)

| Source | API Rate Limit | Pagination Style | Bulk Path |
|---|---|---|---|
| Salesforce | 100 concurrent API calls; 15k/day (Enterprise) | `nextRecordsUrl` cursor | Bulk API 2.0 (SOQL jobs) |
| Genesys Cloud | 600 req/min per OAuth client | `pageNumber` / cursor for conversations | Analytics batch API |
| Jira Cloud | 200 req/s per token (burst) | `startAt` + `maxResults` offset | Issue export endpoint |
| Microsoft Graph | 10,000 req/10min per app | `@odata.nextLink` cursor | Delta query (`$deltaLink`) |

---

## 7. Risks and Mitigations

| Risk | Probability | Impact | Mitigation |
|---|---|---|---|
| Canonical model rigidity — early schema lock-in that does not accommodate source field nuances | High (prototype phase) | High | Version all canonical schemas with `schemaVersion` field; use `extensions{}` JSONB bag for source-specific overflow; treat CDM as the floor not the ceiling |
| PII scrubbing false negatives — Presidio misses domain-specific PII (e.g., customer account numbers, case reference codes) | Medium | High (GDPR) | Supplement Presidio with custom recognizers for domain entities; require explicit `pii.read` scope for raw fields; log every access to pii-tagged fields for 90-day audit |
| Source API rate ceiling — burst ingest of historical data saturates Salesforce Bulk API daily cap | High (initial load) | Medium | Partition historical load by date range; use Bulk API 2.0 async jobs; schedule across off-peak hours; Circuit breaker prevents cascade into live-path |
| Vendor lock-in on Azure Service Bus topology | Low–Medium | Medium | Keep publisher/subscriber interfaces behind an abstract EventBusPort; CloudEvents 1.0 envelope ensures portability to Kafka or Event Hubs without schema change |
| Hackathon velocity vs. Zero Trust completeness | High | Medium | In prototype: APIM enforces JWT, Presidio scrubs inbound, workload identity replaces secrets. Accept that Conditional Access policy for pii.read will be config-only (not tested) in prototype; flag as mandatory pre-production gate |

---

## 8. Vertical Slice Scope (Prototype)

The vertical slice proving the full pattern end-to-end with minimum surface:

**Entities:** BrokerContact + BrokerInteraction only
**Sources:** Salesforce (Contact) + Genesys (Conversation) → both mocked behind real interfaces
**Write-back:** Salesforce Contact status update only
**Consumer:** Single demo app calling `GET /v1/contacts/{id}` and `GET /v1/interactions?contactId={id}`
**Event:** `contact.updated` ChangeEvent published to Service Bus → demo consumer prints it

This slice exercises: connector abstraction, PII scrub (email/phone on Contact), canonical mapping, materialized store read, live façade write-back, and event propagation — the entire horizontal platform in a 2-entity cross-section.

---

## References

- [Azure Architecture Center — Basic Enterprise Integration](https://learn.microsoft.com/en-us/azure/architecture/reference-architectures/enterprise-integration/basic-enterprise-integration)
- [Azure Architecture Center — Queues and Events Pattern](https://learn.microsoft.com/en-us/azure/architecture/example-scenario/integration/queues-events)
- [Microsoft Common Data Model](https://learn.microsoft.com/en-us/common-data-model/)
- [Azure APIM + Service Bus Native Policy (InfoQ 2025)](https://www.infoq.com/news/2025/11/azure-apim-service-bus-policy/)
- [Canonical Data Model — Enterprise Integration Patterns (Hohpe/Woolf)](https://www.enterpriseintegrationpatterns.com/patterns/messaging/CanonicalDataModel.html)
- [Microsoft Presidio — PII Detection & Anonymization](https://microsoft.github.io/presidio/)
- [fastapi-azure-auth — Entra ID for FastAPI](https://github.com/intility/fastapi-azure-auth)
- [Genesys Cloud Python SDK (PureCloudPlatformClientV2)](https://developer.genesys.cloud/devapps/sdk/python)
- [simple-salesforce PyPI](https://pypi.org/project/simple-salesforce/)
- [Azure Container Apps vs AKS Decision Guide](https://build5nines.com/azure-container-apps-vs-aks-which-is-right-for-your-enterprise-application/)
- [Data Virtualization vs ETL Tradeoffs (CData)](https://www.cdata.com/blog/etl-vs-data-virtualization)
- [iPaaS vs ETL Comparison (Airbyte)](https://airbyte.com/data-engineering-resources/ipaas-vs-etl)

---

*Filed by: cto | Date: 2026-06-30*
*Saved to: data-broker/docs/research/01-technical-architecture.md*
