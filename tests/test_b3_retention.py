"""
B3 — Retention / TTL enforcement engine tests.
- Record older than TTL is purged
- Fresh record is kept
- Legal-hold record is kept regardless of TTL
- Audit/lineage retained 7yr (TTL constants correct)
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from data_broker.config import Settings
from data_broker.database import Base
from data_broker.models import db as _models  # noqa: F401
from data_broker.models.db import Contact, Interaction, LegalHold
from data_broker.governance.retention import (
    _DEFAULT_TTL_DAYS,
    run_retention_purge,
    set_contact_ttl,
    set_interaction_ttl,
)
from data_broker.pii.vault import PiiVault

_SETTINGS = Settings(
    database_url="sqlite:///:memory:",
    vault_master_key="retention-test-master-key-xxxx",
    email_join_key_secret="retention-test-join-key-secret",
    token_issuer="http://testserver",
    token_expiry_seconds=3600,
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


def _make_contact(db, settings, email: str, ttl_offset_days: float) -> Contact:
    vault = PiiVault(settings, db)
    email_hash = vault.email_join_key(email)
    slug = email.split("@")[0].replace(".", "-")
    cid = f"db:contact:ret-{slug}"
    ttl = datetime.utcnow() + timedelta(days=ttl_offset_days)
    c = Contact(
        id=cid,
        source="salesforce",
        external_ids={"salesforce": f"sf-{slug}"},
        email_masked=f"{email[0]}***@***.com",
        email_enc=vault.encrypt(cid, email),
        email_hash=email_hash,
        ttl=ttl,
    )
    db.add(c)
    db.flush()
    return c


def _make_interaction(db, settings, email: str, ttl_offset_days: float) -> Interaction:
    vault = PiiVault(settings, db)
    email_hash = vault.email_join_key(email)
    slug = email.split("@")[0].replace(".", "-")
    iid = f"db:interaction:ret-{slug}"
    ttl = datetime.utcnow() + timedelta(days=ttl_offset_days)
    ix = Interaction(
        id=iid,
        source="genesys",
        contact_email_hash=email_hash,
        contact_email_masked=f"{email[0]}***@***.com",
        contact_email_enc=vault.encrypt(iid, email),
        ttl=ttl,
    )
    db.add(ix)
    db.flush()
    return ix


class TestRetentionPurge:
    def test_expired_contact_is_purged(self, db_session):
        """A contact past its TTL is tombstoned by the purge engine."""
        contact = _make_contact(db_session, _SETTINGS, "old@ret.test", ttl_offset_days=-1)
        result = run_retention_purge(db_session, _SETTINGS)
        assert result["contacts_purged"] == 1
        c = db_session.query(Contact).filter_by(id=contact.id).first()
        assert c.tombstoned is True
        assert c.email_masked == "[purged]"

    def test_fresh_contact_is_kept(self, db_session):
        """A contact within its TTL is not purged."""
        contact = _make_contact(db_session, _SETTINGS, "fresh@ret.test", ttl_offset_days=30)
        result = run_retention_purge(db_session, _SETTINGS)
        assert result["contacts_purged"] == 0
        c = db_session.query(Contact).filter_by(id=contact.id).first()
        assert c.tombstoned is False

    def test_contact_without_ttl_is_kept(self, db_session):
        """A contact with no TTL set is never purged (safe default)."""
        vault = PiiVault(_SETTINGS, db_session)
        c = Contact(
            id="db:contact:no-ttl",
            source="salesforce",
            external_ids={},
            ttl=None,  # explicit null
        )
        db_session.add(c)
        db_session.flush()
        result = run_retention_purge(db_session, _SETTINGS)
        assert result["contacts_purged"] == 0

    def test_legal_hold_contact_is_kept(self, db_session):
        """A contact under active legal hold is never purged even when past TTL."""
        contact = _make_contact(db_session, _SETTINGS, "held@ret.test", ttl_offset_days=-1)
        hold = LegalHold(
            entity_type="contact",
            entity_id=contact.id,
            reason="DSAR",
            held_by="admin",
        )
        db_session.add(hold)
        db_session.flush()

        result = run_retention_purge(db_session, _SETTINGS)
        assert result["contacts_purged"] == 0
        assert result["held_skipped"] == 1
        c = db_session.query(Contact).filter_by(id=contact.id).first()
        assert c.tombstoned is False

    def test_released_hold_does_not_protect(self, db_session):
        """A released legal hold no longer protects the contact."""
        contact = _make_contact(db_session, _SETTINGS, "released@ret.test", ttl_offset_days=-1)
        hold = LegalHold(
            entity_type="contact",
            entity_id=contact.id,
            reason="DSAR",
            held_by="admin",
            released_at=datetime.utcnow() - timedelta(hours=1),
            released_by="admin",
        )
        db_session.add(hold)
        db_session.flush()

        result = run_retention_purge(db_session, _SETTINGS)
        assert result["contacts_purged"] == 1

    def test_expired_interaction_is_purged(self, db_session):
        """An interaction past its TTL is tombstoned."""
        ix = _make_interaction(db_session, _SETTINGS, "iold@ret.test", ttl_offset_days=-1)
        result = run_retention_purge(db_session, _SETTINGS)
        assert result["interactions_purged"] == 1
        i = db_session.query(Interaction).filter_by(id=ix.id).first()
        assert i.tombstoned is True

    def test_audit_purge_result_written(self, db_session):
        """Retention run writes an immutable audit record."""
        from data_broker.models.db import AuditLog
        _make_contact(db_session, _SETTINGS, "audit@ret.test", ttl_offset_days=-1)
        result = run_retention_purge(db_session, _SETTINGS)
        assert result["audit_ref"].startswith("retention:")
        entry = db_session.query(AuditLog).filter_by(action="retention_purge").first()
        assert entry is not None
        assert "contacts_purged=1" in entry.reason

    def test_audit_lineage_ttl_constants(self):
        """Audit and lineage retain 7 years (ADR-008)."""
        assert _DEFAULT_TTL_DAYS["audit"] == 7 * 365
        assert _DEFAULT_TTL_DAYS["lineage"] == 7 * 365

    def test_interaction_recording_shorter_ttl(self):
        """Recording interactions have shorter TTL than regular interactions."""
        assert _DEFAULT_TTL_DAYS["interaction_recording"] < _DEFAULT_TTL_DAYS["interaction"]
        assert _DEFAULT_TTL_DAYS["interaction_recording"] == 30


class TestRetentionAPI:
    def test_retention_run_requires_admin(self, client, auth_header_reader):
        resp = client.post("/governance/retention/run", headers=auth_header_reader)
        assert resp.status_code == 403

    def test_retention_run_returns_counts(self, client, auth_header_admin):
        resp = client.post("/governance/retention/run", headers=auth_header_admin)
        assert resp.status_code == 200
        data = resp.json()
        assert "contacts_purged" in data
        assert "interactions_purged" in data
        assert "held_skipped" in data
        assert "audit_ref" in data
        assert "ran_at" in data

    def test_retention_run_no_auth(self, client):
        resp = client.post("/governance/retention/run")
        assert resp.status_code == 401
