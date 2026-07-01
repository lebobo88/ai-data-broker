"""
Ingest pipeline orchestrator.

For each source, fetches records from the connector, normalizes,
runs the PII pipeline, persists to canonical store, and publishes events.

FR-7: Ingestion MUST normalize, run PII pipeline, persist pseudonymized,
record lineage, and publish contact.changed / interaction.changed.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime

from sqlalchemy.orm import Session

from data_broker.bus.events import ChangeEvent, get_bus
from data_broker.config import Settings
from data_broker.connectors.genesys.connector import GenesysMockConnector
from data_broker.connectors.genesys.normalizer import normalize_interaction
from data_broker.connectors.salesforce.connector import SalesforceMockConnector
from data_broker.connectors.salesforce.normalizer import normalize_contact
from data_broker.models.db import Contact, Interaction
from data_broker.pii.pipeline import process_contact, process_interaction

logger = logging.getLogger(__name__)


def _broker_id(prefix: str, source_id: str) -> str:
    return f"db:{prefix}:{uuid.uuid5(uuid.NAMESPACE_DNS, f'{prefix}:{source_id}')}"


def ingest_salesforce_contacts(
    db: Session, settings: Settings, connector: SalesforceMockConnector | None = None
) -> list[str]:
    """
    Pull contacts from Salesforce, normalize, run PII pipeline, persist.
    Returns list of broker IDs ingested/updated.
    """
    if connector is None:
        from data_broker.connectors.registry import get_connector
        connector = get_connector("salesforce", settings)

    import asyncio
    page = asyncio.run(connector.list("Contact"))

    ingested: list[str] = []
    bus = get_bus()

    for sf_record in page.items:
        sf_id = sf_record.get("Id", "")
        broker_id = _broker_id("contact", f"salesforce:{sf_id}")

        canonical = normalize_contact(sf_record)

        # Upsert
        existing = db.query(Contact).filter_by(id=broker_id).first()
        if existing is None:
            contact = Contact(
                id=broker_id,
                source=canonical["source"],
                external_ids=canonical["external_ids"],
                schema_version=canonical["schema_version"],
                account_id=canonical.get("account_id"),
                extensions=canonical.get("extensions", {}),
                lineage=canonical.get("lineage", {}),
                created_at=canonical.get("created_at") or datetime.utcnow(),
                updated_at=canonical.get("updated_at") or datetime.utcnow(),
            )
            db.add(contact)
        else:
            contact = existing
            contact.updated_at = datetime.utcnow()

        # Run PII pipeline (detect, encrypt, lineage)
        process_contact(contact, sf_record, settings, db)
        db.flush()

        # Publish change event
        bus.publish(ChangeEvent(
            event_type="contact.changed",
            entity_type="contact",
            entity_id=broker_id,
            source="salesforce",
            payload={"externalId": sf_id},
        ))
        ingested.append(broker_id)

    return ingested


def ingest_genesys_interactions(
    db: Session, settings: Settings, connector: GenesysMockConnector | None = None
) -> list[str]:
    """
    Pull interactions from Genesys, normalize, run PII pipeline, persist.
    Returns list of broker IDs ingested/updated.
    """
    if connector is None:
        from data_broker.connectors.registry import get_connector
        connector = get_connector("genesys", settings)

    import asyncio
    page = asyncio.run(connector.list("conversations"))

    ingested: list[str] = []
    bus = get_bus()

    for gen_record in page.items:
        gen_id = gen_record.get("id", "")
        broker_id = _broker_id("interaction", f"genesys:{gen_id}")

        canonical = normalize_interaction(gen_record)

        existing = db.query(Interaction).filter_by(id=broker_id).first()
        if existing is None:
            interaction = Interaction(
                id=broker_id,
                source=canonical["source"],
                external_ids=canonical["external_ids"],
                channel=canonical.get("channel"),
                direction=canonical.get("direction"),
                started_at=canonical.get("started_at"),
                extensions=canonical.get("extensions", {}),
                lineage=canonical.get("lineage", {}),
            )
            db.add(interaction)
        else:
            interaction = existing

        # Run PII pipeline
        process_interaction(interaction, gen_record, settings, db)
        db.flush()

        bus.publish(ChangeEvent(
            event_type="interaction.changed",
            entity_type="interaction",
            entity_id=broker_id,
            source="genesys",
            payload={"externalId": gen_id},
        ))
        ingested.append(broker_id)

    return ingested


def run_full_ingest(db: Session, settings: Settings) -> dict:
    """Run full ingest for all wired sources. Called at startup."""
    contacts = ingest_salesforce_contacts(db, settings)
    interactions = ingest_genesys_interactions(db, settings)
    db.commit()
    logger.info(
        "Ingest complete: %d contacts, %d interactions",
        len(contacts), len(interactions),
    )
    return {"contacts": len(contacts), "interactions": len(interactions)}
