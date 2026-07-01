"""
Tests for the server-rendered management UI.

Covers:
  - /admin/* redirects to login when unauthenticated
  - Admin login succeeds with seeded admin credentials
  - /portal/register creates a consumer
  - /admin/data masking preview differs by scope (reader vs pii consumer)
"""
from __future__ import annotations

import pytest


class TestAdminRedirects:
    """All /admin/* routes (except /login) redirect to /admin/login without a session."""

    def test_admin_root_redirects_without_session(self, client):
        resp = client.get("/admin", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].endswith("/admin/login")

    def test_admin_consumers_redirects_without_session(self, client):
        resp = client.get("/admin/consumers", follow_redirects=False)
        assert resp.status_code == 303
        assert "/admin/login" in resp.headers["location"]

    def test_admin_data_redirects_without_session(self, client):
        resp = client.get("/admin/data", follow_redirects=False)
        assert resp.status_code == 303
        assert "/admin/login" in resp.headers["location"]

    def test_admin_governance_redirects_without_session(self, client):
        resp = client.get("/admin/governance", follow_redirects=False)
        assert resp.status_code == 303
        assert "/admin/login" in resp.headers["location"]

    def test_admin_login_page_is_public(self, client):
        resp = client.get("/admin/login")
        assert resp.status_code == 200
        assert b"Admin Console" in resp.content or b"Enterprise Data Broker" in resp.content

    def test_admin_data_contacts_redirects_without_session(self, client):
        resp = client.get("/admin/data/contacts", follow_redirects=False)
        assert resp.status_code == 303
        assert "/admin/login" in resp.headers["location"]


class TestAdminLogin:
    """Login flow with the seeded admin-client."""

    def test_login_success_redirects_to_dashboard(self, client):
        resp = client.post(
            "/admin/login",
            data={"client_id": "admin-client", "client_secret": "admin-secret-1"},
            follow_redirects=False,
        )
        # Successful login redirects to /admin
        assert resp.status_code == 303
        assert resp.headers["location"].endswith("/admin")
        # Session cookie must be set
        assert "admin_session" in resp.cookies

    def test_login_wrong_secret_returns_401(self, client):
        resp = client.post(
            "/admin/login",
            data={"client_id": "admin-client", "client_secret": "wrong-secret"},
            follow_redirects=False,
        )
        assert resp.status_code == 401
        assert b"Invalid credentials" in resp.content

    def test_login_non_admin_client_rejected(self, client):
        """reader-client lacks broker:admin:manage; must be rejected."""
        resp = client.post(
            "/admin/login",
            data={"client_id": "reader-client", "client_secret": "reader-secret-1"},
            follow_redirects=False,
        )
        assert resp.status_code == 401
        assert b"admin" in resp.content.lower()

    def test_login_unknown_client_rejected(self, client):
        resp = client.post(
            "/admin/login",
            data={"client_id": "no-such-client", "client_secret": "secret"},
            follow_redirects=False,
        )
        assert resp.status_code == 401

    def _login_and_get_cookie(self, client) -> dict:
        resp = client.post(
            "/admin/login",
            data={"client_id": "admin-client", "client_secret": "admin-secret-1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        return {"admin_session": resp.cookies["admin_session"]}

    def test_dashboard_accessible_after_login(self, client):
        cookies = self._login_and_get_cookie(client)
        resp = client.get("/admin", cookies=cookies)
        assert resp.status_code == 200
        assert b"Dashboard" in resp.content

    def test_logout_clears_session(self, client):
        cookies = self._login_and_get_cookie(client)
        resp = client.get("/admin/logout", cookies=cookies, follow_redirects=False)
        assert resp.status_code == 303
        # After logout, /admin must redirect to login again
        resp2 = client.get("/admin", follow_redirects=False)
        assert resp2.status_code == 303


class TestPortalRegister:
    """/portal/register creates a consumer."""

    def test_portal_home_is_public(self, client):
        resp = client.get("/portal")
        assert resp.status_code == 200
        assert b"Data Broker" in resp.content

    def test_register_creates_consumer(self, client, test_session_factory):
        resp = client.post(
            "/portal/register",
            data={
                "new_client_id": "test-portal-reg-client",
                "lawful_basis": "Testing",
                "scope_level": "read",
            },
        )
        assert resp.status_code == 200
        # Response shows credentials
        assert b"test-portal-reg-client" in resp.content
        # Secret is displayed (some base64-url chars in a div)
        assert b"secret-box" in resp.content

        # Verify consumer exists in DB
        from data_broker.auth.registry import get_consumer
        with test_session_factory() as db:
            c = db.query(__import__("data_broker.models.db", fromlist=["ConsumerRegistration"]).ConsumerRegistration).filter_by(
                client_id="test-portal-reg-client"
            ).first()
        assert c is not None
        assert "salesforce:contacts:read" in c.granted_scopes

    def test_register_duplicate_id_rejected(self, client):
        # First registration
        client.post(
            "/portal/register",
            data={"new_client_id": "dup-test-client-ui", "scope_level": "read"},
        )
        # Second with same ID
        resp = client.post(
            "/portal/register",
            data={"new_client_id": "dup-test-client-ui", "scope_level": "read"},
        )
        assert resp.status_code == 409
        assert b"already exists" in resp.content

    def test_register_short_id_rejected(self, client):
        resp = client.post(
            "/portal/register",
            data={"new_client_id": "ab", "scope_level": "read"},
        )
        assert resp.status_code == 400


class TestDataMaskingPreview:
    """Masking preview differs depending on consumer scope."""

    def _admin_cookies(self, client) -> dict:
        resp = client.post(
            "/admin/login",
            data={"client_id": "admin-client", "client_secret": "admin-secret-1"},
            follow_redirects=False,
        )
        return {"admin_session": resp.cookies["admin_session"]}

    def test_masked_consumer_sees_masked_values(self, client):
        cookies = self._admin_cookies(client)
        resp = client.get(
            "/admin/data/contacts",
            params={"consumer_id": "reader-client"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        body = resp.text
        # Should mention "masked"
        assert "masked" in body.lower()
        # Pattern-masked email contains ***
        assert "***" in body

    def test_pii_consumer_sees_different_output_than_masked(self, client):
        """pii-client has :pii scope; its preview must differ from reader-client."""
        cookies = self._admin_cookies(client)

        masked_resp = client.get(
            "/admin/data/contacts",
            params={"consumer_id": "reader-client"},
            cookies=cookies,
        )
        pii_resp = client.get(
            "/admin/data/contacts",
            params={"consumer_id": "pii-client"},
            cookies=cookies,
        )
        assert masked_resp.status_code == 200
        assert pii_resp.status_code == 200
        # The two responses must differ (PII visible vs masked)
        assert masked_resp.text != pii_resp.text

    # Session-guard test lives in TestAdminRedirects to avoid cookie
    # persistence from earlier authenticated calls in this class.
