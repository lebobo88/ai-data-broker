"""
/v1/interactions and /v1/contacts/{id}/interactions routes.

FR-5: GET /v1/contacts/{id}/interactions returns interactions joined on email.
Cross-source join uses email_hash (HMAC) — never scans plaintext PII columns.
"""
from __future__ import annotations

import base64

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from data_broker.api.deps import get_current_consumer, require_scope
from data_broker.config import Settings, get_settings
from data_broker.database import get_db
from data_broker.models.db import ConsumerRegistration, Contact, Interaction
from data_broker.models.schemas import BrokerInteraction, InteractionPage, Lineage
from data_broker.pii.vault import PiiVault
from data_broker.policy.engine import PolicyDecision, has_scope

router = APIRouter(tags=["interactions"])

_DEFAULT_PAGE_LIMIT = 50
_MAX_PAGE_LIMIT = 200


def _encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(str(offset).encode()).decode()


def _decode_cursor(cursor: str) -> int:
    try:
        return int(base64.urlsafe_b64decode(cursor.encode()).decode())
    except Exception:
        return 0


def _interaction_to_schema(
    interaction: Interaction,
    mask_level: int,
    vault: PiiVault,
) -> BrokerInteraction:
    if mask_level == 3 and not interaction.tombstoned:
        contact_email = (
            vault.decrypt(interaction.id, interaction.contact_email_enc)
            if interaction.contact_email_enc else interaction.contact_email_masked
        )
        recording_url = (
            vault.decrypt(interaction.id, interaction.recording_url_enc)
            if interaction.recording_url_enc else interaction.recording_url_masked
        )
    else:
        contact_email = interaction.contact_email_masked
        recording_url = interaction.recording_url_masked

    lineage_data = interaction.lineage or {}
    lineage = Lineage(
        connectorVersion=lineage_data.get("connectorVersion", ""),
        normalizationVersion=lineage_data.get("normalizationVersion", ""),
        ingestedAt=lineage_data.get("ingestedAt"),
        sourceRecordId=lineage_data.get("sourceRecordId"),
    ) if lineage_data else None

    return BrokerInteraction(
        id=interaction.id,
        source=interaction.source,
        externalIds=interaction.external_ids or {},
        contactEmail=contact_email,
        channel=interaction.channel,
        direction=interaction.direction,
        startedAt=interaction.started_at,
        recordingUrl=recording_url,
        extensions=interaction.extensions or {},
        lineage=lineage,
    )


@router.get("/v1/interactions", response_model=InteractionPage)
def list_interactions(
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("genesys:interactions:read", entity="Interaction")),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> InteractionPage:
    """List all canonical interactions with keyset/offset pagination (B4)."""
    token_scopes: list[str] = getattr(request.state, "token_scopes", [])
    has_pii = has_scope("genesys:interactions:read:pii", token_scopes) and consumer.assurance_tier >= 2
    mask_level = 3 if has_pii else 1

    offset = _decode_cursor(cursor) if cursor else 0

    q = (
        db.query(Interaction)
        .filter(Interaction.tombstoned.is_(False))
        .order_by(Interaction.started_at, Interaction.id)
    )

    rows = q.offset(offset).limit(limit + 1).all()
    has_more = len(rows) > limit
    page_rows = rows[:limit]

    vault = PiiVault(settings, db)
    items = [_interaction_to_schema(i, mask_level, vault) for i in page_rows]
    next_cursor = _encode_cursor(offset + limit) if has_more else None
    return InteractionPage(items=items, nextCursor=next_cursor)


@router.get("/v1/contacts/{contact_id}/interactions", response_model=InteractionPage)
def get_contact_interactions(
    contact_id: str,
    request: Request,
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("salesforce:contacts:read", entity="Contact")),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> InteractionPage:
    """
    Cross-source join: return Genesys interactions for a Salesforce contact.
    Join key: contacts.email_hash == interactions.contact_email_hash (ADR-002).
    FR-5, Acceptance criterion 4.
    """
    contact = db.query(Contact).filter_by(id=contact_id, tombstoned=False).first()
    if contact is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "not_found", "detail": f"Contact {contact_id!r} not found"},
        )

    token_scopes: list[str] = getattr(request.state, "token_scopes", [])
    has_pii = has_scope("genesys:interactions:read:pii", token_scopes) and consumer.assurance_tier >= 2
    mask_level = 3 if has_pii else 1

    # Join via email_hash — no plaintext in the query (STRIDE: info disclosure)
    email_hash = contact.email_hash
    if email_hash:
        interactions = (
            db.query(Interaction)
            .filter(
                Interaction.contact_email_hash == email_hash,
                Interaction.tombstoned.is_(False),
            )
            .order_by(Interaction.started_at)
            .all()
        )
    else:
        interactions = []

    vault = PiiVault(settings, db)
    items = [_interaction_to_schema(i, mask_level, vault) for i in interactions]
    return InteractionPage(items=items, nextCursor=None)
