"""align photo / ingestion enums with plan §3.4

Step 1 shipped a slightly different vocabulary than PLAN.md §3.4 ("canonical status
enums"): photos were ``INGESTED/PROCESSED/UNASSIGNED/SKIPPED`` instead of
``ORPHAN/INGESTED/EXCLUDED/UPLOADED/UPLOAD_FAILED``, the capture-time source had
``FILE_MTIME/MANUAL/INGEST_TIME`` instead of ``FILENAME/MTIME``, ingestion runs were
triggered by ``WATCHER/CLI`` instead of ``WATCH/STARTUP`` and used
``photos_imported/photos_grouped`` instead of ``files_processed/photos_linked/
photos_orphaned``.

SQLite cannot alter a ``CHECK`` constraint in place, so both tables are rebuilt with
``CREATE TABLE …__step3 → INSERT … SELECT → DROP → RENAME``. Row data is preserved
(both tables are empty in practice — Step 3 is their first writer). Indexes are
recreated afterwards because dropping a SQLite table drops its indexes.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08 18:05:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op


revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_PHOTOS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    product_id INTEGER,
    status VARCHAR(32) DEFAULT 'INGESTED' NOT NULL,
    original_path VARCHAR(512) NOT NULL,
    stored_path VARCHAR(512) NOT NULL,
    thumbnail_path VARCHAR(512),
    filename VARCHAR(255) NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    file_size_bytes BIGINT NOT NULL,
    width INTEGER,
    height INTEGER,
    captured_at DATETIME,
    captured_at_source VARCHAR(32),
    sort_index INTEGER DEFAULT 0 NOT NULL,
    is_primary BOOLEAN DEFAULT 0 NOT NULL,
    qr_code VARCHAR(64),
    is_qr_boundary BOOLEAN DEFAULT 0 NOT NULL,
    r2_key VARCHAR(512),
    r2_url VARCHAR(1024),
    r2_uploaded_at DATETIME,
    ingested_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_photos_file_size_non_negative CHECK (file_size_bytes >= 0),
    CONSTRAINT ck_photos_sort_index_non_negative CHECK (sort_index >= 0),
    FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE CASCADE,
    CONSTRAINT uq_photos_sha256 UNIQUE (sha256),
    CONSTRAINT uq_photos_stored_path UNIQUE (stored_path),
    CONSTRAINT ck_photos_status CHECK (status IN ({status_values})),
    CONSTRAINT ck_photos_captured_at_source CHECK (
        captured_at_source IN ({source_values})
    )
)
"""

PHOTOS_INDEXES = (
    "CREATE INDEX ix_photos_ingested_at ON photos (ingested_at)",
    "CREATE INDEX ix_photos_product_sort ON photos (product_id, sort_index)",
    "CREATE INDEX ix_photos_qr_code ON photos (qr_code)",
    "CREATE INDEX ix_photos_status ON photos (status)",
)

STATUS_VALUES_NEW = "'ORPHAN', 'INGESTED', 'EXCLUDED', 'UPLOADED', 'UPLOAD_FAILED'"
STATUS_VALUES_LEGACY = "'INGESTED', 'PROCESSED', 'UNASSIGNED', 'SKIPPED'"
SOURCE_VALUES_NEW = "'EXIF', 'FILENAME', 'MTIME'"
SOURCE_VALUES_LEGACY = "'EXIF', 'FILE_MTIME', 'MANUAL', 'INGEST_TIME'"


_INGESTION_RUNS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    "trigger" VARCHAR(32) DEFAULT '{trigger_default}' NOT NULL,
    status VARCHAR(32) DEFAULT 'RUNNING' NOT NULL,
    started_at DATETIME NOT NULL,
    finished_at DATETIME,
    files_seen INTEGER DEFAULT 0 NOT NULL,
    {processed_column} INTEGER DEFAULT 0 NOT NULL,
    {linked_column} INTEGER DEFAULT 0 NOT NULL,
{orphaned_line}    duplicates_skipped INTEGER DEFAULT 0 NOT NULL,
    products_created INTEGER DEFAULT 0 NOT NULL,
    error_count INTEGER DEFAULT 0 NOT NULL,
    last_error TEXT,
    details JSON,
    PRIMARY KEY (id),
    CONSTRAINT ck_ingestion_runs_error_count_non_negative CHECK (error_count >= 0),
    CONSTRAINT ck_ingestion_runs_trigger CHECK ("trigger" IN ({trigger_values})),
    CONSTRAINT ck_ingestion_runs_status CHECK (
        status IN ('RUNNING', 'COMPLETED', 'COMPLETED_WITH_ERRORS', 'FAILED')
    )
)
"""

INGESTION_RUNS_INDEXES = (
    "CREATE INDEX ix_ingestion_runs_started_at ON ingestion_runs (started_at)",
    "CREATE INDEX ix_ingestion_runs_status ON ingestion_runs (status)",
)

#: Column list of ``ingestion_runs`` before the rename (rev 0001) and after (0002).
RUN_COLUMNS_LEGACY = (
    'id, "trigger", status, started_at, finished_at, files_seen, photos_imported, '
    "photos_grouped, duplicates_skipped, products_created, error_count, last_error, details"
)
RUN_COLUMNS_NEW = (
    'id, "trigger", status, started_at, finished_at, files_seen, files_processed, '
    "photos_linked, photos_orphaned, duplicates_skipped, products_created, error_count, "
    "last_error, details"
)


def _photos_ddl(table: str, status_values: str, source_values: str) -> str:
    return _PHOTOS_TEMPLATE.format(
        table=table, status_values=status_values, source_values=source_values
    )


def _runs_ddl(
    table: str,
    *,
    processed_column: str,
    linked_column: str,
    orphaned_column: str | None,
    trigger_values: str,
    trigger_default: str,
) -> str:
    orphaned_line = (
        f"    {orphaned_column} INTEGER DEFAULT 0 NOT NULL,\n" if orphaned_column else ""
    )
    return _INGESTION_RUNS_TEMPLATE.format(
        table=table,
        trigger_default=trigger_default,
        processed_column=processed_column,
        linked_column=linked_column,
        orphaned_line=orphaned_line,
        trigger_values=trigger_values,
    )


def upgrade() -> None:
    """Rebuild ``photos`` and ``ingestion_runs`` with the canonical Step 3 vocabulary."""
    op.execute("DROP TABLE IF EXISTS photos__step3")
    op.execute(_photos_ddl("photos__step3", STATUS_VALUES_NEW, SOURCE_VALUES_NEW))
    # Same column list and order as rev 0001; the two enum columns are translated
    # because legacy rows would violate the new CHECK constraints.
    op.execute(
        """
        INSERT INTO photos__step3
        SELECT
            id, product_id,
            CASE status
                WHEN 'UNASSIGNED' THEN 'ORPHAN'
                WHEN 'SKIPPED' THEN 'EXCLUDED'
                WHEN 'PROCESSED' THEN 'INGESTED'
                ELSE status
            END,
            original_path, stored_path, thumbnail_path, filename, sha256,
            file_size_bytes, width, height, captured_at,
            CASE captured_at_source
                WHEN 'FILE_MTIME' THEN 'MTIME'
                WHEN 'INGEST_TIME' THEN 'MTIME'
                WHEN 'MANUAL' THEN 'MTIME'
                ELSE captured_at_source
            END,
            sort_index, is_primary, qr_code, is_qr_boundary,
            r2_key, r2_url, r2_uploaded_at, ingested_at
        FROM photos
        """
    )
    op.execute("DROP TABLE photos")
    op.execute("ALTER TABLE photos__step3 RENAME TO photos")
    for statement in PHOTOS_INDEXES:
        op.execute(statement)

    op.execute("DROP TABLE IF EXISTS ingestion_runs__step3")
    op.execute(
        _runs_ddl(
            "ingestion_runs__step3",
            processed_column="files_processed",
            linked_column="photos_linked",
            orphaned_column="photos_orphaned",
            trigger_values="'WATCH', 'STARTUP', 'MANUAL'",
            trigger_default="WATCH",
        )
    )
    op.execute(
        f"INSERT INTO ingestion_runs__step3 ({RUN_COLUMNS_NEW}) "
        'SELECT id, CASE "trigger" '
        "WHEN 'WATCHER' THEN 'WATCH' "
        "WHEN 'CLI' THEN 'STARTUP' "
        "ELSE \"trigger\" END, "
        "status, started_at, finished_at, files_seen, photos_imported, photos_grouped, 0, "
        "duplicates_skipped, products_created, error_count, last_error, details "
        "FROM ingestion_runs"
    )
    op.execute("DROP TABLE ingestion_runs")
    op.execute("ALTER TABLE ingestion_runs__step3 RENAME TO ingestion_runs")
    for statement in INGESTION_RUNS_INDEXES:
        op.execute(statement)


def downgrade() -> None:
    """Restore the Step 1 vocabulary (rows survive; ``photos_orphaned`` is dropped)."""
    op.execute("DROP TABLE IF EXISTS photos__legacy")
    op.execute(_photos_ddl("photos__legacy", STATUS_VALUES_LEGACY, SOURCE_VALUES_LEGACY))
    op.execute(
        """
        INSERT INTO photos__legacy
        SELECT
            id, product_id,
            CASE status
                WHEN 'ORPHAN' THEN 'UNASSIGNED'
                WHEN 'EXCLUDED' THEN 'SKIPPED'
                WHEN 'UPLOADED' THEN 'PROCESSED'
                WHEN 'UPLOAD_FAILED' THEN 'PROCESSED'
                ELSE status
            END,
            original_path, stored_path, thumbnail_path, filename, sha256,
            file_size_bytes, width, height, captured_at,
            CASE captured_at_source
                WHEN 'MTIME' THEN 'FILE_MTIME'
                WHEN 'FILENAME' THEN 'INGEST_TIME'
                ELSE captured_at_source
            END,
            sort_index, is_primary, qr_code, is_qr_boundary,
            r2_key, r2_url, r2_uploaded_at, ingested_at
        FROM photos
        """
    )
    op.execute("DROP TABLE photos")
    op.execute("ALTER TABLE photos__legacy RENAME TO photos")
    for statement in PHOTOS_INDEXES:
        op.execute(statement)

    op.execute("DROP TABLE IF EXISTS ingestion_runs__legacy")
    op.execute(
        _runs_ddl(
            "ingestion_runs__legacy",
            processed_column="photos_imported",
            linked_column="photos_grouped",
            orphaned_column=None,
            trigger_values="'WATCHER', 'MANUAL', 'CLI'",
            trigger_default="WATCHER",
        )
    )
    op.execute(
        f"INSERT INTO ingestion_runs__legacy ({RUN_COLUMNS_LEGACY}) "
        'SELECT id, CASE "trigger" '
        "WHEN 'WATCH' THEN 'WATCHER' "
        "WHEN 'STARTUP' THEN 'CLI' "
        "ELSE \"trigger\" END, "
        "status, started_at, finished_at, files_seen, files_processed, photos_linked, "
        "duplicates_skipped, products_created, error_count, last_error, details "
        "FROM ingestion_runs"
    )
    op.execute("DROP TABLE ingestion_runs")
    op.execute("ALTER TABLE ingestion_runs__legacy RENAME TO ingestion_runs")
    for statement in INGESTION_RUNS_INDEXES:
        op.execute(statement)
