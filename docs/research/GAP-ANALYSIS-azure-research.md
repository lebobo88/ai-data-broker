# Gap Analysis — Azure Research Doc vs. Implemented Broker

**Date:** 2026-06-30 · **Author:** Hydra Supervisor (in-host)
**Inputs:** external research `Designing a Central Enterprise Data Broker and Governance Layer on
Azure for M365, Salesforce, Jira, and Genesys Cloud.md`; our ADR-000..006; code inventory of
`src/data_broker` (best-of-5 winner, Candidate 2).
**Method:** 3 parallel Explore passes (digest research · inventory implementation · catalogue prior
decisions) → triage every research recommendation as **validated / bug / net-new**.

## 1. The research validates our architecture

Nearly every recommendation in the external doc is already ratified in our ADRs and (mostly) built:
hybrid 3-plane topology; broker-owned canonical model with sources mapping *into* it; **REST +
OpenAPI over GraphQL** (the doc is explicitly contrarian here, matching ADR-000 D4); NIST SP 800-207
zero trust with the **broker running its own OAuth2 AS**; RFC 7523 client assertions; **server-side
role-based PII masking** before egress; `{source}:{entity}:{action}[:{field}]` scopes; default-DENY
ABAC via an OPA-style PEP; WORM audit; per-consumer rate limiting; **build-not-buy justified by
Genesys** (no iPaaS covers it); Presidio for PII; managed-identity / Key Vault credential custody;
canonical `email` join key. The doc's phased roadmap (integrate one source first — Salesforce/Genesys
— then harden, then scale) mirrors our vertical-slice approach.

**Conclusion:** the research is strong external corroboration of the chosen design. The value it adds
is (2) catching where the *code* falls short of the *decisions*, and (3) a handful of net-new ideas.

## 2. Bugs & claims-vs-reality the cross-check surfaced (Tranche A/B)

The inventory found defects and comments that overstate the implementation:

| ID | Severity | Issue | Evidence |
|----|----------|-------|----------|
| A1 | **High (compliance)** | GDPR erase does **not cascade** to a contact's interactions (linked by `email_hash`); they survive erasure | `api/governance.py` erases only `id==subject_id`; logic duplicated in `ui/routes.py` |
| A2 | High | AS RS256 keypair **regenerated every process** → all tokens invalid on restart; no JWKS/`kid`/rotation | `auth/tokens.py` |
| A3 | Medium | RoPA is a **hardcoded static list**, duplicated in API + UI, while comments claim "from the registry, never hand-maintained" | `api/governance.py`, `ui/routes.py` |
| A4 | Medium | Reversible tokenization (scope-2) + `/pii/rehydrate` is **stubbed but advertised**; endpoint doesn't exist | `pii/masker.py` returns `[tok:<hash>]` |
| A5 | Medium | Interaction **PII tags discarded** — detector runs then result dropped; only contacts get `pii_tags` | `pii/pipeline.py` |
| A6 | Medium | 500 handler leaks `str(exc)`; admin HTML built via f-strings (XSS surface); `jti_store` unbounded; quota side-effect in `evaluate()`; duplicated erase/RoPA logic | `main.py`, `ui/routes.py`, `policy/engine.py` |

Research-aligned capability gaps (the doc emphasizes these; we lack them):

| ID | Research basis | Gap |
|----|----------------|-----|
| B1 | Theme 5 & 7 (dynamic throttling, Salesforce Limits API, Genesys page-size limits, Jira per-endpoint) | **No outbound (broker→source) rate limiting** at all |
| B2 | Theme 7 (circuit breakers, cached fallback) | `base.py` docstrings claim retry/circuit-breaker; **none implemented** |
| B3 | Theme 4 (retention, minimization) | ADR-004 retention schedule exists; **nothing enforces TTL/purge** |
| B4 | API design | **Pagination stubbed** — `nextCursor` always `None` |
| B5 | Theme 4 (erase across sources) | Erasure **not propagated** to source native deletion APIs |
| B6 | Theme 7 (p95/p99, PII-access counts, dashboards) | **Observability minimal** — stdout INFO only |
| B7 | Theme 4 (comprehensive audit) | WORM is append-only *by convention*; **no tamper-evidence** (hash-chain) |

## 3. Net-new strategic ideas worth adopting (Tranche C — design)

Ideas in the research not previously in our ADRs, captured as design ADRs:

- **C1 Dual-path hot/cold + 3-tier caching** — persist all raw events to internal store (ADX/Cosmos),
  call SaaS only for anomalies/summaries; APIM response cache + domain cache + adaptive indexing. → ADR-009
- **C2 Real CDC from sources** — SF Pub/Sub (gRPC/Avro), Genesys Notifications, Jira webhooks, Graph
  delta/change-notifications + delta-sweep backstop (all `subscribe()` are stubs today). → ADR-007/009
- **C3 Real Presidio** integration (keep deterministic fallback). → ADR-004 update
- **C4 Multi-tenancy runtime** — `tenant_id`, row-level security, per-tenant quota/policy/isolation. → ADR-011
- **C5 MDM / golden-record** identity resolution beyond exact-email match (Informatica lesson). → ADR-011
- **C6 ABAC → external OPA + ML risk ("CAF")** and **AI-governance of the L3 LLM arbitrator**
  (model card, prompt-injection controls) — a gap in our own docs. → ADR-012
- **C7 DR/RPO-RTO, FinOps, Azure Bicep IaC** for the documented topology. → ADR-007/`infra/`
- **C8 Developer portal** with Entra Graph client lifecycle + usage/rate-limit dashboards.

## 4. What the research did NOT improve (we already had it / it omits)

The doc is **silent** on: concrete retention schedules (we specify them, ADR-004); automated
testing/CI strategy (we have a 120-test suite + PII-coverage gate); a formal RoPA artifact (we name
it, Art. 30); numeric SLA/SLO targets. It also floats Power Apps for the management UI — we already
shipped a server-rendered admin + portal console. No change needed for these.

## 5. Program

Execute **A+B+C**: best-of-3 (judged + Borda) on the riskiest items (A1 erase-cascade, B1 outbound
throttling, B2 circuit breaker); single engineering pass on A2–A6 and B3–B7; Tranche C as design
ADRs (007–012) + `infra/` Bicep. Governed via TheEights + AgentSmith; existing 120 tests stay green.
See `plans/majestic-gliding-feigenbaum.md` for the execution model.
