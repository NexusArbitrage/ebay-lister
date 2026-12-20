"""Errors raised by the direct Xero integration.

They all derive from :class:`~app.core.exceptions.AppError`, so the existing handler turns
them into the uniform ``{"error": {...}}`` envelope with no route-level try/except. The
distinction matters to the UI:

* :class:`XeroNotConfiguredError` — **our** misconfiguration (422): ``XERO_CLIENT_ID`` /
  ``XERO_CLIENT_SECRET`` are blank.
* :class:`XeroNotConnectedError` / :class:`XeroPushDisabledError` /
  :class:`XeroMappingNotVerifiedError` — 409: nothing is broken, a precondition the owner
  controls is not met yet.
* :class:`XeroAuthError` — Xero rejected the OAuth exchange or refresh token (502).
* :class:`XeroApiError` — Xero answered with an error body (502); carries Xero's own
  ``Detail`` / ``Message`` so the UI can show exactly what Xero said.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError


class XeroError(AppError):
    """Base class for every Xero integration failure."""

    code = "XERO_ERROR"
    status_code = 502
    message = "The Xero integration failed."


class XeroNotConfiguredError(XeroError):
    """``XERO_CLIENT_ID`` / ``XERO_CLIENT_SECRET`` are blank."""

    code = "XERO_NOT_CONFIGURED"
    status_code = 422
    message = (
        "Xero credentials are not configured. Add XERO_CLIENT_ID and XERO_CLIENT_SECRET to "
        "backend/.env and restart the API."
    )


class XeroNotConnectedError(XeroError):
    """No Xero organisation is linked yet (``xero_connections`` is empty)."""

    code = "XERO_NOT_CONNECTED"
    status_code = 409
    message = "No Xero organisation is connected. Press Connect on the Settings page first."


class XeroPushDisabledError(XeroError):
    """``XERO_PUSH_ENABLED=false`` — the master gate keeps every write refused."""

    code = "XERO_PUSH_DISABLED"
    status_code = 409
    message = (
        "Xero pushes are disabled. Set XERO_PUSH_ENABLED=true in backend/.env and restart the "
        "API to allow POST /Invoices and POST /ManualJournals."
    )


class XeroMappingNotVerifiedError(XeroError):
    """The ``accounting.xero_mapping`` document has not been verified against the COA."""

    code = "XERO_MAPPING_NOT_VERIFIED"
    status_code = 409
    message = (
        "The Xero account mapping is not verified. Load your chart of accounts on the Settings "
        "page, check the LMB40-LMB49 codes and tick 'Verified' before pushing."
    )


class XeroScopeMissingError(XeroError):
    """The access token was minted without a scope the request needs (HTTP 403)."""

    code = "XERO_SCOPE_MISSING"
    status_code = 409
    message = (
        "The Xero connection lacks a required scope. Reconnect Xero (Settings page) so the "
        "granular invoices/manualjournals/attachments/contacts scopes are granted."
    )


class XeroAuthError(XeroError):
    """The OAuth code exchange or refresh-token exchange failed."""

    code = "XERO_AUTH_FAILED"
    message = "Xero rejected the OAuth exchange."


class XeroApiError(XeroError):
    """A non-retryable (or retry-exhausted) Xero API response."""

    code = "XERO_API_ERROR"
    message = "Xero returned an error response."

    def __init__(
        self,
        message: str | None = None,
        *,
        endpoint: str = "",
        http_status: int | None = None,
        xero_message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.http_status = http_status
        #: Xero's own ``Message`` / ``Detail`` text, kept verbatim for the UI.
        self.xero_message = xero_message
        payload_details = dict(details or {})
        payload_details.setdefault("endpoint", endpoint)
        if http_status is not None:
            payload_details.setdefault("http_status", http_status)
        if xero_message:
            payload_details.setdefault("xero_message", xero_message)
        base_message = message or type(self).message
        if xero_message and xero_message not in base_message:
            base_message = f"{base_message} {xero_message}"
        super().__init__(base_message, details=payload_details)


__all__ = [
    "XeroApiError",
    "XeroAuthError",
    "XeroError",
    "XeroMappingNotVerifiedError",
    "XeroNotConfiguredError",
    "XeroNotConnectedError",
    "XeroPushDisabledError",
    "XeroScopeMissingError",
]
