"""
M365 / Microsoft Graph live connector — Entra client credentials flow.

Auth:  client_credentials via POST /oauth2/v2.0/token (Entra ID).
Transport: httpx directly against Graph v1.0 (avoids heavyweight msgraph-sdk dep for
           basic use; the optional 'msgraph-sdk' extra adds the typed SDK for richer
           Graph operations).
Creds: client_secret from SecretProvider keyed "m365:client_secret".
Config: tenant_id, client_id from SourceConnection or settings env fallbacks.

If credentials are missing, test_connection() returns ok=False with a clear
detail string; data methods raise RuntimeError.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from data_broker.config import Settings
from data_broker.connectors.base import DeleteResult, Page, Subscription

logger = logging.getLogger(__name__)

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"


class M365LiveConnector:
    """Live Microsoft 365 / Graph Runtime Layer connector."""

    source: str = "m365"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._access_token: str | None = None
        self._config: dict = self._load_config()

    def _load_config(self) -> dict:
        cfg: dict = {
            "tenant_id": self._settings.m365_tenant_id,
            "client_id": self._settings.m365_client_id,
        }
        try:
            from data_broker.database import get_session_factory
            from data_broker.models.db import SourceConnection

            factory = get_session_factory()
            with factory() as db:
                row = db.query(SourceConnection).filter_by(source="m365").first()
                if row and row.config_json:
                    cfg.update({k: v for k, v in row.config_json.items() if v})
        except Exception as exc:
            logger.debug("Could not load m365 SourceConnection config: %s", exc)
        return cfg

    def _get_provider(self):
        from data_broker.secrets.provider import get_secret_provider

        return get_secret_provider(self._settings)

    async def test_connection(self) -> tuple[bool, str]:
        """Fetch access_token via client_credentials; never raises."""
        try:
            import httpx

            provider = self._get_provider()
            client_secret = provider.get_secret("m365:client_secret")
            if not client_secret:
                return False, "missing credential: client_secret"

            tenant_id = self._config.get("tenant_id", "")
            client_id = self._config.get("client_id", "")

            missing = [k for k, v in {"tenant_id": tenant_id, "client_id": client_id}.items() if not v]
            if missing:
                return False, f"missing config: {', '.join(missing)}"

            async with httpx.AsyncClient(timeout=15) as http:
                resp = await http.post(
                    f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "grant_type": "client_credentials",
                        "scope": "https://graph.microsoft.com/.default",
                    },
                )
            if resp.status_code == 200:
                return True, "Client credentials auth successful — access_token obtained"
            return False, f"Auth failed HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            return False, f"Connection error: {exc}"

    async def _get_token(self) -> str:
        if self._access_token:
            return self._access_token

        import httpx

        provider = self._get_provider()
        client_secret = provider.get_secret("m365:client_secret")
        if not client_secret:
            raise RuntimeError(
                "missing credential: m365:client_secret — "
                "set it via Admin > Connections > M365"
            )

        tenant_id = self._config.get("tenant_id", "")
        client_id = self._config.get("client_id", "")

        if not all([tenant_id, client_id]):
            missing = [k for k, v in {"tenant_id": tenant_id, "client_id": client_id}.items() if not v]
            raise RuntimeError(f"missing config: {', '.join(missing)}")

        async with httpx.AsyncClient(timeout=15) as http:
            resp = await http.post(
                f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                    "scope": "https://graph.microsoft.com/.default",
                },
            )
        resp.raise_for_status()
        self._access_token = resp.json()["access_token"]
        return self._access_token

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,
        since: datetime | None = None,
    ) -> Page:
        import httpx

        token = await self._get_token()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

        if resource == "users":
            url = cursor or f"{_GRAPH_BASE}/users?$top=100"
            async with httpx.AsyncClient(timeout=15) as http:
                resp = await http.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            return Page(
                items=data.get("value", []),
                next_cursor=data.get("@odata.nextLink"),
            )
        elif resource == "messages":
            # Requires user context — app-only needs mailbox scope per user
            url = cursor or f"{_GRAPH_BASE}/users?$top=1"
            return Page(items=[], next_cursor=None)

        return Page(items=[], next_cursor=None)

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        import httpx

        token = await self._get_token()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

        if resource == "users":
            async with httpx.AsyncClient(timeout=15) as http:
                resp = await http.get(f"{_GRAPH_BASE}/users/{id}", headers=headers)
            resp.raise_for_status()
            return resp.json()
        return {}

    async def query(self, resource: str, native_query: str) -> Page:
        # native_query is OData $filter string
        import httpx

        token = await self._get_token()
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        url = f"{_GRAPH_BASE}/{resource}?$filter={native_query}&$top=100"
        async with httpx.AsyncClient(timeout=15) as http:
            resp = await http.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        return Page(items=data.get("value", []), next_cursor=data.get("@odata.nextLink"))

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        # Graph Change Notifications require a public HTTPS webhook endpoint; stub here.
        logger.warning("M365 live subscribe not yet implemented (requires Graph subscription registration)")
        return Subscription(subscription_id=str(uuid.uuid4()), resource=resource, events=events)

    async def bulk_export(self, resource: str, filter: dict) -> str:
        return f"graph-delta-job:{uuid.uuid4()}"

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """
        B5: M365 soft-delete via Graph API DELETE /v1.0/users/{id}.
        ADR-008 §5: soft-delete (30-day recycle bin in Entra).
        Best-effort — never raises.
        """
        import httpx

        try:
            token = await self._get_token()
            url = f"{_GRAPH_BASE}/users/{external_id}"
            async with httpx.AsyncClient(timeout=10) as http:
                resp = await http.delete(url, headers={"Authorization": f"Bearer {token}"})
            ok = resp.status_code in (204, 404)
            detail = f"HTTP {resp.status_code}"
            logger.info("m365_delete user=%s status=%s", external_id, resp.status_code)
            return DeleteResult(source="m365", resource=resource, external_id=external_id, ok=ok, detail=detail)
        except Exception as exc:
            logger.warning("m365_delete id=%s failed: %s", external_id, exc)
            return DeleteResult(source="m365", resource=resource, external_id=external_id, ok=False, detail=str(exc)[:200])
