# PRD — Enterprise Data Broker (Prototype, Vertical Slice)

**Date:** 2026-06-30 · **Owner:** Hydra Supervisor · **Governs build:** ADR-000..006
**Language is RFC 2119 normative.**

## 1. Problem & goal

Custom apps and internal tools each rebuild integrations to Salesforce, Genesys, Jira, and M365.
The broker MUST provide one governed integration surface so consumers integrate once. The prototype
MUST demonstrate the full platform horizontally on a vertical slice and run fully locally.

## 2. In-scope (prototype)

- Canonical model entities **BrokerContact** + **BrokerInteraction**, joined on `email` (ADR-002).
- **Salesforce + Genesys** connectors wired end-to-end (mocked behind real interfaces); **Jira + M365**
  connectors registered as mocks proving extensibility (ADR-005).
- **REST + OpenAPI 3.1** consumer API (ADR-000 D4).
- Broker **OAuth2 token endpoint** (client_credentials + JWT bearer assertion) and **RBAC/scopes** with
  **OPA-style server-side field masking** (ADR-003).
- **PII pipeline**: inline detection, tier tagging, per-consumer scope 0–3 redaction, reversible
  tokenization, column-level lineage, `/pii/erase` (Art. 17), RoPA endpoint, WORM audit (ADR-004).
- **Change events**: in-process bus publishing `<entity>.changed`; consumer subscription stub (ADR-001).
- Fully local: SQLite, in-proc bus/cache, local secret store, injected dev principal.

## 3. Out-of-scope (prototype)

Live source credentials; real Azure provisioning; production-grade mTLS/DPoP (stubbed extension point);
GraphQL surface; UI beyond the OpenAPI docs page.

## 4. Functional requirements

- **FR-1** The broker MUST expose `POST /oauth/token` issuing a broker JWT with granted scopes; it MUST
  reject unregistered clients and unsupported grant types.
- **FR-2** Consumer requests MUST present a valid broker JWT; missing/expired/invalid tokens MUST yield `401`.
- **FR-3** Authorization MUST be enforced per scope `{source}:{entity}:{action}[:{field_group}]`; a request
  lacking the required scope MUST yield `403`.
- **FR-4** `GET /v1/contacts` and `GET /v1/contacts/{id}` MUST return canonical `BrokerContact` records from
  the materialized store, with PII fields **masked or omitted** unless the caller holds the matching
  `:pii` scope and assurance tier. Masking MUST happen server-side before serialization.
- **FR-5** `GET /v1/interactions` MUST return `BrokerInteraction` records; `GET /v1/contacts/{id}/interactions`
  MUST return interactions joined to the contact by `email`.
- **FR-6** `POST /v1/contacts` MUST write through the live façade to the (mock) Salesforce connector and
  return the canonical record; writes MUST require a `:write` scope.
- **FR-7** Ingestion MUST normalize source payloads to the canonical model, run the PII pipeline, persist
  pseudonymized records, record column-level lineage, and publish a `contact.changed`/`interaction.changed`
  event.
- **FR-8** `POST /pii/erase/{subjectId}` MUST tombstone the subject's canonical records, destroy their
  token vault keys, emit deletion signals, and write an immutable erasure-completion audit record.
- **FR-9** `GET /governance/ropa` MUST return Records of Processing generated from the connector/schema
  registry (entities, field paths, PII annotations, lawful basis).
- **FR-10** Every authorization decision and every PII access MUST append to a WORM audit log readable via
  `GET /governance/audit` (admin scope only).
- **FR-11** Connector selection MUST be config-driven (`CONNECTOR_MODE=mock|live` per source); swapping to
  live MUST NOT require code changes to the API or normalization layers.

## 5. Non-functional requirements

- **NFR-1 Zero Trust:** no static secrets in code/env; default-DENY authz; per-request verification.
- **NFR-2 Security:** per-consumer rate limiting; all PII tiered; audit append-only.
- **NFR-3 Runs locally:** `pip install` + one command boots the API at `http://localhost:8000` with seeded
  mock data; `/docs` serves OpenAPI 3.1.
- **NFR-4 Tested:** pytest suite; **a PII-coverage fixture test asserting 100% detection of seeded PII MUST
  pass** (required gate, ADR-004); authz allow/deny tests; ingest→read→event happy path.
- **NFR-5 Quality:** ruff clean, mypy clean on `src/`.

## 6. Acceptance criteria (demoable)

1. Boot locally in one command; `/docs` shows the OpenAPI 3.1 contract.
2. Obtain a token via `POST /oauth/token` for a seeded consumer with `data-reader` role.
3. `GET /v1/contacts` returns contacts with **email masked** (`j***@***`); with a `data-reader-pii`
   consumer the same call returns **unmasked** email — proving server-side per-consumer redaction.
4. `GET /v1/contacts/{id}/interactions` returns Genesys interactions joined on email — proving cross-source.
5. `POST /v1/contacts` write-through returns the canonical record and emits a `contact.changed` event.
6. `POST /pii/erase/{subjectId}` removes the subject and a subsequent read returns `404`; audit shows the
   erasure record.
7. `GET /governance/ropa` returns processing records; `GET /governance/audit` (admin) shows decisions.
8. `pytest` passes, including the PII-coverage gate; ruff + mypy clean.

## 7. Definition of done

All FR + NFR met; acceptance criteria 1–8 reproducible from a clean checkout; OpenAPI contract matches
`specs/openapi.yaml`; artifacts attested against ADRs via TheEights + AgentSmith (Phase 5).
