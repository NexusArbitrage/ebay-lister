"""Sell Finances API v1 — payouts, transaction fee breakdowns and the funds summary.

Four read-only endpoints, all served from eBay's ``apiz`` host (see
:attr:`app.core.config.Settings.ebay_finances_api_base_url`) and all metered like the rest of
the publisher:

* ``GET /sell/finances/v1/payout`` — payouts filtered by ``payoutDate:[start..end]``, paged
  with ``limit``/``offset``;
* ``GET /sell/finances/v1/payout/{payout_id}`` — one payout (the ``refresh`` path of the
  payout-detail route, 1 call);
* ``GET /sell/finances/v1/transaction`` — money movements filtered by
  ``transactionDate:[start..end]``, paged;
* ``GET /sell/finances/v1/seller_funds_summary`` — Available / Processing / On Hold (1 call,
  cached on the sync-run row so every later read is 0 calls).

Everything here is transport: pagination, host routing, the 403 → typed conflict translation
and the empty-body (``204`` / ``{}``) handling. Parsing and persistence live in
:mod:`app.services.finances_service`.

UK/EU accounts must **sign** every call (RFC 9421, Ed25519 — see
:mod:`app.services.ebay.signing`). The signature headers are attached at this single choke
point, :func:`_get_json`, whenever ``EBAY_SIGNING_JWE`` + ``EBAY_SIGNING_PRIVATE_KEY`` are
configured; without them the request goes out unsigned and eBay's 403 is classified: a
signature error (``errorId`` 215000–215999, or a body that says "signature") becomes
:class:`~app.services.ebay.errors.EbayDigitalSignatureError`, anything else stays
:class:`~app.services.ebay.errors.FinancesScopeMissingError`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any, Final

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.ebay import signing
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import (
    EbayApiError,
    EbayDigitalSignatureError,
    FinancesMarketplaceUnsupportedError,
    FinancesScopeMissingError,
)

logger = get_logger("ebay.finances")

#: Sell Finances v1 paths (served from ``apiz.*``, never from ``api.*``).
PAYOUTS_PATH: Final = "/sell/finances/v1/payout"
PAYOUT_BY_ID_PATH: Final = "/sell/finances/v1/payout/{payout_id}"
TRANSACTIONS_PATH: Final = "/sell/finances/v1/transaction"
SELLER_FUNDS_SUMMARY_PATH: Final = "/sell/finances/v1/seller_funds_summary"

#: Collection keys in eBay's paged answers.
PAYOUTS_KEY: Final = "payouts"
TRANSACTIONS_KEY: Final = "transactions"

#: eBay's default and maximum ``limit`` for the payout/transaction collections.
DEFAULT_PAGE_SIZE: Final = 100
MAX_PAGE_SIZE: Final = 200

#: Marketplaces the Sell Finances API serves (eBay's published list). Anything else is refused
#: before a metered call, because the API answers 400 with an unhelpful body there.
SUPPORTED_MARKETPLACES: Final[frozenset[str]] = frozenset(
    {"EBAY_AU", "EBAY_CA", "EBAY_DE", "EBAY_ES", "EBAY_FR", "EBAY_GB", "EBAY_IT", "EBAY_US"}
)

#: Payout/transaction ids are opaque tokens; anything outside this set never enters a URL path.
_ID_SAFE: Final[frozenset[str]] = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
)


@dataclass(slots=True)
class FinanceCollection:
    """One paged collection read: the records plus how many metered pages they cost."""

    items: list[dict[str, Any]]
    pages: int


def scope_guard(client: EbayClient) -> None:
    """Refuse before spending a call when the token is already known to lack the scope."""
    if client.auth.has_finances_scope is False:
        raise FinancesScopeMissingError()


def supported_marketplace(settings: Settings) -> str:
    """The configured marketplace id, or a typed 422 when Finances does not serve it."""
    marketplace_id = (settings.ebay_marketplace_id or "").strip().upper()
    if marketplace_id not in SUPPORTED_MARKETPLACES:
        raise FinancesMarketplaceUnsupportedError(
            f"The Sell Finances API does not serve marketplace {marketplace_id or '(blank)'}.",
            details={
                "marketplace_id": marketplace_id,
                "supported": sorted(SUPPORTED_MARKETPLACES),
            },
        )
    return marketplace_id


def ebay_timestamp(moment: datetime) -> str:
    """Format a moment as eBay's filter timestamp (``YYYY-MM-DDTHH:MM:SS.sssZ``, UTC)."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def date_range_filter(field: str, start: datetime, end: datetime) -> str:
    """``payoutDate:[start..end]`` / ``transactionDate:[start..end]`` — eBay's filter syntax."""
    return f"{field}:[{ebay_timestamp(start)}..{ebay_timestamp(end)}]"


@lru_cache(maxsize=4)
def _cached_signer(jwe: str, private_key: str) -> signing.EbayRequestSigner:
    """One signer per configured key pair — loading the key on every call would be wasteful."""
    return signing.EbayRequestSigner(jwe, private_key)


def request_signer(settings: Settings) -> signing.EbayRequestSigner | None:
    """The configured signer, or ``None`` when signing is not set up (unsigned requests)."""
    if not settings.ebay_signing_configured:
        return None
    return _cached_signer(
        settings.ebay_signing_jwe.strip(), settings.ebay_signing_private_key.strip()
    )


def request_url(client: EbayClient, path: str) -> str:
    """Absolute URL for a Finances ``path`` — relative (``/sell/...``) or an absolute ``next``.

    Pagination answers can carry a full ``next`` link on ``apiz``; both shapes must produce the
    exact URL whose ``@path``/``@authority`` go into the signature base.
    """
    if path.startswith(("http://", "https://")):
        return path
    if not path:
        return client.finances_base_url
    if path.startswith("/"):
        return f"{client.finances_base_url}{path}"
    return f"{client.finances_base_url}/{path}"


def signed_headers(
    client: EbayClient, method: str, path: str, *, body: bytes | None = None
) -> dict[str, str]:
    """RFC 9421 headers for one ``apiz`` request, or ``{}`` when no signing key is configured."""
    signer = request_signer(client.settings)
    if signer is None:
        return {}
    return signer.headers(method, request_url(client, path), body)


def _get_json(
    client: EbayClient, path: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """One metered GET on the ``apiz`` host: signed when configured, 403 classified.

    eBay answers both "no sell.finances scope" and "missing/invalid RFC 9421 signature" with a
    403, so the body decides which typed conflict is raised — a missing signature must never
    be reported as a missing scope.
    """
    headers = signed_headers(client, "GET", path)
    try:
        return client.get_json(
            path, params=params, base=client.finances_base_url, extra_headers=headers
        )
    except EbayApiError as exc:
        if exc.http_status == 403:
            if signing.looks_like_signature_error(exc.errors, message=exc.message):
                raise EbayDigitalSignatureError(
                    details={
                        **dict(exc.details or {}),
                        "signing_configured": client.settings.ebay_signing_configured,
                    }
                ) from None
            raise FinancesScopeMissingError(details=dict(exc.details or {})) from None
        raise


def _paginate(
    client: EbayClient,
    path: str,
    *,
    key: str,
    params: dict[str, Any],
    page_size: int,
    max_pages: int,
) -> FinanceCollection:
    """Walk ``limit``/``offset`` pages; a short page (or an empty/204 body) ends the walk."""
    limit = max(1, min(int(page_size), MAX_PAGE_SIZE))
    cap = max(1, int(max_pages))
    items: list[dict[str, Any]] = []
    pages = 0
    for page in range(cap):
        query = dict(params)
        query["limit"] = limit
        query["offset"] = page * limit
        payload = _get_json(client, path, query)
        pages += 1
        entries = payload.get(key)
        rows = (
            [entry for entry in entries if isinstance(entry, dict)]
            if isinstance(entries, list)
            else []
        )
        items.extend(rows)
        if len(rows) < limit:
            return FinanceCollection(items=items, pages=pages)
    logger.warning(
        "Sell Finances %s stopped at the %d-page cap with %d record(s) read", path, cap, len(items)
    )
    return FinanceCollection(items=items, pages=pages)


def list_payouts(
    client: EbayClient,
    *,
    window_start: datetime,
    window_end: datetime,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = 20,
) -> FinanceCollection:
    """``GET /sell/finances/v1/payout`` for ``payoutDate:[window_start..window_end]``."""
    return _paginate(
        client,
        PAYOUTS_PATH,
        key=PAYOUTS_KEY,
        params={"filter": date_range_filter("payoutDate", window_start, window_end)},
        page_size=page_size,
        max_pages=max_pages,
    )


def list_transactions(
    client: EbayClient,
    *,
    window_start: datetime,
    window_end: datetime,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = 20,
) -> FinanceCollection:
    """``GET /sell/finances/v1/transaction`` for ``transactionDate:[start..end]``."""
    return _paginate(
        client,
        TRANSACTIONS_PATH,
        key=TRANSACTIONS_KEY,
        params={"filter": date_range_filter("transactionDate", window_start, window_end)},
        page_size=page_size,
        max_pages=max_pages,
    )


def get_payout(client: EbayClient, payout_id: str) -> dict[str, Any]:
    """``GET /sell/finances/v1/payout/{payout_id}`` — exactly 1 metered call."""
    token = str(payout_id or "").strip()
    if not token or not set(token) <= _ID_SAFE:
        raise ValueError(f"Invalid eBay payout id: {payout_id!r}")
    return _get_json(client, PAYOUT_BY_ID_PATH.format(payout_id=token))


def seller_funds_summary(client: EbayClient) -> dict[str, Any]:
    """``GET /sell/finances/v1/seller_funds_summary`` — 1 call; ``{}`` if eBay sends no body."""
    return _get_json(client, SELLER_FUNDS_SUMMARY_PATH)


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "PAYOUTS_PATH",
    "PAYOUT_BY_ID_PATH",
    "SELLER_FUNDS_SUMMARY_PATH",
    "SUPPORTED_MARKETPLACES",
    "TRANSACTIONS_PATH",
    "FinanceCollection",
    "date_range_filter",
    "ebay_timestamp",
    "get_payout",
    "list_payouts",
    "list_transactions",
    "request_signer",
    "request_url",
    "scope_guard",
    "seller_funds_summary",
    "signed_headers",
    "supported_marketplace",
]
