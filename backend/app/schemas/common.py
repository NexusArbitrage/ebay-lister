"""Shared schema building blocks."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, TypeAlias

from pydantic import AfterValidator


def _as_utc(value: datetime) -> datetime:
    """Treat naive timestamps as UTC so JSON always carries an explicit offset."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


#: Timestamp that serialises as ``2026-08-12T09:30:00Z`` (plan D15: store UTC, render
#: local in the browser). SQLite has no timezone type, so rows come back naive.
UtcDatetime: TypeAlias = Annotated[datetime, AfterValidator(_as_utc)]

__all__ = ["UtcDatetime"]
