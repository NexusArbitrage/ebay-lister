"""Shared API dependencies."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.base import get_db

#: Request-scoped SQLAlchemy session.
DbSession = Annotated[Session, Depends(get_db)]


def settings_dependency() -> Settings:
    """Injectable settings (overridable in tests via ``app.dependency_overrides``)."""
    return get_settings()


SettingsDep = Annotated[Settings, Depends(settings_dependency)]

__all__ = ["DbSession", "SettingsDep", "settings_dependency"]
