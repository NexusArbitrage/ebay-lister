"""Shared schema building blocks."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, TypeAlias

from pydantic import AfterValidator, BeforeValidator

#: A storage bin / shelf label is local only, so it stays editable but never reaches eBay.
#: Longest label the column accepts (``products.storage_bin VARCHAR(64)``).
BIN_MAX_CHARS = 64


def _as_utc(value: datetime) -> datetime:
    """Treat naive timestamps as UTC so JSON always carries an explicit offset."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def normalise_bin(value: Any) -> Any:
    """Canonical storage-bin form: trim → upper-case → blank becomes ``None``.

    Whitespace-only input is "no bin", not a bin named spaces (``"  "`` and ``null`` mean
    the same thing to every shelf walk and filter). A label longer than
    :data:`BIN_MAX_CHARS` is refused by the schema layer instead of silently truncated.
    """
    if value is None or not isinstance(value, str):
        return value
    cleaned = value.strip().upper()
    if not cleaned:
        return None
    if len(cleaned) > BIN_MAX_CHARS:
        raise ValueError(f"storage_bin must be at most {BIN_MAX_CHARS} characters.")
    return cleaned


#: Timestamp that serialises as ``2026-08-12T09:30:00Z`` (plan D15: store UTC, render
#: local in the browser). SQLite has no timezone type, so rows come back naive.
UtcDatetime: TypeAlias = Annotated[datetime, AfterValidator(_as_utc)]

#: A storage bin / shelf label, normalised on input: ``"  bin-a3 "`` → ``"BIN-A3"`` and a
#: blank value clears the bin (``None``). The type already includes ``None`` so a field can
#: declare ``storage_bin: BinStr = None`` and accept an explicit JSON ``null`` to clear it.
BinStr: TypeAlias = Annotated[str | None, BeforeValidator(normalise_bin)]

__all__ = ["BIN_MAX_CHARS", "BinStr", "UtcDatetime", "normalise_bin"]
