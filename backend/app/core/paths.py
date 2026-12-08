"""Filesystem layout for runtime data.

All mutable state lives under a single ``data/`` root so the whole working set can be
backed up, inspected or deleted in one move:

    data/
      inbox/            photos dropped here by the user (Step 3 watcher)
      processed/        normalised photos + _unassigned bucket
      derived/thumbs/   generated thumbnails
      derived/ai/       vision-model cache / debug artefacts
      labels/           generated QR label PDFs
      db/               SQLite database (WAL)
      logs/             rotating log files
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.core.config import get_settings

#: Directories created on startup; kept as a module constant so tests can assert on it.
SUBDIRECTORIES: tuple[str, ...] = (
    "inbox",
    "processed",
    "derived",
    "derived/thumbs",
    "derived/ai",
    "labels",
    "db",
    "logs",
)


@dataclass(frozen=True, slots=True)
class DataPaths:
    """Resolved absolute paths for every runtime directory."""

    root: Path
    inbox: Path
    processed: Path
    derived: Path
    derived_thumbs: Path
    derived_ai: Path
    labels: Path
    db: Path
    logs: Path

    @property
    def directories(self) -> tuple[Path, ...]:
        return (
            self.root,
            self.inbox,
            self.processed,
            self.derived,
            self.derived_thumbs,
            self.derived_ai,
            self.labels,
            self.db,
            self.logs,
        )

    @property
    def database_file(self) -> Path:
        return self.db / "app.db"

    @property
    def unassigned_photos(self) -> Path:
        """Photos that arrived before their QR label was shot."""
        return self.processed / "_unassigned"

    def ensure(self) -> DataPaths:
        """Create every runtime directory (idempotent) and return ``self``."""
        for directory in self.directories:
            directory.mkdir(parents=True, exist_ok=True)
        self.unassigned_photos.mkdir(parents=True, exist_ok=True)
        return self

    def missing(self) -> list[Path]:
        """Directories that do not exist yet (used by the health check)."""
        return [directory for directory in self.directories if not directory.exists()]

    def as_dict(self) -> dict[str, str]:
        return {
            "root": str(self.root),
            "inbox": str(self.inbox),
            "processed": str(self.processed),
            "derived": str(self.derived),
            "derived_thumbs": str(self.derived_thumbs),
            "derived_ai": str(self.derived_ai),
            "labels": str(self.labels),
            "db": str(self.db),
            "logs": str(self.logs),
        }


@lru_cache(maxsize=1)
def get_data_paths() -> DataPaths:
    """Resolve :class:`DataPaths` from settings (cached)."""
    settings = get_settings()
    root = Path(settings.data_dir).expanduser().resolve()

    def resolved(override: Path | None, fallback: Path) -> Path:
        return Path(override).expanduser() if override else fallback

    derived = resolved(settings.derived_dir, root / "derived")

    return DataPaths(
        root=root,
        inbox=resolved(settings.inbox_dir, root / "inbox"),
        processed=resolved(settings.processed_dir, root / "processed"),
        derived=derived,
        derived_thumbs=derived / "thumbs",
        derived_ai=derived / "ai",
        labels=resolved(settings.labels_dir, root / "labels"),
        db=root / "db",
        logs=resolved(settings.log_dir, root / "logs"),
    )
