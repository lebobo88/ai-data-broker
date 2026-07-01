"""
GDPR Art. 17 erasure service — single authoritative implementation.

Bug fixed (A1): the previous inline implementations in api/governance.py and
ui/routes.py cleared contact.email_hash BEFORE querying interactions, so
interactions were never found via the email_hash join.  They also matched
interactions only by Interaction.id == subject_id, which is wrong.

Subject-graph erasure protocol (ADR-004):
  1. Resolve subject_id to contacts (broker id | external id | email address)
  2. Capture email_hash(es) from each contact BEFORE zeroing any field
  3. Also compute email_hash if subject_id is an email address (handles
     parentless interactions that have no corresponding contact row)
  4. Find the FULL subject graph: all contacts + every interaction whose
     contact_email_hash matches any of the collected hashes
  5. Tombstone + zero *_enc / *_masked PII fields on every record
  6. Destroy vault key for each unique subject (cryptographic erasure)
  7. Emit erased events on the bus
  8. B5 — Propagate deletion to source connectors (best-effort, live mode only)
  9. Write one immutable audit record
  10. Commit and return structured counts + audit_ref

FR-8 / ADR-004.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from data_broker.bus.events import ChangeEvent, get_bus
from data_broker.config import Settings
from data_broker.connectors.registry import get_connector
from data_broker.models.db import Contact, Interaction
from data_broker.pii.vault import PiiVault
from data_broker.policy.audit import append_audit

logger = logging.getLogger(__name__)


def _propagate_deletions(
    contacts: list[Contact],
    settings: Settings,
) -> list[dict]:
    """
    B5: Best-effort deletion propagation to source connectors in live mode.

    For each erased contact, call connector.delete() for every external_id.
    Failures are logged and returned as audit details — they do NOT abort erasure.
    Returns a list of propagation result dicts for inclusion in the audit record.
    """

    results: list[dict] = []

    for contact in contacts:
        source = contact.source
        external_ids: dict = contact.external_ids or {}

        # Determine whether this source is in live mode
        mode_map = {
            "salesforce": settings.connector_mode_salesforce,
            "genesys": settings.connector_mode_genesys,
            "jira": settings.connector_mode_jira,
            "m365": settings.connector_mode_m365,
        }
        # Check runtime overrides too
        try:
            from data_broker.connectors.registry import _mode_overrides as _mo
            effective_mode = _mo.get(source) or mode_map.get(source, "mock")
        except Exception:
            effective_mode = mode_map.get(source, "mock")

        if effective_mode != "live":
            logger.debug(
                "b5_propagate: source=%s mock_mode — skipping delete for contact %s",
                source, contact.id,
            )
            results.append({
                "contact_id": contact.id,
                "source": source,
                "mode": "mock",
                "skipped": True,
            })
            continue

        # Live mode — call the connector's delete method for each external ID
        connector = get_connector(source, settings)
        if not hasattr(connector, "delete"):
            logger.warning("b5_propagate: connector %s has no delete() method", source)
            continue

        # Map source to its primary resource type
        resource_map = {
            "salesforce": "Contact",
            "genesys": "conversations",
            "jira": "User",
            "m365": "users",
        }
        resource = resource_map.get(source, source)

        for _key, ext_id in external_ids.items():
            try:
                delete_result = asyncio.run(connector.delete(resource, ext_id))
                results.append({
                    "contact_id": contact.id,
                    "source": source,
                    "external_id": ext_id,
                    "ok": delete_result.ok,
                    "detail": delete_result.detail,
                })
                logger.info(
                    "b5_propagate: source=%s id=%s ok=%s detail=%s",
                    source, ext_id, delete_result.ok, delete_result.detail,
                )
            except Exception as exc:
                # Best-effort: log and continue; local erasure already complete
                logger.warning(
                    "b5_propagate: source=%s id=%s FAILED: %s (continuing)",
                    source, ext_id, exc,
                )
                results.append({
                    "contact_id": contact.id,
                    "source": source,
                    "external_id": ext_id,
                    "ok": False,
                    "detail": str(exc)[:200],
                })

    return results


def erase_subject(
    db: Session,
    settings: Settings,
    subject_id: str,
    *,
    actor: str,
) -> dict:
    """
    Erase a data subject's full record graph (contacts + interactions).

    ``subject_id`` is resolved in order:
      1. Broker contact ID  (``db:contact:<uuid>``)
      2. External system ID value stored in ``Contact.external_ids``
      3. Email address — used to compute the HMAC join key so that parentless
         interactions (no corresponding contact row) are also erased

    Returns a dict with keys:
      subject_id, contacts_erased, interactions_erased, tombstoned,
      signals_emitted, audit_ref, propagation_results
    """
    vault = PiiVault(settings, db)
    now = datetime.utcnow()

    # ── 1. Resolve contacts ────────────────────────────────────────────────────
    contacts: list[Contact] = (
        db.query(Contact)
        .filter(Contact.tombstoned.is_(False), Contact.id == subject_id)
        .all()
    )

    if not contacts:
        # Try external ID value (any source system)
        contacts = [
            c
            for c in db.query(Contact).filter(Contact.tombstoned.is_(False)).all()
            if subject_id in (c.external_ids or {}).values()
        ]

    # ── 2. Collect email_hashes BEFORE clearing any contact field ─────────────
    # Clearing email_hash first was the original bug: queries ran after the clear
    # and found nothing.
    email_hashes: set[str] = set()
    for contact in contacts:
        if contact.email_hash:
            email_hashes.add(contact.email_hash)

    # ── 3. Erase-by-email path (parentless interactions + email-keyed contacts) ──
    # If subject_id looks like an email address, compute its HMAC and:
    #   a) add to email_hashes so interactions are captured in step 4
    #   b) also find any contacts whose email_hash matches (not already found by
    #      broker id / external_id) and add them to the erasure set
    if "@" in subject_id:
        computed_hash = vault.email_join_key(subject_id)
        email_hashes.add(computed_hash)
        # Extend contacts list with any not yet found by id/external_id
        found_ids = {c.id for c in contacts}
        email_contacts = (
            db.query(Contact)
            .filter(
                Contact.tombstoned.is_(False),
                Contact.email_hash == computed_hash,
            )
            .all()
        )
        for ec in email_contacts:
            if ec.id not in found_ids:
                contacts.append(ec)
                # The contact's own email_hash is already == computed_hash but
                # add defensively in case the stored hash differs (shouldn't happen)
                if ec.email_hash:
                    email_hashes.add(ec.email_hash)

    # ── 4. Find all interactions in the subject graph ─────────────────────────
    interactions: list[Interaction] = []
    if email_hashes:
        interactions = (
            db.query(Interaction)
            .filter(
                Interaction.tombstoned.is_(False),
                Interaction.contact_email_hash.in_(list(email_hashes)),
            )
            .all()
        )

    # ── 5. Tombstone contacts + zero encrypted fields ─────────────────────────
    contacts_erased = 0
    for contact in contacts:
        contact.tombstoned = True
        contact.tombstoned_at = now
        contact.name_enc = None
        contact.email_enc = None
        contact.phone_enc = None
        contact.name_masked = "[erased]"
        contact.email_masked = "[erased]"
        contact.phone_masked = "[erased]"
        contact.email_hash = None  # cleared AFTER we captured hashes in step 2
        contacts_erased += 1

    # ── 6. Tombstone interactions + zero encrypted fields ─────────────────────
    interactions_erased = 0
    for interaction in interactions:
        interaction.tombstoned = True
        interaction.tombstoned_at = now
        interaction.contact_email_enc = None
        interaction.contact_email_masked = "[erased]"
        interaction.contact_email_hash = None
        interaction.recording_url_enc = None
        interaction.recording_url_masked = "[erased]"
        interactions_erased += 1

    # ── 7. Cryptographic erasure — destroy vault keys ─────────────────────────
    vault.destroy_subject_key(subject_id)
    for contact in contacts:
        vault.destroy_subject_key(contact.id)
    for interaction in interactions:
        vault.destroy_subject_key(interaction.id)

    # ── 8. Emit deletion signals ──────────────────────────────────────────────
    bus = get_bus()
    signals_emitted = 0
    for contact in contacts:
        bus.publish(ChangeEvent(
            event_type="contact.erased",
            entity_type="contact",
            entity_id=contact.id,
            source="broker",
            payload={"reason": "gdpr_art17", "requestedBy": actor},
        ))
        signals_emitted += 1
    for interaction in interactions:
        bus.publish(ChangeEvent(
            event_type="interaction.erased",
            entity_type="interaction",
            entity_id=interaction.id,
            source="broker",
            payload={"reason": "gdpr_art17"},
        ))
        signals_emitted += 1

    # ── B5: Propagate deletions to source connectors (best-effort, live mode) ─
    propagation_results: list[dict] = []
    if contacts:
        try:
            propagation_results = _propagate_deletions(contacts, settings)
        except Exception as exc:
            # Propagation must not abort local erasure
            logger.error("b5_propagate: unexpected error (continuing): %s", exc)

    prop_ok = sum(1 for r in propagation_results if r.get("ok"))
    prop_fail = sum(1 for r in propagation_results if not r.get("ok") and not r.get("skipped"))

    # ── 9. Immutable audit record ─────────────────────────────────────────────
    audit_ref = f"erase:{uuid.uuid4()}"
    append_audit(
        db,
        actor=actor,
        action="pii_erase",
        decision="allow",
        entity=subject_id,
        reason=(
            f"gdpr_art17 contacts={contacts_erased} "
            f"interactions={interactions_erased} "
            f"signals={signals_emitted} "
            f"prop_ok={prop_ok} prop_fail={prop_fail} "
            f"ref={audit_ref}"
        ),
        scope_requested="broker:admin:manage",
    )
    db.commit()

    return {
        "subject_id": subject_id,
        "contacts_erased": contacts_erased,
        "interactions_erased": interactions_erased,
        "tombstoned": contacts_erased + interactions_erased,
        "signals_emitted": signals_emitted,
        "audit_ref": audit_ref,
        "propagation_results": propagation_results,
    }
