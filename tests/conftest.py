"""
Test fixtures — shared across all test modules.

Uses an in-memory SQLite database so tests are fully isolated and fast.
Consumer registrations and mock data are seeded before each test session.
"""
from __future__ import annotations

import os
import sys

# Add src to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from data_broker.config import Settings
from data_broker.database import Base, get_db, get_engine, get_session_factory, init_db


# ── Override settings for tests ────────────────────────────────────────────────

@pytest.fixture(scope="session")
def test_settings() -> Settings:
    """Use a fixed master key so vault encryption is stable across all tests."""
    return Settings(
        database_url="sqlite:///:memory:",
        vault_master_key="test-fixed-master-key-for-test-suite",
        email_join_key_secret="test-fixed-join-key-secret",
        token_issuer="http://testserver",
        token_expiry_seconds=3600,
    )


@pytest.fixture(scope="session")
def test_engine(test_settings):
    """In-memory SQLite engine for tests. Uses StaticPool so all sessions share the same DB."""
    from sqlalchemy.pool import StaticPool
    from data_broker import config as _cfg
    _cfg._settings = test_settings  # patch module-level singleton

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # Patch module-level engine
    import data_broker.database as _db_mod
    _db_mod._engine = engine
    _db_mod._SessionLocal = None

    # Create all tables
    from data_broker.models import db as _  # noqa: F401
    Base.metadata.create_all(bind=engine)
    return engine


@pytest.fixture(scope="session")
def test_session_factory(test_engine):
    return sessionmaker(bind=test_engine, autocommit=False, autoflush=False)


@pytest.fixture(scope="session")
def seeded_app(test_settings, test_engine, test_session_factory):
    """
    Build the FastAPI test app with seeded consumers and mock data.
    Uses test DB and settings.
    """
    import data_broker.database as _db_mod

    # Override get_db to use test session factory
    def override_get_db():
        db = test_session_factory()
        try:
            yield db
        finally:
            db.close()

    def override_get_settings():
        return test_settings

    from data_broker.main import app
    from data_broker.config import get_settings as real_get_settings
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[real_get_settings] = override_get_settings

    # Seed consumers and data
    with test_session_factory() as db:
        from data_broker.auth.registry import register_consumer
        from data_broker.ingest.pipeline import run_full_ingest
        from data_broker.policy.engine import get_policy_engine
        # Reset quota engine
        from data_broker.auth.rate_limiter import _windows
        _windows.clear()

        register_consumer(
            db, "reader-client",
            client_secret="reader-secret-1",
            assurance_tier=1,
            granted_scopes=[
                "salesforce:contacts:read",
                "genesys:interactions:read",
            ],
            rate_limit_per_minute=1000,
            daily_quota=100000,
        )
        register_consumer(
            db, "pii-client",
            client_secret="pii-secret-1",
            assurance_tier=2,
            granted_scopes=[
                "salesforce:contacts:read",
                "salesforce:contacts:read:pii",
                "genesys:interactions:read",
                "genesys:interactions:read:pii",
            ],
            rate_limit_per_minute=1000,
            daily_quota=100000,
        )
        register_consumer(
            db, "writer-client",
            client_secret="writer-secret-1",
            assurance_tier=1,
            granted_scopes=[
                "salesforce:contacts:write",
                "salesforce:contacts:read",
            ],
            rate_limit_per_minute=1000,
            daily_quota=100000,
        )
        register_consumer(
            db, "admin-client",
            client_secret="admin-secret-1",
            assurance_tier=2,
            granted_scopes=[
                "broker:admin:manage",
                "broker:audit:read",
                "salesforce:contacts:read",
            ],
            rate_limit_per_minute=1000,
            daily_quota=100000,
        )
        register_consumer(
            db, "limited-client",
            client_secret="limited-secret-1",
            assurance_tier=1,
            granted_scopes=["salesforce:contacts:read"],
            rate_limit_per_minute=2,  # Very low for rate-limit tests
            daily_quota=5,
        )
        db.commit()
        # Register rate limits in the in-memory limiter
        from data_broker.auth.rate_limiter import configure_limit
        configure_limit("limited-client", 2)
        configure_limit("reader-client", 1000)
        configure_limit("pii-client", 1000)
        configure_limit("writer-client", 1000)
        configure_limit("admin-client", 1000)

        run_full_ingest(db, test_settings)

    return app


@pytest.fixture(scope="session")
def client(seeded_app):
    return TestClient(seeded_app)


# ── Token helpers ──────────────────────────────────────────────────────────────

def _get_token(client, client_id: str, client_secret: str) -> str:
    resp = client.post("/oauth/token", data={
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    })
    assert resp.status_code == 200, f"Token request failed: {resp.json()}"
    return resp.json()["access_token"]


@pytest.fixture(scope="session")
def reader_token(client):
    return _get_token(client, "reader-client", "reader-secret-1")


@pytest.fixture(scope="session")
def pii_token(client):
    return _get_token(client, "pii-client", "pii-secret-1")


@pytest.fixture(scope="session")
def writer_token(client):
    return _get_token(client, "writer-client", "writer-secret-1")


@pytest.fixture(scope="session")
def admin_token(client):
    return _get_token(client, "admin-client", "admin-secret-1")


@pytest.fixture(scope="session")
def auth_header_reader(reader_token):
    return {"Authorization": f"Bearer {reader_token}"}


@pytest.fixture(scope="session")
def auth_header_pii(pii_token):
    return {"Authorization": f"Bearer {pii_token}"}


@pytest.fixture(scope="session")
def auth_header_writer(writer_token):
    return {"Authorization": f"Bearer {writer_token}"}


@pytest.fixture(scope="session")
def auth_header_admin(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


@pytest.fixture(scope="session")
def first_contact_id(client, auth_header_reader):
    """Return the broker ID of the first contact."""
    resp = client.get("/v1/contacts", headers=auth_header_reader)
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) > 0
    return items[0]["id"]
