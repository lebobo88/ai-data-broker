# ADR-006 — Implementation Stack

**Status:** ACCEPTED (operator-confirmed 2026-06-30 — ADR-000 D2; runtime: fully local, lifts to Azure by config) · **Date:** 2026-06-30 · **Refs:** research 01

## Context

ADR-000 D2 deferred the stack to research + CTO/architect, operator to confirm before best-of-5.

## Recommendation: **Python 3.12 + FastAPI + Pydantic v2**

CTO weighted decision score **9.2** vs **6.7** for both .NET 8 and Node/NestJS.

| Criterion | Python/FastAPI | .NET 8 | Node/TS |
|-----------|----------------|--------|---------|
| Connector SDKs (4 sources) | ✅ simple-salesforce, PureCloudPlatformClientV2, atlassian-python-api, msgraph-sdk | ⚠️ Graph native, others thinner | ⚠️ varied |
| PII tooling | ✅ Presidio native middleware | ❌ no native equiv | ❌ |
| OpenAPI 3.1 | ✅ auto-generated from types | ⚠️ Swashbuckle | ⚠️ decorators |
| Entra integration | ✅ `fastapi-azure-auth` (~10 lines) | ✅ first-class | ⚠️ |
| Speed-to-prototype | ✅ fastest | ⚠️ | ⚠️ |
| OPA / policy | ✅ `opa` client / embedded | ✅ | ✅ |

**Why #1:** simultaneously eliminates the four biggest integration risks — connector SDK coverage,
PII scrubbing, OpenAPI generation, Entra auth — with the fastest time-to-runnable-prototype.

**Kill criteria (revisit):** team becomes .NET-majority (3+ senior), or the broker is absorbed into
a Microsoft product context where .NET is mandated.

## Proposed prototype stack

| Concern | Choice |
|---------|--------|
| Language/runtime | Python 3.12, async |
| API | FastAPI + Pydantic v2 (auto OpenAPI 3.1) |
| Validation/models | Pydantic v2 (canonical model + DTOs) |
| Persistence | SQLAlchemy 2.x + SQLite (prototype) → PostgreSQL (prod) |
| PII | Presidio (+ deterministic fallback recognizers) |
| Authz | OPA (rego) or embedded policy module; python-jose for JWT |
| Cache/bus | in-process (prototype) → Redis + Service Bus (prod) |
| Tests | pytest (incl. PII-coverage fixture gate) |
| Tooling | ruff + mypy; uvicorn |

## Decision pending

Operator confirms Python/FastAPI (default), or selects .NET 8 / Node-TS. The best-of-5 candidates
are generated in the confirmed stack.
