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

#: ``app_settings`` key holding the two-way inventory sync policy (seeded by migration 0013).
SYNC_POLICY_KEY = "ebay.sync_policy"
SYNC_POLICY_DESCRIPTION = (
    "Two-way inventory sync policy: content drift handling, missing-listing grace and auto-end."
)
#: Minutes a missing listing stays flagged before auto-ending when nothing overrides it.
DEFAULT_MISSING_GRACE_MINUTES = 60
#: Upper bound for the grace window (30 days) — a hand-edited value cannot park a row forever.
MAX_MISSING_GRACE_MINUTES = 43_200


def default_sync_policy() -> dict[str, Any]:
    """A fresh copy of the seeded sync-policy document."""
    return {
        "auto_pull_content": False,
        "auto_end_missing": True,
        "missing_grace_minutes": DEFAULT_MISSING_GRACE_MINUTES,
    }


def _as_bool(value: Any, default: bool) -> bool:
    """Accept real JSON booleans plus the obvious string/number spellings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def normalise_sync_policy(
    raw: Any, *, fallback_grace_minutes: int | None = None
) -> dict[str, Any]:
    """Merge a stored document over the defaults, clamping the grace window.

    ``missing_grace_minutes`` falls back to ``fallback_grace_minutes`` (the
    ``EBAY_SYNC_MISSING_GRACE_MINUTES`` setting) when the stored value is absent or unusable,
    so an existing install keeps its env default until the owner saves the card.
    """
    stored = raw if isinstance(raw, dict) else {}
    fallback = (
        int(fallback_grace_minutes)
        if isinstance(fallback_grace_minutes, (int, float)) and int(fallback_grace_minutes) >= 0
        else DEFAULT_MISSING_GRACE_MINUTES
    )
    grace_raw = stored.get("missing_grace_minutes")
    try:
        grace = int(grace_raw) if grace_raw is not None else fallback
    except (TypeError, ValueError):
        grace = fallback
    if grace < 0:
        grace = fallback
    grace = min(grace, MAX_MISSING_GRACE_MINUTES)
    return {
        "auto_pull_content": _as_bool(stored.get("auto_pull_content"), False),
        "auto_end_missing": _as_bool(stored.get("auto_end_missing"), True),
        "missing_grace_minutes": grace,
    }


def sync_policy(db: Session, *, fallback_grace_minutes: int | None = None) -> dict[str, Any]:
    """The effective sync policy (one row read, 0 eBay calls)."""
    return normalise_sync_policy(
        get_value(db, SYNC_POLICY_KEY, default_sync_policy()),
        fallback_grace_minutes=fallback_grace_minutes,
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
    "DEFAULT_MISSING_GRACE_MINUTES",
    "MAX_MISSING_GRACE_MINUTES",
    "SEO_RULES_DESCRIPTION",
    "SYNC_POLICY_DESCRIPTION",
    "SYNC_POLICY_KEY",
    "default_sync_policy",
    "ensure_seo_rules",
    "get_setting",
    "get_value",
    "list_settings",
    "normalise_sync_policy",
    "seo_rules",
    "set_value",
    "sync_policy",
    "update_value",
]
