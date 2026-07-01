# ADR-002 — Canonical Data Model

**Status:** Accepted · **Date:** 2026-06-30 · **Implements:** ADR-000 D1 · **Refs:** research 01, 05

## Decision

The broker owns the enterprise semantic model. Source schemas map **into** it (Denodo lesson).
Six root entities, each carrying cross-cutting governance fields.

### Cross-cutting fields (on every entity)

| Field | Type | Purpose |
|-------|------|---------|
| `id` | string (broker URN `db:contact:<uuid>`) | broker-owned stable id |
| `externalIds` | map<source, sourceId> | cross-system key resolution |
| `schemaVersion` | int | forward compatibility |
| `extensions` | JSONB | overflow bag — fields not yet promoted (anti-lock-in) |
| `source` | enum | originating system of record |
| `piiTags` | map<fieldPath, {type,tier}> | drives redaction (ADR-004) |
| `lineage` | object | connector + normalization map versions, ingest ts |
| `createdAt`/`updatedAt`/`ttl` | ts | retention governance |

### Entities

- **BrokerAccount** — org/company. SF `Account`, Genesys `ExternalOrganization`.
- **BrokerContact** *(PII)* — person. SF `Contact`/`Lead`, Genesys `ExternalContact`, Jira `User`, Graph `User`. PII: `name`, `email`, `phone`. Join key: `email`.
- **BrokerInteraction** *(PII)* — contact-center/comms event. Genesys `Conversation`, Graph `Message`/`Event`. PII: `recordingUrl`, participant identifiers.
- **BrokerCase** *(PII)* — work/ticket item. SF `Case`, Jira `Issue`. PII: `description`, `reporterEmail`.
- **BrokerAgent** — internal user/agent. SF `User`, Genesys `User`, Jira `User`, Graph `User`.
- **BrokerActivity** *(PII)* — note/task/email body. PII: `body`.

### Cross-source resolution

`email` is the canonical join key for Contact/Agent identity across all four sources. `orgId`
links Contact→Account in Salesforce and Genesys. Resolution is performed in the Normalization
Layer at ingest; `externalIds` records every source key so a single `BrokerContact` aggregates its
Salesforce, Genesys, Jira, and Graph representations.

### Vertical-slice subset (operator-locked)

Only **BrokerContact** (Salesforce) and **BrokerInteraction** (Genesys) are wired end-to-end and
joined on `email`. Remaining entities are defined in the model and scaffolded as mocked connectors
to prove extensibility.

## Consequences

- **+** Consumers code against one stable model; source churn absorbed by Normalization Layer.
- **+** `extensions{}` + `schemaVersion` prevent premature lock-in (risk-1 mitigation).
- **−** Mapping conflicts (e.g. SF Lead vs Contact) need explicit normalization rules per source.
