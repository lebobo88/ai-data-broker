# Configuration Guide

This document covers all environment variables, per-source setup, the mock→live
workflow, and the production Key Vault / Managed Identity path.

---

## Environment Variables

### Core

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./data_broker.db` | SQLAlchemy connection string. Swap to `postgresql+asyncpg://...` for Azure. |
| `APP_NAME` | `Enterprise Data Broker` | Shown in API docs. |
| `DEBUG` | `false` | Enables SQLAlchemy echo + verbose logging. |
| `TOKEN_ISSUER` | `http://localhost:8000` | JWT `iss` claim for issued tokens. |
| `TOKEN_EXPIRY_SECONDS` | `900` | Bearer token lifetime (15 min). |

### PII Vault

| Variable | Default | Description |
|---|---|---|
| `VAULT_MASTER_KEY` | dev default | Master key for PII Fernet encryption. **Rotate with extreme caution** — changing this makes all stored PII unreadable. Prod: pull from Azure Key Vault. |
| `EMAIL_JOIN_KEY_SECRET` | dev default | HMAC secret for email join-key derivation. |

### Connector Secrets

| Variable | Default | Description |
|---|---|---|
| `CONNECTOR_SECRET_KEY` | dev default | Master key for connector-credential Fernet encryption. Stored secrets become unreadable if changed. Prod: from Key Vault. |
| `SECRET_PROVIDER` | `local` | `local` = Fernet/DB (default); `keyvault` = Azure Key Vault stub (wire in `secrets/provider.py`). |

### Connector Mode (per-source)

These default the mode at startup. The admin UI toggle (`/admin/connections`) overrides
them at runtime and persists the setting to the `source_connection` table.

| Variable | Default | Values |
|---|---|---|
| `CONNECTOR_MODE_SALESFORCE` | `mock` | `mock` \| `live` |
| `CONNECTOR_MODE_GENESYS` | `mock` | `mock` \| `live` |
| `CONNECTOR_MODE_JIRA` | `mock` | `mock` \| `live` |
| `CONNECTOR_MODE_M365` | `mock` | `mock` \| `live` |

### Per-Source Non-Secret Env Fallbacks

These are bootstrap defaults used when no `source_connection` row exists in the DB.
The admin UI saves values to `source_connection`; these env vars serve as a CI/CD
seeding mechanism. Secrets (private keys, tokens) must NOT be set here — use the
admin UI or the SecretProvider directly.

| Variable | Source | Description |
|---|---|---|
| `SALESFORCE_INSTANCE_URL` | Salesforce | e.g. `https://myorg.my.salesforce.com` |
| `SALESFORCE_CLIENT_ID` | Salesforce | Consumer Key from Connected App |
| `SALESFORCE_USERNAME` | Salesforce | Service account username |
| `GENESYS_REGION` | Genesys | Region code e.g. `usw2`, `euw1`, `apne1` |
| `GENESYS_CLIENT_ID` | Genesys | OAuth Client ID |
| `JIRA_BASE_URL` | Jira | e.g. `https://myorg.atlassian.net` |
| `JIRA_EMAIL` | Jira | Service account email |
| `M365_TENANT_ID` | M365 | Entra Tenant ID (GUID) |
| `M365_CLIENT_ID` | M365 | App Registration Client ID (GUID) |

### Admin UI

| Variable | Default | Description |
|---|---|---|
| `UI_SESSION_SECRET` | dev default | Signs admin session cookies (itsdangerous). Rotate in production. |

---

## Per-Source Credential Setup

### Salesforce — JWT Bearer (RS256)

**Credentials needed:**
- `private_key` (RSA private key PEM, 2048-bit minimum)
- Non-secret: `instance_url`, `client_id` (Consumer Key), `username`

**How to obtain:**
1. In Salesforce Setup → App Manager, create a **Connected App** with OAuth settings.
2. Enable **Use digital signatures** and upload your RSA certificate's public key.
3. Grant the Connected App permission to your service account via Manage → Edit Policies.
4. Run pre-authorization: `sf org login jwt --client-id <consumer-key> --jwt-key-file <private.key> --username <user> --instance-url <url>`.
5. Copy the Consumer Key → `client_id`. The RSA private key PEM → secret `salesforce:private_key`.

**Secret key name:** `salesforce:private_key`

---

### Genesys Cloud — Client Credentials

**Credentials needed:**
- `client_secret` (OAuth client secret)
- Non-secret: `region`, `client_id`

**How to obtain:**
1. In Genesys Admin → OAuth → Add Client. Choose **Client Credentials** grant type.
2. Assign roles (e.g. `Analytics Administrator`, `Conversation Administrator`).
3. Copy Client ID → `client_id`. Copy Client Secret → secret `genesys:client_secret`.
4. Set `region` to your org's region code (visible in the Genesys Cloud URL: `apps.<region>.mypurecloud.com`).

**Secret key name:** `genesys:client_secret`

---

### Jira Cloud — Email + API Token

**Credentials needed:**
- `api_token` (Atlassian API token)
- Non-secret: `base_url`, `email`

**How to obtain:**
1. Log into `id.atlassian.com` → **Security** → **Create and manage API tokens** → **Create API token**.
2. Copy the token (shown once) → secret `jira:api_token`.
3. `email` is the Atlassian account email address of the service account.
4. `base_url` is your Jira Cloud URL: `https://myorg.atlassian.net`.

**Secret key name:** `jira:api_token`

---

### Microsoft 365 — Entra Client Credentials

**Credentials needed:**
- `client_secret` (App Registration secret)
- Non-secret: `tenant_id`, `client_id`

**How to obtain:**
1. In Azure Portal → Entra ID → App registrations → **New registration**.
2. Under **Certificates & secrets**, create a new **Client secret** (copy it immediately — shown once).
3. Under **API permissions**, add **Microsoft Graph** → **Application permissions**: `User.Read.All`, `Mail.Read` (or scopes relevant to your use case). **Grant admin consent**.
4. Copy **Application (client) ID** → `client_id`. Copy **Directory (tenant) ID** → `tenant_id`.
5. Client secret → `m365:client_secret`.

**Secret key name:** `m365:client_secret`

---

## Mock → Live Workflow

The broker uses mock connectors by default (no external credentials needed). To switch
a source to live production data:

1. **Navigate** to Admin Console → **Connections** (`/admin/connections`).
2. **Enter configuration** for the source (non-secret fields like URLs, client IDs).
3. **Enter secrets** (write-only inputs; existing secrets show `•••• set`, never echoed).
4. Click **Save Configuration**.
5. Click **Test Connection**. The broker performs a minimal real auth call and shows the result inline. Fix any issues and retry until the test shows **OK**.
6. Click **Switch to live**. The guard only allows this when the last test passed.
7. The broker immediately starts routing API calls for that source through the live connector. The mode is persisted to `source_connection.mode` and survives server restarts.

To revert: click **Switch to mock**. No test is required to switch back.

---

## Production: Azure Key Vault + Managed Identity

The `LOCAL` secret provider (default) stores credentials Fernet-encrypted in SQLite/Postgres.
For production, replace it with Azure Key Vault backed by Managed Identity:

1. Create an Azure Key Vault. Assign the **Key Vault Secrets User** role to the broker's
   Managed Identity.
2. Set `SECRET_PROVIDER=keyvault` in your environment.
3. In `src/data_broker/secrets/provider.py`, implement `KeyVaultProvider.get_secret` /
   `set_secret` / `delete_secret` / `list_keys` using the Azure SDK:
   ```python
   from azure.identity import ManagedIdentityCredential
   from azure.keyvault.secrets import SecretClient
   client = SecretClient(
       vault_url="https://<vault>.vault.azure.net/",
       credential=ManagedIdentityCredential(),
   )
   ```
4. Key naming: Jinja-template the secret names into Key Vault-compatible names
   (Key Vault secret names may not contain colons — replace `:` with `-`).

Similarly, `VAULT_MASTER_KEY`, `EMAIL_JOIN_KEY_SECRET`, `CONNECTOR_SECRET_KEY`,
and `UI_SESSION_SECRET` should all be sourced from Key Vault references or
environment variables injected via a Managed Identity at deploy time.

---

## Live SDK Installation

```bash
pip install 'data-broker[live]'
```

This installs:
- `simple-salesforce` — Salesforce REST + Bulk API
- `PureCloudPlatformClientV2` — Genesys Cloud Python SDK
- `atlassian-python-api` — Jira / Atlassian REST API
- `msgraph-sdk` — Microsoft Graph typed SDK (M365 connector uses httpx directly as a lighter alternative; msgraph-sdk enables richer operations)

**Note:** The base install (`pip install data-broker`) and the dev install
(`pip install 'data-broker[dev]'`) do NOT require these SDKs. Mock mode works
without them. If a live connector is instantiated and its SDK is missing,
`test_connection()` returns `(False, "SDK 'X' not installed — Run: pip install 'data-broker[live]'")`.
