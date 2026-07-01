"""
Genesys Cloud connector — mock implementation.

Interactions share contactEmail with Salesforce contacts to prove the
cross-source join (FR-5, acceptance criterion 4).

Real implementation: swap transport to Genesys Cloud REST API
(OAuth2 client_credentials, /api/v2/conversations).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from data_broker.connectors.base import DeleteResult, Page, Subscription

logger = logging.getLogger(__name__)

# Genesys fixture interactions (shaped like real Genesys Conversation API payloads)
# contactEmail matches Salesforce contacts alice.johansson@acme-corp.com and bob.ramirez@techco.io
_GEN_INTERACTIONS: list[dict[str, Any]] = [
    {
        "id": "conv-genesys-0001",
        "startTime": "2024-06-01T09:00:00.000Z",
        "endTime": "2024-06-01T09:12:30.000Z",
        "mediaType": "voice",
        "direction": "inbound",
        "contactEmail": "alice.johansson@acme-corp.com",
        "recordingUrl": "https://recordings.genesys.example.com/conversation/conv-0001/voice",
        "participants": [
            {"role": "customer", "name": "Alice Johansson"},
            {"role": "agent", "name": "Support Agent"},
        ],
    },
    {
        "id": "conv-genesys-0002",
        "startTime": "2024-06-02T14:30:00.000Z",
        "endTime": "2024-06-02T14:45:00.000Z",
        "mediaType": "chat",
        "direction": "outbound",
        "contactEmail": "bob.ramirez@techco.io",
        "recordingUrl": "https://recordings.genesys.example.com/conversation/conv-0002/chat",
        "participants": [
            {"role": "customer", "name": "Bob Ramirez"},
            {"role": "agent", "name": "Support Agent"},
        ],
    },
    {
        "id": "conv-genesys-0003",
        "startTime": "2024-06-03T10:00:00.000Z",
        "endTime": "2024-06-03T10:20:00.000Z",
        "mediaType": "voice",
        "direction": "inbound",
        "contactEmail": "alice.johansson@acme-corp.com",
        "recordingUrl": "https://recordings.genesys.example.com/conversation/conv-0003/voice",
        "participants": [
            {"role": "customer", "name": "Alice Johansson"},
            {"role": "agent", "name": "Support Agent"},
        ],
    },
]


class GenesysMockConnector:
    """Mock Genesys Cloud Runtime Layer connector."""

    source: str = "genesys"

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,
        since: datetime | None = None,
    ) -> Page:
        if resource == "conversations":
            items = list(_GEN_INTERACTIONS)
            if filter and "contactEmail" in filter:
                email = filter["contactEmail"]
                items = [i for i in items if i.get("contactEmail") == email]
            return Page(items=items, next_cursor=None)
        return Page(items=[], next_cursor=None)

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        if resource == "conversations":
            for i in _GEN_INTERACTIONS:
                if i["id"] == id:
                    return i
        return {}

    async def query(self, resource: str, native_query: str) -> Page:
        return Page(items=list(_GEN_INTERACTIONS), next_cursor=None)

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        return Subscription(
            subscription_id=str(uuid.uuid4()),
            resource=resource,
            events=events,
        )

    async def bulk_export(self, resource: str, filter: dict) -> str:
        return f"job:{uuid.uuid4()}"

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """B5: Mock deletion — log no-op."""
        logger.info("mock_delete source=genesys resource=%s id=%s", resource, external_id)
        return DeleteResult(source="genesys", resource=resource, external_id=external_id, ok=True, detail="mock_noop")
