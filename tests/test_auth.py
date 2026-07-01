"""
Tests for the OAuth2 Authorization Server.
FR-1, FR-2: token issuance, rejection, JWT verification.
"""
from __future__ import annotations

import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


class TestTokenEndpoint:
    def test_client_credentials_secret_issues_token(self, client):
        resp = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "reader-client",
            "client_secret": "reader-secret-1",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert "access_token" in data
        assert data["token_type"] == "Bearer"
        assert data["expires_in"] > 0
        assert "salesforce:contacts:read" in data["scope"]

    def test_invalid_grant_type_returns_400(self, client):
        resp = client.post("/oauth/token", data={
            "grant_type": "authorization_code",
            "client_id": "reader-client",
            "client_secret": "reader-secret-1",
        })
        assert resp.status_code == 400
        assert resp.json()["detail"]["error"] == "unsupported_grant_type"

    def test_unknown_client_returns_401(self, client):
        resp = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "not-registered-client",
            "client_secret": "whatever",
        })
        assert resp.status_code == 401

    def test_wrong_secret_returns_401(self, client):
        resp = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "reader-client",
            "client_secret": "wrong-secret",
        })
        assert resp.status_code == 401
        assert resp.json()["detail"]["error"] == "invalid_client"

    def test_scopes_are_intersection_of_registered(self, client):
        """Requesting extra scopes: broker only grants what's registered."""
        resp = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "reader-client",
            "client_secret": "reader-secret-1",
            "scope": "salesforce:contacts:read broker:admin:manage",
        })
        assert resp.status_code == 200
        granted = resp.json()["scope"].split()
        # broker:admin:manage must NOT be granted (not registered for reader-client)
        assert "broker:admin:manage" not in granted
        assert "salesforce:contacts:read" in granted

    def test_jwt_bearer_assertion_rfc7523(self, client, test_settings, seeded_app, test_session_factory):
        """
        Register a consumer with RSA public key and authenticate via
        RFC 7523 JWT bearer assertion.
        """
        # Generate a test RSA key pair
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = private_key.public_key()
        pub_pem = public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()

        # Register the consumer with the public key
        from data_broker.auth.registry import register_consumer
        with test_session_factory() as db:
            register_consumer(
                db, "jwt-bearer-test-client",
                public_key_pem=pub_pem,
                assurance_tier=2,
                granted_scopes=["salesforce:contacts:read"],
            )
            db.commit()

        # Build a valid JWT assertion — use time.time() to avoid utcnow TZ pitfall
        now_ts = int(time.time())
        payload = {
            "iss": "jwt-bearer-test-client",
            "sub": "jwt-bearer-test-client",
            "aud": "http://testserver",
            "iat": now_ts,
            "exp": now_ts + 300,
            "jti": str(uuid.uuid4()),
        }
        priv_pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        assertion = jwt.encode(payload, priv_pem, algorithm="RS256")

        resp = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "jwt-bearer-test-client",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
        })
        assert resp.status_code == 200, resp.json()
        assert "access_token" in resp.json()

    def test_jwt_bearer_replay_prevention(self, client, test_settings, test_session_factory):
        """Using the same jti twice must be rejected (replay prevention)."""
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = private_key.public_key()
        pub_pem = public_key.public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()

        from data_broker.auth.registry import register_consumer
        with test_session_factory() as db:
            register_consumer(
                db, "replay-test-client",
                public_key_pem=pub_pem,
                assurance_tier=2,
                granted_scopes=["salesforce:contacts:read"],
            )
            db.commit()

        jti = str(uuid.uuid4())
        now_ts = int(time.time())
        payload = {
            "iss": "replay-test-client",
            "sub": "replay-test-client",
            "aud": "http://testserver",
            "iat": now_ts,
            "exp": now_ts + 300,
            "jti": jti,  # same jti used twice
        }
        priv_pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        assertion = jwt.encode(payload, priv_pem, algorithm="RS256")

        params = {
            "grant_type": "client_credentials",
            "client_id": "replay-test-client",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
        }

        # First use: should succeed
        r1 = client.post("/oauth/token", data=params)
        assert r1.status_code == 200

        # Second use: same jti must be rejected
        r2 = client.post("/oauth/token", data=params)
        assert r2.status_code == 401
        assert "replay" in r2.json()["detail"]["detail"].lower() or \
               "already used" in r2.json()["detail"]["detail"].lower()


class TestBrokerJwtVerification:
    def test_missing_token_returns_401(self, client):
        """FR-2: missing token → 401."""
        resp = client.get("/v1/contacts")
        assert resp.status_code == 401

    def test_invalid_token_returns_401(self, client):
        """FR-2: invalid token → 401."""
        resp = client.get("/v1/contacts", headers={"Authorization": "Bearer totally.invalid.jwt"})
        assert resp.status_code == 401

    def test_wrong_token_type_returns_401(self, client):
        resp = client.get("/v1/contacts", headers={"Authorization": "Basic abc123"})
        assert resp.status_code == 401

    def test_valid_token_allows_access(self, client, auth_header_reader):
        resp = client.get("/v1/contacts", headers=auth_header_reader)
        assert resp.status_code == 200
