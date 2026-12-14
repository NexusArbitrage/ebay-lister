"""eBay UK comps — what similar items are asking, and a link to what actually sold.

The honest shape of this problem, decided in P5:

* **Sold prices are not readable by this app.** eBay's sold/completed data lives in Marketplace
  Insights (or the retired Finding API), both of which are partner-only ("Limited Release")
  programmes; the key this app uses has neither. Pretending otherwise would mean either asking
  the owner for a second credential or showing asking prices labelled as sales.
* **Active prices are readable** through the Browse API (``item_summary/search``), but that
  programme is also Limited Release in production — eBay gates it behind eBay Partner Network
  approval. So the snapshot is *opt-in*: the panel opens on a generated sold-search link (0
  calls) and only spends a call when the owner presses "Fetch asking prices".

The split keeps the promise the rest of the app makes: every route that can cost an eBay call
says so, and the sold link — the number the operator actually wants — is free and always works::

    https://www.ebay.co.uk/sch/i.html?_nkw=screen+stars+vintage+1994+band+graphic+t+shirt&LH_Sold=1&LH_Complete=1

Landing there shows eBay's own sold archive, filtered to completed sales, with no API quota, no
approval and no stale cache. That is the deliberate deviation recorded in ROADMAP.md for P5.

The phrase in that link is :func:`comp_query` — the brand plus the first few words of the title,
with no internal ``product_code``. The owner can replace it with their own phrase (the routes'
``q``/``query`` override, :func:`normalise_query`) when they know a better discriminator, e.g.
the model number.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from statistics import median
from typing import Any, Final
from urllib.parse import quote_plus

from app.services.ebay.client import EbayClient
from app.services.ebay.mapper import money_to_cents

#: Browse's item-summary search — the only comps endpoint this app can reach.
BROWSE_SEARCH_PATH: Final = "/buy/browse/v1/item_summary/search"

#: eBay UK's sold/completed search. No API, no quota: the browser does the work.
SOLD_SEARCH_BASE: Final = "https://www.ebay.co.uk/sch/i.html"

#: Fixed price only: an asking price is a like-for-like comp, a live auction is not.
BROWSE_FILTER: Final = "buyingOptions:{FIXED_PRICE}"

#: Shown wherever an active-listing snapshot appears. Never reword to imply a sale.
ACTIVE_ONLY_NOTICE: Final = (
    "These are active listings — asking prices, not sold prices. "
    "Use the sold search link for what buyers actually paid."
)

MAX_LIMIT: Final = 50
DEFAULT_LIMIT: Final = 20

#: Words that carry no search signal and only narrow the comps set.
STOP_WORDS: Final = frozenset(
    {"a", "an", "and", "for", "in", "of", "on", "or", "the", "to", "with", "w"}
)

#: Words in the default comps query (brand included). A long SEO title is written to rank *this*
#: listing; its tail (``…, Black — Size M! Fast Post``) describes condition and postage, which
#: only narrow the comps set. A handful of words pins the item type and leaves eBay room to
#: match similar listings.
DEFAULT_QUERY_WORDS: Final = 8

#: How many words an owner-typed override may keep — they typed it deliberately.
MAX_QUERY_WORDS: Final = 15

#: Hard ceiling on any query string, generated or typed (it ends up in a URL and a query param).
MAX_QUERY_CHARS: Final = 100

#: Brand words taken first but capped, so a brand aspect filled with a sentence ("Limited Edition
#: Collectables") cannot crowd out the words that say what the item actually is.
BRAND_WORDS: Final = 2

#: Brand-aspect placeholders sellers leave when an item has no brand. Leading a search with one
#: ("unbranded vintage 1994 band tee") matches nothing, so the brand is treated as absent.
#: Keys are the joined output of :func:`_words`, which lower-cases and drops stop words.
GENERIC_BRANDS: Final = frozenset(
    {
        "does not apply",
        "generic",
        "n",
        "na",
        "no brand",
        "none",
        "not applicable",
        "other",
        "unbranded",
        "unknown",
        "various",
    }
)


@dataclass(frozen=True, slots=True)
class ActiveComp:
    """One live listing returned by Browse."""

    title: str
    price_cents: int | None
    currency: str
    condition: str | None = None
    url: str | None = None
    image_url: str | None = None
    location: str | None = None


@dataclass(frozen=True, slots=True)
class CompsSnapshot:
    """The result of one Browse search, with the statistics the panel shows."""

    query: str
    marketplace_id: str
    items: tuple[ActiveComp, ...] = ()
    total: int = 0
    median_price_cents: int | None = None
    low_price_cents: int | None = None
    high_price_cents: int | None = None
    #: ``active`` for a Browse snapshot. Sold data is a link, never a snapshot.
    kind: str = "active"
    notice: str = ACTIVE_ONLY_NOTICE
    #: Set when the call could not be made (missing credentials, Browse not enabled, quota).
    #: The panel shows the sold link and this reason instead of failing as a whole.
    error: str | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)


def keywords_for(
    title: str | None,
    *,
    brand: str | None = None,
    product_code: str | None = None,
    max_words: int = 10,
    max_chars: int = 100,
) -> str:
    """A short, punctuation-free search phrase from an item's own listing copy.

    eBay's search is forgiving, but an 80-character SEO title full of commas and brackets
    returns nothing usable. Words come from the title first (it is what the owner judged most
    descriptive), then the brand and the MPN when the title did not already mention them — a
    model number is the single best discriminator for electronics.

    This is the generic phrase builder for any free text (it happily takes an MPN).
    :func:`comp_query` is what the comps routes use for a product by default: brand first, a
    shorter budget, and never the internal product code.
    """
    words = _words(title)
    for extra in (brand, product_code):
        for word in _words(extra):
            if word not in words:
                words.append(word)

    phrase = " ".join(words[: max(1, max_words)])
    return phrase[: max_chars].strip()


def comp_query(product: Any, *, max_words: int = DEFAULT_QUERY_WORDS) -> str:
    """The default comps search for one product: its brand, then the first few title words.

    Two deliberate choices, both learned from eBay's own search:

    * **The tail of the title is dropped.** An 80-character SEO title ends in size, condition and
      postage (``…, Black — Size M! Fast Post``) — words written to rank *this* listing, which
      only narrow the comps set when used as a search. The opening words say what the item *is*.
    * **``product_code`` is excluded.** An internal SKU or supplier code almost never appears in
      another seller's title, so appending it returns nothing at all. The MPN is the one code
      that discriminates, and the owner can type it into the panel's search box — the routes'
      ``q``/``query`` override — instead of having it guessed at.

    The brand leads, because it is the strongest single discriminator, and is skipped only when
    its words are already in the title. Words are lower-cased and de-duplicated case-insensitively,
    exactly as :func:`keywords_for` does.
    """
    words = _brand_words(product)
    for word in _words(getattr(product, "title", None)):
        if len(words) >= max_words:
            break
        if word not in words:
            words.append(word)
    return " ".join(words[: max(1, max_words)])[:MAX_QUERY_CHARS].strip()


def normalise_query(text: str | None, *, max_words: int = MAX_QUERY_WORDS) -> str:
    """Tidy an owner-typed comps query; ``""`` when nothing searchable is left in it.

    The same clean-up the generated phrase gets — lower case, punctuation and stop words gone,
    duplicates collapsed — so an override cannot smuggle a broken string into the eBay URL or the
    Browse ``q`` parameter. The budget is larger than the default's (:data:`MAX_QUERY_WORDS`):
    the owner typed it on purpose, so only absurd input is trimmed. A blank result tells the
    caller to fall back to :func:`comp_query`.
    """
    return " ".join(_words(text)[: max(1, max_words)])[:MAX_QUERY_CHARS].strip()


def _brand_words(product: Any) -> list[str]:
    """The product's brand as search words, or ``[]`` when it is blank or a placeholder.

    The whole brand string is checked against :data:`GENERIC_BRANDS` *before* it is capped, so
    "Does not apply" is recognised rather than truncated to "does not".
    """
    words = _words(getattr(product, "brand", None))
    if not words or " ".join(words) in GENERIC_BRANDS:
        return []
    return words[:BRAND_WORDS]


def sold_comps_url(keywords: str, *, category_id: str | None = None) -> str:
    """eBay UK's sold/completed search for ``keywords`` (a plain URL: 0 eBay calls)."""
    params = [f"_nkw={quote_plus(keywords)}", "LH_Sold=1", "LH_Complete=1"]
    category = str(category_id or "").strip()
    if category.isdigit():
        params.append(f"_sacat={category}")
    return f"{SOLD_SEARCH_BASE}?{'&'.join(params)}"


def active_comps(
    client: EbayClient,
    keywords: str,
    *,
    marketplace_id: str,
    limit: int = DEFAULT_LIMIT,
) -> CompsSnapshot:
    """One Browse call: up to ``limit`` fixed-price asking prices for ``keywords``.

    Raises whatever the client raises (``EbayError``); the route turns that into a degraded
    snapshot so the panel can still show the sold link.
    """
    query = keywords.strip()
    if not query:
        return CompsSnapshot(
            query="",
            marketplace_id=marketplace_id,
            error="There is nothing to search for yet — give the item a title first.",
        )

    payload = client.get_json(
        BROWSE_SEARCH_PATH,
        params={
            "q": query,
            "limit": str(min(max(1, int(limit)), MAX_LIMIT)),
            "filter": BROWSE_FILTER,
        },
    )
    items = tuple(_comp(row) for row in payload.get("itemSummaries") or [])
    prices = sorted(item.price_cents for item in items if item.price_cents is not None)
    return CompsSnapshot(
        query=query,
        marketplace_id=marketplace_id,
        items=items,
        total=int(payload.get("total") or len(items)),
        median_price_cents=_median(prices),
        low_price_cents=prices[0] if prices else None,
        high_price_cents=prices[-1] if prices else None,
    )


def _comp(row: dict[str, Any]) -> ActiveComp:
    """One ``itemSummaries[]`` entry flattened; missing fields stay ``None``."""
    image = row.get("image")
    location = row.get("itemLocation")
    price = row.get("price")
    return ActiveComp(
        title=str(row.get("title") or "").strip(),
        price_cents=money_to_cents(price),
        currency=str(price.get("currency") or "") if isinstance(price, dict) else "",
        condition=str(row.get("condition") or "").strip() or None,
        url=str(row.get("itemWebUrl") or row.get("itemAffiliateWebUrl") or "").strip() or None,
        image_url=(
            str(image.get("imageUrl") or "").strip()
            if isinstance(image, dict) and image.get("imageUrl")
            else None
        ),
        location=(
            str(location.get("country") or "").strip()
            if isinstance(location, dict) and location.get("country")
            else None
        ),
    )


def _words(text: str | None) -> list[str]:
    """Lower-case alphanumeric words, stop words dropped, de-duplicated in order."""
    raw = str(text or "").lower()
    cleaned = "".join(char if char.isalnum() else " " for char in raw)
    words: list[str] = []
    for word in cleaned.split():
        if word in STOP_WORDS or word in words:
            continue
        words.append(word)
    return words


def _median(prices: list[int]) -> int | None:
    """The middle asking price in whole pence (half-up, so it stays an integer)."""
    if not prices:
        return None
    value = Decimal(str(median(prices)))
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


__all__ = [
    "ACTIVE_ONLY_NOTICE",
    "BRAND_WORDS",
    "BROWSE_FILTER",
    "BROWSE_SEARCH_PATH",
    "DEFAULT_LIMIT",
    "DEFAULT_QUERY_WORDS",
    "GENERIC_BRANDS",
    "MAX_LIMIT",
    "MAX_QUERY_CHARS",
    "MAX_QUERY_WORDS",
    "SOLD_SEARCH_BASE",
    "ActiveComp",
    "CompsSnapshot",
    "active_comps",
    "comp_query",
    "keywords_for",
    "normalise_query",
    "sold_comps_url",
]
