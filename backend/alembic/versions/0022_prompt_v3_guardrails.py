"""Prompt v3 guardrails: add accessory-title and server-RAM flags to listing.seo_rules

Prompt v3 adds two deterministic copy guardrails whose switches live in the same
``listing.seo_rules`` JSON document as the Step 4 rules:

* ``forbid_accessory_title_mentions`` — eBay error 25019 rejects accessory mentions in a
  primary-device title unless the item itself is the accessory.
* ``forbid_server_ram_contradictions`` — server RAM labels (``RDIMM`` / ``LRDIMM`` /
  ``ECC Registered`` / a trailing ``R`` or ``L`` JEDEC code / ``1Rx4`` …) must not be
  described as Laptop ``SO-DIMM`` or consumer Desktop ``DIMM``.

The migration is data-only and **merge-when-missing**: an existing document keeps every
owner edit (including an explicit ``false``); only an absent flag is filled with ``true``.
A missing or malformed row is restored to the canonical rule set so the setting keeps
rendering a valid JSON object. Downgrade removes only these two keys and leaves every
other rule untouched.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-24 12:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEO_RULES_KEY = "listing.seo_rules"
SEO_RULES_DESCRIPTION = (
    "Structured SEO constraints rendered into the vision prompt and enforced afterwards."
)
NEW_GUARDRAIL_FLAGS: dict[str, object] = {
    "forbid_accessory_title_mentions": True,
    "forbid_server_ram_contradictions": True,
}
SEO_RULES_DEFAULTS: dict[str, object] = {
    "title_max_chars": 80,
    "seo_optimize": True,
    "forbid_box_mentions": True,
    "forbid_condition_words_in_description": True,
    "omit_condition_section_unless_flawed": True,
    **NEW_GUARDRAIL_FLAGS,
    "banned_words": ["rep", "replica"],
    "append_bare_product_code": True,
}


def _stored_document(raw: object) -> dict[str, object] | None:
    """The JSON document stored in the settings row, or ``None`` when unusable."""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def upgrade() -> None:
    """Merge the two guardrail flags into ``listing.seo_rules`` idempotently."""
    connection = op.get_bind()
    row = connection.execute(
        sa.text("SELECT value FROM app_settings WHERE key = :key"), {"key": SEO_RULES_KEY}
    ).first()
    if row is None:
        connection.execute(
            sa.text(
                "INSERT INTO app_settings (key, value, description, updated_at) "
                "VALUES (:key, :value, :description, :updated_at)"
            ),
            {
                "key": SEO_RULES_KEY,
                "value": json.dumps(SEO_RULES_DEFAULTS),
                "description": SEO_RULES_DESCRIPTION,
                "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
            },
        )
        return

    stored = _stored_document(row[0])
    if stored is None:
        document = dict(SEO_RULES_DEFAULTS)
    else:
        if all(name in stored for name in NEW_GUARDRAIL_FLAGS):
            return
        document = dict(stored)
        for name, value in NEW_GUARDRAIL_FLAGS.items():
            if name not in document:
                document[name] = value

    connection.execute(
        sa.text("UPDATE app_settings SET value = :value WHERE key = :key"),
        {"key": SEO_RULES_KEY, "value": json.dumps(document)},
    )


def downgrade() -> None:
    """Remove only the two guardrail keys, keeping every other owner edit."""
    connection = op.get_bind()
    row = connection.execute(
        sa.text("SELECT value FROM app_settings WHERE key = :key"), {"key": SEO_RULES_KEY}
    ).first()
    if row is None:
        return
    stored = _stored_document(row[0])
    if stored is None or not any(name in stored for name in NEW_GUARDRAIL_FLAGS):
        return
    document = {name: value for name, value in stored.items() if name not in NEW_GUARDRAIL_FLAGS}
    connection.execute(
        sa.text("UPDATE app_settings SET value = :value WHERE key = :key"),
        {"key": SEO_RULES_KEY, "value": json.dumps(document)},
    )
