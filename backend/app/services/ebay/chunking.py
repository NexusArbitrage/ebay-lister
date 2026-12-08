"""Chunk math — the whole point of the call-efficiency story (PLAN.md §0 D9).

eBay's bulk endpoints take at most 25 items per call, so a run costs exactly
``3 × ⌈N / 25⌉`` API calls. The maths lives in one place and is asserted directly in the
tests ("30 approved products → exactly 6 calls").
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import TypeVar

from app.core.config import Settings, get_settings

T = TypeVar("T")

#: eBay's hard maximum for every bulk endpoint.
EBAY_MAX_CHUNK_SIZE = 25

#: Used when settings are not available (pure unit tests of the arithmetic).
DEFAULT_CHUNK_SIZE = EBAY_MAX_CHUNK_SIZE


def resolve_chunk_size(settings: Settings | None = None) -> int:
    """``EBAY_BULK_CHUNK_SIZE`` clamped to 1…25 (a larger value is silently capped)."""
    resolved = settings or get_settings()
    requested = int(getattr(resolved, "ebay_bulk_chunk_size", DEFAULT_CHUNK_SIZE) or 1)
    return max(1, min(requested, EBAY_MAX_CHUNK_SIZE))


def chunk_count(total: int, size: int = DEFAULT_CHUNK_SIZE) -> int:
    """``⌈total / size⌉`` — the number of bulk calls needed for ``total`` items."""
    if total <= 0:
        return 0
    effective = max(1, size)
    return -(-total // effective)


def chunked(items: Iterable[T], size: int = DEFAULT_CHUNK_SIZE) -> Iterator[list[T]]:
    """Yield consecutive lists of at most ``size`` items (always ≥ 1 per call)."""
    effective = max(1, size)
    batch: list[T] = []
    for item in items:
        batch.append(item)
        if len(batch) >= effective:
            yield batch
            batch = []
    if batch:
        yield batch


__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "EBAY_MAX_CHUNK_SIZE",
    "chunk_count",
    "chunked",
    "resolve_chunk_size",
]
