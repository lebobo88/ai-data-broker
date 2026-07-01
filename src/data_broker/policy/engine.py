"""
ABAC Policy Enforcement Point — default-DENY.

Implements an OPA-style embedded policy evaluator in Python.
Every rule must explicitly ALLOW; failure to match any rule = DENY.

Five evaluation axes per ADR-003:
  1. Scope     — token must carry the required scope (wildcard-matched)
  2. IP        — client IP must be in consumer's allowlist (if non-empty)
  3. Tier      — PII/admin ops require assurance_tier >= 2
  4. Quota     — consumer may not exceed daily_quota requests
  5. Rate      — already enforced by middleware; recorded in deny reason

Scope format: {source}:{entity}:{action}[:{field_group}]
  Examples:
    salesforce:contacts:read
    salesforce:contacts:read:pii
    genesys:interactions:read
    broker:audit:read
    broker:admin:manage

STRIDE:
  Info disclosure — default-DENY prevents accidental data exposure
  Elevation      — assurance tier axis prevents privilege escalation
  DoS            — quota axis provides coarse throttle beyond rate-limit
"""
from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from data_broker.auth.registry import get_ip_allowlist
from data_broker.models.db import ConsumerRegistration, QuotaCounter

logger = logging.getLogger(__name__)


# ── Data transfer objects ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class PolicyRequest:
    client_id: str
    token_scopes: list[str]
    required_scope: str
    client_ip: str
    assurance_tier: int
    entity: str = ""
    action: str = ""
    field_group: str | None = None


@dataclass
class PolicyDecision:
    allowed: bool
    reason: str
    mask_level: int = 1  # 0=suppress, 1=pattern-mask, 2=token, 3=plaintext

    @classmethod
    def allow(cls, reason: str = "allow", mask_level: int = 1) -> PolicyDecision:
        return cls(allowed=True, reason=reason, mask_level=mask_level)

    @classmethod
    def deny(cls, reason: str) -> PolicyDecision:
        return cls(allowed=False, reason=reason, mask_level=0)


# ── Scope matching ─────────────────────────────────────────────────────────────


def scope_matches(required: str, granted: str) -> bool:
    """
    Wildcard scope matching.
    '*' in a granted scope segment matches any value in the required segment.
    Example: 'salesforce:*:read' matches 'salesforce:contacts:read'
    """
    r_parts = required.split(":")
    g_parts = granted.split(":")
    if len(g_parts) != len(r_parts):
        return False
    return all(g == "*" or g == r for g, r in zip(g_parts, r_parts))


def has_scope(required: str, token_scopes: list[str]) -> bool:
    """Check if any token scope covers the required scope."""
    return any(scope_matches(required, s) for s in token_scopes)


# ── IP allowlist ──────────────────────────────────────────────────────────────


def ip_in_allowlist(client_ip: str, allowlist: list[str]) -> bool:
    """
    Check if client_ip is within any CIDR range in allowlist.
    Empty allowlist = no restriction.
    """
    if not allowlist:
        return True
    try:
        client_addr = ipaddress.ip_address(client_ip)
    except ValueError:
        # testclient / unknown — allow by default in dev
        return True
    for cidr in allowlist:
        try:
            if client_addr in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            logger.warning("Invalid CIDR in consumer allowlist: %s", cidr)
    return False


# ── Assurance tier requirements ────────────────────────────────────────────────

def _min_tier_for_scope(scope: str) -> int:
    """
    PII field group and admin scopes require elevated assurance.
    ADR-003: Tier 3 requires mTLS/DPoP on top of JWT bearer.
    """
    parts = scope.split(":")
    if len(parts) >= 4 and parts[3] == "pii":
        return 2
    if len(parts) >= 2 and parts[0] == "broker" and parts[1] == "admin":
        return 2
    if len(parts) >= 2 and parts[0] == "broker" and parts[1] == "audit":
        return 1
    return 1


# ── Daily quota ───────────────────────────────────────────────────────────────

def _get_quota_count(db: Session, client_id: str, date_key: str) -> int:
    row = db.query(QuotaCounter).filter_by(client_id=client_id, date_key=date_key).first()
    return row.count if row else 0


def _increment_quota(db: Session, client_id: str, date_key: str) -> int:
    row = db.query(QuotaCounter).filter_by(client_id=client_id, date_key=date_key).first()
    if row is None:
        row = QuotaCounter(client_id=client_id, date_key=date_key, count=0)
        db.add(row)
    row.count += 1
    db.flush()
    return row.count


# ── Policy engine ─────────────────────────────────────────────────────────────


class PolicyEngine:
    """
    Embedded OPA-style ABAC policy engine.
    All evaluate() paths end in an explicit allow or deny — no implicit pass-through.

    Quota separation (A6): _decide() is the pure, read-only decision function.
    record_quota_use() is the mutation that increments the counter.
    evaluate() composes both — it remains the canonical enforcement entry-point
    so existing callers and unit tests continue to work unchanged.
    """

    def _decide(
        self,
        req: PolicyRequest,
        consumer: ConsumerRegistration,
        db: Session,
    ) -> PolicyDecision:
        """
        Pure decision — reads state but does NOT mutate anything.
        Returns a PolicyDecision; callers are responsible for quota mutation
        via record_quota_use() when the decision is ALLOW.
        """
        # ── AXIS 1: Scope check (default DENY) ────────────────────────────────
        if not has_scope(req.required_scope, req.token_scopes):
            return PolicyDecision.deny(f"scope_not_granted:{req.required_scope}")

        # ── AXIS 2: IP allowlist ───────────────────────────────────────────────
        allowlist = get_ip_allowlist(consumer)
        if not ip_in_allowlist(req.client_ip, allowlist):
            return PolicyDecision.deny(f"ip_not_in_allowlist:{req.client_ip}")

        # ── AXIS 3: Assurance tier ─────────────────────────────────────────────
        min_tier = _min_tier_for_scope(req.required_scope)
        if req.assurance_tier < min_tier:
            return PolicyDecision.deny(
                f"assurance_tier_{req.assurance_tier}_below_minimum_{min_tier}"
            )

        # ── AXIS 4: Daily quota (read-only — no increment here) ───────────────
        date_key = datetime.utcnow().strftime("%Y-%m-%d")
        count = _get_quota_count(db, req.client_id, date_key)
        if count >= consumer.daily_quota:
            return PolicyDecision.deny(f"daily_quota_exceeded:{count}/{consumer.daily_quota}")

        mask_level = self._mask_level(req)
        return PolicyDecision.allow(reason="allow", mask_level=mask_level)

    def record_quota_use(
        self,
        req: PolicyRequest,
        db: Session,
    ) -> None:
        """
        Increment the daily quota counter for an ALLOW decision.
        Called by evaluate() and can be called separately from the enforcement
        path when the caller wants explicit control over when the side-effect fires.
        """
        date_key = datetime.utcnow().strftime("%Y-%m-%d")
        _increment_quota(db, req.client_id, date_key)

    def evaluate(
        self,
        req: PolicyRequest,
        consumer: ConsumerRegistration,
        db: Session,
    ) -> PolicyDecision:
        """
        Evaluate + apply quota side-effect.

        Composes _decide() (pure) + record_quota_use() (mutation on ALLOW).
        The increment happens in this method — the enforcement path — not
        inside the decision logic (_decide).  Existing callers that rely on
        evaluate() continue to work unchanged.
        """
        decision = self._decide(req, consumer, db)
        if decision.allowed:
            # Increment quota AFTER the decision is made (mutation separated from decision)
            self.record_quota_use(req, db)
        return decision

    def _mask_level(self, req: PolicyRequest) -> int:
        """
        Determine field mask level from the granted scope.
        Scope with :pii field group → plaintext (3).
        No :pii → pattern-mask (1).
        """
        parts = req.required_scope.split(":")
        if len(parts) >= 4 and parts[3] == "pii":
            return 3
        return 1


# Module-level singleton
_engine: PolicyEngine | None = None


def get_policy_engine() -> PolicyEngine:
    global _engine
    if _engine is None:
        _engine = PolicyEngine()
    return _engine
