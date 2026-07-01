"""
/v1/contacts routes.

FR-4: GET contacts returns PII masked unless caller holds :pii scope + tier.
FR-6: POST write-through to Salesforce; requires :write scope.
"""
from __future__ import annotations

import base64
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from data_broker.api.deps import get_current_consumer, require_scope
from data_broker.bus.events import ChangeEvent, get_bus
from data_broker.config import Settings, get_settings
from data_broker.connectors.salesforce.normalizer import normalize_contact
from data_broker.database import get_db
from data_broker.models.db import ConsumerRegistration, Contact
from data_broker.models.schemas import BrokerContact, ContactPage, ContactWrite, Lineage
from data_broker.pii.pipeline import process_contact
from data_broker.pii.vault import PiiVault
from data_broker.policy.engine import PolicyDecision

router = APIRouter(prefix="/v1/contacts", tags=["contacts"])


def _contact_to_schema(
    contact: Contact,
    mask_level: int,
    vault: PiiVault,
) -> BrokerContact:
    """
    Serialize a Contact ORM record to the API schema.
    PII fields are masked or decrypted based on mask_level (from policy engine).
    """
    # PII field resolution
    if mask_level == 3 and not contact.tombstoned:
        # Plaintext — decrypt from vault
        name = vault.decrypt(contact.id, contact.name_enc) if contact.name_enc else contact.name_masked
        email = vault.decrypt(contact.id, contact.email_enc) if contact.email_enc else contact.email_masked
        phone = vault.decrypt(contact.id, contact.phone_enc) if contact.phone_enc else contact.phone_masked
    else:
        # Pattern-masked (or tombstoned)
        name = contact.name_masked
        email = contact.email_masked
        phone = contact.phone_masked

    lineage_data = contact.lineage or {}
    lineage = Lineage(
        connectorVersion=lineage_data.get("connectorVersion", ""),
        normalizationVersion=lineage_data.get("normalizationVersion", ""),
        ingestedAt=lineage_data.get("ingestedAt"),
        sourceRecordId=lineage_data.get("sourceRecordId"),
    ) if lineage_data else None

    return BrokerContact(
        id=contact.id,
        source=contact.source,
        externalIds=contact.external_ids or {},
        schemaVersion=contact.schema_version,
        name=name,
        email=email,
        phone=phone,
        accountId=contact.account_id,
        extensions=contact.extensions or {},
        piiTags=contact.pii_tags or {},
        lineage=lineage,
        createdAt=contact.created_at,
        updatedAt=contact.updated_at,
    )


_DEFAULT_PAGE_LIMIT = 50
_MAX_PAGE_LIMIT = 200


def _encode_cursor(offset: int) -> str:
    """Encode an integer offset as a URL-safe base64 cursor."""
    return base64.urlsafe_b64encode(str(offset).encode()).decode()


def _decode_cursor(cursor: str) -> int:
    """Decode a cursor back to an integer offset; returns 0 on any error."""
    try:
        return int(base64.urlsafe_b64decode(cursor.encode()).decode())
    except Exception:
        return 0


@router.get("", response_model=ContactPage)
def list_contacts(
    request: Request,
    cursor: str | None = Query(default=None),
    limit: int = Query(default=_DEFAULT_PAGE_LIMIT, ge=1, le=_MAX_PAGE_LIMIT),
    source: str | None = Query(default=None),
    email: str | None = Query(default=None),
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("salesforce:contacts:read", entity="Contact")),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> ContactPage:
    """
    List canonical contacts with keyset/offset pagination (B4).
    PII masked unless caller has :pii scope (FR-4).
    Pass cursor from nextCursor to retrieve the next page.
    """
    # Check for PII scope separately (additive)
    token_scopes: list[str] = getattr(request.state, "token_scopes", [])
    from data_broker.policy.engine import has_scope
    has_pii = has_scope("salesforce:contacts:read:pii", token_scopes) and consumer.assurance_tier >= 2
    mask_level = 3 if has_pii else 1

    offset = _decode_cursor(cursor) if cursor else 0

    q = db.query(Contact).filter(Contact.tombstoned.is_(False))
    if source:
        q = q.filter(Contact.source == source)

    vault = PiiVault(settings, db)

    if email:
        # Join via HMAC hash (never scan plaintext columns)
        email_hash = vault.email_join_key(email)
        q = q.filter(Contact.email_hash == email_hash)

    q = q.order_by(Contact.created_at, Contact.id)

    # Fetch limit+1 to detect whether another page exists
    contacts = q.offset(offset).limit(limit + 1).all()
    has_more = len(contacts) > limit
    page_contacts = contacts[:limit]

    items = [_contact_to_schema(c, mask_level, vault) for c in page_contacts]
    next_cursor = _encode_cursor(offset + limit) if has_more else None
    return ContactPage(items=items, nextCursor=next_cursor)


@router.get("/{contact_id}", response_model=BrokerContact)
def get_contact(
    contact_id: str,
    request: Request,
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("salesforce:contacts:read", entity="Contact")),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> BrokerContact:
    """Get a single contact by broker ID."""
    contact = db.query(Contact).filter_by(id=contact_id, tombstoned=False).first()
    if contact is None:
        raise HTTPException(status_code=404, detail={"error": "not_found", "detail": f"Contact {contact_id!r} not found"})

    token_scopes: list[str] = getattr(request.state, "token_scopes", [])
    from data_broker.policy.engine import has_scope
    has_pii = has_scope("salesforce:contacts:read:pii", token_scopes) and consumer.assurance_tier >= 2
    mask_level = 3 if has_pii else 1

    vault = PiiVault(settings, db)
    return _contact_to_schema(contact, mask_level, vault)


@router.post("", response_model=BrokerContact, status_code=201)
def create_contact(
    body: ContactWrite,
    request: Request,
    consumer: ConsumerRegistration = Depends(get_current_consumer),
    policy: PolicyDecision = Depends(require_scope("salesforce:contacts:write", entity="Contact")),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> BrokerContact:
    """
    Write-through to Salesforce + persist canonical record. FR-6.
    Publishes contact.changed event. FR-7.
    """
    import asyncio

    from data_broker.connectors.registry import get_connector
    sf_connector = get_connector("salesforce", settings)

    # Write-through to (mock) Salesforce
    sf_payload = {
        "name": body.name,
        "email": body.email,
        "phone": body.phone,
        "accountId": body.account_id,
    }
    sf_record = asyncio.run(
        sf_connector.create_contact(sf_payload)
    )

    # Normalize and persist
    canonical = normalize_contact(sf_record)
    sf_id = sf_record.get("Id", "")
    from data_broker.ingest.pipeline import _broker_id
    broker_id = _broker_id("contact", f"salesforce:{sf_id}")

    contact = Contact(
        id=broker_id,
        source=canonical["source"],
        external_ids=canonical["external_ids"],
        schema_version=canonical["schema_version"],
        account_id=canonical.get("account_id"),
        extensions=canonical.get("extensions", {}),
        lineage=canonical.get("lineage", {}),
        created_at=canonical.get("created_at") or datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.add(contact)
    db.flush()

    # PII pipeline
    process_contact(contact, sf_record, settings, db)
    db.commit()

    # Publish change event (FR-7)
    get_bus().publish(ChangeEvent(
        event_type="contact.changed",
        entity_type="contact",
        entity_id=broker_id,
        source="salesforce",
        payload={"externalId": sf_id, "action": "create"},
    ))

    vault = PiiVault(settings, db)
    return _contact_to_schema(contact, mask_level=3, vault=vault)
