"""
Tests for /v1/interactions and /v1/contacts/{id}/interactions.
FR-5, Acceptance criterion 4 (cross-source join on email).
"""
from __future__ import annotations

import pytest


class TestListInteractions:
    def test_list_interactions_returns_items(self, client, auth_header_reader):
        resp = client.get("/v1/interactions", headers=auth_header_reader)
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert len(data["items"]) >= 3  # 3 seeded Genesys interactions

    def test_contact_email_masked_without_pii(self, client, auth_header_reader):
        resp = client.get("/v1/interactions", headers=auth_header_reader)
        for item in resp.json()["items"]:
            email = item.get("contactEmail", "")
            if email:
                assert "***" in email, f"contactEmail not masked: {email!r}"

    def test_contact_email_unmasked_with_pii(self, client, auth_header_pii):
        resp = client.get("/v1/interactions", headers=auth_header_pii)
        emails = [i.get("contactEmail", "") for i in resp.json()["items"]]
        real_emails = [e for e in emails if "@" in e and "***" not in e]
        assert len(real_emails) > 0

    def test_no_interactions_scope_rejected(self, client, admin_token):
        """Admin token without interactions scope → 403."""
        # Admin has admin:manage and audit:read but NOT genesys:interactions:read
        resp = client.get("/v1/interactions", headers={"Authorization": f"Bearer {admin_token}"})
        assert resp.status_code == 403


class TestContactInteractionsCrossSourceJoin:
    """Acceptance criterion 4: /v1/contacts/{id}/interactions cross-source join."""

    def test_returns_genesys_interactions_for_contact(
        self, client, auth_header_reader, auth_header_pii, test_session_factory
    ):
        """
        Alice Johansson (Salesforce) has 2 Genesys interactions.
        The join is done via HMAC email hash — cross-source.
        """
        # Find Alice's contact ID
        resp_contacts = client.get("/v1/contacts", headers=auth_header_pii)
        contacts = resp_contacts.json()["items"]
        alice = next((c for c in contacts if "alice" in (c.get("email") or "").lower()), None)
        assert alice is not None, f"Alice not found in contacts: {[c.get('email') for c in contacts]}"

        # Get her interactions
        resp = client.get(
            f"/v1/contacts/{alice['id']}/interactions",
            headers=auth_header_reader,
        )
        assert resp.status_code == 200
        data = resp.json()
        items = data["items"]
        # Alice has 2 interactions (conv-0001 and conv-0003)
        assert len(items) >= 2, f"Expected >= 2 interactions for Alice, got {len(items)}"
        # All from genesys
        assert all(i["source"] == "genesys" for i in items)

    def test_interaction_channels_present(self, client, auth_header_reader, auth_header_pii):
        """Interactions have channel (voice/chat) and direction."""
        resp_contacts = client.get("/v1/contacts", headers=auth_header_pii)
        contacts = resp_contacts.json()["items"]
        alice = next((c for c in contacts if "alice" in (c.get("email") or "").lower()), None)
        if alice is None:
            pytest.skip("Alice not found")

        resp = client.get(f"/v1/contacts/{alice['id']}/interactions", headers=auth_header_reader)
        for item in resp.json()["items"]:
            assert item.get("channel") in ("voice", "chat", "email", "callback"), \
                f"Unexpected channel: {item.get('channel')}"

    def test_contact_not_found_returns_404(self, client, auth_header_reader):
        resp = client.get("/v1/contacts/db:contact:nonexistent/interactions", headers=auth_header_reader)
        assert resp.status_code == 404

    def test_bob_has_one_interaction(self, client, auth_header_pii):
        """Bob Ramirez has exactly 1 Genesys interaction (conv-0002)."""
        resp_contacts = client.get("/v1/contacts", headers=auth_header_pii)
        contacts = resp_contacts.json()["items"]
        bob = next((c for c in contacts if "bob" in (c.get("email") or "").lower()), None)
        if bob is None:
            pytest.skip("Bob not found")

        resp = client.get(f"/v1/contacts/{bob['id']}/interactions", headers=auth_header_pii)
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == 1
