# Zero Trust, Identity & RBAC Architecture for the Data Broker
## Security Research Brief — CISO Stream — 2026-06-30

---

## 1. Zero Trust Tenets Applied to the Data Broker (NIST SP 800-207)

NIST SP 800-207 [1] and its cloud-native companion SP 800-207A [2] define a seven-tenet model. The table below maps each tenet to a concrete broker control.

| Tenet | Data Broker Concrete Control |
|---|---|
| All resources require protection | Every endpoint (source adapter, query API, admin API) is a protected resource — no "trusted internal" carve-outs |
| Network location provides no trust | Broker calls from M365, Salesforce, Genesys, and Jira are all treated as untrusted until cryptographically verified |
| Access is per-request, not per-session | Access tokens are short-lived (≤15 min); each broker call re-evaluates policy at the Policy Enforcement Point (PEP) |
| Least-privilege is dynamic | Scopes are declared per consumer-app registration; JIT elevation for admin operations |
| Continuous monitoring | All request metadata (caller identity, source, entity type, field set) is logged to immutable audit store; anomaly detection on data volume |
| All traffic is monitored and logged | mTLS + structured JSON logs for every inbound and outbound call; no silent pass-through |
| Policy adapts to telemetry | OPA policy engine can ingest risk signals (IP reputation, anomalous query rate) to tighten authorization in real time |

### Policy Engine Triad (PE / PA / PEP)

The broker implements the NIST ZTA control plane as follows:

- **Policy Engine (PE):** OPA (Open Policy Agent) instance with Rego policies encoding RBAC + ABAC rules; receives identity token, requested scope, and runtime attributes.
- **Policy Administrator (PA):** Broker authorization middleware that invokes the PE and converts the decision into an allow/deny + effective scope set.
- **Policy Enforcement Point (PEP):** The broker's API gateway layer (Azure API Management or custom middleware) that intercepts every inbound request and refuses to forward without a permit from the PA.

Per NIST SP 800-228 (API protection for cloud-native systems) [3], schema validation and payload inspection are performed at the PEP before passing the request to the broker core.

---

## 2. Consumer App-to-Broker Authentication

### 2.1 Option Comparison

| Mechanism | Strength | Weakness | Recommended Use |
|---|---|---|---|
| Static API keys | Simple to issue | Long-lived, no cryptographic binding, hard to rotate at scale | Never in production |
| OAuth2 client_credentials (secret) | Widely supported, short-lived tokens | Secret storage risk; bearer token replayable if intercepted | Low-sensitivity internal consumers only |
| OAuth2 client_credentials + mTLS (RFC 8705) | Certificate-bound tokens; replay attack defeated even if token is intercepted | Requires X.509 PKI; adds operational complexity | All regulated or high-value consumers |
| Signed JWT assertion (RFC 7523) | Proof-of-possession without mTLS PKI; private key never transmitted | Requires secure key storage by consumer | SaaS consumers outside Azure perimeter |
| Entra ID Managed Identity | Zero secret management; credential injection by platform | Azure-hosted consumers only | All Azure-native consumer apps |
| Entra ID Workload Identity Federation | External workloads (GitHub Actions, K8s) with no secrets | Requires OIDC-compliant issuer on consumer side | CI/CD and non-Azure cloud consumers |

**Recommendation: Layered Model**

1. **Azure-native consumers** (services running in Azure): Use Managed Identity — zero credential management, platform-injected tokens, revocable via Entra Conditional Access [4].
2. **External / SaaS consumers**: OAuth2 `client_credentials` with **RFC 7523 JWT Bearer assertion** — consumer holds an asymmetric key pair; only the public key is registered with the broker. No shared secrets in transit.
3. **Highest-assurance consumers** (admin apps, data export jobs): Add **RFC 8705 mTLS certificate binding** — access tokens carry a `cnf.x5t#S256` claim binding them to the consumer's TLS client certificate. Token interception yields nothing without the private key [5].
4. **DPoP (RFC 9449)** as a pragmatic middle-ground for consumers where mTLS is operationally impractical — ephemeral key-pair per request, application-layer proof-of-possession without X.509 infrastructure [5].

The broker runs its own OAuth2 Authorization Server (AS) — do not reuse Entra as the sole AS, because the broker needs to issue scoped tokens with broker-specific claims that Entra cannot natively model.

### 2.2 Consumer App Registration Model

Each consumer application must be pre-registered in the broker's identity registry before it can obtain a token.

```json
{
  "client_id": "crm-integration-v2",
  "client_name": "CRM Integration Service",
  "owner_team": "sales-ops",
  "credential_type": "jwt_bearer_assertion",
  "public_key_jwks_uri": "https://crm-svc.internal/.well-known/jwks.json",
  "allowed_scopes": [
    "salesforce:contacts:read",
    "salesforce:accounts:read",
    "jira:issues:read"
  ],
  "rate_limit_rpm": 500,
  "quota_daily": 50000,
  "tenant_id": "solera-prod",
  "expiry": "2027-01-01",
  "requires_mtls": false,
  "conditional_access_policy": "standard"
}
```

Fields are immutable after approval; changes require a new registration version and CISO sign-off for scope expansions.

---

## 3. Broker-to-Source Authentication (Upstream Credentials)

Each upstream source (Salesforce, Genesys, Jira, M365) requires its own authenticated session. The broker acts as a credential custodian.

| Source | Auth Mechanism | Token Lifetime | Storage |
|---|---|---|---|
| Salesforce | OAuth2 `client_credentials` (Connected App) | 2 hr access token | Key Vault secret; refresh managed by broker |
| Genesys Cloud | OAuth2 `client_credentials` | 24 hr access token | Key Vault secret |
| Jira (Atlassian) | OAuth2 `client_credentials` or API token | Configurable | Key Vault secret |
| M365 / Graph API | Entra ID Managed Identity or App Registration + certificate | 1 hr access token | No secret needed if Managed Identity |
| Custom apps | mTLS client certificate | Session-scoped | Key Vault certificate |

**Token Caching Pattern:**

The broker maintains an in-memory token cache (Redis or .NET `IMemoryCache`) keyed by `{source_id}:{scope_hash}`. Tokens are refreshed when remaining TTL < 20% of original lifetime. Cache is per-broker-instance; distributed cache (Redis with TLS) is required in multi-instance deployments to avoid flooding upstream token endpoints.

**Secret Rotation (Azure Key Vault):**

Key Vault emits `SecretNearExpiry` events to Azure Event Grid [6]. An Azure Function subscribes and:
1. Generates a new credential at the source system (e.g., rotates the Salesforce Connected App secret).
2. Writes the new version to Key Vault.
3. Waits one cache TTL cycle.
4. Disables the prior version.

For sources that require dual-slot rotation (no atomic handoff), the broker uses **primary/secondary slots** — both are active during the rotation window; after cache drain, the old primary is disabled.

---

## 4. The Broker's Own RBAC / ABAC Model

### 4.1 Scope Naming Convention

Scopes follow the pattern: `{source}:{entity}:{action}[:{field_group}]`

| Example Scope | Meaning |
|---|---|
| `salesforce:contacts:read` | Read any contact from Salesforce |
| `salesforce:contacts:read:pii` | Read PII fields on contacts (name, email, phone) |
| `salesforce:contacts:write` | Create/update contacts |
| `salesforce:accounts:read` | Read account records |
| `genesys:interactions:read` | Read call/chat interaction records |
| `genesys:recordings:read` | Read voice recordings (elevated sensitivity) |
| `jira:issues:read` | Read Jira issues |
| `jira:issues:write` | Create or update Jira issues |
| `m365:calendar:read` | Read calendar events |
| `m365:mail:read` | Read email content (highest sensitivity) |
| `broker:admin:manage-registrations` | Admin: register/update consumer apps |
| `broker:audit:read` | Read the broker's own audit log |

Field groups (`:pii`, `:financial`, `:recordings`) allow field-level authorization without creating an explosion of entity-level scopes.

### 4.2 Role Definitions

| Role | Assigned To | Allowed Scopes |
|---|---|---|
| `data-reader` | Read-only integration services | `*.read` (no PII or recording sub-scopes) |
| `data-reader-pii` | CRM, support tools with PII access | `*.read` + `*.read:pii` |
| `data-writer` | Workflow automation services | `*.read` + `*.write` (no admin) |
| `recording-reader` | Analytics / QA tools | `genesys:recordings:read` |
| `broker-admin` | Platform engineering team | All scopes including `broker:admin:*` |
| `audit-reader` | SIEM integrations, compliance team | `broker:audit:read` |

Roles are **additive**; a consumer app may hold multiple roles. Role assignment is in the consumer registration record and is immutable at runtime (no runtime role elevation without re-registration).

### 4.3 Attribute-Based Controls (ABAC)

RBAC scopes are the floor, not the ceiling. The OPA policy layer adds ABAC constraints:

```rego
# Only allow PII fields if the requesting app is in the approved_pii_consumers list
# AND the request originates from an expected IP range
allow {
  input.scope == "salesforce:contacts:read:pii"
  input.client_id == data.approved_pii_consumers[_]
  net.cidr_contains(data.allowed_ranges[input.client_id], input.source_ip)
  time.now_ns() < input.token.exp * 1000000000
}
```

Additional ABAC dimensions enforced by OPA:
- **Time-of-day**: Admin scopes blocked outside business hours unless emergency flag set.
- **Data volume anomaly**: Query returning > N records triggers step-up (HITL alert) or hard block.
- **Tenant claim match**: Token `tenant_id` claim must match the requested data's tenant namespace (see Section 6).
- **Data classification**: Fields tagged `CONFIDENTIAL` or above require explicit `pii` or `financial` sub-scope.

### 4.4 Policy Engine Choice: OPA vs Cedar

| Criterion | OPA/Rego | Cedar (AWS) |
|---|---|---|
| RBAC support | Strong | Strong |
| ABAC support | Strong (flexible but verbose) | Strong (cleaner syntax) |
| ReBAC | Limited | Limited |
| Performance | Good; scales horizontally | 42–60x faster than Rego per benchmarks [7] |
| Ecosystem | Broad (Kubernetes, Envoy, K-native) | AWS-centric; open-sourced but less tooling |
| Auditability | Policy-as-code in Git; OPA bundle | Policy-as-code in Git; Cedar schema enforcement |
| Vendor lock-in | None | Low (open source, but AWS integration focus) |

**Recommendation:** Use **OPA** for the prototype given its mature integration with Azure API Management, Envoy, and the broader CNCF stack. Evaluate Cedar migration if performance becomes a bottleneck at scale; Cedar's formal verification is a long-term advantage for regulated use cases.

---

## 5. Token Flow Diagram

```mermaid
sequenceDiagram
    autonumber
    participant CA as Consumer App<br/>(registered client)
    participant BAS as Broker Auth Server<br/>(OAuth2 AS)
    participant PEP as Policy Enforcement Point<br/>(API Gateway)
    participant OPA as OPA Policy Engine
    participant BC as Broker Core
    participant KV as Azure Key Vault
    participant SRC as Upstream Source<br/>(Salesforce / Jira / etc.)

    Note over CA,BAS: Consumer Authentication (client_credentials + JWT assertion)
    CA->>BAS: POST /token<br/>grant_type=client_credentials<br/>client_assertion=signed_JWT (RFC 7523)
    BAS->>BAS: Verify JWT signature against<br/>registered JWKS
    BAS->>BAS: Validate allowed_scopes ∩ requested_scopes
    BAS-->>CA: Access token (JWT, TTL=15min)<br/>claims: {client_id, scopes[], tenant_id, cnf if mTLS}

    Note over CA,PEP: Calling the Broker API
    CA->>PEP: GET /v1/salesforce/contacts<br/>Authorization: Bearer <access_token>
    PEP->>PEP: Validate token signature & expiry
    PEP->>OPA: POST /v1/data/broker/allow<br/>input: {token_claims, resource, action, source_ip}
    OPA->>OPA: Evaluate RBAC + ABAC policies
    OPA-->>PEP: {allow: true, effective_scopes: [...], field_mask: [...]}
    PEP->>BC: Forward request + field_mask header

    Note over BC,KV: Broker fetches upstream credentials
    BC->>KV: GetSecret("salesforce-client-secret")
    KV-->>BC: Credential (cached ≤ TTL)
    BC->>SRC: OAuth2 /token (client_credentials)<br/>or Managed Identity token
    SRC-->>BC: Upstream access token (cached)

    Note over BC,SRC: Upstream Data Fetch
    BC->>SRC: GET /services/data/vXX/sobjects/Contact<br/>Authorization: Bearer <upstream_token>
    SRC-->>BC: Full entity payload
    BC->>BC: Apply field_mask (strip non-permitted fields)<br/>Apply DLP rules<br/>Log: {caller, source, entity, fields, timestamp}
    BC-->>PEP: Filtered response
    PEP-->>CA: 200 OK — filtered entity payload
```

---

## 6. Tenant Isolation and Data Segregation

Every access token carries a `tenant_id` claim. The broker enforces namespace isolation at three layers:

1. **Token layer**: AS validates that the requested tenant matches the consumer registration's `tenant_id`; cross-tenant token requests are rejected at issuance.
2. **Policy layer**: OPA verifies `input.token.tenant_id == input.resource.tenant_id` on every request; cross-tenant resource access is a hard deny.
3. **Data layer**: Broker database (if caching upstream data) partitions by `tenant_id` with row-level security; queries include `WHERE tenant_id = :tid` enforced at the repository layer, not ad hoc in application code.

For the prototype (single tenant), this is enforced structurally in code so multi-tenant is a configuration toggle, not a refactor.

---

## 7. Secrets Management — Operational Controls

| Control | Implementation |
|---|---|
| Secret storage | Azure Key Vault (Premium SKU for HSM-backed keys) |
| No secrets in code | Enforced by pre-commit hook scanning for credential patterns (git-secrets / gitleaks) |
| Secret access identity | Broker service uses Managed Identity to read Key Vault — no RBAC secret in the broker itself |
| Rotation | Automated via Key Vault + Event Grid + Azure Function (near-expiry trigger) |
| Rotation window | Dual-slot (primary/secondary) for sources that cannot accept atomic rotation |
| Audit | Key Vault diagnostic logs → Log Analytics → SIEM; every read/write with caller identity |
| Cache TTL | In-memory token cache max 80% of token lifetime; Redis (TLS) for distributed deployments |
| Emergency revocation | Key Vault `setAttributes --enabled false` on any secret; broker cache purge endpoint (admin-scoped) |

---

## 8. Rate Limiting and Quota

Per-consumer controls enforced at the PEP (API Management policy):

```
Rate limit:  {rate_limit_rpm} requests/minute (sliding window)
Daily quota: {quota_daily} total requests/day
Burst:       2× rate_limit_rpm for ≤ 10 seconds
On breach:   HTTP 429 + Retry-After header; alert to consumer owner
```

Quotas are persisted in Redis with `{tenant_id}:{client_id}:rl` key pattern. Shared-counter approach prevents circumvention by spinning multiple instances of the same consumer app.

---

## 9. STRIDE Threat Table

| Threat | STRIDE | Attack Vector | Likelihood | Impact | Broker Control |
|---|---|---|---|---|---|
| Consumer impersonation | Spoofing | Stolen client_credentials secret; leaked API key | High (without hardening) | Critical | Mandatory JWT assertion / Managed Identity; no static secrets in production |
| Token replay after interception | Spoofing | Man-in-middle on misconfigured proxy / logging sidecar | Medium | High | mTLS certificate binding (RFC 8705) or DPoP (RFC 9449) |
| Scope escalation via crafted token | Tampering | Forged or modified JWT claims | Low (RS256 signing) | Critical | Token signing with RS256/ES256; OPA validates claims against registration |
| Upstream credential compromise via Key Vault breach | Spoofing / Tampering | Compromised Managed Identity; insider threat | Low | Critical | Key Vault RBAC least-privilege; audit log alerts on unusual access patterns |
| Mass data exfiltration by authorized consumer | Information Disclosure | Authorized app issues bulk queries beyond normal profile | Medium | Critical | Per-consumer rate limits, daily quotas, anomalous volume ABAC rule, data volume alerts |
| Cross-tenant data access | Information Disclosure | Bug in tenant_id enforcement; JWT claim injection | Low (with controls) | Critical | tenant_id enforced at token, policy, and data layers independently |
| PII field leakage to non-PII-scoped consumers | Information Disclosure | Missing field mask in response path | Medium | High | Field mask applied by broker core based on OPA effective_scopes; automated integration tests verify masking |
| Audit log tampering / deletion | Repudiation | Compromised admin account; insider | Low | High | Audit logs written to append-only Log Analytics workspace; log forwarding to SIEM; WORM storage |
| Token endpoint DoS | Denial of Service | Credential-stuffing or brute force against AS /token | Medium | High | Rate limiting on /token endpoint; IP-based throttle; failed auth alerting |
| Broker service DoS via expensive upstream queries | Denial of Service | Consumer issues complex queries that fan-out to all sources | Medium | Medium | Query complexity limit; per-source concurrency cap; circuit breaker per source |
| Privilege escalation via broker-admin scope | Elevation of Privilege | Compromised admin consumer app | Low | Critical | broker:admin:* requires mTLS + time-of-day ABAC; separate registration; dual approval for new admin apps |
| Supply chain: malicious dependency in broker build | Tampering / EoP | Compromised npm/NuGet package | Medium | High | SCA (Software Composition Analysis) in CI; SBOM generation; private package registry mirror |

---

## 10. Audit Logging Requirements

Every broker transaction MUST produce a structured log entry with the following minimum fields:

```json
{
  "timestamp": "2026-06-30T14:22:01.123Z",
  "trace_id": "uuid-v4",
  "client_id": "crm-integration-v2",
  "tenant_id": "solera-prod",
  "source": "salesforce",
  "entity_type": "Contact",
  "action": "read",
  "fields_requested": ["Id", "Name", "Email", "Phone"],
  "fields_served": ["Id", "Name"],
  "fields_masked": ["Email", "Phone"],
  "record_count": 1,
  "response_status": 200,
  "policy_decision": "allow",
  "effective_scopes": ["salesforce:contacts:read"],
  "denied_scopes": ["salesforce:contacts:read:pii"],
  "source_ip": "10.1.2.3",
  "latency_ms": 142
}
```

Logs are immutable (append-only Log Analytics workspace). Retention: 90 days hot, 1 year cold (Azure Storage WORM). SIEM integration forwards `policy_decision: deny` and anomalous `record_count` events in real time.

---

## 11. Recommended Prototype Security Baseline (Top 5 Must-Haves)

1. **No static secrets**: All consumer auth via JWT assertion (RFC 7523) or Managed Identity from day one. Upstream source credentials in Key Vault only — never in environment variables or config files.

2. **OPA policy engine wired to the PEP before any data flows**: Every request must pass through OPA before reaching broker core. Policy violations must be logged even when allow=true (for anomaly baselining).

3. **Field masking enforced in broker core, not in API responses**: The data layer strips non-permitted fields before the response is serialized. Never rely on consumers to ignore fields they were not supposed to receive.

4. **Immutable audit log from sprint 1**: Log every transaction (including denies) to a Log Analytics workspace. This is non-negotiable for SOC 2 / regulatory posture and for incident forensics.

5. **Rate limiting and quota on day one**: Implement per-consumer rate limits at the PEP before onboarding any consumer. Retrofitting quotas after consumers are live creates breaking changes.

---

## References

1. NIST SP 800-207: Zero Trust Architecture — https://csrc.nist.gov/pubs/sp/800/207/final
2. NIST SP 800-207A: ZTA for Cloud-Native in Multi-Cloud — https://csrc.nist.gov/pubs/sp/800/207/a/final
3. NIST SP 800-228: API Protection for Cloud-Native Systems — https://nvlpubs.nist.gov/nistpubs/SpecialPublications/NIST.SP.800-228.pdf
4. Microsoft Entra Workload Identities Overview — https://learn.microsoft.com/en-us/entra/workload-id/workload-identities-overview
5. mTLS vs OAuth 2.0 for Service-to-Service Authentication — https://ssojet.com/blog/mtls-vs-oauth-service-to-service-authentication-comparison
6. RFC 8705: OAuth 2.0 Mutual-TLS Client Authentication — https://tools.ietf.org/html/rfc8705
7. RFC 9449: OAuth 2.0 DPoP — https://datatracker.ietf.org/doc/html/rfc9449
8. RFC 7523: JWT Bearer Token Grant — https://tools.ietf.org/html/rfc7523
9. OPA vs Cedar vs Zanzibar: 2025 Policy Engine Guide — https://www.osohq.com/learn/opa-vs-cedar-vs-zanzibar
10. Teleport: Benchmarking Policy Languages (Rego, Cedar, OpenFGA) — https://goteleport.com/blog/benchmarking-policy-languages/
11. Azure Key Vault Rotation Patterns (2024) — https://safeguard.sh/resources/blog/azure-key-vault-rotation-patterns
12. Microsoft Entra Best Practices — https://learn.microsoft.com/en-us/entra/architecture/secure-best-practices
13. RBAC with API Gateway and OPA — https://api7.ai/blog/rbac-with-api-gateway-opa
14. Multi-Tenant Data Isolation Architecture — https://truto.one/blog/how-to-architect-strict-data-isolation-in-multi-tenant-rag-pipelines/

---

*Filed by: ciso | Date: 2026-06-30*
*Saved to: data-broker/docs/research/02-zero-trust-rbac-identity.md*
