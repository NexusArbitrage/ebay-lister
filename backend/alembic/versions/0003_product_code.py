"""products.product_code + the Step 4 SEO rule set + canonical AI enums

Step 4 (Vision AI Listing Engine) needs three schema-level changes:

1. ``products.product_code`` — the manufacturer part / model number the owner types in.
   Nullable, so existing drafts and the whole ingestion pipeline keep working untouched.
2. ``app_settings['listing.seo_rules']`` — Step 1 seeded a nested draft
   (``title.max_chars`` …). The owner locked the final, flat rule set during Step 4
   (``seo_optimize``, ``forbid_box_mentions``, ``banned_words`` …). The row is
   re-seeded here **idempotently** (insert when missing, update when present) because
   nothing read the old shape — Step 4 is its first consumer.
3. ``ai_generations`` — Step 1 shipped ``PENDING/RUNNING/SUCCEEDED/FAILED/VALIDATION_FAILED``
   and ``PIPELINE/MANUAL/RETRY``; PLAN.md §3.3 specifies ``SUCCESS``/``ERROR`` and Step 4
   adds ``BULK`` for batch jobs. SQLite cannot alter a ``CHECK`` constraint in place, so
   the table is rebuilt with ``CREATE …__step4 → INSERT … SELECT → DROP → RENAME`` (the
   same approach as revision 0002). The mapping keeps an existing database valid:
   ``SUCCEEDED → SUCCESS``, ``FAILED``/``VALIDATION_FAILED → ERROR``.

Revision ID: 0003
Revises: 0002
Create Date: 2026-08-12 19:40:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


SEO_RULES_KEY = "listing.seo_rules"

#: The rule set locked during Step 4 (PLAN.md §3.3 / §10.6).
SEO_RULES_STEP4: dict[str, object] = {
    "title_max_chars": 80,
    "seo_optimize": True,
    "forbid_box_mentions": True,
    "forbid_condition_words_in_description": True,
    "omit_condition_section_unless_flawed": True,
    "banned_words": ["rep", "replica"],
    "append_bare_product_code": True,
}
SEO_RULES_DESCRIPTION = (
    "Structured SEO constraints rendered into the vision prompt and enforced afterwards "
    "by enforce_listing_rules."
)

#: The nested shape revision 0001 seeded, restored on downgrade.
SEO_RULES_STEP1: dict[str, object] = {
    "title": {
        "max_chars": 80,
        "recommended_min_chars": 45,
        "forbid_all_caps": True,
        "forbid_promo_terms": ["l@@k", "must see", "hot deal", "wow"],
    },
    "description": {
        "min_chars": 250,
        "max_chars": 4000,
        "format": "plain_text_with_line_breaks",
        "require_sections": ["Condition", "What's included", "Shipping"],
    },
    "keywords": {
        "include_brand_if_known": True,
        "include_model_if_known": True,
        "no_keyword_stuffing": True,
    },
}

_AI_GENERATIONS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    provider VARCHAR(32) DEFAULT 'gemini' NOT NULL,
    model VARCHAR(64) NOT NULL,
    prompt_version VARCHAR(16),
    photo_count INTEGER DEFAULT 0 NOT NULL,
    photo_ids JSON,
    input_hash VARCHAR(64) NOT NULL,
    status VARCHAR(32) DEFAULT 'PENDING' NOT NULL,
    triggered_by VARCHAR(32) DEFAULT 'PIPELINE' NOT NULL,
    result JSON,
    raw_response TEXT,
    latency_ms INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    error_code VARCHAR(64),
    error_message TEXT,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_ai_generations_photo_count_non_negative CHECK (photo_count >= 0),
    FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE CASCADE,
    CONSTRAINT ck_ai_generations_status CHECK (status IN ({status_values})),
    CONSTRAINT ck_ai_generations_triggered_by CHECK (
        triggered_by IN ({trigger_values})
    )
)
"""

AI_GENERATIONS_INDEXES = (
    "CREATE INDEX ix_ai_generations_input_hash ON ai_generations (input_hash)",
    "CREATE INDEX ix_ai_generations_product_created ON ai_generations (product_id, created_at)",
    "CREATE INDEX ix_ai_generations_status ON ai_generations (status)",
)

STATUS_VALUES_STEP4 = "'PENDING', 'RUNNING', 'SUCCESS', 'ERROR'"
STATUS_VALUES_STEP1 = "'PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'VALIDATION_FAILED'"
TRIGGER_VALUES_STEP4 = "'PIPELINE', 'MANUAL', 'BULK', 'RETRY'"
TRIGGER_VALUES_STEP1 = "'PIPELINE', 'MANUAL', 'RETRY'"

#: Column order is identical in both revisions, so ``INSERT … SELECT`` maps cleanly.
_COLUMN_LIST = (
    "id, product_id, provider, model, prompt_version, photo_count, photo_ids, input_hash, "
    "status, triggered_by, result, raw_response, latency_ms, input_tokens, output_tokens, "
    "error_code, error_message, created_at"
)

_STATUS_DOWNGRADE = (
    "CASE status WHEN 'SUCCESS' THEN 'SUCCEEDED' WHEN 'ERROR' THEN 'FAILED' ELSE status END"
)


def _ai_generations_ddl(table: str, status_values: str, trigger_values: str) -> str:
    return _AI_GENERATIONS_TEMPLATE.format(
        table=table, status_values=status_values, trigger_values=trigger_values
    )


def _rebuild_ai_generations(
    *, status_values: str, trigger_values: str, status_expr: str
) -> None:
    """Swap ``ai_generations`` for a copy carrying the new ``CHECK`` constraints."""
    op.execute(_ai_generations_ddl("ai_generations__step4", status_values, trigger_values))
    select_columns = _COLUMN_LIST.replace("status,", f"{status_expr} AS status,", 1)
    op.execute(
        f"INSERT INTO ai_generations__step4 ({_COLUMN_LIST}) "
        f"SELECT {select_columns} FROM ai_generations"
    )
    op.execute("DROP TABLE ai_generations")
    op.execute("ALTER TABLE ai_generations__step4 RENAME TO ai_generations")
    # Dropping a SQLite table drops its indexes too, so they are recreated here.
    for statement in AI_GENERATIONS_INDEXES:
        op.execute(statement)


def _seed_seo_rules(value: dict[str, object]) -> None:
    """Insert-or-update ``listing.seo_rules`` (idempotent, single row)."""
    payload = json.dumps(value)
    connection = op.get_bind()
    params = {"key": SEO_RULES_KEY, "value": payload, "description": SEO_RULES_DESCRIPTION}
    updated = connection.execute(
        sa.text(
            "UPDATE app_settings SET value = :value, description = :description "
            "WHERE key = :key"
        ),
        params,
    )
    if updated.rowcount:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description) "
            "VALUES (:key, :value, :description)"
        ),
        params,
    )


def upgrade() -> None:
    """Add ``product_code``, re-seed the SEO rules and widen the AI enums."""
    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.add_column(sa.Column("product_code", sa.Text(), nullable=True))

    _seed_seo_rules(SEO_RULES_STEP4)

    _rebuild_ai_generations(
        status_values=STATUS_VALUES_STEP4,
        trigger_values=TRIGGER_VALUES_STEP4,
        status_expr="status",
    )


def downgrade() -> None:
    """Restore the Step 1 vocabulary and drop ``product_code``."""
    _rebuild_ai_generations(
        status_values=STATUS_VALUES_STEP1,
        trigger_values=TRIGGER_VALUES_STEP1,
        status_expr=_STATUS_DOWNGRADE,
    )

    _seed_seo_rules(SEO_RULES_STEP1)

    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.drop_column("product_code")

