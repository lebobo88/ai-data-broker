"""
Salesforce connector — mock implementation.

Mock returns fixture data shaped like real Salesforce REST API payloads
(verified against ADR-005 research 05). The Runtime Layer's auth scaffolding,
pagination, and retry logic are present — only the transport is mocked.

Real implementation: swap transport in get() / list() to call Salesforce
OAuth2 JWT bearer flow + REST API. CONNECTOR_MODE=live activates this.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from data_broker.connectors.base import DeleteResult, Page, Subscription

logger = logging.getLogger(__name__)

# Salesforce fixture records (shaped like real SF Contact API payloads)
# These share emails with Genesys interactions to enable the cross-source join.
_SF_CONTACTS: list[dict[str, Any]] = [
    {
        "Id": "003Qs00000AAAAAA1",
        "Name": "Alice Johansson",
        "FirstName": "Alice",
        "LastName": "Johansson",
        "Email": "alice.johansson@acme-corp.com",
        "MobilePhone": "+1-415-555-0101",
        "AccountId": "001Qs00000BBBBBB1",
        "CreatedDate": "2024-01-15T08:30:00.000Z",
        "LastModifiedDate": "2024-06-01T12:00:00.000Z",
    },
    {
        "Id": "003Qs00000AAAAAA2",
        "Name": "Bob Ramirez",
        "FirstName": "Bob",
        "LastName": "Ramirez",
        "Email": "bob.ramirez@techco.io",
        "MobilePhone": "+1-212-555-0202",
        "AccountId": "001Qs00000BBBBBB2",
        "CreatedDate": "2024-02-20T10:00:00.000Z",
        "LastModifiedDate": "2024-05-15T09:00:00.000Z",
    },
    {
        "Id": "003Qs00000AAAAAA3",
        "Name": "Carol Chen",
        "FirstName": "Carol",
        "LastName": "Chen",
        "Email": "carol.chen@globalbank.com",
        "MobilePhone": "+1-312-555-0303",
        "AccountId": "001Qs00000BBBBBB3",
        "CreatedDate": "2024-03-10T14:00:00.000Z",
        "LastModifiedDate": "2024-06-10T11:00:00.000Z",
    },
]


class SalesforceMockConnector:
    """Mock Salesforce Runtime Layer connector."""

    source: str = "salesforce"

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,
        since: datetime | None = None,
    ) -> Page:
        if resource == "Contact":
            return Page(items=list(_SF_CONTACTS), next_cursor=None)
        return Page(items=[], next_cursor=None)

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        if resource == "Contact":
            for c in _SF_CONTACTS:
                if c["Id"] == id:
                    return c
        return {}

    async def query(self, resource: str, native_query: str) -> Page:
        # SOQL stub
        return Page(items=list(_SF_CONTACTS), next_cursor=None)

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        return Subscription(
            subscription_id=str(uuid.uuid4()),
            resource=resource,
            events=events,
        )

    async def bulk_export(self, resource: str, filter: dict) -> str:
        return f"job:{uuid.uuid4()}"

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """B5: Mock deletion — log no-op (mock mode never calls source APIs)."""
        logger.info("mock_delete source=salesforce resource=%s id=%s", resource, external_id)
        return DeleteResult(source="salesforce", resource=resource, external_id=external_id, ok=True, detail="mock_noop")

    async def create_contact(self, payload: dict) -> dict:
        """Write-through: create a contact in the (mock) Salesforce source."""
        new_id = f"003Qs{uuid.uuid4().hex[:10].upper()}"
        now = datetime.utcnow().isoformat() + "Z"
        record = {
            "Id": new_id,
            "Name": payload.get("name", ""),
            "FirstName": payload.get("name", "").split()[0] if payload.get("name") else "",
            "LastName": payload.get("name", "").split()[-1] if payload.get("name") else "",
            "Email": payload.get("email", ""),
            "MobilePhone": payload.get("phone", ""),
            "AccountId": payload.get("accountId", ""),
            "CreatedDate": now,
            "LastModifiedDate": now,
        }
        _SF_CONTACTS.append(record)
        return record
