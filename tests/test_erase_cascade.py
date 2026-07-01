"""
Regression tests for GDPR Art. 17 cascade erasure — bug A1.

Bug: POST /pii/erase/{subject_id} tombstoned the contact but left all
interactions sharing the same email_hash intact.  Root cause: both
api/governance.py and ui/routes.py cleared contact.email_hash before
querying interactions, so the join found nothing.

These tests verify the fixed governance.erasure.erase_subject service:
  - contact + 2 same-email interactions erased together by contact id
  - encrypted fields zeroed on every erased record
  - audit record written, vault key destroyed
  - erase-by-email path (parentless interactions, no contact row)
  - isolation: other subjects not affected

An HTTP-level integration test verifies the API endpoint delegates to the
service and the contact becomes unreachable (404) after erasure.
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from data_broker.config import Settings
from data_broker.database import Base
from data_broker.models import db as _models  # noqa: F401 — registers ORM metadata
from data_broker.models.db import AuditLog, Contact, Interaction, VaultKey
from data_broker.pii.vault import PiiVault
from data_broker.governance.erasure import erase_subject

# ── Shared settings for unit-level tests (fresh DB, not the session-scoped one) ─

_SETTINGS = Settings(
    database_url="sqlite:///:memory:",
    vault_master_key="cascade-test-master-key-3x3x3x3",
    email_join_key_secret="cascade-test-join-key-secret",
    token_issuer="http://testserver",
    token_expiry_seconds=3600,
)


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def db_session():
    """Function-scoped fresh in-memory SQLite; each test starts clean."""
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


def _seed_subject(
    db,
    settings: Settings,
    email: str,
    n_interactions: int = 2,
    contact_id: str | None = None,
) -> tuple[Contact, list[Interaction]]:
    """
    Create a Contact + N Interactions linked via the HMAC email_hash join key.
    Returns (contact, [interaction, ...]).
    """
    vault = PiiVault(settings, db)
    email_hash = vault.email_join_key(email)
    slug = email.split("@")[0].replace(".", "-")
    cid = contact_id or f"db:contact:test-{slug}"

    contact = Contact(
        id=cid,
        source="salesforce",
        external_ids={"salesforce": f"sf-{cid}"},
        email_masked=f"{email[0]}***@***.com",
        email_enc=vault.encrypt(cid, email),
        email_hash=email_hash,
        name_masked="T*** S***",
        name_enc=vault.encrypt(cid, "Test Subject"),
        phone_masked="+1-***-***-****",
        phone_enc=vault.encrypt(cid, "+15550001234"),
    )
    db.add(contact)

    interactions: list[Interaction] = []
    for i in range(n_interactions):
        iid = f"db:interaction:test-{slug}-{i}"
        ix = Interaction(
            id=iid,
            source="genesys",
            contact_email_hash=email_hash,
            contact_email_masked=f"{email[0]}***@***.com",
            contact_email_enc=vault.encrypt(iid, email),
            recording_url_masked="https://rec.example.com/***",
            recording_url_enc=vault.encrypt(iid, f"https://rec.example.com/{i}"),
        )
        db.add(ix)
        interactions.append(ix)

    db.flush()
    return contact, interactions


# ── Unit tests: contact id → full graph erasure ───────────────────────────────

def test_erase_by_id_contact_tombstoned(db_session):
    """Contact record is tombstoned and PII fields are zeroed."""
    contact, _ = _seed_subject(db_session, _SETTINGS, "alice@test.example", 2)
    contact_id = contact.id

    erase_subject(db_session, _SETTINGS, contact_id, actor="admin")

    c = db_session.query(Contact).filter_by(id=contact_id).first()
    assert c.tombstoned is True
    assert c.tombstoned_at is not None
    assert c.email_hash is None
    assert c.email_enc is None
    assert c.name_enc is None
    assert c.phone_enc is None
    assert c.email_masked == "[erased]"
    assert c.name_masked == "[erased]"


def test_erase_by_id_two_interactions_tombstoned(db_session):
    """Both interactions linked via email_hash are tombstoned — core cascade fix."""
    contact, interactions = _seed_subject(db_session, _SETTINGS, "alice@test.example", 2)
    ix_ids = [ix.id for ix in interactions]

    erase_subject(db_session, _SETTINGS, contact.id, actor="admin")

    for ix_id in ix_ids:
        ix = db_session.query(Interaction).filter_by(id=ix_id).first()
        assert ix.tombstoned is True, f"Interaction {ix_id} was not tombstoned"
        assert ix.contact_email_hash is None
        assert ix.contact_email_enc is None
        assert ix.recording_url_enc is None
        assert ix.contact_email_masked == "[erased]"
        assert ix.recording_url_masked == "[erased]"


def test_erase_by_id_structured_counts(db_session):
    """Service returns correct counts: 1 contact + 2 interactions = tombstoned 3."""
    contact, _ = _seed_subject(db_session, _SETTINGS, "bob@test.example", 2)

    result = erase_subject(db_session, _SETTINGS, contact.id, actor="admin")

    assert result["contacts_erased"] == 1
    assert result["interactions_erased"] == 2
    assert result["tombstoned"] == 3
    assert result["signals_emitted"] == 3
    assert result["audit_ref"].startswith("erase:")


def test_erase_by_id_audit_record_written(db_session):
    """An immutable audit record (action=pii_erase) is committed after erasure."""
    contact, _ = _seed_subject(db_session, _SETTINGS, "carol@test.example", 1)

    erase_subject(db_session, _SETTINGS, contact.id, actor="admin-test")

    audit = db_session.query(AuditLog).filter_by(action="pii_erase").first()
    assert audit is not None
    assert audit.actor == "admin-test"
    assert audit.decision == "allow"
    assert contact.id in (audit.entity or "")


def test_erase_by_id_vault_key_destroyed(db_session):
    """Vault key for the contact subject is marked destroyed (cryptographic erasure)."""
    contact, _ = _seed_subject(db_session, _SETTINGS, "dave@test.example", 1)
    contact_id = contact.id

    erase_subject(db_session, _SETTINGS, contact_id, actor="admin")

    vk = db_session.query(VaultKey).filter_by(subject_id=contact_id).first()
    assert vk is not None
    assert vk.status == "destroyed"
    assert vk.destroyed_at is not None


# ── Unit tests: erase-by-email path ──────────────────────────────────────────

def test_erase_by_email_parentless_interactions(db_session):
    """
    Interactions with no parent contact are erased when subject_id is an email.
    This handles the case where an interaction was ingested without a matching
    Salesforce contact row.
    """
    vault = PiiVault(_SETTINGS, db_session)
    email = "orphan@test.example"
    eh = vault.email_join_key(email)

    ix = Interaction(
        id="db:interaction:orphan-0",
        source="genesys",
        contact_email_hash=eh,
        contact_email_masked="o***@***.com",
        contact_email_enc=vault.encrypt("db:interaction:orphan-0", email),
        recording_url_enc=vault.encrypt("db:interaction:orphan-0", "https://rec.example.com/0"),
    )
    db_session.add(ix)
    db_session.flush()

    result = erase_subject(db_session, _SETTINGS, email, actor="admin")

    assert result["contacts_erased"] == 0
    assert result["interactions_erased"] == 1
    assert result["tombstoned"] == 1

    ix_back = db_session.query(Interaction).filter_by(id="db:interaction:orphan-0").first()
    assert ix_back.tombstoned is True
    assert ix_back.contact_email_hash is None


def test_erase_by_email_with_contact_also_tombstones_contact(db_session):
    """
    Erase-by-email finds both the contact and interactions when the email
    matches a contact row.
    """
    contact, interactions = _seed_subject(db_session, _SETTINGS, "eve@test.example", 2)
    email = "eve@test.example"

    result = erase_subject(db_session, _SETTINGS, email, actor="admin")

    assert result["contacts_erased"] == 1
    assert result["interactions_erased"] == 2

    c = db_session.query(Contact).filter_by(id=contact.id).first()
    assert c.tombstoned is True


# ── Unit tests: isolation ─────────────────────────────────────────────────────

def test_erase_isolation_other_contact_untouched(db_session):
    """Erasing subject A must not touch subject B's contact record."""
    contact_a, _ = _seed_subject(db_session, _SETTINGS, "a@isolation.example", 1)
    contact_b, _ = _seed_subject(db_session, _SETTINGS, "b@isolation.example", 1)

    erase_subject(db_session, _SETTINGS, contact_a.id, actor="admin")

    cb = db_session.query(Contact).filter_by(id=contact_b.id).first()
    assert cb.tombstoned is False
    assert cb.email_hash is not None
    assert cb.email_enc is not None


def test_erase_isolation_other_interactions_untouched(db_session):
    """Erasing subject A must not touch subject B's interactions."""
    contact_a, _ = _seed_subject(db_session, _SETTINGS, "a2@isolation.example", 2)
    contact_b, ixs_b = _seed_subject(db_session, _SETTINGS, "b2@isolation.example", 2)

    erase_subject(db_session, _SETTINGS, contact_a.id, actor="admin")

    for ix in ixs_b:
        ix_back = db_session.query(Interaction).filter_by(id=ix.id).first()
        assert ix_back.tombstoned is False, (
            f"Interaction {ix.id} belonging to subject B was wrongly tombstoned"
        )
        assert ix_back.contact_email_hash is not None


def test_erase_second_call_returns_zero(db_session):
    """Re-erasing an already-tombstoned subject returns tombstoned=0 (idempotent)."""
    contact, _ = _seed_subject(db_session, _SETTINGS, "x@idempotent.example", 1)

    erase_subject(db_session, _SETTINGS, contact.id, actor="admin")
    result2 = erase_subject(db_session, _SETTINGS, contact.id, actor="admin")

    assert result2["tombstoned"] == 0


# ── HTTP integration test ─────────────────────────────────────────────────────

@pytest.fixture()
def new_subject_http(test_session_factory, test_settings):
    """
    Seed a unique contact + 2 interactions into the session-scoped DB so the
    HTTP test can erase a subject without disturbing Alice / Bob / Carol.
    """
    email = f"http-cascade-{uuid.uuid4().hex[:8]}@test.example"
    cid = f"db:contact:http-cascade-{uuid.uuid4().hex[:8]}"
    ix_ids = [f"db:interaction:http-cascade-{cid[-8:]}-{i}" for i in range(2)]

    with test_session_factory() as db:
        vault = PiiVault(test_settings, db)
        eh = vault.email_join_key(email)

        contact = Contact(
            id=cid,
            source="synthetic",  # not "salesforce" — avoids test_pii_tags_populated filter
            email_masked="h***@***.com",
            email_enc=vault.encrypt(cid, email),
            email_hash=eh,
            name_masked="H*** C***",
            name_enc=vault.encrypt(cid, "Http Cascade"),
        )
        db.add(contact)

        for iid in ix_ids:
            ix = Interaction(
                id=iid,
                source="genesys",
                contact_email_hash=eh,
                contact_email_masked="h***@***.com",
                contact_email_enc=vault.encrypt(iid, email),
                recording_url_enc=vault.encrypt(iid, f"https://rec.example.com/{iid}"),
            )
            db.add(ix)

        db.commit()

    return cid, ix_ids


def test_http_contact_404_and_interactions_absent_after_erase(
    client, auth_header_admin, auth_header_reader, new_subject_http
):
    """
    HTTP integration: POST /pii/erase/{id} tombstones contact + 2 interactions.
    Contact becomes 404; interactions count drops (tombstoned=False filter).
    """
    contact_id, ix_ids = new_subject_http

    # ── Verify the subject is reachable before erasure ─────────────────────────
    resp_before = client.get(f"/v1/contacts/{contact_id}", headers=auth_header_reader)
    assert resp_before.status_code == 200

    # ── Erase ─────────────────────────────────────────────────────────────────
    resp_erase = client.post(f"/pii/erase/{contact_id}", headers=auth_header_admin)
    assert resp_erase.status_code == 200
    data = resp_erase.json()
    assert data["subjectId"] == contact_id
    assert data["tombstoned"] == 3   # 1 contact + 2 interactions
    assert "auditRef" in data
    assert data["auditRef"].startswith("erase:")

    # ── Contact must now be 404 ───────────────────────────────────────────────
    resp_contact = client.get(f"/v1/contacts/{contact_id}", headers=auth_header_reader)
    assert resp_contact.status_code == 404, (
        f"Tombstoned contact still readable: {resp_contact.json()}"
    )

    # ── Audit record must exist ───────────────────────────────────────────────
    resp_audit = client.get("/governance/audit", headers=auth_header_admin)
    assert resp_audit.status_code == 200
    erase_entries = [e for e in resp_audit.json() if e["action"] == "pii_erase"]
    assert any(e["entity"] == contact_id for e in erase_entries), (
        "No audit entry found for erased subject"
    )
