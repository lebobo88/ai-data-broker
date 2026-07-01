"""
WORM audit log — append-only with tamper-evident hash chain (B7).

FR-10: Every authorization decision and PII access MUST append to audit.
No DELETE or UPDATE path exists in this module (WORM by convention; in
production: Azure Log Analytics append-only workspace).

STRIDE (Repudiation): both allow AND deny decisions are recorded, giving
a complete tamper-evident timeline of all access decisions.

B7 — Hash chain:
  entry_hash = SHA-256(canonical_fields + prev_hash)
  canonical_fields = "<id>|<ts_iso>|<actor>|<action>|<decision>|<entity>|<reason>"
  prev_hash for the first row is the genesis sentinel "0" * 64.
  verify_audit_chain() re-derives every hash and reports the first broken link.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime

from sqlalchemy.orm import Session

from data_broker.models.db import AuditLog

logger = logging.getLogger(__name__)

_GENESIS_HASH = "0" * 64


def _canonical_payload(entry: AuditLog, prev_hash: str) -> str:
    """Deterministic string over the entry's immutable fields + prev_hash."""
    return json.dumps(
        {
            "id": entry.id,
            "ts": entry.ts.isoformat() if entry.ts else "",
            "actor": entry.actor or "",
            "action": entry.action or "",
            "decision": entry.decision or "",
            "entity": entry.entity or "",
            "reason": entry.reason or "",
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _compute_hash(entry: AuditLog, prev_hash: str) -> str:
    payload = _canonical_payload(entry, prev_hash)
    return hashlib.sha256(payload.encode()).hexdigest()


def append_audit(
    db: Session,
    *,
    actor: str,
    action: str,
    decision: str,
    entity: str | None = None,
    fields: list[str] | None = None,
    reason: str | None = None,
    client_ip: str | None = None,
    scope_requested: str | None = None,
) -> AuditLog:
    """
    Append an audit entry and extend the hash chain.
    Must be called before db.commit() so the entry is included in the transaction.
    This is the ONLY write path for audit_log — there is intentionally no
    delete() or update() function in this module.
    """
    # Find the last entry's hash to form the chain link
    last = db.query(AuditLog).order_by(AuditLog.id.desc()).first()
    prev_hash = last.entry_hash if (last and last.entry_hash) else _GENESIS_HASH

    entry = AuditLog(
        ts=datetime.utcnow(),
        actor=actor,
        action=action,
        decision=decision,
        entity=entity,
        fields=fields or [],
        reason=reason,
        client_ip=client_ip,
        scope_requested=scope_requested,
        prev_hash=prev_hash,
        # entry_hash computed after flush (need the auto-assigned id)
    )
    db.add(entry)
    db.flush()  # assigns entry.id

    # Now compute and set the hash
    entry.entry_hash = _compute_hash(entry, prev_hash)
    db.flush()

    logger.debug(
        "AUDIT actor=%s action=%s decision=%s entity=%s reason=%s hash=%s",
        actor, action, decision, entity, reason, entry.entry_hash[:8],
    )
    return entry


def query_audit(
    db: Session,
    *,
    limit: int = 100,
    actor: str | None = None,
    decision: str | None = None,
) -> list[AuditLog]:
    """Read audit entries (admin scope only — enforcement in API layer)."""
    q = db.query(AuditLog).order_by(AuditLog.ts.desc())
    if actor:
        q = q.filter(AuditLog.actor == actor)
    if decision:
        q = q.filter(AuditLog.decision == decision)
    return q.limit(limit).all()


def verify_audit_chain(db: Session) -> dict:
    """
    Verify the integrity of the entire audit chain.

    Reads all rows in ascending id order and re-derives each entry_hash.
    Returns:
      {"ok": True, "length": N}                   — chain intact
      {"ok": False, "length": N,
       "first_broken_index": i,
       "broken_id": id}                            — first broken link
    """
    entries = db.query(AuditLog).order_by(AuditLog.id.asc()).all()
    if not entries:
        return {"ok": True, "length": 0}

    prev_hash = _GENESIS_HASH
    for idx, entry in enumerate(entries):
        # Skip legacy rows that predate the hash chain (no entry_hash stored)
        if entry.entry_hash is None:
            prev_hash = _GENESIS_HASH
            continue

        expected = _compute_hash(entry, prev_hash)
        if entry.entry_hash != expected:
            return {
                "ok": False,
                "length": len(entries),
                "first_broken_index": idx,
                "broken_id": entry.id,
            }
        prev_hash = entry.entry_hash

    return {"ok": True, "length": len(entries)}
