"""
B3 — Retention / TTL enforcement engine (ADR-008).

Runs nightly (or on-demand via POST /governance/retention/run) and purges
canonical records whose TTL has expired, excluding any entity covered by an
active legal hold.

TTL defaults (ADR-008 §Table):
  contacts       90 days
  interactions   90 days  (30 days for those with a recording URL)
  audit_log      7 years  (2555 days — WORM; separate archive job, not purged here)
  lineage_log    7 years  (same)

Legal hold: any row in legal_holds where released_at IS NULL blocks purge
of the matching entity_id, regardless of TTL.

Purge protocol:
  1. Collect active legal-hold entity_ids
  2. For each entity table: tombstone + cryptographically erase records past TTL
     that are NOT in the hold set (mirrors the erasure pipeline)
  3. Write immutable purge-completion audit record
  4. Return structured counts

The function is callable directly (scheduled job) and also from the API.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from data_broker.config import Settings
from data_broker.models.db import Contact, Interaction, LegalHold
from data_broker.pii.vault import PiiVault
from data_broker.policy.audit import append_audit

logger = logging.getLogger(__name__)

# Default TTL in days per entity type (overridable via settings in future)
_DEFAULT_TTL_DAYS: dict[str, int] = {
    "contact": 90,
    "interaction": 90,
    "interaction_recording": 30,  # interactions that have a recording URL
    "audit": 7 * 365,   # 7 years — only referenced, not purged by this engine
    "lineage": 7 * 365,
}


def _active_hold_ids(db: Session) -> set[str]:
    """Return the set of entity_ids currently under an active legal hold."""
    rows = db.query(LegalHold.entity_id).filter(LegalHold.released_at.is_(None)).all()
    return {r[0] for r in rows}


def run_retention_purge(
    db: Session,
    settings: Settings,
    *,
    actor: str = "retention-engine",
    now: datetime | None = None,
) -> dict:
    """
    Execute one retention purge cycle.

    Returns:
        {
          "contacts_purged": int,
          "interactions_purged": int,
          "held_skipped": int,
          "audit_ref": str,
          "ran_at": str (ISO),
        }
    """
    now = now or datetime.utcnow()
    vault = PiiVault(settings, db)

    # ── Phase 1: collect active holds ─────────────────────────────────────────
    held_ids = _active_hold_ids(db)
    logger.info("retention_purge: active_holds=%d", len(held_ids))

    contacts_purged = 0
    interactions_purged = 0
    held_skipped = 0

    # ── Phase 2a: purge contacts ──────────────────────────────────────────────
    expired_contacts: list[Contact] = (
        db.query(Contact)
        .filter(
            Contact.tombstoned.is_(False),
            Contact.ttl.isnot(None),
            Contact.ttl < now,
        )
        .all()
    )

    for contact in expired_contacts:
        if contact.id in held_ids:
            held_skipped += 1
            logger.info("retention_purge: contact %s skipped (legal hold)", contact.id)
            continue
        # Tombstone + cryptographic erase (mirrors erasure.py protocol)
        contact.tombstoned = True
        contact.tombstoned_at = now
        contact.name_enc = None
        contact.email_enc = None
        contact.phone_enc = None
        contact.name_masked = "[purged]"
        contact.email_masked = "[purged]"
        contact.phone_masked = "[purged]"
        contact.email_hash = None
        vault.destroy_subject_key(contact.id)
        contacts_purged += 1
        logger.info("retention_purge: purged contact %s (ttl=%s)", contact.id, contact.ttl)

    # ── Phase 2b: purge interactions ──────────────────────────────────────────
    expired_interactions: list[Interaction] = (
        db.query(Interaction)
        .filter(
            Interaction.tombstoned.is_(False),
            Interaction.ttl.isnot(None),
            Interaction.ttl < now,
        )
        .all()
    )

    for interaction in expired_interactions:
        if interaction.id in held_ids:
            held_skipped += 1
            logger.info("retention_purge: interaction %s skipped (legal hold)", interaction.id)
            continue
        interaction.tombstoned = True
        interaction.tombstoned_at = now
        interaction.contact_email_enc = None
        interaction.contact_email_masked = "[purged]"
        interaction.contact_email_hash = None
        interaction.recording_url_enc = None
        interaction.recording_url_masked = "[purged]"
        vault.destroy_subject_key(interaction.id)
        interactions_purged += 1
        logger.info("retention_purge: purged interaction %s (ttl=%s)", interaction.id, interaction.ttl)

    # ── Phase 3: immutable audit record ───────────────────────────────────────
    import uuid
    audit_ref = f"retention:{uuid.uuid4()}"
    append_audit(
        db,
        actor=actor,
        action="retention_purge",
        decision="allow",
        reason=(
            f"contacts_purged={contacts_purged} "
            f"interactions_purged={interactions_purged} "
            f"held_skipped={held_skipped} "
            f"ref={audit_ref}"
        ),
        scope_requested="broker:admin:manage",
    )
    db.commit()

    result = {
        "contacts_purged": contacts_purged,
        "interactions_purged": interactions_purged,
        "held_skipped": held_skipped,
        "audit_ref": audit_ref,
        "ran_at": now.isoformat(),
    }
    logger.info("retention_purge: complete %s", result)
    return result


def set_contact_ttl(contact: Contact, *, days: int | None = None) -> None:
    """Set the TTL on a Contact based on the default schedule."""
    days_val = days if days is not None else _DEFAULT_TTL_DAYS["contact"]
    contact.ttl = datetime.utcnow() + timedelta(days=days_val)


def set_interaction_ttl(interaction: Interaction) -> None:
    """Set the TTL on an Interaction; shorter if it has a recording URL."""
    has_recording = bool(interaction.recording_url_enc or interaction.recording_url_masked)
    days = (
        _DEFAULT_TTL_DAYS["interaction_recording"]
        if has_recording
        else _DEFAULT_TTL_DAYS["interaction"]
    )
    interaction.ttl = datetime.utcnow() + timedelta(days=days)
