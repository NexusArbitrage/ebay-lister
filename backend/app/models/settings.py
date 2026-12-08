"""Key/value application settings (thresholds, defaults, SEO rules).

Seeded from the plan's "Locked Configuration Decisions" so behaviour is tunable from the
Settings page without a code change.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, utcnow


class AppSetting(Base):
    """One namespaced setting (``listing.defaults``, ``vision.defaults``, ...)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(sa.JSON, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.String(255))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )
