"""
Jira Cloud live connector — email + API token (Basic auth).

Auth:  Basic auth: base64(email:api_token) per Atlassian docs.
SDK:   atlassian-python-api (lazy-imported; install with pip install 'data-broker[live]').
Creds: api_token from SecretProvider keyed "jira:api_token".
Config: base_url, email from SourceConnection or settings env fallbacks.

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


class JiraLiveConnector:
    """Live Jira Cloud Runtime Layer connector."""

    source: str = "jira"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: Any = None
        self._config: dict = self._load_config()

    def _load_config(self) -> dict:
        cfg: dict = {
            "base_url": self._settings.jira_base_url,
            "email": self._settings.jira_email,
        }
        try:
            from data_broker.database import get_session_factory
            from data_broker.models.db import SourceConnection

            factory = get_session_factory()
            with factory() as db:
                row = db.query(SourceConnection).filter_by(source="jira").first()
                if row and row.config_json:
                    cfg.update({k: v for k, v in row.config_json.items() if v})
        except Exception as exc:
            logger.debug("Could not load jira SourceConnection config: %s", exc)
        return cfg

    def _get_provider(self):
        from data_broker.secrets.provider import get_secret_provider

        return get_secret_provider(self._settings)

    async def test_connection(self) -> tuple[bool, str]:
        """GET /rest/api/3/myself — minimal auth check; never raises."""
        try:
            import httpx

            provider = self._get_provider()
            api_token = provider.get_secret("jira:api_token")
            if not api_token:
                return False, "missing credential: api_token"

            base_url = self._config.get("base_url", "")
            email = self._config.get("email", "")

            missing = [k for k, v in {"base_url": base_url, "email": email}.items() if not v]
            if missing:
                return False, f"missing config: {', '.join(missing)}"

            credentials = base64.b64encode(f"{email}:{api_token}".encode()).decode()
            async with httpx.AsyncClient(timeout=15) as http:
                resp = await http.get(
                    f"{base_url.rstrip('/')}/rest/api/3/myself",
                    headers={
                        "Authorization": f"Basic {credentials}",
                        "Accept": "application/json",
                    },
                )
            if resp.status_code == 200:
                data = resp.json()
                display = data.get("displayName", email)
                return True, f"Authenticated as {display}"
            return False, f"Auth failed HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            return False, f"Connection error: {exc}"

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client

        try:
            from atlassian import Jira
        except ImportError:
            raise RuntimeError(
                "SDK 'atlassian-python-api' not installed. "
                "Run: pip install 'data-broker[live]'"
            )

        provider = self._get_provider()
        api_token = provider.get_secret("jira:api_token")
        if not api_token:
            raise RuntimeError(
                "missing credential: jira:api_token — "
                "set it via Admin > Connections > Jira"
            )

        base_url = self._config.get("base_url", "")
        email = self._config.get("email", "")

        if not all([base_url, email]):
            missing = [k for k, v in {"base_url": base_url, "email": email}.items() if not v]
            raise RuntimeError(f"missing config: {', '.join(missing)}")

        self._client = Jira(url=base_url, username=email, password=api_token, cloud=True)
        return self._client

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,
        since: datetime | None = None,
    ) -> Page:
        client = self._get_client()
        start = int(cursor) if cursor else 0
        if resource in ("Issue", "issues"):
            jql = "ORDER BY updated DESC"
            if since:
                jql = f"updated >= '{since.strftime('%Y-%m-%d %H:%M')}' ORDER BY updated DESC"
            result = client.jql(jql, start=start, limit=50)
            items = result.get("issues", [])
            total = result.get("total", 0)
            next_start = start + len(items)
            next_cursor = str(next_start) if next_start < total else None
            return Page(items=items, next_cursor=next_cursor, total=total)
        elif resource in ("User", "users"):
            items = client.get_all_users()
            return Page(items=items, next_cursor=None)
        return Page(items=[], next_cursor=None)

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        client = self._get_client()
        if resource in ("Issue", "issues"):
            return client.issue(id)
        return {}

    async def query(self, resource: str, native_query: str) -> Page:
        client = self._get_client()
        result = client.jql(native_query, limit=50)
        return Page(items=result.get("issues", []), next_cursor=None, total=result.get("total"))

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        # Jira dynamic webhooks require a public HTTPS endpoint; stub here.
        logger.warning("Jira live subscribe not yet implemented (requires webhook registration)")
        return Subscription(subscription_id=str(uuid.uuid4()), resource=resource, events=events)

    async def bulk_export(self, resource: str, filter: dict) -> str:
        return f"jira-export-job:{uuid.uuid4()}"

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """
        B5: Jira anonymize (GDPR-safe; Jira Cloud doesn't full-delete users).
        ADR-008 §5: POST /rest/api/3/user/anonymization
        Best-effort — never raises.
        """
        try:
            import httpx
            provider = self._get_provider()
            api_token = provider.get_secret("jira:api_token")
            base_url = self._config.get("base_url", "").rstrip("/")
            email = self._config.get("email", "")
            if not all([base_url, email, api_token]):
                return DeleteResult(source="jira", resource=resource, external_id=external_id, ok=False, detail="missing_config")
            creds = base64.b64encode(f"{email}:{api_token}".encode()).decode()
            async with httpx.AsyncClient(timeout=10) as http:
                resp = await http.post(
                    f"{base_url}/rest/api/3/user/anonymization",
                    headers={"Authorization": f"Basic {creds}", "Content-Type": "application/json"},
                    json={"userKey": external_id},
                )
            ok = resp.status_code in (200, 202, 204)
            detail = f"HTTP {resp.status_code}"
            logger.info("jira_delete user=%s status=%s", external_id, resp.status_code)
            return DeleteResult(source="jira", resource=resource, external_id=external_id, ok=ok, detail=detail)
        except Exception as exc:
            logger.warning("jira_delete id=%s failed: %s", external_id, exc)
            return DeleteResult(source="jira", resource=resource, external_id=external_id, ok=False, detail=str(exc)[:200])
