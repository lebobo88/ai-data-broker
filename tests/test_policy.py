"""
Tests for the ABAC policy engine.
FR-3, NFR-1 (default-DENY), NFR-2 (per-consumer rate limiting).
"""
from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from data_broker.policy.engine import (
    PolicyEngine,
    PolicyRequest,
    has_scope,
    ip_in_allowlist,
    scope_matches,
)


class TestScopeMatching:
    def test_exact_match(self):
        assert scope_matches("salesforce:contacts:read", "salesforce:contacts:read")

    def test_wildcard_source(self):
        assert scope_matches("salesforce:contacts:read", "*:contacts:read")

    def test_wildcard_entity(self):
        assert scope_matches("salesforce:contacts:read", "salesforce:*:read")

    def test_wildcard_all_three(self):
        assert scope_matches("salesforce:contacts:read", "*:*:read")

    def test_no_match_different_action(self):
        assert not scope_matches("salesforce:contacts:write", "salesforce:contacts:read")

    def test_no_match_different_source(self):
        assert not scope_matches("genesys:interactions:read", "salesforce:contacts:read")

    def test_pii_scope_not_matched_by_non_pii(self):
        assert not scope_matches("salesforce:contacts:read:pii", "salesforce:contacts:read")

    def test_pii_scope_explicit_match(self):
        assert scope_matches("salesforce:contacts:read:pii", "salesforce:contacts:read:pii")

    def test_has_scope_list(self):
        scopes = ["salesforce:contacts:read", "genesys:interactions:read"]
        assert has_scope("salesforce:contacts:read", scopes)
        assert not has_scope("salesforce:contacts:write", scopes)


class TestIpAllowlist:
    def test_empty_allowlist_allows_all(self):
        assert ip_in_allowlist("1.2.3.4", [])

    def test_ip_in_allowlist(self):
        assert ip_in_allowlist("192.168.1.100", ["192.168.1.0/24"])

    def test_ip_not_in_allowlist(self):
        assert not ip_in_allowlist("10.0.0.1", ["192.168.1.0/24"])

    def test_localhost_in_allowlist(self):
        assert ip_in_allowlist("127.0.0.1", ["127.0.0.0/8"])

    def test_unknown_ip_allowed(self):
        """testclient or unknown IP — allowed by default."""
        assert ip_in_allowlist("testclient", ["192.168.1.0/24"])


class TestPolicyEngineEvaluation:
    def _make_consumer(self, **kwargs):
        """Create a minimal ConsumerRegistration-like object."""
        from types import SimpleNamespace
        import json
        defaults = {
            "client_id": "test-client",
            "assurance_tier": 1,
            "granted_scopes": "salesforce:contacts:read",
            "ip_allowlist": "[]",
            "rate_limit_per_minute": 60,
            "daily_quota": 10000,
        }
        defaults.update(kwargs)
        return SimpleNamespace(**defaults)

    def test_scope_denied_default_deny(self, test_session_factory):
        engine = PolicyEngine()
        consumer = self._make_consumer(granted_scopes="salesforce:contacts:read")
        req = PolicyRequest(
            client_id="test-client",
            token_scopes=["salesforce:contacts:read"],
            required_scope="broker:admin:manage",  # Not granted
            client_ip="127.0.0.1",
            assurance_tier=1,
        )
        with test_session_factory() as db:
            decision = engine.evaluate(req, consumer, db)
        assert not decision.allowed
        assert "scope_not_granted" in decision.reason

    def test_scope_allowed(self, test_session_factory):
        engine = PolicyEngine()
        consumer = self._make_consumer()
        req = PolicyRequest(
            client_id="test-client",
            token_scopes=["salesforce:contacts:read"],
            required_scope="salesforce:contacts:read",
            client_ip="127.0.0.1",
            assurance_tier=1,
        )
        with test_session_factory() as db:
            decision = engine.evaluate(req, consumer, db)
        assert decision.allowed

    def test_ip_allowlist_denied(self, test_session_factory):
        import json
        engine = PolicyEngine()
        consumer = self._make_consumer(ip_allowlist=json.dumps(["192.168.1.0/24"]))
        req = PolicyRequest(
            client_id="test-client",
            token_scopes=["salesforce:contacts:read"],
            required_scope="salesforce:contacts:read",
            client_ip="10.0.0.1",  # NOT in allowlist
            assurance_tier=1,
        )
        with test_session_factory() as db:
            decision = engine.evaluate(req, consumer, db)
        assert not decision.allowed
        assert "ip_not_in_allowlist" in decision.reason

    def test_assurance_tier_denied_for_pii(self, test_session_factory):
        """Tier 1 consumer cannot access PII scope (requires tier 2)."""
        engine = PolicyEngine()
        consumer = self._make_consumer(
            granted_scopes="salesforce:contacts:read:pii",
            assurance_tier=1,
        )
        req = PolicyRequest(
            client_id="test-client",
            token_scopes=["salesforce:contacts:read:pii"],
            required_scope="salesforce:contacts:read:pii",
            client_ip="127.0.0.1",
            assurance_tier=1,  # Tier 1, but PII requires Tier 2
        )
        with test_session_factory() as db:
            decision = engine.evaluate(req, consumer, db)
        assert not decision.allowed
        assert "assurance_tier" in decision.reason

    def test_pii_scope_allowed_for_tier2(self, test_session_factory):
        engine = PolicyEngine()
        consumer = self._make_consumer(
            granted_scopes="salesforce:contacts:read:pii",
            assurance_tier=2,
        )
        req = PolicyRequest(
            client_id="test-client",
            token_scopes=["salesforce:contacts:read:pii"],
            required_scope="salesforce:contacts:read:pii",
            client_ip="127.0.0.1",
            assurance_tier=2,
        )
        with test_session_factory() as db:
            decision = engine.evaluate(req, consumer, db)
        assert decision.allowed
        assert decision.mask_level == 3  # plaintext for PII scope

    def test_daily_quota_exceeded(self, test_session_factory):
        """Consumer hitting their daily quota gets denied."""
        engine = PolicyEngine()
        consumer = self._make_consumer(daily_quota=1)

        with test_session_factory() as db:
            req = PolicyRequest(
                client_id="quota-test-unique-client",
                token_scopes=["salesforce:contacts:read"],
                required_scope="salesforce:contacts:read",
                client_ip="127.0.0.1",
                assurance_tier=1,
            )
            # First request: allowed (consumes the 1 quota)
            d1 = engine.evaluate(req, consumer, db)
            db.commit()
            assert d1.allowed

            # Second request: quota exceeded
            d2 = engine.evaluate(req, consumer, db)
            db.commit()
            assert not d2.allowed
            assert "daily_quota_exceeded" in d2.reason

    def test_mask_level_1_without_pii_scope(self, test_session_factory):
        engine = PolicyEngine()
        consumer = self._make_consumer()
        req = PolicyRequest(
            client_id="test-client",
            token_scopes=["salesforce:contacts:read"],
            required_scope="salesforce:contacts:read",
            client_ip="127.0.0.1",
            assurance_tier=1,
        )
        with test_session_factory() as db:
            decision = engine.evaluate(req, consumer, db)
        assert decision.mask_level == 1  # pattern-mask


class TestRateLimiting:
    def test_rate_limit_enforced(self, client, test_session_factory):
        """limited-client has 2 requests/minute — third should get 429."""
        from data_broker.auth.rate_limiter import reset_rate_limit
        reset_rate_limit("limited-client")

        resp = client.post("/oauth/token", data={
            "grant_type": "client_credentials",
            "client_id": "limited-client",
            "client_secret": "limited-secret-1",
        })
        assert resp.status_code == 200
        token = resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # Clear rate limit state from token request
        reset_rate_limit("limited-client")

        # Make 2 requests (at the limit)
        r1 = client.get("/v1/contacts", headers=headers)
        r2 = client.get("/v1/contacts", headers=headers)
        # Third request should be rate limited
        r3 = client.get("/v1/contacts", headers=headers)

        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 429, f"Expected 429, got {r3.status_code}"
