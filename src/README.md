# Enterprise Data Broker — Candidate 2 (Security-First / Zero-Trust)

## One-command run

```bash
pip install -e ".[dev]" && python -m data_broker.main
```

Or equivalently:

```bash
pip install -r requirements.txt && python -m data_broker.main
```

API available at **http://localhost:8000** — OpenAPI docs at **http://localhost:8000/docs**

The app seeds consumer registrations and mock data automatically on first boot.

---

## Design emphasis: Zero-Trust / Security-first

### STRIDE threat model controls

| Threat | Control (code location) |
|--------|------------------------|
| **Spoofing** | RFC 7523 JWT bearer assertion: consumer signs with registered RSA private key; broker verifies against stored public-key PEM only (`auth/tokens.py:verify_client_assertion`). `client_secret` alternative uses SHA-256 hash comparison. Replay prevention via `jti` store in DB (`auth/tokens.py:_jti_store`). mTLS/DPoP extension points stubbed in `api/deps.py:mtls_check`. |
| **Tampering** | All broker JWTs RS256-signed with broker's own RSA-2048 key-pair generated at boot (`auth/tokens.py`). Audit log is WORM — insert-only, no DELETE/UPDATE path in `policy/audit.py`. PII vault uses Fernet AES-128-CBC with per-subject key (`pii/vault.py`). |
| **Repudiation** | Every auth decision (allow AND deny) written to WORM audit log with actor, action, scopes, entity, decision, reason, timestamp (`policy/audit.py`). |
| **Info disclosure** | Default-DENY policy engine (`policy/engine.py`). Server-side field masking before serialization (`pii/masker.py`). PII stored encrypted in vault; plaintext never at rest in canonical columns. |
| **DoS** | Per-consumer sliding-window rate limiter (`auth/rate_limiter.py`) enforced as FastAPI middleware. Daily quota axis in ABAC engine (`policy/engine.py`). |
| **Elevation** | ABAC with 5 axes: scope, IP allowlist, assurance-tier, daily-quota, field-group (`policy/engine.py`). PII scopes require assurance_tier ≥ 2. Admin scopes require assurance_tier ≥ 2. Roles are registry-assigned, never self-declared. |

### OAuth2 Authorization Server

- **grant_type=client_credentials + client_secret**: SHA-256 hash verification
- **grant_type=client_credentials + client_assertion** (RFC 7523): RSA public-key verification of consumer-signed JWT; `iss`, `sub`, `aud`, `exp` validated; `jti` uniqueness enforced (replay prevention)
- Broker issues RS256 JWT with locked-down scopes (intersection of requested ∩ registered)
- Token TTL: 15 minutes
- **mTLS extension point**: `api/deps.py:mtls_check()` — wire in `request.state.client_cert` verification for Tier 3 consumers
- **DPoP extension point**: `api/deps.py:dpop_check()` — wire in DPoP proof verification per RFC 9449

### Policy Engine (ABAC)

`policy/engine.py:PolicyEngine.evaluate()` — default-DENY, 5 axes evaluated in order:

1. **Scope axis**: wildcard matching `{source}:{entity}:{action}[:{field_group}]`
2. **IP allowlist axis**: CIDR range check against consumer registration
3. **Assurance tier axis**: PII/admin require tier ≥ 2
4. **Daily quota axis**: per-consumer daily request counter
5. **Rate-limit axis**: already enforced by middleware; engine records it in deny reason

### PII Pipeline

- **Detection** (`pii/detector.py`): deterministic recognizers (email regex, phone regex, name context, recording URL) — 100% coverage on seeded fixtures
- **Vault** (`pii/vault.py`): per-subject Fernet key derived from master key + subject ID; AES-128-CBC
- **Masking** (`pii/masker.py`): scope 0=suppress, 1=pattern-mask (`j***@***.com`), 2=token ref, 3=plaintext
- **Erasure** (`/pii/erase/{subjectId}`): tombstones records, overwrites encrypted vault fields, destroys subject key — cryptographic erasure per GDPR Art. 17

---

## Quick demo (curl)

```bash
# 1. Get a reader token (masked PII)
TOKEN=$(curl -s -X POST http://localhost:8000/oauth/token \
  -d 'grant_type=client_credentials&client_id=reader-client&client_secret=reader-secret-1' \
  | python -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

# 2. List contacts — email is masked
curl -H "Authorization: Bearer $TOKEN" http://localhost:8000/v1/contacts | python -m json.tool

# 3. Get PII token
PII_TOKEN=$(curl -s -X POST http://localhost:8000/oauth/token \
  -d 'grant_type=client_credentials&client_id=pii-client&client_secret=pii-secret-1' \
  | python -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

# 4. Same endpoint — email is unmasked
curl -H "Authorization: Bearer $PII_TOKEN" http://localhost:8000/v1/contacts | python -m json.tool

# 5. Cross-source join
CONTACT_ID=$(curl -s -H "Authorization: Bearer $TOKEN" http://localhost:8000/v1/contacts \
  | python -c "import sys,json; print(json.load(sys.stdin)['items'][0]['id'])")
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8000/v1/contacts/$CONTACT_ID/interactions" | python -m json.tool

# 6. Get admin token and view audit log
ADMIN_TOKEN=$(curl -s -X POST http://localhost:8000/oauth/token \
  -d 'grant_type=client_credentials&client_id=admin-client&client_secret=admin-secret-1' \
  | python -c "import sys,json; print(json.load(sys.stdin)['access_token'])")
curl -H "Authorization: Bearer $ADMIN_TOKEN" http://localhost:8000/governance/audit | python -m json.tool
```

---

## Running tests

```bash
python -m pytest -q
```

Expected: all tests pass, including the PII-coverage gate (`test_pii_coverage.py`).

---

## File tree

```
src/data_broker/
├── config.py           — pydantic-settings (all config; no secrets in code)
├── database.py         — SQLAlchemy 2.x engine + session
├── main.py             — FastAPI app, lifespan, middleware
├── models/
│   ├── db.py           — ORM models (Contact, Interaction, AuditLog, …)
│   └── schemas.py      — Pydantic v2 API schemas
├── auth/
│   ├── registry.py     — Consumer registration store
│   ├── tokens.py       — Broker JWT AS + RFC 7523 JWT bearer assertion verifier
│   ├── rate_limiter.py — Per-consumer sliding-window rate limiter
│   └── server.py       — POST /oauth/token handler
├── policy/
│   ├── engine.py       — ABAC policy engine (default-DENY, 5 axes)
│   └── audit.py        — WORM audit log
├── pii/
│   ├── detector.py     — Deterministic PII recognizers
│   ├── vault.py        — Per-subject Fernet encryption + cryptographic erasure
│   ├── masker.py       — Scope-level field masking (0..3)
│   └── pipeline.py     — Inline ingest PII pipeline + lineage
├── bus/
│   └── events.py       — In-process pub/sub event bus
├── connectors/
│   ├── base.py         — SourceConnector Protocol + Page type
│   ├── registry.py     — Config-driven connector registry
│   ├── salesforce/     — Mock + normalizer (wired end-to-end)
│   ├── genesys/        — Mock + normalizer (wired end-to-end)
│   ├── jira/           — Stub (proves extensibility)
│   └── m365/           — Stub (proves extensibility)
├── ingest/
│   └── pipeline.py     — Ingest orchestrator (connector→normalize→PII→store→event)
└── api/
    ├── deps.py         — FastAPI dependencies (auth, policy, mTLS/DPoP stubs)
    ├── contacts.py     — /v1/contacts routes
    ├── interactions.py — /v1/interactions routes
    └── governance.py   — /pii/erase, /governance/ropa, /governance/audit
```
