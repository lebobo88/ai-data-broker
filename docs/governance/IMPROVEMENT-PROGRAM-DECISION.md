# Decision Record — Post-Research Improvement Program

**Date:** 2026-06-30 · **Actor:** Hydra Supervisor (in-host) · **Trace:** db-improve-2026-06-30
**Status:** Approved (operator) · **Governance store:** LOCAL FALLBACK (hydra_gateway MCP
disconnected this session; re-seal in TheEights + AgentSmith via `/mcp` reconnect — see checklist).

## Decision

Execute a triaged improvement program on the best-of-5 winner (`src/data_broker`) driven by the
external Azure research doc. Scope **A+B+C**; **best-of-3** (judged + Borda) on the riskiest items,
single-pass the rest. Anchored to `docs/research/GAP-ANALYSIS-azure-research.md` and ADR-000..006.

## Rationale

The research validates the architecture; the cross-check against the actual code surfaced one
compliance-critical correctness bug (A1 erase non-cascade), one auth-stability bug (A2 ephemeral
keypair), several claims-vs-reality gaps (A3–A6), research-aligned resilience gaps (B1–B7), and
net-new strategic ideas (C1–C8). Fixing A/B materially raises correctness, security, and
enterprise-readiness; C is captured as design ADRs + Bicep.

## Work items

- **Tranche A** (must-fix): A1 erase-cascade [best-of-3], A2 AS keypair persistence + JWKS, A3
  RoPA-from-registry, A4 reversible token + `/pii/rehydrate`, A5 interaction `pii_tags`, A6 hardening.
- **Tranche B** (resilience): B1 outbound throttling [best-of-3], B2 circuit breaker + cached
  fallback [best-of-3], B3 retention/TTL, B4 pagination, B5 cross-system erasure, B6 observability,
  B7 tamper-evident audit.
- **Tranche C** (design): ADR-007..012 + `infra/` Bicep IaC.

## Constraints / invariants

- All existing ~120 tests stay green; PII-coverage gate stays 100%; ruff + mypy clean.
- No rework of the Phase-6 live connectors / SecretProvider; B1/B2/B5 extend them.
- All work stays under `data-broker/`.

## Re-seal checklist (when hydra_gateway MCP is back)

- [ ] `eights_memory_add` — gap analysis + program decision (this file).
- [ ] `agentsmith_archivist_seal` — improvement-program decision + each best-of-3 winner.
- [ ] `hydra-mem_write_episodic` — milestone per tranche.
- [ ] `eights_audit_verify` — at program end.
- [ ] Update `docs/governance/ATTESTATION.md` → map fixes/features to ADR-000..012 + research.
