# Best-of-5 Decision Record — Enterprise Data Broker

**Date:** 2026-06-30 · **Stage:** `data-broker-vertical-slice` · **Run:** `db-bo5-2026-06-30`
**Method:** 5 parallel engineering candidates → independent verifier → 3-judge panel (diverse lenses) → Borda count
**Rubric:** `.hydra/best-of-5/RUBRIC.md` (7 weighted dimensions) · **Spec:** `specs/PRD.md` + `specs/openapi.yaml`

## Outcome — Candidate 2 (Security-first / Zero-Trust) wins unanimously

### Borda tally (rank 1=4 … rank 5=0)

| Candidate | Emphasis | Judge A (sec) | Judge B (arch) | Judge C (ops) | **Borda** | Avg weighted |
|-----------|----------|:---:|:---:|:---:|:---:|:---:|
| **C2** | Security-first | 1 | 1 | 1 | **12** 🏆 | 8.95 |
| C3 | GDPR-first | 2 | 3 | 2 | 8 | 8.04 |
| C5 | Event-driven DDD | 3 | 2 | 4 | 6 | 7.46 |
| C1 | Hexagonal | 4 | 4 | 3 | 4 | 6.98 |
| C4 | Pragmatic | 5 | 5 | 5 | 0 | 5.05 |

C2 is a Condorcet winner — ranked #1 by every judge on every primary lens.

### Why C2 won

- **Only candidate that cryptographically verifies the RFC 7523 JWT bearer assertion** against the
  registered consumer's public key (others skip verification or only presence-check) — closes the
  spoofing gap in ADR-003's STRIDE model.
- **Real multi-axis ABAC PolicyEngine** (scope + IP allowlist + assurance tier + daily quota +
  rate-limit), default-DENY, mask-level output driving **server-side** redaction.
- **Genuine pseudonymized-store cross-source join** on HMAC-SHA256 `email_hash` (indexed, never
  plaintext) — the only candidate that satisfies the join *and* the no-plaintext-at-rest requirement.
- **Fernet per-subject encryption** with **true cryptographic erasure** (key destruction) for GDPR
  Art. 17 — vs C4's plaintext vault + string-overwrite "erasure".
- **79 tests pass on a clean install**, ruff 0, mypy 0 (42 files). Per-connector Runtime+Normalization
  split, config-driven `mock|live`.

### Verifier-surfaced disqualifiers for others

- **C4 / C5** failed clean install (missing `email-validator`/`pydantic[email]` in declared deps) —
  violates NFR-3 / acceptance criterion 8 (reproducible from clean checkout).
- **C3** (richest PII detector — IBAN/Luhn/SSN, column lineage) explicitly skips client credential
  verification — strong on D3, weak on D2.
- **C5** (cleanest ADR-005 runtime/normalization split) joins on plaintext email and fails clean install.

## Synthesis notes (grafting opportunities for v0.2)

The winner is merged as-is. Two runner-up strengths are logged as follow-ups, NOT applied now:

1. **From C3** — port the richer PII detector (IBAN/Luhn checksum, SSN T1 tagging, dedicated
   `taxonomy`/`tokenizer`/`lineage` modules) onto C2's vault for broader detection coverage.
2. **From C5** — adopt the explicit `connectors/runtime/` + `connectors/normalization/` sub-package
   structure with Protocol-typed layers for maximum ADR-005 fidelity when adding live Jira/M365.

## Merge

Candidate 2 merged to `data-broker/src/data_broker`, `data-broker/tests`, `pyproject.toml`,
`requirements.txt`. Post-merge verification: **79 passed** (clean venv install, ruff/mypy green).
All 5 candidates preserved under `.hydra/best-of-5/` for replay/audit.

> Note: harness `agentsmith.pp.borda_count` and `pp.best_of_start` were degraded (`pp-mcp-unavailable`)
> in this environment; the best-of-5 was executed in-host as an agent team (engineer sub-agents +
> verifier + judge panel) with Borda computed from the panel rankings. Provenance recorded in TheEights.
