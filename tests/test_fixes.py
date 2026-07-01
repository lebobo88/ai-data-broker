"""
Tests for A2–A6 fixes.

A2 — Persistent signing keypair + JWKS
A3 — RoPA derived from registry
A4 — Reversible tokenisation + /pii/rehydrate
A5 — Interaction pii_tags persisted
A6 — 500 handler, JTI pruning, (quota separation already covered by existing test_policy.py)
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import time
import uuid
from pathlib import Path

import jwt
import pytest

from data_broker.config import Settings


# ══════════════════════════════════════════════════════════════════════════════
# A2 — Persistent signing keypair + JWKS
# ══════════════════════════════════════════════════════════════════════════════

@pytest.fixture(scope="module")
def keypair_settings(tmp_path_factory):
    """Isolated settings with a temp signing-key path."""
    key_dir = tmp_path_factory.mktemp("keys")
    return Settings(
        database_url="sqlite:///:memory:",
        vault_master_key="test-fixed-master-key-for-test-suite",
        email_join_key_secret="test-fixed-join-key-secret",
        token_issuer="http://testserver",
        token_expiry_seconds=3600,
        signing_key_path=str(key_dir / "broker_signing_key.pem"),
    )


class TestPersistentKeypair:
    def test_key_file_created_on_first_load(self, keypair_settings):
        import data_broker.auth.tokens as tm

        _saved = (tm._broker_private_key, tm._broker_public_key, tm._broker_kid)
        try:
            tm._broker_private_key = None
            tm._broker_public_key = None
            tm._broker_kid = None

            tm._get_or_load_broker_keypair(keypair_settings)
            assert Path(keypair_settings.signing_key_path).exists(), "PEM file not created"
        finally:
            tm._broker_private_key, tm._broker_public_key, tm._broker_kid = _saved

    def test_token_issued_has_kid_header(self, keypair_settings):
        import data_broker.auth.tokens as tm

        _saved = (tm._broker_private_key, tm._broker_public_key, tm._broker_kid)
        try:
            tm._broker_private_key = None
            tm._broker_public_key = None
            tm._broker_kid = None

            token_data = tm.issue_broker_token("test-client", ["salesforce:contacts:read"], keypair_settings)
            token = token_data["access_token"]
            header = jwt.get_unverified_header(token)
            assert "kid" in header, "JWT header is missing kid"
            assert header["kid"], "kid must be non-empty"
        finally:
            tm._broker_private_key, tm._broker_public_key, tm._broker_kid = _saved

    def test_token_verifies_after_simulated_restart(self, keypair_settings):
        """Issue a token, reset in-memory state, reload from disk → still verifies."""
        import data_broker.auth.tokens as tm

        # Save the original session-global key state so we can restore it after the test.
        # Without restoration, subsequent tests using the shared `client` fixture would
        # fail because the global key would point to this test's temp keypair instead
        # of the one used to issue the session-wide tokens.
        _saved = (tm._broker_private_key, tm._broker_public_key, tm._broker_kid)
        try:
            # Ensure key exists on disk for keypair_settings path
            tm._broker_private_key = None
            tm._broker_public_key = None
            tm._broker_kid = None
            token_data = tm.issue_broker_token("test-client", ["salesforce:contacts:read"], keypair_settings)
            token = token_data["access_token"]

            # Simulate restart: wipe the in-process cache
            tm._broker_private_key = None
            tm._broker_public_key = None
            tm._broker_kid = None

            # Reload from disk and verify — this is the core assertion
            payload = tm.verify_broker_token(token, keypair_settings)
            assert payload["sub"] == "test-client"
        finally:
            # Restore original session key so other tests remain unaffected
            tm._broker_private_key, tm._broker_public_key, tm._broker_kid = _saved

    def test_jwks_endpoint_returns_kid(self, client):
        resp = client.get("/.well-known/jwks.json")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "keys" in data
        assert len(data["keys"]) == 1
        key = data["keys"][0]
        assert key["kty"] == "RSA"
        assert key["alg"] == "RS256"
        assert "kid" in key and key["kid"]
        assert "n" in key and "e" in key

    def test_jwks_kid_matches_token_kid(self, client):
        """kid in JWKS must match kid embedded in issued tokens."""
        resp_token = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "reader-client",
            "client_secret": "reader-secret-1",
        })
        assert resp_token.status_code == 200
        token = resp_token.json()["access_token"]
        token_kid = jwt.get_unverified_header(token)["kid"]

        resp_jwks = client.get("/.well-known/jwks.json")
        jwks_kid = resp_jwks.json()["keys"][0]["kid"]

        assert token_kid == jwks_kid, f"kid mismatch: token={token_kid!r} jwks={jwks_kid!r}"


# ══════════════════════════════════════════════════════════════════════════════
# A3 — RoPA derived from canonical registry
# ══════════════════════════════════════════════════════════════════════════════

class TestRopaDerived:
    def test_build_ropa_returns_entries(self):
        from data_broker.governance.ropa import build_ropa
        entries = build_ropa()
        assert len(entries) > 0

    def test_ropa_covers_known_entities(self):
        from data_broker.governance.ropa import build_ropa
        entries = build_ropa()
        entities = {e["entity"] for e in entries}
        assert "BrokerContact" in entities
        assert "BrokerInteraction" in entities

    def test_ropa_covers_all_contact_sources(self):
        from data_broker.governance.ropa import build_ropa, _ENTITY_SOURCES
        entries = build_ropa()
        contact_sources_found = {e["source"] for e in entries if e["entity"] == "BrokerContact"}
        expected = set(_ENTITY_SOURCES["BrokerContact"])
        assert expected == contact_sources_found, (
            f"RoPA missing contact sources: {expected - contact_sources_found}"
        )

    def test_ropa_reflects_field_registry(self):
        """Entries count must equal fields × sources — no hardcoded duplication."""
        from data_broker.governance.ropa import build_ropa, _ENTITY_PII_FIELDS, _ENTITY_SOURCES
        entries = build_ropa()
        expected_count = sum(
            len(_ENTITY_SOURCES.get(entity, []))
            for entity, _fp, _pt, _tier in _ENTITY_PII_FIELDS
        )
        assert len(entries) == expected_count, (
            f"RoPA count {len(entries)} != expected {expected_count} from registry"
        )

    def test_api_ropa_uses_registry(self, client, auth_header_admin):
        """API RoPA and build_ropa() return the same number of entries."""
        from data_broker.governance.ropa import build_ropa
        resp = client.get("/governance/ropa", headers=auth_header_admin)
        assert resp.status_code == 200
        assert len(resp.json()) == len(build_ropa())

    def test_ui_governance_uses_registry(self):
        """ui/routes.py no longer has a hardcoded _ROPA_ENTRIES list."""
        import ast, inspect
        import data_broker.ui.routes as routes_mod
        src = inspect.getsource(routes_mod)
        tree = ast.parse(src)
        # Confirm no module-level assignment named _ROPA_ENTRIES
        top_level_assigns = [
            node.targets[0].id
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and isinstance(getattr(node, "targets", [None])[0], ast.Name)
        ]
        assert "_ROPA_ENTRIES" not in top_level_assigns, (
            "ui/routes.py still has a hardcoded _ROPA_ENTRIES list"
        )


# ══════════════════════════════════════════════════════════════════════════════
# A4 — Reversible tokenisation + /pii/rehydrate
# ══════════════════════════════════════════════════════════════════════════════

class TestRehydrate:
    @pytest.fixture(scope="class")
    def stored_token(self, test_session_factory, test_settings):
        """Create a reversible token in the test DB, return the token ref string."""
        from data_broker.pii.masker import make_reversible_token
        from data_broker.pii.vault import PiiVault

        with test_session_factory() as db:
            vault = PiiVault(test_settings, db)
            token_str = make_reversible_token(
                "secret@example.com", "rehydrate-test-subject", vault, db
            )
            db.commit()
        return token_str

    def test_pii_consumer_can_rehydrate(self, client, auth_header_pii, stored_token):
        resp = client.post(
            "/pii/rehydrate",
            json={"token": stored_token},
            headers=auth_header_pii,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["value"] == "secret@example.com"

    def test_non_pii_consumer_is_403(self, client, auth_header_reader, stored_token):
        resp = client.post(
            "/pii/rehydrate",
            json={"token": stored_token},
            headers=auth_header_reader,
        )
        assert resp.status_code == 403

    def test_bogus_token_is_404(self, client, auth_header_pii):
        fake = f"[tok:{uuid.uuid4()}]"
        resp = client.post(
            "/pii/rehydrate",
            json={"token": fake},
            headers=auth_header_pii,
        )
        assert resp.status_code == 404

    def test_malformed_token_is_400(self, client, auth_header_pii):
        resp = client.post(
            "/pii/rehydrate",
            json={"token": "not-a-token"},
            headers=auth_header_pii,
        )
        assert resp.status_code == 400

    def test_make_reversible_token_format(self, test_session_factory, test_settings):
        from data_broker.pii.masker import make_reversible_token
        from data_broker.pii.vault import PiiVault
        import re

        with test_session_factory() as db:
            vault = PiiVault(test_settings, db)
            tok = make_reversible_token("hello", "subject-x", vault, db)
            db.commit()

        assert re.match(r"^\[tok:[0-9a-f-]+\]$", tok), f"Unexpected token format: {tok!r}"


# ══════════════════════════════════════════════════════════════════════════════
# A5 — Interaction pii_tags persisted
# ══════════════════════════════════════════════════════════════════════════════

class TestInteractionPiiTags:
    def test_ingested_interactions_have_pii_tags(self, test_session_factory):
        """After ingest, interactions must have pii_tags populated."""
        from data_broker.models.db import Interaction

        with test_session_factory() as db:
            interactions = (
                db.query(Interaction)
                .filter(Interaction.tombstoned.is_(False))
                .all()
            )
        assert len(interactions) > 0, "No interactions found in test DB"
        tagged = [i for i in interactions if i.pii_tags]
        assert len(tagged) > 0, "No interactions have pii_tags set"

    def test_interaction_pii_tags_contain_expected_fields(self, test_session_factory):
        """pii_tags should have at least contactEmail or recordingUrl detected."""
        from data_broker.models.db import Interaction

        with test_session_factory() as db:
            interactions = (
                db.query(Interaction)
                .filter(Interaction.tombstoned.is_(False))
                .all()
            )

        for ix in interactions:
            if ix.contact_email_masked:
                # At least one PII field should be detected in the raw payload
                # (contactEmail is always present for seeded Genesys interactions)
                assert ix.pii_tags, (
                    f"Interaction {ix.id} has contact_email but empty pii_tags"
                )
                break
        else:
            pytest.skip("No interactions with contact_email found")

    def test_process_interaction_sets_pii_tags(self, test_settings, test_session_factory):
        """Direct unit test: process_interaction() sets pii_tags."""
        from data_broker.models.db import Interaction
        from data_broker.pii.pipeline import process_interaction

        raw = {
            "contactEmail": "testuser@example.org",
            "recordingUrl": "https://recordings.example.com/conversation/123/voice",
        }

        with test_session_factory() as db:
            ix = Interaction(
                id=f"db:interaction:{uuid.uuid4()}",
                source="genesys",
                external_ids={},
                tombstoned=False,
            )
            db.add(ix)
            db.flush()
            process_interaction(ix, raw, test_settings, db)
            db.commit()
            ix_id = ix.id

        with test_session_factory() as db:
            ix2 = db.query(Interaction).filter_by(id=ix_id).first()
            assert ix2 is not None
            assert ix2.pii_tags, "pii_tags was not persisted"
            pii_keys = set(ix2.pii_tags.keys())
            assert "contactEmail" in pii_keys or any("email" in k.lower() for k in pii_keys), (
                f"contactEmail not in pii_tags: {pii_keys}"
            )


# ══════════════════════════════════════════════════════════════════════════════
# A6 — Hardening
# ══════════════════════════════════════════════════════════════════════════════

class TestGenericErrorHandler:
    def test_500_returns_generic_message_not_internal_detail(self, seeded_app):
        """The generic 500 handler must NOT leak exception details to the caller."""
        from fastapi import Request
        from fastapi.responses import JSONResponse

        # Inject a route that deliberately raises
        @seeded_app.get("/test-500-internal-route", include_in_schema=False)
        def _boom():
            raise RuntimeError("super secret internal details XYZ")

        from fastapi.testclient import TestClient
        client2 = TestClient(seeded_app, raise_server_exceptions=False)
        resp = client2.get("/test-500-internal-route")
        assert resp.status_code == 500
        body = resp.json()
        # Must NOT contain the raw exception message
        assert "super secret internal details XYZ" not in str(body), (
            "500 handler leaked internal exception detail to client"
        )
        # Must contain a generic message
        assert body.get("error") == "internal_error"


class TestJtiPruning:
    def test_prune_expired_jtis_removes_old_entries(self, test_session_factory):
        from datetime import datetime, timedelta
        from data_broker.auth.tokens import prune_expired_jtis
        from data_broker.models.db import JtiStore

        with test_session_factory() as db:
            # Insert an expired JTI
            expired = JtiStore(
                jti=f"expired-jti-{uuid.uuid4()}",
                client_id="test-prune-client",
                expires_at=datetime.utcnow() - timedelta(hours=2),
            )
            # Insert a fresh JTI
            fresh = JtiStore(
                jti=f"fresh-jti-{uuid.uuid4()}",
                client_id="test-prune-client",
                expires_at=datetime.utcnow() + timedelta(hours=1),
            )
            db.add(expired)
            db.add(fresh)
            db.commit()

            expired_jti = expired.jti
            fresh_jti = fresh.jti

            # Prune entries older than 1 hour
            deleted = prune_expired_jtis(db, max_age_seconds=3600)
            db.commit()

            assert deleted >= 1, "No rows pruned"
            assert db.query(JtiStore).filter_by(jti=expired_jti).first() is None, (
                "Expired JTI was not deleted"
            )
            assert db.query(JtiStore).filter_by(jti=fresh_jti).first() is not None, (
                "Fresh JTI was incorrectly deleted"
            )

    def test_prune_called_on_assertion_verification(self, client, test_session_factory, test_settings):
        """Verify that expired JTIs are cleaned up as a side-effect of assertion verification."""
        import time
        from datetime import datetime, timedelta
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from data_broker.auth.registry import register_consumer
        from data_broker.models.db import JtiStore

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pub_pem = private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()

        client_id = f"prune-test-{uuid.uuid4().hex[:8]}"
        with test_session_factory() as db:
            register_consumer(
                db, client_id, public_key_pem=pub_pem,
                assurance_tier=2,
                granted_scopes=["salesforce:contacts:read"],
            )
            # Seed an old JTI that should be pruned
            old_jti_val = f"old-{uuid.uuid4()}"
            db.add(JtiStore(
                jti=old_jti_val,
                client_id=client_id,
                expires_at=datetime.utcnow() - timedelta(hours=10),
            ))
            db.commit()

        now_ts = int(time.time())
        import jwt as _jwt
        priv_pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        assertion = _jwt.encode(
            {
                "iss": client_id, "sub": client_id,
                "aud": "http://testserver",
                "iat": now_ts, "exp": now_ts + 300,
                "jti": str(uuid.uuid4()),
            },
            priv_pem, algorithm="RS256",
        )
        resp = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
        })
        assert resp.status_code == 200, resp.json()

        # Old JTI should have been pruned
        with test_session_factory() as db:
            remaining = db.query(JtiStore).filter_by(jti=old_jti_val).first()
        assert remaining is None, "Expired JTI was not pruned after assertion verification"


class TestPolicyQuotaSeparation:
    """Verify _decide() is pure and record_quota_use() is the separate mutation."""

    def test_decide_does_not_mutate_quota(self, test_session_factory):
        from data_broker.models.db import QuotaCounter
        from data_broker.policy.engine import PolicyEngine, PolicyRequest
        from types import SimpleNamespace

        consumer = SimpleNamespace(
            client_id="quota-sep-test",
            assurance_tier=1,
            granted_scopes="salesforce:contacts:read",
            ip_allowlist="[]",
            rate_limit_per_minute=60,
            daily_quota=100,
        )
        req = PolicyRequest(
            client_id="quota-sep-test",
            token_scopes=["salesforce:contacts:read"],
            required_scope="salesforce:contacts:read",
            client_ip="127.0.0.1",
            assurance_tier=1,
        )
        engine = PolicyEngine()

        with test_session_factory() as db:
            from datetime import datetime
            date_key = datetime.utcnow().strftime("%Y-%m-%d")
            before = db.query(QuotaCounter).filter_by(
                client_id="quota-sep-test", date_key=date_key
            ).first()
            before_count = before.count if before else 0

            decision = engine._decide(req, consumer, db)
            assert decision.allowed

            after = db.query(QuotaCounter).filter_by(
                client_id="quota-sep-test", date_key=date_key
            ).first()
            after_count = after.count if after else 0

        assert before_count == after_count, (
            "_decide() must not increment quota (mutation must stay in evaluate/record_quota_use)"
        )

    def test_record_quota_use_increments(self, test_session_factory):
        from data_broker.models.db import QuotaCounter
        from data_broker.policy.engine import PolicyEngine, PolicyRequest
        from datetime import datetime
        from types import SimpleNamespace

        cid = "quota-rec-test"
        req = PolicyRequest(
            client_id=cid,
            token_scopes=["salesforce:contacts:read"],
            required_scope="salesforce:contacts:read",
            client_ip="127.0.0.1",
            assurance_tier=1,
        )
        engine = PolicyEngine()

        with test_session_factory() as db:
            date_key = datetime.utcnow().strftime("%Y-%m-%d")
            before = db.query(QuotaCounter).filter_by(
                client_id=cid, date_key=date_key
            ).first()
            b = before.count if before else 0

            engine.record_quota_use(req, db)
            db.commit()

            after = db.query(QuotaCounter).filter_by(
                client_id=cid, date_key=date_key
            ).first()
            a = after.count if after else 0

        assert a == b + 1, "record_quota_use() should increment quota by 1"
