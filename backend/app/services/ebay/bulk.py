"""Per-item results from eBay's bulk endpoints (D12: one bad item never aborts a batch).

eBay's bulk calls answer ``207``-style: the HTTP status is usually 200 while individual items
carry their own ``statusCode`` and ``errors[]`` inside ``responses[]``. Two things matter:

1. **Alignment.** Every request must get exactly one result, by position, even if eBay omits
   an item from ``responses[]``. :func:`post_bulk` guarantees that, which lets the publisher
   zip ``zip(requests, response.results)`` without index bookkeeping.
2. **Verbatim errors.** eBay's ``errors[]`` entries are stored as-is on
   ``publish_items.ebay_errors`` so the UI can show eBay's own wording (never a paraphrase).
   A 4xx that still carries ``responses[]`` (``bulk_create_offer`` rejecting a whole batch, say)
   keeps those per-item verdicts — only a body with no envelope falls back to one message.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.services.ebay.chunking import DEFAULT_CHUNK_SIZE, chunked
from app.services.ebay.client import EbayClient, decode_json
from app.services.ebay.errors import EbayError


@dataclass(frozen=True, slots=True)
class BulkItemResult:
    """Outcome for a single item inside one bulk call."""

    index: int
    status_code: int
    sku: str | None = None
    offer_id: str | None = None
    listing_id: str | None = None
    #: Sell Marketing's ``adId`` (only populated by the Promoted Listings bulk endpoints).
    ad_id: str | None = None
    errors: tuple[dict[str, Any], ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """``True`` when eBay reported 2xx *and* attached no errors."""
        return 200 <= self.status_code < 300 and not self.errors


@dataclass(frozen=True, slots=True)
class BulkResponse:
    """One HTTP call's worth of results, aligned 1:1 with the requests sent."""

    endpoint: str
    http_status: int
    results: tuple[BulkItemResult, ...]
    #: Identifier of each request in the order they were sent (SKU or offer id).
    keys: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> tuple[BulkItemResult, ...]:
        return tuple(result for result in self.results if not result.ok)

    @property
    def all_ok(self) -> bool:
        return all(result.ok for result in self.results)


def post_bulk(
    client: EbayClient,
    endpoint: str,
    requests: Sequence[dict[str, Any]],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    key_field: str = "sku",
) -> list[BulkResponse]:
    """POST ``requests`` in chunks and return one :class:`BulkResponse` per call.

    A chunk that fails at the HTTP level (auth, malformed body, exhausted retries) is turned
    into an all-failed :class:`BulkResponse` instead of raising: the run must keep going so
    the other chunks still publish, and every affected item still gets its eBay error stored.
    """
    responses: list[BulkResponse] = []
    for batch in chunked(list(requests), chunk_size):
        keys = tuple(str(request.get(key_field) or "") for request in batch)
        try:
            http_response = client.post(endpoint, {"requests": batch})
        except EbayError as exc:
            # Any eBay-side failure (HTTP error, exhausted retries, missing credentials) becomes
            # per-item failures: the run continues and every affected item keeps the reason.
            responses.append(_failure_from_error(endpoint, keys, exc))
            continue
        responses.append(parse_bulk_response(endpoint, http_response, keys=keys))
    return responses


def parse_bulk_response(
    endpoint: str,
    response: httpx.Response,
    *,
    keys: Sequence[str] = (),
) -> BulkResponse:
    """Decode a 2xx ``responses[]`` body into per-item results, aligned with ``keys``."""
    return parse_bulk_payload(
        endpoint, decode_json(response), http_status=response.status_code, keys=keys
    )


def parse_bulk_payload(
    endpoint: str,
    payload: dict[str, Any],
    *,
    http_status: int,
    keys: Sequence[str] = (),
) -> BulkResponse:
    """Decode a bulk body (``responses[]``) into per-item results, aligned with ``keys``."""
    entries = payload.get("responses")
    if not isinstance(entries, list) or not entries:
        # Whole-request response (a plain 200 with no body, or a top-level error).
        entries = []

    parsed: list[BulkItemResult] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        parsed.append(
            BulkItemResult(
                index=index,
                status_code=_as_int(entry.get("statusCode"), default=http_status),
                # Sell Marketing's bulk endpoints echo ``inventoryReferenceId`` instead of ``sku``.
                sku=entry.get("sku") or entry.get("inventoryReferenceId"),
                offer_id=entry.get("offerId"),
                listing_id=entry.get("listingId"),
                ad_id=entry.get("adId"),
                errors=tuple(_error_entries(entry)),
                raw=entry,
            )
        )

    expected = len(keys)
    if not parsed and expected:
        # No per-item results at all: fall back to one result per request.
        top_errors = tuple(_error_entries(payload))
        parsed = [
            BulkItemResult(
                index=index,
                status_code=http_status,
                sku=keys[index] if index < expected else None,
                errors=top_errors,
                raw=payload,
            )
            for index in range(expected)
        ]

    results = _align(parsed, keys, http_status=http_status, payload=payload)
    return BulkResponse(
        endpoint=endpoint,
        http_status=http_status,
        results=results,
        keys=tuple(keys),
        raw=payload,
    )


def _align(
    parsed: Iterable[BulkItemResult],
    keys: Sequence[str],
    *,
    http_status: int,
    payload: dict[str, Any],
) -> tuple[BulkItemResult, ...]:
    """Force one result per request, in request order.

    eBay returns results in request order and repeats the identifier, but a truncated body
    must not shift a failure onto the wrong product — so results are placed by index and any
    gap becomes an explicit failure for that request.
    """
    by_index = {result.index: result for result in parsed}
    total = len(keys) if keys else len(by_index)
    aligned: list[BulkItemResult] = []
    for index in range(total):
        result = by_index.get(index)
        if result is not None:
            aligned.append(result)
            continue
        aligned.append(
            BulkItemResult(
                index=index,
                status_code=http_status,
                sku=keys[index] if index < len(keys) else None,
                errors=(
                    {
                        "code": "MISSING_ITEM_RESPONSE",
                        "message": "eBay did not return a result for this item.",
                    },
                ),
                raw=payload,
            )
        )
    return tuple(aligned)


def _failure_from_error(endpoint: str, keys: Sequence[str], exc: EbayError) -> BulkResponse:
    """A rejected *call* keeps its per-item detail when eBay sent a bulk envelope.

    ``bulk_create_offer`` answers ``400`` with the per-item shape (``responses[].errors[]``) —
    an invalid price currency, for example — so those verdicts are aligned exactly like a
    ``200``'s instead of collapsing the batch into one message that names nothing.
    """
    payload = getattr(exc, "payload", None) or {}
    entries = payload.get("responses")
    if isinstance(entries, list) and entries:
        return parse_bulk_payload(
            endpoint, payload, http_status=getattr(exc, "http_status", None) or 0, keys=keys
        )
    return _failure_response(endpoint, keys, exc)


def _failure_response(endpoint: str, keys: Sequence[str], exc: EbayError) -> BulkResponse:
    """Turn a whole-call failure into per-item failures so the run can continue."""
    status = getattr(exc, "http_status", None) or 0
    errors = tuple(getattr(exc, "errors", ()) or ()) or (
        {"code": exc.code, "message": exc.message},
    )
    results = tuple(
        BulkItemResult(
            index=index,
            status_code=status,
            sku=key or None,
            errors=errors,
            raw={"error": {"code": exc.code, "message": exc.message}},
        )
        for index, key in enumerate(keys)
    )
    return BulkResponse(
        endpoint=endpoint,
        http_status=status,
        results=results,
        keys=tuple(keys),
        raw={"error": {"code": exc.code, "message": exc.message}},
    )


def _error_entries(container: dict[str, Any]) -> list[dict[str, Any]]:
    """``errors[]`` of a per-item response or of a whole error body."""
    errors = container.get("errors")
    if not isinstance(errors, list):
        return []
    return [error for error in errors if isinstance(error, dict)]


def _as_int(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


__all__ = [
    "BulkItemResult",
    "BulkResponse",
    "parse_bulk_payload",
    "parse_bulk_response",
    "post_bulk",
]
