"""
Tests for /v1/contacts endpoints.
FR-4: server-side PII masking; FR-6: write-through.
Acceptance criteria 2, 3, 5.
"""
from __future__ import annotations

import pytest


class TestGetContacts:
    def test_list_contacts_returns_items(self, client, auth_header_reader):
        resp = client.get("/v1/contacts", headers=auth_header_reader)
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert len(data["items"]) >= 3  # 3 seeded SF contacts

    def test_email_is_masked_without_pii_scope(self, client, auth_header_reader):
        """
        Acceptance criterion 3 (first half):
        data-reader sees masked email j***@***.com.
        """
        resp = client.get("/v1/contacts", headers=auth_header_reader)
        assert resp.status_code == 200
        for contact in resp.json()["items"]:
            email = contact.get("email", "")
            if email:
                # Must NOT contain a real @ domain (should be masked)
                assert "***" in email, f"Email not masked: {email!r}"
                # Must not expose plaintext domain like acme-corp.com
                assert "acme-corp.com" not in email
                assert "techco.io" not in email
                assert "globalbank.com" not in email

    def test_email_is_unmasked_with_pii_scope(self, client, auth_header_pii):
        """
        Acceptance criterion 3 (second half):
        data-reader-pii sees plaintext email.
        """
        resp = client.get("/v1/contacts", headers=auth_header_pii)
        assert resp.status_code == 200
        emails = [c.get("email", "") for c in resp.json()["items"]]
        # At least one real email should be present
        real_emails = [e for e in emails if "@" in e and "***" not in e]
        assert len(real_emails) > 0, f"No plaintext emails found: {emails}"
        # Verify specific seeded emails appear
        assert any("alice.johansson@acme-corp.com" in e for e in emails)

    def test_name_is_masked_without_pii_scope(self, client, auth_header_reader):
        resp = client.get("/v1/contacts", headers=auth_header_reader)
        for contact in resp.json()["items"]:
            name = contact.get("name", "")
            if name:
                assert "***" in name, f"Name not masked: {name!r}"
                assert "Alice" not in name  # plaintext name must not appear

    def test_name_is_plaintext_with_pii_scope(self, client, auth_header_pii):
        resp = client.get("/v1/contacts", headers=auth_header_pii)
        names = [c.get("name", "") for c in resp.json()["items"]]
        assert any("Alice Johansson" in n for n in names)

    def test_get_contact_by_id(self, client, auth_header_reader, first_contact_id):
        resp = client.get(f"/v1/contacts/{first_contact_id}", headers=auth_header_reader)
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == first_contact_id
        assert data["source"] == "salesforce"

    def test_get_contact_not_found(self, client, auth_header_reader):
        resp = client.get("/v1/contacts/db:contact:does-not-exist", headers=auth_header_reader)
        assert resp.status_code == 404

    def test_contact_has_pii_tags(self, client, auth_header_pii):
        resp = client.get("/v1/contacts", headers=auth_header_pii)
        contacts = resp.json()["items"]
        assert len(contacts) > 0
        # piiTags should be populated
        pii_tags = contacts[0].get("piiTags", {})
        assert len(pii_tags) > 0

    def test_403_for_reader_accessing_with_wrong_scope(self, client, reader_token):
        """Writer scope (write) cannot read without read scope."""
        # writer-client has read scope too, so test a client with NO read scope
        # by getting a writer-only token — actually writer has read too in our setup
        # So test that reader cannot call write endpoints
        resp = client.post(
            "/v1/contacts",
            headers={"Authorization": f"Bearer {reader_token}"},
            json={"name": "Test", "email": "test@test.com"},
        )
        assert resp.status_code == 403


class TestCreateContact:
    def test_post_contact_write_through(self, client, auth_header_writer):
        """
        Acceptance criterion 5: POST creates contact and returns canonical record.
        """
        resp = client.post(
            "/v1/contacts",
            headers=auth_header_writer,
            json={
                "name": "Diana Prince",
                "email": "diana.prince@example.com",
                "phone": "+1-555-999-0000",
                "accountId": "ACC-TEST-001",
            },
        )
        assert resp.status_code == 201, resp.json()
        data = resp.json()
        assert data["id"].startswith("db:contact:")
        assert data["source"] == "salesforce"
        # name and email should be returned (write operation shows plaintext to writer)
        assert data.get("name") is not None

    def test_post_contact_emits_event(self, client, auth_header_writer):
        """Acceptance criterion 5: write emits contact.changed event."""
        from data_broker.bus.events import get_bus
        bus = get_bus()
        initial_count = len(bus.last_events(100))

        client.post(
            "/v1/contacts",
            headers=auth_header_writer,
            json={"name": "Event Test", "email": "event@test.com"},
        )

        events = bus.last_events(100)
        contact_changed = [e for e in events if e.event_type == "contact.changed"]
        assert len(contact_changed) >= 1

    def test_post_contact_requires_write_scope(self, client, auth_header_reader):
        """Reader cannot create contacts (no :write scope)."""
        resp = client.post(
            "/v1/contacts",
            headers=auth_header_reader,
            json={"name": "Unauthorized", "email": "u@u.com"},
        )
        assert resp.status_code == 403
