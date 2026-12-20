"""Daily SQLite backups: the ``backup_runs`` audit table

Roadmap P2-11 snapshots the live database into a private Cloudflare R2 bucket once a day
(``R2_BACKUP_*`` settings) and on demand from the Settings page. This revision adds the one
table the backup service writes:

* ``backup_runs`` — one row per attempt: who triggered it (``SCHEDULED`` / ``MANUAL``),
  the ``RUNNING`` → ``SUCCEEDED`` / ``FAILED`` status, the bucket and object key, the
  uncompressed and compressed byte counts, the archive's SHA-256, how many tables the
  snapshot held, the duration and the error message of a failed attempt.

Downgrade drops the table, so ``upgrade head`` → ``downgrade -1`` → ``upgrade head``
round-trips cleanly.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-19 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BACKUP_TRIGGER_VALUES = ("SCHEDULED", "MANUAL")
BACKUP_STATUS_VALUES = ("RUNNING", "SUCCEEDED", "FAILED")


def _in_clause(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    """Create ``backup_runs`` with its enum CHECK constraints and indexes."""
    op.create_table(
        "backup_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trigger", sa.String(length=32), nullable=False, server_default="MANUAL"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="RUNNING"),
        sa.Column("bucket", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("object_key", sa.String(length=512), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("compressed_bytes", sa.Integer(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("table_count", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            f"trigger IN ({_in_clause(BACKUP_TRIGGER_VALUES)})",
            name="ck_backup_runs_trigger",
        ),
        sa.CheckConstraint(
            f"status IN ({_in_clause(BACKUP_STATUS_VALUES)})",
            name="ck_backup_runs_status",
        ),
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0",
            name="ck_backup_runs_size_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "compressed_bytes IS NULL OR compressed_bytes >= 0",
            name="ck_backup_runs_compressed_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="ck_backup_runs_duration_ms_non_negative",
        ),
    )
    op.create_index("ix_backup_runs_started_at", "backup_runs", ["started_at"])
    op.create_index("ix_backup_runs_status", "backup_runs", ["status"])


def downgrade() -> None:
    """Drop the backup audit table."""
    op.drop_index("ix_backup_runs_status", table_name="backup_runs")
    op.drop_index("ix_backup_runs_started_at", table_name="backup_runs")
    op.drop_table("backup_runs")
