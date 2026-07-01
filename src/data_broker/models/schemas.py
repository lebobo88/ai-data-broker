"""
Pydantic v2 API schemas — matches specs/openapi.yaml.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ErrorResponse(BaseModel):
    error: str
    detail: str = ""


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    scope: str


class Lineage(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    connector_version: str = Field(alias="connectorVersion", default="")
    normalization_version: str = Field(alias="normalizationVersion", default="")
    ingested_at: datetime | None = Field(alias="ingestedAt", default=None)
    source_record_id: str | None = Field(alias="sourceRecordId", default=None)


class BrokerContact(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    source: str
    external_ids: dict[str, str] = Field(default_factory=dict, alias="externalIds")
    schema_version: int = Field(default=1, alias="schemaVersion")
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    account_id: str | None = Field(default=None, alias="accountId")
    extensions: dict[str, Any] = Field(default_factory=dict)
    pii_tags: dict[str, Any] = Field(default_factory=dict, alias="piiTags")
    lineage: Lineage | None = None
    created_at: datetime | None = Field(default=None, alias="createdAt")
    updated_at: datetime | None = Field(default=None, alias="updatedAt")


class ContactWrite(BaseModel):
    name: str
    email: str
    phone: str | None = None
    account_id: str | None = Field(default=None, alias="accountId")
    extensions: dict[str, Any] = Field(default_factory=dict)


class ContactPage(BaseModel):
    items: list[BrokerContact]
    next_cursor: str | None = Field(default=None, alias="nextCursor")


class BrokerInteraction(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    source: str
    external_ids: dict[str, str] = Field(default_factory=dict, alias="externalIds")
    contact_email: str | None = Field(default=None, alias="contactEmail")
    channel: str | None = None
    direction: str | None = None
    started_at: datetime | None = Field(default=None, alias="startedAt")
    recording_url: str | None = Field(default=None, alias="recordingUrl")
    extensions: dict[str, Any] = Field(default_factory=dict)
    lineage: Lineage | None = None


class InteractionPage(BaseModel):
    items: list[BrokerInteraction]
    next_cursor: str | None = Field(default=None, alias="nextCursor")


class RopaEntry(BaseModel):
    entity: str
    source: str
    field_path: str = Field(alias="fieldPath")
    pii_type: str = Field(alias="piiType")
    sensitivity_tier: str = Field(alias="sensitivityTier")
    lawful_basis: str = Field(alias="lawfulBasis")
    retention: str


class AuditEntry(BaseModel):
    ts: datetime
    actor: str
    action: str
    decision: str
    entity: str | None = None
    fields: list[str] = Field(default_factory=list)
    reason: str | None = None
