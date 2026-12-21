"""HTTP contract for the Xero routes (P2-9) — dormant by default, manual only.

The real app runs; only the settings and Xero-client boundaries are the ``MockTransport``
fake. Every route is checked for its Xero-call cost (status/authorize/preview/stage/unlink 0,
accounts 2, push 4 for one invoice + CSV) and its typed refusals (409/422), plus the settings
whitelist entry for ``accounting.xero_mapping``, the per-payout ``xero`` block on
``GET /finances/payouts/{id}`` and that **no** request ever reads ``GET /Journals``.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import settings_dependency, xero_client_dependency
from app.db.base import session_scope
from app.db.enums import ProductStatus, SkuStatus
from app.models.dispatch import DispatchUnit
from app.models.product import Product
from app.models.sku import Sku

from ebay_factory import (
    PRODUCTION_PAYOUT_ID,
    payout_row,
    uk_production_payout_transactions,
)
from xero_factory import (
    TENANT_NAME,
    FakeXero,
    make_xero_client,
    make_xero_settings,
    seed_connection,
    seed_payout,
)

XERO = "/api/v1/xero"
FINANCES = "/api/v1/finances"
SETTINGS = "/api/v1/settings"


@pytest.fixture
def xero_api(client) -> Iterator[FakeXero]:
    """Wire the app to a configured ``FakeXero`` (gate open) and restore the overrides."""
    settings = make_xero_settings()
    fake = FakeXero()
    xero_client = make_xero_client(fake, settings)
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[xero_client_dependency] = lambda: xero_client
    try:
        yield fake
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(xero_client_dependency, None)


def _seed_production_payout() -> None:
    with session_scope() as db:
        seed_payout(
            db,
            payout_payload=payout_row(
                payout_id=PRODUCTION_PAYOUT_ID,
                amount="97.55",
                payout_date="2026-12-11T08:00:00.000Z",
            ),
            transaction_payloads=uk_production_payout_transactions(),
        )


def _mapping_from_api(client) -> dict:
    response = client.get(f"{SETTINGS}")
    assert response.status_code == 200
    for item in response.json()["items"]:
        if item["key"] == "accounting.xero_mapping":
            return dict(item["value"])
    raise AssertionError("accounting.xero_mapping is not seeded")


def _put_mapping(client, document: dict) -> None:
    response = client.put(
        f"{SETTINGS}/accounting.xero_mapping", json={"value": document}
    )
    assert response.status_code == 200, response.text


def _verify_mapping(client, **changes) -> dict:
    document = _mapping_from_api(client)
    document.update({"verified": True, **changes})
    _put_mapping(client, document)
    return document


def _ready(client) -> None:
    """Connection stored + mapping verified: everything except the document itself."""
    seed_connection(access_token="access-token-1")
    _verify_mapping(client)


def _seed_cogs() -> None:
    with session_scope() as db:
        rows = [
            ("13-15578-21823", 700, 1),
            ("19-15565-10956", 400, 1),
        ]
        for sequence, (order_id, cost_cents, quantity) in enumerate(rows, start=1):
            sku_code = f"SKU-{sequence:04d}"
            sku = Sku(
                code=sku_code,
                prefix="SKU",
                sequence_number=sequence,
                status=SkuStatus.ASSIGNED,
            )
            db.add(sku)
            db.flush()
            product = Product(
                sku_id=sku.id,
                sku_code=sku_code,
                status=ProductStatus.PUBLISHED,
                title=f"Item {sku_code}",
                description="A described item for the Xero API tests.",
                category_id="15687",
                price_cents=2_499,
                quantity=1,
                cost_cents=cost_cents,
            )
            db.add(product)
            db.flush()
            db.add(
                DispatchUnit(
                    product_id=product.id,
                    sku_code=sku_code,
                    ebay_order_id=order_id,
                    marketplace_id="EBAY_GB",
                    quantity=quantity,
                )
            )
            db.flush()


# --------------------------------------------------------------------------- #
# Status, authorize, callback, unlink
# --------------------------------------------------------------------------- #
def test_status_is_zero_call_and_reports_the_seeded_mapping(client, xero_api) -> None:
    response = client.get(f"{XERO}/status")
    assert response.status_code == 200
    body = response.json()
    assert body["configured"] is True
    assert body["push_enabled"] is True
    assert body["push_ready"] is True
    assert body["push_status"] == "AUTHORISED"
    assert body["connected"] is False
    assert body["mapping_verified"] is False
    accounts = body["mapping"]["accounts"]
    assert accounts["sales"] == {
        "code": "LMB40",
        "name": "eBay Sales",
        "tax_type": "OUTPUT2",
    }
    assert accounts["fees"]["code"] == "LMB44"
    assert accounts["fees"]["tax_type"] == "INPUT2"
    assert accounts["rollover"]["code"] == "LMB46"
    assert body["mapping"]["cogs_expense_account"] == ""
    assert body["mapping"]["inventory_asset_account"] == ""
    assert body["mapping"]["export_tax_type"] == "ZERORATEDOUTPUT"
    assert "accounting.invoices" in body["scopes"]
    assert "accounting.journals.read" not in body["scopes"]
    assert xero_api.requests == []

    # /config advertises the integration as configured (dormant until connected + pushed).
    config = client.get("/api/v1/config").json()
    assert config["features"]["xero_configured"] is True


def test_authorize_builds_the_granular_scope_url(client, xero_api) -> None:
    response = client.get(f"{XERO}/authorize")
    assert response.status_code == 200
    body = response.json()
    assert body["authorize_url"].startswith("https://login.xero.com/identity/connect/authorize?")
    assert "accounting.invoices" in body["authorize_url"]
    assert "accounting.journals.read" not in body["authorize_url"]
    assert "accounting.transactions" not in body["authorize_url"]
    assert body["state"]
    assert xero_api.requests == []

    unconfigured = make_xero_settings(xero_client_id="", xero_client_secret="")
    client.app.dependency_overrides[settings_dependency] = lambda: unconfigured
    refused = client.get(f"{XERO}/authorize")
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "XERO_NOT_CONFIGURED"


def test_callback_connects_the_tenant_and_unlink_forgets_it(client, xero_api) -> None:
    state = client.get(f"{XERO}/authorize").json()["state"]

    callback = client.get(
        f"{XERO}/callback", params={"code": "code-1", "state": state}
    )
    assert callback.status_code == 200
    assert "text/html" in callback.headers["content-type"]
    assert "Xero connected" in callback.text
    assert TENANT_NAME in callback.text
    assert xero_api.token_requests[0]["grant_type"] == "authorization_code"
    assert any(request.path == "/connections" for request in xero_api.requests)

    status_body = client.get(f"{XERO}/status").json()
    assert status_body["connected"] is True
    assert status_body["tenant_name"] == TENANT_NAME

    # The state is single-use; a forged one and a declined consent are typed 422s.
    reused = client.get(f"{XERO}/callback", params={"code": "code-1", "state": state})
    assert reused.status_code == 422
    assert reused.json()["error"]["code"] == "XERO_STATE_INVALID"
    forged = client.get(f"{XERO}/callback", params={"code": "code-1", "state": "nope"})
    assert forged.status_code == 422
    declined = client.get(f"{XERO}/callback", params={"error": "access_denied"})
    assert declined.status_code == 422
    assert declined.json()["error"]["code"] == "XERO_CONSENT_DENIED"

    requests_before = len(xero_api.requests)
    removed = client.delete(f"{XERO}/connection")
    assert removed.status_code == 200
    assert removed.json() == {"removed": 1}
    assert len(xero_api.requests) == requests_before  # local only
    assert client.get(f"{XERO}/status").json()["connected"] is False


# --------------------------------------------------------------------------- #
# Preview / stage / push / attach-csv
# --------------------------------------------------------------------------- #
def test_preview_and_stage_are_zero_call_and_push_is_gated(client, xero_api) -> None:
    _seed_production_payout()

    preview = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/preview", json={}
    )
    assert preview.status_code == 200
    body = preview.json()
    assert body["kind"] == "payout"
    assert body["blocked"] == []
    assert body["reconciled"] is True
    assert body["payout_amount_cents"] == 9755
    assert [doc["part"] for doc in body["documents"]] == ["single"]
    doc = body["documents"][0]
    assert doc["doc_type"] == "ACCREC"
    assert doc["reference"] == "(£97.55) eBay-7901262943"
    assert doc["total_cents"] == 9755
    assert doc["payload"]["Status"] == "AUTHORISED"
    assert doc["payload"]["DueDate"] == doc["payload"]["Date"] == "2026-12-11"
    assert "InvoiceNumber" not in doc["payload"]
    assert len(doc["lines"]) == 6
    assert xero_api.requests == []

    staged = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/stage", json={})
    assert staged.status_code == 200
    assert staged.json()["xero_calls"] == 0
    assert [doc["status"] for doc in staged.json()["documents"]] == ["STAGED"]
    assert xero_api.requests == []

    detail = client.get(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}").json()
    xero_block = detail["xero"]
    assert xero_block["configured"] is True
    assert xero_block["connected"] is False
    assert xero_block["mapping_verified"] is False
    assert xero_block["cogs_configured"] is False
    assert [doc["status"] for doc in xero_block["documents"]] == ["STAGED"]
    assert xero_block["documents"][0]["lines"][0]["account_code"] == "LMB40"

    # No connection yet: the push is refused before any call.
    refused = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "XERO_NOT_CONNECTED"
    assert xero_api.requests == []

    seed_connection(access_token="access-token-1")
    unverified = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={}
    )
    assert unverified.status_code == 409
    assert unverified.json()["error"]["code"] == "XERO_MAPPING_NOT_VERIFIED"
    assert xero_api.requests == []

    # The mapping is edited through the settings whitelist and verified there.
    mapping = _mapping_from_api(client)
    assert mapping["verified"] is False
    _verify_mapping(client)
    assert client.get(f"{XERO}/status").json()["mapping_verified"] is True

    pushed = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert pushed.status_code == 200, pushed.text
    pushed_body = pushed.json()
    assert pushed_body["pushed"] == 1
    assert pushed_body["xero_calls"] == 4
    result_doc = pushed_body["documents"][0]
    assert result_doc["status"] == "PUSHED"
    assert result_doc["xero_number"] == "INV-0001"
    assert result_doc["attachment_name"] == "ebay-payout-7901262943.csv"
    assert result_doc["attachment_uploaded_at"] is not None
    assert len(xero_api.created_invoices) == 1
    assert xero_api.created_invoices[0]["Reference"] == "(£97.55) eBay-7901262943"
    assert not any(r.path.endswith("/Journals") for r in xero_api.requests)

    # Pushing again is a 0-call no-op reported as such.
    requests_before = len(xero_api.requests)
    again = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert again.status_code == 200
    assert again.json()["pushed"] == 0
    assert again.json()["xero_calls"] == 0
    assert len(xero_api.requests) == requests_before

    # Staging a pushed payout is the local duplicate guard.
    duplicate = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/stage", json={}
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "XERO_DOCUMENT_ALREADY_PUSHED"


def test_push_refreshes_an_expired_token_without_hitting_the_sqlite_write_lock(
    client, xero_api
) -> None:
    # The request session stages the XeroDocument rows; the first client.* call then refreshes
    # ``xero_connections`` on its own session. Without a commit first, SQLite answers the
    # refresh with "database is locked" and the route returns 500 instead of 200.
    _seed_production_payout()
    seed_connection(
        access_token="expired-access",
        refresh_token="refresh-token-1",
        expires_in_seconds=-10,
    )
    _verify_mapping(client)

    response = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pushed"] == 1
    assert body["xero_calls"] == 4
    assert body["documents"][0]["status"] == "PUSHED"
    refreshes = [r for r in xero_api.token_requests if r["grant_type"] == "refresh_token"]
    assert [r["refresh_token"] for r in refreshes] == ["refresh-token-1"]
    assert xero_api.find("POST", "/api.xro/2.0/Invoices")[0].header("authorization") == (
        "Bearer access-1"
    )
    assert len(xero_api.attachments) == 1

    # The rotated token is persisted: a follow-up push is a 0-call no-op with no second refresh.
    token_requests_before = len(xero_api.token_requests)
    again = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert again.status_code == 200
    assert again.json()["xero_calls"] == 0
    assert len(xero_api.token_requests) == token_requests_before


def test_push_is_409_while_the_master_gate_is_closed(client, xero_api) -> None:
    _seed_production_payout()
    _ready(client)
    closed = make_xero_settings(xero_push_enabled=False)
    client.app.dependency_overrides[settings_dependency] = lambda: closed

    refused = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert refused.status_code == 409
    error = refused.json()["error"]
    assert error["code"] == "XERO_PUSH_DISABLED"
    assert "XERO_PUSH_ENABLED=true" in error["message"]
    assert xero_api.requests == []


def test_remote_duplicate_returns_409_with_the_remote_documents(client, xero_api) -> None:
    _seed_production_payout()
    _ready(client)
    xero_api.invoices = [
        {
            "InvoiceID": "remote-1",
            "InvoiceNumber": "INV-0043",
            "Reference": "LMB-eBay-7901262943-1",
            "Status": "AUTHORISED",
            "Type": "ACCREC",
        }
    ]

    refused = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert refused.status_code == 409
    error = refused.json()["error"]
    assert error["code"] == "XERO_REMOTE_DUPLICATE"
    assert "INV-0043" in error["message"]
    assert error["details"]["documents"][0]["reference"] == "LMB-eBay-7901262943-1"
    assert xero_api.created_invoices == []
    assert [r.path for r in xero_api.requests] == ["/api.xro/2.0/Invoices"]

    # A VOIDED invoice never blocks the re-push.
    xero_api.invoices[0]["Status"] = "VOIDED"
    pushed = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert pushed.status_code == 200
    assert pushed.json()["pushed"] == 1


# --------------------------------------------------------------------------- #
# Accounts check, 404s, attach-csv, the opt-in COGS journal
# --------------------------------------------------------------------------- #
def test_accounts_endpoint_costs_two_calls_and_flags_missing_codes(client, xero_api) -> None:
    refused = client.get(f"{XERO}/accounts")
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "XERO_NOT_CONNECTED"
    assert xero_api.requests == []

    seed_connection(access_token="access-token-1")
    response = client.get(f"{XERO}/accounts")
    assert response.status_code == 200
    body = response.json()
    assert body["xero_calls"] == 2
    assert body["missing"] == []
    assert len(body["slots"]) == 10
    assert all(slot["found"] for slot in body["slots"])
    sales = next(slot for slot in body["slots"] if slot["slot"] == "sales")
    assert (sales["code"], sales["account_name"], sales["tax_type"]) == (
        "LMB40",
        "eBay Sales",
        "OUTPUT2",
    )
    assert any(account["code"] == "LMB40" for account in body["accounts"])
    assert any(rate["tax_type"] == "OUTPUT2" for rate in body["tax_rates"])
    assert [r.path for r in xero_api.requests] == [
        "/api.xro/2.0/Accounts",
        "/api.xro/2.0/TaxRates",
    ]

    xero_api.accounts = [
        account for account in xero_api.accounts if account["Code"] != "LMB46"
    ]
    degraded = client.get(f"{XERO}/accounts").json()
    assert degraded["missing"] == ["LMB46"]


def test_unknown_payout_is_404_and_kind_is_validated(client, xero_api) -> None:
    missing = client.post("/api/v1/finances/payouts/NOPE/xero/preview", json={})
    assert missing.status_code == 404
    missing_stage = client.post("/api/v1/finances/payouts/NOPE/xero/stage", json={})
    assert missing_stage.status_code == 404
    _seed_production_payout()
    bad_kind = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/preview",
        json={"kind": "credit_note"},
    )
    assert bad_kind.status_code == 422
    assert xero_api.requests == []


def test_attach_csv_retries_only_the_attachment_and_404s_without_an_invoice(
    client, xero_api
) -> None:
    _seed_production_payout()
    _ready(client)

    none_yet = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/attach-csv")
    assert none_yet.status_code == 404
    assert xero_api.requests == []

    attachment_prefix = "/api.xro/2.0/Invoices/"
    xero_api.failures[("POST", attachment_prefix)] = (
        500,
        {"Title": "Internal error", "Message": "Attachment store unavailable"},
    )
    failed = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={})
    assert failed.status_code == 502
    assert "Attachment store unavailable" in failed.json()["error"]["message"]
    assert len(xero_api.created_invoices) == 1

    detail = client.get(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}").json()["xero"]
    doc = detail["documents"][0]
    assert doc["status"] == "FAILED"
    assert doc["xero_document_id"]
    assert "CSV attachment failed" in doc["error"]

    xero_api.failures.clear()
    requests_before = len(xero_api.requests)
    retried = client.post(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/attach-csv")
    assert retried.status_code == 200
    body = retried.json()
    assert body["pushed"] == 1
    assert body["xero_calls"] == 1
    assert len(xero_api.created_invoices) == 1
    new_requests = xero_api.requests[requests_before:]
    assert [r.method for r in new_requests] == ["POST"]
    assert "/Attachments/ebay-payout-7901262943.csv" in new_requests[0].path
    detail = client.get(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}").json()["xero"]
    assert detail["documents"][0]["status"] == "PUSHED"
    assert detail["documents"][0]["error"] is None


def test_cogs_journal_is_opt_in_and_posts_one_manual_journal(client, xero_api) -> None:
    _seed_production_payout()
    _seed_cogs()
    _ready(client)

    blocked = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={"kind": "cogs"}
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "XERO_COGS_ACCOUNTS_MISSING"
    assert xero_api.requests == []

    preview = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/preview", json={"kind": "cogs"}
    )
    assert preview.status_code == 200
    assert preview.json()["blocked"] == ["XERO_COGS_ACCOUNTS_MISSING"]
    assert preview.json()["documents"] == []

    _verify_mapping(client, cogs_expense_account="310", inventory_asset_account="630")
    ready = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/preview", json={"kind": "cogs"}
    )
    assert ready.status_code == 200
    docs = ready.json()["documents"]
    assert [doc["doc_type"] for doc in docs] == ["MANUAL_JOURNAL"]
    assert docs[0]["total_cents"] == 1100
    assert docs[0]["payload"]["Status"] == "POSTED"
    assert docs[0]["payload"]["LineAmountTypes"] == "NoTax"

    pushed = client.post(
        f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}/xero/push", json={"kind": "cogs"}
    )
    assert pushed.status_code == 200, pushed.text
    body = pushed.json()
    assert body["pushed"] == 1
    assert body["xero_calls"] == 1
    assert [r.path for r in xero_api.requests] == ["/api.xro/2.0/ManualJournals"]
    assert xero_api.attachments == []
    assert xero_api.created_invoices == []
    journal = xero_api.created_journals[0]
    assert journal["JournalLines"] == [
        {
            "LineAmount": 11.0,
            "AccountCode": "310",
            "Description": "Cost of goods sold - eBay payout 7901262943",
        },
        {
            "LineAmount": -11.0,
            "AccountCode": "630",
            "Description": "Inventory relief - eBay payout 7901262943",
        },
    ]
    assert not any(r.path.endswith("/Journals") for r in xero_api.requests)
    detail = client.get(f"{FINANCES}/payouts/{PRODUCTION_PAYOUT_ID}").json()["xero"]
    assert detail["cogs_configured"] is True
    cogs_docs = [doc for doc in detail["documents"] if doc["doc_type"] == "MANUAL_JOURNAL"]
    assert len(cogs_docs) == 1
    assert cogs_docs[0]["status"] == "PUSHED"
    assert cogs_docs[0]["xero_number"] == "MJ-0001"
