"""A fake Xero server (OAuth + Accounting API) for the offline test suite.

``httpx.MockTransport(fake.handler)`` answers every request the real :class:`XeroClient`
makes, so the tests exercise the genuine request/response/error code without a socket:

* ``POST https://identity.xero.com/connect/token`` — authorization-code **and** refresh
  grants, issuing ``access-{n}`` / ``refresh-{n}`` pairs (rotating on every call);
* ``GET https://api.xero.com/connections`` — the linked organisation(s);
* ``/api.xro/2.0/Invoices`` (GET with ``SearchTerm`` only — the real endpoint has no ``Type``
  parameter, so invoices and bills come back together — POST), the attachment route
  ``POST /Invoices/{id}/Attachments/{file}``, ``/Contacts`` (GET/POST), ``/ManualJournals``
  (POST), ``/Accounts`` and ``/TaxRates`` (GET).

Every request is recorded (method, path, query, headers, JSON body, raw bytes) and every
created invoice/attachment/journal is kept, so a test can assert the exact POST bodies, the
``Idempotency-Key`` header, the attachment path and that **no** ``GET /Journals`` was ever
issued. Failures are injected by ``(method, path-prefix)``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from app.core.config import Settings
from app.db.base import session_scope, utcnow
from app.models.xero import XeroConnection
from app.services import finances_service, settings_service
from app.services.xero import payload as xero_payload
from app.services.xero.client import XeroClient
from sqlalchemy import delete

TENANT_ID = "11111111-2222-3333-4444-555555555555"
TENANT_NAME = "Demo Company (UK)"
CONTACT_ID = "eeeeeeee-0000-0000-0000-000000000001"
INVOICE_ID = "aaaaaaaa-1111-2222-3333-444444444444"
BILL_ID = "bbbbbbbb-1111-2222-3333-444444444444"
JOURNAL_ID = "cccccccc-1111-2222-3333-444444444444"

ACCOUNTING_PREFIX = "/api.xro/2.0"
TOKEN_PATH = "/connect/token"
CONNECTIONS_PATH = "/connections"

_ATTACHMENT_RE = re.compile(
    r"^/api\.xro/2\.0/Invoices/(?P<invoice>[^/]+)/Attachments/(?P<file>[^/]+)$"
)

DEFAULT_SCOPES = (
    "offline_access accounting.invoices accounting.manualjournals accounting.attachments "
    "accounting.contacts accounting.settings.read"
)

def _account(code: str, name: str, kind: str, tax_type: str) -> dict[str, str]:
    return {"Code": code, "Name": name, "Type": kind, "Status": "ACTIVE", "TaxType": tax_type}


def _tax_rate(name: str, tax_type: str, rate: float) -> dict[str, Any]:
    component = [{"Name": "VAT", "EffectiveRate": rate}] if rate else []
    return {"Name": name, "TaxType": tax_type, "Status": "ACTIVE", "TaxComponents": component}


DEFAULT_ACCOUNTS: tuple[dict[str, str], ...] = (
    _account("LMB40", "eBay Sales", "REVENUE", "OUTPUT2"),
    _account("LMB41", "eBay Refunds", "REVENUE", "OUTPUT2"),
    _account("LMB42", "eBay Shipping", "REVENUE", "OUTPUT2"),
    _account("LMB43", "eBay Shipping Refunds", "REVENUE", "OUTPUT2"),
    _account("LMB44", "eBay Fees", "EXPENSE", "INPUT2"),
    _account("LMB45", "eBay Dispute Reserved Balances", "CURRLIAB", "NONE"),
    _account("LMB46", "eBay Split Month Rollovers", "CURRENT", "NONE"),
    _account("LMB47", "eBay Sales Tax", "CURRLIAB", "NONE"),
    _account("LMB48", "eBay Loans", "CURRLIAB", "NONE"),
    _account("LMB49", "eBay Purchases", "CURRLIAB", "NONE"),
    _account("200", "Sales", "REVENUE", "OUTPUT2"),
)

DEFAULT_TAX_RATES: tuple[dict[str, Any], ...] = (
    _tax_rate("20% (VAT on Income)", "OUTPUT2", 20.0),
    _tax_rate("20% (VAT on Expenses)", "INPUT2", 20.0),
    _tax_rate("Zero Rated Income", "ZERORATEDOUTPUT", 0.0),
    {"Name": "No VAT", "TaxType": "NONE", "Status": "ACTIVE", "TaxComponents": []},
)


@dataclass
class RecordedRequest:
    """One request the fake received."""

    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    json: Any | None
    content: bytes

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    def query_one(self, name: str) -> str | None:
        values = self.query.get(name)
        return values[0] if values else None


@dataclass
class FakeXero:
    """An in-memory Xero: OAuth token endpoint, connections and the Accounting API subset."""

    tenants: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {
                "id": "connection-1",
                "tenantId": TENANT_ID,
                "tenantType": "ORGANISATION",
                "tenantName": TENANT_NAME,
            }
        ]
    )
    contacts: list[dict[str, Any]] = field(
        default_factory=lambda: [{"ContactID": CONTACT_ID, "Name": "eBay"}]
    )
    #: What ``GET /Invoices?SearchTerm=…`` returns (remote duplicate hits, incl. VOIDED ones).
    invoices: list[dict[str, Any]] = field(default_factory=list)
    accounts: list[dict[str, Any]] = field(
        default_factory=lambda: [dict(row) for row in DEFAULT_ACCOUNTS]
    )
    tax_rates: list[dict[str, Any]] = field(
        default_factory=lambda: [dict(row) for row in DEFAULT_TAX_RATES]
    )
    #: ``(method, path-prefix) -> (http_status, body)`` — inject a failure for one endpoint.
    failures: dict[tuple[str, str], tuple[int, dict[str, Any]]] = field(default_factory=dict)
    token_lifetime_seconds: int = 1800
    rotate_refresh: bool = True
    # --- recorded state --------------------------------------------------- #
    requests: list[RecordedRequest] = field(default_factory=list)
    token_requests: list[dict[str, Any]] = field(default_factory=list)
    created_invoices: list[dict[str, Any]] = field(default_factory=list)
    created_journals: list[dict[str, Any]] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    _invoice_seq: int = 0
    _journal_seq: int = 0
    _token_seq: int = 0
    _contact_seq: int = 0

    # --- helpers ---------------------------------------------------------- #
    def api_requests(self) -> list[RecordedRequest]:
        """Every Accounting API request (excludes the OAuth token endpoint/connections)."""
        return [r for r in self.requests if r.path.startswith(ACCOUNTING_PREFIX)]

    def paths(self, method: str | None = None) -> list[str]:
        return [r.path for r in self.requests if method is None or r.method == method]

    def find(self, method: str, path: str) -> list[RecordedRequest]:
        return [r for r in self.requests if r.method == method and r.path == path]

    def failure_for(self, method: str, path: str) -> httpx.Response | None:
        for (wanted_method, prefix), (status, body) in self.failures.items():
            if method != wanted_method:
                continue
            if path == prefix or path.startswith(prefix):
                return httpx.Response(status, json=body)
        return None

    # --- the httpx.MockTransport handler ---------------------------------- #
    def handler(self, request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        body_bytes = request.content or b""
        json_body: Any = None
        content_type = request.headers.get("content-type", "")
        if body_bytes and content_type.startswith("application/json"):
            try:
                json_body = json.loads(body_bytes)
            except ValueError:
                json_body = None
        recorded = RecordedRequest(
            method=request.method,
            path=parsed.path,
            query=parse_qs(parsed.query),
            headers={key.lower(): value for key, value in request.headers.items()},
            json=json_body,
            content=body_bytes,
        )
        self.requests.append(recorded)
        if parsed.hostname == "identity.xero.com" and parsed.path == TOKEN_PATH:
            return self._token(recorded)
        if parsed.hostname == "api.xero.com" and parsed.path == CONNECTIONS_PATH:
            return self._connections(recorded)
        if parsed.hostname != "api.xero.com" or not parsed.path.startswith(ACCOUNTING_PREFIX):
            return httpx.Response(404, json={"Message": "Not found"})
        failure = self.failure_for(request.method, parsed.path)
        if failure is not None:
            return failure
        return self._accounting(recorded)

    def _token(self, recorded: RecordedRequest) -> httpx.Response:
        form = {key: values[0] for key, values in parse_qs(recorded.content.decode()).items()}
        self.token_requests.append(
            {
                **form,
                "authorization": recorded.header("authorization"),
                "content_type": recorded.header("content-type"),
            }
        )
        self._token_seq += 1
        refreshes = [
            entry["refresh_token"]
            for entry in self.token_requests
            if entry.get("grant_type") == "refresh_token"
        ]
        if len(set(refreshes)) != len(refreshes):
            # The same refresh token was spent twice: Xero rotates and revokes it.
            return httpx.Response(
                400, json={"error": "invalid_grant", "error_description": "refresh token reused"}
            )
        body: dict[str, Any] = {
            "access_token": f"access-{self._token_seq}",
            "refresh_token": (
                f"refresh-{self._token_seq}" if self.rotate_refresh else "refresh-static"
            ),
            "expires_in": self.token_lifetime_seconds,
            "token_type": "Bearer",
            "scope": DEFAULT_SCOPES,
        }
        return httpx.Response(200, json=body)

    def _connections(self, recorded: RecordedRequest) -> httpx.Response:
        if not (recorded.header("authorization") or "").startswith("Bearer "):
            return httpx.Response(401, json={"title": "Unauthorized"})
        return httpx.Response(200, json=self.tenants)

    def _accounting(self, recorded: RecordedRequest) -> httpx.Response:
        authorization = recorded.header("authorization") or ""
        if not authorization.startswith("Bearer "):
            return httpx.Response(
                401, json={"Title": "Unauthorized", "Message": "Missing bearer token"}
            )
        if not recorded.header("xero-tenant-id"):
            return httpx.Response(
                403, json={"Title": "Forbidden", "Message": "Missing Xero-tenant-id header"}
            )
        path = recorded.path[len(ACCOUNTING_PREFIX):]
        method = recorded.method
        if method == "GET" and path == "/Invoices":
            return httpx.Response(200, json={"Invoices": self._search_invoices(recorded)})
        if method == "POST" and path == "/Invoices":
            return self._create_invoice(recorded)
        attachment = _ATTACHMENT_RE.match(recorded.path)
        if method == "POST" and attachment:
            return self._upload_attachment(
                recorded, attachment.group("invoice"), attachment.group("file")
            )
        if method == "GET" and path == "/Contacts":
            return httpx.Response(200, json={"Contacts": self._search_contacts(recorded)})
        if method == "POST" and path == "/Contacts":
            return self._create_contact(recorded)
        if method == "POST" and path == "/ManualJournals":
            return self._create_journal(recorded)
        if method == "GET" and path == "/Accounts":
            return httpx.Response(200, json={"Accounts": self.accounts})
        if method == "GET" and path == "/TaxRates":
            return httpx.Response(200, json={"TaxRates": self.tax_rates})
        return httpx.Response(404, json={"Message": f"No fake route for {method} {path}"})

    # --- endpoint implementations ----------------------------------------- #
    def _search_invoices(self, recorded: RecordedRequest) -> list[dict[str, Any]]:
        # ``GET /Invoices`` filters on ``SearchTerm`` only, against the reference or number;
        # invoices and bills are returned together (the API has no ``Type`` query parameter).
        term = recorded.query_one("SearchTerm")
        rows: list[dict[str, Any]] = []
        for invoice in self.invoices:
            reference = str(invoice.get("Reference") or "")
            number = str(invoice.get("InvoiceNumber") or "")
            if term and term not in reference and term not in number:
                continue
            rows.append(dict(invoice))
        return rows

    def _create_invoice(self, recorded: RecordedRequest) -> httpx.Response:
        body = dict(recorded.json or {})
        self._invoice_seq += 1
        is_bill = str(body.get("Type") or "").upper() == "ACCPAY"
        base = BILL_ID if is_bill else INVOICE_ID
        invoice_id = f"{base[:-2]}{self._invoice_seq:02d}"
        # Xero keeps a supplied InvoiceNumber (an ACCPAY bill always sends one — on a bill the
        # Reference field *is* InvoiceNumber) and auto-numbers only when it is omitted.
        supplied = str(body.get("InvoiceNumber") or "").strip()
        number = supplied or f"{'BILL' if is_bill else 'INV'}-{self._invoice_seq:04d}"
        stored = {
            **body,
            "InvoiceID": invoice_id,
            "InvoiceNumber": number,
            "Status": body.get("Status") or "AUTHORISED",
        }
        self.created_invoices.append(stored)
        return httpx.Response(200, json={"Invoices": [stored]})

    def _upload_attachment(
        self, recorded: RecordedRequest, invoice_id: str, filename: str
    ) -> httpx.Response:
        self.attachments.append(
            {
                "invoice_id": invoice_id,
                "filename": filename,
                "content": recorded.content,
                "content_type": recorded.header("content-type"),
            }
        )
        return httpx.Response(
            200,
            json={
                "Attachments": [
                    {
                        "AttachmentID": f"att-{len(self.attachments)}",
                        "FileName": filename,
                        "MimeType": recorded.header("content-type"),
                        "ContentLength": len(recorded.content),
                    }
                ]
            },
        )

    def _search_contacts(self, recorded: RecordedRequest) -> list[dict[str, Any]]:
        term = (recorded.query_one("SearchTerm") or "").strip().lower()
        if not term:
            return [dict(contact) for contact in self.contacts]
        return [
            dict(contact)
            for contact in self.contacts
            if term in str(contact.get("Name") or "").lower()
        ]

    def _create_contact(self, recorded: RecordedRequest) -> httpx.Response:
        body = dict(recorded.json or {})
        self._contact_seq += 1
        contact = {
            **body,
            "ContactID": f"eeeeeeee-0000-0000-0000-{self._contact_seq:012d}",
        }
        self.contacts.append(contact)
        return httpx.Response(200, json={"Contacts": [contact]})

    def _create_journal(self, recorded: RecordedRequest) -> httpx.Response:
        body = dict(recorded.json or {})
        self._journal_seq += 1
        journal = {
            **body,
            "ManualJournalID": f"{JOURNAL_ID[:-2]}{self._journal_seq:02d}",
            "Number": f"MJ-{self._journal_seq:04d}",
        }
        self.created_journals.append(journal)
        return httpx.Response(200, json={"ManualJournals": [journal]})


# --------------------------------------------------------------------------- #
# Wiring helpers
# --------------------------------------------------------------------------- #
def make_xero_settings(**overrides: Any) -> Settings:
    """Settings with Xero credentials, the push gate open and the fake's URLs."""
    values: dict[str, Any] = {
        "xero_client_id": "test-xero-client",
        "xero_client_secret": "test-xero-secret",
        "xero_redirect_uri": "http://127.0.0.1:8000/api/v1/xero/callback",
        "xero_authorize_url": "https://login.xero.com/identity/connect/authorize",
        "xero_token_url": "https://identity.xero.com/connect/token",
        "xero_connections_url": "https://api.xero.com/connections",
        "xero_api_base_url": "https://api.xero.com/api.xro/2.0",
        "xero_push_enabled": True,
        "xero_push_status": "AUTHORISED",
        "xero_request_timeout_seconds": 5,
    }
    values.update(overrides)
    return Settings(**values)


def make_xero_client(fake: FakeXero, settings: Settings | None = None) -> XeroClient:
    """A real :class:`XeroClient` wired to the fake transport (no socket is opened)."""
    resolved = settings or make_xero_settings()
    http_client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return XeroClient(resolved, http_client=http_client)


def seed_connection(
    *,
    access_token: str = "access-token-1",
    refresh_token: str = "refresh-token-1",
    expires_in_seconds: int = 1800,
    tenant_id: str = TENANT_ID,
    tenant_name: str = TENANT_NAME,
    scopes: str = DEFAULT_SCOPES,
) -> None:
    """Store one linked organisation (its own session, so the lock-guarded refresh sees it)."""
    with session_scope() as db:
        db.execute(delete(XeroConnection))
        db.add(
            XeroConnection(
                tenant_id=tenant_id,
                tenant_name=tenant_name,
                tenant_type="ORGANISATION",
                access_token=access_token,
                refresh_token=refresh_token,
                token_expires_at=utcnow() + timedelta(seconds=expires_in_seconds),
                scopes=scopes,
                connected_at=utcnow(),
                updated_at=utcnow(),
            )
        )


def set_mapping(db: Any, **changes: Any) -> dict[str, Any]:
    """Write ``accounting.xero_mapping`` as the defaults plus ``changes`` (nested accounts ok)."""
    document = xero_payload.default_xero_mapping()
    accounts = changes.pop("accounts", None)
    if isinstance(accounts, Mapping):
        for slot, patch in accounts.items():
            if slot in document["accounts"] and isinstance(patch, Mapping):
                document["accounts"][slot].update(patch)
    document.update(changes)
    settings_service.set_value(
        db,
        xero_payload.XERO_MAPPING_KEY,
        document,
        description=xero_payload.XERO_MAPPING_DESCRIPTION,
    )
    db.flush()
    return document


def seed_payout(
    db: Any,
    *,
    payout_payload: Mapping[str, Any],
    transaction_payloads: list[dict[str, Any]],
    marketplace_id: str = "EBAY_GB",
    currency: str = "GBP",
) -> Any:
    """Insert the payout + parsed transactions/fees the way ``run_sync`` would (0 eBay calls)."""
    now = utcnow()
    _count, payouts = finances_service._upsert_payouts(
        db, [payout_payload], marketplace_id, currency, now
    )
    finances_service._upsert_transactions(
        db, transaction_payloads, marketplace_id, currency, now
    )
    db.flush()
    return payouts[str(payout_payload["payoutId"])]


__all__ = [
    "ACCOUNTING_PREFIX",
    "BILL_ID",
    "CONNECTIONS_PATH",
    "CONTACT_ID",
    "DEFAULT_ACCOUNTS",
    "DEFAULT_SCOPES",
    "DEFAULT_TAX_RATES",
    "INVOICE_ID",
    "JOURNAL_ID",
    "TENANT_ID",
    "TENANT_NAME",
    "TOKEN_PATH",
    "FakeXero",
    "RecordedRequest",
    "make_xero_client",
    "make_xero_settings",
    "seed_connection",
    "seed_payout",
    "set_mapping",
]
