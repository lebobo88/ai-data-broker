# ADR-004 — PII / GDPR Governance Pipeline

**Status:** Accepted · **Date:** 2026-06-30 · **Implements:** ADR-000 (scrub/cleanse PII+GDPR) · **Refs:** research 03

## Decision

PII governance is an **inline, default-DENY** filter on every ingress, plus a per-consumer redaction
gate on every egress. Privacy by design/default (GDPR Art. 25): PII is withheld unless a positive
rule permits it.

### Detection — Microsoft Presidio, self-hosted, 3 layers

1. **Regex + checksum** (<1ms): SSN, IBAN, credit card (Luhn), email, phone.
2. **NER** (<50ms): spaCy/DeBERTa for PERSON, LOCATION, ORG, contextual PII.
3. **LLM arbitration** (async, low-confidence spans 0.4–0.7 only) — off the main path.

Custom recognizers per source domain (account numbers, case refs) are **mandatory** — Presidio
defaults miss domain PII (risk-2). A fixture test suite asserts 100% detection on synthetic data
before any connector is enabled.

### PII taxonomy (sensitivity tiers)

| Tier | Examples | Default treatment |
|------|----------|-------------------|
| T1 critical | SSN, financial acct, health | vaulted token (HSM); plaintext only Scope 3 + DPA |
| T2 high | email, phone, full name, recording URL | reversible token (FF1) / partial mask |
| T3 moderate | city, job title, org | mask / passthrough by scope |
| T4 low | country, language | passthrough |

### In-flight pipeline

```mermaid
flowchart LR
  IN[Ingress event] --> NORM[Schema normalize]
  NORM --> DET[Detect L1/L2/L3]
  DET --> TAG[Tag: type, tier, confidence, fieldPath]
  TAG --> TOK[Tokenize/mask per tier\nFF1 reversible | vaulted | mask]
  TOK --> STORE[(Canonical store\npseudonymized + TTL)]
  TOK --> LIN[Column-level lineage record]
  STORE --> EG[Egress request]
  EG --> POL[Policy engine: consumer scope x entity x field]
  POL --> OUT[Scoped + masked response]
  POL --> AUD[(WORM audit)]
  LIN --> AUD
```

### Per-consumer redaction (ABAC scope 0–3)

| Scope | Sees | Mechanism |
|-------|------|-----------|
| 0 | suppressed / aggregated | omit or bucketize |
| 1 | pattern-masked | `j***@***.com` |
| 2 | reversible token + rehydration API (in-perimeter) | FF1 token; `/pii/rehydrate` |
| 3 | plaintext + mandatory audit | requires signed DPA + lawful basis |

Scope is a contractual assignment in the consumer registry — never self-declared.

### Right to erasure (Art. 17)

Depends on **column-level lineage**. Protocol: resolve `subjectId → entityInstanceIds →
consumerDispatches[]`; tombstone canonical records; emit deletion signals to each consumer; rotate/
destroy the subject's vault keys (cryptographic erasure of tokens); write an immutable erasure-
completion record. Audit metadata (timestamps, anonymized event ids) survives erasure to satisfy
Art. 5(2) accountability.

### Records of Processing (Art. 30)

RoPA is a **materialized view of the schema/connector registry** (event types, field paths, PII
annotations, lawful basis) — never a hand-maintained spreadsheet.

## Prototype scope

Presidio (or a deterministic recognizer set if Presidio unavailable in the sandbox) for T1/T2 on
`BrokerContact` + `BrokerInteraction`; FF1-style reversible tokenization + masking; scope 0–3
redaction at egress; lineage table; `/pii/erase/{subjectId}` implementing the protocol against the
canonical store; WORM audit; RoPA endpoint generated from the registry. Detection-coverage fixture
test is a required gate.

## Consequences

- **+** Compliance is auditable (RoPA + WORM + provable erasure); masking centralized server-side.
- **−** Tokenization + lineage add write-path cost; mitigated by tiering (only tagged fields tokenized).
