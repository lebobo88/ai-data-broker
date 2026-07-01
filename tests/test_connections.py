"""
Tests for source-connection configuration: SecretProvider, SourceConnection,
registry live-connector wiring, and /admin/connections UI.

Covers:
  - SecretProvider round-trip (set/get) and at-rest ciphertext
  - SourceConnection persistence + mode toggle guard
  - Registry returns live connector when mode override is set
  - /admin/connections requires admin session; renders
  - Save route stores secret via provider (asserts not plaintext in DB)
  - Test endpoint returns a status without crashing
  - Live connectors degrade gracefully when SDK / creds absent
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


# ── Function-scoped authed client ──────────────────────────────────────────────
# We must NOT use the session-scoped `client` fixture for tests that set cookies
# because Starlette TestClient may persist cookies to the shared instance,
# contaminating the TestAdminRedirects tests which expect an unauthenticated client.

@pytest.fixture
def authed_client(seeded_app):
    """Function-scoped TestClient with admin session pre-set. Isolated per test."""
    with TestClient(seeded_app) as c:
        resp = c.post(
            "/admin/login",
            data={"client_id": "admin-client", "client_secret": "admin-secret-1"},
            follow_redirects=False,
        )
        assert resp.status_code == 303, f"Admin login failed: {resp.text}"
        c.cookies.set("admin_session", resp.cookies["admin_session"])
        yield c
        c.cookies.clear()


# ══════════════════════════════════════════════════════════════════════════════
# SecretProvider — round-trip + at-rest ciphertext check
# ══════════════════════════════════════════════════════════════════════════════

class TestLocalVaultProvider:
    """LocalVaultProvider stores ciphertext at rest; round-trip returns plaintext."""

    def test_set_get_round_trip(self, test_settings, test_session_factory):
        """get_secret returns the plaintext that was set_secret'd."""
        from data_broker.secrets.provider import LocalVaultProvider

        with test_session_factory() as db:
            provider = LocalVaultProvider(test_settings, db)
            provider.set_secret("test-source:test-key", "super-secret-value")
            db.commit()

            retrieved = provider.get_secret("test-source:test-key")
            assert retrieved == "super-secret-value"

    def test_at_rest_is_ciphertext_not_plaintext(self, test_settings, test_session_factory):
        """The ciphertext column in source_secret NEVER contains the plaintext."""
        from data_broker.models.db import SourceSecret
        from data_broker.secrets.provider import LocalVaultProvider

        plaintext = "plaintext-sentinel-value-xyz"
        with test_session_factory() as db:
            provider = LocalVaultProvider(test_settings, db)
            provider.set_secret("test-source:sentinel", plaintext)
            db.commit()

            row = db.query(SourceSecret).filter_by(key="test-source:sentinel").first()
            assert row is not None
            # ciphertext must not contain the plaintext bytes
            assert plaintext.encode() not in row.ciphertext
            # ciphertext starts with Fernet token prefix (b"gAAAAA")
            assert row.ciphertext[:6] == b"gAAAAA"

    def test_missing_key_returns_none(self, test_settings, test_session_factory):
        from data_broker.secrets.provider import LocalVaultProvider

        with test_session_factory() as db:
            provider = LocalVaultProvider(test_settings, db)
            assert provider.get_secret("nonexistent:key") is None

    def test_overwrite_updates_ciphertext(self, test_settings, test_session_factory):
        """Calling set_secret twice with the same key overwrites the stored value."""
        from data_broker.models.db import SourceSecret
        from data_broker.secrets.provider import LocalVaultProvider

        with test_session_factory() as db:
            provider = LocalVaultProvider(test_settings, db)
            provider.set_secret("test-source:overwrite", "first")
            db.commit()
            first_ct = db.query(SourceSecret).filter_by(key="test-source:overwrite").first().ciphertext

            provider.set_secret("test-source:overwrite", "second")
            db.commit()
            second_ct = db.query(SourceSecret).filter_by(key="test-source:overwrite").first().ciphertext

            assert first_ct != second_ct
            assert provider.get_secret("test-source:overwrite") == "second"

    def test_delete_removes_secret(self, test_settings, test_session_factory):
        from data_broker.secrets.provider import LocalVaultProvider

        with test_session_factory() as db:
            provider = LocalVaultProvider(test_settings, db)
            provider.set_secret("test-source:del", "to-be-deleted")
            db.commit()
            provider.delete_secret("test-source:del")
            db.commit()
            assert provider.get_secret("test-source:del") is None

    def test_list_keys_includes_stored_key(self, test_settings, test_session_factory):
        from data_broker.secrets.provider import LocalVaultProvider

        with test_session_factory() as db:
            provider = LocalVaultProvider(test_settings, db)
            provider.set_secret("test-source:listme", "value")
            db.commit()
            keys = provider.list_keys()
            assert "test-source:listme" in keys


# ══════════════════════════════════════════════════════════════════════════════
# SourceConnection — persistence + mode toggle guard
# ══════════════════════════════════════════════════════════════════════════════

class TestSourceConnectionPersistence:
    """SourceConnection model persists non-secret config and enforces mode guard."""

    def test_create_and_retrieve(self, test_session_factory):
        from data_broker.models.db import SourceConnection

        with test_session_factory() as db:
            row = SourceConnection(
                source="salesforce-test",
                mode="mock",
                config_json={"instance_url": "https://test.my.salesforce.com", "client_id": "abc"},
            )
            db.add(row)
            db.commit()

            fetched = db.query(SourceConnection).filter_by(source="salesforce-test").first()
            assert fetched is not None
            assert fetched.config_json["instance_url"] == "https://test.my.salesforce.com"
            assert fetched.mode == "mock"
            assert fetched.last_test_status is None

    def test_mode_update_persists(self, test_session_factory):
        from data_broker.models.db import SourceConnection

        with test_session_factory() as db:
            row = SourceConnection(source="genesys-test", mode="mock", config_json={})
            db.add(row)
            db.commit()

            row.mode = "live"
            db.commit()

            fetched = db.query(SourceConnection).filter_by(source="genesys-test").first()
            assert fetched.mode == "live"


# ══════════════════════════════════════════════════════════════════════════════
# Registry — live connector wiring
# ══════════════════════════════════════════════════════════════════════════════

class TestRegistryLiveWiring:
    """Registry returns a live connector when mode override is set."""

    def test_mock_mode_returns_mock_connector(self, test_settings):
        from data_broker.connectors.registry import get_connector, reset_all
        from data_broker.connectors.salesforce.connector import SalesforceMockConnector

        reset_all()
        connector = get_connector("salesforce", test_settings)
        assert isinstance(connector, SalesforceMockConnector)
        reset_all()

    def test_live_mode_override_returns_live_connector(self, test_settings, monkeypatch):
        """set_source_mode('salesforce','live') causes get_connector to return a live instance.

        When resilience_enabled=True (default) the connector is wrapped in a
        ResilientConnector; the inner connector is still a SalesforceLiveConnector.
        """
        from data_broker.connectors.registry import get_connector, reset_all, set_source_mode
        from data_broker.connectors.resilience import ResilientConnector
        from data_broker.connectors.salesforce.live import SalesforceLiveConnector

        reset_all()
        # Monkeypatch _load_config to avoid DB access in live connector __init__
        monkeypatch.setattr(SalesforceLiveConnector, "_load_config", lambda self: {})
        set_source_mode("salesforce", "live")
        connector = get_connector("salesforce", test_settings)
        # Accept either a direct live connector (resilience_enabled=False) or a
        # ResilientConnector wrapping it (resilience_enabled=True, the default).
        if isinstance(connector, ResilientConnector):
            assert isinstance(connector._inner, SalesforceLiveConnector), (
                f"Expected ResilientConnector._inner to be SalesforceLiveConnector, "
                f"got {type(connector._inner)}"
            )
        else:
            assert isinstance(connector, SalesforceLiveConnector)
        reset_all()

    def test_reset_all_clears_overrides(self, test_settings, monkeypatch):
        """reset_all() removes mode overrides so subsequent calls use settings."""
        from data_broker.connectors.registry import get_connector, reset_all, set_source_mode
        from data_broker.connectors.salesforce.connector import SalesforceMockConnector
        from data_broker.connectors.salesforce.live import SalesforceLiveConnector

        monkeypatch.setattr(SalesforceLiveConnector, "_load_config", lambda self: {})
        set_source_mode("salesforce", "live")
        reset_all()
        connector = get_connector("salesforce", test_settings)
        assert isinstance(connector, SalesforceMockConnector)
        reset_all()


# ══════════════════════════════════════════════════════════════════════════════
# /admin/connections UI
# ══════════════════════════════════════════════════════════════════════════════

class TestAdminConnectionsUI:
    """Admin UI for source connections."""

    def test_connections_redirects_without_session(self, client):
        """Uses the shared session-scoped client — no auth cookies set here."""
        resp = client.get("/admin/connections", follow_redirects=False)
        assert resp.status_code == 303
        assert "/admin/login" in resp.headers["location"]

    def test_connections_renders_with_session(self, authed_client):
        resp = authed_client.get("/admin/connections")
        assert resp.status_code == 200
        # All 4 sources must appear on the page
        for source_label in ["Salesforce", "Genesys", "Jira", "Microsoft 365"]:
            assert source_label.encode() in resp.content

    def test_save_stores_secret_as_ciphertext(self, authed_client, test_session_factory):
        """POST /admin/connections/genesys/save stores the secret encrypted, not plaintext."""
        resp = authed_client.post(
            "/admin/connections/genesys/save",
            data={
                "region": "usw2",
                "client_id": "test-genesys-client-id",
                "client_secret": "plaintext-should-not-appear",
            },
        )
        assert resp.status_code == 200
        assert b"saved" in resp.content.lower()

        # Verify the plaintext is NOT in the source_secret table
        from data_broker.models.db import SourceSecret

        with test_session_factory() as db:
            row = db.query(SourceSecret).filter_by(key="genesys:client_secret").first()
            assert row is not None
            assert b"plaintext-should-not-appear" not in row.ciphertext

    def test_save_non_secret_config_persists(self, authed_client, test_session_factory):
        """POST /admin/connections/jira/save writes config_json to SourceConnection."""
        authed_client.post(
            "/admin/connections/jira/save",
            data={
                "base_url": "https://mytest.atlassian.net",
                "email": "svc@mytest.com",
            },
        )
        from data_broker.models.db import SourceConnection

        with test_session_factory() as db:
            row = db.query(SourceConnection).filter_by(source="jira").first()
            assert row is not None
            assert row.config_json.get("base_url") == "https://mytest.atlassian.net"
            assert row.config_json.get("email") == "svc@mytest.com"

    def test_test_endpoint_returns_status(self, authed_client):
        """POST /admin/connections/{source}/test returns an HTML status without crashing."""
        # No credentials configured — should return a FAIL status gracefully
        resp = authed_client.post("/admin/connections/salesforce/test")
        assert resp.status_code == 200
        # Either OK or FAIL — must not 500
        assert b"FAIL" in resp.content or b"OK" in resp.content

    def test_mode_toggle_guard_requires_passing_test(self, authed_client):
        """Cannot switch to live when last_test_status is not 'ok'."""
        resp = authed_client.post(
            "/admin/connections/m365/mode",
            data={"mode": "live"},
        )
        # Should be rejected (422 or 200 with error message)
        body = resp.content
        assert b"Cannot switch" in body or resp.status_code == 422

    def test_mode_toggle_to_mock_always_allowed(self, authed_client):
        """Switching back to mock is always permitted (no test guard)."""
        resp = authed_client.post(
            "/admin/connections/genesys/mode",
            data={"mode": "mock"},
        )
        assert resp.status_code == 200
        assert b"mock" in resp.content.lower()

    def test_unknown_source_returns_400(self, authed_client):
        resp = authed_client.post("/admin/connections/notasource/save", data={})
        assert resp.status_code == 400


# ══════════════════════════════════════════════════════════════════════════════
# Live connectors — graceful degradation when SDK / creds absent
# ══════════════════════════════════════════════════════════════════════════════

class TestLiveConnectorDegradation:
    """Live connectors return ok=False with clear detail when creds missing."""

    def _run(self, coro):
        import asyncio
        return asyncio.run(coro)

    def test_salesforce_no_creds_returns_fail(self, test_settings, monkeypatch):
        from data_broker.connectors.salesforce.live import SalesforceLiveConnector

        monkeypatch.setattr(SalesforceLiveConnector, "_load_config", lambda self: {})
        connector = SalesforceLiveConnector(test_settings)
        ok, detail = self._run(connector.test_connection())
        assert ok is False
        assert any(kw in detail.lower() for kw in ("missing", "credential", "config"))

    def test_genesys_no_creds_returns_fail(self, test_settings, monkeypatch):
        from data_broker.connectors.genesys.live import GenesysLiveConnector

        monkeypatch.setattr(GenesysLiveConnector, "_load_config", lambda self: {})
        connector = GenesysLiveConnector(test_settings)
        ok, detail = self._run(connector.test_connection())
        assert ok is False
        assert any(kw in detail.lower() for kw in ("missing", "credential", "config"))

    def test_jira_no_creds_returns_fail(self, test_settings, monkeypatch):
        from data_broker.connectors.jira.live import JiraLiveConnector

        monkeypatch.setattr(JiraLiveConnector, "_load_config", lambda self: {})
        connector = JiraLiveConnector(test_settings)
        ok, detail = self._run(connector.test_connection())
        assert ok is False
        assert any(kw in detail.lower() for kw in ("missing", "credential", "config"))

    def test_m365_no_creds_returns_fail(self, test_settings, monkeypatch):
        from data_broker.connectors.m365.live import M365LiveConnector

        monkeypatch.setattr(M365LiveConnector, "_load_config", lambda self: {})
        connector = M365LiveConnector(test_settings)
        ok, detail = self._run(connector.test_connection())
        assert ok is False
        assert any(kw in detail.lower() for kw in ("missing", "credential", "config"))
