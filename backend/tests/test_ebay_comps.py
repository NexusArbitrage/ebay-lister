"""eBay UK comps (P5): the free sold link, the keyword builder and the one-call snapshot.

The link half is pure string work and must never touch eBay. The snapshot half runs against the
``FakeEbay`` transport, which records the request — so "one Browse call, fixed-price filter and
a clamped limit" is proven rather than assumed.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

from app.services.ebay import comps

from ebay_factory import BROWSE_SEARCH_PATH, FakeEbay, comp_row, make_client, make_settings


def test_keywords_strip_punctuation_and_stop_words() -> None:
    phrase = comps.keywords_for("Vintage 1994 Band Graphic T-Shirt, Black — Size M!")

    assert phrase == "vintage 1994 band graphic t shirt black size m"


def test_keywords_append_the_brand_and_mpn_when_the_title_omits_them() -> None:
    phrase = comps.keywords_for("Cordless drill body only", brand="Makita", product_code="DHP482")

    assert phrase == "cordless drill body only makita dhp482"


def test_keywords_do_not_repeat_a_brand_already_in_the_title() -> None:
    phrase = comps.keywords_for("Nike Air Max 90 trainers", brand="Nike")

    assert phrase.count("nike") == 1


def test_keywords_are_capped_for_eBay_search() -> None:
    phrase = comps.keywords_for(" ".join(f"word{n}" for n in range(20)), max_words=5)

    assert phrase == "word0 word1 word2 word3 word4"


def test_keywords_of_an_untitled_draft_are_empty() -> None:
    assert comps.keywords_for(None) == ""
    assert comps.keywords_for("   ") == ""


def test_the_default_query_is_the_brand_plus_the_opening_title_words() -> None:
    """An 80-character SEO title is trimmed to a phrase eBay can actually match."""

    class Product:
        title = (
            "Vintage 1994 Band Graphic T-Shirt, Black — Size M! Great Condition Fast Post"
        )
        brand = "Screen Stars"
        product_code = "BIN-000123"
        postage_preset = "tracked"

    phrase = comps.comp_query(Product())

    assert phrase == "screen stars vintage 1994 band graphic t shirt"
    assert len(phrase.split()) == comps.DEFAULT_QUERY_WORDS == 8
    # The tail that exists to rank the listing is gone, and so is the internal code.
    for noise in ("size", "great", "condition", "fast", "post", "bin", "000123"):
        assert noise not in phrase.split()


def test_the_default_query_never_adds_a_product_code() -> None:
    """An internal SKU/supplier code rarely matches another seller's title, so it is omitted."""

    class Product:
        title = "Cordless drill body only"
        brand = "Makita"
        product_code = "DHP482"

    assert comps.comp_query(Product()) == "makita cordless drill body only"


def test_the_default_query_does_not_repeat_a_brand_already_in_the_title() -> None:
    class Product:
        title = "Nike Air Max 90 trainers"
        brand = "Nike"

    phrase = comps.comp_query(Product())

    assert phrase == "nike air max 90 trainers"
    assert phrase.count("nike") == 1


def test_the_default_query_treats_a_generic_brand_placeholder_as_absent() -> None:
    class Unbranded:
        title = "Vintage 1994 Band Graphic T-Shirt"
        brand = "Unbranded"

    class DoesNotApply:
        title = "Vintage 1994 Band Graphic T-Shirt"
        brand = "Does not apply"

    assert comps.comp_query(Unbranded()) == "vintage 1994 band graphic t shirt"
    assert comps.comp_query(DoesNotApply()) == "vintage 1994 band graphic t shirt"


def test_the_default_query_caps_a_sentence_like_brand_so_the_title_survives() -> None:
    class Product:
        title = "Vintage 1994 Band Graphic T-Shirt"
        brand = "Limited Edition Collectables Trading"

    phrase = comps.comp_query(Product())

    assert phrase.split()[: comps.BRAND_WORDS] == ["limited", "edition"]
    assert "collectables" not in phrase.split()
    assert "vintage" in phrase.split()


def test_the_default_query_of_an_untitled_draft_is_empty() -> None:
    class Product:
        title = None
        brand = None

    assert comps.comp_query(Product()) == ""


def test_an_owner_typed_query_is_normalised_and_can_be_blank() -> None:
    assert comps.normalise_query("  DHP482 — Makita, 18V  ") == "dhp482 makita 18v"
    assert comps.normalise_query("Makita makita 18v") == "makita 18v"
    assert comps.normalise_query("   ") == ""
    assert comps.normalise_query(None) == ""
    # Nothing but punctuation/stop words leaves nothing to search with.
    assert comps.normalise_query("the of !!!") == ""


def test_an_owner_typed_query_keeps_more_words_than_the_default() -> None:
    long_query = " ".join(f"word{n}" for n in range(40))

    phrase = comps.normalise_query(long_query)

    assert len(phrase.split()) == comps.MAX_QUERY_WORDS
    assert len(phrase) <= comps.MAX_QUERY_CHARS
    assert comps.MAX_QUERY_WORDS > comps.DEFAULT_QUERY_WORDS


def test_the_sold_link_targets_eBay_uk_with_the_completed_sold_filters() -> None:
    url = comps.sold_comps_url("vintage band tee", category_id="15687")
    parsed = urlparse(url)

    assert f"{parsed.scheme}://{parsed.netloc}" == "https://www.ebay.co.uk"
    assert parsed.path == "/sch/i.html"
    params = parse_qs(parsed.query)
    assert params["_nkw"] == ["vintage band tee"]
    assert params["LH_Sold"] == ["1"]
    assert params["LH_Complete"] == ["1"]
    assert params["_sacat"] == ["15687"]


def test_the_sold_link_omits_a_non_numeric_category() -> None:
    url = comps.sold_comps_url("tee", category_id="not-a-category")

    assert "_sacat" not in parse_qs(urlparse(url).query)


def test_a_snapshot_is_one_browse_call_with_asking_prices() -> None:
    fake = FakeEbay()
    fake.comp_items = [
        comp_row("Band tee, small", "18.00"),
        comp_row("Band tee, medium", "24.99"),
        comp_row("Band tee, large", "31.50"),
    ]
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    client = make_client(fake, settings)

    snapshot = comps.active_comps(client, "band tee", marketplace_id="EBAY_GB")

    # One token exchange (not an API call) plus exactly one Browse search.
    assert fake.count(BROWSE_SEARCH_PATH) == 1
    search = fake.requests[-1]
    assert search.url.path == BROWSE_SEARCH_PATH
    params = search.url.params
    assert params["q"] == "band tee"
    assert params["limit"] == "20"
    assert params["filter"] == comps.BROWSE_FILTER == "buyingOptions:{FIXED_PRICE}"

    assert snapshot.kind == "active"
    assert snapshot.notice == comps.ACTIVE_ONLY_NOTICE
    assert "asking prices" in snapshot.notice
    assert "not sold prices" in snapshot.notice
    assert snapshot.query == "band tee"
    assert snapshot.marketplace_id == "EBAY_GB"
    assert snapshot.total == 3
    assert [item.price_cents for item in snapshot.items] == [1800, 2499, 3150]
    assert snapshot.median_price_cents == 2499
    assert snapshot.low_price_cents == 1800
    assert snapshot.high_price_cents == 3150
    assert snapshot.items[0].currency == "GBP"
    assert snapshot.items[0].condition == "Used"
    assert snapshot.items[0].url == "https://www.ebay.co.uk/itm/1"
    assert snapshot.items[0].location == "GB"
    assert snapshot.error is None


def test_the_median_of_an_even_count_rounds_half_up() -> None:
    fake = FakeEbay()
    fake.comp_items = [comp_row("a", "10.00"), comp_row("b", "10.01")]
    client = make_client(fake, make_settings(ebay_marketplace_id="EBAY_GB"))

    snapshot = comps.active_comps(client, "thing", marketplace_id="EBAY_GB")

    assert snapshot.median_price_cents == 1001


def test_eBay_money_strings_parse_exactly() -> None:
    fake = FakeEbay()
    fake.comp_items = [comp_row("odd lot", "1,234.50")]
    client = make_client(fake, make_settings())

    snapshot = comps.active_comps(client, "odd lot", marketplace_id="EBAY_GB")

    assert snapshot.items[0].price_cents == 123_450


def test_the_limit_is_clamped_to_eBay_s_maximum() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    comps.active_comps(client, "thing", marketplace_id="EBAY_GB", limit=500)

    assert fake.requests[-1].url.params["limit"] == str(comps.MAX_LIMIT) == "50"


def test_a_blank_query_spends_no_call() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    snapshot = comps.active_comps(client, "   ", marketplace_id="EBAY_GB")

    assert fake.requests == []
    assert snapshot.items == ()
    assert snapshot.error is not None and "title" in snapshot.error


def test_an_empty_result_set_has_no_statistics() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    snapshot = comps.active_comps(client, "unobtainium", marketplace_id="EBAY_GB")

    assert snapshot.items == ()
    assert snapshot.total == 0
    assert snapshot.median_price_cents is None
    assert snapshot.low_price_cents is None
    assert snapshot.high_price_cents is None
