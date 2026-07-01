"""
Genesys Cloud → BrokerInteraction normalization layer.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

CONNECTOR_VERSION = "1.0.0"
NORMALIZATION_VERSION = "1.0.0"

_CHANNEL_MAP = {
    "voice": "voice",
    "chat": "chat",
    "email": "email",
    "callback": "callback",
}


def normalize_interaction(gen_record: dict[str, Any]) -> dict[str, Any]:
    """
    Map a Genesys Conversation payload to the canonical BrokerInteraction shape.
    PII fields (contactEmail, recordingUrl) are left plaintext; pipeline encrypts them.
    """
    now = datetime.utcnow()
    gen_id = gen_record.get("id", "")

    def _parse_dt(s: str | None) -> datetime | None:
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.rstrip("Z").replace(".000", ""))
        except ValueError:
            return None

    media_type = gen_record.get("mediaType", "")
    channel = _CHANNEL_MAP.get(media_type, media_type)
    direction = gen_record.get("direction", "inbound")

    return {
        "source": "genesys",
        "external_ids": {"genesys": gen_id},
        # PII T2 — pipeline encrypts these
        "contactEmail": gen_record.get("contactEmail") or "",
        "recordingUrl": gen_record.get("recordingUrl") or "",
        # Non-PII
        "channel": channel,
        "direction": direction,
        "started_at": _parse_dt(gen_record.get("startTime")) or now,
        "extensions": {
            "end_time": gen_record.get("endTime"),
            "participants": gen_record.get("participants", []),
        },
        "lineage": {
            "connectorVersion": CONNECTOR_VERSION,
            "normalizationVersion": NORMALIZATION_VERSION,
            "ingestedAt": now.isoformat(),
            "sourceRecordId": gen_id,
        },
    }
