"""Pure-builder tests for :mod:`app.services.xero.payload` — no database, no HTTP.

The two production fixtures pin the arithmetic to the penny:

* payout ``7901262943`` (£97.55): ``124.98 − 0.52 − 0.96 − 5.52 − 5.38 − 15.05 == 97.55`` —
  one ``ACCREC`` invoice, ``LMB40``/``LMB44``, ``OUTPUT2``/``INPUT2``, ``Inclusive``,
  ``AUTHORISED``, ``DueDate == Date``, reference ``(£97.55) eBay-7901262943`` and **no**
  ``InvoiceNumber`` so Xero auto-numbers it;
* the return fixture ``7876379503`` (£60.29): gross ``124.98``, refund ``−70.00``, itemized
  fees netting ``−9.95`` plus the ``+0.72`` ad-fee credit, clearing ``+14.54`` — and, because
  the dispute hold is dated 30 November, a LinkMyBooks-style split-month pair
  (``rollover_prev`` dated 30 Nov totalling ``£0.00`` + the ``payout`` invoice dated 2 Dec
  totalling ``£60.29``, ``LMB46`` netting to zero across the pair).
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from app.db.base import utcnow
from app.services import finances_service
from app.services.xero import payload as xero_payload
from app.services.xero.payload import (
    BLOCK_COGS_ACCOUNTS_MISSING,
    BLOCK_COGS_INCOMPLETE,
    BLOCK_LINES_DO_NOT_MATCH,
    BLOCK_PAYOUT_DATE_MISSING,
    BLOCK_PAYOUT_NOT_RECONCILED,
    BLOCK_SPLIT_SPAN_UNSUPPORTED,
    build_cogs_plan,
    build_payout_plan,
    default_xero_mapping,
    normalise_xero_mapping,
    payout_reference,
    sanitise_filename,
)

from ebay_factory import (
    COLLISION_PAYOUT_A_ID,
    COLLISION_PAYOUT_B_ID,
    PRODUCTION_PAYOUT_ID,
    RETURN_PAYOUT_ID,
    debit_transaction,
    uk_collision_payout_transactions,
    uk_production_payout_transactions,
    uk_return_payout_transactions,
)


def _tx_rows(payloads: list[dict]) -> list[SimpleNamespace]:
    """Parse raw eBay transaction payloads the way the sync does, into row-like objects."""
    now = utcnow()
    rows: list[SimpleNamespace] = []
    for payload in payloads:
        values = finances_service._transaction_values(payload, "EBAY_GB", now, "GBP")
        assert values is not None
        fee_rows = finances_service._fee_values(
            payload, values["order_line_item_id"], values["currency"]
        )
        rows.append(SimpleNamespace(**values, fees=[SimpleNamespace(**fee) for fee in fee_rows]))
    return rows


def _lines(document) -> list[tuple[str, str, str, int]]:
    return [
        (
            line["Description"],
            line["AccountCode"],
            line["TaxType"],
            round(line["UnitAmount"] * 100),
        )
        for line in document.payload["LineItems"]
    ]


def _production_plan(**overrides):
    values = {
        "payout_id": PRODUCTION_PAYOUT_ID,
        "payout_date": datetime(2026, 12, 11, 8, 0),
        "amount_cents": 9755,
        "transactions": _tx_rows(uk_production_payout_transactions()),
    }
    values.update(overrides)
    return build_payout_plan(**values)


def _return_transactions() -> list[dict]:
    return uk_return_payout_transactions()


def _december_only_return_transactions() -> list[dict]:
    """The return fixture with every movement dated in December (one calendar month)."""
    rows = _return_transactions()
    for row in rows:
        row["transactionDate"] = "2026-12-02T10:00:00.000Z"
    return rows


def _two_month_return_transactions() -> list[dict]:
    """The return fixture trimmed to two calendar months: the 30 Nov dispute + 2 Dec rest."""
    rows = _return_transactions()
    for row in rows:
        if row["transactionType"] != "DISPUTE":
            row["transactionDate"] = "2026-12-02T14:00:00.000Z"
    return rows


# --------------------------------------------------------------------------- #
# The production payout 7901262943 (£97.55)
# --------------------------------------------------------------------------- #
def test_production_payout_builds_one_authorised_invoice_matching_the_deposit() -> None:
    plan = _production_plan()

    assert plan.blocked == ()
    assert plan.pushable
    assert len(plan.documents) == 1
    doc = plan.documents[0]
    assert (doc.doc_type, doc.part, doc.status) == ("ACCREC", "single", "AUTHORISED")
    assert doc.date.isoformat() == "2026-12-11"
    assert doc.reference == "(£97.55) eBay-7901262943"
    assert doc.total_cents == 9755
    assert doc.currency == "GBP"

    body = doc.payload
    assert body["Type"] == "ACCREC"
    assert body["Contact"] == {"Name": "eBay"}
    assert body["Date"] == body["DueDate"] == "2026-12-11"
    assert body["Reference"] == "(£97.55) eBay-7901262943"
    assert body["LineAmountTypes"] == "Inclusive"
    assert body["Status"] == "AUTHORISED"
    assert body["CurrencyCode"] == "GBP"
    assert "InvoiceNumber" not in body

    assert _lines(doc) == [
        ("eBay Sales", "LMB40", "OUTPUT2", 12498),
        ("eBay Fees - Final Value Fee", "LMB44", "INPUT2", -1505),
        ("eBay Fees - Final Value Fee Fixed Per Order", "LMB44", "INPUT2", -96),
        ("eBay Fees - Regulatory Operating Fee", "LMB44", "INPUT2", -52),
        ("eBay Fees - Advertisement Fee", "LMB44", "INPUT2", -552),
        ("eBay Fees - Shipping labels", "LMB44", "INPUT2", -538),
    ]
    # 124.98 - 0.52 - 0.96 - 5.52 - 5.38 - 15.05 == 97.55
    assert 12498 - 52 - 96 - 552 - 538 - 1505 == 9755
    assert sum(line[3] for line in _lines(doc)) == 9755
    # Shipping labels are an LMB44 expense, never the LMB46 rollover account.
    assert all(line[1] != "LMB46" for line in _lines(doc))


def test_draft_push_status_is_honoured_with_a_due_date() -> None:
    plan = _production_plan(push_status="DRAFT")
    doc = plan.documents[0]
    assert doc.status == "DRAFT"
    assert doc.payload["Status"] == "DRAFT"
    assert doc.payload["DueDate"] == doc.payload["Date"] == "2026-12-11"


# --------------------------------------------------------------------------- #
# The return fixture 7876379503 (£60.29)
# --------------------------------------------------------------------------- #
def test_return_fixture_single_month_invoice_is_exact() -> None:
    plan = build_payout_plan(
        payout_id=RETURN_PAYOUT_ID,
        payout_date=datetime(2026, 12, 2, 8, 0),
        amount_cents=6029,
        transactions=_tx_rows(_december_only_return_transactions()),
    )

    assert plan.blocked == ()
    assert len(plan.documents) == 1
    doc = plan.documents[0]
    assert (doc.doc_type, doc.part) == ("ACCREC", "single")
    assert doc.reference == "(£60.29) eBay-7876379503"
    assert doc.total_cents == 6029
    assert _lines(doc) == [
        ("eBay Sales", "LMB40", "OUTPUT2", 12498),
        ("eBay Refunds", "LMB41", "OUTPUT2", -7000),
        ("eBay Fees - Final Value Fee", "LMB44", "INPUT2", -925),
        ("eBay Fees - Final Value Fee Fixed Per Order", "LMB44", "INPUT2", -48),
        ("eBay Fees - Regulatory Operating Fee", "LMB44", "INPUT2", -22),
        ("eBay Fees - Advertisement Fee", "LMB44", "INPUT2", 72),
        ("eBay clearing - disputes, holds & transfers", "LMB45", "NONE", 1454),
    ]
    by_description = {desc: cents for desc, _code, _tax, cents in _lines(doc)}
    # Itemized selling fees net to 9.95, the ad-fee credit is +0.72, clearing carries +14.54.
    selling_fees = (
        -by_description["eBay Fees - Final Value Fee"]
        - by_description["eBay Fees - Final Value Fee Fixed Per Order"]
        - by_description["eBay Fees - Regulatory Operating Fee"]
    )
    assert selling_fees == 995
    assert by_description["eBay Fees - Advertisement Fee"] == 72
    assert by_description["eBay clearing - disputes, holds & transfers"] == 1454
    assert 12498 - 7000 - 925 - 48 - 22 + 72 + 1454 == 6029


def test_split_month_uses_two_documents_with_lmb46_rollover() -> None:
    plan = build_payout_plan(
        payout_id=RETURN_PAYOUT_ID,
        payout_date=datetime(2026, 12, 2, 8, 0),
        amount_cents=6029,
        transactions=_tx_rows(_two_month_return_transactions()),
    )

    assert plan.blocked == ()
    assert [doc.part for doc in plan.documents] == ["rollover_prev", "payout"]
    prev, payout = plan.documents

    # rollover_prev: last day of Month 1, £0.00, the real 30 Nov dispute + LMB46 balance.
    assert prev.date.isoformat() == "2026-11-30"
    assert prev.reference == "(£0.00) eBay-7876379503-M1"
    assert prev.total_cents == 0
    assert prev.payload["Date"] == prev.payload["DueDate"] == "2026-11-30"
    assert _lines(prev) == [
        ("eBay clearing - disputes, holds & transfers", "LMB45", "NONE", -7000),
        ("eBay Split Month Rollover - 7876379503", "LMB46", "NONE", 7000),
    ]

    # payout: payout_date, exact bank deposit, the opposite LMB46 line.
    assert payout.date.isoformat() == "2026-12-02"
    assert payout.reference == "(£60.29) eBay-7876379503"
    assert payout.total_cents == 6029
    assert payout.payload["Date"] == payout.payload["DueDate"] == "2026-12-02"
    lines = _lines(payout)
    assert lines[0] == ("eBay Sales", "LMB40", "OUTPUT2", 12498)
    assert lines[1] == ("eBay Refunds", "LMB41", "OUTPUT2", -7000)
    assert ("eBay clearing - disputes, holds & transfers", "LMB45", "NONE", 8454) in lines
    rollover = [line for line in lines if line[1] == "LMB46"]
    assert rollover == [("eBay Split Month Rollover - 7876379503", "LMB46", "NONE", -7000)]
    assert sum(line[3] for line in lines) == 6029

    # LMB46 nets to zero across the pair and the pair's LMB45 nets to the payout's other charge.
    lmb46 = [line[3] for doc in plan.documents for line in _lines(doc) if line[1] == "LMB46"]
    assert sum(lmb46) == 0
    assert any("Split-month payout" in warning for warning in plan.warnings)


def test_london_timezone_decides_the_split_month() -> None:
    """23:30 UTC on 30 June is 00:30 BST on 1 July — the same month as a 1 July payout."""
    july = debit_transaction(
        "SHIPPING_LABEL", "TX-TZ-JUL", amount="2.00", date="2026-07-01T09:00:00.000Z"
    )
    late_june_utc = debit_transaction(
        "SHIPPING_LABEL", "TX-TZ-1", amount="1.00", date="2026-06-30T23:30:00.000Z"
    )
    plan = build_payout_plan(
        payout_id="TZ-1",
        payout_date=datetime(2026, 7, 1, 8, 0),
        amount_cents=-300,
        transactions=_tx_rows([late_june_utc, july]),
    )
    assert plan.blocked == ()
    assert [doc.part for doc in plan.documents] == ["single"]
    assert plan.documents[0].date.isoformat() == "2026-07-01"
    assert plan.documents[0].total_cents == -300

    early_june_utc = debit_transaction(
        "SHIPPING_LABEL", "TX-TZ-2", amount="1.00", date="2026-06-30T22:30:00.000Z"
    )
    split = build_payout_plan(
        payout_id="TZ-1",
        payout_date=datetime(2026, 7, 1, 8, 0),
        amount_cents=-300,
        transactions=_tx_rows([early_june_utc, july]),
    )
    assert [doc.part for doc in split.documents] == ["rollover_prev", "payout"]
    assert split.documents[0].date.isoformat() == "2026-06-30"
    assert split.documents[0].total_cents == 0
    assert split.documents[1].total_cents == -300


# --------------------------------------------------------------------------- #
# ACCPAY, exports, blocked plans, mapping
# --------------------------------------------------------------------------- #
def test_negative_payout_is_an_accpay_bill_with_minus_reference() -> None:
    refund = debit_transaction(
        "REFUND", "TX-NEG", amount="10.00", payout_id="NEG-1", date="2026-12-05T10:00:00.000Z"
    )
    plan = build_payout_plan(
        payout_id="NEG-1",
        payout_date=datetime(2026, 12, 5, 8, 0),
        amount_cents=-1000,
        transactions=_tx_rows([refund]),
    )
    assert plan.blocked == ()
    doc = plan.documents[0]
    assert doc.doc_type == "ACCPAY"
    assert doc.reference == "(-£10.00) eBay-NEG-1"
    assert doc.payload["Type"] == "ACCPAY"
    assert doc.payload["Reference"] == "(-£10.00) eBay-NEG-1"
    # On an ACCPAY bill Xero's Reference field *is* InvoiceNumber, so the identifier goes there too.
    assert doc.payload["InvoiceNumber"] == "(-£10.00) eBay-NEG-1"
    assert doc.payload["DueDate"] == "2026-12-05"
    assert doc.total_cents == -1000
    assert _lines(doc) == [("eBay Refunds", "LMB41", "OUTPUT2", -1000)]


def test_export_orders_override_the_sales_and_refund_tax_type() -> None:
    mapping = default_xero_mapping()
    mapping["zero_rated_orders"] = ["13-15578-21823"]
    plan = _production_plan(mapping=mapping)
    lines = _lines(plan.documents[0])
    assert lines[0] == ("eBay Sales", "LMB40", "OUTPUT2", 6999)
    assert lines[1] == (
        "eBay Sales - Principal - Sales shipped outside UK",
        "LMB40",
        "ZERORATEDOUTPUT",
        5499,
    )

    refund_mapping = default_xero_mapping()
    refund_mapping["zero_rated_orders"] = ["16-15444-64513"]
    refund_plan = build_payout_plan(
        payout_id=RETURN_PAYOUT_ID,
        payout_date=datetime(2026, 12, 2, 8, 0),
        amount_cents=6029,
        transactions=_tx_rows(_december_only_return_transactions()),
        mapping=refund_mapping,
    )
    refund_lines = _lines(refund_plan.documents[0])
    assert ("eBay Refunds", "LMB41", "OUTPUT2", -7000) not in refund_lines
    export_refund = ("eBay Refunds - Sales shipped outside UK", "LMB41", "ZERORATEDOUTPUT", -7000)
    assert export_refund in refund_lines
    assert refund_plan.documents[0].total_cents == 6029


def test_three_month_span_is_flagged_and_blocks_the_push() -> None:
    """The as-is return fixture spans Sep/Oct/Nov/Dec — too wide, so the push is blocked."""
    plan = build_payout_plan(
        payout_id=RETURN_PAYOUT_ID,
        payout_date=datetime(2026, 12, 2, 8, 0),
        amount_cents=6029,
        transactions=_tx_rows(_return_transactions()),
    )
    assert plan.blocked == (BLOCK_SPLIT_SPAN_UNSUPPORTED,)
    assert not plan.pushable
    assert plan.documents == ()
    assert any("4 calendar months" in warning for warning in plan.warnings)
    assert any("September-2026" in warning for warning in plan.warnings)


def test_unreconciled_missing_date_and_mismatched_lines_block() -> None:
    unreconciled = _production_plan(reconciled=False, difference_cents=-100)
    assert BLOCK_PAYOUT_NOT_RECONCILED in unreconciled.blocked
    assert any("97.55" in warning for warning in unreconciled.warnings)

    undated = _production_plan(payout_date=None)
    assert undated.blocked == (BLOCK_PAYOUT_DATE_MISSING,)
    assert undated.documents == ()

    mismatched = _production_plan(amount_cents=9000)
    assert BLOCK_LINES_DO_NOT_MATCH in mismatched.blocked
    assert mismatched.documents[0].total_cents == 9755


def test_mapping_defaults_codes_and_overrides() -> None:
    defaults = default_xero_mapping()
    accounts = defaults["accounts"]
    assert {slot: accounts[slot]["code"] for slot in accounts} == {
        "sales": "LMB40",
        "refunds": "LMB41",
        "shipping": "LMB42",
        "shipping_refunds": "LMB43",
        "fees": "LMB44",
        "clearing": "LMB45",
        "rollover": "LMB46",
        "sales_tax": "LMB47",
        "loans": "LMB48",
        "purchases": "LMB49",
    }
    assert accounts["sales"]["tax_type"] == "OUTPUT2"
    assert accounts["fees"]["tax_type"] == "INPUT2"
    assert accounts["clearing"]["tax_type"] == "NONE"
    assert accounts["rollover"]["tax_type"] == "NONE"
    assert defaults["export_tax_type"] == "ZERORATEDOUTPUT"
    assert defaults["verified"] is False
    assert defaults["cogs_expense_account"] == ""
    assert defaults["inventory_asset_account"] == ""

    merged = normalise_xero_mapping(
        {"accounts": {"sales": {"code": "400", "tax_type": "bad tax!"}}, "verified": "yes"}
    )
    assert merged["accounts"]["sales"]["code"] == "400"
    assert merged["accounts"]["sales"]["tax_type"] == "OUTPUT2"  # invalid token -> default
    assert merged["accounts"]["fees"]["code"] == "LMB44"
    assert merged["verified"] is True

    custom = default_xero_mapping()
    custom["accounts"]["sales"] = {"code": "400", "name": "Sales", "tax_type": "OUTPUT2"}
    plan = _production_plan(mapping=custom)
    assert _lines(plan.documents[0])[0] == ("eBay Sales", "400", "OUTPUT2", 12498)


# --------------------------------------------------------------------------- #
# COGS journal, filenames, idempotency
# --------------------------------------------------------------------------- #
def test_cogs_plan_is_dormant_until_configured_and_complete() -> None:
    mapping = default_xero_mapping()
    blocked = build_cogs_plan(
        payout_id=PRODUCTION_PAYOUT_ID,
        payout_date=datetime(2026, 12, 11, 8, 0),
        matched_cogs_cents=1100,
        profit_cogs_complete=True,
        mapping=mapping,
    )
    assert BLOCK_COGS_ACCOUNTS_MISSING in blocked.blocked
    assert blocked.documents == ()

    # LMB48 (Loans) and LMB49 (Purchases) are never used as COGS accounts.
    mapping = default_xero_mapping()
    mapping["accounts"]["loans"]["code"] = "LMB48"
    mapping["accounts"]["purchases"]["code"] = "LMB49"
    still_blocked = build_cogs_plan(
        payout_id=PRODUCTION_PAYOUT_ID,
        payout_date=datetime(2026, 12, 11, 8, 0),
        matched_cogs_cents=1100,
        profit_cogs_complete=True,
        mapping=mapping,
    )
    assert still_blocked.blocked == (BLOCK_COGS_ACCOUNTS_MISSING,)

    mapping = default_xero_mapping()
    mapping["cogs_expense_account"] = "310"
    mapping["inventory_asset_account"] = "630"
    incomplete = build_cogs_plan(
        payout_id=PRODUCTION_PAYOUT_ID,
        payout_date=datetime(2026, 12, 11, 8, 0),
        matched_cogs_cents=1100,
        profit_cogs_complete=False,
        missing_cogs_orders=("13-15578-21823",),
        mapping=mapping,
    )
    assert incomplete.blocked == (BLOCK_COGS_INCOMPLETE,)

    plan = build_cogs_plan(
        payout_id=PRODUCTION_PAYOUT_ID,
        payout_date=datetime(2026, 12, 11, 8, 0),
        matched_cogs_cents=1100,
        profit_cogs_complete=True,
        mapping=mapping,
    )
    assert plan.blocked == ()
    doc = plan.documents[0]
    assert (doc.doc_type, doc.part) == ("MANUAL_JOURNAL", "single")
    assert doc.reference == "COGS eBay-7901262943"
    assert doc.total_cents == 1100
    assert doc.payload == {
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
    }

    draft = build_cogs_plan(
        payout_id=PRODUCTION_PAYOUT_ID,
        payout_date=datetime(2026, 12, 11, 8, 0),
        matched_cogs_cents=1100,
        profit_cogs_complete=True,
        mapping=mapping,
        push_status="DRAFT",
    )
    assert draft.documents[0].payload["Status"] == "DRAFT"


def test_sanitise_filename_strips_xero_unsafe_characters() -> None:
    assert sanitise_filename('a<b>c:d"e/f\\g|h?i*j+k.csv') == "abcdefghijk.csv"
    assert sanitise_filename("  ebay-payout-7901262943.csv  ") == "ebay-payout-7901262943.csv"
    assert sanitise_filename("///") == "attachment"
    assert xero_payload.attachment_filename("7901262943") == "ebay-payout-7901262943.csv"


def test_idempotency_key_is_a_deterministic_uuid() -> None:
    first = xero_payload.idempotency_key("7901262943", "ACCREC", "single", "abc123")
    again = xero_payload.idempotency_key("7901262943", "ACCREC", "single", "abc123")
    other_part = xero_payload.idempotency_key("7901262943", "ACCREC", "payout", "abc123")
    other_hash = xero_payload.idempotency_key("7901262943", "ACCREC", "single", "def456")
    assert first == again
    assert first != other_part
    assert first != other_hash
    assert len(first) == 36 and first.count("-") == 4


def test_reference_formats() -> None:
    assert payout_reference(9755, "GBP", "7901262943") == "(£97.55) eBay-7901262943"
    assert payout_reference(-1400, "GBP", "X") == "(-£14.00) eBay-X"
    assert payout_reference(0, "GBP", "X", suffix="-M1") == "(£0.00) eBay-X-M1"


# --------------------------------------------------------------------------- #
# Payouts 7818939487 / 7824082255 — one transactionId, SHIPPING_LABEL + TRANSFER
# --------------------------------------------------------------------------- #
def _collision_payloads(payout_id: str) -> list[dict]:
    return [
        payload
        for payload in uk_collision_payout_transactions()
        if payload.get("payoutId") == payout_id
    ]


def _collision_plan(payout_id: str, amount_cents: int, payout_date: datetime):
    return build_payout_plan(
        payout_id=payout_id,
        payout_date=payout_date,
        amount_cents=amount_cents,
        transactions=_tx_rows(_collision_payloads(payout_id)),
    )


def test_a_colliding_shipping_label_pair_stays_two_lines_and_balances() -> None:
    """``01-15395-60158``: the DEBIT is the label line, the TRANSFER credit the clearing line."""
    plan = _collision_plan(COLLISION_PAYOUT_A_ID, 667, datetime(2026, 12, 3, 8, 0))

    assert plan.blocked == ()
    assert plan.pushable
    assert len(plan.documents) == 1
    doc = plan.documents[0]
    assert doc.total_cents == 667
    lines = _lines(doc)
    assert lines == [
        ("eBay Sales", "LMB40", "OUTPUT2", 6004),
        ("eBay Fees - Final Value Fee", "LMB44", "INPUT2", -960),
        ("eBay Fees - Final Value Fee Fixed Per Order", "LMB44", "INPUT2", -90),
        ("eBay Fees - Advertisement Fee", "LMB44", "INPUT2", -240),
        ("eBay Fees - Shipping labels", "LMB44", "INPUT2", -1076),
        ("eBay clearing - disputes, holds & transfers", "LMB45", "NONE", -2971),
    ]
    assert sum(line[3] for line in lines) == 667

    # Dropping the TRANSFER credit (the old behaviour) leaves the lines 269p short and blocks.
    rows = [
        row
        for row in _tx_rows(_collision_payloads(COLLISION_PAYOUT_A_ID))
        if not (
            row.transaction_id == "01-15395-60158" and row.transaction_type == "TRANSFER"
        )
    ]
    dropped = build_payout_plan(
        payout_id=COLLISION_PAYOUT_A_ID,
        payout_date=datetime(2026, 12, 3, 8, 0),
        amount_cents=667,
        transactions=rows,
    )
    assert sum(line[3] for line in _lines(dropped.documents[0])) == 398
    assert BLOCK_LINES_DO_NOT_MATCH in dropped.blocked


def test_the_second_colliding_payout_stays_two_lines_and_balances() -> None:
    """``09-15391-63368``: same pair shape on payout ``7824082255`` (£129.87)."""
    plan = _collision_plan(COLLISION_PAYOUT_B_ID, 12987, datetime(2026, 12, 4, 8, 0))

    assert plan.blocked == ()
    assert plan.pushable
    assert len(plan.documents) == 1
    doc = plan.documents[0]
    assert doc.total_cents == 12987
    lines = _lines(doc)
    assert lines == [
        ("eBay Sales", "LMB40", "OUTPUT2", 14915),
        ("eBay Fees - Final Value Fee", "LMB44", "INPUT2", -640),
        ("eBay Fees - Final Value Fee Fixed Per Order", "LMB44", "INPUT2", -60),
        ("eBay Fees - Advertisement Fee", "LMB44", "INPUT2", -360),
        ("eBay Fees - Shipping labels", "LMB44", "INPUT2", -913),
        ("eBay clearing - disputes, holds & transfers", "LMB45", "NONE", 45),
    ]
    assert sum(line[3] for line in lines) == 12987
