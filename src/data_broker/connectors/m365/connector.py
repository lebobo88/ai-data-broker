"""
M365 / Microsoft Graph connector stub — proves extensibility (ADR-005).
Live implementation: Entra client_credentials, /v1.0/users, /v1.0/me/messages.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from data_broker.connectors.base import DeleteResult, Page, Subscription

logger = logging.getLogger(__name__)


class M365MockConnector:
    """M365 Graph Runtime Layer stub — returns empty pages."""

    source: str = "m365"

    async def list(self, resource: str, *, cursor=None, filter=None, since=None) -> Page:
        return Page(items=[], next_cursor=None)

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        return {}

    async def query(self, resource: str, native_query: str) -> Page:
        return Page(items=[], next_cursor=None)

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        return Subscription(subscription_id=str(uuid.uuid4()), resource=resource, events=events)

    async def bulk_export(self, resource: str, filter: dict) -> str:
        return f"job:{uuid.uuid4()}"

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """B5: Mock deletion — log no-op."""
        logger.info("mock_delete source=m365 resource=%s id=%s", resource, external_id)
        return DeleteResult(source="m365", resource=resource, external_id=external_id, ok=True, detail="mock_noop")
