# ADR-008 — Retention, TTL, and Data Lifecycle

**Status:** Accepted (Design) · **Date:** 2026-06-30
**Implements:** ADR-004 §Right to erasure (Art. 17); gap item B3
**Refs:** research §"Right to Erasure"; GAP-ANALYSIS §2 B3; ADR-001 §Canonical store; ADR-002 §ttl field; ADR-004

---

## Context

ADR-004 defines the erasure protocol and specifies `ttl` as a cross-cutting field on every
canonical entity (ADR-002). ADR-001 stores data in PostgreSQL Flexible Server. However, GAP-ANALYSIS
B3 records that **nothing enforces TTL or purge** at runtime — the retention schedule exists only as
documentation.

GDPR Art. 5(1)(e) requires storage limitation: personal data held no longer than necessary for its
purpose. The broker ingests data from four sources; without automated purge, the canonical store
grows without bound and becomes a GDPR liability.

Separate retention periods apply per entity type, per data sensitivity, and for special categories:

| Entity | Sensitivity | Retention basis | Proposed TTL |
|--------|-------------|----------------|-------------|
| `BrokerContact` | T2 (name, email, phone) | CRM active-customer purpose | **90 days** post last-activity |
| `BrokerInteraction` (no recording) | T2 | Operational analytics | **90 days** |
| `BrokerInteraction` (recording URL / transcript) | T1 | Legal / QA | **30 days** (recording) |
| `BrokerCase` / `BrokerActivity` | T2 | Support ticket lifecycle | **180 days** post-close |
| `BrokerAgent` | T3 (internal) | HR / employment | **365 days** post offboarding |
| `BrokerAccount` | T3 (org) | Commercial relationship | **365 days** post churn |
| Audit log (`worm_audit`) | Non-personal | GDPR accountability Art. 5(2); financial record-keeping | **7 years** |
| Data lineage records | Non-personal | Demonstrating erasure (Art. 17(3)) | **7 years** |
| Connector delta cursors | Operational | Restart recovery | **30 days** |

Legal hold overrides any TTL; a contact under an active DSAR or legal hold must not be purged.

---

## Decision

### 1. Per-entity TTL fields

Every canonical record carries `ttl TIMESTAMPTZ NOT NULL` (PostgreSQL column). The Normalization
Layer sets `ttl` at ingest time using the schedule above. An update to a record (e.g. a new
interaction extending a contact relationship) **resets** the contact's TTL from the event timestamp.
Recording URLs receive a separate `recording_ttl` column on `BrokerInteraction`.

### 2. Purge engine — scheduled PostgreSQL job

A **Purge Worker** (Container Apps Job, `schedule: "0 2 * * *"`) runs nightly at 02:00 UTC and
executes in three ordered phases:

```
Phase 1 — Legal-hold check
  SELECT id FROM legal_holds WHERE released_at IS NULL  →  exclusion set

Phase 2 — Per-entity purge (in TTL order, oldest first)
  For each entity table T:
    DELETE FROM T
    WHERE ttl < NOW()
      AND id NOT IN (SELECT entity_id FROM legal_holds WHERE released_at IS NULL)
    RETURNING id, entity_type  →  purge_log

Phase 3 — Cascade
  For purged BrokerContact ids:
    - Emit deletion ChangeEvent to Service Bus (consumers must drop their copies)
    - Call source deletion APIs if B5 propagation is enabled (ADR-004 §erasure)
    - Rotate / destroy vault keys for purged subjects (cryptographic erasure of T1 tokens)
  Write immutable purge-completion record to worm_audit
```

Phase 3 cascade is idempotent: the purge log is written before deletion begins; if the worker
crashes mid-run it resumes from the log on next execution.

### 3. Audit and lineage retention (7-year WORM)

`worm_audit` rows are INSERT-only (no UPDATE/DELETE rights for the broker service identity).
PostgreSQL Row Security enforces this; the `broker_service` role has only `INSERT` + `SELECT`.
In production on Azure PostgreSQL Flexible Server, the table is backed by an **immutable Azure
Storage lifecycle policy** (write-once, 7-year retention lock) via the `pg_azure_storage`
extension or a nightly export to Azure Blob Storage with immutability policy.

After 7 years, a separate **Archive Purge Job** (annual, manual trigger) removes `worm_audit`
rows older than 7 years under a documented data-destruction procedure.

### 4. Legal-hold management

Legal holds are stored in a `legal_holds` table:

```sql
CREATE TABLE legal_holds (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_type TEXT NOT NULL,
    entity_id   UUID NOT NULL,
    reason      TEXT NOT NULL,        -- DSAR / litigation / regulatory
    held_by     TEXT NOT NULL,        -- broker-admin user or automated trigger
    held_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    released_at TIMESTAMPTZ,          -- NULL = active hold
    released_by TEXT,
    notes       TEXT
);
CREATE INDEX ON legal_holds (entity_id) WHERE released_at IS NULL;
```

The broker admin API exposes `POST /governance/legal-hold` and `DELETE /governance/legal-hold/{id}`
(requires `broker-admin` role, mTLS, WORM-audited). The purge engine checks this table in Phase 1.

### 5. Deletion propagation (B5)

When a `BrokerContact` is purged (TTL expiry or erasure request), the purge engine emits a
`contact.purged` ChangeEvent to Service Bus. Connectors subscribed to this event call the
source's native deletion APIs:

| Source | Deletion API |
|--------|-------------|
| Salesforce | `DELETE /services/data/vXX.0/sobjects/Contact/{id}` |
| Genesys Cloud | `DELETE /api/v2/externalcontacts/contacts/{id}` |
| Jira | Anonymize user via `POST /rest/api/3/user/anonymization` |
| M365 / Graph | Soft-delete `DELETE /v1.0/users/{id}` (30-day recycle) |

Deletion propagation is **async and best-effort** for source-side; the broker's canonical record
is the authoritative deletion. Source propagation failures are logged and retried via the retry
policy in ADR-007.

---

## Consequences

- **+** Automated TTL enforcement closes the GDPR storage-limitation gap (B3) and limits liability
  from indefinite accumulation.
- **+** Legal-hold mechanism satisfies Art. 17(3) exemptions (litigation, legal obligation) without
  disabling the purge engine.
- **+** 7-year audit retention satisfies Art. 5(2) accountability and EU financial record-keeping.
- **−** Cascade deletion to source systems adds complexity and failure modes; sources may not
  support deletion (Jira anonymizes, not deletes). The broker's canonical store is the GDPR
  boundary; source propagation is best-effort.
- **−** PostgreSQL immutability for audit requires either pg_azure_storage extension (preview) or a
  nightly Blob export; the simpler Blob export path is preferred for production until the extension
  is GA.

## Alternatives considered

1. **Application-layer TTL only (no enforcement)** — documents intent but does not satisfy GDPR
   Art. 5(1)(e); rejected as compliance risk.
2. **Azure Purview data lifecycle policies** — manages Azure Storage tiers; cannot issue DELETE
   statements to PostgreSQL rows. Complementary for audit Blob archival, not a replacement for
   the purge engine.
3. **PostgreSQL `pg_partman` time-based partitioning** — partition-drop is faster than row-level
   DELETE at scale; added complexity for heterogeneous TTLs per entity type. Revisit when any
   single entity table exceeds 100 M rows.

## References

- GDPR Art. 5(1)(e) storage limitation; Art. 5(2) accountability; Art. 17 right to erasure
- Research §"Right to Erasure and Subject Access Requests"
- ADR-001 §Canonical store; ADR-002 §ttl field; ADR-004 §Right to erasure; GAP-ANALYSIS B3, B5
