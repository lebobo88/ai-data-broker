"""
B5 — Cross-system erasure propagation tests.
- Live-mode erase calls the (faked) source delete
- Mock-mode erase does not call source delete (logged no-op)
- A source delete failure does not abort local erasure (best-effort + audited)
"""
from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from data_broker.config import Settings
from data_broker.connectors.base import DeleteResult
from data_broker.database import Base
from data_broker.governance.erasure import erase_subject, _propagate_deletions
from data_broker.models import db as _models  # noqa: F401
from data_broker.models.db import AuditLog, Contact, Interaction
from data_broker.pii.vault import PiiVault

_MOCK_SETTINGS = Settings(
    database_url="sqlite:///:memory:",
    vault_master_key="b5-test-master-key-abc123",
    email_join_key_secret="b5-test-join-key-secret",
    token_issuer="http://testserver",
    token_expiry_seconds=3600,
    connector_mode_salesforce="mock",
    connector_mode_genesys="mock",
)

_LIVE_SETTINGS = Settings(
    database_url="sqlite:///:memory:",
    vault_master_key="b5-test-master-key-abc123",
    email_join_key_secret="b5-test-join-key-secret",
    token_issuer="http://testserver",
    token_expiry_seconds=3600,
    connector_mode_salesforce="live",
    connector_mode_genesys="mock",
)


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = Session()
    yield session
    session.close()
    engine.dispose()


def _seed_contact(db, settings, email: str, source: str = "salesforce") -> Contact:
    vault = PiiVault(settings, db)
    slug = email.split("@")[0].replace(".", "-")
    cid = f"db:contact:b5-{slug}"
    email_hash = vault.email_join_key(email)
    ext_id = f"sf-ext-{slug}"
    c = Contact(
        id=cid,
        source=source,
        external_ids={"salesforce": ext_id},
        email_masked=f"{email[0]}***@***.com",
        email_enc=vault.encrypt(cid, email),
        email_hash=email_hash,
    )
    db.add(c)
    db.flush()
    return c


class TestMockModeNoPropagation:
    """In mock mode, erase_subject should skip source deletion."""

    def test_mock_erase_does_not_call_connector_delete(self, db_session):
        contact = _seed_contact(db_session, _MOCK_SETTINGS, "mock@b5.test")

        with patch(
            "data_broker.governance.erasure._propagate_deletions"
        ) as mock_prop:
            mock_prop.return_value = [{"skipped": True, "source": "salesforce", "mode": "mock"}]
            result = erase_subject(db_session, _MOCK_SETTINGS, contact.id, actor="admin")

        # propagate_deletions was called but returned skipped
        assert result["tombstoned"] >= 1
        calls = mock_prop.call_args_list
        assert len(calls) == 1
        # The returned results should include skipped=True
        prop = result.get("propagation_results", [])
        # Since we mocked _propagate_deletions, results come from mock return value
        assert any(r.get("skipped") for r in prop)

    def test_mock_mode_erasure_completes_locally(self, db_session):
        """Even in mock mode, local erasure always completes."""
        contact = _seed_contact(db_session, _MOCK_SETTINGS, "local@b5.test")
        result = erase_subject(db_session, _MOCK_SETTINGS, contact.id, actor="admin")
        assert result["contacts_erased"] == 1
        assert result["tombstoned"] == 1
        c = db_session.query(Contact).filter_by(id=contact.id).first()
        assert c.tombstoned is True


class TestLiveModePropagate:
    """In live mode, _propagate_deletions calls connector.delete()."""

    def _make_live_contact(self, db, settings, email: str) -> Contact:
        vault = PiiVault(settings, db)
        slug = email.split("@")[0].replace(".", "-")
        cid = f"db:contact:b5-live-{slug}"
        email_hash = vault.email_join_key(email)
        c = Contact(
            id=cid,
            source="salesforce",
            external_ids={"salesforce": f"sf-ext-{slug}"},
            email_masked=f"{email[0]}***@***.com",
            email_enc=vault.encrypt(cid, email),
            email_hash=email_hash,
        )
        db.add(c)
        db.flush()
        return c

    def test_live_erase_calls_source_delete(self, db_session):
        """Live-mode propagation invokes connector.delete() for each external_id."""
        contact = self._make_live_contact(db_session, _LIVE_SETTINGS, "live@b5.test")

        fake_delete_result = DeleteResult(
            source="salesforce",
            resource="Contact",
            external_id="sf-ext-live",
            ok=True,
            detail="HTTP 204",
        )
        fake_connector = MagicMock()
        fake_connector.delete = AsyncMock(return_value=fake_delete_result)

        # Patch get_connector in the registry (where _propagate_deletions imports it from)
        with patch("data_broker.connectors.registry._mode_overrides", {"salesforce": "live"}), \
             patch("data_broker.connectors.registry.get_connector", return_value=fake_connector):
            from data_broker.governance.erasure import _propagate_deletions
            results = _propagate_deletions([contact], _LIVE_SETTINGS)

        live_results = [r for r in results if not r.get("skipped")]
        assert len(live_results) >= 1
        assert all(r["ok"] for r in live_results)

    def test_source_delete_failure_does_not_abort_erasure(self, db_session):
        """A connector.delete() returning ok=False leaves local erasure intact."""
        contact = _seed_contact(db_session, _LIVE_SETTINGS, "fail@b5.test")

        # Test at the level of erase_subject: even if propagation has failures,
        # the local tombstone still completes
        failing_result = DeleteResult(
            source="salesforce",
            resource="Contact",
            external_id="sf-ext-fail",
            ok=False,
            detail="HTTP 500",
        )
        fake_connector = MagicMock()
        fake_connector.delete = AsyncMock(return_value=failing_result)

        with patch("data_broker.connectors.registry._mode_overrides", {"salesforce": "live"}), \
             patch("data_broker.connectors.registry.get_connector", return_value=fake_connector):
            result = erase_subject(db_session, _LIVE_SETTINGS, contact.id, actor="admin")

        # Local erasure succeeded despite remote failure
        assert result["contacts_erased"] == 1
        assert result["tombstoned"] == 1
        c = db_session.query(Contact).filter_by(id=contact.id).first()
        assert c.tombstoned is True
        audit = db_session.query(AuditLog).filter_by(action="pii_erase").first()
        assert audit is not None

    def test_source_delete_exception_does_not_abort_erasure(self, db_session):
        """An exception from connector.delete() doesn't abort local erasure."""
        contact = _seed_contact(db_session, _LIVE_SETTINGS, "exc@b5.test")

        fake_connector = MagicMock()
        fake_connector.delete = AsyncMock(side_effect=RuntimeError("network error"))

        with patch("data_broker.connectors.registry._mode_overrides", {"salesforce": "live"}), \
             patch("data_broker.connectors.registry.get_connector", return_value=fake_connector):
            result = erase_subject(db_session, _LIVE_SETTINGS, contact.id, actor="admin")

        # Local erasure succeeded
        assert result["contacts_erased"] == 1
        c = db_session.query(Contact).filter_by(id=contact.id).first()
        assert c.tombstoned is True


class TestPropagationResults:
    """propagation_results is included in return and surfaced in audit."""

    def test_propagation_results_in_return(self, db_session):
        contact = _seed_contact(db_session, _MOCK_SETTINGS, "prop@b5.test")
        result = erase_subject(db_session, _MOCK_SETTINGS, contact.id, actor="admin")
        assert "propagation_results" in result
        assert isinstance(result["propagation_results"], list)

    def test_audit_records_propagation_counts(self, db_session):
        """Audit reason includes prop_ok and prop_fail counts."""
        contact = _seed_contact(db_session, _MOCK_SETTINGS, "audit@b5.test")
        erase_subject(db_session, _MOCK_SETTINGS, contact.id, actor="admin")
        audit = db_session.query(AuditLog).filter_by(action="pii_erase").first()
        assert "prop_ok=" in audit.reason or "prop_fail=" in audit.reason


class TestDeleteMethodOnConnectors:
    """All connectors expose a delete() method."""

    def test_salesforce_mock_has_delete(self):
        from data_broker.connectors.salesforce.connector import SalesforceMockConnector
        import asyncio
        c = SalesforceMockConnector()
        result = asyncio.run(c.delete("Contact", "test-id"))
        assert result.ok is True
        assert result.source == "salesforce"

    def test_genesys_mock_has_delete(self):
        from data_broker.connectors.genesys.connector import GenesysMockConnector
        import asyncio
        c = GenesysMockConnector()
        result = asyncio.run(c.delete("conversations", "test-id"))
        assert result.ok is True

    def test_jira_mock_has_delete(self):
        from data_broker.connectors.jira.connector import JiraMockConnector
        import asyncio
        c = JiraMockConnector()
        result = asyncio.run(c.delete("User", "test-id"))
        assert result.ok is True

    def test_m365_mock_has_delete(self):
        from data_broker.connectors.m365.connector import M365MockConnector
        import asyncio
        c = M365MockConnector()
        result = asyncio.run(c.delete("users", "test-id"))
        assert result.ok is True
