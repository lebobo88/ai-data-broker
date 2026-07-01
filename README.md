# Enterprise Data Broker

A central, governed data-integration service that sits inside an enterprise (M365 / Azure) and
connects to **Salesforce, Genesys Cloud, Jira, and Microsoft 365**, so custom apps and internal
tools **integrate once with the broker** instead of each rebuilding every source integration.

Secure by default · **Zero Trust** · own **RBAC + identity** for consumer apps · inline **PII/GDPR**
scrubbing, redaction, and right-to-erasure.

> Built by the **Hydra** agent mesh (supervisor-orchestrated, in-host): ExecutiveSuite + MarketBliss
> squads for deep research, the engineering team for a **best-of-5** implementation, governed
> end-to-end by **TheEights** (memory + policy) and **AgentSmith** (decision records + invariants).

---

## How this was built (provenance)

| Phase | What happened | Artifacts |
|-------|---------------|-----------|
| 0 · Charter | 4 architecture decisions locked with the operator; sealed to TheEights | `docs/architecture/ADR-000-charter-and-decisions.md` |
| 1 · Research | 5 parallel squad streams (CTO, CISO, CDO, CSO, Integration) ran deep web research | `docs/research/01..05` |
| 2 · Architecture | Research synthesized into 6 ADRs (system, canonical model, identity/RBAC, PII/GDPR, connectors, stack) | `docs/architecture/00-research-synthesis.md`, `ADR-001..006` |
| 3 · Spec | PRD (FR-1..11) + OpenAPI 3.1 contract authored as the conformance target | `specs/PRD.md`, `specs/openapi.yaml` |
| 4 · Best-of-5 | 5 engineering candidates built in parallel, independently verified, judged by a 3-judge panel + Borda | `.hydra/best-of-5/`, `docs/governance/BEST-OF-5-DECISION.md` |
| 5 · Governance | Winner attested against ADRs + spec via TheEights + AgentSmith; audit sealed | `docs/governance/ATTESTATION.md` |

## Locked architecture decisions (ADR-000)

- **D1 Hybrid data architecture** — canonical materialized store for cross-source reads + live façade
  for writes/volatile + event bus for change propagation. Prototype = a vertical slice.
- **D2 Stack** — **Python 3.12 + FastAPI + Pydantic v2** (operator-confirmed; runs fully local, lifts
  to Azure by config).
- **D3 Connectors** — mocked behind real interfaces; swap to live by config.
- **D4 Consumer API** — REST + OpenAPI 3.1.

## What the platform does

- **One integration surface.** REST + OpenAPI 3.1; consumers code against a stable **canonical model**
  (Account, Contact, Interaction, Case, Agent, Activity) — source churn is absorbed by the connector
  Normalization layer.
- **Zero Trust + own RBAC.** Broker runs its own OAuth2 authorization server (client-credentials +
  RFC 7523 JWT bearer assertion; mTLS/DPoP extension point). Scopes `{source}:{entity}:{action}[:{field}]`,
  additive roles, a Policy-Enforcement-Point doing **server-side field masking before egress**,
  per-consumer rate limits, and a WORM audit of every decision.
- **PII/GDPR by design.** Inline, default-DENY PII detection → tier tagging → per-consumer scope 0–3
  redaction (suppress / mask / reversible-token+rehydrate / plaintext) → pseudonymized store with
  column-level lineage → **Art. 17 right-to-erasure** (cryptographic key destruction) → **Art. 30 RoPA**
  generated from the registry.
- **Cross-source unification.** e.g. join a Salesforce Contact to its Genesys Interactions on `email`.
- **Change events.** Every ingest delta publishes a typed `ChangeEvent`; consumers subscribe instead
  of polling.

## Vertical slice (prototype scope)

`BrokerContact` (Salesforce) + `BrokerInteraction` (Genesys), joined on `email`, exercised end-to-end:
connector auth → fetch → PII scrub → canonical map → materialized read → live write-back → event
fan-out → scoped+masked egress → audit. Jira + M365 connectors are scaffolded against the same
interface (mocked) to prove extensibility.

## Run it

The winning best-of-5 implementation lives in `src/` with its own README. Quickstart:

```bash
pip install -e ".[dev]"
python -m data_broker        # seeds mock data + starts the API
# open http://localhost:8000/docs  (OpenAPI 3.1)
pytest -q                    # includes the required 100% PII-detection gate
```

_(Exact command confirmed in `src/README.md` after the winner merge.)_

## Repository layout

```
data-broker/
├── README.md                    ← you are here
├── specs/                       PRD.md · openapi.yaml
├── docs/
│   ├── research/                01..05 squad research briefs
│   ├── architecture/            00-synthesis · ADR-000..006
│   └── governance/              BEST-OF-5-DECISION.md · ATTESTATION.md
├── src/                         winning implementation (merged from best-of-5)
└── .hydra/best-of-5/            all 5 candidates + RUBRIC.md (preserved)
```

## Production hardening (beyond the prototype)

Azure mapping (ADR-001): APIM ingress · Container Apps + Managed Identity · PostgreSQL + Redis +
Service Bus/Event Grid (private endpoints) · Key Vault per-source secrets · Log Analytics WORM audit.
Live connectors swap in by config (`CONNECTOR_MODE=live`). Presidio + custom recognizers for PII;
OPA/Cedar for policy at scale; mTLS/DPoP for highest-assurance consumers.
