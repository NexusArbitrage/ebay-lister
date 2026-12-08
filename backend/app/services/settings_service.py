"""Read/write access to ``app_settings`` — the tunables behind the Settings page.

Step 4 is the first consumer of the table (``listing.seo_rules``). The helpers here keep
call sites to one line and make the "merge stored value over the defaults" rule
(:func:`normalise_seo_rules`) live in exactly one place.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.settings import AppSetting
from app.services.vision.prompts import DEFAULT_SEO_RULES, SEO_RULES_KEY, normalise_seo_rules

logger = get_logger("settings")

SEO_RULES_DESCRIPTION = (
    "Structured SEO constraints rendered into the vision prompt and enforced afterwards."
)


def list_settings(db: Session) -> list[AppSetting]:
    """Every setting, ordered by key (the Settings page renders them as a table)."""
    return list(db.scalars(select(AppSetting).order_by(AppSetting.key)))


def get_setting(db: Session, key: str) -> AppSetting | None:
    return db.get(AppSetting, key)


def get_value(db: Session, key: str, default: Any = None) -> Any:
    """Stored JSON value for ``key``, or ``default`` when the row is missing/empty."""
    setting = db.get(AppSetting, key)
    if setting is None or setting.value is None:
        return default
    return setting.value


def set_value(db: Session, key: str, value: Any, *, description: str | None = None) -> AppSetting:
    """Insert or update ``key`` (does not commit — the caller owns the transaction)."""
    setting = db.get(AppSetting, key)
    if setting is None:
        setting = AppSetting(key=key, value=value, description=description)
        db.add(setting)
    else:
        setting.value = value
        if description is not None:
            setting.description = description
    db.flush()
    return setting


def update_value(db: Session, key: str, value: Any) -> AppSetting:
    """Replace the value of an *existing* setting; unknown keys are a 404, not a new row."""
    setting = db.get(AppSetting, key)
    if setting is None:
        raise NotFoundError(f"Unknown setting {key!r}.", details={"key": key})
    setting.value = value
    setting.updated_at = utcnow()
    db.flush()
    logger.info("Setting %s updated", key)
    return setting


def ensure_seo_rules(db: Session) -> AppSetting:
    """Seed ``listing.seo_rules`` when it is missing — never clobber an edited value."""
    setting = db.get(AppSetting, SEO_RULES_KEY)
    if setting is not None and isinstance(setting.value, dict) and setting.value:
        return setting
    logger.info("Seeding %s with the default rule set", SEO_RULES_KEY)
    return set_value(db, SEO_RULES_KEY, dict(DEFAULT_SEO_RULES), description=SEO_RULES_DESCRIPTION)


def seo_rules(db: Session) -> dict[str, Any]:
    """The effective rule set: stored values merged over :data:`DEFAULT_SEO_RULES`."""
    return normalise_seo_rules(get_value(db, SEO_RULES_KEY))


__all__ = [
    "SEO_RULES_DESCRIPTION",
    "ensure_seo_rules",
    "get_setting",
    "get_value",
    "list_settings",
    "seo_rules",
    "set_value",
    "update_value",
]
