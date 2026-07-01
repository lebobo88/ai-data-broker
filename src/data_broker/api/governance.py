"""
Governance endpoints:
  POST /pii/erase/{subjectId}         — GDPR Art.17 right-to-erasure (FR-8)
  POST /pii/rehydrate                 — Reverse a scope-2 PII token (A4)
  GET  /governance/ropa               — Records of Processing (FR-9)
  GET  /governance/audit              — WORM audit log, admin only (FR-10)
  POST /governance/retention/run      — B3: trigger retention purge (admin)
  GET  /governance/audit/verify       — B7: verify audit hash chain (admin)
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from data_broker.api.deps import get_current_consumer, require_scope
from data_broker.config import Settings, get_settings
from data_broker.database import get_db
from data_broker.governance.erasure import erase_subject as _do_erase
from data_broker.governance.ropa import build_ropa
from data_broker.models.db import ConsumerRegistration, PiiToken
from data_broker.models.schemas import AuditEntry, RopaEntry
from data_broker.pii.vault import PiiVault
from data_broker.policy.audit import query_audit, verify_audit_chain
from data_broker.policy.engine import PolicyDecision

router = APIRouter(tags=["governance"])

_TOKEN_RE = re.compile(r"^\[tok:([0-9a-f-]+)\]$")


# ── GDPR Art.17 erasure ───────────────────────────────────────────────────────

@router.post("/pii/erase/{subject_id}")
def erase_subject(
    subject_id: str,
    request: Request,
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("broker:admin:manage", entity="PiiErase")),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    """
    GDPR Art.17 right-to-erasure.
    Delegates to governance.erasure.erase_subject which resolves the full
    subject graph (contact + all interactions sharing the same email_hash)
    before tombstoning.  FR-8.
    """
    result = _do_erase(db, settings, subject_id, actor=consumer.client_id)
    return {
        "subjectId": result["subject_id"],
        "tombstoned": result["tombstoned"],
        "signalsEmitted": result["signals_emitted"],
        "auditRef": result["audit_ref"],
    }


# ── Reversible PII token rehydration (A4) ─────────────────────────────────────

class RehydrateRequest(BaseModel):
    token: str


@router.post("/pii/rehydrate")
def rehydrate_pii_token(
    body: RehydrateRequest,
    request: Request,
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(
        require_scope("salesforce:contacts:read:pii", entity="PiiRehydrate")
    ),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    """
    Resolve a scope-2 reversible PII token back to its plaintext value.
    Requires a :pii scope (gated by require_scope above).
    Returns {"value": "<plaintext>"}.
    Returns 404 for unknown tokens, 400 for malformed token strings.
    """
    m = _TOKEN_RE.match(body.token)
    if not m:
        raise HTTPException(
            status_code=400,
            detail={"error": "invalid_token", "detail": "Token format must be [tok:<uuid>]"},
        )
    token_ref = m.group(1)

    row = db.query(PiiToken).filter_by(token_ref=token_ref).first()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "detail": "Token not found or already expired"},
        )

    vault = PiiVault(settings, db)
    try:
        plaintext = vault.decrypt(row.subject_id, row.ciphertext)
    except Exception:
        plaintext = None

    if plaintext is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "detail": "Token value could not be decrypted"},
        )

    return {"value": plaintext}


# ── Records of Processing (Art.30) ────────────────────────────────────────────

@router.get("/governance/ropa", response_model=list[RopaEntry])
def get_ropa(
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("broker:audit:read", entity="RoPA")),
) -> list[RopaEntry]:
    """
    Records of Processing generated from the connector/schema registry.
    FR-9. Never hand-maintained — derived from governance.ropa.build_ropa().
    """
    return [RopaEntry(**e) for e in build_ropa()]


# ── WORM audit log ────────────────────────────────────────────────────────────

@router.get("/governance/audit", response_model=list[AuditEntry])
def get_audit(
    limit: int = Query(default=100, le=1000),
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("broker:audit:read", entity="AuditLog")),
    db: Session = Depends(get_db),
) -> list[AuditEntry]:
    """
    WORM audit log — admin scope only. FR-10.
    No delete/update path exists for this endpoint or the underlying table.
    """
    entries = query_audit(db, limit=limit)
    return [
        AuditEntry(
            ts=e.ts,
            actor=e.actor,
            action=e.action,
            decision=e.decision,
            entity=e.entity,
            fields=e.fields or [],
            reason=e.reason,
        )
        for e in entries
    ]


# ── B3: Retention purge (admin) ───────────────────────────────────────────────

@router.post("/governance/retention/run")
def run_retention(
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("broker:admin:manage", entity="Retention")),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict:
    """
    B3: Execute one retention purge cycle.
    Purges contacts and interactions past their TTL, honouring active legal holds.
    Admin scope required.
    """
    from data_broker.governance.retention import run_retention_purge

    result = run_retention_purge(db, settings, actor=consumer.client_id)
    return result


# ── B7: Audit chain verification (admin) ──────────────────────────────────────

@router.get("/governance/audit/verify")
def verify_audit(
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("broker:audit:read", entity="AuditVerify")),
    db: Session = Depends(get_db),
) -> dict:
    """
    B7: Verify the tamper-evident hash chain of the WORM audit log.
    Returns {"ok": true, "length": N} or {"ok": false, "first_broken_index": i, ...}.
    Admin/audit scope required.
    """
    return verify_audit_chain(db)
