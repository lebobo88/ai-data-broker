"""
Genesys Cloud live connector — OAuth2 Client Credentials flow.

Auth:  client_credentials via POST https://login.{region}.mypurecloud.com/oauth/token.
SDK:   PureCloudPlatformClientV2 (lazy-imported; install with pip install 'data-broker[live]').
Creds: client_secret from SecretProvider keyed "genesys:client_secret".
Config: region, client_id from SourceConnection or settings env fallbacks.

If the SDK is not installed or credentials are missing, test_connection() returns
ok=False with a clear detail string; data methods raise RuntimeError.
"""
from __future__ import annotations

import base64
import logging
import uuid
from datetime import datetime
from typing import Any

from data_broker.config import Settings
from data_broker.connectors.base import DeleteResult, Page, Subscription

logger = logging.getLogger(__name__)


class GenesysLiveConnector:
    """Live Genesys Cloud Runtime Layer connector."""

    source: str = "genesys"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._access_token: str | None = None
        self._config: dict = self._load_config()

    def _load_config(self) -> dict:
        cfg: dict = {
            "region": self._settings.genesys_region,
            "client_id": self._settings.genesys_client_id,
        }
        try:
            from data_broker.database import get_session_factory
            from data_broker.models.db import SourceConnection

            factory = get_session_factory()
            with factory() as db:
                row = db.query(SourceConnection).filter_by(source="genesys").first()
                if row and row.config_json:
                    cfg.update({k: v for k, v in row.config_json.items() if v})
        except Exception as exc:
            logger.debug("Could not load genesys SourceConnection config: %s", exc)
        return cfg

    def _get_provider(self):
        from data_broker.secrets.provider import get_secret_provider

        return get_secret_provider(self._settings)

    async def test_connection(self) -> tuple[bool, str]:
        """Client credentials auth check; never raises."""
        try:
            import httpx

            provider = self._get_provider()
            client_secret = provider.get_secret("genesys:client_secret")
            if not client_secret:
                return False, "missing credential: client_secret"

            region = self._config.get("region", "usw2") or "usw2"
            client_id = self._config.get("client_id", "")
            if not client_id:
                return False, "missing config: client_id"

            credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
            async with httpx.AsyncClient(timeout=15) as http:
                resp = await http.post(
                    f"https://login.{region}.mypurecloud.com/oauth/token",
                    headers={
                        "Authorization": f"Basic {credentials}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    data={"grant_type": "client_credentials"},
                )
            if resp.status_code == 200:
                return True, "Client credentials auth successful — access_token obtained"
            return False, f"Auth failed HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            return False, f"Connection error: {exc}"

    def _get_token(self) -> str:
        """Synchronous token fetch for use in sync SDK calls."""
        import httpx

        provider = self._get_provider()
        client_secret = provider.get_secret("genesys:client_secret")
        if not client_secret:
            raise RuntimeError("missing credential: genesys:client_secret")

        region = self._config.get("region", "usw2") or "usw2"
        client_id = self._config.get("client_id", "")
        if not client_id:
            raise RuntimeError("missing config: client_id")

        credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        resp = httpx.post(
            f"https://login.{region}.mypurecloud.com/oauth/token",
            headers={
                "Authorization": f"Basic {credentials}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={"grant_type": "client_credentials"},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()["access_token"]

    def _get_client(self):
        try:
            import PureCloudPlatformClientV2 as _gc  # noqa: N813
        except ImportError:
            raise RuntimeError(
                "SDK 'PureCloudPlatformClientV2' not installed. "
                "Run: pip install 'data-broker[live]'"
            )
        if self._access_token is None:
            self._access_token = self._get_token()

        region = self._config.get("region", "usw2") or "usw2"
        _gc.configuration.host = f"https://api.{region}.mypurecloud.com"
        _gc.configuration.access_token = self._access_token
        return _gc

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,
        since: datetime | None = None,
    ) -> Page:
        _gc = self._get_client()
        if resource == "conversations":
            api = _gc.ConversationsApi()
            result = api.get_conversations()
            items = [c.to_dict() for c in (result.entities or [])]
            return Page(items=items, next_cursor=None, total=result.total)
        elif resource == "users":
            api = _gc.UsersApi()
            result = api.get_users()
            items = [u.to_dict() for u in (result.entities or [])]
            return Page(items=items, next_cursor=None)
        return Page(items=[], next_cursor=None)

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        _gc = self._get_client()
        if resource == "conversations":
            api = _gc.ConversationsApi()
            return api.get_conversation(id).to_dict()
        return {}

    async def query(self, resource: str, native_query: str) -> Page:
        return await self.list(resource)

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        # Genesys Notification Channels API (WebSocket) — stub
        logger.warning("Genesys live subscribe not yet implemented (requires WebSocket setup)")
        return Subscription(subscription_id=str(uuid.uuid4()), resource=resource, events=events)

    async def bulk_export(self, resource: str, filter: dict) -> str:
        return f"genesys-analytics-job:{uuid.uuid4()}"

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """
        B5: Genesys native deletion.
        ADR-008 §5: DELETE /api/v2/externalcontacts/contacts/{id}
        Best-effort — never raises.
        """
        try:
            import httpx
            token = self._get_token()
            region = self._config.get("region", "usw2") or "usw2"
            url = f"https://api.{region}.mypurecloud.com/api/v2/externalcontacts/contacts/{external_id}"
            async with httpx.AsyncClient(timeout=10) as http:
                resp = await http.delete(url, headers={"Authorization": f"Bearer {token}"})
            ok = resp.status_code in (200, 204, 404)  # 404 = already gone = acceptable
            detail = f"HTTP {resp.status_code}"
            logger.info("genesys_delete id=%s status=%s", external_id, resp.status_code)
            return DeleteResult(source="genesys", resource=resource, external_id=external_id, ok=ok, detail=detail)
        except Exception as exc:
            logger.warning("genesys_delete id=%s failed: %s", external_id, exc)
            return DeleteResult(source="genesys", resource=resource, external_id=external_id, ok=False, detail=str(exc)[:200])
