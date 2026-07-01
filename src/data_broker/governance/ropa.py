"""
Records of Processing Activities (Art. 30 GDPR) — single source of truth.

The RoPA is derived by enumerating:
  1. The canonical PII field definitions per entity type (_ENTITY_PII_FIELDS)
  2. The connector sources that supply each entity type (_ENTITY_SOURCES)
  3. Per-source lawful basis and retention overrides (_SOURCE_OVERRIDES)

Both the API endpoint (GET /governance/ropa) and the admin UI governance
page call build_ropa() — there is no duplicated hardcoded list anywhere else.

To add a new PII field to the RoPA: add it to _ENTITY_PII_FIELDS.
To add a new source: add it to _ENTITY_SOURCES and optionally _SOURCE_OVERRIDES.
The change is automatically reflected in all RoPA consumers.  ADR-004.
"""
from __future__ import annotations

# ── Canonical PII field definitions ──────────────────────────────────────────
#   (entity, fieldPath, piiType, sensitivityTier)
# These mirror the detector recognisers in pii/detector.py and the ORM schema.

_ENTITY_PII_FIELDS: list[tuple[str, str, str, str]] = [
    ("BrokerContact",     "email",        "EMAIL_ADDRESS",  "T2"),
    ("BrokerContact",     "name",         "PERSON",         "T2"),
    ("BrokerContact",     "phone",        "PHONE_NUMBER",   "T2"),
    ("BrokerInteraction", "contactEmail", "EMAIL_ADDRESS",  "T2"),
    ("BrokerInteraction", "recordingUrl", "RECORDING_URL",  "T2"),
]

# ── Which connector sources supply each entity type ───────────────────────────
_ENTITY_SOURCES: dict[str, list[str]] = {
    "BrokerContact":     ["salesforce", "jira", "m365"],
    "BrokerInteraction": ["genesys", "m365"],
}

# ── Lawful basis and retention policy per source ──────────────────────────────
_INTERACTION_SOURCES = {"genesys", "m365"}

_CONTACT_BASIS   = "Legitimate Interest (CRM integration) — Art. 6(1)(f)"
_CONTACT_RETAIN  = "3 years from last interaction; Art.17 erasure on request"

_INTERACTION_BASIS  = "Legitimate Interest (contact-center operations) — Art. 6(1)(f)"
_INTERACTION_RETAIN = "7 years (call recording compliance); Art.17 erasure on request"


def build_ropa() -> list[dict]:
    """
    Build the full RoPA entry list from the canonical field / source registry.

    Each dict matches the RopaEntry Pydantic schema:
      entity, source, fieldPath, piiType, sensitivityTier, lawfulBasis, retention.
    """
    entries: list[dict] = []
    for entity, field_path, pii_type, tier in _ENTITY_PII_FIELDS:
        sources = _ENTITY_SOURCES.get(entity, [])
        for source in sources:
            if entity == "BrokerInteraction":
                basis   = _INTERACTION_BASIS
                retain  = _INTERACTION_RETAIN
            else:
                basis   = _CONTACT_BASIS
                retain  = _CONTACT_RETAIN

            entries.append(
                {
                    "entity":          entity,
                    "source":          source,
                    "fieldPath":       field_path,
                    "piiType":         pii_type,
                    "sensitivityTier": tier,
                    "lawfulBasis":     basis,
                    "retention":       retain,
                }
            )
    return entries
