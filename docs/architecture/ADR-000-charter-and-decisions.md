# ADR-000 — Project Charter & Locked Decisions

**Status:** Accepted
**Date:** 2026-06-30
**Supervisor:** Hydra (impersonated in-host) routing via skills, sub-agents, agent teams
**Governance:** TheEights (memory + policy) + AgentSmith (decision records / invariants)

## Mission

Build a central **Enterprise Data Broker** service that sits inside an enterprise
infrastructure (M365 / Azure) and provides a single, governed integration surface to
**Salesforce, Genesys Cloud, Jira, and Microsoft 365**. Custom apps and internal tools
integrate once with the broker instead of each re-implementing every source integration.

Non-negotiable platform properties:
- Secure by default; enterprise best practices throughout.
- **Zero Trust** (verify explicitly, least privilege, assume breach).
- **PII / GDPR** scrubbing, classification, redaction, retention, right-to-erasure.
- The broker has **its own RBAC + identity** for authorizing consumer apps.

## Locked Decisions (operator-approved 2026-06-30)

| # | Decision | Choice | Rationale |
|---|----------|--------|-----------|
| D1 | Core data architecture | **Hybrid** — canonical materialized store for cross-source reads; live façade for writes/volatile data; event bus for change propagation | Most enterprise-realistic; prototype implements a vertical slice |
| D2 | Implementation stack | **Python 3.12 + FastAPI + Pydantic v2** (operator-confirmed 2026-06-30; runtime fully local, lifts to Azure by config) | CTO score 9.2 vs 6.7; eliminates 4 top integration risks |
| D3 | Source connectors | **Mocked behind real interfaces** — real connector abstraction + auth flows + canonical mappers, simulated source responses; swap to live by config | Demonstrates full architecture without live tenant creds |
| D4 | Consumer API surface | **REST + OpenAPI 3.1** | Broadest consumer compatibility, easiest to secure + document |

## Build Plan (phased)

1. **Research** — ExecutiveSuite (CTO/CISO/CDO/CAIO/CSO) + MarketBliss + deep web research across:
   technical patterns, competitive landscape, zero-trust/RBAC/identity, PII-GDPR governance, source-connector specifics.
2. **Architecture** — synthesize ADRs (C4, canonical model, security/identity, stack recommendation). Operator confirms stack (D2).
3. **Spec** — PRD + OpenAPI 3.1 contract + acceptance criteria, recorded in TheEights.
4. **Implementation** — pair-programmer **best-of-5** on the chosen architecture; Borda-judged winner merged.
5. **Governance** — every artifact attested against decisions/specs via TheEights + AgentSmith; no drift.

All work lives entirely under `data-broker/`.
