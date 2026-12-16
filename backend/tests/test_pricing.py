"""UK margin maths — the pure calculator behind COGS (P5).

Nothing here touches a session or eBay: :mod:`app.services.pricing` takes pence in and returns a
:class:`~app.services.pricing.MarginBreakdown`, so the rules that matter are pinned without a
database — above all that an unknown COGS is *unknown*, never a £0.00 profit.
"""

from __future__ import annotations

from app.services import pricing
from app.services.ebay import postage

#: The seeded assumptions, written out, so a change to the defaults is a visible test diff.
SEEDED = {
    "currency": "GBP",
    "final_value_fee_percent": 12.8,
    "fixed_fee_cents": 30,
    "ad_rate_percent": 0.0,
    "postage": {
        "large_letter": {"cost_cents": 165, "charged_cents": 165},
        "small_parcel": {"cost_cents": 295, "charged_cents": 295},
        "medium_parcel": {"cost_cents": 495, "charged_cents": 495},
        "tracked": {"cost_cents": 545, "charged_cents": 545},
    },
}


def test_defaults_cover_every_parcel_class_p3_names() -> None:
    """The lookup may never miss a key: the keys *are* the preset slugs, not a copy of them."""
    assert pricing.default_margin_defaults() == SEEDED
    assert sorted(SEEDED["postage"]) == sorted(
        name for name, _label in postage.DEFAULT_PRESET_LABELS
    )
    assert set(pricing.DEFAULT_POSTAGE_ASSUMPTIONS) == {
        name for name, _label in postage.DEFAULT_PRESET_LABELS
    }
    # The default class P3 ships under is priceable too, so an unclassified item still prices.
    assert postage.DEFAULT_PRESET_NAME in SEEDED["postage"]


def test_worked_example_matches_the_hand_calculation() -> None:
    """£20.00 item, £2.95 postage charged and spent, £4.00 COGS, seeded UK rates."""
    margin = pricing.compute_margin(2000, cost_cents=400, postage_preset="small_parcel")

    assert margin.currency == "GBP"
    assert margin.buyer_postage_cents == 295
    assert margin.gross_cents == 2295
    assert margin.final_value_fee_cents == 294  # 2295 x 12.8% = 293.76 -> 294
    assert margin.fixed_fee_cents == 30
    assert margin.ad_fee_cents == 0
    assert margin.total_fees_cents == 324
    assert margin.cost_cents == 400
    assert margin.cost_known is True
    assert margin.net_profit_cents == 1276
    assert margin.margin_percent == 55.6
    assert margin.roi_percent == 319.0
    assert margin.postage_cost_source == "preset"
    assert margin.postage_preset == "small_parcel"


def test_break_even_is_the_cheapest_price_that_does_not_lose_money() -> None:
    margin = pricing.compute_margin(2000, cost_cents=400, postage_preset="small_parcel")
    break_even = margin.break_even_price_cents

    assert break_even == 536
    at = pricing.compute_margin(break_even, cost_cents=400, postage_preset="small_parcel")
    below = pricing.compute_margin(break_even - 1, cost_cents=400, postage_preset="small_parcel")
    # The reported model must agree with the reported price, penny rounding included.
    assert at.net_profit_cents is not None and at.net_profit_cents >= 0
    assert below.net_profit_cents is not None and below.net_profit_cents < 0


def test_break_even_needs_a_cost_and_a_feasible_fee_rate() -> None:
    unknown = pricing.compute_margin(2000, cost_cents=None, postage_preset="small_parcel")
    assert unknown.break_even_price_cents is None

    impossible = pricing.compute_margin(
        2000,
        cost_cents=400,
        postage_preset="small_parcel",
        defaults={**SEEDED, "final_value_fee_percent": 80.0, "ad_rate_percent": 25.0},
    )
    # Fees ≥ 100% of the gross can never be recovered by charging more.
    assert impossible.break_even_price_cents is None


def test_an_unknown_cost_is_unknown_not_zero() -> None:
    margin = pricing.compute_margin(2000, cost_cents=None, postage_preset="small_parcel")

    # The fees are knowable without a COGS, so they still show...
    assert margin.total_fees_cents == 324
    # ...but profit is not, and must never render as £0.00 or as a 100% margin.
    assert margin.cost_cents is None
    assert margin.cost_known is False
    assert margin.net_profit_cents is None
    assert margin.margin_percent is None
    assert margin.roi_percent is None


def test_an_unpriced_draft_has_no_gross_but_still_has_a_break_even() -> None:
    margin = pricing.compute_margin(None, cost_cents=400, postage_preset="small_parcel")

    assert margin.price_cents is None
    assert margin.gross_cents is None
    assert margin.final_value_fee_cents is None
    assert margin.total_fees_cents is None
    assert margin.net_profit_cents is None
    assert margin.break_even_price_cents == 536


def test_zero_price_is_treated_as_unpriced() -> None:
    margin = pricing.compute_margin(0, cost_cents=400, postage_preset="small_parcel")

    assert margin.gross_cents is None
    assert margin.net_profit_cents is None


def test_the_product_postage_estimate_beats_the_parcel_class() -> None:
    margin = pricing.compute_margin(
        2000, cost_cents=400, postage_cost_cents=700, postage_preset="small_parcel"
    )

    assert margin.postage_cost_cents == 700
    assert margin.postage_cost_source == "product"
    # Buyer still pays the class's charged postage; only the seller's cost changed.
    assert margin.buyer_postage_cents == 295
    assert margin.net_profit_cents == 1276 - (700 - 295)


def test_a_blank_preset_prices_under_the_account_default() -> None:
    margin = pricing.compute_margin(2000, cost_cents=400)

    assert margin.postage_preset == postage.DEFAULT_PRESET_NAME == "small_parcel"
    assert margin.postage_cost_cents == 295
    assert margin.buyer_postage_cents == 295



def test_extra_parcel_classes_can_be_priced_and_are_used() -> None:
    document = {
        **SEEDED,
        "postage": {
            **SEEDED["postage"],
            "pallet": {"cost_cents": 4500, "charged_cents": 4900},
        },
    }
    margin = pricing.compute_margin(
        10000, cost_cents=4000, postage_preset="pallet", defaults=document
    )

    assert margin.postage_preset == "pallet"
    assert margin.postage_cost_cents == 4500
    assert margin.buyer_postage_cents == 4900


def test_the_ad_rate_is_charged_on_gross_including_buyer_postage() -> None:
    """eBay UK computes Promoted Listings Standard on the total sale amount, like the FVF."""
    document = {
        **SEEDED,
        "final_value_fee_percent": 0.0,
        "fixed_fee_cents": 0,
        "ad_rate_percent": 10.0,
        "postage": {"small_parcel": {"cost_cents": 0, "charged_cents": 295}},
    }
    margin = pricing.compute_margin(
        1000, cost_cents=0, postage_preset="small_parcel", defaults=document
    )

    # 1000 + 295 = 1295 gross; 10% = 129.5p -> 130p half-up (not 100p on the item price only).
    assert margin.gross_cents == 1295
    assert margin.ad_fee_cents == 130
    assert margin.final_value_fee_cents == 0
    assert margin.total_fees_cents == 130
    assert margin.ad_rate_source == "default"


def test_a_per_item_ad_rate_overrides_the_account_default() -> None:
    document = {
        **SEEDED,
        "final_value_fee_percent": 0.0,
        "fixed_fee_cents": 0,
        "ad_rate_percent": 5.0,
        "postage": {"small_parcel": {"cost_cents": 0, "charged_cents": 0}},
    }

    overridden = pricing.compute_margin(
        1000,
        cost_cents=0,
        postage_preset="small_parcel",
        ad_rate_pct=12.5,
        defaults=document,
    )
    assert overridden.ad_rate_percent == 12.5
    assert overridden.ad_rate_source == "product"
    assert overridden.ad_fee_cents == 125

    # 0 is an explicit opt-out: no ad fee at all, even though the account default is 5%.
    opted_out = pricing.compute_margin(
        1000, cost_cents=0, postage_preset="small_parcel", ad_rate_pct=0, defaults=document
    )
    assert opted_out.ad_rate_percent == 0.0
    assert opted_out.ad_rate_source == "product"
    assert opted_out.ad_fee_cents == 0
    assert opted_out.total_fees_cents == 0


def test_break_even_includes_the_ad_rate_on_gross() -> None:
    document = {
        **SEEDED,
        "final_value_fee_percent": 0.0,
        "fixed_fee_cents": 0,
        "ad_rate_percent": 10.0,
        "postage": {"small_parcel": {"cost_cents": 0, "charged_cents": 0}},
    }
    margin = pricing.compute_margin(
        1000, cost_cents=500, postage_preset="small_parcel", defaults=document
    )
    # p - 10% p = 500 -> p = 555.56, so 556 is the first price that does not lose money.
    assert margin.break_even_price_cents == 556
    at = pricing.compute_margin(
        margin.break_even_price_cents,
        cost_cents=500,
        postage_preset="small_parcel",
        defaults=document,
    )
    below = pricing.compute_margin(
        (margin.break_even_price_cents or 0) - 1,
        cost_cents=500,
        postage_preset="small_parcel",
        defaults=document,
    )
    assert at.net_profit_cents is not None and at.net_profit_cents >= 0
    assert below.net_profit_cents is not None and below.net_profit_cents < 0


def test_ad_rate_validation_accepts_only_null_zero_or_two_to_hundred_one_dp() -> None:
    for valid in (None, 0, 0.0, 2.0, 5, 12.5, 100, 100.0):
        assert pricing.ad_rate_pct_error(valid) is None, valid
    for invalid in (-1, 1.9, 0.1, 100.1, 250, 5.25, "not a number"):
        assert pricing.ad_rate_pct_error(invalid) is not None, invalid

    assert pricing.normalise_ad_rate_pct(None) is None
    assert pricing.normalise_ad_rate_pct(0) == 0.0
    assert pricing.normalise_ad_rate_pct(5) == 5.0
    assert pricing.normalise_ad_rate_pct(12.5) == 12.5


def test_effective_ad_rate_inherits_or_opts_out_and_ignores_sub_minimum_rates() -> None:
    # Seeded default 0.0 means "not promoted", never a 0% campaign line.
    assert pricing.effective_ad_rate_pct(None, 0.0) is None
    assert pricing.effective_ad_rate_pct(None, 1.5) is None
    assert pricing.effective_ad_rate_pct(0, 5.0) is None
    assert pricing.effective_ad_rate_pct(0.0, 5.0) is None
    assert pricing.effective_ad_rate_pct(None, 5.0) == 5.0
    assert pricing.effective_ad_rate_pct(7.5, 5.0) == 7.5


def test_fees_round_half_up_to_the_penny_not_via_binary_floats() -> None:
    document = {
        **SEEDED,
        "final_value_fee_percent": 12.5,
        "fixed_fee_cents": 0,
        "postage": {"small_parcel": {"cost_cents": 0, "charged_cents": 0}},
    }
    margin = pricing.compute_margin(
        100, cost_cents=0, postage_preset="small_parcel", defaults=document
    )

    # 100 x 12.5% = 12.5p, which half-up is 13p (Python's round() would say 12).
    assert margin.final_value_fee_cents == 13


def test_normalise_merges_a_partial_document_over_the_defaults() -> None:
    document = pricing.normalise_margin_defaults(
        {"final_value_fee_percent": 10, "postage": {"small_parcel": {"cost_cents": 350}}}
    )

    assert document["final_value_fee_percent"] == 10.0
    assert document["fixed_fee_cents"] == 30
    # The four built-ins survive even though the stored row omitted three of them.
    assert sorted(document["postage"]) == sorted(SEEDED["postage"])
    # A class that only set a cost keeps the seeded charged amount.
    assert document["postage"]["small_parcel"] == {"cost_cents": 350, "charged_cents": 295}


def test_normalise_clamps_hand_edited_json() -> None:
    document = pricing.normalise_margin_defaults(
        {
            "currency": "gb",
            "final_value_fee_percent": "not a number",
            "fixed_fee_cents": -500,
            "ad_rate_percent": 250,
            "postage": {"": {"cost_cents": 1}, "large_letter": "nonsense"},
        }
    )

    assert document["currency"] == pricing.DEFAULT_CURRENCY == "GBP"
    assert document["final_value_fee_percent"] == pricing.DEFAULT_FINAL_VALUE_FEE_PERCENT
    assert document["fixed_fee_cents"] == 0
    assert document["ad_rate_percent"] == 100.0
    assert document["postage"]["large_letter"] == {
        "cost_cents": 165,
        "charged_cents": 165,
    }


def test_normalise_is_idempotent() -> None:
    once = pricing.normalise_margin_defaults(SEEDED)
    assert pricing.normalise_margin_defaults(once) == once
    assert pricing.normalise_margin_defaults(None) == pricing.default_margin_defaults()


def test_summary_totals_only_the_rows_it_can_price() -> None:
    priced = pricing.compute_margin(2000, cost_cents=400, postage_preset="small_parcel")
    unpriced = pricing.compute_margin(2000, cost_cents=None, postage_preset="small_parcel")
    no_price = pricing.compute_margin(None, cost_cents=400, postage_preset="small_parcel")

    summary = pricing.summarise_margins([priced, unpriced, no_price])

    assert summary.items == 3
    assert summary.cost_known == 2
    assert summary.cost_missing == 1
    assert summary.net_profit_items == 1
    # Only ``priced`` is in the money totals — the other two contribute nothing, not £0.00.
    assert summary.gross_cents == 2295
    assert summary.fees_cents == 324
    assert summary.postage_cents == 295
    assert summary.cogs_cents == 400
    assert summary.net_profit_cents == 1276
    assert summary.margin_percent == 55.6


def test_summary_with_nothing_priceable_is_none_not_zero() -> None:
    summary = pricing.summarise_margins([])

    assert summary.items == 0
    assert summary.net_profit_cents is None
    assert summary.margin_percent is None

    unknown = pricing.summarise_margins([pricing.compute_margin(2000, cost_cents=None)])
    assert unknown.net_profit_cents is None
    assert unknown.net_profit_items == 0
    assert unknown.cost_missing == 1


def test_an_unknown_preset_falls_back_instead_of_pricing_at_zero() -> None:
    margin = pricing.compute_margin(2000, cost_cents=400, postage_preset="pigeon_post")

    assert margin.postage_preset == postage.DEFAULT_PRESET_NAME
    assert margin.postage_cost_cents == 295


# --------------------------------------------------------------------------- #
# Stock refresh: markdown & margin floor (P7)
# --------------------------------------------------------------------------- #
def test_discounted_price_rounds_half_up_and_never_reaches_zero() -> None:
    """A 5% cut of 24.50 is 1.225 -> 1.23 (half-up), and a 90% cut of 1p stays at 1p."""
    assert pricing.discounted_price_cents(2_450, 5) == 2_327
    assert pricing.discounted_price_cents(2_450, 0) == 2_450
    assert pricing.discounted_price_cents(2_450, None) == 2_450
    # 10% of 2450 is exactly 245.00: no drift through a binary float.
    assert pricing.discounted_price_cents(2_450, 10) == 2_205
    assert pricing.discounted_price_cents(1, 90) == 1
    # A markdown above the ceiling is clamped to 90%, not applied at 100%.
    assert pricing.discounted_price_cents(1_000, 150) == 100


def test_minimum_price_is_the_cheapest_price_that_reports_the_target() -> None:
    """The floor is found on the *same* margin arithmetic ``compute_margin`` reports."""
    floor = pricing.minimum_price_for_margin(30.0, cost_cents=800)
    assert floor is not None
    at_floor = pricing.compute_margin(floor, cost_cents=800)
    below_floor = pricing.compute_margin(floor - 1, cost_cents=800)
    assert at_floor.margin_percent is not None and at_floor.margin_percent >= 30.0
    assert below_floor.margin_percent is not None and below_floor.margin_percent < 30.0


def test_minimum_price_without_a_cost_is_unknown_not_zero() -> None:
    """``NULL`` is not zero: no cost means no floor, so the caller must skip (``NO_COST``)."""
    assert pricing.minimum_price_for_margin(30.0, cost_cents=None) is None


def test_minimum_price_at_a_zero_target_is_the_break_even_region() -> None:
    floor = pricing.minimum_price_for_margin(0, cost_cents=800)
    assert floor is not None and floor > 0
    at_floor = pricing.compute_margin(floor, cost_cents=800)
    assert at_floor.margin_percent is not None and at_floor.margin_percent >= 0.0
    assert (at_floor.net_profit_cents or 0) >= 0


def test_minimum_price_is_none_when_fees_leave_nothing_to_keep() -> None:
    """A 100% final value fee means no price can reach any margin — the floor is ``None``."""
    defaults = {**pricing.default_margin_defaults(), "final_value_fee_percent": 100.0}
    assert pricing.minimum_price_for_margin(10.0, cost_cents=800, defaults=defaults) is None


def test_minimum_price_follows_the_item_postage_and_ad_rate() -> None:
    """A dearer parcel or an ad rate raises the floor (the same inputs the row's margin uses)."""
    base = pricing.minimum_price_for_margin(20.0, cost_cents=800)
    tracked = pricing.minimum_price_for_margin(20.0, cost_cents=800, postage_preset="tracked")
    advertised = pricing.minimum_price_for_margin(20.0, cost_cents=800, ad_rate_pct=5.0)
    assert base is not None and tracked is not None and advertised is not None
    assert tracked > base
    assert advertised > base
