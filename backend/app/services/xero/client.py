"""Thin Xero Accounting API client — the only module that talks HTTP to ``api.xero.com``.

Every request carries ``Authorization: Bearer`` and ``Xero-tenant-id`` from
:class:`~app.services.xero.auth.XeroAuthManager.credentials` (which refreshes the rotating
token under its process lock). The methods map one-to-one to what the integration needs:

* ``GET /Contacts`` + ``POST /Contacts`` — resolve (or create) the ``eBay`` contact;
* ``GET /Invoices?SearchTerm={payout_id}`` — the **remote duplicate check**;
* ``POST /Invoices`` — the payout invoice (``ACCREC``) or bill (``ACCPAY``), sent with an
  ``Idempotency-Key`` so a retry cannot double-post;
* ``POST /Invoices/{InvoiceID}/Attachments/{FileName}`` — the reconciled CSV;
* ``POST /ManualJournals`` — the opt-in COGS journal (also idempotency-keyed);
* ``GET /Accounts`` + ``GET /TaxRates`` — the manual verify/load button on the Settings page.

There is deliberately **no** ``GET /Journals`` method: the app never reads the journal list
(its granular scopes do not include ``accounting.journals.read``).

Failures are typed: 401 becomes :class:`XeroAuthError`, 403
:class:`XeroScopeMissingError`, anything else :class:`XeroApiError` carrying Xero's own
``Message`` / ``Detail`` (and the first validation error) so the UI can show exactly what
Xero said.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.ebay.transport import build_http_client
from app.services.xero.auth import XeroAuthManager
from app.services.xero.errors import (
    XeroApiError,
    XeroAuthError,
    XeroScopeMissingError,
)
from app.services.xero.payload import sanitise_filename

logger = get_logger("xero.client")

#: CSV attachments are uploaded with this MIME type.
CSV_CONTENT_TYPE: Final = "text/csv"


@dataclass(frozen=True, slots=True)
class XeroRequest:
    """One Accounting API request this client made (the audit trail the UI counts)."""

    method: str
    path: str


def _error_message(response: httpx.Response) -> str | None:
    """Xero's own error text: ``Message``/``Title``/``Detail`` plus the first validation error."""
    try:
        payload: Any = response.json()
    except ValueError:
        text = response.text.strip()
        return text[:300] or None
    if not isinstance(payload, Mapping):
        return None
    base: str | None = None
    for key in ("Message", "Title", "Detail", "error_description", "error"):
        value = payload.get(key)
        if value:
            detail = payload.get("Detail")
            if key != "Detail" and detail and str(detail) != str(value):
                base = f"{value}: {detail}"
            else:
                base = str(value)
            break
    elements = payload.get("Elements")
    if isinstance(elements, list):
        for element in elements:
            if not isinstance(element, Mapping):
                continue
            validation = element.get("ValidationErrors")
            if isinstance(validation, list) and validation:
                first = validation[0]
                message = first.get("Message") if isinstance(first, Mapping) else first
                if message:
                    return f"{base} ({message})" if base else str(message)
    return base


class XeroClient:
    """Sync HTTP client for one linked Xero organisation."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        auth: XeroAuthManager | None = None,
    ) -> None:
        self._settings = settings
        self._http = http_client or build_http_client(
            timeout_seconds=float(settings.xero_request_timeout_seconds)
        )
        self._auth = auth or XeroAuthManager(settings, http_client=self._http)
        #: Every Accounting API request made through this client, in order.
        self.requests: list[XeroRequest] = []

    @property
    def auth(self) -> XeroAuthManager:
        return self._auth

    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._http.close()

    def _headers(
        self,
        *,
        idempotency_key: str | None = None,
        content_type: str | None = None,
    ) -> dict[str, str]:
        access_token, tenant_id = self._auth.credentials()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Xero-tenant-id": tenant_id,
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self._settings.xero_api_base_url.rstrip('/')}{path}"
        headers = self._headers(idempotency_key=idempotency_key, content_type=content_type)
        self.requests.append(XeroRequest(method=method, path=path))
        try:
            response = self._http.request(
                method,
                url,
                params=dict(params) if params else None,
                json=json_body if json_body is not None else None,
                content=content,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise XeroApiError(
                f"Could not reach Xero for {method} {path}: {exc}",
                endpoint=path,
            ) from exc

        if response.status_code >= 400:
            xero_message = _error_message(response)
            details: dict[str, Any] = {
                "endpoint": path,
                "http_status": response.status_code,
            }
            if xero_message:
                details["xero_message"] = xero_message
            suffix = f" Xero said: {xero_message}" if xero_message else ""
            if response.status_code == 401:
                raise XeroAuthError(
                    "Xero refused the request (HTTP 401). Reconnect Xero on the Settings page "
                    f"if this persists.{suffix}",
                    details=details,
                )
            if response.status_code == 403:
                raise XeroScopeMissingError(
                    "Xero refused the request (HTTP 403): the connection lacks a required "
                    f"scope.{suffix}",
                    details=details,
                )
            raise XeroApiError(
                f"Xero refused {method} {path} (HTTP {response.status_code}).",
                endpoint=path,
                http_status=response.status_code,
                xero_message=xero_message,
            )

        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError:
            return {}
        return payload if isinstance(payload, dict) else {}

    # --- contacts ---------------------------------------------------------- #
    def ensure_contact(self, name: str = "eBay") -> str:
        """Resolve the contact by exact name, creating it when the organisation has none."""
        response = self._request("GET", "/Contacts", params={"SearchTerm": name})
        wanted = name.strip().lower()
        for contact in response.get("Contacts") or []:
            if not isinstance(contact, Mapping):
                continue
            name_matches = str(contact.get("Name") or "").strip().lower() == wanted
            if name_matches and contact.get("ContactID"):
                return str(contact["ContactID"])
        created = self._request(
            "POST",
            "/Contacts",
            json_body={"Name": name, "IsCustomer": True, "IsSupplier": True},
        )
        contacts = created.get("Contacts") or []
        if not contacts or not isinstance(contacts[0], Mapping) or not contacts[0].get(
            "ContactID"
        ):
            raise XeroApiError(
                "Xero accepted POST /Contacts but returned no contact.",
                endpoint="/Contacts",
            )
        return str(contacts[0]["ContactID"])

    # --- invoices ---------------------------------------------------------- #
    def search_invoices(self, payout_id: str, *, invoice_type: str | None = None) -> list[dict]:
        """``GET /Invoices?SearchTerm={payout_id}`` — the remote duplicate check.

        ``GET /Invoices`` has no standalone ``Type`` query parameter (filtering by type would
        need ``where=Type=="ACCPAY"``), so the request carries **only** ``SearchTerm`` and
        returns ``ACCREC`` invoices and ``ACCPAY`` bills in one call. When ``invoice_type`` is
        given the rows are narrowed locally on ``row["Type"]``. The caller filters out
        ``VOIDED``/``DELETED`` documents and matches the reference/number.
        """
        response = self._request("GET", "/Invoices", params={"SearchTerm": payout_id})
        rows = [row for row in (response.get("Invoices") or []) if isinstance(row, dict)]
        if invoice_type:
            wanted = invoice_type.strip().upper()
            rows = [row for row in rows if str(row.get("Type") or "").upper() == wanted]
        return rows

    def create_invoice(self, body: Mapping[str, Any], *, idempotency_key: str) -> dict:
        """``POST /Invoices`` with an ``Idempotency-Key``; returns the created invoice."""
        response = self._request(
            "POST", "/Invoices", json_body=body, idempotency_key=idempotency_key
        )
        invoices = response.get("Invoices") or []
        if not invoices or not isinstance(invoices[0], Mapping):
            raise XeroApiError(
                "Xero accepted POST /Invoices but returned no invoice.", endpoint="/Invoices"
            )
        return dict(invoices[0])

    def upload_attachment(
        self,
        document_id: str,
        filename: str,
        content: bytes,
        *,
        content_type: str = CSV_CONTENT_TYPE,
    ) -> dict:
        """``POST /Invoices/{InvoiceID}/Attachments/{FileName}`` with a sanitised file name."""
        safe_name = sanitise_filename(filename)
        path = (
            f"/Invoices/{quote(document_id, safe='')}"
            f"/Attachments/{quote(safe_name, safe='._-')}"
        )
        return self._request("POST", path, content=content, content_type=content_type)

    # --- manual journals + reference data ---------------------------------- #
    def create_manual_journal(self, body: Mapping[str, Any], *, idempotency_key: str) -> dict:
        """``POST /ManualJournals`` with an ``Idempotency-Key`` (never a ``GET /Journals``)."""
        response = self._request(
            "POST", "/ManualJournals", json_body=body, idempotency_key=idempotency_key
        )
        journals = response.get("ManualJournals") or []
        if not journals or not isinstance(journals[0], Mapping):
            raise XeroApiError(
                "Xero accepted POST /ManualJournals but returned no journal.",
                endpoint="/ManualJournals",
            )
        return dict(journals[0])

    def get_accounts(self) -> list[dict]:
        """``GET /Accounts`` — the chart of accounts behind the manual verify button."""
        response = self._request("GET", "/Accounts")
        return [row for row in (response.get("Accounts") or []) if isinstance(row, dict)]

    def get_tax_rates(self) -> list[dict]:
        """``GET /TaxRates`` — the tax rates behind the manual verify button."""
        response = self._request("GET", "/TaxRates")
        return [row for row in (response.get("TaxRates") or []) if isinstance(row, dict)]


__all__ = ["CSV_CONTENT_TYPE", "XeroClient", "XeroRequest"]
