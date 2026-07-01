"""
Salesforce → BrokerContact normalization layer (ADR-005).

Maps source-specific field names to the canonical model.
PII fields are left as plaintext here; the PII pipeline encrypts them.
Lineage tokens are stamped at normalization time.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

CONNECTOR_VERSION = "1.0.0"
NORMALIZATION_VERSION = "1.0.0"


def normalize_contact(sf_record: dict[str, Any]) -> dict[str, Any]:
    """
    Map a Salesforce Contact payload to the canonical BrokerContact shape.
    Returns a dict ready for the PII pipeline and database write.
    """
    now = datetime.utcnow()
    sf_id = sf_record.get("Id", "")

    def _parse_dt(s: str | None) -> datetime | None:
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.rstrip("Z").replace(".000", ""))
        except ValueError:
            return None

    return {
        # Broker-owned fields
        "source": "salesforce",
        "external_ids": {"salesforce": sf_id},
        "schema_version": 1,
        # PII T2 — passed through; pipeline will encrypt
        "name": sf_record.get("Name") or f"{sf_record.get('FirstName', '')} {sf_record.get('LastName', '')}".strip(),
        "email": sf_record.get("Email") or "",
        "phone": sf_record.get("MobilePhone") or sf_record.get("Phone") or "",
        # Non-PII
        "account_id": sf_record.get("AccountId"),
        "extensions": {
            "sf_first_name": sf_record.get("FirstName"),
            "sf_last_name": sf_record.get("LastName"),
        },
        "lineage": {
            "connectorVersion": CONNECTOR_VERSION,
            "normalizationVersion": NORMALIZATION_VERSION,
            "ingestedAt": now.isoformat(),
            "sourceRecordId": sf_id,
        },
        "created_at": _parse_dt(sf_record.get("CreatedDate")) or now,
        "updated_at": _parse_dt(sf_record.get("LastModifiedDate")) or now,
    }
