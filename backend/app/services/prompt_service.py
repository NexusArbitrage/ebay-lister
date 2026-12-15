"""Seeding and selection of the versioned ``prompt_templates`` rows.

The *text* of the built-in prompt lives in :mod:`app.services.vision.prompts`; this module
only persists it, so swapping a prompt is a data change (edit the row, activate it) rather
than a deploy. Every function is idempotent — the startup hook and
``python scripts/seed_prompt.py`` can both run without side effects.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.models.ai import PromptTemplate
from app.services import settings_service
from app.services.vision.prompts import (
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    TEMPLATE_NAME,
    USER_PROMPT_TEMPLATE,
    build_response_schema,
)

logger = get_logger("prompts")


def list_templates(db: Session) -> list[PromptTemplate]:
    """All templates, ordered so the active one is easy to spot."""
    return list(
        db.scalars(
            select(PromptTemplate).order_by(
                PromptTemplate.is_active.desc(), PromptTemplate.name, PromptTemplate.version
            )
        )
    )


def get_template(db: Session, template_id: int) -> PromptTemplate:
    template = db.get(PromptTemplate, template_id)
    if template is None:
        raise NotFoundError(
            f"Prompt template {template_id} does not exist.",
            details={"template_id": template_id},
        )
    return template


def active_template(db: Session) -> PromptTemplate | None:
    """The single active template (newest wins if data ever drifts)."""
    return db.scalar(
        select(PromptTemplate)
        .where(PromptTemplate.is_active.is_(True))
        .order_by(PromptTemplate.id.desc())
        .limit(1)
    )


def seed_default_template(db: Session) -> PromptTemplate:
    """Insert the built-in prompt when absent and make sure something is active.

    A newly seeded version (``PROMPT_VERSION``) becomes the active row and the older rows
    stay in the table, inactive, so a rollback is one ``activate`` call away. An existing
    row is never overwritten: a hand-edited template survives a deploy, and a manual
    rollback to an older version is not undone on the next startup.
    """
    template = db.scalar(
        select(PromptTemplate).where(
            PromptTemplate.name == TEMPLATE_NAME,
            PromptTemplate.version == PROMPT_VERSION,
        )
    )
    if template is None:
        template = PromptTemplate(
            name=TEMPLATE_NAME,
            version=PROMPT_VERSION,
            provider="gemini",
            model=None,
            system_prompt=SYSTEM_PROMPT,
            user_prompt_template=USER_PROMPT_TEMPLATE,
            response_schema=build_response_schema(),
            is_active=True,
        )
        for other in db.scalars(select(PromptTemplate).where(PromptTemplate.is_active.is_(True))):
            other.is_active = False
        db.add(template)
        db.flush()
        logger.info(
            "Seeded prompt template %s (%s) as the active version", TEMPLATE_NAME, PROMPT_VERSION
        )
        return template

    if active_template(db) is None:
        # A database seeded by Step 1 has the row but nothing active; adopt it.
        template.is_active = True
        db.flush()
    return template


def activate_template(db: Session, template_id: int) -> PromptTemplate:
    """Make one template the active one (deactivating the rest)."""
    template = get_template(db, template_id)
    for other in db.scalars(select(PromptTemplate).where(PromptTemplate.is_active.is_(True))):
        if other.id != template.id:
            other.is_active = False
    template.is_active = True
    db.flush()
    logger.info("Prompt template %s is now active", template_id)
    return template


def ensure_seeded(db: Session) -> None:
    """Idempotent startup seed: the SEO rules row and the default prompt template."""
    settings_service.ensure_seo_rules(db)
    seed_default_template(db)


__all__ = [
    "activate_template",
    "active_template",
    "ensure_seeded",
    "get_template",
    "list_templates",
    "seed_default_template",
]
