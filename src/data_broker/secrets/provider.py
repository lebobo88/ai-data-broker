"""
SecretProvider abstraction for connector credential storage.

LocalVaultProvider: Fernet-encrypted secrets at rest in source_secret table.
  - Derive Fernet key from connector_secret_key setting (HKDF-SHA256 pattern
    mirroring pii/vault.py). Changing connector_secret_key invalidates all
    stored secrets — treat as a HSM-protected master key in production.

KeyVaultProvider: stub documenting the Azure Key Vault / Managed Identity path.

Production path: set SECRET_PROVIDER=keyvault and wire the Azure SDK via
  Managed Identity (see docs/CONFIGURATION.md).
"""
from __future__ import annotations

import base64
import hashlib
import logging
from typing import Protocol, runtime_checkable

from cryptography.fernet import Fernet
from sqlalchemy.orm import Session

from data_broker.config import Settings

logger = logging.getLogger(__name__)


# ── Key derivation (mirrors pii/vault.py pattern) ─────────────────────────────


def _derive_connector_key(master_key: str) -> bytes:
    """Derive a Fernet-compatible 32-byte key from the connector_secret_key."""
    raw = hashlib.sha256(f"{master_key}::connector-secrets".encode()).digest()
    return base64.urlsafe_b64encode(raw)


# ── Protocol ──────────────────────────────────────────────────────────────────


@runtime_checkable
class SecretProvider(Protocol):
    """Interface for connector secret storage."""

    def get_secret(self, key: str) -> str | None: ...
    def set_secret(self, key: str, value: str) -> None: ...
    def delete_secret(self, key: str) -> None: ...
    def list_keys(self) -> list[str]: ...


# ── Local (Fernet / DB) implementation ────────────────────────────────────────


class LocalVaultProvider:
    """
    Fernet-encrypted secrets stored in the source_secret ORM table.

    If db is provided (FastAPI dependency-injected session), uses it directly
    so secrets participate in the request's transaction. If db is None, opens
    its own short-lived session per operation (used by live-connector init).

    NEVER stores plaintext. At-rest value in source_secret.ciphertext is always
    a Fernet token (opaque bytes).
    """

    def __init__(self, settings: Settings, db: Session | None = None) -> None:
        self._settings = settings
        self._db = db
        key = _derive_connector_key(settings.connector_secret_key)
        self._fernet = Fernet(key)

    # ── DB session management ─────────────────────────────────────────────────

    def _get_db(self) -> tuple[Session, bool]:
        """Return (session, should_close). Opens own session if none injected."""
        if self._db is not None:
            return self._db, False
        from data_broker.database import get_session_factory  # lazy to avoid circular

        return get_session_factory()(), True

    # ── SecretProvider interface ──────────────────────────────────────────────

    def get_secret(self, key: str) -> str | None:
        from data_broker.models.db import SourceSecret  # lazy — avoids circular at module load

        db, should_close = self._get_db()
        try:
            row = db.query(SourceSecret).filter_by(key=key).first()
            if row is None:
                return None
            return self._fernet.decrypt(row.ciphertext).decode()
        except Exception:
            logger.exception("Failed to decrypt secret %r", key)
            return None
        finally:
            if should_close:
                db.close()

    def set_secret(self, key: str, value: str) -> None:
        from data_broker.models.db import SourceSecret

        db, should_close = self._get_db()
        try:
            ciphertext = self._fernet.encrypt(value.encode())
            row = db.query(SourceSecret).filter_by(key=key).first()
            if row is None:
                row = SourceSecret(key=key, ciphertext=ciphertext)
                db.add(row)
            else:
                row.ciphertext = ciphertext
            db.flush()
            if should_close:
                db.commit()
        finally:
            if should_close:
                db.close()

    def delete_secret(self, key: str) -> None:
        from data_broker.models.db import SourceSecret

        db, should_close = self._get_db()
        try:
            row = db.query(SourceSecret).filter_by(key=key).first()
            if row:
                db.delete(row)
                db.flush()
                if should_close:
                    db.commit()
        finally:
            if should_close:
                db.close()

    def list_keys(self) -> list[str]:
        from data_broker.models.db import SourceSecret

        db, should_close = self._get_db()
        try:
            return [r.key for r in db.query(SourceSecret).all()]
        finally:
            if should_close:
                db.close()


# ── Key Vault stub (prod path) ────────────────────────────────────────────────


class KeyVaultProvider:
    """
    Azure Key Vault + Managed Identity provider — production path.

    Wire via:
        from azure.keyvault.secrets import SecretClient
        from azure.identity import ManagedIdentityCredential
        client = SecretClient(
            vault_url="https://<vault>.vault.azure.net/",
            credential=ManagedIdentityCredential(),
        )

    Set SECRET_PROVIDER=keyvault in your environment / Key Vault reference.
    See docs/CONFIGURATION.md for the full Managed Identity setup guide.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def get_secret(self, key: str) -> str | None:
        raise NotImplementedError("wire Azure Key Vault via Managed Identity")

    def set_secret(self, key: str, value: str) -> None:
        raise NotImplementedError("wire Azure Key Vault via Managed Identity")

    def delete_secret(self, key: str) -> None:
        raise NotImplementedError("wire Azure Key Vault via Managed Identity")

    def list_keys(self) -> list[str]:
        raise NotImplementedError("wire Azure Key Vault via Managed Identity")


# ── Factory ───────────────────────────────────────────────────────────────────


def get_secret_provider(
    settings: Settings,
    db: Session | None = None,
) -> LocalVaultProvider | KeyVaultProvider:
    """
    Select the secret provider by settings.secret_provider.

    Pass db when you have a FastAPI-injected session (admin UI routes) so
    secrets participate in the request's transaction. Omit db when called
    from live-connector init (opens its own short-lived session per op).
    """
    if settings.secret_provider == "keyvault":
        return KeyVaultProvider(settings)
    return LocalVaultProvider(settings, db)
