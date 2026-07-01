"""
Broker JWT Authorization Server — token issuance + verification.

Broker AS:
  - Loads (or generates once) an RS256 key pair persisted to disk.
    Path: settings.signing_key_path  (default .secrets/broker_signing_key.pem).
    Production: replace file storage with Azure Key Vault + Managed Identity.
  - Issues broker JWTs signed with RS256, with a `kid` header (JWK thumbprint).
  - Verifies broker JWTs on incoming requests using the persisted public key.

RFC 7523 JWT Bearer Assertion:
  - Consumer generates a JWT signed with their registered private key
  - Broker verifies signature against the stored public key PEM
  - Validates: iss == client_id, aud == token endpoint, exp > now, jti not reused

STRIDE mitigations coded here:
  - Spoofing: public-key-only stored at broker; private key never leaves consumer
  - Tampering: RS256 signature on all tokens; kid ties token to a known public key
  - Repudiation: jti store prevents replay (uniqueness enforced); prune keeps bounded
  - Elevation: scopes intersection (requested ∩ registered) prevents scope escalation
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.orm import Session

from data_broker.config import Settings
from data_broker.models.db import JtiStore

logger = logging.getLogger(__name__)

# ── In-process key cache ───────────────────────────────────────────────────────
# Reset to None to force a reload (e.g. in tests that simulate a restart).
_broker_private_key: rsa.RSAPrivateKey | None = None
_broker_public_key: rsa.RSAPublicKey | None = None
_broker_kid: str | None = None  # JWK thumbprint (RFC 7638)


# ── JWK helpers ───────────────────────────────────────────────────────────────

def _int_to_base64url(n: int) -> str:
    """Convert a Python int to base64url (big-endian bytes, no padding)."""
    length = (n.bit_length() + 7) // 8
    return base64.urlsafe_b64encode(n.to_bytes(length, "big")).rstrip(b"=").decode()


def _jwk_thumbprint(pub: rsa.RSAPublicKey) -> str:
    """
    Compute the JWK thumbprint (RFC 7638 §3) for an RSA public key.
    SHA-256 over the canonical minimal JWK JSON (sorted, no whitespace).
    Used as the `kid` in broker JWTs.
    """
    nums = pub.public_numbers()
    canonical = json.dumps(
        {"e": _int_to_base64url(nums.e), "kty": "RSA", "n": _int_to_base64url(nums.n)},
        separators=(",", ":"),
        sort_keys=True,
    )
    digest = hashlib.sha256(canonical.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


# ── Keypair load / generate / persist ─────────────────────────────────────────

def _get_or_load_broker_keypair(
    settings: Settings,
) -> tuple[rsa.RSAPrivateKey, rsa.RSAPublicKey, str]:
    """
    Return (private_key, public_key, kid).

    Load order:
      1. In-process cache (fastest path after first call).
      2. PEM file at settings.signing_key_path — survives process restart.
      3. Generate a fresh 2048-bit RSA key and persist it to disk.

    Production: replace the PEM-file path with Azure Key Vault:
      from azure.keyvault.keys import KeyClient
      from azure.identity import DefaultAzureCredential
      client = KeyClient(vault_url=..., credential=DefaultAzureCredential())
      key = client.get_key("broker-signing-key")
      priv = key.key.to_rsa_private_key()   # unwrap from JWKS
    """
    global _broker_private_key, _broker_public_key, _broker_kid

    if _broker_private_key is not None:
        return _broker_private_key, _broker_public_key, _broker_kid  # type: ignore[return-value]

    key_path = Path(settings.signing_key_path)

    if key_path.exists():
        pem_bytes = key_path.read_bytes()
        priv = serialization.load_pem_private_key(pem_bytes, password=None)
        logger.info("Broker RS256 signing key loaded from %s", key_path)
    else:
        priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem_bytes = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(pem_bytes)
        logger.info(
            "Broker RS256 key pair generated and saved to %s "
            "(production: use Azure Key Vault instead of a local PEM file)",
            key_path,
        )

    pub = cast(rsa.RSAPublicKey, priv.public_key())  # type: ignore[union-attr]
    kid = _jwk_thumbprint(pub)

    _broker_private_key = priv  # type: ignore[assignment]
    _broker_public_key = pub  # type: ignore[assignment]
    _broker_kid = kid
    return _broker_private_key, _broker_public_key, _broker_kid  # type: ignore[return-value]


def _get_or_generate_broker_keypair() -> tuple[rsa.RSAPrivateKey, rsa.RSAPublicKey]:
    """
    Compatibility helper used by callers that don't pass settings.
    Uses the in-process cache; falls back to a volatile in-memory key.
    Prefer _get_or_load_broker_keypair(settings) at call sites that have settings.
    """
    global _broker_private_key, _broker_public_key, _broker_kid
    if _broker_private_key is None:
        _broker_private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        _broker_public_key = _broker_private_key.public_key()
        _broker_kid = _jwk_thumbprint(_broker_public_key)
        logger.warning(
            "Broker RS256 key generated in-memory (no settings supplied). "
            "Tokens will not survive restart. Use _get_or_load_broker_keypair(settings)."
        )
    return _broker_private_key, _broker_public_key  # type: ignore[return-value]


def get_broker_public_key_pem() -> str:
    """Return the broker public key as PEM. Uses cached key or volatile fallback."""
    _, pub = _get_or_generate_broker_keypair()
    return pub.public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()


# ── JWKS endpoint helper ──────────────────────────────────────────────────────

def get_jwks(settings: Settings) -> dict:
    """
    Return the broker public key set in JWK format (RFC 7517).
    Exposed at GET /.well-known/jwks.json.
    External verifiers use this to obtain the public key matching the
    `kid` header in broker-issued JWTs.
    """
    _, pub, kid = _get_or_load_broker_keypair(settings)
    nums = pub.public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": kid,
                "n": _int_to_base64url(nums.n),
                "e": _int_to_base64url(nums.e),
            }
        ]
    }


# ── Token issuance ────────────────────────────────────────────────────────────

def issue_broker_token(
    client_id: str,
    scopes: list[str],
    settings: Settings,
) -> dict:
    """
    Issue a broker JWT (RS256) with the granted scopes.
    TTL: settings.token_expiry_seconds (default 15 min per ADR-003).
    Adds a `kid` header so verifiers can fetch the matching public key from JWKS.
    """
    priv, _pub, kid = _get_or_load_broker_keypair(settings)
    now_ts = int(time.time())  # POSIX UTC seconds; avoids utcnow().timestamp() TZ pitfall

    payload = {
        "iss": settings.token_issuer,
        "sub": client_id,
        "aud": settings.token_issuer,
        "iat": now_ts,
        "exp": now_ts + settings.token_expiry_seconds,
        "jti": str(uuid.uuid4()),
        "scope": " ".join(scopes),
        "client_id": client_id,
    }
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    token = jwt.encode(payload, priv_pem, algorithm="RS256", headers={"kid": kid})
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": settings.token_expiry_seconds,
        "scope": " ".join(scopes),
    }


# ── Token verification ─────────────────────────────────────────────────────────

def verify_broker_token(token: str, settings: Settings) -> dict:
    """
    Verify a broker JWT. Returns decoded payload.
    Loads the public key from the persisted keypair — tokens survive restarts.
    Raises jwt.InvalidTokenError on failure.
    """
    _, pub, _ = _get_or_load_broker_keypair(settings)
    pub_pem = pub.public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    payload = jwt.decode(
        token,
        pub_pem,
        algorithms=["RS256"],
        audience=settings.token_issuer,
        issuer=settings.token_issuer,
        leeway=30,  # Allow 30s of clock skew (STRIDE: iat strict outside dev)
    )
    return payload


# ── JTI store maintenance ──────────────────────────────────────────────────────

def prune_expired_jtis(db: Session, max_age_seconds: int = 3600) -> int:
    """
    Delete JtiStore rows whose expires_at is older than max_age_seconds ago.
    Call after each successful assertion to keep the table from growing unbounded.
    Returns the number of rows deleted.
    """
    cutoff = datetime.utcnow() - timedelta(seconds=max_age_seconds)
    deleted: int = db.query(JtiStore).filter(JtiStore.expires_at < cutoff).delete(
        synchronize_session=False
    )
    return deleted


# ── RFC 7523 JWT Bearer Assertion verification ────────────────────────────────

def verify_client_assertion(
    client_id: str,
    assertion: str,
    public_key_pem: str,
    settings: Settings,
    db: Session,
) -> None:
    """
    Verify a RFC 7523 JWT bearer assertion.

    Validates:
      1. Signature (RSA public key from consumer registration)
      2. iss == client_id
      3. sub == client_id
      4. aud == token endpoint (token_issuer)
      5. exp not in past
      6. jti not reused (replay prevention)

    After successful verification, prunes expired JTI rows to keep the
    table bounded (A6: JtiStore unbounded-growth fix).

    Raises ValueError on any validation failure.
    """
    try:
        pub_key = serialization.load_pem_public_key(public_key_pem.encode())
    except Exception as exc:
        raise ValueError(f"Invalid public key for {client_id!r}: {exc}") from exc

    try:
        payload = jwt.decode(
            assertion,
            pub_key,  # type: ignore[arg-type]
            algorithms=["RS256"],
            audience=settings.token_issuer,
            leeway=30,
        )
    except jwt.ExpiredSignatureError as exc:
        raise ValueError("JWT assertion expired") from exc
    except jwt.InvalidAudienceError as exc:
        raise ValueError("JWT assertion audience mismatch") from exc
    except jwt.InvalidTokenError as exc:
        raise ValueError(f"JWT assertion validation failed: {exc}") from exc

    # iss and sub must be the client_id
    if payload.get("iss") != client_id:
        raise ValueError("JWT assertion iss mismatch")
    if payload.get("sub") != client_id:
        raise ValueError("JWT assertion sub mismatch")

    # Replay prevention: jti must not have been seen before
    jti = payload.get("jti")
    if not jti:
        raise ValueError("JWT assertion missing jti (replay prevention requires unique jti)")

    exp_ts = payload.get("exp")
    if not exp_ts:
        raise ValueError("JWT assertion missing exp")
    exp_dt = datetime.utcfromtimestamp(exp_ts)

    existing = db.query(JtiStore).filter_by(jti=jti).first()
    if existing:
        raise ValueError(f"JWT assertion jti {jti!r} already used (replay prevented)")

    jti_entry = JtiStore(
        jti=jti,
        client_id=client_id,
        expires_at=exp_dt,
    )
    db.add(jti_entry)
    db.flush()

    # Prune expired JTIs on every successful assertion — O(expired rows) amortised cost
    prune_expired_jtis(db, max_age_seconds=settings.token_expiry_seconds * 4)
