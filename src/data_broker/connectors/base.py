"""
Connector abstraction — ADR-005.

Two-layer split:
  Runtime Layer   — infrastructure: auth lifecycle, pagination, retry, circuit breaker
  Normalization Layer — business logic: source→canonical field mapping, PII hand-off

SourceConnector Protocol is the Runtime Layer interface.
Normalizers are separate classes in each connector package.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable


@dataclass
class Page:
    """Opaque paginated result — cursor is source-agnostic (ADR-005)."""
    items: list[dict[str, Any]]
    next_cursor: str | None = None
    total: int | None = None


@dataclass
class Subscription:
    subscription_id: str
    resource: str
    events: list[str]


@dataclass
class DeleteResult:
    """Result of a source-native deletion call (B5 erasure propagation)."""
    source: str
    resource: str
    external_id: str
    ok: bool
    detail: str = ""


@runtime_checkable
class SourceConnector(Protocol):
    """
    Runtime Layer interface — all source connectors implement this.
    Mock and live implementations are swapped by config (FR-11).
    """
    source: str  # salesforce | genesys | jira | m365

    async def list(
        self,
        resource: str,
        *,
        cursor: str | None = None,
        filter: dict | None = None,
        since: datetime | None = None,
    ) -> Page: ...

    async def get(self, resource: str, id: str) -> dict[str, Any]: ...

    async def query(self, resource: str, native_query: str) -> Page: ...

    async def subscribe(
        self,
        resource: str,
        events: list[str],  # type: ignore[valid-type]
        handler: Any,
    ) -> Subscription: ...

    async def bulk_export(self, resource: str, filter: dict) -> str: ...

    async def delete(self, resource: str, external_id: str) -> DeleteResult:
        """
        B5 — Source-native deletion (best-effort erasure propagation).
        Live connectors call the source deletion API (ADR-008 §5 / ADR-004 §erasure).
        Mock connectors log and return ok=True (no-op).
        Failure must NOT propagate — callers catch and audit.
        """
        ...
