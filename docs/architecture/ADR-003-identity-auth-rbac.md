# ADR-003 — Identity, Authentication & RBAC (Zero Trust)

**Status:** Accepted · **Date:** 2026-06-30 · **Implements:** ADR-000 (Zero Trust, own RBAC) · **Refs:** research 02

## Decision

The broker is its own identity authority for consumers and a credential custodian for sources.
NIST SP 800-207 applied concretely: verify explicitly, least privilege, assume breach, per-request
authz, server-side enforcement.

### Consumer authentication — layered by assurance tier

| Tier | Consumer type | Mechanism |
|------|---------------|-----------|
| 1 | Azure-native services | Entra **Managed Identity** → broker validates against Entra JWKS → issues broker-scoped JWT |
| 2 | External / SaaS / custom | OAuth2 `client_credentials` + **RFC 7523 JWT bearer assertion** (consumer holds private key; broker stores public key only); ≤15-min tokens |
| 3 | PII / admin / bulk | Tier 2 **+ RFC 8705 mTLS** cert-bound tokens (`cnf.x5t#S256`) or **RFC 9449 DPoP** proof-of-possession |

The broker runs **its own OAuth2 Authorization Server** — Entra cannot mint the broker-specific
field-level claims that ABAC enforcement requires.

### Consumer app registration

A consumer app is registered (not runtime-assigned) with: `clientId`, public key / cert thumbprint,
assurance tier, granted roles, granted scopes, rate-limit/quota, allowed IP ranges, lawful-basis
note (for PII scopes). Stored in the broker registry; default state grants **no** scopes.

### RBAC + scope schema

Scopes: `{source}:{entity}:{action}[:{field_group}]` —
e.g. `salesforce:contacts:read`, `salesforce:contacts:read:pii`, `genesys:interactions:read`,
`broker:admin:manage-registrations`, `broker:audit:read`.

Four additive built-in roles:

| Role | Scopes |
|------|--------|
| `data-reader` | `*:*:read` (PII excluded) |
| `data-reader-pii` | `data-reader` + `*:*:read:pii` (elevated; requires Tier 3) |
| `data-writer` | `*:*:write` |
| `broker-admin` | `broker:admin:*`, `broker:audit:read` |

**OPA** is the Policy Enforcement Point. Role/scope is necessary but not sufficient — ABAC adds:
PII scopes require IP-range + daily-quota + assurance-tier checks; admin scopes require mTLS +
time-of-day. **Field masking happens in broker core, server-side, before egress** — never trust the
consumer to ignore fields. Every decision (allow *and* deny) is logged to the WORM audit.

### Broker → source authentication (credential custodian)

Each source has its own **Key Vault** namespace (HSM-backed). The broker reads secrets via its own
Managed Identity. Upstream tokens (SF ~2h, Genesys ~1h, Graph ~1h, Jira) cached in Redis keyed by
`{source}:{scopeHash}`, refreshed at <20% TTL. Rotation via Key Vault `SecretNearExpiry` Event Grid
trigger with dual-slot (primary/secondary) for sources that can't rotate atomically; old slot
disabled after one cache-drain cycle.

### Token flow

```mermaid
sequenceDiagram
  participant C as Consumer
  participant AS as Broker OAuth2 AS
  participant API as Broker API
  participant OPA as OPA PEP
  participant SRC as Source (via Runtime+KeyVault)
  C->>AS: client_credentials + JWT assertion (+mTLS/DPoP if Tier3)
  AS->>AS: validate key/cert, registration, tier
  AS-->>C: broker JWT (scopes, ≤15m)
  C->>API: request + broker JWT
  API->>OPA: authz(subject, scopes, entity, fields, attrs)
  OPA-->>API: allow + field mask set (or deny)
  API->>SRC: fetch/write (token from KV cache)
  API->>API: apply field mask (server-side)
  API-->>C: scoped + masked response
  API->>API: WORM audit (decision + access)
```

### STRIDE (abridged)

| Threat | Control |
|--------|---------|
| Spoofing | JWT bearer assertion / Managed Identity / mTLS |
| Tampering | TLS everywhere; signed tokens; append-only audit |
| Repudiation | WORM audit of every decision + access |
| Info disclosure | server-side field masking; default-DENY; PII tiering |
| DoS | per-consumer rate limit + quota at APIM |
| Elevation | additive roles + ABAC; admin requires mTLS + time-of-day |

## Prototype scope

Tier 1 (injected dev principal) + Tier 2 (JWT bearer assertion) implemented; mTLS/DPoP stubbed with
a clear extension point. OPA policies as `.rego` (or an embedded policy module) enforcing scopes +
field masking. Full registration + scope schema + WORM audit + per-consumer rate limit are in scope.

## Consequences

- **+** True Zero-Trust seams; broker owns authz; field-level masking enforced centrally.
- **−** Running an OAuth2 AS + OPA adds moving parts; justified by the field-level claim requirement.
