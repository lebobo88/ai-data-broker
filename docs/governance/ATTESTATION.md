# Governance Attestation — Enterprise Data Broker (Vertical Slice)

**Date:** 2026-06-30 · **Attestor:** Hydra Supervisor (in-host) · **Governance:** TheEights + AgentSmith
**Subject:** best-of-5 winner (Candidate 2) merged to `src/data_broker`
**AgentSmith decision:** `dec_0o-B65xw6__k` (outcome=**allow**, sealed 2026-06-30) · **TheEights audit.verify:** `ok:true`

This attests that the merged implementation is grounded in the locked decisions (ADR-000), the
architecture (ADR-001..006), and the spec (`specs/PRD.md`, `specs/openapi.yaml`) — no drift.

## Decision conformance (ADR-000)

| Decision | Required | Evidence in winner | ✔ |
|----------|----------|--------------------|---|
| D1 Hybrid | canonical store + live façade + events | materialized SQLite store; write-through `POST /v1/contacts`; in-proc `bus/events.py` emits `contact.changed` | ✔ |
| D2 Stack | Python 3.12 + FastAPI + Pydantic v2 | `pyproject.toml`, FastAPI app `data_broker/main.py` | ✔ |
| D3 Connectors | mocked behind real interface, config swap | `connectors/base.py` Protocol + per-source `connector.py`/`normalizer.py`; `connectors/registry.py` mock\|live | ✔ |
| D4 Consumer API | REST + OpenAPI 3.1 | `/openapi.json` served, 9 paths; matches `specs/openapi.yaml` | ✔ |

## Architecture conformance (ADR-001..006)

| ADR | Control | Evidence | ✔ |
|-----|---------|----------|---|
| 001 | 3-plane hybrid; event on ingest delta | store + façade write path + `bus/events.py` subscriber-capable | ✔ |
| 002 | canonical model w/ externalIds/schemaVersion/extensions/piiTags/lineage; join on email | `models/schemas.py`, `models/db.py`; HMAC `email_hash` join column | ✔ |
| 003 | own OAuth2 AS (client-creds + RFC 7523 assertion); scopes; default-DENY; **server-side** masking; rate limit; WORM | `auth/server.py`, `auth/tokens.py` (assertion signature verify + jti replay), `policy/engine.py` (multi-axis ABAC), `auth/rate_limiter.py`, `policy/audit.py` (WORM); masking in `pii/masker.py` applied in `api/*` before serialization | ✔ |
| 004 | inline PII detect; tiered; scope 0–3 redaction; reversible tokenization; Art.17 erasure; RoPA from registry; WORM | `pii/detector.py`, `pii/pipeline.py`, `pii/vault.py` (Fernet per-subject), `pii/masker.py`; `api/governance.py` `/pii/erase` (key destruction) + `/governance/ropa` + `/governance/audit` | ✔ |
| 005 | Runtime+Normalization split; config mock\|live | per-source `connector.py` (runtime) + `normalizer.py` (normalization); registry config | ✔ |
| 006 | confirmed stack | implemented in Python/FastAPI | ✔ |

## Spec conformance (PRD FR-1..11 / acceptance criteria)

| FR | Evidence | ✔ |
|----|----------|---|
| FR-1 token endpoint, reject unregistered | `auth/server.py` `POST /oauth/token` | ✔ |
| FR-2 JWT required, 401 | `api/deps.py` auth dependency | ✔ |
| FR-3 scope enforced, 403 | `policy/engine.py` + `require_scope` | ✔ |
| FR-4 contacts, PII masked unless :pii (server-side) | `api/contacts.py` + `pii/masker.py` | ✔ |
| FR-5 interactions + cross-source join | `api/interactions.py`, `/v1/contacts/{id}/interactions` HMAC join | ✔ |
| FR-6 write-through + :write scope | `POST /v1/contacts` → mock SF connector | ✔ |
| FR-7 ingest normalize→PII→persist→lineage→event | `ingest/pipeline.py` | ✔ |
| FR-8 Art.17 erasure | `api/governance.py` `/pii/erase` + vault key destroy | ✔ |
| FR-9 RoPA from registry | `/governance/ropa` | ✔ |
| FR-10 WORM audit, admin read | `policy/audit.py` + `/governance/audit` | ✔ |
| FR-11 config-driven connector mode | `connectors/registry.py` | ✔ |

**Quality gates (verifier ground truth):** 79 tests pass on clean install; **100% PII-detection gate PASS**;
ruff 0; mypy 0 (42 files). Re-verified post-merge: **79 passed**, app boots, 9 OpenAPI paths.

## Venom / safety

No Cerberus venom capability triggered: no production deploy, no payment charge, no autonomous email,
no force-push. Build is a local prototype with mocked connectors and synthetic data only.

## Post-research improvement program (2026-06-30, A+B+C — logged)

Driven by `docs/research/GAP-ANALYSIS-azure-research.md`. Best-of-3 (judged + Borda) on the risky
items; single-pass the rest. Test suite grew 120 → **260 passing** (ruff + mypy clean, 60 files).

| Item | Fix/feature | ADR / research | Evidence |
|------|-------------|----------------|----------|
| A1 | GDPR erase cascades to interactions via `email_hash`; single `governance/erasure.py` (best-of-3 winner) | ADR-004 Art.17 | live: erase contact → its interactions gone |
| A2 | AS keypair persisted + `kid` + `GET /.well-known/jwks.json` | ADR-003 | live: JWKS 200, tokens survive restart |
| A3 | RoPA generated from registry (`governance/ropa.py`), de-duplicated | ADR-004 Art.30 | single source of truth |
| A4 | Reversible token (Fernet) + `POST /pii/rehydrate` (pii-scoped) | ADR-004 scope-2 | round-trip test; 403 non-pii |
| A5 | Interaction `pii_tags` persisted (was discarded) | ADR-004 | ingest test |
| A6 | 500 leak fixed; admin HTML escaped (XSS); jti cleanup; quota decision/mutation split | ADR-003 | hardening tests |
| B1 | Outbound per-source dynamic throttling (provider headers + SF Limits API) (best-of-3 winner) | ADR-007, research T5/T7 | `connectors/resilience.py` |
| B2 | Circuit breaker (CLOSED/OPEN/HALF_OPEN) + retry/jitter + canonical-store cached fallback | ADR-007, research T7 | resilience tests |
| B3 | Retention/TTL purge engine + legal hold; `POST /governance/retention/run` | ADR-008 | live 200 |
| B4 | Real cursor pagination (`cursor`/`limit`, real `nextCursor`) | research API design | live: nextCursor present |
| B5 | Cross-system erasure propagation to source delete APIs (live best-effort, audited) | ADR-008 §5, research T4 | propagation tests |
| B6 | Structured JSON logging + `X-Request-ID` correlation + `GET /metrics` | ADR-010, research T7 | live: metrics + request-id |
| B7 | Hash-chained tamper-evident audit + `GET /governance/audit/verify` | research T4 | live: `{ok:true}`; tamper detected |
| C | Design ADRs 007–012 + Azure Bicep IaC (`infra/`) | research T1/T3/T8 | design artifacts |

All best-of-3 winners selected by supervisor review of the actual code + Borda over per-candidate
test rigor/correctness. Candidate copies preserved under `.hydra/tranche-a|b/`. Governance MCP was
down this session → recorded locally (`IMPROVEMENT-PROGRAM-DECISION.md`); re-seal in TheEights +
AgentSmith via `/mcp` reconnect.

## Post-merge hotfix (2026-06-30, logged)

Live `uvicorn` boot surfaced a defect the unit suite (TestClient) missed: the FastAPI lifespan ran
the ingest pipeline — which uses `asyncio.run()` internally — inside the already-running ASGI event
loop, raising `asyncio.run() cannot be called from a running event loop`. **Fix:** `src/data_broker/main.py`
now runs ingest via `asyncio.to_thread(...)` with its own session (3-line change). Server then boots
clean (`Application startup complete`, ingest seeded 3 contacts + 3 interactions). Live verification:
reader sees masked `a***@***.com`; pii-client sees `alice.johansson@acme-corp.com`; cross-source
`/v1/contacts/{id}/interactions` returns 2 Genesys interactions joined on email; no-token → 401.

## Outstanding (logged, not drift)

Two runner-up grafts deferred to v0.2 (see BEST-OF-5-DECISION.md): C3's richer PII detector
(IBAN/Luhn/SSN) and C5's `runtime/`+`normalization/` sub-package structure. `datetime.utcnow()`
deprecation warnings to be migrated to timezone-aware UTC.

**Attestation result: PASS — implementation is anchored to the architecture decisions and specs.**
