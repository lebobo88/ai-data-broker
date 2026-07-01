# Enterprise Data Broker — Azure Bicep IaC

**DESIGN ARTIFACT** — Tranche C, 2026-06-30.
These templates implement the ADR-001 Azure topology as parameterized Bicep.
They are not yet wired to production parameter values or a real container registry.

---

## What each module provisions

| Module | Provisions | ADR |
|--------|-----------|-----|
| `main.bicep` | Subscription-scoped resource group; orchestrates all modules; wires outputs between them | ADR-001 |
| `modules/network.bicep` | VNet (10.100.0.0/16); 4 subnets (APIM, Container Apps, Private Endpoints, PostgreSQL); NSGs; 4 Private DNS Zones for KV/Redis/Service Bus/PostgreSQL | ADR-001 §Network |
| `modules/loganalytics.bicep` | Log Analytics workspace (PerGB2018, configurable retention); Application Insights (workspace-based); `worm_audit_CL` custom table with 7-year retention | ADR-001 §Observability; ADR-008; ADR-010 |
| `modules/keyvault.bicep` | Key Vault Premium (HSM); RBAC-only auth; soft-delete + purge protection; private endpoint; diagnostic logs → Log Analytics | ADR-001 §Secrets; ADR-003 |
| `modules/redis.bicep` | Azure Cache for Redis Premium P1; TLS-only; non-SSL port disabled; allkeys-lru eviction; zone-redundant; private endpoint; keyspace-expiry events enabled | ADR-001 §Cache; ADR-003; ADR-007; ADR-009 |
| `modules/postgres.bicep` | PostgreSQL Flexible Server 16; GeneralPurpose SKU; VNet-delegated subnet (no public access); zone-redundant HA; 35-day PITR; GRS backup; extensions: uuid-ossp, pg_trgm, pgcrypto, pg_stat_statements | ADR-001 §Canonical store; ADR-008; ADR-011 |
| `modules/servicebus.bicep` | Service Bus Premium namespace; zone-redundant; disableLocalAuth (MI-only); 6 entity-scoped topics (contact/interaction/case/agent/account/activity-events); 2 standard subscriptions; private endpoint | ADR-001 §Events; ADR-008; ADR-009 |
| `modules/eventgrid.bicep` | Event Grid System Topic (source: Service Bus namespace); system-assigned MI for delivery auth; diagnostic logs | ADR-001 §Events; ADR-003 §credential rotation; ADR-009 |
| `modules/container-apps.bicep` | User-Assigned Managed Identity; Container Apps Environment (VNet-infra, zone-redundant, external ingress); `broker-api` app (min 2 replicas, HTTP scale); `broker-worker` app (scale-to-zero, Service Bus scale trigger); all secrets as Key Vault references | ADR-001 §Compute; ADR-005; ADR-007; ADR-010 |
| `modules/apim.bicep` | API Management Premium (External VNet mode); System-Assigned MI; App Insights logger; broker backend; global policy (HTTPS-only, correlation headers); 4 products (contacts/interactions/cases/analytics); diagnostic logs | ADR-001 §Public surface; ADR-003; ADR-009; ADR-010 |

---

## Parameters

| Parameter | Description | Default |
|-----------|-------------|---------|
| `location` | Azure region | `westeurope` |
| `environment` | `dev` / `staging` / `prod` | `dev` |
| `prefix` | Resource name prefix | `broker` |
| `tenantId` | Azure AD tenant ID | required |
| `logRetentionDays` | Operational log retention (7–730 days) | `90` |
| `pgAdminLogin` | PostgreSQL admin username | `brokeradmin` |
| `pgAdminPassword` | PostgreSQL admin password (Key Vault reference recommended) | required |
| `apimPublisherEmail` | APIM developer portal publisher email | required |
| `apimPublisherName` | APIM publisher org name | `Enterprise Data Broker` |
| `vnetAddressPrefix` | VNet CIDR (must be /16 or larger) | `10.100.0.0/16` |

Sensitive parameters (`pgAdminPassword`) should be supplied via Key Vault secret reference
in the parameters file (see `main.parameters.example.json`), not as plain-text values.

---

## Mock → Azure mapping (ADR-001 §Prototype mapping)

| Prototype (local dev) | Azure (production) |
|----------------------|--------------------|
| SQLite / embedded Postgres | Azure PostgreSQL Flexible Server (VNet-delegated) |
| In-process cache dict | Azure Cache for Redis Premium (private endpoint) |
| In-process pub/sub bus | Azure Service Bus Premium + Event Grid |
| Local encrypted secret store | Azure Key Vault Premium (HSM) |
| FastAPI middleware | Azure API Management policies |
| Injected dev principal | User-Assigned Managed Identity |
| stdout JSON logs | OTel OTLP → Application Insights / Log Analytics |

Switching from prototype to Azure is `CONNECTOR_MODE=live` in Container Apps env plus
replacing local service URIs with the Azure endpoints in the app's Key Vault secrets.
No application code changes are required (ADR-001 §Prototype mapping contract).

---

## Deploy

### Prerequisites

- Azure CLI >= 2.57; Bicep CLI >= 0.26
- Contributor + User Access Administrator on the target subscription
- A bootstrap Key Vault for the `pgAdminPassword` secret (or supply inline for dev)
- Container registry with broker-api and broker-worker images tagged

### Commands

```bash
# 1. Lint
az bicep build --file infra/main.bicep

# 2. What-if (dry run)
az deployment sub what-if \
  --location westeurope \
  --template-file infra/main.bicep \
  --parameters @infra/main.parameters.example.json

# 3. Deploy
az deployment sub create \
  --location westeurope \
  --template-file infra/main.bicep \
  --parameters @infra/main.parameters.example.json \
  --name broker-deploy-$(date +%Y%m%d%H%M)
```

### Post-deploy steps

1. Grant the Container Apps UAMI the following RBAC roles:
   - `Key Vault Secrets User` on the Key Vault
   - `Azure Service Bus Data Owner` on the Service Bus namespace
   - `Redis Cache Contributor` on the Redis cache
   - PostgreSQL: create a database login for the MI client ID
2. Store secrets in Key Vault:
   - `pg-connection-string` — `postgresql+asyncpg://...`
   - `redis-access-key` — from Redis `listKeys`
   - Per-source credentials: `sf-client-id`, `sf-private-key`, `genesys-client-secret`, etc.
3. Configure APIM API definitions by importing the OpenAPI 3.1 spec from the broker API
   (`GET /openapi.json`) and attaching the `broker-api-backend` backend.
4. Register Event Grid subscriptions for credential rotation (Key Vault SecretNearExpiry
   events → `broker-worker` webhook path `/internal/kv-rotation`).

---

## Design constraints honoured

- **No public data-plane endpoints** — PostgreSQL, Redis, Service Bus use private endpoints or
  VNet delegation. APIM is the sole public-facing component (gateway only, VNet External mode).
- **Managed Identity everywhere** — no connection strings or API keys in Container Apps env
  variables; all secrets are Key Vault references resolved by the MI at runtime.
- **Zone redundancy** — PostgreSQL, Redis, Service Bus, Container Apps Environment are all
  zone-redundant where the SKU supports it.
- **ADR-008 WORM audit** — `worm_audit_CL` custom table in Log Analytics has 7-year retention.
  PostgreSQL RLS (Row Security Policies for `tenant_id` — ADR-011) is applied by the broker
  migration scripts, not by Bicep (schema is application-owned).
