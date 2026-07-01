"""
Configuration — all settings via environment / .env.
No secrets in code; production values come from Key Vault.
"""
from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Enterprise Data Broker"
    debug: bool = False

    # ── Database ──────────────────────────────────────────────────────────────
    database_url: str = "sqlite:///./data_broker.db"

    # ── OAuth2 AS ─────────────────────────────────────────────────────────────
    token_issuer: str = "http://localhost:8000"
    token_expiry_seconds: int = 900  # 15 minutes per ADR-003

    # ── PII Vault ─────────────────────────────────────────────────────────────
    # In production: pull from Azure Key Vault using Managed Identity.
    # This string is hashed to a 32-byte Fernet key; changing it breaks
    # all stored vault entries — treat as a HSM-protected master key.
    vault_master_key: str = Field(
        default="dev-only-NOT-for-production-vault-master-key",
        description="Master key for PII vault encryption (Fernet AES-128-CBC).",
    )
    # Separate secret for HMAC-based email join-key derivation.
    email_join_key_secret: str = Field(
        default="dev-only-NOT-for-production-email-join-key",
        description="HMAC secret for deriving the email join key stored in canonical records.",
    )

    # ── Connector modes ───────────────────────────────────────────────────────
    # FR-11: connector selection is config-driven; swap to live without code changes.
    connector_mode_salesforce: Literal["mock", "live"] = "mock"
    connector_mode_genesys: Literal["mock", "live"] = "mock"
    connector_mode_jira: Literal["mock", "live"] = "mock"
    connector_mode_m365: Literal["mock", "live"] = "mock"

    # ── UI session ────────────────────────────────────────────────────────────
    # Signs admin session cookies (itsdangerous). Rotate in production.
    ui_session_secret: str = Field(
        default="dev-ui-session-secret-change-in-production",
        description="Secret for signing admin UI session cookies (itsdangerous).",
    )

    # ── Connector secret storage ──────────────────────────────────────────────
    # Key used to Fernet-encrypt connector credentials at rest in source_secret.
    # In production: pull from Azure Key Vault via Managed Identity; treat as
    # a HSM-protected master key. Changing this value invalidates all stored
    # connector secrets — rotate carefully (re-enter all credentials after rotation).
    connector_secret_key: str = Field(
        default="dev-only-NOT-for-production-connector-secret-key",
        description="Master key for connector secret Fernet encryption. Prod: from Key Vault.",
    )
    # Which SecretProvider backend to use: 'local' (DB Fernet) or 'keyvault' (stub).
    secret_provider: Literal["local", "keyvault"] = "local"

    # ── Per-source non-secret env fallbacks ────────────────────────────────────
    # These are used when no SourceConnection row exists in the DB.
    # Admin UI saves values to SourceConnection; these serve as bootstrap defaults.
    # Salesforce JWT Bearer: instance_url, client_id (consumer key), username
    salesforce_instance_url: str = ""
    salesforce_client_id: str = ""
    salesforce_username: str = ""
    # Genesys Cloud client_credentials: region, client_id
    genesys_region: str = "usw2"
    genesys_client_id: str = ""
    # Jira Cloud email+api_token: base_url, email
    jira_base_url: str = ""
    jira_email: str = ""
    # M365 Entra client_credentials: tenant_id, client_id
    m365_tenant_id: str = ""
    m365_client_id: str = ""

    # ── Broker AS signing key ─────────────────────────────────────────────────
    # Path to the RS256 private key PEM file used to sign broker JWTs.
    # Generated once on first start and reused on subsequent starts.
    # Production: load from Azure Key Vault (HSM-backed); set this path to a
    # Key Vault secret reference or use a managed-identity credential provider.
    # Changing this path (or deleting the file) forces a new keypair — all
    # previously issued tokens become unverifiable until they expire.
    signing_key_path: str = Field(
        default=".secrets/broker_signing_key.pem",
        description="Path to RS256 private key PEM for broker JWT signing (generated on first start).",
    )

    # ── Connector resilience (B1 + B2) ───────────────────────────────────────
    # ADR-007: outbound rate limiting + circuit breaker on live connectors.
    # Mock mode is unaffected — these knobs only apply to live connector wrappers.
    resilience_enabled: bool = True

    # Circuit breaker
    resilience_cb_failure_threshold: int = 5  # consecutive failures to OPEN
    resilience_cb_open_duration_secs: float = 30.0  # seconds before HALF_OPEN probe

    # Retry / back-off (ADR-007 §3)
    resilience_retry_max_attempts: int = 5
    resilience_retry_base_delay_secs: float = 2.0
    resilience_retry_max_delay_secs: float = 120.0
    resilience_retry_jitter_factor: float = 0.25

    # Per-source token-bucket overrides (0 = use built-in defaults from SOURCE_DEFAULTS)
    resilience_salesforce_capacity: float = 0.0
    resilience_salesforce_refill_rate: float = 0.0
    resilience_genesys_capacity: float = 0.0
    resilience_genesys_refill_rate: float = 0.0
    resilience_jira_capacity: float = 0.0
    resilience_jira_refill_rate: float = 0.0
    resilience_m365_capacity: float = 0.0
    resilience_m365_refill_rate: float = 0.0

    # ── Security extensions (stubs) ───────────────────────────────────────────
    # mTLS/DPoP extension points: ADR-003 Tier 3
    # Set to true to enforce; wire real cert/DPoP logic in api/deps.py.
    require_mtls_for_admin: bool = False
    require_dpop_for_pii: bool = False


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings
