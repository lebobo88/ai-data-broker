"""
SQLAlchemy ORM models for the broker canonical store.

PII columns: plaintext is NEVER stored in canonical columns.
The *_enc columns hold Fernet-encrypted bytes; *_masked columns hold
the pattern-masked form safe to display without the :pii scope.
email_hash is an HMAC-SHA256 of the email, used for cross-source joins
and never exposed in API responses (STRIDE: info disclosure).
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from data_broker.database import Base


def _new_uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.utcnow()


# ── Consumer registry ─────────────────────────────────────────────────────────


class ConsumerRegistration(Base):
    """
    Registered OAuth2 consumer application.
    Default state: no scopes granted (default-DENY per ADR-003 / NFR-1).
    Public key stored as PEM; secret stored as SHA-256 hex.
    """

    __tablename__ = "consumer_registry"

    client_id: Mapped[str] = mapped_column(String, primary_key=True)
    # For client_secret auth (Tier 1) — SHA-256 hex, never plaintext
    client_secret_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # For RFC 7523 JWT bearer assertion (Tier 2+) — PEM public key
    public_key_pem: Mapped[str | None] = mapped_column(Text, nullable=True)
    assurance_tier: Mapped[int] = mapped_column(Integer, default=1)
    # Space-delimited granted scopes — registry-assigned, never self-declared
    granted_scopes: Mapped[str] = mapped_column(Text, default="")
    # JSON array of CIDR strings; empty = no restriction
    ip_allowlist: Mapped[str] = mapped_column(Text, default="[]")
    rate_limit_per_minute: Mapped[int] = mapped_column(Integer, default=60)
    daily_quota: Mapped[int] = mapped_column(Integer, default=10000)
    lawful_basis: Mapped[str | None] = mapped_column(String, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


# ── JWT replay prevention (RFC 7523 jti store) ────────────────────────────────


class JtiStore(Base):
    """Used JTI values to prevent replay attacks on JWT bearer assertions."""

    __tablename__ = "jti_store"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    jti: Mapped[str] = mapped_column(String, unique=True, nullable=False, index=True)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    used_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


# ── PII vault keys (per-subject) ──────────────────────────────────────────────


class VaultKey(Base):
    """
    Per-subject Fernet key stored as bytes (itself encrypted with master key).
    Destroying this record achieves cryptographic erasure (GDPR Art.17).
    """

    __tablename__ = "vault_keys"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    subject_id: Mapped[str] = mapped_column(String, nullable=False, index=True, unique=True)
    # Fernet key bytes encrypted with the master key
    encrypted_key_material: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    status: Mapped[str] = mapped_column(String, default="active")  # active | destroyed
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    destroyed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# ── Canonical contacts ────────────────────────────────────────────────────────


class Contact(Base):
    """
    Canonical BrokerContact record.
    PII is stored encrypted (_enc columns, Fernet/AES); canonical columns hold
    only the safe pattern-masked form.
    email_hash is used for internal joins only; never returned by the API.
    """

    __tablename__ = "contacts"

    # Broker stable ID: db:contact:<uuid>
    id: Mapped[str] = mapped_column(String, primary_key=True)
    source: Mapped[str] = mapped_column(String, nullable=False)  # salesforce|genesys|jira|m365
    external_ids: Mapped[dict] = mapped_column(JSON, default=dict)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)

    # PII T2 — pattern-masked display values (safe without :pii scope)
    name_masked: Mapped[str | None] = mapped_column(String, nullable=True)
    email_masked: Mapped[str | None] = mapped_column(String, nullable=True)
    phone_masked: Mapped[str | None] = mapped_column(String, nullable=True)

    # PII T2 — encrypted plaintext (Fernet, per-subject key)
    name_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    email_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    phone_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    # Internal join key: HMAC-SHA256(email, join_secret) — never in API responses
    email_hash: Mapped[str | None] = mapped_column(String, nullable=True, index=True)

    account_id: Mapped[str | None] = mapped_column(String, nullable=True)
    extensions: Mapped[dict] = mapped_column(JSON, default=dict)
    pii_tags: Mapped[dict] = mapped_column(JSON, default=dict)
    lineage: Mapped[dict] = mapped_column(JSON, default=dict)

    tombstoned: Mapped[bool] = mapped_column(Boolean, default=False)
    tombstoned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # B3 — retention TTL: purge engine deletes rows where ttl < now() (ADR-008)
    ttl: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


# ── Canonical interactions ─────────────────────────────────────────────────────


class Interaction(Base):
    """
    Canonical BrokerInteraction record.
    Joined to contacts via contact_email_hash (internal, never exposed).
    """

    __tablename__ = "interactions"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    source: Mapped[str] = mapped_column(String, nullable=False)  # genesys|m365
    external_ids: Mapped[dict] = mapped_column(JSON, default=dict)

    # contact_email: PII T2 — stored encrypted; masked for non-PII consumers
    contact_email_masked: Mapped[str | None] = mapped_column(String, nullable=True)
    contact_email_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    # Internal join key matching contacts.email_hash
    contact_email_hash: Mapped[str | None] = mapped_column(String, nullable=True, index=True)

    channel: Mapped[str | None] = mapped_column(String, nullable=True)
    direction: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # recordingUrl: PII T2 — stored encrypted
    recording_url_masked: Mapped[str | None] = mapped_column(String, nullable=True)
    recording_url_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)

    # PII tags detected at ingest (mirrors Contact.pii_tags — A5 fix)
    pii_tags: Mapped[dict] = mapped_column(JSON, default=dict)

    extensions: Mapped[dict] = mapped_column(JSON, default=dict)
    lineage: Mapped[dict] = mapped_column(JSON, default=dict)

    tombstoned: Mapped[bool] = mapped_column(Boolean, default=False)
    tombstoned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # B3 — retention TTL (ADR-008): recording URL gets shorter TTL (30d)
    ttl: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ── WORM audit log ────────────────────────────────────────────────────────────


class AuditLog(Base):
    """
    Append-only audit log (WORM).
    No DELETE or UPDATE path exists in the application code (FR-10 / ADR-003 STRIDE).
    In production: back with Azure Log Analytics (append-only).
    """

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=_now, index=True)
    actor: Mapped[str] = mapped_column(String, nullable=False)  # client_id
    action: Mapped[str] = mapped_column(String, nullable=False)
    decision: Mapped[str] = mapped_column(String, nullable=False)  # allow | deny
    entity: Mapped[str | None] = mapped_column(String, nullable=True)
    fields: Mapped[list] = mapped_column(JSON, default=list)
    reason: Mapped[str | None] = mapped_column(String, nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String, nullable=True)
    scope_requested: Mapped[str | None] = mapped_column(String, nullable=True)
    # B7 — tamper-evident hash chain (ADR-003 WORM)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entry_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


# ── Column-level PII lineage ──────────────────────────────────────────────────


class LineageLog(Base):
    """Column-level PII lineage record created at ingest (ADR-004)."""

    __tablename__ = "lineage_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_type: Mapped[str] = mapped_column(String, nullable=False)  # contact|interaction
    entity_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    field_path: Mapped[str] = mapped_column(String, nullable=False)
    pii_type: Mapped[str] = mapped_column(String, nullable=False)
    sensitivity_tier: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    connector_version: Mapped[str] = mapped_column(String, nullable=False)
    normalization_version: Mapped[str] = mapped_column(String, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ── Reversible PII token store (scope-2 tokenisation — A4) ───────────────────


class PiiToken(Base):
    """
    Maps a reversible token reference to Fernet-encrypted PII.

    token_ref: UUID string used in the token string "[tok:<uuid>]".
    subject_id: the vault subject whose Fernet key was used to encrypt the value.
    ciphertext: Fernet-encrypted bytes — only decryptable with the subject's key.

    Deletion/vault-key destruction achieves cryptographic erasure of the token.
    """

    __tablename__ = "pii_tokens"

    token_ref: Mapped[str] = mapped_column(String, primary_key=True)
    subject_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ── Daily quota counters ──────────────────────────────────────────────────────


class QuotaCounter(Base):
    """Daily API request counter per consumer (ABAC quota axis)."""

    __tablename__ = "quota_counters"
    __table_args__ = (UniqueConstraint("client_id", "date_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[str] = mapped_column(String, nullable=False)
    date_key: Mapped[str] = mapped_column(String, nullable=False)  # YYYY-MM-DD
    count: Mapped[int] = mapped_column(Integer, default=0)


# ── Connector secret store ────────────────────────────────────────────────────


class SourceSecret(Base):
    """
    Fernet-encrypted connector credentials.

    key format: "<source>:<field>" e.g. "salesforce:private_key".
    ciphertext is always a Fernet token — NEVER plaintext.
    Decryption key derived from settings.connector_secret_key (see secrets/provider.py).
    """

    __tablename__ = "source_secret"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)


# ── Source connection configuration ──────────────────────────────────────────


class SourceConnection(Base):
    """
    Per-source connection configuration: non-secret fields + mode.

    NON-secret fields (urls, client_ids, usernames, regions) are stored here
    as a JSON blob. Secrets (private keys, client secrets, API tokens) are
    stored separately in SourceSecret via the SecretProvider.

    mode: "mock" | "live" — overrides settings.connector_mode_* when set via
    the admin UI. Persisted so mode survives server restarts.

    last_test_status: "ok" | "fail" | None — guard for mode toggle:
    switching to live requires last_test_status == "ok".
    """

    __tablename__ = "source_connection"

    source: Mapped[str] = mapped_column(String, primary_key=True)  # salesforce|genesys|jira|m365
    mode: Mapped[str] = mapped_column(String, default="mock")       # mock|live
    config_json: Mapped[dict] = mapped_column(JSON, default=dict)   # non-secret fields only
    last_test_status: Mapped[str | None] = mapped_column(String, nullable=True)  # ok|fail
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_now, onupdate=_now)


# ── Legal hold (B3 — ADR-008 §4) ─────────────────────────────────────────────


class LegalHold(Base):
    """
    Legal hold record — prevents a subject from being purged by the retention engine.
    Active holds: released_at IS NULL.
    Released holds: released_at IS NOT NULL (historical record preserved).
    """

    __tablename__ = "legal_holds"
    __table_args__ = (
        Index("ix_legal_holds_entity_id_active", "entity_id"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True, default=_new_uuid)
    entity_type: Mapped[str] = mapped_column(String, nullable=False)  # contact|interaction|...
    entity_id: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)    # DSAR | litigation | regulatory
    held_by: Mapped[str] = mapped_column(String, nullable=False)  # broker-admin user / trigger
    held_at: Mapped[datetime] = mapped_column(DateTime, default=_now, nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    released_by: Mapped[str | None] = mapped_column(String, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
