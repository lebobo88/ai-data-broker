"""
Tests for the ingest pipeline.
FR-7: normalize → PII pipeline → store → event.
"""
from __future__ import annotations

import pytest


class TestIngestPipeline:
    def test_contacts_ingested_from_salesforce(self, seeded_app, test_session_factory):
        """Salesforce contacts are present in the canonical store."""
        from data_broker.models.db import Contact
        with test_session_factory() as db:
            contacts = db.query(Contact).filter(Contact.source == "salesforce").all()
        assert len(contacts) >= 3, f"Expected >= 3 SF contacts, got {len(contacts)}"

    def test_interactions_ingested_from_genesys(self, seeded_app, test_session_factory):
        """Genesys interactions are present in the canonical store."""
        from data_broker.models.db import Interaction
        with test_session_factory() as db:
            interactions = db.query(Interaction).filter(Interaction.source == "genesys").all()
        assert len(interactions) >= 3

    def test_contacts_have_encrypted_pii(self, seeded_app, test_session_factory):
        """PII is stored encrypted — non-tombstoned contacts have encrypted fields."""
        from data_broker.models.db import Contact
        with test_session_factory() as db:
            # Only check active (non-tombstoned) contacts
            contacts = db.query(Contact).filter(
                Contact.source == "salesforce",
                Contact.tombstoned.is_(False),
            ).all()
        assert len(contacts) >= 1, "No active SF contacts found"
        for c in contacts:
            assert c.email_enc is not None, f"Contact {c.id} has no encrypted email"
            assert c.name_enc is not None, f"Contact {c.id} has no encrypted name"
            # The email_hash is set (for joins)
            assert c.email_hash is not None

    def test_contacts_have_masked_display_values(self, seeded_app, test_session_factory):
        """Pattern-masked values are set for safe display (non-tombstoned only)."""
        from data_broker.models.db import Contact
        with test_session_factory() as db:
            contacts = db.query(Contact).filter(
                Contact.source == "salesforce",
                Contact.tombstoned.is_(False),
            ).all()
        for c in contacts:
            if c.email_masked:
                assert "***" in c.email_masked, f"email_masked not masked: {c.email_masked}"
            if c.name_masked:
                assert "***" in c.name_masked, f"name_masked not masked: {c.name_masked}"

    def test_pii_tags_populated(self, seeded_app, test_session_factory):
        """pii_tags field is populated with PII detections."""
        from data_broker.models.db import Contact
        with test_session_factory() as db:
            contacts = db.query(Contact).filter(Contact.source == "salesforce").all()
        for c in contacts:
            assert isinstance(c.pii_tags, dict)
            assert len(c.pii_tags) > 0, f"Contact {c.id} has empty pii_tags"

    def test_lineage_logged(self, seeded_app, test_session_factory):
        """Column-level lineage records created at ingest."""
        from data_broker.models.db import LineageLog
        with test_session_factory() as db:
            logs = db.query(LineageLog).all()
        assert len(logs) >= 9, f"Expected >= 9 lineage entries (3 contacts * 3 fields), got {len(logs)}"

    def test_change_events_published(self):
        """contact.changed and interaction.changed events were published."""
        from data_broker.bus.events import get_bus
        bus = get_bus()
        events = bus.last_events(100)
        contact_events = [e for e in events if e.event_type == "contact.changed"]
        interaction_events = [e for e in events if e.event_type == "interaction.changed"]
        assert len(contact_events) >= 3
        assert len(interaction_events) >= 3

    def test_email_hash_enables_cross_source_join(self, seeded_app, test_session_factory):
        """The email_hash join key links contacts to interactions."""
        from data_broker.models.db import Contact, Interaction
        with test_session_factory() as db:
            contacts = db.query(Contact).filter(Contact.source == "salesforce").all()
            interactions = db.query(Interaction).filter(Interaction.source == "genesys").all()

        contact_hashes = {c.email_hash for c in contacts if c.email_hash}
        interaction_hashes = {i.contact_email_hash for i in interactions if i.contact_email_hash}

        # There must be overlap (joins work)
        overlap = contact_hashes & interaction_hashes
        assert len(overlap) > 0, (
            f"No email hash overlap between contacts and interactions. "
            f"Contact hashes: {contact_hashes}, Interaction hashes: {interaction_hashes}"
        )

    def test_vault_key_per_contact(self, seeded_app, test_session_factory):
        """Each active contact has an active vault key in the vault_keys table."""
        from data_broker.models.db import Contact, VaultKey
        with test_session_factory() as db:
            # Only check non-tombstoned contacts (tombstoned ones have destroyed keys)
            contacts = db.query(Contact).filter(
                Contact.source == "salesforce",
                Contact.tombstoned.is_(False),
            ).all()
            vault_keys = db.query(VaultKey).filter(VaultKey.status == "active").all()

        contact_ids = {c.id for c in contacts}
        vault_subject_ids = {vk.subject_id for vk in vault_keys}

        assert len(contact_ids) >= 1, "No active contacts to check"
        for cid in contact_ids:
            assert cid in vault_subject_ids, f"No active vault key for contact {cid}"
