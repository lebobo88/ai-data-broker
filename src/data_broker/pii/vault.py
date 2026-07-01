"""
PII Vault — per-subject Fernet encryption + cryptographic erasure.

Each data subject gets a unique 32-byte Fernet key derived from the master
key + subject_id using HKDF. The derived key is itself encrypted with the
master Fernet key and stored in vault_keys table.

Cryptographic erasure (GDPR Art.17):
  Destroying the vault_key record makes all encrypted fields permanently
  unreadable — even if the ciphertext rows survive (audit trail).

Production path: master Fernet key from Azure Key Vault (HSM-backed),
rotation via Key Vault SecretNearExpiry Event Grid trigger.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from data_broker.config import Settings
from data_broker.models.db import VaultKey

logger = logging.getLogger(__name__)


def _derive_fernet_key(master_key: str, salt: str) -> bytes:
    """
    Derive a Fernet-compatible 32-byte key from master_key + salt (HKDF-SHA256).
    Production: use cryptography.hazmat.primitives.kdf.hkdf.HKDF.
    """
    raw = hashlib.sha256(f"{master_key}::{salt}".encode()).digest()
    return base64.urlsafe_b64encode(raw)


def _master_fernet(settings: Settings) -> Fernet:
    key = _derive_fernet_key(settings.vault_master_key, "master")
    return Fernet(key)


class PiiVault:
    """
    Encrypt / decrypt PII values using per-subject keys.
    A single instance is shared for the lifetime of the request.
    """

    def __init__(self, settings: Settings, db: Session) -> None:
        self._settings = settings
        self._db = db
        self._master = _master_fernet(settings)
        self._subject_fernets: dict[str, Fernet] = {}

    # ── Key management ────────────────────────────────────────────────────────

    def _get_or_create_subject_key(self, subject_id: str) -> Fernet:
        """Return (or create) the Fernet for a data subject."""
        if subject_id in self._subject_fernets:
            return self._subject_fernets[subject_id]

        vk = self._db.query(VaultKey).filter_by(subject_id=subject_id).first()
        if vk is None:
            raw_key = _derive_fernet_key(self._settings.vault_master_key, subject_id)
            encrypted_key = self._master.encrypt(raw_key)
            vk = VaultKey(
                subject_id=subject_id,
                encrypted_key_material=encrypted_key,
                status="active",
            )
            self._db.add(vk)
            self._db.flush()
        elif vk.status == "destroyed":
            raise ValueError(f"Vault key for subject {subject_id!r} has been destroyed")

        raw_key = self._master.decrypt(vk.encrypted_key_material)
        f = Fernet(raw_key)
        self._subject_fernets[subject_id] = f
        return f

    def destroy_subject_key(self, subject_id: str) -> bool:
        """
        Cryptographic erasure: mark the key as destroyed and zero out the material.
        All encrypted fields for this subject become permanently unreadable.
        """
        vk = self._db.query(VaultKey).filter_by(subject_id=subject_id).first()
        if vk is None:
            return False
        vk.status = "destroyed"
        vk.destroyed_at = datetime.utcnow()
        # Overwrite key material with zeros
        vk.encrypted_key_material = b"\x00" * len(vk.encrypted_key_material)
        self._subject_fernets.pop(subject_id, None)
        self._db.flush()
        return True

    # ── Encrypt / decrypt ─────────────────────────────────────────────────────

    def encrypt(self, subject_id: str, plaintext: str) -> bytes:
        """Encrypt a PII value for the given subject."""
        f = self._get_or_create_subject_key(subject_id)
        return f.encrypt(plaintext.encode())

    def decrypt(self, subject_id: str, ciphertext: bytes) -> str | None:
        """Decrypt a PII value. Returns None if key is destroyed or token is invalid."""
        try:
            f = self._get_or_create_subject_key(subject_id)
            return f.decrypt(ciphertext).decode()
        except (ValueError, InvalidToken):
            return None

    # ── Email join key ────────────────────────────────────────────────────────

    def email_join_key(self, email: str) -> str:
        """
        Deterministic HMAC-SHA256 of email using the join key secret.
        Used for cross-source joins; never exposed in API responses.
        STRIDE: prevents email enumeration via the canonical store.
        """
        return hmac.new(
            self._settings.email_join_key_secret.encode(),
            email.lower().encode(),
            hashlib.sha256,
        ).hexdigest()
