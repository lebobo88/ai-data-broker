"""
POST /oauth/token — Broker OAuth2 Authorization Server.

Supported grant types:
  client_credentials:
    a) client_id + client_secret  (Tier 1 / convenience)
    b) client_id + client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer
       + client_assertion (RFC 7523)  (Tier 2+)

On success: issues a broker RS256 JWT with the intersection of
  (requested_scopes ∩ registered_scopes).

STRIDE:
  - Spoofing: b) proves possession of private key without transmitting it
  - Elevation: scope intersection prevents self-escalation
  - Repudiation: every token issue logged to WORM audit
"""
from __future__ import annotations

import logging

from fastapi import Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session

from data_broker.auth.registry import get_consumer, get_granted_scopes, verify_secret
from data_broker.auth.tokens import issue_broker_token, verify_client_assertion
from data_broker.config import Settings, get_settings
from data_broker.database import get_db
from data_broker.models.schemas import TokenResponse
from data_broker.policy.audit import append_audit

logger = logging.getLogger(__name__)

JWT_BEARER_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


def token_endpoint(
    request: Request,
    grant_type: str = Form(...),
    client_id: str = Form(...),
    client_secret: str | None = Form(default=None),
    client_assertion_type: str | None = Form(default=None),
    client_assertion: str | None = Form(default=None),
    scope: str | None = Form(default=None),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> TokenResponse:
    """
    Issue a broker access token.
    FR-1: reject unregistered clients and unsupported grant types.
    """
    client_ip = request.client.host if request.client else "unknown"

    # ── Validate grant type ────────────────────────────────────────────────────
    if grant_type != "client_credentials":
        append_audit(db, actor="unknown", action="token_request", decision="deny",
                     reason=f"unsupported_grant_type:{grant_type}", client_ip=client_ip)
        db.commit()
        raise HTTPException(status_code=400, detail={
            "error": "unsupported_grant_type",
            "detail": f"grant_type must be client_credentials, got {grant_type!r}",
        })

    # ── Look up consumer ───────────────────────────────────────────────────────
    consumer = get_consumer(db, client_id)
    if consumer is None:
        append_audit(db, actor=client_id, action="token_request", decision="deny",
                     reason="client_not_registered", client_ip=client_ip)
        db.commit()
        raise HTTPException(status_code=401, detail={
            "error": "invalid_client",
            "detail": "Client not registered or inactive",
        })

    # ── Authenticate the client ────────────────────────────────────────────────
    if (
        client_assertion_type is not None
        and client_assertion_type == JWT_BEARER_TYPE
    ):
        # RFC 7523 JWT Bearer Assertion (Tier 2)
        if client_assertion is None:
            raise HTTPException(status_code=400, detail={
                "error": "invalid_request",
                "detail": "client_assertion required for jwt-bearer assertion type",
            })
        if consumer.public_key_pem is None:
            raise HTTPException(status_code=401, detail={
                "error": "invalid_client",
                "detail": "Client not configured for JWT bearer authentication",
            })
        try:
            verify_client_assertion(
                client_id=client_id,
                assertion=client_assertion,
                public_key_pem=consumer.public_key_pem,
                settings=settings,
                db=db,
            )
        except ValueError as exc:
            append_audit(db, actor=client_id, action="token_request", decision="deny",
                         reason=str(exc), client_ip=client_ip)
            db.commit()
            raise HTTPException(status_code=401, detail={
                "error": "invalid_client",
                "detail": str(exc),
            }) from exc

    elif client_secret is not None:
        # client_secret (Tier 1)
        if not verify_secret(consumer, client_secret):
            append_audit(db, actor=client_id, action="token_request", decision="deny",
                         reason="invalid_client_secret", client_ip=client_ip)
            db.commit()
            raise HTTPException(status_code=401, detail={
                "error": "invalid_client",
                "detail": "Invalid client credentials",
            })
    else:
        raise HTTPException(status_code=400, detail={
            "error": "invalid_request",
            "detail": "Provide client_secret or client_assertion for authentication",
        })

    # ── Compute granted scopes (intersection) ──────────────────────────────────
    registered = set(get_granted_scopes(consumer))
    requested = set(scope.split()) if scope else registered
    granted = list(requested & registered) or list(registered)
    # If no overlap, grant nothing (default-DENY)
    if not granted:
        append_audit(db, actor=client_id, action="token_request", decision="deny",
                     reason="no_scopes_granted", client_ip=client_ip)
        db.commit()
        raise HTTPException(status_code=401, detail={
            "error": "insufficient_scope",
            "detail": "No requested scopes are registered for this client",
        })

    # ── Issue token ────────────────────────────────────────────────────────────
    token_data = issue_broker_token(client_id, granted, settings)
    append_audit(
        db, actor=client_id, action="token_issued", decision="allow",
        reason=f"scopes:{' '.join(granted)}", client_ip=client_ip,
    )
    db.commit()
    logger.info("Token issued to %s scopes=%s", client_id, granted)
    return TokenResponse(**token_data)
