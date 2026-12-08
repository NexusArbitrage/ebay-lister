"""Settings schemas (PLAN.md §4.8): ``app_settings`` rows and the R2 health check."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import UtcDatetime


class SettingRead(BaseModel):
    """One ``app_settings`` row as the Settings page renders it."""

    model_config = ConfigDict(from_attributes=True)

    key: str
    value: Any
    description: str | None = None
    updated_at: UtcDatetime | None = None


class SettingsListResponse(BaseModel):
    """Every setting, ordered by key."""

    items: list[SettingRead] = Field(default_factory=list)


class SettingUpdate(BaseModel):
    """Body for ``PUT /api/v1/settings/{key}``; the value must be a JSON object."""

    model_config = ConfigDict(extra="forbid")

    value: dict[str, Any]


class StorageTestResponse(BaseModel):
    """Result of ``POST /api/v1/settings/storage/test`` (put → head → delete)."""

    ok: bool
    backend: str
    key: str
    url: str | None = None
    error: str | None = None
    error_code: str | None = None
    latency_ms: int = 0
