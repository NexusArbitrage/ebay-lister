"""initial schema + locked defaults

Creates all 17 tables from PLAN.md §3 and seeds the "Locked Configuration Decisions"
(§10) into ``app_settings`` plus the ``SKU`` counter row in ``sku_sequences``.

The seed uses ``INSERT OR IGNORE`` so it is idempotent: replaying the statements, or
running the migration against a database that already contains the rows, is a no-op.

Revision ID: 0001
Revises: 
Create Date: 2026-12-08 13:26:09.656630

"""
from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection


revision: str = '0001'
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


#: Locked configuration decisions (PLAN.md §10) seeded into ``app_settings``.
APP_SETTING_SEEDS: tuple[tuple[str, object, str], ...] = (
    (
        "sku.defaults",
        {"prefix": "SKU", "separator": "-", "padding": 4},
        "SKU code format used when generating label batches.",
    ),
    (
        "listing.defaults",
        {
            "condition": "USED_GOOD",
            "quantity": 1,
            "currency": "USD",
            "listing_format": "FIXED_PRICE",
        },
        "Defaults applied to a freshly ingested product (condition remains UI-editable).",
    ),
    (
        "listing.seo_rules",
        {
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
        },
        "Structured SEO constraints enforced by the AI validator and the review UI.",
    ),
    (
        "vision.defaults",
        {
            "provider": "gemini",
            "model": "gemini-3.5-flash-lite",
            "max_images": 8,
            "prompt_version": "v1",
            "temperature": 0.2,
        },
        "Vision provider defaults; swapping the model is a data change, not code.",
    ),
    (
        "ebay.marketplace",
        {
            "marketplace_id": "EBAY_US",
            "currency": "USD",
            "category_tree_id": "0",
            "listing_format": "FIXED_PRICE",
            "taxonomy_strategy": "full_tree_plus_on_demand_aspects",
        },
        "Target marketplace. Fully env-configurable via EBAY_MARKETPLACE_ID.",
    ),
    (
        "ebay.default_policies",
        {
            "fulfillment_policy_id": None,
            "payment_policy_id": None,
            "return_policy_id": None,
            "assumed_pre_existing": True,
            "sync_endpoint": "/api/v1/ebay/sync/policies",
        },
        "Policies are assumed to already exist in the eBay account and are synced, not created.",
    ),
    (
        "labels.defaults",
        {
            "layout": "avery_5160",
            "qr_size_mm": 25,
            "include_text": True,
            "boundary_rule": "label_first",
        },
        "Label sheet preset plus the label-first QR shooting rule (D18).",
    ),
    (
        "ingest.photos",
        {
            "extensions": [".jpg", ".jpeg", ".png", ".webp"],
            "dedupe": "sha256",
            "captured_at_fallback": ["EXIF", "FILE_MTIME", "INGEST_TIME"],
            "unassigned_bucket": "processed/_unassigned",
        },
        "Ingestion defaults: accepted formats, de-duplication and orphan handling.",
    ),
)

#: ``(prefix, separator, padding, next_number)`` rows for the SKU counter table.
SKU_SEQUENCE_SEEDS: tuple[tuple[str, str, int, int], ...] = (("SKU", "-", 4, 1),)


def _seed_initial_rows(bind: Connection) -> None:
    """Insert the locked defaults. ``INSERT OR IGNORE`` makes this idempotent."""
    timestamp = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")

    insert_setting = sa.text(
        "INSERT OR IGNORE INTO app_settings (key, value, description, updated_at) "
        "VALUES (:key, :value, :description, :updated_at)"
    )
    for key, value, description in APP_SETTING_SEEDS:
        bind.execute(
            insert_setting,
            {
                "key": key,
                "value": json.dumps(value),
                "description": description,
                "updated_at": timestamp,
            },
        )

    insert_sequence = sa.text(
        "INSERT OR IGNORE INTO sku_sequences "
        "(prefix, separator, padding, next_number, updated_at) "
        "VALUES (:prefix, :separator, :padding, :next_number, :updated_at)"
    )
    for prefix, separator, padding, next_number in SKU_SEQUENCE_SEEDS:
        bind.execute(
            insert_sequence,
            {
                "prefix": prefix,
                "separator": separator,
                "padding": padding,
                "next_number": next_number,
                "updated_at": timestamp,
            },
        )


def _delete_initial_seed(bind: Connection) -> None:
    """Remove only the seeded rows (idempotent)."""
    delete_setting = sa.text("DELETE FROM app_settings WHERE key = :key")
    for key, _, _ in APP_SETTING_SEEDS:
        bind.execute(delete_setting, {"key": key})

    delete_sequence = sa.text("DELETE FROM sku_sequences WHERE prefix = :prefix")
    for prefix, *_ in SKU_SEQUENCE_SEEDS:
        bind.execute(delete_sequence, {"prefix": prefix})


def upgrade() -> None:
    # ### commands auto generated by Alembic - please adjust! ###
    op.create_table('app_settings',
    sa.Column('key', sa.String(length=128), nullable=False),
    sa.Column('value', sa.JSON(), nullable=False),
    sa.Column('description', sa.String(length=255), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('ebay_categories',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('category_tree_id', sa.String(length=16), nullable=False),
    sa.Column('category_id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('parent_category_id', sa.String(length=32), nullable=True),
    sa.Column('full_path', sa.String(length=1024), nullable=True),
    sa.Column('is_leaf', sa.Boolean(), server_default=sa.text('1'), nullable=False),
    sa.Column('marketplace_id', sa.String(length=32), nullable=True),
    sa.Column('fetched_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('category_tree_id', 'category_id', name='uq_ebay_categories_tree_category')
    )
    with op.batch_alter_table('ebay_categories', schema=None) as batch_op:
        batch_op.create_index('ix_ebay_categories_name', ['name'], unique=False)
        batch_op.create_index('ix_ebay_categories_parent', ['parent_category_id'], unique=False)

    op.create_table('ebay_category_aspects',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('category_tree_id', sa.String(length=16), nullable=False),
    sa.Column('category_id', sa.String(length=32), nullable=False),
    sa.Column('aspect_name', sa.String(length=128), nullable=False),
    sa.Column('is_required', sa.Boolean(), server_default=sa.text('0'), nullable=False),
    sa.Column('aspect_mode', sa.Enum('FREE_TEXT', 'SELECTION_ONLY', name='ck_ebay_category_aspects_aspect_mode', native_enum=False, create_constraint=True, length=32), nullable=True),
    sa.Column('cardinality', sa.Enum('SINGLE', 'MULTI', name='ck_ebay_category_aspects_cardinality', native_enum=False, create_constraint=True, length=32), nullable=True),
    sa.Column('data_type', sa.String(length=32), nullable=True),
    sa.Column('allowed_values', sa.JSON(), nullable=True),
    sa.Column('fetched_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('category_id', 'aspect_name', name='uq_ebay_category_aspects_category_aspect')
    )
    with op.batch_alter_table('ebay_category_aspects', schema=None) as batch_op:
        batch_op.create_index('ix_ebay_category_aspects_category', ['category_id'], unique=False)

    op.create_table('ebay_policies',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('policy_type', sa.Enum('FULFILLMENT', 'PAYMENT', 'RETURN', name='ck_ebay_policies_policy_type', native_enum=False, create_constraint=True, length=32), nullable=False),
    sa.Column('ebay_policy_id', sa.String(length=64), nullable=False),
    sa.Column('marketplace_id', sa.String(length=32), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('is_default', sa.Boolean(), server_default=sa.text('0'), nullable=False),
    sa.Column('raw', sa.JSON(), nullable=True),
    sa.Column('fetched_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('policy_type', 'ebay_policy_id', 'marketplace_id', name='uq_ebay_policies_type_policy_marketplace')
    )
    with op.batch_alter_table('ebay_policies', schema=None) as batch_op:
        batch_op.create_index('ix_ebay_policies_marketplace', ['marketplace_id'], unique=False)

    op.create_table('ingestion_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('trigger', sa.Enum('WATCHER', 'MANUAL', 'CLI', name='ck_ingestion_runs_trigger', native_enum=False, create_constraint=True, length=32), server_default='WATCHER', nullable=False),
    sa.Column('status', sa.Enum('RUNNING', 'COMPLETED', 'COMPLETED_WITH_ERRORS', 'FAILED', name='ck_ingestion_runs_status', native_enum=False, create_constraint=True, length=32), server_default='RUNNING', nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=False),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('files_seen', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('photos_imported', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('photos_grouped', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('duplicates_skipped', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('products_created', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('error_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('details', sa.JSON(), nullable=True),
    sa.CheckConstraint('error_count >= 0', name='ck_ingestion_runs_error_count_non_negative'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('ingestion_runs', schema=None) as batch_op:
        batch_op.create_index('ix_ingestion_runs_started_at', ['started_at'], unique=False)
        batch_op.create_index('ix_ingestion_runs_status', ['status'], unique=False)

    op.create_table('prompt_templates',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('version', sa.String(length=16), nullable=False),
    sa.Column('provider', sa.String(length=32), server_default='gemini', nullable=False),
    sa.Column('model', sa.String(length=64), nullable=True),
    sa.Column('system_prompt', sa.Text(), nullable=False),
    sa.Column('user_prompt_template', sa.Text(), nullable=False),
    sa.Column('response_schema', sa.JSON(), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('0'), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name', 'version', name='uq_prompt_templates_name_version')
    )
    with op.batch_alter_table('prompt_templates', schema=None) as batch_op:
        batch_op.create_index('ix_prompt_templates_name_active', ['name', 'is_active'], unique=False)

    op.create_table('publish_runs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('mode', sa.Enum('DRAFT', 'LIVE', name='ck_publish_runs_mode', native_enum=False, create_constraint=True, length=32), server_default='DRAFT', nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'RUNNING', 'COMPLETED', 'COMPLETED_WITH_ERRORS', 'FAILED', 'CANCELLED', name='ck_publish_runs_status', native_enum=False, create_constraint=True, length=32), server_default='PENDING', nullable=False),
    sa.Column('filter', sa.JSON(), nullable=True),
    sa.Column('requested_product_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('chunk_size', sa.Integer(), server_default=sa.text('(25)'), nullable=False),
    sa.Column('estimated_ebay_calls', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('actual_ebay_calls', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=True),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.Column('error_summary', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('chunk_size > 0', name='ck_publish_runs_chunk_size_positive'),
    sa.CheckConstraint('requested_product_count >= 0', name='ck_publish_runs_requested_count_non_negative'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('publish_runs', schema=None) as batch_op:
        batch_op.create_index('ix_publish_runs_created_at', ['created_at'], unique=False)
        batch_op.create_index('ix_publish_runs_status', ['status'], unique=False)

    op.create_table('sku_batches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('label', sa.String(length=120), nullable=True),
    sa.Column('prefix', sa.String(length=16), nullable=False),
    sa.Column('separator', sa.String(length=4), server_default=sa.text("'-'"), nullable=False),
    sa.Column('start_number', sa.Integer(), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.Column('padding', sa.Integer(), server_default=sa.text('4'), nullable=False),
    sa.Column('layout', sa.String(length=32), server_default='avery_5160', nullable=False),
    sa.Column('qr_size_mm', sa.Integer(), server_default=sa.text('(25)'), nullable=False),
    sa.Column('include_text', sa.Boolean(), server_default=sa.text('1'), nullable=False),
    sa.Column('pdf_path', sa.String(length=255), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('count > 0 AND count <= 500', name='ck_sku_batches_count_range'),
    sa.CheckConstraint('start_number >= 1', name='ck_sku_batches_start_number_positive'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('sku_batches', schema=None) as batch_op:
        batch_op.create_index('ix_sku_batches_created_at', ['created_at'], unique=False)

    op.create_table('sku_sequences',
    sa.Column('prefix', sa.String(length=16), nullable=False),
    sa.Column('separator', sa.String(length=4), server_default=sa.text("'-'"), nullable=False),
    sa.Column('padding', sa.Integer(), server_default=sa.text('4'), nullable=False),
    sa.Column('next_number', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('next_number >= 1', name='ck_sku_sequences_next_number_positive'),
    sa.CheckConstraint('padding >= 1 AND padding <= 10', name='ck_sku_sequences_padding_range'),
    sa.PrimaryKeyConstraint('prefix')
    )
    op.create_table('skus',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('code', sa.String(length=64), nullable=False),
    sa.Column('prefix', sa.String(length=16), nullable=False),
    sa.Column('sequence_number', sa.Integer(), nullable=False),
    sa.Column('batch_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.Enum('GENERATED', 'ASSIGNED', 'VOID', name='ck_skus_status', native_enum=False, create_constraint=True, length=32), server_default='GENERATED', nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('assigned_at', sa.DateTime(), nullable=True),
    sa.Column('voided_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint('sequence_number >= 1', name='ck_skus_sequence_number_positive'),
    sa.ForeignKeyConstraint(['batch_id'], ['sku_batches.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code', name='uq_skus_code'),
    sa.UniqueConstraint('prefix', 'sequence_number', name='uq_skus_prefix_sequence_number')
    )
    with op.batch_alter_table('skus', schema=None) as batch_op:
        batch_op.create_index('ix_skus_status', ['status'], unique=False)

    op.create_table('products',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('sku_id', sa.Integer(), nullable=False),
    sa.Column('sku_code', sa.String(length=64), nullable=False),
    sa.Column('status', sa.Enum('DRAFT', 'APPROVED', 'PUBLISHING', 'PUBLISH_FAILED', 'PUBLISHED', 'SOLD', 'ENDED', 'ARCHIVED', name='ck_products_status', native_enum=False, create_constraint=True, length=32), server_default='DRAFT', nullable=False),
    sa.Column('title', sa.Text(), nullable=True),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('brand', sa.String(length=120), nullable=True),
    sa.Column('category_id', sa.String(length=32), nullable=True),
    sa.Column('category_name', sa.String(length=255), nullable=True),
    sa.Column('category_path', sa.String(length=512), nullable=True),
    sa.Column('item_specifics', sa.JSON(), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('condition_code', sa.String(length=64), nullable=True),
    sa.Column('condition_description', sa.Text(), nullable=True),
    sa.Column('price_cents', sa.Integer(), nullable=True),
    sa.Column('currency', sa.String(length=3), server_default='USD', nullable=False),
    sa.Column('quantity', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('storage_bin', sa.String(length=64), nullable=True),
    sa.Column('ebay_offer_id', sa.String(length=64), nullable=True),
    sa.Column('ebay_listing_id', sa.String(length=64), nullable=True),
    sa.Column('ebay_marketplace_id', sa.String(length=32), nullable=True),
    sa.Column('published_at', sa.DateTime(), nullable=True),
    sa.Column('sold_at', sa.DateTime(), nullable=True),
    sa.Column('ended_at', sa.DateTime(), nullable=True),
    sa.Column('last_ebay_sync_at', sa.DateTime(), nullable=True),
    sa.Column('ai_generated_at', sa.DateTime(), nullable=True),
    sa.Column('archived_at', sa.DateTime(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('price_cents IS NULL OR price_cents >= 0', name='ck_products_price_cents_non_negative'),
    sa.CheckConstraint('quantity >= 1', name='ck_products_quantity_positive'),
    sa.ForeignKeyConstraint(['sku_id'], ['skus.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('sku_code', name='uq_products_sku_code'),
    sa.UniqueConstraint('sku_id', name='uq_products_sku_id')
    )
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.create_index('ix_products_created_at', ['created_at'], unique=False)
        batch_op.create_index('ix_products_ebay_listing_id', ['ebay_listing_id'], unique=False)
        batch_op.create_index('ix_products_ebay_offer_id', ['ebay_offer_id'], unique=False)
        batch_op.create_index('ix_products_status', ['status'], unique=False)
        batch_op.create_index('ix_products_storage_bin', ['storage_bin'], unique=False)

    op.create_table('ai_generations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('provider', sa.String(length=32), server_default='gemini', nullable=False),
    sa.Column('model', sa.String(length=64), nullable=False),
    sa.Column('prompt_version', sa.String(length=16), nullable=True),
    sa.Column('photo_count', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('photo_ids', sa.JSON(), nullable=True),
    sa.Column('input_hash', sa.String(length=64), nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'VALIDATION_FAILED', name='ck_ai_generations_status', native_enum=False, create_constraint=True, length=32), server_default='PENDING', nullable=False),
    sa.Column('triggered_by', sa.Enum('PIPELINE', 'MANUAL', 'RETRY', name='ck_ai_generations_triggered_by', native_enum=False, create_constraint=True, length=32), server_default='PIPELINE', nullable=False),
    sa.Column('result', sa.JSON(), nullable=True),
    sa.Column('raw_response', sa.Text(), nullable=True),
    sa.Column('latency_ms', sa.Integer(), nullable=True),
    sa.Column('input_tokens', sa.Integer(), nullable=True),
    sa.Column('output_tokens', sa.Integer(), nullable=True),
    sa.Column('error_code', sa.String(length=64), nullable=True),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('photo_count >= 0', name='ck_ai_generations_photo_count_non_negative'),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('ai_generations', schema=None) as batch_op:
        batch_op.create_index('ix_ai_generations_input_hash', ['input_hash'], unique=False)
        batch_op.create_index('ix_ai_generations_product_created', ['product_id', 'created_at'], unique=False)
        batch_op.create_index('ix_ai_generations_status', ['status'], unique=False)

    op.create_table('ebay_notifications',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('notification_id', sa.String(length=128), nullable=False),
    sa.Column('topic', sa.String(length=128), nullable=True),
    sa.Column('event_date', sa.DateTime(), nullable=True),
    sa.Column('signature_valid', sa.Boolean(), nullable=True),
    sa.Column('payload', sa.JSON(), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('received_at', sa.DateTime(), nullable=False),
    sa.Column('process_status', sa.Enum('PENDING', 'PROCESSED', 'FAILED', 'IGNORED', name='ck_ebay_notifications_process_status', native_enum=False, create_constraint=True, length=32), server_default='PENDING', nullable=False),
    sa.Column('processed_at', sa.DateTime(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('related_sku', sa.String(length=64), nullable=True),
    sa.Column('related_listing_id', sa.String(length=64), nullable=True),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('notification_id', name='uq_ebay_notifications_notification_id')
    )
    with op.batch_alter_table('ebay_notifications', schema=None) as batch_op:
        batch_op.create_index('ix_ebay_notifications_listing_id', ['related_listing_id'], unique=False)
        batch_op.create_index('ix_ebay_notifications_status_received', ['process_status', 'received_at'], unique=False)

    op.create_table('photos',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.Enum('INGESTED', 'PROCESSED', 'UNASSIGNED', 'SKIPPED', name='ck_photos_status', native_enum=False, create_constraint=True, length=32), server_default='INGESTED', nullable=False),
    sa.Column('original_path', sa.String(length=512), nullable=False),
    sa.Column('stored_path', sa.String(length=512), nullable=False),
    sa.Column('thumbnail_path', sa.String(length=512), nullable=True),
    sa.Column('filename', sa.String(length=255), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('file_size_bytes', sa.BigInteger(), nullable=False),
    sa.Column('width', sa.Integer(), nullable=True),
    sa.Column('height', sa.Integer(), nullable=True),
    sa.Column('captured_at', sa.DateTime(), nullable=True),
    sa.Column('captured_at_source', sa.Enum('EXIF', 'FILE_MTIME', 'MANUAL', 'INGEST_TIME', name='ck_photos_captured_at_source', native_enum=False, create_constraint=True, length=32), nullable=True),
    sa.Column('sort_index', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('is_primary', sa.Boolean(), server_default=sa.text('0'), nullable=False),
    sa.Column('qr_code', sa.String(length=64), nullable=True),
    sa.Column('is_qr_boundary', sa.Boolean(), server_default=sa.text('0'), nullable=False),
    sa.Column('r2_key', sa.String(length=512), nullable=True),
    sa.Column('r2_url', sa.String(length=1024), nullable=True),
    sa.Column('r2_uploaded_at', sa.DateTime(), nullable=True),
    sa.Column('ingested_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('file_size_bytes >= 0', name='ck_photos_file_size_non_negative'),
    sa.CheckConstraint('sort_index >= 0', name='ck_photos_sort_index_non_negative'),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('sha256', name='uq_photos_sha256'),
    sa.UniqueConstraint('stored_path', name='uq_photos_stored_path')
    )
    with op.batch_alter_table('photos', schema=None) as batch_op:
        batch_op.create_index('ix_photos_ingested_at', ['ingested_at'], unique=False)
        batch_op.create_index('ix_photos_product_sort', ['product_id', 'sort_index'], unique=False)
        batch_op.create_index('ix_photos_qr_code', ['qr_code'], unique=False)
        batch_op.create_index('ix_photos_status', ['status'], unique=False)

    op.create_table('product_listings',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('marketplace_id', sa.String(length=32), nullable=False),
    sa.Column('ebay_offer_id', sa.String(length=64), nullable=False),
    sa.Column('ebay_listing_id', sa.String(length=64), nullable=True),
    sa.Column('offer_status', sa.Enum('DRAFT', 'PUBLISHED', 'ENDED', 'OUT_OF_STOCK', name='ck_product_listings_offer_status', native_enum=False, create_constraint=True, length=32), server_default='DRAFT', nullable=False),
    sa.Column('listing_format', sa.Enum('FIXED_PRICE', 'AUCTION', name='ck_product_listings_listing_format', native_enum=False, create_constraint=True, length=32), server_default='FIXED_PRICE', nullable=False),
    sa.Column('quantity', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('quantity_sold', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('price_cents', sa.Integer(), nullable=True),
    sa.Column('currency', sa.String(length=3), server_default='USD', nullable=False),
    sa.Column('listed_at', sa.DateTime(), nullable=True),
    sa.Column('sold_at', sa.DateTime(), nullable=True),
    sa.Column('ended_at', sa.DateTime(), nullable=True),
    sa.Column('last_notification_at', sa.DateTime(), nullable=True),
    sa.Column('raw', sa.JSON(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint('price_cents IS NULL OR price_cents >= 0', name='ck_product_listings_price_cents_non_negative'),
    sa.CheckConstraint('quantity >= 0', name='ck_product_listings_quantity_non_negative'),
    sa.CheckConstraint('quantity_sold >= 0', name='ck_product_listings_quantity_sold_non_negative'),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('marketplace_id', 'ebay_offer_id', name='uq_product_listings_marketplace_offer')
    )
    with op.batch_alter_table('product_listings', schema=None) as batch_op:
        batch_op.create_index('ix_product_listings_ebay_listing_id', ['ebay_listing_id'], unique=False)
        batch_op.create_index('ix_product_listings_product', ['product_id'], unique=False)

    op.create_table('product_status_history',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('from_status', sa.Enum('DRAFT', 'APPROVED', 'PUBLISHING', 'PUBLISH_FAILED', 'PUBLISHED', 'SOLD', 'ENDED', 'ARCHIVED', name='ck_product_status_history_from_status', native_enum=False, create_constraint=True, length=32), nullable=True),
    sa.Column('to_status', sa.Enum('DRAFT', 'APPROVED', 'PUBLISHING', 'PUBLISH_FAILED', 'PUBLISHED', 'SOLD', 'ENDED', 'ARCHIVED', name='ck_product_status_history_to_status', native_enum=False, create_constraint=True, length=32), nullable=False),
    sa.Column('reason', sa.String(length=255), nullable=True),
    sa.Column('actor', sa.Enum('SYSTEM', 'USER', 'EBAY', 'AI', name='ck_product_status_history_actor', native_enum=False, create_constraint=True, length=32), server_default='SYSTEM', nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('product_status_history', schema=None) as batch_op:
        batch_op.create_index('ix_product_status_history_product_created', ['product_id', 'created_at'], unique=False)

    op.create_table('publish_items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('run_id', sa.Integer(), nullable=False),
    sa.Column('product_id', sa.Integer(), nullable=False),
    sa.Column('stage', sa.Enum('OFFER', 'PUBLISH', name='ck_publish_items_stage', native_enum=False, create_constraint=True, length=32), server_default='OFFER', nullable=False),
    sa.Column('status', sa.Enum('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'SKIPPED', name='ck_publish_items_status', native_enum=False, create_constraint=True, length=32), server_default='PENDING', nullable=False),
    sa.Column('ebay_http_status', sa.Integer(), nullable=True),
    sa.Column('ebay_errors', sa.JSON(), nullable=True),
    sa.Column('offer_id', sa.String(length=64), nullable=True),
    sa.Column('listing_id', sa.String(length=64), nullable=True),
    sa.Column('attempts', sa.Integer(), server_default=sa.text('1'), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=True),
    sa.Column('finished_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint('attempts >= 1', name='ck_publish_items_attempts_positive'),
    sa.ForeignKeyConstraint(['product_id'], ['products.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['run_id'], ['publish_runs.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('run_id', 'product_id', name='uq_publish_items_run_product')
    )
    with op.batch_alter_table('publish_items', schema=None) as batch_op:
        batch_op.create_index('ix_publish_items_status', ['status'], unique=False)

    # ### end Alembic commands ###

    _seed_initial_rows(op.get_bind())


def downgrade() -> None:
    # ### commands auto generated by Alembic - please adjust! ###
    _delete_initial_seed(op.get_bind())

    with op.batch_alter_table('publish_items', schema=None) as batch_op:
        batch_op.drop_index('ix_publish_items_status')

    op.drop_table('publish_items')
    with op.batch_alter_table('product_status_history', schema=None) as batch_op:
        batch_op.drop_index('ix_product_status_history_product_created')

    op.drop_table('product_status_history')
    with op.batch_alter_table('product_listings', schema=None) as batch_op:
        batch_op.drop_index('ix_product_listings_product')
        batch_op.drop_index('ix_product_listings_ebay_listing_id')

    op.drop_table('product_listings')
    with op.batch_alter_table('photos', schema=None) as batch_op:
        batch_op.drop_index('ix_photos_status')
        batch_op.drop_index('ix_photos_qr_code')
        batch_op.drop_index('ix_photos_product_sort')
        batch_op.drop_index('ix_photos_ingested_at')

    op.drop_table('photos')
    with op.batch_alter_table('ebay_notifications', schema=None) as batch_op:
        batch_op.drop_index('ix_ebay_notifications_status_received')
        batch_op.drop_index('ix_ebay_notifications_listing_id')

    op.drop_table('ebay_notifications')
    with op.batch_alter_table('ai_generations', schema=None) as batch_op:
        batch_op.drop_index('ix_ai_generations_status')
        batch_op.drop_index('ix_ai_generations_product_created')
        batch_op.drop_index('ix_ai_generations_input_hash')

    op.drop_table('ai_generations')
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.drop_index('ix_products_storage_bin')
        batch_op.drop_index('ix_products_status')
        batch_op.drop_index('ix_products_ebay_offer_id')
        batch_op.drop_index('ix_products_ebay_listing_id')
        batch_op.drop_index('ix_products_created_at')

    op.drop_table('products')
    with op.batch_alter_table('skus', schema=None) as batch_op:
        batch_op.drop_index('ix_skus_status')

    op.drop_table('skus')
    op.drop_table('sku_sequences')
    with op.batch_alter_table('sku_batches', schema=None) as batch_op:
        batch_op.drop_index('ix_sku_batches_created_at')

    op.drop_table('sku_batches')
    with op.batch_alter_table('publish_runs', schema=None) as batch_op:
        batch_op.drop_index('ix_publish_runs_status')
        batch_op.drop_index('ix_publish_runs_created_at')

    op.drop_table('publish_runs')
    with op.batch_alter_table('prompt_templates', schema=None) as batch_op:
        batch_op.drop_index('ix_prompt_templates_name_active')

    op.drop_table('prompt_templates')
    with op.batch_alter_table('ingestion_runs', schema=None) as batch_op:
        batch_op.drop_index('ix_ingestion_runs_status')
        batch_op.drop_index('ix_ingestion_runs_started_at')

    op.drop_table('ingestion_runs')
    with op.batch_alter_table('ebay_policies', schema=None) as batch_op:
        batch_op.drop_index('ix_ebay_policies_marketplace')

    op.drop_table('ebay_policies')
    with op.batch_alter_table('ebay_category_aspects', schema=None) as batch_op:
        batch_op.drop_index('ix_ebay_category_aspects_category')

    op.drop_table('ebay_category_aspects')
    with op.batch_alter_table('ebay_categories', schema=None) as batch_op:
        batch_op.drop_index('ix_ebay_categories_parent')
        batch_op.drop_index('ix_ebay_categories_name')

    op.drop_table('ebay_categories')
    op.drop_table('app_settings')
    # ### end Alembic commands ###
