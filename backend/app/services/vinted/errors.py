"""Errors raised by the Vinted-via-Dotb integration.

They all derive from :class:`~app.core.exceptions.AppError`, so the existing handler turns
them into the uniform ``{"error": {...}}`` envelope with no route-level try/except. The
distinction matters to the UI:

* :class:`VintedNotConfiguredError` — **our** misconfiguration (422): ``DOTB_API_TOKEN`` is
  blank.
* :class:`VintedWriteDisabledError` — 409: every write method refuses before the transport
  is touched. Phase 1A is read-only, so this is the normal answer for a write.
* :class:`VintedWebhookNotConfiguredError` / :class:`VintedWebhookSignatureError` — the
  dormant webhook receiver: no secret configured (422) or the delivery failed verification
  (401).
* :class:`VintedAuthError` — Dotb rejected the token (502).
* :class:`VintedScopeMissingError` — the token lacks a scope the request needs (409).
* :class:`VintedApiError` — Dotb answered with an error body (502); carries Dotb's own
  ``error.message`` so the UI can show exactly what Dotb said.
"""

from __future__ import annotations

from typing import Any

from app.core.exceptions import AppError


class VintedError(AppError):
    """Base class for every Vinted / Dotb integration failure."""

    code = "VINTED_ERROR"
    status_code = 502
    message = "The Vinted integration failed."

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, status_code=status_code, details=details)


class VintedNotConfiguredError(VintedError):
    """``DOTB_API_TOKEN`` is blank — nothing can be read from Dotb."""

    code = "DOTB_NOT_CONFIGURED"
    status_code = 422
    message = (
        "The Dotb API token is not configured. Add DOTB_API_TOKEN to backend/.env and restart "
        "the API."
    )


class VintedAuthError(VintedError):
    """Dotb refused the API token (HTTP 401)."""

    code = "DOTB_AUTH_FAILED"
    message = "Dotb rejected the API token. Check DOTB_API_TOKEN in backend/.env."


class VintedScopeMissingError(VintedError):
    """The token lacks a scope the request needs (HTTP 403)."""

    code = "DOTB_SCOPE_MISSING"
    status_code = 409
    message = (
        "The Dotb API token cannot read a requested type. Grant accounts_read, orders_read "
        "and items_read to the token in the Dotb dashboard."
    )


class VintedWriteDisabledError(VintedError):
    """A write was attempted while the integration is read-only (Phase 1A)."""

    code = "VINTED_WRITE_DISABLED"
    status_code = 409
    message = (
        "Vinted writes are disabled: this integration is read-only "
        "(VINTED_WRITE_ENABLED=false) and no write is implemented yet."
    )

    def __init__(
        self,
        method: str = "",
        *,
        message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.method = method
        payload_details = dict(details or {})
        if method:
            payload_details.setdefault("method", method)
        payload_details.setdefault("write_enabled", False)
        super().__init__(message, details=payload_details)


class VintedInvoicingDisabledError(VintedError):
    """The invoicing switch is off, so no document may be issued (409)."""

    code = "VINTED_INVOICING_DISABLED"
    status_code = 409
    message = (
        "Vinted invoicing is switched off. Enable 'accounting.vinted_invoicing' → enabled "
        "before issuing invoices."
    )


class VintedOrderInvoicedError(VintedError):
    """The order already has an invoice; its documents are immutable (409)."""

    code = "VINTED_ORDER_INVOICED"
    status_code = 409
    message = "This Vinted order has already been invoiced."


class VintedOrderNotIssuableError(VintedError):
    """The order is not in a state an invoice may be issued for (409)."""

    code = "VINTED_ORDER_NOT_ISSUABLE"
    status_code = 409
    message = "This Vinted order cannot be invoiced yet."

    def __init__(self, reason: str, *, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message, details={"reason": reason})


class VintedVatReviewHoldError(VintedError):
    """The order is held for VAT review until every line's treatment is known (409)."""

    code = "VINTED_VAT_REVIEW_HOLD"
    status_code = 409
    message = (
        "This Vinted order is held for VAT review: an unlinked item has no treatment "
        "override and no zero-rated catalog match."
    )


class VintedCreditNoteExistsError(VintedError):
    """The invoice has already been credited; a second credit note is refused (409)."""

    code = "VINTED_CREDIT_NOTE_EXISTS"
    status_code = 409
    message = "This invoice has already been credited."


class VintedCreditNoteNotAllowedError(VintedError):
    """A credit note was requested for a document that is not an invoice (409)."""

    code = "VINTED_CREDIT_NOTE_NOT_ALLOWED"
    status_code = 409
    message = "Only an invoice can be credited — this document is already a credit note."


class VintedPayoutDuplicateError(VintedError):
    """A withdrawal with the same fingerprint already exists (409) — 0 Dotb calls."""

    code = "VINTED_PAYOUT_DUPLICATE"
    status_code = 409
    message = (
        "This withdrawal is already recorded (same date, amount, reference and orders). "
        "Open the existing payout instead of recording it twice."
    )


class VintedPayoutUnreconciledError(VintedError):
    """A manual withdrawal does not add up, so it is refused (409)."""

    code = "VINTED_PAYOUT_UNRECONCILED"
    status_code = 409
    message = (
        "The withdrawal does not reconcile: the selected orders plus the adjustments do not "
        "add up to the banked amount. Add an adjustment (or select the missing order) first."
    )


class VintedPayoutOrderConflictError(VintedError):
    """An order cannot join a withdrawal as asked (409)."""

    code = "VINTED_PAYOUT_ORDER_CONFLICT"
    status_code = 409
    message = "This Vinted order cannot be included in the withdrawal."

    def __init__(self, reason: str, *, message: str | None = None) -> None:
        self.reason = reason
        super().__init__(message, details={"reason": reason})


class VintedBankCsvInvalidError(VintedError):
    """The pasted/uploaded bank CSV could not be parsed (422)."""

    code = "VINTED_BANK_CSV_INVALID"
    status_code = 422
    message = "The bank CSV could not be read: no usable date/amount columns were found."


class VintedVatSummaryCurrencyError(VintedError):
    """The VAT summary window spans several currencies and no currency was chosen (409)."""

    code = "VINTED_VAT_SUMMARY_MULTI_CURRENCY"
    status_code = 409
    message = (
        "The VAT summary window holds documents in more than one currency — pick one currency "
        "so the totals are never summed across currencies."
    )


class VintedWebhookNotConfiguredError(VintedError):
    """``DOTB_WEBHOOK_SECRET`` is blank — the receiver stays dormant (422)."""

    code = "DOTB_WEBHOOK_NOT_CONFIGURED"
    status_code = 422
    message = (
        "The Dotb webhook signing secret is not configured. Add DOTB_WEBHOOK_SECRET to "
        "backend/.env to receive deliveries."
    )


class VintedWebhookSignatureError(VintedError):
    """A webhook delivery failed Standard Webhooks verification (401)."""

    code = "VINTED_WEBHOOK_SIGNATURE_INVALID"
    status_code = 401
    message = "The webhook delivery failed signature verification."


class VintedApiError(VintedError):
    """A non-retryable (or retry-exhausted) Dotb API response."""

    code = "DOTB_API_ERROR"
    message = "Dotb returned an error response."

    def __init__(
        self,
        message: str | None = None,
        *,
        endpoint: str = "",
        http_status: int | None = None,
        dotb_message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.http_status = http_status
        #: Dotb's own ``error.message`` text, kept verbatim for the UI.
        self.dotb_message = dotb_message
        payload_details = dict(details or {})
        payload_details.setdefault("endpoint", endpoint)
        if http_status is not None:
            payload_details.setdefault("http_status", http_status)
        if dotb_message:
            payload_details.setdefault("dotb_message", dotb_message)
        base_message = message or type(self).message
        if dotb_message and dotb_message not in base_message:
            base_message = f"{base_message} {dotb_message}"
        super().__init__(base_message, details=payload_details)


__all__ = [
    "VintedApiError",
    "VintedAuthError",
    "VintedBankCsvInvalidError",
    "VintedCreditNoteExistsError",
    "VintedCreditNoteNotAllowedError",
    "VintedError",
    "VintedInvoicingDisabledError",
    "VintedNotConfiguredError",
    "VintedOrderInvoicedError",
    "VintedOrderNotIssuableError",
    "VintedPayoutDuplicateError",
    "VintedPayoutOrderConflictError",
    "VintedPayoutUnreconciledError",
    "VintedScopeMissingError",
    "VintedVatReviewHoldError",
    "VintedVatSummaryCurrencyError",
    "VintedWebhookNotConfiguredError",
    "VintedWebhookSignatureError",
    "VintedWriteDisabledError",
]
