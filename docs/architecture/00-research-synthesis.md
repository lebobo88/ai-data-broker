# Research Synthesis — Enterprise Data Broker

**Date:** 2026-06-30 · **Supervisor:** Hydra (in-host) · **Streams:** 5 (CTO, CISO, CDO, CSO, Integration)
**Inputs:** `docs/research/01..05` · **Governs:** ADR-001..006

This synthesis consolidates the five research streams into the design decisions that the
ADRs formalize and the best-of-5 implementation must satisfy. Every claim traces to a
research brief in `docs/research/`.

## Convergent conclusions

1. **Hybrid is correct and Microsoft-backed.** Canonical materialized store (Azure PostgreSQL,
   private endpoint) for cross-source reads + live façade (Container Apps) for writes/volatile
   fields + event bus (Service Bus/Event Grid) for change propagation. APIM is the sole public
   surface. (01)

2. **Build is justified by Genesys.** No unified-API/iPaaS vendor (Merge, Nango, Workato, MuleSoft)
   natively covers Genesys Cloud. The differentiating connector cannot be outsourced. (04)

3. **The broker owns the canonical semantic model.** Salesforce `Lead`, Genesys `Contact`,
   Jira `Issue` map *into* the broker's enterprise model — never the reverse (Denodo lesson). (04)

4. **Connector = Runtime Layer + Normalization Layer**, separately versioned (Nango lesson). The
   Runtime Layer owns auth/pagination/rate-limit/retry; the Normalization Layer owns field
   mapping + PII tagging + lineage tokens. (01, 04, 05)

5. **Security is structural, not policy-only.** Zero static secrets (Managed Identity + JWT bearer
   assertions), OPA Policy-Enforcement-Point performs field-level masking server-side *before*
   egress, immutable audit + per-consumer rate limits from sprint 1. (02)

6. **PII scrubbing is inline and default-DENY.** Presidio 3-layer detection runs before the
   canonical write; per-consumer redaction via ABAC scope 0–3; column-level lineage enables
   Art. 17 right-to-erasure; RoPA auto-generated from the schema registry. (03)

## Vertical slice (operator-locked scope)

`BrokerContact` (Salesforce Contact/Lead) + `BrokerInteraction` (Genesys Conversation), joined on
`email`. This single slice exercises the entire platform horizontally: connector auth → fetch →
PII scrub → canonical map → materialized read → live write-back → event fan-out → scoped+masked
egress → audit. Jira and M365 connectors are scaffolded against the same interface (mocked) to
prove extensibility, but only the two slice entities are wired end-to-end.

## Cross-stream design table

| Concern | Decision | Source |
|---------|----------|--------|
| Topology | APIM → Container Apps (API + workers) → PostgreSQL + Redis + Service Bus, all private | 01 |
| Canonical entities | Account, Contact, Interaction, Case, Agent/User, Activity (+`externalIds`, `schemaVersion`, `extensions`) | 01, 05 |
| Cross-source join | `email` (Contact/User), `orgId` (Contact↔Org) | 05 |
| Consumer auth | Tier1 Managed Identity · Tier2 OAuth2 CC + JWT bearer (RFC 7523) · Tier3 +mTLS (RFC 8705)/DPoP (RFC 9449) | 02 |
| Authorization | Broker's own OAuth2 AS; scopes `{source}:{entity}:{action}[:{field}]`; OPA PEP + ABAC | 02 |
| Broker→source auth | Per-source Key Vault namespace; Managed Identity read; Redis token cache w/ refresh; Event Grid rotation | 02, 05 |
| PII detection | Presidio: regex+checksum → DeBERTa NER → LLM arbitration (low-confidence only) | 03 |
| Redaction | ABAC scope 0–3: suppress → mask → reversible token (+rehydration) → plaintext+audit | 03 |
| Erasure | Column-level lineage; resolve subject→entities→dispatches; tombstone; destroy vault keys; WORM record | 03 |
| Connector iface | `list / get / query / subscribe / bulkExport`; Runtime + Normalization layers | 04, 05 |
| Event taxonomy | Define first: `contact.resolved`, `interaction.started`, `case.updated`, `*.changed` (Segment lesson) | 04 |

## Top risks carried into implementation

- **Canonical schema lock-in** → `extensions{}` JSONB overflow + `schemaVersion` on every entity. (01)
- **PII false negatives** → custom recognizers per source + fixture test suite asserting 100% detection. (01, 03)
- **Source rate-limit collapse** → Bulk APIs for backfill, CDC/delta for steady-state, circuit breaker isolates ingest from live path. (01, 05)
- **Silent subscription expiry** (Graph 3-day, Jira webhook ~30-day) → scheduled delta-sweep backstop. (05)
