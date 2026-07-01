"""
Tests for governance endpoints.
FR-8 (erasure), FR-9 (RoPA), FR-10 (audit).
Acceptance criteria 6, 7.
"""
from __future__ import annotations

import pytest


class TestPiiErase:
    """Acceptance criterion 6: erasure removes subject, audit shows record."""

    def test_erase_subject_tombstones_contact(
        self, client, auth_header_admin, auth_header_pii, auth_header_reader, test_session_factory
    ):
        # Find Carol's contact (to erase her without affecting other tests)
        resp = client.get("/v1/contacts", headers=auth_header_pii)
        contacts = resp.json()["items"]
        carol = next(
            (c for c in contacts if "carol" in (c.get("email") or "").lower()),
            None,
        )
        if carol is None:
            pytest.skip("Carol not found")

        contact_id = carol["id"]

        # Erase Carol
        resp_erase = client.post(
            f"/pii/erase/{contact_id}",
            headers=auth_header_admin,
        )
        assert resp_erase.status_code == 200, resp_erase.json()
        erase_data = resp_erase.json()
        assert erase_data["subjectId"] == contact_id
        assert erase_data["tombstoned"] >= 1
        assert "auditRef" in erase_data

        # Subsequent read should return 404
        resp_get = client.get(f"/v1/contacts/{contact_id}", headers=auth_header_reader)
        assert resp_get.status_code == 404, f"Tombstoned contact still readable: {resp_get.json()}"

    def test_erase_requires_admin_scope(self, client, auth_header_reader, first_contact_id):
        """Reader cannot erase subjects."""
        resp = client.post(f"/pii/erase/{first_contact_id}", headers=auth_header_reader)
        assert resp.status_code == 403

    def test_erase_audit_record_exists(self, client, auth_header_admin):
        """Erasure operation creates an audit record."""
        resp_audit = client.get("/governance/audit", headers=auth_header_admin)
        assert resp_audit.status_code == 200
        entries = resp_audit.json()
        erase_entries = [e for e in entries if e["action"] == "pii_erase"]
        assert len(erase_entries) >= 1, "No erasure audit entries found"


class TestRopa:
    """Acceptance criterion 7 (first half): RoPA returns processing records."""

    def test_ropa_returns_entries(self, client, auth_header_admin):
        resp = client.get("/governance/ropa", headers=auth_header_admin)
        assert resp.status_code == 200
        entries = resp.json()
        assert len(entries) > 0

    def test_ropa_has_required_fields(self, client, auth_header_admin):
        resp = client.get("/governance/ropa", headers=auth_header_admin)
        for entry in resp.json():
            assert "entity" in entry
            assert "fieldPath" in entry or "field_path" in entry
            assert "piiType" in entry or "pii_type" in entry
            assert "sensitivityTier" in entry or "sensitivity_tier" in entry
            assert "lawfulBasis" in entry or "lawful_basis" in entry

    def test_ropa_covers_broker_contact_email(self, client, auth_header_admin):
        resp = client.get("/governance/ropa", headers=auth_header_admin)
        entries = resp.json()
        found = any(
            e.get("entity") == "BrokerContact" and
            "email" in (e.get("fieldPath") or e.get("field_path", ""))
            for e in entries
        )
        assert found, "RoPA missing BrokerContact.email entry"

    def test_ropa_requires_auth(self, client):
        resp = client.get("/governance/ropa")
        assert resp.status_code == 401


class TestAuditLog:
    """Acceptance criterion 7 (second half): audit log admin-only, WORM."""

    def test_audit_requires_admin_scope(self, client, auth_header_reader):
        resp = client.get("/governance/audit", headers=auth_header_reader)
        assert resp.status_code == 403

    def test_audit_returns_entries_for_admin(self, client, auth_header_admin):
        resp = client.get("/governance/audit", headers=auth_header_admin)
        assert resp.status_code == 200
        entries = resp.json()
        assert len(entries) > 0

    def test_audit_shows_deny_decisions(self, client, auth_header_admin, auth_header_reader):
        """Deny decisions appear in the audit log (STRIDE: non-repudiation)."""
        # Generate a deny (reader trying to access audit)
        client.get("/governance/audit", headers=auth_header_reader)

        resp = client.get("/governance/audit", headers=auth_header_admin)
        entries = resp.json()
        deny_entries = [e for e in entries if e["decision"] == "deny"]
        assert len(deny_entries) >= 1, "No deny decisions in audit log"

    def test_audit_entries_have_required_fields(self, client, auth_header_admin):
        resp = client.get("/governance/audit", headers=auth_header_admin)
        for entry in resp.json()[:5]:
            assert "ts" in entry
            assert "actor" in entry
            assert "action" in entry
            assert "decision" in entry
            assert entry["decision"] in ("allow", "deny")
