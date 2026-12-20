"""Client + OAuth tests for :mod:`app.services.xero.client` / ``.auth`` against ``FakeXero``.

Every request goes through the real ``XeroClient`` on an ``httpx.MockTransport``: the tests
pin the headers (``Authorization: Bearer``, ``Xero-tenant-id``, ``Idempotency-Key``), the
lock-guarded refresh-token rotation, the sanitised attachment path and the typed error
mapping (Xero's own ``Message`` + first validation error are kept verbatim). By construction
the app never asks for ``GET /Journals`` — asserted here against every recorded request.
"""

from __future__ import annotations

import base64
import threading
from urllib.parse import parse_qs, urlparse

import pytest
from app.core.config import Settings
from app.services.xero import auth as xero_auth
from app.services.xero import client as xero_client_module
from app.services.xero.auth import XeroAuthManager
from app.services.xero.errors import (
    XeroApiError,
    XeroAuthError,
    XeroNotConfiguredError,
    XeroScopeMissingError,
)

from xero_factory import (
    CONTACT_ID,
    TENANT_ID,
    FakeXero,
    make_xero_client,
    make_xero_settings,
    seed_connection,
)

INVOICE_BODY = {
    "Type": "ACCREC",
    "Contact": {"ContactID": CONTACT_ID},
    "Date": "2026-12-11",
    "DueDate": "2026-12-11",
    "Reference": "(£97.55) eBay-7901262943",
    "LineAmountTypes": "Inclusive",
    "Status": "AUTHORISED",
    "CurrencyCode": "GBP",
    "LineItems": [
        {
            "Description": "eBay Sales",
            "Quantity": 1,
            "UnitAmount": 97.55,
            "AccountCode": "LMB40",
            "TaxType": "OUTPUT2",
        }
    ],
}


def test_default_scopes_are_granular_and_never_ask_for_journals_read() -> None:
    settings = Settings(_env_file=None)
    scopes = settings.xero_scope_list
    assert scopes == [
        "offline_access",
        "accounting.invoices",
        "accounting.manualjournals",
        "accounting.attachments",
        "accounting.contacts",
        "accounting.settings.read",
    ]
    assert "accounting.transactions" not in scopes
    assert "accounting.journals.read" not in scopes
    assert settings.xero_push_enabled is False
    assert settings.xero_push_status == "AUTHORISED"
    assert settings.xero_configured is False
    assert settings.xero_push_ready is False


def test_authorize_url_uses_granular_scopes_and_echoes_state() -> None:
    settings = make_xero_settings()
    url = XeroAuthManager(settings).authorize_url("state-123")
    parsed = urlparse(url)
    query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
    assert parsed.scheme == "https"
    assert parsed.netloc == "login.xero.com"
    assert query["response_type"] == "code"
    assert query["client_id"] == "test-xero-client"
    assert query["redirect_uri"] == settings.xero_redirect_uri
    assert query["state"] == "state-123"
    assert query["scope"].split() == settings.xero_scope_list
    assert "accounting.transactions" not in query["scope"]
    assert "accounting.journals.read" not in query["scope"]


def test_authorize_requires_credentials() -> None:
    settings = make_xero_settings(xero_client_id="", xero_client_secret="")
    with pytest.raises(XeroNotConfiguredError):
        XeroAuthManager(settings).authorize_url("state")


def test_code_exchange_and_tenant_listing_use_basic_auth() -> None:
    fake = FakeXero()
    settings = make_xero_settings()
    client = make_xero_client(fake, settings)

    token = client.auth.exchange_code("code-123")
    assert token.access_token == "access-1"
    assert token.refresh_token == "refresh-1"
    assert token.expires_in == 1800

    exchange = fake.token_requests[0]
    assert exchange["grant_type"] == "authorization_code"
    assert exchange["code"] == "code-123"
    assert exchange["redirect_uri"] == settings.xero_redirect_uri
    expected = base64.b64encode(b"test-xero-client:test-xero-secret").decode("ascii")
    assert exchange["authorization"] == f"Basic {expected}"
    assert exchange["content_type"] == "application/x-www-form-urlencoded"

    tenants = client.auth.fetch_tenants(token.access_token)
    assert tenants and tenants[0]["tenantId"] == TENANT_ID


def test_refresh_rotation_is_guarded_by_a_process_wide_lock() -> None:
    # The module exposes a real threading.Lock used around every refresh-token rotation.
    assert isinstance(xero_auth._REFRESH_LOCK, type(threading.Lock()))

    seed_connection(
        access_token="expired-access",
        refresh_token="refresh-token-1",
        expires_in_seconds=-10,
    )
    fake = FakeXero()
    client = make_xero_client(fake)

    assert client.get_accounts()

    refreshes = [r for r in fake.token_requests if r["grant_type"] == "refresh_token"]
    assert len(refreshes) == 1
    assert refreshes[0]["refresh_token"] == "refresh-token-1"
    assert refreshes[0]["authorization"].startswith("Basic ")
    accounting = fake.find("GET", "/api.xro/2.0/Accounts")
    assert accounting[0].header("authorization") == "Bearer access-1"

    from app.db.base import session_scope
    from app.models.xero import XeroConnection
    from sqlalchemy import select

    with session_scope() as db:
        row = db.scalars(select(XeroConnection)).one()
        assert row.access_token == "access-1"
        assert row.refresh_token == "refresh-1"
        assert row.last_refreshed_at is not None

    # A second call reuses the fresh token: no second token request.
    assert client.get_accounts()
    assert len([r for r in fake.token_requests if r["grant_type"] == "refresh_token"]) == 1


def test_concurrent_requests_rotate_the_refresh_token_only_once() -> None:
    seed_connection(
        access_token="expired-access",
        refresh_token="refresh-token-1",
        expires_in_seconds=-10,
    )
    fake = FakeXero()
    barrier = threading.Barrier(2)
    results: list[tuple[str, str]] = []
    errors: list[BaseException] = []
    guard = threading.Lock()

    def worker() -> None:
        client = make_xero_client(fake)
        try:
            barrier.wait(timeout=5)
            credentials = client.auth.credentials()
            with guard:
                results.append(credentials)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            with guard:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert errors == []
    assert len(results) == 2
    assert {token for token, _tenant in results} == {"access-1"}
    refreshes = [r for r in fake.token_requests if r["grant_type"] == "refresh_token"]
    # FakeXero rejects a re-used refresh token (Xero rotates/revokes), so a race would fail.
    assert len(refreshes) == 1


def test_api_headers_idempotency_key_attachment_path_and_no_journal_reads() -> None:
    seed_connection(access_token="access-token-1")
    fake = FakeXero()
    client = make_xero_client(fake)

    accounts = client.get_accounts()
    assert any(row["Code"] == "LMB40" for row in accounts)
    assert client.get_tax_rates()
    assert client.ensure_contact("eBay") == CONTACT_ID
    assert client.search_invoices("7901262943") == []

    invoice = client.create_invoice(
        INVOICE_BODY, idempotency_key="11111111-1111-1111-1111-111111111111"
    )
    assert invoice["InvoiceNumber"] == "INV-0001"
    assert invoice["InvoiceID"]
    attachment = client.upload_attachment(
        invoice["InvoiceID"],
        "ebay<payout>/7901262943.csv",
        b"payout_id,amount\n7901262943,97.55\n",
    )
    assert attachment["Attachments"][0]["FileName"] == "ebaypayout7901262943.csv"
    journal = client.create_manual_journal(
        {"Narration": "COGS", "Date": "2026-12-11", "Status": "POSTED", "LineAmountTypes": "NoTax",
         "JournalLines": [
             {"LineAmount": 11.0, "AccountCode": "310", "Description": "COGS"},
             {"LineAmount": -11.0, "AccountCode": "630", "Description": "Inventory"},
         ]},
        idempotency_key="22222222-2222-2222-2222-222222222222",
    )
    assert journal["Number"] == "MJ-0001"

    for recorded in fake.api_requests():
        assert recorded.header("authorization") == "Bearer access-token-1"
        assert recorded.header("xero-tenant-id") == TENANT_ID
        assert recorded.header("accept") == "application/json"

    invoice_posts = fake.find("POST", "/api.xro/2.0/Invoices")
    assert invoice_posts[0].header("idempotency-key") == "11111111-1111-1111-1111-111111111111"
    assert invoice_posts[0].json == INVOICE_BODY
    journal_posts = fake.find("POST", "/api.xro/2.0/ManualJournals")
    assert journal_posts[0].header("idempotency-key") == "22222222-2222-2222-2222-222222222222"

    attachment_posts = [
        r for r in fake.requests if r.method == "POST" and "/Attachments/" in r.path
    ]
    assert len(attachment_posts) == 1
    assert attachment_posts[0].path == (
        f"/api.xro/2.0/Invoices/{invoice['InvoiceID']}/Attachments/ebaypayout7901262943.csv"
    )
    assert attachment_posts[0].header("content-type") == "text/csv"
    assert fake.attachments[0]["content"].startswith(b"payout_id,amount")

    # No GET /Journals, ever — the module has no such method and no request path matches it.
    assert not hasattr(client, "get_journals")
    assert not hasattr(xero_client_module, "JOURNALS_PATH")
    assert not any(
        r.path.endswith("/Journals") and r.method == "GET" for r in fake.requests
    )


def test_ensure_contact_creates_ebay_on_a_fresh_company() -> None:
    seed_connection(access_token="access-token-1")
    fake = FakeXero(contacts=[])
    client = make_xero_client(fake)

    contact_id = client.ensure_contact("eBay")
    assert contact_id != ""
    posts = fake.find("POST", "/api.xro/2.0/Contacts")
    assert posts[0].json == {"Name": "eBay", "IsCustomer": True, "IsSupplier": True}
    assert fake.contacts[0]["Name"] == "eBay"

    # The next call finds it with a GET only (no second POST).
    assert client.ensure_contact("eBay") == contact_id
    assert len(fake.find("POST", "/api.xro/2.0/Contacts")) == 1


def test_search_invoices_sends_only_the_payout_term_and_filters_bills_locally() -> None:
    seed_connection(access_token="access-token-1")
    fake = FakeXero(
        invoices=[
            {
                "InvoiceID": "i-1",
                "InvoiceNumber": "INV-0001",
                "Reference": "(£97.55) eBay-7901262943",
                "Status": "AUTHORISED",
                "Type": "ACCREC",
            },
            {
                "InvoiceID": "b-1",
                "InvoiceNumber": "LMB-eBay-7901262943-1",
                "Reference": "",
                "Status": "AUTHORISED",
                "Type": "ACCPAY",
            },
            {
                "InvoiceID": "i-9",
                "InvoiceNumber": "INV-0009",
                "Reference": "(£97.55) eBay-79012629430",
                "Status": "AUTHORISED",
                "Type": "ACCREC",
            },
        ]
    )
    client = make_xero_client(fake)

    # One SearchTerm-only call returns invoices *and* bills: GET /Invoices has no Type param.
    found = client.search_invoices("7901262943")
    assert [row["InvoiceID"] for row in found] == ["i-1", "b-1", "i-9"]
    request = fake.find("GET", "/api.xro/2.0/Invoices")[0]
    assert request.query == {"SearchTerm": ["7901262943"]}
    assert request.query_one("Type") is None

    # An ACCPAY plan narrows the same rows locally and sends the same single-parameter query.
    bills = client.search_invoices("7901262943", invoice_type="ACCPAY")
    assert [row["InvoiceID"] for row in bills] == ["b-1"]
    bill_request = fake.find("GET", "/api.xro/2.0/Invoices")[1]
    assert bill_request.query == {"SearchTerm": ["7901262943"]}
    assert bill_request.query_one("Type") is None


def test_errors_are_typed_and_carry_xeros_own_message() -> None:
    seed_connection(access_token="access-token-1")
    fake = FakeXero()
    fake.failures[("POST", "/api.xro/2.0/Invoices")] = (
        400,
        {
            "Type": "ValidationException",
            "Message": "A validation exception occurred",
            "Elements": [
                {"ValidationErrors": [{"Message": "Account code 'LMB99' is not valid"}]}
            ],
        },
    )
    client = make_xero_client(fake)
    with pytest.raises(XeroApiError) as invalid:
        client.create_invoice(INVOICE_BODY, idempotency_key="key-1")
    assert "A validation exception occurred" in invalid.value.message
    assert "Account code 'LMB99' is not valid" in invalid.value.message
    assert invalid.value.details["http_status"] == 400
    assert "LMB99" in invalid.value.details["xero_message"]
    assert invalid.value.status_code == 502

    fake.failures.clear()
    fake.failures[("GET", "/api.xro/2.0/Accounts")] = (
        403,
        {"Title": "Forbidden", "Message": "insufficient scope"},
    )
    with pytest.raises(XeroScopeMissingError) as forbidden:
        client.get_accounts()
    assert forbidden.value.status_code == 409
    assert "insufficient scope" in forbidden.value.message

    fake.failures.clear()
    fake.failures[("GET", "/api.xro/2.0/Accounts")] = (
        401,
        {"Title": "Unauthorized", "Message": "Token expired"},
    )
    with pytest.raises(XeroAuthError) as unauthorised:
        client.get_accounts()
    assert unauthorised.value.status_code == 502
