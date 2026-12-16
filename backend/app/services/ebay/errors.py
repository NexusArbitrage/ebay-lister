"""Errors raised by the eBay integration.

They all derive from :class:`~app.core.exceptions.AppError`, so the existing handler turns
them into the uniform ``{"error": {...}}`` envelope with no route-level try/except. The
distinction matters to the UI:

* :class:`EbayNotConfiguredError` — **our** misconfiguration (422); the owner must fill
  ``.env``.
* :class:`EbayAuthError` — the refresh token was rejected (502); re-run the OAuth bootstrap.
* :class:`EbayApiError` — eBay answered with an error body (502). ``errors`` keeps the
  verbatim ``errors[]`` array so the review/publish UI can show eBay's own message.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError


class EbayError(AppError):
    """Base class for every eBay integration failure."""

    code = "EBAY_ERROR"
    status_code = 502
    message = "The eBay integration failed."

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, status_code=status_code, details=details)


class EbayNotConfiguredError(EbayError):
    """``EBAY_CLIENT_ID`` / ``EBAY_CLIENT_SECRET`` / ``EBAY_REFRESH_TOKEN`` are incomplete."""

    code = "EBAY_NOT_CONFIGURED"
    status_code = 422
    message = "eBay credentials are not configured. Fill them in .env and restart the API."


class EbayAuthError(EbayError):
    """The refresh-token exchange failed."""

    code = "EBAY_AUTH_FAILED"
    message = "eBay rejected the OAuth refresh token."


class MarketingScopeMissingError(EbayError):
    """The refresh token was minted without ``sell.marketing`` (Sell Marketing is refused).

    A 409 rather than a 502: nothing is broken on eBay's side — the owner has to re-run
    ``scripts/ebay_oauth_bootstrap.py`` and replace ``EBAY_REFRESH_TOKEN`` to widen the grant.
    """

    code = "MARKETING_SCOPE_MISSING"
    status_code = 409
    message = (
        "The eBay refresh token has no sell.marketing scope. Re-run "
        "scripts/ebay_oauth_bootstrap.py and replace EBAY_REFRESH_TOKEN to manage Promoted "
        "Listings."
    )


class FinancesScopeMissingError(EbayError):
    """The refresh token was minted without ``sell.finances`` (Sell Finances is refused).

    A 409 like :class:`MarketingScopeMissingError`: nothing is broken on eBay's side — the
    owner has to re-run ``scripts/ebay_oauth_bootstrap.py`` and replace ``EBAY_REFRESH_TOKEN``
    to widen the grant.
    """

    code = "FINANCES_SCOPE_MISSING"
    status_code = 409
    message = (
        "The eBay refresh token has no sell.finances scope. Re-run "
        "scripts/ebay_oauth_bootstrap.py and replace EBAY_REFRESH_TOKEN to read payouts and "
        "fees."
    )


class FinancesMarketplaceUnsupportedError(EbayError):
    """``EBAY_MARKETPLACE_ID`` is not a marketplace the Sell Finances API serves."""

    code = "FINANCES_MARKETPLACE_UNSUPPORTED"
    status_code = 422
    message = "The Sell Finances API does not serve the configured eBay marketplace."


class EbayApiError(EbayError):
    """A non-retryable (or retry-exhausted) eBay API response."""

    code = "EBAY_API_ERROR"
    message = "eBay returned an error response."

    def __init__(
        self,
        message: str | None = None,
        *,
        endpoint: str = "",
        http_status: int | None = None,
        errors: list[dict[str, Any]] | None = None,
        code: str | None = None,
        details: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.http_status = http_status
        self.errors = errors or []
        #: The decoded (error) body, so a bulk caller can still align eBay's per-item results.
        self.payload = payload or {}
        payload_details = dict(details or {})
        payload_details.setdefault("endpoint", endpoint)
        if http_status is not None:
            payload_details.setdefault("http_status", http_status)
        if self.errors:
            payload_details.setdefault("errors", self.errors)
        super().__init__(message, code=code, details=payload_details)


__all__ = [
    "EbayApiError",
    "EbayAuthError",
    "EbayError",
    "EbayNotConfiguredError",
    "FinancesMarketplaceUnsupportedError",
    "FinancesScopeMissingError",
    "MarketingScopeMissingError",
]
