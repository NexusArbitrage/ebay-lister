"""Service tests for :mod:`app.services.ebay.marketing` — Promoted Listings (P6).

Everything runs against the strict fake Sell Marketing routes in :mod:`ebay_factory`, so a
wrong verb, the single-item ``create_ads`` path, a ``campaignCriterion`` on a manual campaign or
a non-1-decimal ``bidPercentage`` fails the test loudly instead of being papered over.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from app.core.exceptions import ConflictError
from app.db.enums import AdStatus, ProductStatus
from app.services import pricing, settings_service
from app.services.ebay import marketing
from app.services.ebay.errors import MarketingScopeMissingError
from sqlalchemy.orm import Session

from ebay_factory import (
    AD_CAMPAIGN_COLLECTION,
    BULK_CREATE_ADS_SUFFIX,
    BULK_DELETE_ADS_SUFFIX,
    CAMPAIGN_ADS_SUFFIX,
    FakeEbay,
    campaign_row,
    make_client,
    make_settings,
)


def _link(db: Session, **overrides: Any) -> dict[str, Any]:
    """Store a linked campaign document (and flush) for the test."""
    document = {
        **marketing.default_promoted_listings(),
        "marketplace_id": "EBAY_US",
        "campaign_id": "CAMPAIGN-1",
        **overrides,
    }
    settings_service.set_value(
        db,
        marketing.PROMOTED_LISTINGS_KEY,
        document,
        description=marketing.PROMOTED_LISTINGS_DESCRIPTION,
    )
    db.flush()
    return document


def test_promoted_listings_document_is_normalised() -> None:
    seeded = marketing.normalise_promoted_listings(marketing.default_promoted_listings())
    assert seeded == marketing.default_promoted_listings()
    assert seeded["campaign_id"] == ""
    assert seeded["auto_advertise"] is True
    assert seeded["campaign_name"] == marketing.DEFAULT_CAMPAIGN_NAME

    stored = marketing.normalise_promoted_listings(
        {
            "campaign_id": "bad id!",
            "campaign_name": "",
            "campaign_status": "RUNNING",
            "verified_at": "2026-12-15T10:00:00Z",
            "marketplace_id": " ebay_gb ",
        }
    )
    assert stored["campaign_id"] == ""  # a malformed id is dropped, never sent in a URL
    assert stored["campaign_status"] is None and stored["verified_at"] is None
    assert stored["campaign_name"] == marketing.DEFAULT_CAMPAIGN_NAME
    assert stored["marketplace_id"] == "EBAY_GB"

    assert marketing.normalise_promoted_listings(None)["auto_advertise"] is True
    disabled = marketing.normalise_promoted_listings({"auto_advertise": False})
    assert disabled["auto_advertise"] is False


def test_campaign_id_is_only_usable_on_its_marketplace() -> None:
    document = {"campaign_id": "CAMPAIGN-1", "marketplace_id": "EBAY_GB"}
    assert marketing.campaign_id_for(document, "EBAY_GB") == "CAMPAIGN-1"
    assert marketing.campaign_id_for(document, "EBAY_US") == ""
    assert marketing.campaign_id_for({"campaign_id": "", "marketplace_id": ""}, "EBAY_US") == ""
    assert marketing.campaign_id_error("CAMPAIGN-1") is None
    assert marketing.campaign_id_error("CAMPAIGN 1") is not None
    assert marketing.campaign_id_error("") is not None


def test_promoted_listings_reads_the_seeded_row(db_session: Session) -> None:
    assert marketing.promoted_listings(db_session) == marketing.default_promoted_listings()
    assert marketing.auto_advertise_enabled(db_session) is True
    assert marketing.campaign_ready(db_session, "EBAY_US") is False


# --------------------------------------------------------------------------- #
# Campaigns
# --------------------------------------------------------------------------- #
def test_verify_campaign_is_one_call_and_stores_the_status(db_session: Session) -> None:
    fake = FakeEbay(campaigns=[campaign_row("CAMPAIGN-1", status="RUNNING")])
    client = make_client(fake, make_settings())
    _link(db_session)

    outcome = marketing.verify_campaign(db_session, client, settings=make_settings())

    assert outcome.ebay_calls == 1
    assert outcome.verified is True
    assert fake.marketing_count() == 1
    assert outcome.document["campaign_status"] == "RUNNING"
    assert outcome.document["verified_at"] is not None
    assert outcome.document["verified_at"].endswith("Z")
    assert marketing.promoted_listings(db_session)["campaign_status"] == "RUNNING"


def test_verify_campaign_reports_a_missing_campaign_as_409(db_session: Session) -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())
    _link(db_session, campaign_id="CAMPAIGN-GONE")

    with pytest.raises(ConflictError) as excinfo:
        marketing.verify_campaign(db_session, client, settings=make_settings())

    assert excinfo.value.code == marketing.CAMPAIGN_NOT_FOUND_CODE
    assert fake.marketing_count() == 1


def test_ensure_campaign_creates_a_manual_cps_campaign_when_none_exists(
    db_session: Session,
) -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    outcome = marketing.ensure_campaign(db_session, client, settings=make_settings())

    assert outcome.created is True
    assert outcome.ebay_calls == 2  # find by name, then create
    assert fake.marketing_count() == 2
    assert fake.count(AD_CAMPAIGN_COLLECTION) == 2  # GET collection + POST collection
    assert outcome.document["campaign_id"] == "CAMPAIGN-1"
    assert outcome.document["marketplace_id"] == "EBAY_US"
    assert outcome.document["campaign_status"] == "RUNNING"
    # The fake rejects a campaignCriterion on a manual campaign, so reaching here proves the
    # create body omits it; fundingModel and startDate were validated strictly too.
    created = fake.campaigns[0]
    assert created["fundingStrategy"] == {"fundingModel": "COST_PER_SALE"}
    assert created["startDate"].endswith("Z")


def test_ensure_campaign_reuses_a_stored_campaign_with_one_call(db_session: Session) -> None:
    fake = FakeEbay(campaigns=[campaign_row("CAMPAIGN-1", status="RUNNING")])
    client = make_client(fake, make_settings())
    _link(db_session)

    outcome = marketing.ensure_campaign(db_session, client, settings=make_settings())

    assert outcome.created is False
    assert outcome.ebay_calls == 1
    assert fake.marketing_count() == 1
    assert outcome.document["campaign_id"] == "CAMPAIGN-1"


def test_ensure_campaign_finds_an_existing_campaign_by_name_without_creating(
    db_session: Session,
) -> None:
    fake = FakeEbay(campaigns=[campaign_row("CAMPAIGN-7", status="RUNNING")])
    client = make_client(fake, make_settings())

    outcome = marketing.ensure_campaign(db_session, client, settings=make_settings())

    assert outcome.created is False
    assert outcome.ebay_calls == 1
    assert outcome.document["campaign_id"] == "CAMPAIGN-7"
    assert len(fake.campaigns) == 1  # nothing new was created


def test_ensure_campaign_replaces_a_stale_stored_id(db_session: Session) -> None:
    fake = FakeEbay(campaigns=[campaign_row("CAMPAIGN-1", status="RUNNING")])
    client = make_client(fake, make_settings())
    _link(db_session, campaign_id="CAMPAIGN-OLD")

    outcome = marketing.ensure_campaign(db_session, client, settings=make_settings())

    assert outcome.ebay_calls == 2  # verify (404) + find by name
    assert outcome.document["campaign_id"] == "CAMPAIGN-1"


def test_ensure_campaign_without_create_refuses_an_unlinked_account(db_session: Session) -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    with pytest.raises(ConflictError) as excinfo:
        marketing.ensure_campaign(db_session, client, settings=make_settings(), create=False)

    assert excinfo.value.code == marketing.CAMPAIGN_NOT_CONFIGURED_CODE
    assert fake.marketing_count() == 1
    assert fake.campaigns == []


def test_a_missing_marketing_scope_is_a_typed_conflict(db_session: Session) -> None:
    fake = FakeEbay(marketing_failure_status=403)
    client = make_client(fake, make_settings())
    _link(db_session)

    with pytest.raises(MarketingScopeMissingError) as excinfo:
        marketing.verify_campaign(db_session, client, settings=make_settings())

    assert excinfo.value.code == "MARKETING_SCOPE_MISSING"
    assert excinfo.value.status_code == 409


def test_a_known_missing_scope_refuses_before_spending_a_call(db_session: Session) -> None:
    fake = FakeEbay(token_rejects_marketing_scope=True)
    client = make_client(fake, make_settings())
    _link(db_session)
    # The token exchange falls back to the core scopes and records the missing marketing scope.
    client.auth.token()
    assert client.auth.has_marketing_scope is False

    with pytest.raises(MarketingScopeMissingError):
        marketing.verify_campaign(db_session, client, settings=make_settings())

    assert fake.marketing_count() == 0


# --------------------------------------------------------------------------- #
# Planning (pure)
# --------------------------------------------------------------------------- #
def test_format_bid_percentage_is_one_decimal() -> None:
    assert marketing.format_bid_percentage(5) == "5.0"
    assert marketing.format_bid_percentage(12.5) == "12.5"
    assert marketing.format_bid_percentage(100) == "100.0"


def _product(
    product_id: int,
    *,
    sku: str,
    status: ProductStatus = ProductStatus.PUBLISHED,
    listing_id: str | None = None,
    ad_rate_pct: float | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=product_id,
        sku_code=sku,
        status=status,
        ebay_listing_id=listing_id if listing_id is not None else f"LISTING-{sku}",
        ad_rate_pct=ad_rate_pct,
    )


def test_plan_ads_resolves_rates_and_records_every_skip_reason() -> None:
    defaults = {**pricing.default_margin_defaults(), "ad_rate_percent": 5.0}
    products = [
        _product(1, sku="SKU-1"),  # inherits the account default 5.0
        _product(2, sku="SKU-2", ad_rate_pct=12.5),  # per-item override
        _product(3, sku="SKU-3", ad_rate_pct=0.0),  # explicit opt-out
        _product(4, sku="SKU-4", status=ProductStatus.PUBLISHING),  # locked status
        _product(5, sku="SKU-5", listing_id=""),  # no listing id
        _product(6, sku="SKU-6", status=ProductStatus.SOLD),  # locked status
    ]

    plan = marketing.plan_ads(products, defaults=defaults)

    assert [(t.product_id, t.rate_pct) for t in plan.ads] == [(1, 5.0), (2, 12.5)]
    skips = {skip.product_id: skip.code for skip in plan.skipped}
    assert skips == {
        3: marketing.CODE_RATE_ZERO,
        4: marketing.CODE_STATUS_LOCKED,
        5: marketing.CODE_NO_LISTING_ID,
        6: marketing.CODE_STATUS_LOCKED,
    }

    # Seeded default 0.0 means "not promoted", never a 0% campaign line.
    unrated = marketing.plan_ads(
        [_product(1, sku="SKU-1")], defaults=pricing.default_margin_defaults()
    )
    assert unrated.ads == []
    assert unrated.skipped[0].code == marketing.CODE_NO_RATE


# --------------------------------------------------------------------------- #
# Ad calls
# --------------------------------------------------------------------------- #
def test_create_ads_chunks_at_25_and_sends_inventory_reference_payloads() -> None:
    fake = FakeEbay(campaigns=[campaign_row("CAMPAIGN-1")])
    client = make_client(fake, make_settings())
    targets = [
        marketing.AdTarget(
            product_id=i, sku_code=f"SKU-{i:02d}", rate_pct=12.5 if i == 1 else 5.0
        )
        for i in range(1, 27)
    ]

    responses = marketing.create_ads(client, "CAMPAIGN-1", targets, chunk_size=25)

    assert len(responses) == 2
    assert fake.count(BULK_CREATE_ADS_SUFFIX) == 2
    assert len(fake.ad_create_bodies) == 2
    first = fake.ad_create_bodies[0]["requests"]
    assert len(first) == 25
    assert first[0] == {
        "inventoryReferenceId": "SKU-01",
        "inventoryReferenceType": "INVENTORY_ITEM",
        "bidPercentage": "12.5",
    }
    assert first[1]["bidPercentage"] == "5.0"
    assert len(fake.ad_create_bodies[1]["requests"]) == 1
    assert responses[0].results[0].ad_id == "AD-SKU-01"


def test_read_ads_chunks_listing_ids_and_keys_results_by_listing() -> None:
    fake = FakeEbay(
        campaigns=[campaign_row("CAMPAIGN-1")],
        ads_by_sku={
            f"SKU-{i:02d}": {
                "adId": f"AD-{i:02d}",
                "listingId": f"LISTING-{i:02d}",
                "bidPercentage": "7.5",
                "adStatus": "ACTIVE",
            }
            for i in range(1, 31)
        },
    )
    client = make_client(fake, make_settings())

    records = marketing.read_ads(
        client, "CAMPAIGN-1", [f"LISTING-{i:02d}" for i in range(1, 31)], chunk_size=25
    )

    assert len(records) == 30
    assert fake.count(CAMPAIGN_ADS_SUFFIX) == 2
    assert len(fake.ad_lookups[0]["listing_ids"].split(",")) == 25
    assert len(fake.ad_lookups[1]["listing_ids"].split(",")) == 5
    record = records["LISTING-01"]
    assert record.ad_id == "AD-01"
    assert record.rate_pct == 7.5
    assert record.status is AdStatus.ACTIVE


def test_read_ads_maps_unknown_statuses_to_unknown() -> None:
    fake = FakeEbay(
        campaigns=[campaign_row("CAMPAIGN-1")],
        ads_by_sku={
            "SKU-1": {
                "adId": "AD-1",
                "listingId": "LISTING-1",
                "bidPercentage": "5.0",
                "adStatus": "SOMETHING_NEW",
            }
        },
    )
    client = make_client(fake, make_settings())

    records = marketing.read_ads(client, "CAMPAIGN-1", ["LISTING-1"])

    assert records["LISTING-1"].status is AdStatus.UNKNOWN


def test_update_ad_rate_posts_the_one_decimal_bid_percentage() -> None:
    fake = FakeEbay(
        campaigns=[campaign_row("CAMPAIGN-1")],
        ads_by_sku={
            "SKU-1": {
                "adId": "AD-1",
                "listingId": "LISTING-1",
                "bidPercentage": "5.0",
                "adStatus": "ACTIVE",
            }
        },
    )
    client = make_client(fake, make_settings())

    marketing.update_ad_rate(client, "CAMPAIGN-1", "AD-1", 7.5)

    assert fake.ad_rate_updates == [
        {"campaign_id": "CAMPAIGN-1", "ad_id": "AD-1", "bidPercentage": "7.5"}
    ]
    assert fake.ads_by_sku["SKU-1"]["bidPercentage"] == "7.5"


def test_remove_ads_chunks_and_records_the_removed_skus() -> None:
    fake = FakeEbay(campaigns=[campaign_row("CAMPAIGN-1")])
    client = make_client(fake, make_settings())

    responses = marketing.remove_ads(
        client, "CAMPAIGN-1", [f"SKU-{i:02d}" for i in range(1, 28)], chunk_size=25
    )

    assert len(responses) == 2
    assert fake.count(BULK_DELETE_ADS_SUFFIX) == 2
    assert len(fake.ad_removed_ids) == 27
    assert fake.ad_removed_ids[0] == "SKU-01"
    assert all(response.all_ok for response in responses)


