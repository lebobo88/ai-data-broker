"""
Salesforce live connector — OAuth2 JWT Bearer flow.

Auth:  JWT Bearer (RS256) via POST /services/oauth2/token.
SDK:   simple-salesforce (lazy-imported; install with pip install 'data-broker[live]').
Creds: private_key from SecretProvider keyed "salesforce:private_key".
Config: instance_url, client_id, username from SourceConnection or settings env fallbacks.

If the SDK is not installed or credentials are missing, every data method raises
RuntimeError with a clear message; test_connection() returns ok=False and never
raises.  Mock mode is entirely unaffected.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from data_broker.config import Settings
from data_broker.connectors.base import DeleteResult, Page, Subscription

logger = logging.getLogger(__name__)


class SalesforceLiveConnector:
    """Live Salesforce Runtime Layer connector."""

    source: str = "salesforce"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._sf: Any = None  # lazy-initialized simple_salesforce.Salesforce
        self._config: dict = self._load_config()

    # ── Config loading ────────────────────────────────────────────────────────

    def _load_config(self) -> dict:
        """Load non-secret config from SourceConnection, fall back to settings."""
        cfg: dict = {
            "instance_url": self._settings.salesforce_instance_url,
            "client_id": self._settings.salesforce_client_id,
            "username": self._settings.salesforce_username,
        }
        try:
            from data_broker.database import get_session_factory
            from data_broker.models.db import SourceConnection

            factory = get_session_factory()
            with factory() as db:
                row = db.query(SourceConnection).filter_by(source="salesforce").first()
                if row and row.config_json:
                    cfg.update({k: v for k, v in row.config_json.items() if v})
        except Exception as exc:
            logger.debug("Could not load salesforce SourceConnection config: %s", exc)
        return cfg

    def _get_provider(self):
        from data_broker.secrets.provider import get_secret_provider

        return get_secret_provider(self._settings)

    # ── SDK client ────────────────────────────────────────────────────────────

    def _get_client(self) -> Any:
        if self._sf is not None:
            return self._sf

        try:
            from simple_salesforce import Salesforce
        except ImportError:
            raise RuntimeError(
                "SDK 'simple-salesforce' not installed. "
                "Run: pip install 'data-broker[live]'"
            )

        try:
            import time

            import jwt as _jwt
        except ImportError:
            raise RuntimeError(
                "SDK 'PyJWT' is required for Salesforce JWT Bearer auth. "
                "It is included in base dependencies."
            )

        provider = self._get_provider()
        private_key = provider.get_secret("salesforce:private_key")
        if not private_key:
            raise RuntimeError(
                "missing credential: salesforce:private_key — "
                "set it via Admin > Connections > Salesforce"
            )

        instance_url = self._config.get("instance_url", "")
        client_id = self._config.get("client_id", "")
        username = self._config.get("username", "")

        if not all([instance_url, client_id, username]):
            missing = [k for k, v in {"instance_url": instance_url, "client_id": client_id, "username": username}.items() if not v]
            raise RuntimeError(f"missing config: {', '.join(missing)}")

        payload = {
            "iss": client_id,
            "sub": username,
            "aud": "https://login.salesforce.com",
            "exp": int(time.time()) + 180,
        }
        assertion = _jwt.encode(payload, private_key, algorithm="RS256")

        import httpx

        resp = httpx.post(
            f"{instance_url.rstrip('/')}/services/oauth2/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
            timeout=15,
        )
        resp.raise_for_status()
        token_data = resp.json()
        access_token = token_data["access_token"]
        bound_instance = token_data.get("instance_url", instance_url)

        self._sf = Salesforce(instance_url=bound_instance, session_id=access_token)
        return self._sf

    # ── test_connection ───────────────────────────────────────────────────────

    async def test_connection(self) -> tuple[bool, str]:
        """Minimal auth/health call; never raises."""
        try:
            import time

            import httpx

            try:
                import jwt as _jwt
            except ImportError:
                return False, "SDK 'PyJWT' not installed (included in base deps)"

            provider = self._get_provider()
            private_key = provider.get_secret("salesforce:private_key")
            if not private_key:
                return False, "missing credential: private_key"

            instance_url = self._config.get("instance_url", "")
            client_id = self._config.get("client_id", "")
            username = self._config.get("username", "")

            missing = [k for k, v in {"instance_url": instance_url, "client_id": client_id, "username": username}.items() if not v]
            if missing:
                return False, f"missing config: {', '.join(missing)}"

            payload = {
                "iss": client_id,
                "sub": username,
                "aud": "https://login.salesforce.com",
                "exp": int(time.time()) + 180,
            }
            assertion = _jwt.encode(payload, private_key, algorithm="RS256")

            async with httpx.AsyncClient(timeout=15) as http:
                resp = await http.post(
                    f"{instance_url.rstrip('/')}/services/oauth2/token",
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                        "assertion": assertion,
                    },
                )
            if resp.status_code == 200:
                return True, "JWT Bearer auth successful — access_token obtained"
            return False, f"Auth failed HTTP {resp.status_code}: {resp.text[:200]}"
        except Exception as exc:
            return False, f"Connection error: {exc}"

    # ── SourceConnector interface ─────────────────────────────────────────────

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,
        since: datetime | None = None,
    ) -> Page:
        sf = self._get_client()
        since_clause = f" WHERE LastModifiedDate > {since.isoformat()}Z" if since else ""
        soql = f"SELECT Id,Name,FirstName,LastName,Email,MobilePhone,AccountId,CreatedDate,LastModifiedDate FROM {resource}{since_clause} LIMIT 200"
        if cursor:
            result = sf.query_more(cursor, identifier_is_url=False)
        else:
            result = sf.query(soql)
        items = result.get("records", [])
        next_cursor = result.get("nextRecordsUrl") or None
        return Page(items=items, next_cursor=next_cursor, total=result.get("totalSize"))

    async def get(self, resource: str, id: str) -> dict[str, Any]:
        sf = self._get_client()
        obj = getattr(sf, resource, None)
        if obj is None:
            return {}
        return dict(obj.get(id))

    async def query(self, resource: str, native_query: str) -> Page:
        sf = self._get_client()
        result = sf.query(native_query)
        return Page(items=result.get("records", []), next_cursor=result.get("nextRecordsUrl"), total=result.get("totalSize"))

    async def subscribe(self, resource: str, events: list[str], handler: Any) -> Subscription:  # type: ignore[valid-type]
        # Salesforce Pub/Sub API (gRPC) — stub; full implementation requires protobuf/grpc setup
        logger.warning("Salesforce live subscribe not yet implemented (requires Pub/Sub gRPC setup)")
        return Subscription(subscription_id=str(uuid.uuid4()), resource=resource, events=events)

    async def bulk_export(self, resource: str, filter: dict) -> str:
        self._get_client()  # ensures authentication before returning job handle
        return f"bulk2-job:{uuid.uuid4()}"

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """
        B5: Salesforce native deletion via REST DELETE sobjects/<resource>/<id>.
        ADR-008 §5: DELETE /services/data/vXX.0/sobjects/Contact/{id}
        Best-effort — never raises; caller audits failures.
        """
        try:
            sf = self._get_client()
            obj = getattr(sf, resource, None)
            if obj is None:
                return DeleteResult(source="salesforce", resource=resource, external_id=external_id, ok=False, detail=f"unknown_resource:{resource}")
            obj.delete(external_id)
            logger.info("salesforce_delete resource=%s id=%s ok", resource, external_id)
            return DeleteResult(source="salesforce", resource=resource, external_id=external_id, ok=True)
        except Exception as exc:
            logger.warning("salesforce_delete resource=%s id=%s failed: %s", resource, external_id, exc)
            return DeleteResult(source="salesforce", resource=resource, external_id=external_id, ok=False, detail=str(exc)[:200])
