"""
Consumer registration store.

Consumers are registered (not runtime-assigned) with:
  clientId, secret or public key, assurance tier, granted scopes,
  rate-limit/quota, allowed IP ranges, lawful-basis note.

Default state: no scopes (default-DENY per NFR-1 / ADR-003).
"""
from __future__ import annotations

import hashlib
import json
import logging

from sqlalchemy.orm import Session

from data_broker.models.db import ConsumerRegistration

logger = logging.getLogger(__name__)


def hash_secret(secret: str) -> str:
    """SHA-256 hex of a client secret (never store plaintext)."""
    return hashlib.sha256(secret.encode()).hexdigest()


def register_consumer(
    db: Session,
    client_id: str,
    *,
    client_secret: str | None = None,
    public_key_pem: str | None = None,
    assurance_tier: int = 1,
    granted_scopes: list[str] | None = None,
    ip_allowlist: list[str] | None = None,
    rate_limit_per_minute: int = 60,
    daily_quota: int = 10000,
    lawful_basis: str | None = None,
) -> ConsumerRegistration:
    """Upsert a consumer registration."""
    existing = db.query(ConsumerRegistration).filter_by(client_id=client_id).first()
    scopes_str = " ".join(granted_scopes or [])
    ip_list_str = json.dumps(ip_allowlist or [])

    if existing:
        if client_secret is not None:
            existing.client_secret_hash = hash_secret(client_secret)
        if public_key_pem is not None:
            existing.public_key_pem = public_key_pem
        existing.assurance_tier = assurance_tier
        existing.granted_scopes = scopes_str
        existing.ip_allowlist = ip_list_str
        existing.rate_limit_per_minute = rate_limit_per_minute
        existing.daily_quota = daily_quota
        existing.lawful_basis = lawful_basis
        db.flush()
        return existing

    reg = ConsumerRegistration(
        client_id=client_id,
        client_secret_hash=hash_secret(client_secret) if client_secret else None,
        public_key_pem=public_key_pem,
        assurance_tier=assurance_tier,
        granted_scopes=scopes_str,
        ip_allowlist=ip_list_str,
        rate_limit_per_minute=rate_limit_per_minute,
        daily_quota=daily_quota,
        lawful_basis=lawful_basis,
    )
    db.add(reg)
    db.flush()
    return reg


def get_consumer(db: Session, client_id: str) -> ConsumerRegistration | None:
    return db.query(ConsumerRegistration).filter_by(client_id=client_id, is_active=True).first()


def verify_secret(consumer: ConsumerRegistration, secret: str) -> bool:
    if consumer.client_secret_hash is None:
        return False
    return hmac_compare(consumer.client_secret_hash, hash_secret(secret))


def hmac_compare(a: str, b: str) -> bool:
    """Timing-safe comparison (STRIDE: side-channel)."""
    import hmac as _hmac
    return _hmac.compare_digest(a.encode(), b.encode())


def get_granted_scopes(consumer: ConsumerRegistration) -> list[str]:
    return [s for s in consumer.granted_scopes.split() if s]


def get_ip_allowlist(consumer: ConsumerRegistration) -> list[str]:
    try:
        return json.loads(consumer.ip_allowlist or "[]")
    except json.JSONDecodeError:
        return []
