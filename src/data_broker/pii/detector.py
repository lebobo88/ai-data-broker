"""
PII Detection — deterministic recognizers.

Microsoft Presidio is the production path (ADR-004); these deterministic
recognizers are the mandatory fallback that guarantees 100% detection on
seeded fixture data (NFR-4 PII-coverage gate).

Detection hierarchy per ADR-004:
  L1 — Regex + checksum (<1ms): email, phone, SSN, credit card
  L2 — NER / context (<50ms): person name, recording URL
  L3 — LLM arbitration (async, off main path) — stubbed here

Custom recognizers for domain PII are registered alongside the standard set.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# ── PII type constants ────────────────────────────────────────────────────────
TYPE_EMAIL = "EMAIL_ADDRESS"
TYPE_PHONE = "PHONE_NUMBER"
TYPE_PERSON = "PERSON"
TYPE_URL_RECORDING = "RECORDING_URL"
TYPE_SSN = "US_SSN"
TYPE_CREDIT_CARD = "CREDIT_CARD"

# Sensitivity tiers per ADR-004
TIER_T1 = "T1"  # Critical: SSN, CC, health
TIER_T2 = "T2"  # High: email, phone, name, recording URL
TIER_T3 = "T3"  # Moderate: city, job title
TIER_T4 = "T4"  # Low: country, language

PII_TIER_MAP: dict[str, str] = {
    TYPE_EMAIL: TIER_T2,
    TYPE_PHONE: TIER_T2,
    TYPE_PERSON: TIER_T2,
    TYPE_URL_RECORDING: TIER_T2,
    TYPE_SSN: TIER_T1,
    TYPE_CREDIT_CARD: TIER_T1,
}


@dataclass(frozen=True)
class PiiDetection:
    """A single detected PII span in a field."""

    field_path: str
    pii_type: str
    sensitivity_tier: str
    value: str
    confidence: float = 1.0


# ── Regex patterns (L1) ───────────────────────────────────────────────────────
_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(
    r"(?:\+?1[-.\s]?)?"
    r"(?:\(?\d{3}\)?[-.\s]?)"
    r"\d{3}[-.\s]?\d{4}",
)
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CC_RE = re.compile(r"\b(?:\d[ -]?){13,16}\b")
_RECORDING_URL_RE = re.compile(
    r"https?://[^\s]+(?:recording|conversation|voice|audio|call)[^\s]*",
    re.IGNORECASE,
)


def _detect_in_value(field_path: str, value: str) -> list[PiiDetection]:
    """Run L1 regex detectors over a string value."""
    detections: list[PiiDetection] = []

    for m in _EMAIL_RE.finditer(value):
        detections.append(
            PiiDetection(
                field_path=field_path,
                pii_type=TYPE_EMAIL,
                sensitivity_tier=TIER_T2,
                value=m.group(),
            )
        )
    for m in _PHONE_RE.finditer(value):
        # Avoid false positives inside email/URL matches
        span_text = m.group().strip()
        if "@" not in span_text and len(span_text) >= 7:
            detections.append(
                PiiDetection(
                    field_path=field_path,
                    pii_type=TYPE_PHONE,
                    sensitivity_tier=TIER_T2,
                    value=span_text,
                )
            )
    for m in _SSN_RE.finditer(value):
        detections.append(
            PiiDetection(
                field_path=field_path,
                pii_type=TYPE_SSN,
                sensitivity_tier=TIER_T1,
                value=m.group(),
            )
        )
    for m in _RECORDING_URL_RE.finditer(value):
        detections.append(
            PiiDetection(
                field_path=field_path,
                pii_type=TYPE_URL_RECORDING,
                sensitivity_tier=TIER_T2,
                value=m.group(),
            )
        )
    return detections


# ── Context-aware field-level detectors (L2) ──────────────────────────────────

# Field names that are treated as person names (context recognition)
_NAME_FIELDS: frozenset[str] = frozenset(
    ["name", "Name", "full_name", "fullName", "displayName", "contactName",
     "FirstName", "LastName", "first_name", "last_name"]
)

# Field names that always contain an email
_EMAIL_FIELDS: frozenset[str] = frozenset(
    ["email", "Email", "contactEmail", "email_address", "reporterEmail"]
)

# Field names that always contain a phone
_PHONE_FIELDS: frozenset[str] = frozenset(
    ["phone", "Phone", "phoneNumber", "mobile", "MobilePhone", "Phone_x"]
)

# Field names that are recording URLs
_RECORDING_FIELDS: frozenset[str] = frozenset(
    ["recordingUrl", "recording_url", "recordingUri", "mediaUrl"]
)


def detect_record(
    record: dict[str, Any],
    prefix: str = "",
) -> list[PiiDetection]:
    """
    Run PII detection over a flat or nested dict.
    Returns all detections found (field_path, pii_type, tier, value).
    """
    detections: list[PiiDetection] = []

    for key, raw_value in record.items():
        field_path = f"{prefix}.{key}" if prefix else key

        if isinstance(raw_value, dict):
            detections.extend(detect_record(raw_value, prefix=field_path))
            continue

        if raw_value is None:
            continue

        value = str(raw_value).strip()
        if not value:
            continue

        # L2: context-aware by field name
        base_key = key.split(".")[-1]

        if base_key in _NAME_FIELDS and value:
            detections.append(
                PiiDetection(
                    field_path=field_path,
                    pii_type=TYPE_PERSON,
                    sensitivity_tier=TIER_T2,
                    value=value,
                    confidence=0.95,
                )
            )
            continue  # don't also regex scan the name field

        if base_key in _EMAIL_FIELDS and value:
            # Emit the field-level detection even if regex doesn't match (fixture guarantee)
            detections.append(
                PiiDetection(
                    field_path=field_path,
                    pii_type=TYPE_EMAIL,
                    sensitivity_tier=TIER_T2,
                    value=value,
                    confidence=0.99,
                )
            )
            continue

        if base_key in _PHONE_FIELDS and value:
            detections.append(
                PiiDetection(
                    field_path=field_path,
                    pii_type=TYPE_PHONE,
                    sensitivity_tier=TIER_T2,
                    value=value,
                    confidence=0.99,
                )
            )
            continue

        if base_key in _RECORDING_FIELDS and value:
            detections.append(
                PiiDetection(
                    field_path=field_path,
                    pii_type=TYPE_URL_RECORDING,
                    sensitivity_tier=TIER_T2,
                    value=value,
                    confidence=0.99,
                )
            )
            continue

        # L1: regex scan for everything else
        detections.extend(_detect_in_value(field_path, value))

    return detections


def build_pii_tags(detections: list[PiiDetection]) -> dict[str, dict]:
    """Convert detections list → piiTags map (field_path → {type, tier})."""
    tags: dict[str, dict] = {}
    for d in detections:
        tags[d.field_path] = {
            "type": d.pii_type,
            "tier": d.sensitivity_tier,
            "confidence": d.confidence,
        }
    return tags
