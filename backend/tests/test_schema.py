"""Schema-level guarantees: 40 tables, WAL, foreign keys and the seeded defaults."""

from __future__ import annotations

import pytest
from app.db.models import MODEL_TABLES
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

EXPECTED_TABLES = {
    "ai_generations",
    "ai_identifications",
    "ai_model_lookups",
    "app_settings",
    "backup_runs",
    "dispatch_units",
    "ebay_categories",
    "ebay_category_aspects",
    "ebay_category_conditions",
    "ebay_category_suggestions",
    "ebay_finance_sync_runs",
    "ebay_finance_transactions",
    "ebay_notifications",
    "ebay_payouts",
    "ebay_policies",
    "ebay_transaction_fees",
    "ingestion_runs",
    "inventory_sync_runs",
    "listing_sync_changes",
    "photos",
    "product_listings",
    "product_status_history",
    "products",
    "prompt_templates",
    "publish_items",
    "publish_runs",
    "sku_batches",
    "sku_sequences",
    "skus",
    "vinted_accounts",
    "vinted_events",
    "vinted_invoices",
    "vinted_listings",
    "vinted_order_items",
    "vinted_orders",
    "vinted_payout_adjustments",
    "vinted_payouts",
    "vinted_sync_runs",
    "xero_connections",
    "xero_documents",
}

EXPECTED_SETTING_KEYS = {
    "sku.defaults",
    "listing.defaults",
    "listing.seo_rules",
    "vinted.listing",
    "vision.defaults",
    "ebay.marketplace",
    "ebay.default_policies",
    "ebay.postage_presets",
    "ebay.promoted_listings",
    "ebay.sync_policy",
    "accounting.uk_vat",
    "accounting.xero_mapping",
    "accounting.seller_identity",
    "accounting.vinted_invoicing",
    "pricing.margin_defaults",
    "labels.defaults",
    "ingest.photos",
}


def test_model_registry_declares_forty_tables() -> None:
    assert len(MODEL_TABLES) == 40
    assert set(MODEL_TABLES) == EXPECTED_TABLES


def test_migration_creates_all_tables(engine) -> None:
    with engine.connect() as connection:
        created = {
            row[0]
            for row in connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))
        }

    assert EXPECTED_TABLES <= created
    assert "alembic_version" in created


def test_alembic_head_is_recorded(engine, alembic_cfg) -> None:
    from alembic.script import ScriptDirectory

    head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
    assert head is not None

    with engine.connect() as connection:
        revisions = [
            row[0] for row in connection.execute(text("SELECT version_num FROM alembic_version"))
        ]
    assert revisions == [head]


def test_sqlite_wal_and_foreign_keys_enabled(engine) -> None:
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


def test_foreign_keys_are_enforced(engine) -> None:
    """A bogus ``batch_id`` must be rejected, proving the pragma is live."""
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO skus "
                    "(code, prefix, sequence_number, batch_id, status, created_at) "
                    "VALUES ('SKU-9999', 'SKU', 9999, 12345, 'GENERATED', '2026-01-01 00:00:00')"
                )
            )


def test_seed_settings_present(engine) -> None:
    with engine.connect() as connection:
        keys = {
            row[0] for row in connection.execute(text("SELECT key FROM app_settings ORDER BY key"))
        }
    assert keys == EXPECTED_SETTING_KEYS


def test_seed_sku_sequence_present(engine) -> None:
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT prefix, separator, padding, next_number FROM sku_sequences")
        ).one()
    assert tuple(row) == ("SKU", "-", 4, 1)


def test_seed_json_values_are_readable(engine) -> None:
    """The Step 4 rule set is JSON in a TEXT column and must come back as a dict."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services.vision.prompts import DEFAULT_SEO_RULES
    from sqlalchemy import select

    with get_session_factory()() as session:
        seo_rules = session.execute(
            select(AppSetting).where(AppSetting.key == "listing.seo_rules")
        ).scalar_one()

    assert isinstance(seo_rules.value, dict)
    # The migration seed, the renderer fallback and the API default are one contract.
    assert seo_rules.value == DEFAULT_SEO_RULES
    assert seo_rules.value["title_max_chars"] == 80
    assert seo_rules.value["banned_words"] == ["rep", "replica"]


def test_seeded_postage_presets_are_readable(engine) -> None:
    """The P3 seed must be the same document the mapper normalises (0 network calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services.ebay import postage
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "ebay.postage_presets")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert postage.preset_names(row.value) == [
        "large_letter",
        "small_parcel",
        "medium_parcel",
        "tracked",
    ]
    assert row.value["default"] == "small_parcel"
    # Every id is blank, so a fresh install ships under the account default.
    assert [preset.inherits_default for preset in postage.presets(row.value)] == [True] * 4


def test_seeded_margin_defaults_are_readable(engine) -> None:
    """The P5 seed must be exactly the document the calculator falls back to (0 network calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services import pricing
    from app.services.ebay import postage
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "pricing.margin_defaults")
        ).scalar_one()

    assert isinstance(row.value, dict)
    # The migration literal, the module's defaults and the API default are one contract...
    assert pricing.normalise_margin_defaults(row.value) == pricing.default_margin_defaults()
    # ...and every parcel class P3 names has a postage assumption to look up.
    assert sorted(row.value["postage"]) == sorted(
        name for name, _label in postage.DEFAULT_PRESET_LABELS
    )


def test_seeded_promoted_listings_are_readable(engine) -> None:
    """The P6 seed must be exactly the document the marketing service normalises (0 calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services.ebay import marketing
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "ebay.promoted_listings")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert marketing.normalise_promoted_listings(row.value) == marketing.default_promoted_listings()
    # No campaign linked yet, but auto-advertise is ready for when one is.
    assert row.value["campaign_id"] == ""
    assert row.value["auto_advertise"] is True


def test_seeded_sync_policy_is_readable(engine) -> None:
    """The 0013 seed must be exactly the document ``settings_service`` normalises (0 calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services import settings_service
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "ebay.sync_policy")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert (
        settings_service.normalise_sync_policy(row.value)
        == settings_service.default_sync_policy()
    )
    assert row.value["auto_pull_content"] is False
    assert row.value["auto_end_missing"] is True
    assert row.value["missing_grace_minutes"] == 60


def test_seeded_uk_vat_is_readable(engine) -> None:
    """The 0014 seed must be exactly the document ``finances_service`` normalises (0 calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services import finances_service
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "accounting.uk_vat")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert (
        finances_service.normalise_vat_settings(row.value)
        == finances_service.default_vat_settings()
    )
    assert row.value["vat_scheme"] == "NONE"
    assert row.value["vat_rate_pct"] == 20.0
    assert row.value["flat_rate_pct"] == 10.0
    assert row.value["ebay_fees_include_vat"] is True


def test_seeded_xero_mapping_is_readable(engine) -> None:
    """The 0016 seed must be exactly the document ``xero_service`` normalises (0 calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services.xero import payload as xero_payload
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "accounting.xero_mapping")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert row.value == xero_payload.default_xero_mapping()
    assert xero_payload.normalise_xero_mapping(row.value) == xero_payload.default_xero_mapping()
    accounts = row.value["accounts"]
    assert accounts["sales"] == {"code": "LMB40", "name": "eBay Sales", "tax_type": "OUTPUT2"}
    assert accounts["fees"] == {"code": "LMB44", "name": "eBay Fees", "tax_type": "INPUT2"}
    assert accounts["clearing"]["code"] == "LMB45"
    assert accounts["rollover"] == {
        "code": "LMB46",
        "name": "eBay Split Month Rollovers",
        "tax_type": "NONE",
    }
    assert accounts["loans"]["code"] == "LMB48"
    assert accounts["purchases"]["code"] == "LMB49"
    assert row.value["export_tax_type"] == "ZERORATEDOUTPUT"
    assert row.value["verified"] is False
    assert row.value["cogs_expense_account"] == ""
    assert row.value["inventory_asset_account"] == ""


def test_ad_rate_pct_is_guarded_to_zero_hundred(engine) -> None:
    """The CHECK constraint refuses a negative or >100 ad rate, however it is written."""
    from app.db.base import session_scope
    from app.models.product import Product
    from app.models.sku import Sku
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    with session_scope() as db:
        sku = Sku(code="SKU-AD", prefix="SKU", sequence_number=990002)
        db.add(sku)
        db.flush()
        db.add(Product(sku_id=sku.id, sku_code="SKU-AD"))

    for bad in ("-1", "100.5"):
        with pytest.raises(IntegrityError):
            with session_scope() as db:
                db.execute(
                    text(f"UPDATE products SET ad_rate_pct = {bad} WHERE sku_code = 'SKU-AD'")
                )


def test_promoted_listings_migration_round_trips(tmp_path) -> None:
    """``0011`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "promoted.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], set[str], set[str], set[str]]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                product_columns = {
                    row[1] for row in connection.exec_driver_sql("PRAGMA table_info(products)")
                }
                listing_columns = {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(product_listings)")
                }
                run_columns = {
                    row[1] for row in connection.exec_driver_sql("PRAGMA table_info(publish_runs)")
                }
                setting_keys = {
                    row[0]
                    for row in connection.exec_driver_sql("SELECT key FROM app_settings")
                }
        finally:
            local.dispose()
        return product_columns, listing_columns, run_columns, setting_keys

    command.upgrade(config, "head")
    product_columns, listing_columns, run_columns, setting_keys = describe()
    assert "ad_rate_pct" in product_columns
    assert {"ad_id", "ad_rate_pct", "ad_status"} <= listing_columns
    assert "ad_summary" in run_columns
    assert "ebay.promoted_listings" in setting_keys

    command.downgrade(config, "0010")
    product_columns, listing_columns, run_columns, setting_keys = describe()
    assert "ad_rate_pct" not in product_columns
    assert not ({"ad_id", "ad_rate_pct", "ad_status"} & listing_columns)
    assert "ad_summary" not in run_columns
    assert "ebay.promoted_listings" not in setting_keys
    assert "id" in product_columns

    command.upgrade(config, "head")
    product_columns, listing_columns, run_columns, setting_keys = describe()
    assert "ad_rate_pct" in product_columns
    assert {"ad_id", "ad_rate_pct", "ad_status"} <= listing_columns
    assert "ad_summary" in run_columns
    assert "ebay.promoted_listings" in setting_keys


def test_cost_columns_are_guarded_against_negative_pence(engine) -> None:
    """A typo must not store a negative COGS and inflate every margin report.

    Exercised through raw SQL so the guard is the ``CHECK`` constraint, not the API schema: a
    future code path that writes the column directly still cannot persist ``-1``.
    """
    from app.db.base import session_scope
    from app.models.product import Product
    from app.models.sku import Sku
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    with session_scope() as db:
        sku = Sku(code="SKU-COGS", prefix="SKU", sequence_number=990001)
        db.add(sku)
        db.flush()
        db.add(Product(sku_id=sku.id, sku_code="SKU-COGS"))

    for column in ("cost_cents", "postage_cost_cents"):
        with pytest.raises(IntegrityError):
            with session_scope() as db:
                db.execute(
                    text(f"UPDATE products SET {column} = -1 WHERE sku_code = 'SKU-COGS'")
                )


def test_photo_edit_migration_round_trips(tmp_path) -> None:
    """``0009`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "roundtrip.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def photo_columns() -> set[str]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                return {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(photos)")
                }
        finally:
            local.dispose()

    command.upgrade(config, "head")
    assert {"revision", "updated_at"} <= photo_columns()

    command.downgrade(config, "0008")
    assert not ({"revision", "updated_at"} & photo_columns())
    assert "id" in photo_columns()

    command.upgrade(config, "head")
    assert {"revision", "updated_at"} <= photo_columns()


def test_category_grounding_migration_round_trips(tmp_path) -> None:
    """``0010`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "grounding.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], set[str], set[str]]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                product_columns = {
                    row[1] for row in connection.exec_driver_sql("PRAGMA table_info(products)")
                }
                generation_columns = {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(ai_generations)")
                }
        finally:
            local.dispose()
        return tables, product_columns, generation_columns

    command.upgrade(config, "head")
    tables, product_columns, generation_columns = describe()
    assert "ebay_category_suggestions" in tables
    assert {"category_source", "category_candidates"} <= product_columns
    assert "aux_provider_calls" in generation_columns

    command.downgrade(config, "0009")
    tables, product_columns, generation_columns = describe()
    assert "ebay_category_suggestions" not in tables
    assert not ({"category_source", "category_candidates"} & product_columns)
    assert "aux_provider_calls" not in generation_columns
    assert "id" in product_columns

    command.upgrade(config, "head")
    tables, product_columns, generation_columns = describe()
    assert "ebay_category_suggestions" in tables
    assert {"category_source", "category_candidates"} <= product_columns
    assert "aux_provider_calls" in generation_columns


def test_migration_seed_is_idempotent(engine, alembic_cfg) -> None:
    """Re-running the migration must not duplicate seed rows."""
    from alembic import command

    def counts() -> tuple[int, int]:
        with engine.connect() as connection:
            settings = connection.execute(text("SELECT count(*) FROM app_settings")).scalar_one()
            sequences = connection.execute(text("SELECT count(*) FROM sku_sequences")).scalar_one()
        return int(settings), int(sequences)

    before = counts()
    command.upgrade(alembic_cfg, "head")
    assert counts() == before


def test_stock_refresh_migration_round_trips(tmp_path) -> None:
    """``0012`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "refresh.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    added = {"refreshed_at", "refresh_count", "previous_listing_id"}

    def product_columns() -> set[str]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                return {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(products)")
                }
        finally:
            local.dispose()

    command.upgrade(config, "head")
    assert added <= product_columns()
    from sqlalchemy import create_engine

    local = create_engine(f"sqlite:///{db_path}")
    try:
        with local.connect() as connection:
            # The server default is what keeps an upgraded row non-null with refresh_count = 0.
            row = connection.exec_driver_sql(
                "SELECT dflt_value FROM pragma_table_info('products') WHERE name = 'refresh_count'"
            ).one()
            assert str(row[0]) == "0"
    finally:
        local.dispose()

    command.downgrade(config, "0011")
    assert not (added & product_columns())
    assert "id" in product_columns()

    command.upgrade(config, "head")
    assert added <= product_columns()


def test_seller_hub_sync_migration_round_trips(tmp_path) -> None:
    """``0013`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "sync_policy.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    added = {"drift_fields", "drift_detected_at", "missing_on_ebay_at"}
    new_tables = {"inventory_sync_runs", "listing_sync_changes"}

    def describe() -> tuple[set[str], set[str], set[str]]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                listing_columns = {
                    row[1]
                    for row in connection.exec_driver_sql(
                        "PRAGMA table_info(product_listings)"
                    )
                }
                setting_keys = {
                    row[0]
                    for row in connection.exec_driver_sql("SELECT key FROM app_settings")
                }
        finally:
            local.dispose()
        return tables, listing_columns, setting_keys

    command.upgrade(config, "head")
    tables, listing_columns, setting_keys = describe()
    assert new_tables <= tables
    assert added <= listing_columns
    assert "ebay.sync_policy" in setting_keys

    command.downgrade(config, "0012")
    tables, listing_columns, setting_keys = describe()
    assert not (new_tables & tables)
    assert not (added & listing_columns)
    assert "ebay.sync_policy" not in setting_keys
    assert "id" in listing_columns

    command.upgrade(config, "head")
    tables, listing_columns, setting_keys = describe()
    assert new_tables <= tables
    assert added <= listing_columns
    assert "ebay.sync_policy" in setting_keys


def test_ebay_finances_migration_round_trips(tmp_path) -> None:
    """``0014`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "finances.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    new_tables = {
        "ebay_payouts",
        "ebay_finance_transactions",
        "ebay_transaction_fees",
        "ebay_finance_sync_runs",
    }

    def describe() -> tuple[set[str], set[str], set[str], set[str]]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                payout_columns = {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(ebay_payouts)")
                }
                transaction_columns = {
                    row[1]
                    for row in connection.exec_driver_sql(
                        "PRAGMA table_info(ebay_finance_transactions)"
                    )
                }
                setting_keys = {
                    row[0]
                    for row in connection.exec_driver_sql("SELECT key FROM app_settings")
                }
        finally:
            local.dispose()
        return tables, payout_columns, transaction_columns, setting_keys

    command.upgrade(config, "head")
    tables, payout_columns, transaction_columns, setting_keys = describe()
    assert new_tables <= tables
    assert {
        "bank_reference",
        "instrument_type",
        "instrument_last4",
        "transaction_count",
    } <= payout_columns
    assert {"payout_id", "booking_entry", "amount_cents"} <= transaction_columns
    assert "accounting.uk_vat" in setting_keys

    command.downgrade(config, "0013")
    tables, payout_columns, transaction_columns, setting_keys = describe()
    assert not (new_tables & tables)
    assert "accounting.uk_vat" not in setting_keys
    assert "products" in tables

    command.upgrade(config, "head")
    tables, payout_columns, transaction_columns, setting_keys = describe()
    assert new_tables <= tables
    assert {"bank_reference", "instrument_last4"} <= payout_columns
    assert "accounting.uk_vat" in setting_keys


def test_backup_runs_migration_round_trips(tmp_path) -> None:
    """``0015`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "backups.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    columns = {
        "trigger",
        "status",
        "bucket",
        "object_key",
        "size_bytes",
        "compressed_bytes",
        "sha256",
        "table_count",
        "duration_ms",
        "error",
        "started_at",
        "finished_at",
    }

    def describe() -> tuple[set[str], set[str]]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                backup_columns: set[str] = set()
                if "backup_runs" in tables:
                    backup_columns = {
                        row[1]
                        for row in connection.exec_driver_sql("PRAGMA table_info(backup_runs)")
                    }
        finally:
            local.dispose()
        return tables, backup_columns

    command.upgrade(config, "head")
    tables, backup_columns = describe()
    assert "backup_runs" in tables
    assert columns <= backup_columns

    command.downgrade(config, "0014")
    tables, backup_columns = describe()
    assert "backup_runs" not in tables
    assert "products" in tables

    command.upgrade(config, "head")
    tables, backup_columns = describe()
    assert "backup_runs" in tables
    assert columns <= backup_columns


def test_xero_integration_migration_round_trips(tmp_path) -> None:
    """``0016`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "xero.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    new_tables = {"xero_connections", "xero_documents"}
    document_columns = {
        "payout_id",
        "doc_type",
        "part",
        "status",
        "xero_document_id",
        "xero_number",
        "reference",
        "amount_cents",
        "document_date",
        "payload",
        "payload_hash",
        "idempotency_key",
        "attempt_count",
        "error",
        "pushed_at",
        "attachment_name",
        "attachment_uploaded_at",
    }

    def describe() -> tuple[set[str], set[str], set[str]]:
        from sqlalchemy import create_engine

        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                columns: set[str] = set()
                if "xero_documents" in tables:
                    columns = {
                        row[1]
                        for row in connection.exec_driver_sql(
                            "PRAGMA table_info(xero_documents)"
                        )
                    }
                setting_keys = {
                    row[0]
                    for row in connection.exec_driver_sql("SELECT key FROM app_settings")
                }
        finally:
            local.dispose()
        return tables, columns, setting_keys

    command.upgrade(config, "head")
    tables, columns, setting_keys = describe()
    assert new_tables <= tables
    assert document_columns <= columns
    assert "accounting.xero_mapping" in setting_keys

    command.downgrade(config, "0015")
    tables, columns, setting_keys = describe()
    assert not (new_tables & tables)
    assert "accounting.xero_mapping" not in setting_keys
    assert "products" in tables

    command.upgrade(config, "head")
    tables, columns, setting_keys = describe()
    assert new_tables <= tables
    assert document_columns <= columns
    assert "accounting.xero_mapping" in setting_keys


def test_finance_tx_composite_key_migration_round_trips(tmp_path) -> None:
    """``0017`` swaps ``UNIQUE(transaction_id)`` for the natural key and downgrades cleanly."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "finance_tx_key.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    natural = "uq_ebay_finance_transactions_natural"
    old_unique = "uq_ebay_finance_transactions_transaction_id"
    plain = "ix_ebay_finance_transactions_transaction_id"
    existing = {
        "ix_ebay_finance_transactions_payout",
        "ix_ebay_finance_transactions_order",
        "ix_ebay_finance_transactions_date",
        "ix_ebay_finance_transactions_type",
    }

    def describe() -> tuple[str, dict[str, str]]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                table_sql = connection.execute(
                    text(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name='ebay_finance_transactions'"
                    )
                ).scalar_one()
                indexes = {
                    row[0]: row[1]
                    for row in connection.execute(
                        text(
                            "SELECT name, sql FROM sqlite_master "
                            "WHERE type='index' AND tbl_name='ebay_finance_transactions' "
                            "AND name NOT LIKE 'sqlite_autoindex%'"
                        )
                    )
                }
        finally:
            local.dispose()
        return str(table_sql), indexes

    insert = text(
        "INSERT INTO ebay_finance_transactions "
        "(transaction_id, payout_id, marketplace_id, transaction_type, booking_entry, "
        "amount_cents, currency, synced_at) VALUES "
        "(:transaction_id, '7818939487', 'EBAY_GB', :transaction_type, :booking_entry, "
        ":amount_cents, 'GBP', '2026-12-03 09:00:00')"
    )

    command.upgrade(config, "head")
    table_sql, indexes = describe()
    assert old_unique not in table_sql
    assert natural in indexes
    assert "COALESCE(booking_entry, '')" in indexes[natural]
    assert "UNIQUE" in indexes[natural]
    assert {natural, plain} | existing == set(indexes)

    local = create_engine(f"sqlite:///{db_path}")
    try:
        with local.begin() as connection:
            # The shipping-label pair: one transaction_id, two rows, opposite booking entries.
            connection.execute(
                insert,
                {
                    "transaction_id": "01-15395-60158",
                    "transaction_type": "SHIPPING_LABEL",
                    "booking_entry": "DEBIT",
                    "amount_cents": -269,
                },
            )
            connection.execute(
                insert,
                {
                    "transaction_id": "01-15395-60158",
                    "transaction_type": "TRANSFER",
                    "booking_entry": "CREDIT",
                    "amount_cents": 269,
                },
            )
        with pytest.raises(IntegrityError):
            with local.begin() as connection:
                connection.execute(
                    insert,
                    {
                        "transaction_id": "05-00000-00000",
                        "transaction_type": "SALE",
                        "booking_entry": None,
                        "amount_cents": 100,
                    },
                )
                connection.execute(
                    insert,
                    {
                        "transaction_id": "05-00000-00000",
                        "transaction_type": "SALE",
                        "booking_entry": None,
                        "amount_cents": 100,
                    },
                )
        # Downgrade restores UNIQUE(transaction_id), which cannot hold the colliding pair.
        with local.begin() as connection:
            connection.execute(text("DELETE FROM ebay_finance_transactions"))
    finally:
        local.dispose()

    command.downgrade(config, "0016")
    table_sql, indexes = describe()
    assert old_unique in table_sql
    assert natural not in indexes
    assert plain not in indexes
    assert set(indexes) == existing

    command.upgrade(config, "head")
    table_sql, indexes = describe()
    assert old_unique not in table_sql
    assert {natural, plain} | existing == set(indexes)



def test_seeded_seller_identity_is_readable(engine) -> None:
    """The 0018 seed must be exactly the document ``vinted_service`` falls back to (0 calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services import vinted_service
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "accounting.seller_identity")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert row.value == vinted_service.default_seller_identity()
    assert row.value["legal_name"] == ""
    assert row.value["vat_registered"] is False
    assert row.value["country_code"] == ""


def test_seeded_vinted_invoicing_is_readable(engine) -> None:
    """The 0018 seed must be exactly the document ``vinted_service`` falls back to (0 calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services import vinted_service
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "accounting.vinted_invoicing")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert row.value == vinted_service.default_vinted_invoicing()
    assert row.value["enabled"] is False
    assert row.value["invoice_prefix"] == "VIN"
    assert row.value["next_invoice_number"] == 1
    assert row.value["issue_on"] == "CLEARED_AVAILABLE"


def test_seeded_vinted_listing_is_readable(engine) -> None:
    """The 0026 seed must be exactly the document ``vinted_service`` falls back to (0 calls)."""
    from app.db.base import get_session_factory
    from app.models.settings import AppSetting
    from app.services import vinted_service
    from sqlalchemy import select

    with get_session_factory()() as session:
        row = session.execute(
            select(AppSetting).where(AppSetting.key == "vinted.listing")
        ).scalar_one()

    assert isinstance(row.value, dict)
    assert row.value == vinted_service.default_vinted_listing()
    assert row.value["selling_account_id"] is None
    assert row.value["country"] == "GB"
    assert row.value["currency"] == "GBP"
    assert row.value["max_photos"] == 20
    assert row.value["publish_spacing_min_minutes"] == 8
    assert row.value["publish_timezone"] == "Europe/London"


def test_vinted_orders_lifecycle_check_rejects_unknown_states(engine) -> None:
    """The CHECK constraint refuses a lifecycle value outside the six known states."""
    insert = text(
        "INSERT INTO vinted_orders "
        "(dotb_order_id, lifecycle_state, item_count, first_seen_at, last_synced_at) "
        "VALUES ('order-check', :state, 0, '2026-12-21 00:00:00', '2026-12-21 00:00:00')"
    )

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(insert, {"state": "SHIPPED"})

    with engine.begin() as connection:
        connection.execute(insert, {"state": "DELIVERED_HOLD"})
        connection.execute(text("DELETE FROM vinted_orders WHERE dotb_order_id = 'order-check'"))


def test_vinted_invoices_guard_gross_and_uniqueness(engine) -> None:
    """``gross_cents = net_cents + vat_cents`` and both unique keys are enforced."""
    insert = text(
        "INSERT INTO vinted_invoices "
        "(invoice_number, doc_type, sequence_number, currency, net_cents, vat_cents, "
        "gross_cents, created_at, updated_at) VALUES "
        "(:number, :doc_type, :sequence, 'GBP', :net, :vat, :gross, "
        "'2026-12-21 00:00:00', '2026-12-21 00:00:00')"
    )

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                insert,
                {
                    "number": "VIN-BAD",
                    "doc_type": "INVOICE",
                    "sequence": 1,
                    "net": 1000,
                    "vat": 200,
                    "gross": 999,
                },
            )

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                insert,
                {
                    "number": "VIN-OK",
                    "doc_type": "NOT_A_DOC",
                    "sequence": 2,
                    "net": 1000,
                    "vat": 200,
                    "gross": 1200,
                },
            )

    with engine.begin() as connection:
        connection.execute(
            insert,
            {
                "number": "VIN-OK",
                "doc_type": "INVOICE",
                "sequence": 1,
                "net": 1000,
                "vat": 200,
                "gross": 1200,
            },
        )

    # Same invoice_number again is refused.
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                insert,
                {
                    "number": "VIN-OK",
                    "doc_type": "CREDIT_NOTE",
                    "sequence": 1,
                    "net": 1000,
                    "vat": 200,
                    "gross": 1200,
                },
            )

    # Same (doc_type, sequence_number) with a different number is refused too.
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                insert,
                {
                    "number": "VIN-OTHER",
                    "doc_type": "INVOICE",
                    "sequence": 1,
                    "net": 1000,
                    "vat": 200,
                    "gross": 1200,
                },
            )

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM vinted_invoices WHERE invoice_number = 'VIN-OK'"))


def test_vinted_migration_round_trips(tmp_path) -> None:
    """``0018`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "vinted.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    new_tables = {
        "vinted_accounts",
        "vinted_orders",
        "vinted_order_items",
        "vinted_events",
        "vinted_sync_runs",
        "vinted_invoices",
    }
    order_columns = {
        "dotb_order_id",
        "account_id",
        "buyer_login",
        "normalized_status",
        "lifecycle_state",
        "delivered_at",
        "estimated_clear_at",
        "cleared_at",
        "withdrawn_at",
        "payout_cents",
        "item_count",
        "first_seen_at",
        "last_synced_at",
        "raw",
    }

    def describe() -> tuple[set[str], set[str], set[str]]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                columns: set[str] = set()
                if "vinted_orders" in tables:
                    columns = {
                        row[1]
                        for row in connection.exec_driver_sql(
                            "PRAGMA table_info(vinted_orders)"
                        )
                    }
                setting_keys = {
                    row[0]
                    for row in connection.exec_driver_sql("SELECT key FROM app_settings")
                }
        finally:
            local.dispose()
        return tables, columns, setting_keys

    command.upgrade(config, "head")
    tables, columns, setting_keys = describe()
    assert new_tables <= tables
    assert order_columns <= columns
    assert {"accounting.seller_identity", "accounting.vinted_invoicing"} <= setting_keys

    command.downgrade(config, "0017")
    tables, columns, setting_keys = describe()
    assert not (new_tables & tables)
    assert not order_columns & columns
    assert "accounting.seller_identity" not in setting_keys
    assert "accounting.vinted_invoicing" not in setting_keys
    assert "products" in tables

    command.upgrade(config, "head")
    tables, columns, setting_keys = describe()
    assert new_tables <= tables
    assert order_columns <= columns
    assert {"accounting.seller_identity", "accounting.vinted_invoicing"} <= setting_keys


def test_vinted_0019_round_trips_and_backfills_settings(tmp_path) -> None:
    """``0019`` adds the VAT/snapshot columns, backfills the settings and reverses cleanly."""
    import json
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "vinted-0019.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def columns(table: str) -> set[str]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                return {
                    row[1]
                    for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")
                }
        finally:
            local.dispose()

    def indexes() -> set[str]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                return {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
        finally:
            local.dispose()

    def settings() -> dict[str, dict[str, object]]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                rows = connection.exec_driver_sql(
                    "SELECT key, value FROM app_settings WHERE key IN "
                    "('accounting.seller_identity', 'accounting.vinted_invoicing')"
                ).fetchall()
        finally:
            local.dispose()
        return {str(key): dict(json.loads(value)) for key, value in rows}

    command.upgrade(config, "head")
    assert "vat_treatment" in columns("products")
    assert "vat_treatment_override" in columns("vinted_order_items")
    assert {
        "tax_point_date",
        "related_invoice_id",
        "lines",
        "vat_breakdown",
        "notes",
    } <= columns("vinted_invoices")
    assert {"invoices_issued", "credit_notes_issued"} <= columns("vinted_sync_runs")
    assert "uq_vinted_invoices_order_doc" in indexes()
    documents = settings()
    assert documents["accounting.seller_identity"]["place_of_registration"] == ""
    invoicing_doc = documents["accounting.vinted_invoicing"]
    assert invoicing_doc["zero_rated_catalog_ids"] == []
    assert invoicing_doc["auto_issue_on_sync"] is False
    assert invoicing_doc["hold_unlinked_for_vat_review"] is True

    # An owner edit must survive the merge-when-missing backfill and the downgrade.
    local = create_engine(f"sqlite:///{db_path}")
    try:
        with local.begin() as connection:
            seller = settings()["accounting.seller_identity"]
            seller["legal_name"] = "Owner Edit Ltd"
            connection.exec_driver_sql(
                "UPDATE app_settings SET value = ? WHERE key = 'accounting.seller_identity'",
                (json.dumps(seller),),
            )
    finally:
        local.dispose()

    command.downgrade(config, "0018")
    assert "vat_treatment" not in columns("products")
    assert "vat_treatment_override" not in columns("vinted_order_items")
    assert "lines" not in columns("vinted_invoices")
    assert "tax_point_date" not in columns("vinted_invoices")
    assert "related_invoice_id" not in columns("vinted_invoices")
    assert "vat_breakdown" not in columns("vinted_invoices")
    assert "notes" not in columns("vinted_invoices")
    assert "invoices_issued" not in columns("vinted_sync_runs")
    assert "credit_notes_issued" not in columns("vinted_sync_runs")
    assert "uq_vinted_invoices_order_doc" not in indexes()
    downgraded = settings()
    assert "place_of_registration" not in downgraded["accounting.seller_identity"]
    assert downgraded["accounting.seller_identity"]["legal_name"] == "Owner Edit Ltd"
    assert "zero_rated_catalog_ids" not in downgraded["accounting.vinted_invoicing"]
    assert "auto_issue_on_sync" not in downgraded["accounting.vinted_invoicing"]
    assert "hold_unlinked_for_vat_review" not in downgraded["accounting.vinted_invoicing"]
    assert downgraded["accounting.vinted_invoicing"]["invoice_prefix"] == "VIN"

    command.upgrade(config, "head")
    assert "vat_treatment" in columns("products")
    assert "notes" in columns("vinted_invoices")
    assert "credit_notes_issued" in columns("vinted_sync_runs")
    assert "uq_vinted_invoices_order_doc" in indexes()
    upgraded = settings()
    assert upgraded["accounting.seller_identity"]["legal_name"] == "Owner Edit Ltd"
    assert "place_of_registration" in upgraded["accounting.seller_identity"]
    assert upgraded["accounting.vinted_invoicing"]["hold_unlinked_for_vat_review"] is True



def test_vinted_0019_guards_vat_treatments_and_allows_negative_credit_notes(engine) -> None:
    """Unknown VAT treatments are refused; a negated credit note inserts (no ``>= 0`` CHECK)."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO skus (code, prefix, sequence_number, status, created_at) "
                "VALUES ('SKU-9998', 'SKU', 9998, 'ASSIGNED', '2026-12-21 00:00:00')"
            )
        )
        sku_id = int(
            connection.execute(text("SELECT id FROM skus WHERE code = 'SKU-9998'")).scalar_one()
        )

    product_insert = text(
        "INSERT INTO products (sku_id, sku_code, vat_treatment, created_at, updated_at) "
        "VALUES (:sku, 'SKU-9998', :treatment, '2026-12-21 00:00:00', '2026-12-21 00:00:00')"
    )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(product_insert, {"sku": sku_id, "treatment": "NOPE"})
    with engine.begin() as connection:
        connection.execute(product_insert, {"sku": sku_id, "treatment": "ZERO"})

    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO vinted_orders (dotb_order_id, item_count, first_seen_at, "
                "last_synced_at) VALUES ('order-0019', 0, '2026-12-21 00:00:00', "
                "'2026-12-21 00:00:00')"
            )
        )
        order_id = int(
            connection.execute(
                text("SELECT id FROM vinted_orders WHERE dotb_order_id = 'order-0019'")
            ).scalar_one()
        )

    item_insert = text(
        "INSERT INTO vinted_order_items (order_id, dotb_order_item_id, "
        "vat_treatment_override, first_seen_at, last_synced_at) VALUES "
        "(:order, :item, :treatment, '2026-12-21 00:00:00', '2026-12-21 00:00:00')"
    )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                item_insert, {"order": order_id, "item": "item-bad", "treatment": "NOPE"}
            )
    with engine.begin() as connection:
        connection.execute(
            item_insert, {"order": order_id, "item": "item-bad", "treatment": "ZERO"}
        )

    invoice_insert = text(
        "INSERT INTO vinted_invoices "
        "(invoice_number, doc_type, sequence_number, currency, net_cents, vat_cents, "
        "gross_cents, created_at, updated_at) VALUES "
        "(:number, 'CREDIT_NOTE', :sequence, 'GBP', :net, :vat, :gross, "
        "'2026-12-21 00:00:00', '2026-12-21 00:00:00')"
    )
    with engine.begin() as connection:
        connection.execute(
            invoice_insert,
            {"number": "VCN-NEG", "sequence": 900, "net": -1000, "vat": -200, "gross": -1200},
        )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                invoice_insert,
                {"number": "VCN-ODD", "sequence": 901, "net": -1000, "vat": -200, "gross": -1199},
            )

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM vinted_invoices WHERE invoice_number = 'VCN-NEG'"))
        connection.execute(
            text("DELETE FROM vinted_order_items WHERE dotb_order_item_id = 'item-bad'")
        )
        connection.execute(text("DELETE FROM vinted_orders WHERE dotb_order_id = 'order-0019'"))
        connection.execute(text("DELETE FROM products WHERE sku_code = 'SKU-9998'"))
        connection.execute(text("DELETE FROM skus WHERE code = 'SKU-9998'"))


def test_vinted_payouts_0020_migration_round_trips(tmp_path) -> None:
    """``0020`` adds the payout ledger and the dispatch channel, and downgrades cleanly."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "payouts.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], set[str], str]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                indexes = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                dispatch_sql = str(
                    connection.exec_driver_sql(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name='dispatch_units'"
                    ).scalar_one()
                )
        finally:
            local.dispose()
        return tables, indexes, dispatch_sql

    def columns(table: str) -> set[str]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                return {
                    row[1]
                    for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")
                }
        finally:
            local.dispose()

    command.upgrade(config, "head")
    tables, indexes, dispatch_sql = describe()
    assert {"vinted_payouts", "vinted_payout_adjustments"} <= tables
    assert {
        "payout_date",
        "amount_cents",
        "currency",
        "source",
        "bank_reference",
        "row_hash",
        "allocated_orders_cents",
        "adjustments_cents",
        "difference_cents",
    } <= columns("vinted_payouts")
    assert {
        "vinted_payout_id",
        "adjustment_type",
        "description",
        "amount_cents",
        "created_at",
    } <= columns("vinted_payout_adjustments")
    assert "vinted_payout_id" in columns("vinted_orders")
    assert "tax_point_source" in columns("vinted_invoices")
    assert "channel" in columns("dispatch_units")
    assert "uq_dispatch_units_channel_order_sku" in dispatch_sql
    assert "uq_dispatch_units_order_sku" not in dispatch_sql
    assert "ck_dispatch_units_channel" in dispatch_sql
    assert "ix_dispatch_units_channel_picked" in indexes
    assert "ix_vinted_orders_payout" in indexes
    assert "ix_vinted_payout_adjustments_payout" in indexes

    command.downgrade(config, "0019")
    tables, indexes, dispatch_sql = describe()
    assert not ({"vinted_payouts", "vinted_payout_adjustments"} & tables)
    assert "vinted_payout_id" not in columns("vinted_orders")
    assert "tax_point_source" not in columns("vinted_invoices")
    assert "channel" not in columns("dispatch_units")
    assert "uq_dispatch_units_order_sku" in dispatch_sql
    assert "uq_dispatch_units_channel_order_sku" not in dispatch_sql
    assert "ix_dispatch_units_channel_picked" not in indexes

    command.upgrade(config, "head")
    tables, indexes, dispatch_sql = describe()
    assert {"vinted_payouts", "vinted_payout_adjustments"} <= tables
    assert "tax_point_source" in columns("vinted_invoices")
    assert "uq_dispatch_units_channel_order_sku" in dispatch_sql


def test_vinted_0020_guards_the_payout_arithmetic_and_the_dispatch_channel(engine) -> None:
    """The difference CHECK, the row_hash unique key and the channel CHECK all bite."""
    payout_insert = text(
        "INSERT INTO vinted_payouts "
        "(payout_date, amount_cents, currency, source, row_hash, allocated_orders_cents, "
        "adjustments_cents, difference_cents, created_at) VALUES "
        "('2026-12-21 00:00:00', :amount, 'GBP', 'MANUAL', :hash, :allocated, :adjustments, "
        ":difference, '2026-12-21 00:00:00')"
    )
    valid = {
        "amount": 3500,
        "hash": "hash-valid",
        "allocated": 3800,
        "adjustments": -300,
        "difference": 0,
    }
    with engine.begin() as connection:
        connection.execute(payout_insert, valid)

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(payout_insert, {**valid, "hash": "hash-bad", "difference": 1})
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(payout_insert, {**valid, "allocated": 3000, "difference": 800})
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(payout_insert, valid)

    with engine.begin() as connection:
        payout_id = int(
            connection.execute(
                text("SELECT id FROM vinted_payouts WHERE row_hash = 'hash-valid'")
            ).scalar_one()
        )
        connection.execute(
            text(
                "INSERT INTO vinted_payout_adjustments (vinted_payout_id, adjustment_type, "
                "description, amount_cents, created_at) VALUES "
                f"({payout_id}, 'PROMO_FEE', '', -300, '2026-12-21 00:00:00')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO skus (code, prefix, sequence_number, status, created_at) "
                "VALUES ('SKU-0020', 'SKU', 990020, 'ASSIGNED', '2026-12-21 00:00:00')"
            )
        )
        sku_id = int(
            connection.execute(text("SELECT id FROM skus WHERE code = 'SKU-0020'")).scalar_one()
        )
        connection.execute(
            text(
                "INSERT INTO products (sku_id, sku_code, created_at, updated_at) "
                "VALUES (:sku, 'SKU-0020', '2026-12-21 00:00:00', '2026-12-21 00:00:00')"
            ),
            {"sku": sku_id},
        )
        product_id = int(
            connection.execute(
                text("SELECT id FROM products WHERE sku_code = 'SKU-0020'")
            ).scalar_one()
        )

    dispatch_insert = text(
        "INSERT INTO dispatch_units (product_id, sku_code, channel, ebay_order_id, "
        "marketplace_id, quantity, created_at, updated_at) VALUES "
        "(:product, 'SKU-0020', :channel, :order_id, 'EBAY_GB', 1, '2026-12-21 00:00:00', "
        "'2026-12-21 00:00:00')"
    )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                dispatch_insert,
                {"product": product_id, "channel": "AMAZON", "order_id": "order-x"},
            )

    # The same order id fits once per channel (the new unique key carries the channel).
    with engine.begin() as connection:
        connection.execute(
            dispatch_insert,
            {"product": product_id, "channel": "EBAY", "order_id": "order-shared"},
        )
        connection.execute(
            dispatch_insert,
            {"product": product_id, "channel": "VINTED", "order_id": "order-shared"},
        )
    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                dispatch_insert,
                {"product": product_id, "channel": "VINTED", "order_id": "order-shared"},
            )

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM dispatch_units WHERE sku_code = 'SKU-0020'"))
        connection.execute(text("DELETE FROM products WHERE sku_code = 'SKU-0020'"))
        connection.execute(text("DELETE FROM skus WHERE code = 'SKU-0020'"))
        connection.execute(
            text("DELETE FROM vinted_payout_adjustments WHERE vinted_payout_id = :id"),
            {"id": payout_id},
        )
        connection.execute(text("DELETE FROM vinted_payouts WHERE row_hash = 'hash-valid'"))



def test_ebay_category_conditions_0021_migration_round_trips(tmp_path) -> None:
    """``0021`` adds the persisted condition grades (the write-through metadata cache)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "conditions.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], set[str], str, set[str]]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                indexes = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                table_sql = str(
                    connection.exec_driver_sql(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name='ebay_category_conditions'"
                    ).scalar_one_or_none()
                    or ""
                )
                columns = {
                    row[1]
                    for row in connection.exec_driver_sql(
                        "PRAGMA table_info(ebay_category_conditions)"
                    )
                }
        finally:
            local.dispose()
        return tables, indexes, table_sql, columns

    command.upgrade(config, "head")
    tables, indexes, table_sql, columns = describe()
    assert "ebay_category_conditions" in tables
    assert {
        "marketplace_id",
        "category_id",
        "condition_id",
        "condition_code",
        "label",
        "fetched_at",
    } <= columns
    assert "uq_ebay_category_conditions_marketplace_category_condition" in table_sql
    assert "ck_ebay_category_conditions_condition_id_positive" in table_sql
    assert "ix_ebay_category_conditions_category" in indexes

    command.downgrade(config, "0020")
    tables, indexes, _table_sql, _columns = describe()
    assert "ebay_category_conditions" not in tables
    assert "ix_ebay_category_conditions_category" not in indexes

    command.upgrade(config, "head")
    tables, _indexes, _table_sql, _columns = describe()
    assert "ebay_category_conditions" in tables


def test_prompt_v3_guardrails_0022_merges_idempotently_and_downgrades_narrowly(tmp_path) -> None:
    """``0022`` adds both flags without clobbering a custom document or explicit ``false``."""
    import json
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "prompt_v3.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    local = create_engine(f"sqlite:///{db_path}")

    def read_doc() -> dict | None:
        with local.connect() as connection:
            row = connection.execute(
                text("SELECT value FROM app_settings WHERE key = 'listing.seo_rules'")
            ).first()
        if row is None:
            return None
        return json.loads(row[0]) if isinstance(row[0], str) else row[0]

    try:
        command.upgrade(config, "0021")
        custom = {
            "title_max_chars": 70,
            "seo_optimize": True,
            "forbid_server_ram_contradictions": False,
            "custom_rule": "keep-me",
        }
        with local.begin() as connection:
            connection.execute(
                text("UPDATE app_settings SET value = :value WHERE key = 'listing.seo_rules'"),
                {"value": json.dumps(custom)},
            )

        command.upgrade(config, "head")
        merged = read_doc()
        assert merged is not None
        assert merged["forbid_accessory_title_mentions"] is True
        assert merged["forbid_server_ram_contradictions"] is False
        assert merged["title_max_chars"] == 70
        assert merged["custom_rule"] == "keep-me"

        command.upgrade(config, "head")
        assert read_doc() == merged  # idempotent

        command.downgrade(config, "0021")
        downgraded = read_doc()
        assert downgraded is not None
        assert "forbid_accessory_title_mentions" not in downgraded
        assert "forbid_server_ram_contradictions" not in downgraded
        assert downgraded["title_max_chars"] == 70
        assert downgraded["custom_rule"] == "keep-me"

        command.upgrade(config, "head")
        remerged = read_doc()
        assert remerged is not None
        assert remerged["forbid_accessory_title_mentions"] is True
        assert remerged["forbid_server_ram_contradictions"] is True
        assert remerged["custom_rule"] == "keep-me"

        command.downgrade(config, "0021")
        with local.begin() as connection:
            connection.execute(
                text("UPDATE app_settings SET value = 'not-json' WHERE key = 'listing.seo_rules'")
            )
        command.upgrade(config, "head")
        repaired = read_doc()
        assert repaired is not None
        assert repaired["forbid_accessory_title_mentions"] is True
        assert repaired["forbid_server_ram_contradictions"] is True
        assert "custom_rule" not in repaired

        command.downgrade(config, "0021")
        with local.begin() as connection:
            connection.execute(text("DELETE FROM app_settings WHERE key = 'listing.seo_rules'"))
        command.upgrade(config, "head")
        restored = read_doc()
        assert restored is not None
        assert restored["forbid_accessory_title_mentions"] is True
        assert restored["forbid_server_ram_contradictions"] is True
    finally:
        local.dispose()


def test_dispatch_stages_0023_adds_and_drops_its_columns(tmp_path) -> None:
    """``0023`` adds the pack/dispatch stamps and carrier details, and downgrades cleanly."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "dispatch_stages.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], set[str], set[str]]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                indexes = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                columns = {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(dispatch_units)")
                }
                table_sql = str(
                    connection.exec_driver_sql(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name='dispatch_units'"
                    ).scalar_one()
                )
        finally:
            local.dispose()
        return indexes, columns, table_sql

    command.upgrade(config, "head")
    indexes, columns, table_sql = describe()
    assert {"packed_at", "dispatched_at", "carrier_name", "tracking_code"} <= columns
    assert "ix_dispatch_units_channel_dispatched" in indexes
    # The 0020 constraints survive: plain ADD COLUMN never rebuilds the table.
    assert "ck_dispatch_units_channel" in table_sql
    assert "ck_dispatch_units_quantity_positive" in table_sql
    assert "uq_dispatch_units_channel_order_sku" in table_sql

    command.downgrade(config, "0022")
    indexes, columns, table_sql = describe()
    assert not ({"packed_at", "dispatched_at", "carrier_name", "tracking_code"} & columns)
    assert "ix_dispatch_units_channel_dispatched" not in indexes
    assert "ix_dispatch_units_channel_picked" in indexes
    assert "ck_dispatch_units_channel" in table_sql
    # The pick history is not part of this revision.
    assert "picked_at" in columns

    command.upgrade(config, "head")
    indexes, columns, _table_sql = describe()
    assert "dispatched_at" in columns
    assert "ix_dispatch_units_channel_dispatched" in indexes


def test_model_lookup_cache_0024_round_trips(tmp_path) -> None:
    """``0024`` adds the two caches and ``ai_generations.resolved_facts``, and drops them."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "model_lookup_cache.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], set[str], set[str], str]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                indexes = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='index'"
                    )
                }
                generation_columns = {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(ai_generations)")
                }
                lookup_sql = str(
                    connection.exec_driver_sql(
                        "SELECT group_concat(sql, ';') FROM sqlite_master "
                        "WHERE type='table' AND name IN ('ai_model_lookups', 'ai_identifications')"
                    ).scalar_one_or_none()
                    or ""
                )
        finally:
            local.dispose()
        return tables, indexes, generation_columns, lookup_sql

    command.upgrade(config, "head")
    tables, indexes, generation_columns, lookup_sql = describe()
    assert {"ai_identifications", "ai_model_lookups"} <= tables
    assert "resolved_facts" in generation_columns
    assert "ix_ai_model_lookups_brand_matched_code" in indexes
    assert "ix_ai_identifications_product_created" in indexes
    assert "uq_ai_model_lookups_lookup_key" in lookup_sql
    assert "uq_ai_identifications_product_photo_version" in lookup_sql

    command.downgrade(config, "0023")
    tables, indexes, generation_columns, _lookup_sql = describe()
    assert not ({"ai_identifications", "ai_model_lookups"} & tables)
    assert "resolved_facts" not in generation_columns
    assert "ix_ai_model_lookups_brand_matched_code" not in indexes
    # The pre-existing AI audit trail is untouched by the downgrade.
    assert "aux_provider_calls" in generation_columns

    command.upgrade(config, "head")
    tables, indexes, generation_columns, _lookup_sql = describe()
    assert {"ai_identifications", "ai_model_lookups"} <= tables
    assert "resolved_facts" in generation_columns
    assert "ix_ai_model_lookups_matched" in indexes


def test_dispatch_label_and_buyer_0025_backfills_history_and_round_trips(tmp_path) -> None:
    """``0025`` adds the label stamp + buyer details, backfills eBay history and drops them.

    The backfill is the load-bearing part: a row the orders feed had already auto-dispatched was
    dispatched *because* the feed said ``FULFILLED``, so the label it was missing must appear.
    A Vinted row dispatched by hand proves nothing about postage and is deliberately left alone.
    """
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "dispatch_label_and_buyer.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], dict[str, dict[str, str | None]], str]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                columns = {
                    row[1]
                    for row in connection.exec_driver_sql("PRAGMA table_info(dispatch_units)")
                }
                rows = {}
                if {"label_purchased_at", "buyer_name", "buyer_postcode"} <= columns:
                    rows = {
                        str(row[0]): {
                            "label_purchased_at": row[1],
                            "buyer_name": row[2],
                            "buyer_postcode": row[3],
                        }
                        for row in connection.exec_driver_sql(
                            "SELECT ebay_order_id, label_purchased_at, buyer_name, "
                            "buyer_postcode FROM dispatch_units"
                        )
                    }
                table_sql = str(
                    connection.exec_driver_sql(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='table' AND name='dispatch_units'"
                    ).scalar_one()
                )
        finally:
            local.dispose()
        return columns, rows, table_sql

    command.upgrade(config, "0024")
    seeded = create_engine(f"sqlite:///{db_path}")
    try:
        with seeded.begin() as connection:
            for order_id, channel, dispatched in (
                ("EBAY-SENT", "EBAY", "2026-12-02 10:00:00.000000"),
                ("EBAY-OPEN", "EBAY", None),
                ("VINTED-SENT", "VINTED", "2026-12-02 10:00:00.000000"),
            ):
                connection.exec_driver_sql(
                    "INSERT INTO dispatch_units (product_id, sku_code, channel, ebay_order_id, "
                    "marketplace_id, quantity, picked_at, packed_at, dispatched_at, "
                    "created_at, updated_at) VALUES (1, 'SKU-0001', ?, ?, 'EBAY_US', 1, "
                    "?, ?, ?, '2026-12-01 09:00:00.000000', '2026-12-02 10:00:00.000000')",
                    (channel, order_id, dispatched, dispatched, dispatched),
                )
    finally:
        seeded.dispose()

    command.upgrade(config, "head")
    columns, rows, table_sql = describe()
    assert {"label_purchased_at", "buyer_name", "buyer_postcode"} <= columns
    # The auto-dispatched eBay row gets the label that caused its dispatch.
    assert rows["EBAY-SENT"]["label_purchased_at"] == "2026-12-02 10:00:00.000000"
    assert rows["EBAY-SENT"]["buyer_name"] is None
    # An open eBay row and a hand-dispatched Vinted row are not touched.
    assert rows["EBAY-OPEN"]["label_purchased_at"] is None
    assert rows["VINTED-SENT"]["label_purchased_at"] is None
    # Plain ADD COLUMN never rebuilds the table, so 0020's CHECKs still stand.
    assert "ck_dispatch_units_channel" in table_sql
    assert "ck_dispatch_units_quantity_positive" in table_sql

    command.downgrade(config, "0024")
    columns, _rows, table_sql = describe()
    assert not ({"label_purchased_at", "buyer_name", "buyer_postcode"} & columns)
    assert "ck_dispatch_units_channel" in table_sql
    # The stage stamps are not part of this revision.
    assert {"picked_at", "packed_at", "dispatched_at"} <= columns

    command.upgrade(config, "head")
    columns, _rows, _table_sql = describe()
    assert "label_purchased_at" in columns


def test_ebay_category_conditions_0021_guards_uniqueness_and_positive_ids(engine) -> None:
    """The unique key stops a duplicate grade and the CHECK stops a non-positive id."""
    insert = text(
        "INSERT INTO ebay_category_conditions "
        "(marketplace_id, category_id, condition_id, condition_code, label, fetched_at) "
        "VALUES ('EBAY_GB', '184979', :condition_id, :condition_code, :label, "
        "'2026-12-24 10:00:00')"
    )
    valid = {"condition_id": 3000, "condition_code": "USED_EXCELLENT", "label": "Used"}
    with engine.begin() as connection:
        connection.execute(insert, valid)

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(insert, valid)  # same (marketplace, category, grade)

    with pytest.raises(IntegrityError):
        with engine.begin() as connection:
            connection.execute(
                insert,
                {"condition_id": 0, "condition_code": "NEW", "label": "New"},
            )

    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM ebay_category_conditions WHERE category_id = '184979'")
        )


def test_vinted_listings_migration_round_trips(tmp_path) -> None:
    """``0026`` must upgrade, downgrade cleanly and upgrade again on a fresh database."""
    import json
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    backend_root = Path(__file__).resolve().parents[1]
    db_path = tmp_path / "vinted_listings.db"
    config = Config(str(backend_root / "alembic.ini"))
    config.set_main_option("script_location", str(backend_root / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    def describe() -> tuple[set[str], dict[str, set[str]], dict[str, object]]:
        local = create_engine(f"sqlite:///{db_path}")
        try:
            with local.connect() as connection:
                tables = {
                    row[0]
                    for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                columns: dict[str, set[str]] = {}
                for table in ("vinted_listings", "vinted_accounts", "vinted_sync_runs"):
                    if table in tables:
                        columns[table] = {
                            row[1]
                            for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")
                        }
                setting = connection.execute(
                    text("SELECT value FROM app_settings WHERE key = 'vinted.listing'")
                ).scalar()
        finally:
            local.dispose()
        return tables, columns, json.loads(setting) if setting else {}

    command.upgrade(config, "head")
    tables, columns, document = describe()
    assert "vinted_listings" in tables
    assert {
        "dotb_item_id",
        "vinted_id",
        "status",
        "photos_synced",
        "item_payload",
        "publish_at",
    } <= columns["vinted_listings"]
    assert {"is_selling", "is_default_selling"} <= columns["vinted_accounts"]
    assert {"listings_fetched", "listings_upserted"} <= columns["vinted_sync_runs"]
    assert document["publish_spacing_min_minutes"] == 8

    # The status CHECK constraint and the ``dotb_item_id`` UNIQUE both bite.
    insert = text(
        "INSERT INTO vinted_listings "
        "(dotb_item_id, source, status, photos_synced, attempts, first_seen_at, "
        "last_synced_at, created_at, updated_at) VALUES "
        "(:dotb_item_id, 'LOCAL', :status, 0, 0, '2026-12-28 10:00:00', "
        "'2026-12-28 10:00:00', '2026-12-28 10:00:00', '2026-12-28 10:00:00')"
    )
    local = create_engine(f"sqlite:///{db_path}")
    try:
        with local.begin() as connection:
            connection.execute(insert, {"dotb_item_id": "item-1", "status": "PENDING"})
        with pytest.raises(IntegrityError):
            with local.begin() as connection:
                connection.execute(insert, {"dotb_item_id": "item-1", "status": "PENDING"})
        with pytest.raises(IntegrityError):
            with local.begin() as connection:
                connection.execute(insert, {"dotb_item_id": "item-2", "status": "NOPE"})
    finally:
        local.dispose()

    command.downgrade(config, "0025")
    tables, columns, document = describe()
    assert "vinted_listings" not in tables
    assert "is_selling" not in columns["vinted_accounts"]
    assert "listings_fetched" not in columns["vinted_sync_runs"]
    assert document == {}
    assert "vinted_accounts" in tables

    command.upgrade(config, "head")
    tables, columns, document = describe()
    assert "vinted_listings" in tables
    assert {"is_selling", "is_default_selling"} <= columns["vinted_accounts"]
    assert document["publish_spacing_min_minutes"] == 8
