"""
Inline PII pipeline — runs at ingest time.

Steps per ADR-004:
  1. Schema normalize (done by connector normalizer)
  2. Detect PII (L1/L2 recognizers)
  3. Tag: type, tier, confidence, fieldPath
  4. Encrypt per-tier (Fernet for T2; placeholder for T1 HSM vault)
  5. Persist pseudonymized record + lineage

This module handles steps 2-5 for BrokerContact and BrokerInteraction.
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from data_broker.config import Settings
from data_broker.models.db import Contact, Interaction, LineageLog
from data_broker.pii.detector import build_pii_tags, detect_record
from data_broker.pii.masker import mask_email, mask_name, mask_phone, mask_recording_url
from data_broker.pii.vault import PiiVault

logger = logging.getLogger(__name__)

CONNECTOR_VERSION = "1.0.0"
NORMALIZATION_VERSION = "1.0.0"


def process_contact(
    contact: Contact,
    raw_payload: dict,
    settings: Settings,
    db: Session,
) -> None:
    """
    Run the PII pipeline over a Contact record:
    - Detect PII in the raw source payload
    - Encrypt PII fields with per-subject key
    - Compute email_hash for joins
    - Record column-level lineage
    Modifies contact in-place.
    """
    vault = PiiVault(settings, db)
    subject_id = contact.id

    # Extract plaintext PII from raw payload (source-normalized field names)
    raw_name = (
        raw_payload.get("name")
        or raw_payload.get("Name")
        or raw_payload.get("full_name")
        or ""
    )
    raw_email = (
        raw_payload.get("email")
        or raw_payload.get("Email")
        or raw_payload.get("email_address")
        or ""
    )
    raw_phone = (
        raw_payload.get("phone")
        or raw_payload.get("Phone")
        or raw_payload.get("MobilePhone")
        or raw_payload.get("phone_number")
        or ""
    )

    # Detect PII in the full raw payload
    detections = detect_record(raw_payload)
    contact.pii_tags = build_pii_tags(detections)

    # Encrypt and store PII
    if raw_name:
        contact.name_masked = mask_name(raw_name)
        contact.name_enc = vault.encrypt(subject_id, raw_name)
    if raw_email:
        contact.email_masked = mask_email(raw_email)
        contact.email_enc = vault.encrypt(subject_id, raw_email)
        contact.email_hash = vault.email_join_key(raw_email)
    if raw_phone:
        contact.phone_masked = mask_phone(raw_phone)
        contact.phone_enc = vault.encrypt(subject_id, raw_phone)

    # Record column-level lineage
    now = datetime.utcnow()
    lineage_entries = []
    if raw_name:
        lineage_entries.append(("name", "PERSON", "T2"))
    if raw_email:
        lineage_entries.append(("email", "EMAIL_ADDRESS", "T2"))
    if raw_phone:
        lineage_entries.append(("phone", "PHONE_NUMBER", "T2"))

    for field_path, pii_type, tier in lineage_entries:
        ll = LineageLog(
            entity_type="contact",
            entity_id=subject_id,
            field_path=field_path,
            pii_type=pii_type,
            sensitivity_tier=tier,
            source=contact.source,
            connector_version=CONNECTOR_VERSION,
            normalization_version=NORMALIZATION_VERSION,
            ingested_at=now,
        )
        db.add(ll)


def process_interaction(
    interaction: Interaction,
    raw_payload: dict,
    settings: Settings,
    db: Session,
) -> None:
    """
    Run the PII pipeline over an Interaction record.
    Modifies interaction in-place.
    """
    vault = PiiVault(settings, db)
    subject_id = interaction.id  # interaction has its own vault scope

    raw_email = (
        raw_payload.get("contactEmail")
        or raw_payload.get("contact_email")
        or raw_payload.get("email")
        or ""
    )
    raw_recording_url = (
        raw_payload.get("recordingUrl")
        or raw_payload.get("recording_url")
        or raw_payload.get("recordingUri")
        or ""
    )

    # Detect PII + persist tags onto the interaction record (A5 fix)
    detections = detect_record(raw_payload)
    interaction.pii_tags = build_pii_tags(detections)

    if raw_email:
        interaction.contact_email_masked = mask_email(raw_email)
        interaction.contact_email_enc = vault.encrypt(subject_id, raw_email)
        interaction.contact_email_hash = vault.email_join_key(raw_email)

    if raw_recording_url:
        interaction.recording_url_masked = mask_recording_url(raw_recording_url)
        interaction.recording_url_enc = vault.encrypt(subject_id, raw_recording_url)

    # Lineage
    now = datetime.utcnow()
    if raw_email:
        db.add(LineageLog(
            entity_type="interaction",
            entity_id=interaction.id,
            field_path="contactEmail",
            pii_type="EMAIL_ADDRESS",
            sensitivity_tier="T2",
            source=interaction.source,
            connector_version=CONNECTOR_VERSION,
            normalization_version=NORMALIZATION_VERSION,
            ingested_at=now,
        ))
    if raw_recording_url:
        db.add(LineageLog(
            entity_type="interaction",
            entity_id=interaction.id,
            field_path="recordingUrl",
            pii_type="RECORDING_URL",
            sensitivity_tier="T2",
            source=interaction.source,
            connector_version=CONNECTOR_VERSION,
            normalization_version=NORMALIZATION_VERSION,
            ingested_at=now,
        ))
