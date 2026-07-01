# ADR-011 — Multi-Tenancy, Row-Level Security, and MDM / Golden Record

**Status:** Accepted (Design) · **Date:** 2026-06-30
**Implements:** ADR-002 §Cross-cutting fields; ADR-003 §Consumer registration; gap items C4, C5
**Refs:** research §"Identity Management & Access Control"; §"Canonical Data Model Design"; GAP-ANALYSIS C4, C5; ADR-002; ADR-003

---

## Context

The current broker is implicitly single-tenant: there is no `tenant_id` field, no per-tenant
quota isolation, and no per-tenant policy partitioning. For a platform serving multiple business
units or enterprise customers, this is a blocker.

Additionally, ADR-002 uses `email` as the canonical join key across all four sources. This works
for exact matches but breaks in real-world scenarios where: the same person has different emails in
Salesforce and Jira; a contact is recorded with a typo; two contacts share a corporate email alias;
or an agent is listed under both a personal and work email. The external research cites Informatica
MDM as evidence that a fuzzy-match / survivorship approach is required beyond exact-key resolution.

Two distinct design problems are addressed here:

**C4 — Multi-tenancy**: partition data, policy, quota, and rate limits by `tenant_id` so multiple
tenants share infrastructure without data leakage.

**C5 — MDM / Golden Record**: resolve the same real-world entity appearing across sources with
different keys or slightly different names/emails into a single authoritative `BrokerContact`.

---

## Decision: Multi-Tenancy (C4)

### 1. tenant_id as a first-class cross-cutting field

`tenant_id` is added to the cross-cutting fields on every canonical entity (ADR-002) and to every
consumer registration (ADR-003). It is set at ingest time from the source credential's tenant
context (e.g. the Salesforce org ID, Genesys organization ID, Jira site URL, M365 tenant ID) and
is **immutable after write**.

Schema change: add `tenant_id TEXT NOT NULL` to all entity tables and the consumer registry.

### 2. Row-Level Security (RLS)

PostgreSQL Row Security Policies enforce `tenant_id` isolation at the database layer:

```sql
-- Applied to all entity tables
ALTER TABLE broker_contact ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON broker_contact
    USING (tenant_id = current_setting('app.tenant_id'));

-- The broker service sets the session variable before any query
-- SET LOCAL app.tenant_id = :tenant_id;
```

The broker API middleware sets `app.tenant_id` from the validated JWT claim on every request.
Cross-tenant queries require an explicit `broker-admin` role and are always WORM-audited.

PostgreSQL RLS is the enforcement backstop; application-layer `WHERE tenant_id = ?` clauses are
also required (defense-in-depth), but RLS means a bug in application code cannot leak cross-tenant
data — the database enforces the predicate even if the application omits it.

### 3. Per-tenant quota and policy isolation

The consumer registry (ADR-003) is extended with per-tenant overrides:

```
consumer_registry:
  tenant_id:          "t-acme"
  client_id:          "app-salesops-acme"
  rate_limit_rpm:     500          # per-tenant override; global default: 300
  quota_daily:        50000
  pii_scope_max:      2            # max PII scope this tenant's consumers may hold
  allowed_sources:    ["salesforce", "jira"]   # tenant may only access these sources
  data_residency:     "EU"         # route to EU-region APIM + storage
```

APIM enforces per-tenant rate limits via the `set-variable` + `rate-limit-by-key` policy keyed on
`tenant_id` extracted from the JWT. This is independent of per-consumer limits (both apply).

Per-tenant OPA policies can override global policies; OPA input includes `tenant_id` and OPA
evaluates the tenant-specific policy bundle if present, falling back to the global bundle.

### 4. Data residency

`data_residency` in the tenant config controls which Azure region APIM routes the request to. In
production, each region has its own Container Apps environment, PostgreSQL instance, and Redis cache.
Service Bus topics are replicated across regions for ChangeEvent delivery. This requires APIM with
multi-region gateway deployment and Azure Traffic Manager for failover.

---

## Decision: MDM / Golden Record (C5)

### 1. Identity resolution pipeline

After normalization, a new **Identity Resolution step** in the ingest pipeline attempts to match
the incoming record against existing `BrokerContact` records before creating a new one.

```mermaid
flowchart LR
    NORM[Normalized Record] --> EXACT[Exact email match?]
    EXACT -->|yes| MERGE[Merge into existing\nBrokerContact]
    EXACT -->|no| FUZZY[Fuzzy match\nname + phone + orgId]
    FUZZY -->|score ≥ 0.85| REVIEW[High-confidence merge]
    FUZZY -->|0.5–0.85| QUEUE[Human review queue\nPOST /mdm/review]
    FUZZY -->|< 0.5| CREATE[Create new BrokerContact]
    MERGE --> UPDATE[(Update externalIds\n+ lineage)]
    REVIEW --> UPDATE
    CREATE --> STORE[(PostgreSQL)]
```

Match scoring uses a weighted combination:
- Exact email: weight 1.0 (auto-merge)
- Normalised full name (Jaro-Winkler ≥ 0.92) + same org: weight 0.8
- Phone (E.164 normalised, exact): weight 0.7
- Domain-matching email (same domain, different localpart): weight 0.4

**No ML model in the identity resolution path** — all scoring is deterministic and auditable. The
score and contributing signals are recorded in the `mdm_match_log` table for retrospective analysis.

### 2. Survivorship rules

When two records are merged into a golden record, field values are selected by survivorship rules:

| Priority | Rule |
|----------|------|
| 1 | Most recent `updatedAt` wins for each field independently |
| 2 | If timestamps equal, prefer source priority order: Salesforce > M365 > Genesys > Jira |
| 3 | Non-null value wins over null |
| 4 | Longer (more complete) string wins for free-text fields |

Survivorship decisions are written to `mdm_merge_log` (entity_ids merged, field-level decisions,
survivorship rule applied) for audit and rollback.

### 3. Human review queue

Records scored 0.5–0.85 are placed in a `mdm_review_queue` table. The broker admin API exposes:

- `GET /mdm/review` — paginated list of pending review items (broker-admin scope).
- `POST /mdm/review/{id}/merge` — confirm merge; triggers the survivorship rules.
- `POST /mdm/review/{id}/reject` — reject merge; creates a new BrokerContact.

Unreviewed items older than 7 days are automatically treated as rejections (create new) with a
warning log. This prevents the review queue from blocking ingest indefinitely.

### 4. Merge rollback

A merge can be reversed via `POST /mdm/merge/{merge_id}/rollback` (broker-admin only, WORM-audited).
Rollback re-splits the golden record into its constituent source records, using the `mdm_merge_log`
to restore original field values. ChangeEvents for both the merge and rollback are published.

---

## Consequences

- **+** RLS at the database layer makes multi-tenant data isolation provably enforced, not reliant
  on application correctness.
- **+** Per-tenant quota + allowed-sources limits prevent one tenant from exhausting resources or
  accessing data outside their contract.
- **+** Deterministic MDM scoring is auditable and explainable; no ML black box in PII-sensitive
  identity merging.
- **−** `tenant_id` migration requires a schema change and data backfill on all existing entity
  tables; existing prototype data (single-tenant) requires a default `tenant_id = "default"`.
- **−** Multi-region data residency requires APIM multi-region deployment and separate PostgreSQL
  instances per region; significant infrastructure cost increase.
- **−** Human review queue adds operational overhead; requires admin tooling and SLA for queue
  drain time.

## Alternatives considered

1. **Application-layer tenant filtering only (no RLS)** — simpler but a single bug creates a
   cross-tenant data leak. RLS is the defense-in-depth backstop; not negotiable for a PII-holding
   multi-tenant system.
2. **ML-based entity resolution (e.g. Dedupe.io, Splink)** — higher match recall for ambiguous
   cases; introduces a model versioning, drift, and explainability obligation. Deferred until the
   review queue shows a pattern that deterministic rules cannot address.
3. **Separate database per tenant (hard isolation)** — eliminates RLS complexity; prohibitive
   infrastructure cost and operational overhead for > 10 tenants. Revisit if regulatory requirements
   (e.g. FedRAMP) demand hard isolation.
4. **Microsoft Purview MDM** — manages master data for Azure data platforms; does not integrate
   with the broker's PostgreSQL-backed canonical store at the entity-merge granularity required.

## References

- Research §"Identity Management & Access Control" (ABAC, tenant-based policies)
- Research §"Canonical Data Model Design" (cross-source identity resolution, Informatica MDM lesson)
- PostgreSQL Row Security Policies: postgresql.org/docs/current/ddl-rowsecurity.html
- ADR-002 §Cross-cutting fields, §Cross-source resolution; ADR-003 §Consumer app registration
- GAP-ANALYSIS C4, C5
