"""Service tests for :mod:`app.services.xero_service` — preview/stage/push against ``FakeXero``.

The contract under test: preview and stage cost **0 Xero calls**; push is the only write
path and is gated (``XERO_PUSH_ENABLED``, a connected tenant, a verified mapping, a
reconciled payout, a pushable plan); it posts the exact invoice body with a deterministic
``Idempotency-Key`` and uploads the reconciled CSV; duplicates (ours and LinkMyBooks') block
it while VOIDED/DELETED invoices and bills do not; an attachment failure retries without a second
invoice; the split-month pair retries partially; COGS is an opt-in manual journal; and no
request ever reads ``GET /Journals``. SQLite has a single writer, so no ``client.*`` call may
run while this session holds an uncommitted write: an expired token refreshes
``xero_connections`` from the auth manager's own session and would fail "database is locked".
"""

from __future__ import annotations

import uuid
from datetime import datetime

import httpx
import pytest
from app.core.exceptions import ConflictError, ValidationAppError
from app.db.enums import ProductStatus, SkuStatus
from app.models.dispatch import DispatchUnit
from app.models.finance import EbayFinanceTransaction
from app.models.product import Product
from app.models.sku import Sku
from app.models.xero import XeroDocument
from app.services import xero_service
from app.services.xero import auth as xero_auth
from app.services.xero import client as xero_client_module
from app.services.xero.errors import (
    XeroApiError,
    XeroMappingNotVerifiedError,
    XeroNotConfiguredError,
    XeroNotConnectedError,
    XeroPushDisabledError,
)
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ebay_factory import (
    PRODUCTION_PAYOUT_ID,
    RETURN_PAYOUT_ID,
    debit_transaction,
    payout_row,
    uk_production_payout_transactions,
    uk_return_payout_transactions,
)
from xero_factory import (
    BILL_ID,
    CONTACT_ID,
    INVOICE_ID,
    TENANT_ID,
    TENANT_NAME,
    FakeXero,
    make_xero_client,
    make_xero_settings,
    seed_connection,
    seed_payout,
    set_mapping,
)

FIRST_INVOICE_ID = f"{INVOICE_ID[:-2]}01"
SECOND_INVOICE_ID = f"{INVOICE_ID[:-2]}02"
FIRST_BILL_ID = f"{BILL_ID[:-2]}01"

#: A refund-only payout (−£10.00): its Xero document is an ``ACCPAY`` bill.
NEGATIVE_PAYOUT_ID = "7901262999"


def _settings(**overrides):
    return make_xero_settings(**overrides)


def _seed_production(db: Session, *, amount: str = "97.55") -> None:
    seed_payout(
        db,
        payout_payload=payout_row(
            payout_id=PRODUCTION_PAYOUT_ID,
            amount=amount,
            payout_date="2026-12-11T08:00:00.000Z",
        ),
        transaction_payloads=uk_production_payout_transactions(),
    )


def _return_rows(mode: str = "all") -> list[dict]:
    rows = uk_return_payout_transactions()
    if mode == "all":
        return rows
    if mode == "dec":
        for row in rows:
            row["transactionDate"] = "2026-12-02T10:00:00.000Z"
        return rows
    if mode == "two":
        for row in rows:
            if row["transactionType"] != "DISPUTE":
                row["transactionDate"] = "2026-12-02T14:00:00.000Z"
        return rows
    raise AssertionError(mode)


def _seed_return(db: Session, *, mode: str = "two") -> None:
    seed_payout(
        db,
        payout_payload=payout_row(
            payout_id=RETURN_PAYOUT_ID,
            amount="60.29",
            payout_date="2026-12-02T08:00:00.000Z",
        ),
        transaction_payloads=_return_rows(mode),
    )


def _seed_negative(db: Session) -> None:
    """A refund-only payout stored as ``-10.00`` — its Xero document is an ``ACCPAY`` bill.

    ``seed_payout`` parses eBay's ``amount.value`` as a magnitude, so the negative payout amount
    is written directly on the row (the column is signed; the plan reads ``amount_cents``).
    """
    payout = seed_payout(
        db,
        payout_payload=payout_row(
            payout_id=NEGATIVE_PAYOUT_ID,
            amount="10.00",
            payout_date="2026-12-05T08:00:00.000Z",
        ),
        transaction_payloads=[
            debit_transaction(
                "REFUND",
                "TX-REFUND-1",
                amount="10.00",
                payout_id=NEGATIVE_PAYOUT_ID,
                date="2026-12-05T10:00:00.000Z",
            )
        ],
    )
    payout.amount_cents = -1000
    db.flush()


def _verified(db: Session) -> dict:
    return set_mapping(db, verified=True)


def _rows(db: Session, payout_id: str) -> dict[tuple[str, str], XeroDocument]:
    db.expire_all()
    return {
        (row.doc_type, row.part): row
        for row in db.scalars(select(XeroDocument).where(XeroDocument.payout_id == payout_id))
    }


# --------------------------------------------------------------------------- #
# Preview + stage (0 Xero calls)
# --------------------------------------------------------------------------- #
def test_preview_and_stage_cost_zero_xero_calls(db_session: Session) -> None:
    _seed_production(db_session)
    settings = _settings()
    fake = FakeXero()
    client = make_xero_client(fake, settings)

    preview = xero_service.preview(db_session, PRODUCTION_PAYOUT_ID, settings)
    assert preview.blocked == ()
    assert preview.reconciled is True
    assert preview.payout_amount_cents == 9755
    assert [doc.part for doc in preview.documents] == ["single"]
    doc = preview.documents[0]
    assert doc.doc_type == "ACCREC"
    assert doc.reference == "(£97.55) eBay-7901262943"
    assert doc.total_cents == 9755
    assert doc.stored is False
    codes = [line["account_code"] for line in doc.lines]
    assert codes == ["LMB40", "LMB44", "LMB44", "LMB44", "LMB44", "LMB44"]
    assert doc.idempotency_key and str(uuid.UUID(doc.idempotency_key)) == doc.idempotency_key

    staged = xero_service.stage(db_session, PRODUCTION_PAYOUT_ID, settings)
    db_session.commit()
    assert staged.xero_calls == 0
    assert staged.pushed == 0
    assert [doc.status for doc in staged.documents] == ["STAGED"]
    assert staged.documents[0].payload == doc.payload
    assert staged.documents[0].stored is True

    # Staging twice upserts the same row instead of duplicating it.
    xero_service.stage(db_session, PRODUCTION_PAYOUT_ID, settings)
    db_session.commit()
    rows = _rows(db_session, PRODUCTION_PAYOUT_ID)
    assert list(rows) == [("ACCREC", "single")]
    assert rows[("ACCREC", "single")].status == "STAGED"
    assert fake.requests == []
    assert client.requests == []


def test_stage_requires_credentials_but_not_a_connection(db_session: Session) -> None:
    _seed_production(db_session)
    with pytest.raises(XeroNotConfiguredError):
        xero_service.stage(
            db_session,
            PRODUCTION_PAYOUT_ID,
            _settings(xero_client_id="", xero_client_secret=""),
        )


def test_stale_staged_single_document_is_replaced_by_the_split_pair(db_session: Session) -> None:
    _seed_return(db_session, mode="dec")
    settings = _settings()
    first = xero_service.stage(db_session, RETURN_PAYOUT_ID, settings)
    db_session.commit()
    assert [doc.part for doc in first.documents] == ["single"]

    # Move the dispute hold back to 30 November: the plan becomes the two-month pair.
    db_session.execute(
        update(EbayFinanceTransaction)
        .where(EbayFinanceTransaction.transaction_id == "DISPUTE_HOLD-6797981302")
        .values(transaction_date=datetime(2026, 11, 30, 9, 0, 27))
    )
    db_session.commit()

    second = xero_service.stage(db_session, RETURN_PAYOUT_ID, settings)
    db_session.commit()
    assert [doc.part for doc in second.documents] == ["rollover_prev", "payout"]
    rows = _rows(db_session, RETURN_PAYOUT_ID)
    assert set(rows) == {("ACCREC", "rollover_prev"), ("ACCREC", "payout")}


# --------------------------------------------------------------------------- #
# Push gates
# --------------------------------------------------------------------------- #
def test_push_requires_config_gate_connection_and_verified_mapping(
    db_session: Session,
) -> None:
    _seed_production(db_session)
    fake = FakeXero()
    client = make_xero_client(fake)

    with pytest.raises(XeroNotConfiguredError) as unconfigured:
        xero_service.push(
            db_session,
            PRODUCTION_PAYOUT_ID,
            _settings(xero_client_id="", xero_client_secret=""),
            client,
        )
    assert unconfigured.value.status_code == 422

    with pytest.raises(XeroPushDisabledError) as disabled:
        xero_service.push(
            db_session, PRODUCTION_PAYOUT_ID, _settings(xero_push_enabled=False), client
        )
    assert disabled.value.status_code == 409
    assert disabled.value.code == "XERO_PUSH_DISABLED"

    db_session.commit()
    seed_connection(access_token="access-token-1")
    with pytest.raises(XeroMappingNotVerifiedError) as unverified:
        xero_service.push(db_session, PRODUCTION_PAYOUT_ID, _settings(), client)
    assert unverified.value.status_code == 409
    assert unverified.value.code == "XERO_MAPPING_NOT_VERIFIED"

    _verified(db_session)
    db_session.commit()
    xero_auth.XeroAuthManager.unlink(db_session)
    db_session.commit()
    with pytest.raises(XeroNotConnectedError) as disconnected:
        xero_service.push(db_session, PRODUCTION_PAYOUT_ID, _settings(), client)
    assert disconnected.value.code == "XERO_NOT_CONNECTED"

    assert fake.requests == []


# --------------------------------------------------------------------------- #
# The happy path: one invoice + one CSV attachment
# --------------------------------------------------------------------------- #
def test_push_posts_the_exact_invoice_and_attaches_the_reconciled_csv(
    db_session: Session,
) -> None:
    _seed_production(db_session)
    _verified(db_session)
    db_session.commit()
    seed_connection(access_token="access-token-1")
    settings = _settings()
    fake = FakeXero()
    client = make_xero_client(fake, settings)

    result = xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    db_session.commit()

    assert result.pushed == 1
    # 1 remote duplicate check + 1 contact lookup + 1 POST /Invoices + 1 CSV attachment.
    assert result.xero_calls == 4
    assert [doc.status for doc in result.documents] == ["PUSHED"]
    doc = result.documents[0]
    assert doc.xero_document_id == FIRST_INVOICE_ID
    assert doc.xero_number == "INV-0001"
    assert doc.attachment_name == "ebay-payout-7901262943.csv"
    assert doc.attachment_uploaded_at is not None
    assert doc.error is None
    assert doc.attempt_count == 1

    assert fake.paths() == [
        "/api.xro/2.0/Invoices",
        "/api.xro/2.0/Contacts",
        "/api.xro/2.0/Invoices",
        f"/api.xro/2.0/Invoices/{FIRST_INVOICE_ID}/Attachments/ebay-payout-7901262943.csv",
    ]
    search = fake.find("GET", "/api.xro/2.0/Invoices")[0]
    assert search.query_one("SearchTerm") == PRODUCTION_PAYOUT_ID
    assert search.query_one("Type") is None

    posted = fake.created_invoices[0]
    assert posted == {
        "Type": "ACCREC",
        "Contact": {"ContactID": CONTACT_ID},
        "Date": "2026-12-11",
        "DueDate": "2026-12-11",
        "Reference": "(£97.55) eBay-7901262943",
        "LineAmountTypes": "Inclusive",
        "Status": "AUTHORISED",
        "CurrencyCode": "GBP",
        "LineItems": [
            {"Description": "eBay Sales", "Quantity": 1, "UnitAmount": 124.98,
             "AccountCode": "LMB40", "TaxType": "OUTPUT2"},
            {"Description": "eBay Fees - Final Value Fee", "Quantity": 1, "UnitAmount": -15.05,
             "AccountCode": "LMB44", "TaxType": "INPUT2"},
            {"Description": "eBay Fees - Final Value Fee Fixed Per Order", "Quantity": 1,
             "UnitAmount": -0.96, "AccountCode": "LMB44", "TaxType": "INPUT2"},
            {"Description": "eBay Fees - Regulatory Operating Fee", "Quantity": 1,
             "UnitAmount": -0.52, "AccountCode": "LMB44", "TaxType": "INPUT2"},
            {"Description": "eBay Fees - Advertisement Fee", "Quantity": 1,
             "UnitAmount": -5.52, "AccountCode": "LMB44", "TaxType": "INPUT2"},
            {"Description": "eBay Fees - Shipping labels", "Quantity": 1, "UnitAmount": -5.38,
             "AccountCode": "LMB44", "TaxType": "INPUT2"},
        ],
        "InvoiceID": FIRST_INVOICE_ID,
        "InvoiceNumber": "INV-0001",
    }
    post = fake.find("POST", "/api.xro/2.0/Invoices")[0]
    assert post.header("idempotency-key") == doc.idempotency_key
    assert str(uuid.UUID(post.header("idempotency-key") or "")) == doc.idempotency_key
    assert "InvoiceNumber" not in post.json

    attachment = fake.attachments[0]
    assert attachment["invoice_id"] == FIRST_INVOICE_ID
    assert attachment["filename"] == "ebay-payout-7901262943.csv"
    assert attachment["content_type"] == "text/csv"
    csv_text = attachment["content"].decode("utf-8")
    assert csv_text.startswith("payout_id,payout_date,currency,transaction_id")
    assert "RECONCILIATION,reconciled,yes" in csv_text
    assert "RECONCILIATION,payout_amount,97.55,9755" in csv_text

    # Nothing ever reads the journal list, and no manual journal is posted on a payout push.
    assert not any(r.path.endswith("/Journals") for r in fake.requests)
    assert not fake.created_journals

    rows = _rows(db_session, PRODUCTION_PAYOUT_ID)
    row = rows[("ACCREC", "single")]
    assert row.status == "PUSHED"
    assert row.xero_document_id == FIRST_INVOICE_ID
    assert row.attachment_uploaded_at is not None
    assert row.pushed_at is not None

    # A second push is a 0-call no-op; staging again is a 409 local duplicate.
    requests_before = len(fake.requests)
    again = xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    assert again.pushed == 0
    assert again.xero_calls == 0
    assert len(fake.requests) == requests_before
    assert any("already pushed" in warning for warning in again.warnings)
    with pytest.raises(ConflictError) as duplicate:
        xero_service.stage(db_session, PRODUCTION_PAYOUT_ID, settings)
    assert duplicate.value.code == "XERO_DOCUMENT_ALREADY_PUSHED"
    assert duplicate.value.details["xero_number"] == "INV-0001"


# --------------------------------------------------------------------------- #
# Remote duplicate protection
# --------------------------------------------------------------------------- #
def _ready_to_push(db_session: Session, fake: FakeXero):
    _verify_and_connect(db_session)
    settings = _settings()
    return settings, make_xero_client(fake, settings)


def _verify_and_connect(db_session: Session) -> None:
    _verified(db_session)
    db_session.commit()
    seed_connection(access_token="access-token-1")


def test_remote_duplicate_blocks_our_and_linkmybooks_invoices(db_session: Session) -> None:
    _seed_production(db_session)
    fake = FakeXero(
        invoices=[
            {
                "InvoiceID": "remote-1",
                "InvoiceNumber": "INV-0042",
                "Reference": "(£97.55) eBay-7901262943",
                "Status": "AUTHORISED",
                "Type": "ACCREC",
            }
        ]
    )
    settings, client = _ready_to_push(db_session, fake)

    with pytest.raises(ConflictError) as clash:
        xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    assert clash.value.code == "XERO_REMOTE_DUPLICATE"
    assert clash.value.status_code == 409
    assert clash.value.details["documents"][0]["invoice_number"] == "INV-0042"
    assert fake.created_invoices == []
    assert fake.paths() == ["/api.xro/2.0/Invoices"]

    # LinkMyBooks' own reference format is caught too.
    fake.invoices = [
        {
            "InvoiceID": "remote-2",
            "InvoiceNumber": "INV-0043",
            "Reference": "LMB-eBay-7901262943-1",
            "Status": "AUTHORISED",
            "Type": "ACCREC",
        }
    ]
    with pytest.raises(ConflictError) as lmb:
        xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    assert lmb.value.code == "XERO_REMOTE_DUPLICATE"
    assert fake.created_invoices == []

    # A different payout id that merely shares a prefix must not block.
    fake.invoices = [
        {
            "InvoiceID": "remote-3",
            "InvoiceNumber": "INV-0044",
            "Reference": "(£97.55) eBay-79012629430",
            "Status": "AUTHORISED",
            "Type": "ACCREC",
        }
    ]
    # The fake filters by SearchTerm substring, so the search returns it; the token match must not.
    result = xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    db_session.commit()
    assert result.pushed == 1


def test_voided_or_deleted_invoices_do_not_block_a_repush(db_session: Session) -> None:
    _seed_production(db_session)
    fake = FakeXero(
        invoices=[
            {
                "InvoiceID": "remote-void",
                "InvoiceNumber": "INV-0042",
                "Reference": "(£97.55) eBay-7901262943",
                "Status": "VOIDED",
                "Type": "ACCREC",
            },
            {
                "InvoiceID": "remote-del",
                "InvoiceNumber": "INV-0043",
                "Reference": "LMB-eBay-7901262943-1",
                "Status": "DELETED",
                "Type": "ACCREC",
            },
        ]
    )
    settings, client = _ready_to_push(db_session, fake)

    result = xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    db_session.commit()
    assert result.pushed == 1
    assert len(fake.created_invoices) == 1


# --------------------------------------------------------------------------- #
# ACCPAY bills (a negative payout)
# --------------------------------------------------------------------------- #
def test_accpay_bill_push_sets_the_identifier_as_invoice_number(db_session: Session) -> None:
    """A negative payout posts an ``ACCPAY`` bill with the identifier in ``InvoiceNumber``."""
    _seed_negative(db_session)
    fake = FakeXero()
    settings, client = _ready_to_push(db_session, fake)

    result = xero_service.push(db_session, NEGATIVE_PAYOUT_ID, settings, client)
    db_session.commit()

    assert result.pushed == 1
    assert result.xero_calls == 4
    doc = result.documents[0]
    assert (doc.doc_type, doc.part) == ("ACCPAY", "single")
    assert doc.xero_document_id == FIRST_BILL_ID
    # Xero echoed the number we sent it: on a bill the Reference field *is* InvoiceNumber.
    assert doc.xero_number == "(-£10.00) eBay-7901262999"
    assert doc.attachment_name == f"ebay-payout-{NEGATIVE_PAYOUT_ID}.csv"

    posted = fake.created_invoices[0]
    assert posted["Type"] == "ACCPAY"
    assert posted["Reference"] == "(-£10.00) eBay-7901262999"
    assert posted["InvoiceNumber"] == "(-£10.00) eBay-7901262999"
    assert posted["Date"] == posted["DueDate"] == "2026-12-05"
    assert posted["LineItems"] == [
        {
            "Description": "eBay Refunds",
            "Quantity": 1,
            "UnitAmount": -10.0,
            "AccountCode": "LMB41",
            "TaxType": "OUTPUT2",
        }
    ]

    assert fake.paths() == [
        "/api.xro/2.0/Invoices",
        "/api.xro/2.0/Contacts",
        "/api.xro/2.0/Invoices",
        f"/api.xro/2.0/Invoices/{FIRST_BILL_ID}/Attachments/ebay-payout-{NEGATIVE_PAYOUT_ID}.csv",
    ]
    search = fake.find("GET", "/api.xro/2.0/Invoices")[0]
    assert search.query == {"SearchTerm": [NEGATIVE_PAYOUT_ID]}
    assert search.query_one("Type") is None
    attachment = fake.attachments[0]
    assert attachment["invoice_id"] == FIRST_BILL_ID
    assert attachment["content"].strip() != b""


def test_remote_duplicate_matches_bills_on_invoice_number_and_ignores_voided_bills(
    db_session: Session,
) -> None:
    """ACCPAY bills carry the identifier in ``InvoiceNumber``; a VOIDED bill never blocks."""
    _seed_negative(db_session)
    fake = FakeXero(
        invoices=[
            {
                "InvoiceID": "remote-bill-1",
                # A real ACCPAY bill has no Reference; the identifier lives in InvoiceNumber.
                "InvoiceNumber": "(-£10.00) eBay-7901262999",
                "Reference": "",
                "Status": "AUTHORISED",
                "Type": "ACCPAY",
            }
        ]
    )
    settings, client = _ready_to_push(db_session, fake)

    with pytest.raises(ConflictError) as clash:
        xero_service.push(db_session, NEGATIVE_PAYOUT_ID, settings, client)
    assert clash.value.code == "XERO_REMOTE_DUPLICATE"
    assert clash.value.status_code == 409
    duplicate = clash.value.details["documents"][0]
    assert duplicate["type"] == "ACCPAY"
    assert duplicate["invoice_number"] == "(-£10.00) eBay-7901262999"
    assert fake.created_invoices == []
    assert fake.paths() == ["/api.xro/2.0/Invoices"]

    # LinkMyBooks' bill numbering is caught on InvoiceNumber too.
    fake.invoices = [
        {
            "InvoiceID": "remote-bill-2",
            "InvoiceNumber": "LMB-eBay-7901262999-1",
            "Reference": None,
            "Status": "AUTHORISED",
            "Type": "ACCPAY",
        }
    ]
    with pytest.raises(ConflictError) as lmb:
        xero_service.push(db_session, NEGATIVE_PAYOUT_ID, settings, client)
    assert lmb.value.code == "XERO_REMOTE_DUPLICATE"
    assert fake.created_invoices == []

    # A VOIDED (or DELETED) bill must not block the re-push.
    fake.invoices = [
        {
            "InvoiceID": "remote-bill-3",
            "InvoiceNumber": "(-£10.00) eBay-7901262999",
            "Status": "VOIDED",
            "Type": "ACCPAY",
        },
        {
            "InvoiceID": "remote-bill-4",
            "InvoiceNumber": "LMB-eBay-7901262999-1",
            "Status": "DELETED",
            "Type": "ACCPAY",
        },
    ]
    result = xero_service.push(db_session, NEGATIVE_PAYOUT_ID, settings, client)
    db_session.commit()
    assert result.pushed == 1
    assert [invoice["Type"] for invoice in fake.created_invoices] == ["ACCPAY"]
    assert fake.created_invoices[0]["InvoiceNumber"] == "(-£10.00) eBay-7901262999"


# --------------------------------------------------------------------------- #
# Attachment retry (invoice exists, CSV failed)
# --------------------------------------------------------------------------- #
def test_attachment_failure_records_failed_and_attach_csv_retries_the_upload(
    db_session: Session,
) -> None:
    _seed_production(db_session)
    fake = FakeXero()
    attachment_path = f"/api.xro/2.0/Invoices/{FIRST_INVOICE_ID}/Attachments/"
    fake.failures[("POST", attachment_path)] = (
        500,
        {"Title": "Internal error", "Message": "Attachment store unavailable"},
    )
    settings, client = _ready_to_push(db_session, fake)

    with pytest.raises(XeroApiError) as failed:
        xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    assert "Attachment store unavailable" in failed.value.message

    # The invoice was created once; the row is FAILED with the invoice id kept for the retry.
    assert len(fake.created_invoices) == 1
    row = _rows(db_session, PRODUCTION_PAYOUT_ID)[("ACCREC", "single")]
    assert row.status == "FAILED"
    assert row.xero_document_id == FIRST_INVOICE_ID
    assert row.xero_number == "INV-0001"
    assert row.attachment_uploaded_at is None
    assert "CSV attachment failed" in (row.error or "")
    assert "Attachment store unavailable" in (row.error or "")

    # Clearing the fault and pushing again retries only the attachment (no second invoice).
    fake.failures.clear()
    result = xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    db_session.commit()
    assert result.pushed == 1
    assert len(fake.created_invoices) == 1
    assert result.xero_calls == 1
    row = _rows(db_session, PRODUCTION_PAYOUT_ID)[("ACCREC", "single")]
    assert row.status == "PUSHED"
    assert row.attachment_uploaded_at is not None
    assert row.error is None
    assert row.attempt_count == 2

    # attach-csv alone is a 0-call no-op once the attachment is there.
    noop = xero_service.attach_csv(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    assert noop.pushed == 0 and noop.xero_calls == 0


# --------------------------------------------------------------------------- #
# Split-month pair + partial retry
# --------------------------------------------------------------------------- #
def test_split_month_push_sends_two_invoices_and_retries_only_the_second(
    db_session: Session,
) -> None:
    _seed_return(db_session, mode="two")
    fake = FakeXero()
    second_attachment = f"/api.xro/2.0/Invoices/{SECOND_INVOICE_ID}/Attachments/"
    fake.failures[("POST", second_attachment)] = (
        500,
        {"Title": "Internal error", "Message": "Attachment store unavailable"},
    )
    settings, client = _ready_to_push(db_session, fake)

    with pytest.raises(XeroApiError):
        xero_service.push(db_session, RETURN_PAYOUT_ID, settings, client)

    rows = _rows(db_session, RETURN_PAYOUT_ID)
    assert rows[("ACCREC", "rollover_prev")].status == "PUSHED"
    assert rows[("ACCREC", "rollover_prev")].xero_document_id == FIRST_INVOICE_ID
    assert rows[("ACCREC", "payout")].status == "FAILED"
    assert rows[("ACCREC", "payout")].xero_document_id == SECOND_INVOICE_ID
    assert rows[("ACCREC", "payout")].attachment_uploaded_at is None
    assert len(fake.created_invoices) == 2

    # The whole pair was posted in order: Month 1 (last day, £0.00) then the payout date.
    first, second = fake.created_invoices
    assert first["Date"] == first["DueDate"] == "2026-11-30"
    assert first["Reference"] == "(£0.00) eBay-7876379503-M1"
    assert second["Date"] == second["DueDate"] == "2026-12-02"
    assert second["Reference"] == "(£60.29) eBay-7876379503"
    assert round(sum(line["UnitAmount"] for line in first["LineItems"]) * 100) == 0
    assert round(sum(line["UnitAmount"] for line in second["LineItems"]) * 100) == 6029
    def _lmb46_cents(invoice: dict) -> int:
        return round(
            sum(
                line["UnitAmount"]
                for line in invoice["LineItems"]
                if line["AccountCode"] == "LMB46"
            )
            * 100
        )

    assert _lmb46_cents(first) == 7000 and _lmb46_cents(second) == -7000
    rollover_lines = [
        line for line in first["LineItems"] if line["AccountCode"] == "LMB46"
    ]
    assert all(line["TaxType"] == "NONE" for line in rollover_lines)

    # Retry: only the missing attachment is sent (no third invoice, no LMB46 drift).
    fake.failures.clear()
    requests_before = len(fake.requests)
    result = xero_service.push(db_session, RETURN_PAYOUT_ID, settings, client)
    db_session.commit()
    assert result.pushed == 1
    assert len(fake.created_invoices) == 2
    new_requests = fake.requests[requests_before:]
    assert [r.method for r in new_requests] == ["POST"]
    assert new_requests[0].path.endswith(f"/Attachments/ebay-payout-{RETURN_PAYOUT_ID}.csv")
    rows = _rows(db_session, RETURN_PAYOUT_ID)
    assert {row.status for row in rows.values()} == {"PUSHED"}
    assert all(row.attachment_uploaded_at is not None for row in rows.values())


def test_the_as_is_return_fixture_is_blocked_for_manual_review(db_session: Session) -> None:
    _seed_return(db_session, mode="all")
    fake = FakeXero()
    settings, client = _ready_to_push(db_session, fake)

    preview = xero_service.preview(db_session, RETURN_PAYOUT_ID, settings)
    assert preview.blocked == ("XERO_SPLIT_SPAN_UNSUPPORTED",)
    assert preview.documents == ()

    with pytest.raises(ConflictError) as blocked:
        xero_service.push(db_session, RETURN_PAYOUT_ID, settings, client)
    assert blocked.value.code == "XERO_SPLIT_SPAN_UNSUPPORTED"
    assert fake.requests == []


def test_unreconciled_payout_is_refused_before_any_call(db_session: Session) -> None:
    _seed_production(db_session, amount="90.00")
    fake = FakeXero()
    settings, client = _ready_to_push(db_session, fake)

    preview = xero_service.preview(db_session, PRODUCTION_PAYOUT_ID, settings)
    assert preview.reconciled is False
    assert "XERO_PAYOUT_NOT_RECONCILED" in preview.blocked

    with pytest.raises(ConflictError) as blocked:
        xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)
    assert blocked.value.code == "XERO_PAYOUT_NOT_RECONCILED"
    assert fake.requests == []
    with pytest.raises(ConflictError):
        xero_service.stage(db_session, PRODUCTION_PAYOUT_ID, settings)


# --------------------------------------------------------------------------- #
# The opt-in COGS manual journal
# --------------------------------------------------------------------------- #
def _dispatch_unit(
    db: Session, *, order_id: str, sku: str, sequence: int, cost_cents: int
) -> None:
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=ProductStatus.PUBLISHED,
        title=f"Item {sku}",
        description="A described item for the Xero COGS tests.",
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
            sku_code=sku,
            ebay_order_id=order_id,
            marketplace_id="EBAY_GB",
            quantity=1,
        )
    )
    db.flush()


def _seed_cogs(db: Session) -> None:
    _dispatch_unit(db, order_id="13-15578-21823", sku="SKU-0001", sequence=1, cost_cents=700)
    _dispatch_unit(db, order_id="19-15565-10956", sku="SKU-0002", sequence=2, cost_cents=400)
    db.commit()


def test_cogs_preview_is_blocked_until_the_two_accounts_are_set(db_session: Session) -> None:
    _seed_production(db_session)
    _seed_cogs(db_session)
    settings = _settings()

    blocked = xero_service.preview(db_session, PRODUCTION_PAYOUT_ID, settings, kind="cogs")
    assert blocked.blocked == ("XERO_COGS_ACCOUNTS_MISSING",)
    assert blocked.documents == ()
    with pytest.raises(ConflictError) as refused:
        xero_service.stage(db_session, PRODUCTION_PAYOUT_ID, settings, kind="cogs")
    assert refused.value.code == "XERO_COGS_ACCOUNTS_MISSING"

    set_mapping(
        db_session, verified=True, cogs_expense_account="310", inventory_asset_account="630"
    )
    db_session.commit()
    preview = xero_service.preview(db_session, PRODUCTION_PAYOUT_ID, settings, kind="cogs")
    assert preview.blocked == ()
    assert len(preview.documents) == 1
    doc = preview.documents[0]
    assert (doc.doc_type, doc.part) == ("MANUAL_JOURNAL", "single")
    assert doc.reference == "COGS eBay-7901262943"
    assert doc.total_cents == 1100
    assert doc.lines == (
        {
            "description": "Cost of goods sold - eBay payout 7901262943",
            "account_code": "310",
            "tax_type": "NONE",
            "amount_cents": 1100,
        },
        {
            "description": "Inventory relief - eBay payout 7901262943",
            "account_code": "630",
            "tax_type": "NONE",
            "amount_cents": -1100,
        },
    )


def test_cogs_push_posts_a_posted_manual_journal_and_never_reads_journals(
    db_session: Session,
) -> None:
    _seed_production(db_session)
    _seed_cogs(db_session)
    fake = FakeXero()
    _verified(db_session)
    set_mapping(
        db_session, verified=True, cogs_expense_account="310", inventory_asset_account="630"
    )
    db_session.commit()
    seed_connection(access_token="access-token-1")
    settings = _settings()
    client = make_xero_client(fake, settings)

    result = xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client, kind="cogs")
    db_session.commit()

    assert result.pushed == 1
    # Only the POST /ManualJournals — no contact lookup, no invoice, no attachment, no search.
    assert result.xero_calls == 1
    assert fake.paths() == ["/api.xro/2.0/ManualJournals"]
    assert fake.attachments == []
    assert fake.created_journals[0] == {
        "Narration": "COGS for eBay payout 7901262943",
        "Date": "2026-12-11",
        "Status": "POSTED",
        "LineAmountTypes": "NoTax",
        "JournalLines": [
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
        ],
        "ManualJournalID": "cccccccc-1111-2222-3333-444444444401",
        "Number": "MJ-0001",
    }
    post = fake.find("POST", "/api.xro/2.0/ManualJournals")[0]
    assert str(uuid.UUID(post.header("idempotency-key") or "")) == post.header("idempotency-key")
    assert not any(r.path.endswith("/Journals") for r in fake.requests)

    row = _rows(db_session, PRODUCTION_PAYOUT_ID)[("MANUAL_JOURNAL", "single")]
    assert row.status == "PUSHED"
    assert row.xero_document_id == "cccccccc-1111-2222-3333-444444444401"
    assert row.xero_number == "MJ-0001"
    assert row.attachment_uploaded_at is None


# --------------------------------------------------------------------------- #
# Status, the manual COA check, OAuth callback and unlinking
# --------------------------------------------------------------------------- #
def test_status_reports_the_dormant_defaults_and_the_seeded_mapping(
    db_session: Session,
) -> None:
    view = xero_service.status(db_session, _settings())
    assert view.configured is True
    assert view.push_enabled is True
    assert view.push_ready is True
    assert view.connected is False
    assert view.mapping_verified is False
    assert view.mapping["accounts"]["sales"]["code"] == "LMB40"
    assert view.mapping["accounts"]["fees"]["tax_type"] == "INPUT2"
    assert view.scopes[:1] == ("offline_access",)
    assert "accounting.journals.read" not in view.scopes

    disconnected = xero_service.status(
        db_session, _settings(xero_push_enabled=False, xero_client_id="")
    )
    assert disconnected.configured is False
    assert disconnected.push_enabled is False
    assert disconnected.push_ready is False


def test_accounts_check_loads_the_coa_and_flags_missing_or_inactive_codes(
    db_session: Session,
) -> None:
    fake = FakeXero()
    seed_connection(access_token="access-token-1")
    settings = _settings()
    client = make_xero_client(fake, settings)

    check = xero_service.accounts_check(db_session, settings, client)
    assert check.xero_calls == 2
    assert [r.path for r in fake.requests] == [
        "/api.xro/2.0/Accounts",
        "/api.xro/2.0/TaxRates",
    ]
    assert check.missing == ()
    assert len(check.slots) == 10
    assert all(slot.found for slot in check.slots)
    sales = next(slot for slot in check.slots if slot.slot == "sales")
    assert (sales.code, sales.account_name, sales.account_type) == (
        "LMB40",
        "eBay Sales",
        "REVENUE",
    )
    assert any(rate["tax_type"] == "ZERORATEDOUTPUT" for rate in check.tax_rates)
    assert any(account["code"] == "200" for account in check.accounts)

    fake.accounts = [
        account
        for account in fake.accounts
        if account["Code"] not in ("LMB46", "LMB45")
    ] + [
        {
            "Code": "LMB45",
            "Name": "eBay Dispute Reserved Balances",
            "Type": "CURRLIAB",
            "Status": "ARCHIVED",
            "TaxType": "NONE",
        }
    ]
    degraded = xero_service.accounts_check(db_session, settings, client)
    assert degraded.missing == ("LMB45", "LMB46")
    rollover = next(slot for slot in degraded.slots if slot.slot == "rollover")
    assert rollover.found is False
    clearing = next(slot for slot in degraded.slots if slot.slot == "clearing")
    assert clearing.found is False and clearing.account_status == "ARCHIVED"

    with pytest.raises(XeroNotConnectedError):
        xero_auth.XeroAuthManager.unlink(db_session)
        db_session.commit()
        xero_service.accounts_check(db_session, settings, client)
    with pytest.raises(XeroNotConfiguredError):
        xero_service.accounts_check(
            db_session, _settings(xero_client_id=""), client
        )


def test_handle_callback_consumes_state_and_stores_the_linked_tenant(
    db_session: Session,
) -> None:
    settings = _settings()
    fake = FakeXero()
    client = make_xero_client(fake, settings)
    state = xero_auth.issue_state()

    connection = xero_service.handle_callback(
        db_session, settings, client, code="code-1", state=state
    )
    db_session.commit()

    assert connection.tenant_id == TENANT_ID
    assert connection.tenant_name == TENANT_NAME
    assert connection.access_token == "access-1"
    assert connection.refresh_token == "refresh-1"
    assert "accounting.invoices" in (connection.scopes or "")
    assert fake.token_requests[0]["grant_type"] == "authorization_code"
    assert fake.token_requests[0]["code"] == "code-1"
    assert any(r.path == "/connections" for r in fake.requests)

    # The state is single-use and must match.
    with pytest.raises(ValidationAppError) as reused:
        xero_service.handle_callback(db_session, settings, client, code="code-1", state=state)
    assert reused.value.code == "XERO_STATE_INVALID"
    with pytest.raises(ValidationAppError) as forged:
        xero_service.handle_callback(db_session, settings, client, code="code-1", state="nope")
    assert forged.value.code == "XERO_STATE_INVALID"


def test_unlink_forgets_the_connection_and_payout_state_lists_documents(
    db_session: Session,
) -> None:
    _seed_production(db_session)
    settings = _settings()
    xero_service.stage(db_session, PRODUCTION_PAYOUT_ID, settings)
    db_session.commit()
    seed_connection(access_token="access-token-1")
    db_session.expire_all()

    state = xero_service.payout_xero_state(db_session, PRODUCTION_PAYOUT_ID, settings)
    assert state.configured is True
    assert state.push_ready is True
    assert state.connected is True
    assert state.tenant_name == TENANT_NAME
    assert state.mapping_verified is False
    assert state.cogs_configured is False
    assert [doc.status for doc in state.documents] == ["STAGED"]
    assert state.documents[0].lines[0]["account_code"] == "LMB40"

    # An unknown payout is still a 404 with 0 Xero calls.
    with pytest.raises(Exception) as missing:
        xero_service.preview(db_session, "NO-SUCH-PAYOUT", settings)
    assert getattr(missing.value, "status_code", None) == 404

    assert xero_service.unlink(db_session) == 1
    db_session.commit()
    assert xero_service.status(db_session, settings).connected is False


# --------------------------------------------------------------------------- #
# SQLite write lock: an expired token refreshes ``xero_connections`` mid-push
# --------------------------------------------------------------------------- #
def _expire_token_after(fake: FakeXero, *, marker: str, refresh_token: str) -> None:
    """Age the connection's token out right after the first request whose path has ``marker``.

    The next ``client.*`` call then has to refresh the token — an UPDATE of ``xero_connections``
    from the auth manager's own ``session_scope()`` — while the caller's session carries the
    push's writes. On SQLite that write fails with "database is locked" unless the caller has
    committed first.
    """
    original = fake.handler
    expired = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal expired
        response = original(request)
        if not expired and marker in request.url.path:
            expired = True
            seed_connection(
                access_token="stale-access",
                refresh_token=refresh_token,
                expires_in_seconds=-10,
            )
        return response

    fake.handler = handler


def _refresh_requests(fake: FakeXero) -> list[str]:
    return [
        r["refresh_token"] for r in fake.token_requests if r["grant_type"] == "refresh_token"
    ]


def test_push_refreshes_an_expired_token_while_the_session_holds_uncommitted_writes(
    db_session: Session,
) -> None:
    # The route's shape: payout, verified mapping and staged rows are written on ``db_session``
    # with no commit, and the stored access token is already expired. The staged-row flush must
    # be committed before ``search_invoices`` triggers the refresh on its own session.
    # ``seed_connection`` writes through its own session, so it goes first (before the flush).
    seed_connection(
        access_token="expired-access",
        refresh_token="refresh-token-1",
        expires_in_seconds=-10,
    )
    _seed_production(db_session)
    _verified(db_session)
    settings = _settings()
    fake = FakeXero()
    client = make_xero_client(fake, settings)

    result = xero_service.push(db_session, PRODUCTION_PAYOUT_ID, settings, client)

    assert result.pushed == 1
    assert result.xero_calls == 4
    assert _refresh_requests(fake) == ["refresh-token-1"]
    search = fake.find("GET", "/api.xro/2.0/Invoices")[0]
    assert search.header("authorization") == "Bearer access-1"
    posted = fake.find("POST", "/api.xro/2.0/Invoices")[0]
    assert posted.header("authorization") == "Bearer access-1"
    assert fake.attachments[0]["invoice_id"] == FIRST_INVOICE_ID

    # The rotated token was persisted by the refresh: the next call reuses access-1, no refresh.
    token_requests_before = len(fake.token_requests)
    assert client.get_accounts()
    assert len(fake.token_requests) == token_requests_before
    accounts = fake.find("GET", "/api.xro/2.0/Accounts")[0]
    assert accounts.header("authorization") == "Bearer access-1"

    row = _rows(db_session, PRODUCTION_PAYOUT_ID)[("ACCREC", "single")]
    assert row.status == "PUSHED"
    assert row.xero_document_id == FIRST_INVOICE_ID
    assert row.attachment_uploaded_at is not None


def test_split_month_push_refreshes_a_token_that_expires_between_documents(
    db_session: Session,
) -> None:
    # The token ages out after the first CSV attachment, so the second refresh lands on the
    # second document's ``create_invoice`` — right after iteration 1's rows were written.
    seed_connection(
        access_token="expired-access",
        refresh_token="refresh-token-1",
        expires_in_seconds=-10,
    )
    _seed_return(db_session, mode="two")
    _verified(db_session)
    settings = _settings()
    fake = FakeXero()
    _expire_token_after(fake, marker="/Attachments/", refresh_token="refresh-2")
    client = make_xero_client(fake, settings)

    result = xero_service.push(db_session, RETURN_PAYOUT_ID, settings, client)
    db_session.commit()

    assert result.pushed == 2
    # 1 remote duplicate check + 1 contact lookup + 2 POST /Invoices + 2 CSV attachments.
    assert result.xero_calls == 6
    assert _refresh_requests(fake) == ["refresh-token-1", "refresh-2"]
    posts = fake.find("POST", "/api.xro/2.0/Invoices")
    assert [r.header("authorization") for r in posts] == ["Bearer access-1", "Bearer access-2"]
    assert [a["invoice_id"] for a in fake.attachments] == [FIRST_INVOICE_ID, SECOND_INVOICE_ID]
    rows = _rows(db_session, RETURN_PAYOUT_ID)
    assert {row.status for row in rows.values()} == {"PUSHED"}
    assert all(row.attachment_uploaded_at is not None for row in rows.values())


def test_attach_csv_refreshes_an_expired_token_between_two_attachments(
    db_session: Session,
) -> None:
    _seed_return(db_session, mode="two")
    _verified(db_session)
    settings = _settings()
    xero_service.stage(db_session, RETURN_PAYOUT_ID, settings)
    rows = _rows(db_session, RETURN_PAYOUT_ID)
    rows[("ACCREC", "rollover_prev")].xero_document_id = FIRST_INVOICE_ID
    rows[("ACCREC", "payout")].xero_document_id = SECOND_INVOICE_ID
    db_session.commit()
    seed_connection(
        access_token="expired-access",
        refresh_token="refresh-token-1",
        expires_in_seconds=-10,
    )
    fake = FakeXero()
    _expire_token_after(fake, marker="/Attachments/", refresh_token="refresh-2")
    client = make_xero_client(fake, settings)

    result = xero_service.attach_csv(db_session, RETURN_PAYOUT_ID, settings, client)

    assert result.pushed == 2
    assert result.xero_calls == 2
    assert _refresh_requests(fake) == ["refresh-token-1", "refresh-2"]
    assert [a["invoice_id"] for a in fake.attachments] == [FIRST_INVOICE_ID, SECOND_INVOICE_ID]
    rows = _rows(db_session, RETURN_PAYOUT_ID)
    assert {row.status for row in rows.values()} == {"PUSHED"}
    assert all(row.attachment_uploaded_at is not None for row in rows.values())


def test_push_never_calls_xero_while_the_session_holds_an_open_transaction(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_connection(
        access_token="expired-access",
        refresh_token="refresh-token-1",
        expires_in_seconds=-10,
    )
    _seed_return(db_session, mode="two")
    _verified(db_session)
    settings = _settings()
    fake = FakeXero()
    _expire_token_after(fake, marker="/Attachments/", refresh_token="refresh-2")
    client = make_xero_client(fake, settings)
    original = xero_client_module.XeroClient._request
    open_calls: list[str] = []

    def spy(self, method, path, **kwargs):
        if db_session.in_transaction():
            open_calls.append(f"{method} {path}")
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(xero_client_module.XeroClient, "_request", spy)

    result = xero_service.push(db_session, RETURN_PAYOUT_ID, settings, client)
    db_session.commit()

    assert result.pushed == 2
    assert len(fake.api_requests()) == 6
    assert open_calls == []

