"""
FastAPI dependencies — authentication, policy enforcement, mTLS/DPoP stubs.

Every protected endpoint depends on get_current_consumer() which:
  1. Extracts and verifies the broker JWT
  2. Populates request.state with consumer identity and rate-limit config
  3. Returns the ConsumerRegistration

STRIDE:
  Spoofing: JWT RS256 verification rejects forged tokens
  Elevation: ABAC check in require_scope() prevents scope escalation
"""
from __future__ import annotations

import logging

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from data_broker.auth.registry import get_consumer
from data_broker.auth.tokens import verify_broker_token
from data_broker.config import Settings, get_settings
from data_broker.database import get_db
from data_broker.models.db import ConsumerRegistration
from data_broker.policy.audit import append_audit
from data_broker.policy.engine import PolicyDecision, PolicyEngine, PolicyRequest, get_policy_engine

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)


def get_current_consumer(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ConsumerRegistration:
    """
    Verify the broker JWT and return the registered consumer.
    FR-2: Missing / expired / invalid token → 401.
    """
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail={"error": "missing_token", "detail": "Authorization: Bearer <token> required"},
        )

    try:
        payload = verify_broker_token(credentials.credentials, settings)
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail={"error": "token_expired", "detail": "Token has expired"})
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail={"error": "invalid_token", "detail": str(exc)})

    client_id = payload.get("client_id") or payload.get("sub")
    if not client_id:
        raise HTTPException(status_code=401, detail={"error": "invalid_token", "detail": "Missing client_id claim"})

    consumer = get_consumer(db, client_id)
    if consumer is None:
        raise HTTPException(
            status_code=401,
            detail={"error": "invalid_client", "detail": "Consumer not found or inactive"},
        )

    # Cache token scopes and consumer info in request.state for downstream use
    request.state.consumer_id = client_id
    request.state.token_scopes = payload.get("scope", "").split()
    request.state.assurance_tier = consumer.assurance_tier
    request.state.rate_limit_per_minute = consumer.rate_limit_per_minute

    return consumer


def get_client_ip(request: Request) -> str:
    """Extract client IP, handling X-Forwarded-For in proxy deployments."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def require_scope(required_scope: str, entity: str = ""):
    """
    FastAPI dependency factory: enforce a required scope via the ABAC engine.
    Logs both allow and deny decisions to WORM audit (FR-10).
    Returns a PolicyDecision so the route handler knows the mask level.
    """

    def _check(
        request: Request,
        consumer: ConsumerRegistration = Depends(get_current_consumer),
        db: Session = Depends(get_db),
        settings: Settings = Depends(get_settings),
        engine: PolicyEngine = Depends(get_policy_engine),
    ) -> PolicyDecision:
        client_ip = get_client_ip(request)
        token_scopes: list[str] = getattr(request.state, "token_scopes", [])
        assurance_tier: int = getattr(request.state, "assurance_tier", 1)

        pol_req = PolicyRequest(
            client_id=consumer.client_id,
            token_scopes=token_scopes,
            required_scope=required_scope,
            client_ip=client_ip,
            assurance_tier=assurance_tier,
            entity=entity,
        )
        decision = engine.evaluate(pol_req, consumer, db)

        # WORM audit — every decision (allow AND deny)
        append_audit(
            db,
            actor=consumer.client_id,
            action=f"access:{required_scope}",
            decision="allow" if decision.allowed else "deny",
            entity=entity or required_scope,
            reason=decision.reason,
            client_ip=client_ip,
            scope_requested=required_scope,
        )
        db.commit()

        if not decision.allowed:
            raise HTTPException(
                status_code=403,
                detail={"error": "forbidden", "detail": decision.reason},
            )
        return decision

    return _check


# ── mTLS/DPoP extension points (ADR-003 Tier 3) ───────────────────────────────
# STRIDE (Elevation): Tier 3 consumers must prove possession of the private key
# bound to the certificate/DPoP key in addition to the JWT bearer assertion.

def mtls_check(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """
    mTLS extension point — RFC 8705 certificate-bound tokens.
    Wire in: read request.state.client_cert (set by TLS terminator via
    X-Client-Cert header or NGINX $ssl_client_escaped_cert), verify
    thumbprint against consumer registration cnf.x5t#S256 claim.
    TODO: implement when deploying with APIM mTLS policy.
    """
    if settings.require_mtls_for_admin:
        # Production: verify client cert thumbprint
        client_cert = request.headers.get("X-Client-Cert-Thumbprint")
        if not client_cert:
            raise HTTPException(
                status_code=401,
                detail={"error": "mtls_required", "detail": "mTLS certificate required for admin operations"},
            )
        # TODO: verify thumbprint against consumer.cnf_x5t


def dpop_check(request: Request, settings: Settings = Depends(get_settings)) -> None:
    """
    DPoP extension point — RFC 9449 proof-of-possession.
    Wire in: read DPoP header, verify proof JWT, check jkt matches consumer
    registration, verify ath (access token hash) to bind proof to this token.
    TODO: implement when deploying to production.
    """
    if settings.require_dpop_for_pii:
        dpop_proof = request.headers.get("DPoP")
        if not dpop_proof:
            raise HTTPException(
                status_code=401,
                detail={"error": "dpop_required", "detail": "DPoP proof required for PII access"},
            )
        # TODO: verify DPoP proof per RFC 9449 §4.3
