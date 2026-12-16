"""Stale stock end & recreate — withdraw a live offer, then republish the **same** offer.

eBay sorts search results by "newly listed", so a listing unsold for weeks drifts down the
results pages. The fix that keeps every review, photo and aspect intact is to withdraw the offer
and publish it again: new ``listingId``, fresh "listed" timestamp, same offer id, same SKU, same
Inventory Item.

One item, at most three eBay calls::

    Stage 1  POST /offer/{offerId}/withdraw        1 call   (skipped when resuming)
    Stage 2  PUT  /offer/{offerId}                 1 call   (skipped when the price is unchanged)
    Stage 3  POST /bulk_publish_offer              1 call   amortised at ⌈N/25⌉
    Stage 4  Promoted Listings (optional)          ⌈promoted/25⌉, never fatal

and the estimate is **0 calls**: :func:`plan_refresh` is the single definition of that maths,
and :func:`refresh_listings` executes exactly the plan it produced. Both share the ad guardrail
(:func:`app.services.ebay.publisher.ad_guardrail`) and the chunk arithmetic
(:mod:`app.services.ebay.chunking`) with the publisher, so the number the button shows and the
number the meter records cannot drift apart.

The order is not a preference, it is the one eBay accepts: ``PUT /offer/{offerId}`` is refused
while the offer is published (a live listing's price moves through ``bulkUpdatePriceQuantity``),
and ``bulk_publish_offer`` needs an unpublished offer. The refresh is repricing a listing that is
*about to be relisted*, so the offer must be withdrawn first. The only way Stage 2 runs without a
Stage 1 is a **resume** (see below).

**Crash safety.** Every stage boundary commits before the next stage starts, so the row on disk
always describes where eBay actually is:

* after Stage 1 the listing row is ``CREATED`` with no ``ebay_listing_id`` (the dead id moved to
  ``products.previous_listing_id``) and the ad state is cleared — a crash here leaves a product
  whose next refresh skips the withdraw;
* after Stage 2 the new price is stored only once eBay accepted the ``PUT``;
* after Stage 3 the row is ``PUBLISHED`` with the new listing id and ``refreshed_at`` /
  ``refresh_count`` advanced.

A failure *after* the withdraw is recorded as ``ENDED`` (the eBay listing is gone, and saying
"published" would be a lie the next sync has to unlearn). The offer id is kept, so the product is
**resumable**: :func:`plan_refresh` recognises ``listing.offer_status == CREATED`` +
``ebay_offer_id`` on a ``PUBLISHED`` *or* ``ENDED`` product and plans Stage 2/3 only.
:func:`app.services.inventory_service.refresh_pending` exposes the same test to the UI, which
shows those rows as ``refresh_pending`` so they are one click from being finished.

**Stale targeting.** The stale clock is ``COALESCE(products.refreshed_at, products.published_at)``
(``inventory_service.stale_since``). ``stale_days`` auto-targets ``LIVE`` rows only — ended or
out-of-stock rows are not stock a refresh would act on. Explicit ``product_ids`` may name a
resumable ``ENDED`` row (that is how a failed republish is completed). The batch cap is
:data:`MAX_REFRESH_ITEMS`; stale auto-targeting takes the stalest rows up to the cap and reports
the rest in ``overflow``.

**Markdown and the margin floor.** ``markdown_pct`` is optional: the new price is
``discounted_price_cents(price, markdown_pct)`` pulled back up to
``minimum_price_for_margin(min_margin_pct)`` when the floor is higher, and the ``PUT`` is
skipped entirely when the price would not change. A price that is *already* below the floor is
never raised: the markdown is skipped, the row is flagged ``BELOW_FLOOR`` and the listing is
still relisted at its current price.

**The floor only exists to clamp a markdown.** ``min_margin_pct`` is optional (``None`` = no
floor) and is read **only** when ``markdown_pct > 0``: recreating a listing at today's price
never prices a floor, never asks for a purchase cost and never emits ``NO_COST``. ``NO_COST`` is
therefore reserved for the one case where it bites — a markdown with a margin floor on a product
whose ``cost_cents`` is ``NULL`` (``NULL`` is not zero: the floor cannot be priced). ``NO_PRICE``
is unconditional: a listing with no price cannot be relisted at any price.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError, ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import AdStatus, OfferStatus, ProductStatus, StatusActor
from app.models.dispatch import DispatchUnit
from app.models.ebay import ProductListing
from app.models.product import Product
from app.services import approval_service, inventory_service, pricing
from app.services.ebay import chunking, mapper, marketing, offers, publisher
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayError, MarketingScopeMissingError

logger = get_logger("inventory.refresh")

#: The batch cap: one refresh request touches at most this many listings (mirrors eBay's own
#: 25-per-bulk-call limit and keeps the worst-case synchronous latency bounded).
MAX_REFRESH_ITEMS: Final = 25

#: Why a product is not refreshed (0 eBay calls were spent on it).
CODE_NOT_FOUND: Final = "NOT_FOUND"
CODE_STATUS_LOCKED: Final = "STATUS_LOCKED"
CODE_PUBLISH_IN_FLIGHT: Final = "PUBLISH_IN_FLIGHT"
CODE_NO_OFFER: Final = "NO_OFFER"
CODE_SOLD: Final = "SOLD"
CODE_ALREADY_ENDED: Final = "ALREADY_ENDED"
CODE_OUT_OF_STOCK: Final = "OUT_OF_STOCK"
CODE_OPEN_ORDER: Final = "OPEN_ORDER"
CODE_NO_COST: Final = "NO_COST"
CODE_NO_PRICE: Final = "NO_PRICE"

#: A warning, not a skip: the price is already under the margin floor that was priced for this
#: markdown, so no markdown is applied and no ``PUT`` is sent — the listing is relisted at its
#: current price.
WARN_BELOW_FLOOR: Final = "BELOW_FLOOR"

#: Per-item failure codes (the withdraw / republish stages ran and eBay refused).
ERROR_WITHDRAW_FAILED: Final = "WITHDRAW_FAILED"
ERROR_UPDATE_FAILED: Final = "UPDATE_FAILED"
ERROR_PUBLISH_FAILED: Final = "PUBLISH_FAILED"

#: Row outcomes of one refresh request.
RefreshRowOutcome = Literal["REFRESHED", "SKIPPED", "FAILED"]


# --------------------------------------------------------------------------- #
# Plan shapes (the 0-call estimate)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class RefreshItemPlan:
    """One product in a refresh plan: what would happen to it and why.

    Every requested (or stale-selected) product gets one of these — the skipped ones too — so the
    estimate dialog can show the full picture before a single call is spent.
    """

    product_id: int
    sku_code: str
    title: str | None
    eligible: bool
    code: str | None = None
    message: str | None = None
    stale_days: int | None = None
    current_price_cents: int | None = None
    price_cents: int | None = None
    floor_price_cents: int | None = None
    below_floor: bool = False
    needs_withdraw: bool = False
    needs_update: bool = False

    @property
    def calls(self) -> int:
        """Withdraw + update calls attributable to this item (the publish call is pooled)."""
        return int(self.needs_withdraw) + int(self.needs_update)

    @property
    def warnings(self) -> tuple[str, ...]:
        return (WARN_BELOW_FLOOR,) if self.below_floor else ()


@dataclass(frozen=True, slots=True)
class RefreshTarget:
    """An eligible item, with the ORM rows the executor will mutate."""

    product: Product
    listing: ProductListing
    offer_id: str
    needs_withdraw: bool
    needs_update: bool
    price_cents: int
    current_price_cents: int
    floor_price_cents: int | None
    below_floor: bool

    @property
    def product_id(self) -> int:
        return int(self.product.id)


@dataclass(frozen=True, slots=True)
class RefreshPlan:
    """The whole estimate: per-item plans plus the exact call arithmetic."""

    marketplace_id: str
    markdown_pct: float = 0.0
    #: ``None`` = no floor was asked for; echoed as submitted (clamped), even when unused.
    min_margin_pct: float | None = None
    stale_days: int | None = None
    items: tuple[RefreshItemPlan, ...] = ()
    targets: tuple[RefreshTarget, ...] = ()
    withdraw_calls: int = 0
    update_calls: int = 0
    publish_calls: int = 0
    ad_calls: int = 0
    chunk_size: int = chunking.DEFAULT_CHUNK_SIZE
    #: Stale items beyond the batch cap that this run will not touch (0 for explicit ids).
    overflow: int = 0
    #: Why the ad stage would do nothing (``DISABLED`` / ``NOT_LINKED`` / ``SCOPE_MISSING``).
    ad_reason: str | None = None

    @property
    def ebay_calls(self) -> int:
        """``withdraw + update + ⌈N/25⌉ publish + ad`` — the number the button shows."""
        return self.withdraw_calls + self.update_calls + self.publish_calls + self.ad_calls

    @property
    def eligible(self) -> int:
        return len(self.targets)

    @property
    def skipped(self) -> int:
        return sum(1 for item in self.items if not item.eligible)


# --------------------------------------------------------------------------- #
# Result shapes (one executed refresh)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class RefreshRow:
    """What happened to one product in an executed refresh."""

    product_id: int
    sku_code: str
    title: str | None
    outcome: RefreshRowOutcome
    code: str | None = None
    message: str | None = None
    stale_days: int | None = None
    current_price_cents: int | None = None
    price_cents: int | None = None
    floor_price_cents: int | None = None
    below_floor: bool = False
    previous_listing_id: str | None = None
    listing_id: str | None = None
    refreshed_at: datetime | None = None
    refresh_count: int | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    """The per-row verdicts of one refresh request plus the calls it spent."""

    marketplace_id: str
    markdown_pct: float = 0.0
    min_margin_pct: float | None = None
    stale_days: int | None = None
    rows: tuple[RefreshRow, ...] = ()
    ebay_calls: int = 0
    refreshed: int = 0
    skipped: int = 0
    failed: int = 0
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime = field(default_factory=utcnow)
    #: The non-fatal Promoted Listings stage verdict (``None`` when no item was promotable).
    ad_summary: dict[str, Any] | None = None


# --------------------------------------------------------------------------- #
# Planning (0 eBay calls)
# --------------------------------------------------------------------------- #
def plan_refresh(
    db: Session,
    *,
    product_ids: Sequence[int] | None = None,
    stale_days: int | None = None,
    markdown_pct: float = 0.0,
    min_margin_pct: float | None = None,
    settings: Settings | None = None,
    client: EbayClient | None = None,
) -> RefreshPlan:
    """Decide what a refresh would touch, in what order, and how many calls it costs.

    **Zero eBay calls.** ``client`` is accepted only so the ad guardrail can read
    ``has_marketing_scope`` from a token exchange that already happened; no method on it is
    called here. The estimate endpoint and :func:`refresh_listings` both go through this
    function, so the number shown and the number spent have one definition.

    Explicit ``product_ids`` are capped at :data:`MAX_REFRESH_ITEMS` (a 422). With ``stale_days``
    instead, every ``LIVE`` listing at least that old is a candidate, stalest first, and the
    first :data:`MAX_REFRESH_ITEMS` become the plan; the remainder is reported as ``overflow``.
    """
    resolved = settings or get_settings()
    marketplace_id = resolved.ebay_marketplace_id
    ids = _requested_ids(product_ids)
    if not ids and stale_days is None:
        raise ValidationAppError(
            "Select products to refresh, or set stale_days for stale stock.",
            code="NO_REFRESH_TARGETS",
        )
    if len(ids) > MAX_REFRESH_ITEMS:
        raise ValidationAppError(
            f"Refresh at most {MAX_REFRESH_ITEMS} listings in one request.",
            code="TOO_MANY_REFRESH_ITEMS",
            details={"max": MAX_REFRESH_ITEMS, "requested": len(ids)},
        )
    if stale_days is not None and int(stale_days) < 1:
        raise ValidationAppError(
            "stale_days must be at least 1.",
            code="INVALID_STALE_DAYS",
            details={"stale_days": stale_days},
        )

    markdown = _clamped_percent(markdown_pct, pricing.MARKDOWN_MAX_PERCENT)
    # The floor is optional: ``None`` means "no floor" and only a markdown ever reads it.
    margin_floor_pct = (
        None
        if min_margin_pct is None
        else _clamped_percent(min_margin_pct, pricing.TARGET_MARGIN_MAX_PERCENT)
    )
    defaults = pricing.margin_defaults(db)
    default_preset = pricing.default_preset_name(db)
    chunk_size = chunking.resolve_chunk_size(resolved)
    now = utcnow()

    rows: list[inventory_service.InventoryRow | None]
    overflow = 0
    if ids:
        rows = [_row_for(db, product_id, marketplace_id) for product_id in ids]
    else:
        stale_rows = [
            row
            for row in inventory_service.scan_rows(db, marketplace_id)
            if row.state == inventory_service.STATE_LIVE
            and (age := inventory_service.stale_age_days(row, now=now)) is not None
            and age >= int(stale_days or 0)
        ]
        stale_rows.sort(key=inventory_service.stale_sort_key)
        selected = stale_rows[:MAX_REFRESH_ITEMS]
        overflow = max(0, len(stale_rows) - len(selected))
        rows = list(selected)

    present = [row for row in rows if row is not None]
    open_orders = _open_order_product_ids(db, [int(row.product.id) for row in present])
    in_flight = publisher.active_run_overlaps(db, [int(row.product.id) for row in present])

    items: list[RefreshItemPlan] = []
    targets: list[RefreshTarget] = []
    for index, row in enumerate(rows):
        product_id = ids[index] if ids else int(row.product.id) if row is not None else 0
        item, target = _evaluate(
            row,
            product_id=product_id,
            now=now,
            markdown_pct=markdown,
            min_margin_pct=margin_floor_pct,
            defaults=defaults,
            default_preset=default_preset,
            open_orders=open_orders,
            in_flight=in_flight,
        )
        items.append(item)
        if target is not None:
            targets.append(target)

    ad_products = [target.product for target in targets]
    account_default = defaults["ad_rate_percent"]
    promotable = any(
        pricing.effective_ad_rate_pct(product.ad_rate_pct, account_default) is not None
        for product in ad_products
    )
    ad_reason = publisher.ad_guardrail(db, resolved, client) if promotable else None
    ad_calls = publisher.planned_ad_calls(
        db, ad_products, resolved, chunk_size=chunk_size, client=client
    )
    return RefreshPlan(
        marketplace_id=marketplace_id,
        markdown_pct=markdown,
        min_margin_pct=margin_floor_pct,
        stale_days=None if stale_days is None else int(stale_days),
        items=tuple(items),
        targets=tuple(targets),
        withdraw_calls=sum(1 for target in targets if target.needs_withdraw),
        update_calls=sum(1 for target in targets if target.needs_update),
        publish_calls=chunking.chunk_count(len(targets), chunk_size),
        ad_calls=ad_calls,
        chunk_size=chunk_size,
        overflow=overflow,
        ad_reason=ad_reason,
    )


def _requested_ids(product_ids: Sequence[int] | None) -> list[int]:
    """The explicit ids, de-duplicated, in the order the caller named them."""
    return list(dict.fromkeys(int(pid) for pid in (product_ids or [])))


def _row_for(
    db: Session, product_id: int, marketplace_id: str
) -> inventory_service.InventoryRow | None:
    """One product's inventory row, or ``None`` when it does not exist (or is archived)."""
    product = db.get(Product, int(product_id))
    if product is None or product.status is ProductStatus.ARCHIVED:
        return None
    listings = list(
        db.scalars(
            select(ProductListing)
            .where(ProductListing.product_id == product.id)
            .order_by(ProductListing.id.desc())
        )
    )
    return inventory_service.InventoryRow(
        product=product,
        listing=inventory_service.best_listing(listings, marketplace_id),
    )


def _open_order_product_ids(db: Session, product_ids: Sequence[int]) -> set[int]:
    """Products with an unpicked dispatch unit: a refresh must not end a parcel still to ship."""
    if not product_ids:
        return set()
    rows = db.scalars(
        select(DispatchUnit.product_id).where(
            DispatchUnit.product_id.in_(list(product_ids)),
            DispatchUnit.picked_at.is_(None),
        )
    )
    return {int(product_id) for product_id in rows}


def _clamped_percent(value: Any, ceiling: float) -> float:
    """A 0…``ceiling`` percentage, rounded to two decimals (hand-edited input is untrusted)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    return round(min(max(number, 0.0), float(ceiling)), 2)


def _evaluate(
    row: inventory_service.InventoryRow | None,
    *,
    product_id: int,
    now: datetime,
    markdown_pct: float,
    min_margin_pct: float | None,
    defaults: dict[str, Any],
    default_preset: str,
    open_orders: set[int],
    in_flight: dict[int, int],
) -> tuple[RefreshItemPlan, RefreshTarget | None]:
    """Run the guardrails for one candidate and price it (0 calls)."""
    if row is None:
        return (
            RefreshItemPlan(
                product_id=product_id,
                sku_code="",
                title=None,
                eligible=False,
                code=CODE_NOT_FOUND,
                message=f"Product {product_id} does not exist.",
            ),
            None,
        )

    product = row.product
    listing = row.listing
    stale = inventory_service.stale_age_days(row, now=now)
    current_price = product.price_cents
    resumable = inventory_service.refresh_pending(product, listing)

    def skip(code: str, message: str) -> tuple[RefreshItemPlan, RefreshTarget | None]:
        return (
            RefreshItemPlan(
                product_id=int(product.id),
                sku_code=product.sku_code,
                title=product.title,
                eligible=False,
                code=code,
                message=message,
                stale_days=stale,
                current_price_cents=current_price,
            ),
            None,
        )

    # 1. Status: a live product moves; an ENDED one is allowed *only* as a resume.
    if not resumable and product.status is not ProductStatus.PUBLISHED:
        if product.status is ProductStatus.SOLD:
            return skip(CODE_SOLD, "This item sold, so its listing cannot be refreshed.")
        if product.status is ProductStatus.ENDED:
            return skip(CODE_ALREADY_ENDED, "This listing has already ended.")
        return skip(CODE_STATUS_LOCKED, f"{product.status.value} products cannot be refreshed.")
    # 2. An active publish run owns this product; two writers would fight over the offer.
    run_id = in_flight.get(int(product.id))
    if run_id is not None:
        return skip(CODE_PUBLISH_IN_FLIGHT, f"Already queued in active publish run #{run_id}.")
    # 3. The offer is the thing being withdrawn and republished — without it there is nothing.
    offer_id = row.offer_id
    if listing is None or not offer_id:
        return skip(CODE_NO_OFFER, "This product has no eBay offer to refresh.")
    if listing.offer_status is OfferStatus.SOLD:
        return skip(CODE_SOLD, "This item sold, so its listing cannot be refreshed.")
    if not resumable and listing.offer_status is OfferStatus.ENDED:
        return skip(CODE_ALREADY_ENDED, "This listing has already ended.")
    if not resumable and listing.offer_status is not OfferStatus.PUBLISHED:
        return skip(
            CODE_STATUS_LOCKED,
            f"An offer in status {listing.offer_status.value} cannot be refreshed.",
        )
    # 4. Sold-out stock has nothing to relist; restock it first.
    if row.quantity <= 0:
        return skip(CODE_OUT_OF_STOCK, "This listing is out of stock; restock it first.")
    # 5. An unpicked order is still owed to a buyer — ending the listing would strand it.
    if int(product.id) in open_orders:
        return skip(
            CODE_OPEN_ORDER,
            "This item is on the pick list (an open order), so it cannot be refreshed.",
        )
    # 6. A price is always needed — there is nothing to relist without one.
    if current_price is None or int(current_price) <= 0:
        return skip(CODE_NO_PRICE, "Set a price above zero before refreshing.")
    price_now = int(current_price)

    # 7. The margin floor only exists to clamp a markdown: recreating at today's price
    #    (``markdown_pct == 0``) or a markdown with no floor (``min_margin_pct is None``) never
    #    needs a purchase cost, so a listing without one refreshes in one click.
    floor: int | None = None
    if markdown_pct > 0 and min_margin_pct is not None:
        # NULL is not zero: a floor cannot be priced without a cost.
        if product.cost_cents is None:
            return skip(
                CODE_NO_COST,
                "Add a purchase cost, or clear the margin floor, to reprice with a markdown.",
            )
        floor = pricing.minimum_price_for_margin(
            min_margin_pct,
            cost_cents=product.cost_cents,
            postage_cost_cents=product.postage_cost_cents,
            postage_preset=product.postage_preset or default_preset,
            ad_rate_pct=product.ad_rate_pct,
            defaults=defaults,
        )
    below_floor = floor is not None and price_now < floor
    if below_floor:
        # Never raise a price that is already under the floor: relist at today's price.
        new_price = price_now
    elif markdown_pct > 0:
        new_price = pricing.discounted_price_cents(price_now, markdown_pct)
        if floor is not None:
            new_price = max(new_price, floor)
    else:
        new_price = price_now
    needs_update = new_price != price_now

    item = RefreshItemPlan(
        product_id=int(product.id),
        sku_code=product.sku_code,
        title=product.title,
        eligible=True,
        stale_days=stale,
        current_price_cents=price_now,
        price_cents=new_price,
        floor_price_cents=floor,
        below_floor=below_floor,
        needs_withdraw=not resumable,
        needs_update=needs_update,
    )
    target = RefreshTarget(
        product=product,
        listing=listing,
        offer_id=offer_id,
        needs_withdraw=not resumable,
        needs_update=needs_update,
        price_cents=new_price,
        current_price_cents=price_now,
        floor_price_cents=floor,
        below_floor=below_floor,
    )
    return item, target


# --------------------------------------------------------------------------- #
# Execution (commits at every stage boundary)
# --------------------------------------------------------------------------- #
def refresh_listings(
    db: Session,
    *,
    client: EbayClient,
    product_ids: Sequence[int] | None = None,
    stale_days: int | None = None,
    markdown_pct: float = 0.0,
    min_margin_pct: float | None = None,
    settings: Settings | None = None,
) -> RefreshOutcome:
    """Withdraw → reprice (PUT) → republish, committing after each stage.

    One bad item never stops the batch: a refused withdraw leaves the listing live and records a
    ``FAILED`` row; a refused ``PUT`` or publish marks the product ``ENDED`` (the offer id is
    kept, so the row is resumable) and the next item carries on. The ad stage is never fatal.
    """
    resolved = settings or get_settings()
    started_at = utcnow()
    calls_before = client.tracker.api_calls
    plan = plan_refresh(
        db,
        product_ids=product_ids,
        stale_days=stale_days,
        markdown_pct=markdown_pct,
        min_margin_pct=min_margin_pct,
        settings=resolved,
        client=client,
    )

    by_item = {item.product_id: item for item in plan.items}
    decided: dict[int, RefreshRow] = {}

    # ---- Stage 1: withdraw (one call per live target, skipped when resuming) ----
    withdrawn: list[RefreshTarget] = []
    for target in plan.targets:
        if not target.needs_withdraw:
            withdrawn.append(target)
            continue
        product = target.product
        listing = target.listing
        try:
            payload = offers.withdraw_offer(client, target.offer_id)
        except EbayError as exc:
            logger.warning(
                "Refresh: withdraw of offer %s for %s failed: %s",
                target.offer_id,
                product.sku_code,
                exc.message,
            )
            decided[target.product_id] = _row_for_target(
                by_item[target.product_id],
                target,
                outcome="FAILED",
                code=ERROR_WITHDRAW_FAILED,
                message=exc.message,
            )
            continue

        now = utcnow()
        previous = (
            str(payload.get("listingId") or "").strip()
            or str(listing.ebay_listing_id or "").strip()
            or str(product.ebay_listing_id or "").strip()
        )
        if previous:
            product.previous_listing_id = previous
        product.ebay_listing_id = None
        product.updated_at = now
        listing.offer_status = OfferStatus.CREATED
        listing.ebay_listing_id = None
        # The listing behind any live ad is gone: clear the ad state so a skipped or failed
        # Stage 4 can never leave a stale ACTIVE badge pointing at a dead listing.
        if listing.ad_id or listing.ad_status in (AdStatus.ACTIVE, AdStatus.PAUSED):
            listing.ad_id = None
            listing.ad_status = AdStatus.ENDED
        listing.updated_at = now
        db.commit()
        withdrawn.append(target)

    # ---- Stage 2: PUT the offer with the new price (only when it changed) ----
    policies: mapper.ResolvedPolicies | None = None
    policies_error: AppError | None = None
    try:
        policies = mapper.resolve_policies(db, resolved)
    except AppError as exc:
        policies_error = exc

    priced: list[RefreshTarget] = []
    for target in withdrawn:
        if not target.needs_update:
            priced.append(target)
            continue
        product = target.product
        listing = target.listing
        if policies is None:
            message = (
                policies_error.message
                if policies_error is not None
                else "Listing policies are not configured."
            )
            code = (
                policies_error.code
                if policies_error is not None
                else mapper.POLICIES_UNRESOLVED_CODE
            )
            decided[target.product_id] = _fail_target(
                db, by_item[target.product_id], target, code=code, message=message
            )
            continue
        try:
            body = mapper.build_offer_payload(
                product,
                mapper.policies_for_product(db, product, policies),
                settings=resolved,
                price_cents=target.price_cents,
            )
            offers.update_offer(client, target.offer_id, body)
        except AppError as exc:
            decided[target.product_id] = _fail_target(
                db, by_item[target.product_id], target, code=exc.code, message=exc.message
            )
            continue
        except EbayError as exc:
            logger.warning(
                "Refresh: offer %s for %s was not updated: %s",
                target.offer_id,
                product.sku_code,
                exc.message,
            )
            decided[target.product_id] = _fail_target(
                db,
                by_item[target.product_id],
                target,
                code=ERROR_UPDATE_FAILED,
                message=exc.message,
            )
            continue

        # eBay accepted the new price: only now is it safe to store it.
        now = utcnow()
        product.price_cents = target.price_cents
        product.updated_at = now
        listing.price_cents = target.price_cents
        listing.updated_at = now
        db.commit()
        priced.append(target)

    # ---- Stage 3: publish (one bulk call per ≤25 offers) ----
    refreshed: list[RefreshTarget] = []
    results: dict[str, Any] = {}
    if priced:
        try:
            responses = offers.bulk_publish_offer(
                client,
                [target.offer_id for target in priced],
                chunk_size=plan.chunk_size,
            )
        except EbayError as exc:
            logger.warning(
                "Refresh: bulk publish of %s offers failed: %s", len(priced), exc.message
            )
            for target in priced:
                decided[target.product_id] = _fail_target(
                    db,
                    by_item[target.product_id],
                    target,
                    code=ERROR_PUBLISH_FAILED,
                    message=exc.message,
                )
        else:
            results = publisher.index_results(responses)

    for target in priced:
        if target.product_id in decided:
            continue
        product = target.product
        listing = target.listing
        result = results.get(target.offer_id)
        ok = result is not None and bool(getattr(result, "ok", False))
        listing_id = (result.listing_id or "").strip() if ok and result is not None else ""
        if not ok or not listing_id:
            code = (
                publisher.ERROR_MISSING_LISTING_ID if ok else ERROR_PUBLISH_FAILED
            )
            decided[target.product_id] = _fail_target(
                db,
                by_item[target.product_id],
                target,
                code=code,
                message=_failure_message(result),
            )
            continue

        now = utcnow()
        previous = str(product.previous_listing_id or "").strip()
        product.ebay_listing_id = listing_id
        product.ebay_marketplace_id = resolved.ebay_marketplace_id
        product.published_at = now
        product.refreshed_at = now
        product.refresh_count = int(product.refresh_count or 0) + 1
        product.updated_at = now
        listing.offer_status = OfferStatus.PUBLISHED
        listing.ebay_listing_id = listing_id
        listing.listed_at = now
        listing.last_synced_at = now
        listing.last_sync_error = None
        listing.updated_at = now
        if product.status is not ProductStatus.PUBLISHED:
            approval_service.record_status(
                db,
                product,
                ProductStatus.PUBLISHED,
                reason=(
                    f"Refreshed as eBay listing {listing_id}"
                    + (f" (replacing {previous})" if previous else "")
                ),
                actor=StatusActor.SYSTEM,
            )
        db.commit()
        refreshed.append(target)
        decided[target.product_id] = _row_for_target(
            by_item[target.product_id],
            target,
            outcome="REFRESHED",
            listing_id=listing_id,
            previous_listing_id=previous or None,
            refreshed_at=now,
            refresh_count=int(product.refresh_count),
        )

    # ---- Stage 4: Promoted Listings (non-fatal, optional) ----
    ad_summary = _apply_ads(db, resolved, client, refreshed, chunk_size=plan.chunk_size)

    rows: list[RefreshRow] = []
    for item in plan.items:
        done = decided.get(item.product_id)
        if done is None:
            done = RefreshRow(
                product_id=item.product_id,
                sku_code=item.sku_code,
                title=item.title,
                outcome="SKIPPED",
                code=item.code,
                message=item.message,
                stale_days=item.stale_days,
                current_price_cents=item.current_price_cents,
                price_cents=item.price_cents,
                floor_price_cents=item.floor_price_cents,
                below_floor=item.below_floor,
                warnings=item.warnings,
            )
        rows.append(done)

    db.commit()
    outcome = RefreshOutcome(
        marketplace_id=plan.marketplace_id,
        markdown_pct=plan.markdown_pct,
        min_margin_pct=plan.min_margin_pct,
        stale_days=plan.stale_days,
        rows=tuple(rows),
        ebay_calls=client.tracker.api_calls - calls_before,
        refreshed=sum(1 for row in rows if row.outcome == "REFRESHED"),
        skipped=sum(1 for row in rows if row.outcome == "SKIPPED"),
        failed=sum(1 for row in rows if row.outcome == "FAILED"),
        started_at=started_at,
        finished_at=utcnow(),
        ad_summary=ad_summary,
    )
    logger.info(
        "Stock refresh finished: %s refreshed, %s skipped, %s failed (%s eBay calls)",
        outcome.refreshed,
        outcome.skipped,
        outcome.failed,
        outcome.ebay_calls,
    )
    return outcome


def _row_for_target(
    item: RefreshItemPlan,
    target: RefreshTarget,
    *,
    outcome: RefreshRowOutcome,
    code: str | None = None,
    message: str | None = None,
    listing_id: str | None = None,
    previous_listing_id: str | None = None,
    refreshed_at: datetime | None = None,
    refresh_count: int | None = None,
) -> RefreshRow:
    """One target's result row, carrying the plan's price/floor context alongside the verdict."""
    return RefreshRow(
        product_id=item.product_id,
        sku_code=item.sku_code,
        title=item.title,
        outcome=outcome,
        code=code,
        message=message,
        stale_days=item.stale_days,
        current_price_cents=item.current_price_cents,
        price_cents=target.price_cents,
        floor_price_cents=item.floor_price_cents,
        below_floor=item.below_floor,
        previous_listing_id=previous_listing_id,
        listing_id=listing_id,
        refreshed_at=refreshed_at,
        refresh_count=refresh_count,
        warnings=item.warnings,
    )


def _fail_target(
    db: Session,
    item: RefreshItemPlan,
    target: RefreshTarget,
    *,
    code: str,
    message: str,
) -> RefreshRow:
    """Mark a post-withdraw failure on the rows and return the ``FAILED`` result row."""
    _fail_after_withdraw(db, target.product, target.listing, message)
    return _row_for_target(item, target, outcome="FAILED", code=code, message=message)


def _failure_message(result: Any) -> str:
    """eBay's own wording for a refused publish, falling back to a plain sentence."""
    if result is None:
        return "eBay did not return a result for this offer."
    for error in getattr(result, "errors", ()) or ():
        text = str(error.get("message") or "").strip()
        if text:
            return text
    return "eBay rejected the republish."


def _fail_after_withdraw(
    db: Session, product: Product, listing: ProductListing, message: str
) -> None:
    """Record the post-withdraw failure: product ``ENDED``, offer kept, reason on the listing.

    The withdraw already happened (or the row was resuming), so the eBay listing is gone and the
    product cannot stay ``PUBLISHED``. The offer id is deliberately kept and the listing row
    stays ``CREATED``: that pair is exactly what :func:`plan_refresh` recognises as resumable,
    so the next attempt finishes at Stage 2 with no withdraw call. Commits, so a crash right
    after still leaves the row truthful.
    """
    now = utcnow()
    reason = f"Refresh withdrew the listing but did not republish it: {message}"
    if product.status is not ProductStatus.ENDED:
        approval_service.record_status(
            db,
            product,
            ProductStatus.ENDED,
            reason=reason[:500],
            actor=StatusActor.SYSTEM,
        )
        product.ended_at = now
    listing.last_sync_error = message[:500]
    listing.last_synced_at = now
    listing.updated_at = now
    product.updated_at = now
    db.commit()


def _apply_ads(
    db: Session,
    settings: Settings,
    client: EbayClient,
    targets: Sequence[RefreshTarget],
    *,
    chunk_size: int,
) -> dict[str, Any] | None:
    """Promoted Listings after a republish — **never fatal** to a refresh.

    The listings are live by the time this runs, so every failure is recorded in the returned
    summary and no row is failed. Mirrors ``publisher._stage_adverts``: plan at the stored rates,
    read the one shared guardrail, create ads by inventory reference (the SKU survives a refresh,
    which is why the same call re-attaches the ad to the new listing id).
    """
    if not targets:
        return None
    try:
        products = [target.product for target in targets]
        plan = marketing.plan_ads(products, defaults=pricing.margin_defaults(db))
        if not plan.ads:
            return None
        reason = publisher.ad_guardrail(db, settings, client)
        if reason is not None:
            return {"status": "SKIPPED", "reason": reason, "planned": len(plan.ads), "promoted": 0}
        document = marketing.promoted_listings(db)
        campaign_id = marketing.campaign_id_for(document, settings.ebay_marketplace_id)
        responses = marketing.create_ads(client, campaign_id, plan.ads, chunk_size=chunk_size)
        results = publisher.index_results(responses)
        by_product = {target.product.id: target for target in targets}
        promoted: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for ad in plan.ads:
            result = results.get(ad.sku_code)
            if result is not None and result.ok:
                ad_id = (result.ad_id or "").strip() or None
                listed = by_product.get(ad.product_id)
                listing = listed.listing if listed is not None else None
                if listing is not None:
                    listing.ad_id = ad_id or listing.ad_id
                    listing.ad_rate_pct = ad.rate_pct
                    listing.ad_status = AdStatus.ACTIVE
                    listing.updated_at = utcnow()
                promoted.append(
                    {
                        "product_id": ad.product_id,
                        "sku_code": ad.sku_code,
                        "ad_id": ad_id,
                        "ad_rate_pct": ad.rate_pct,
                    }
                )
            else:
                failed.append(
                    {
                        "product_id": ad.product_id,
                        "sku_code": ad.sku_code,
                        "errors": [dict(error) for error in (result.errors if result else ())],
                    }
                )
        if not promoted and failed:
            status = "FAILED"
        elif failed:
            status = "PARTIAL"
        else:
            status = "COMPLETED"
        db.commit()
        return {
            "status": status,
            "campaign_id": campaign_id,
            "planned": len(plan.ads),
            "promoted": len(promoted),
            "failed": len(failed),
            "results": promoted + failed,
        }
    except MarketingScopeMissingError:
        logger.warning(
            "Stock refresh: Promoted Listings skipped — %s", marketing.REASON_SCOPE_MISSING
        )
        return {"status": "SKIPPED", "reason": marketing.REASON_SCOPE_MISSING}
    except Exception as exc:  # noqa: BLE001 - ads are never allowed to fail a refresh
        logger.warning("Stock refresh: Promoted Listings stage failed: %s", exc)
        return {"status": "ERROR", "message": str(exc)[:300]}


__all__ = [
    "CODE_ALREADY_ENDED",
    "CODE_NOT_FOUND",
    "CODE_NO_COST",
    "CODE_NO_OFFER",
    "CODE_NO_PRICE",
    "CODE_OPEN_ORDER",
    "CODE_OUT_OF_STOCK",
    "CODE_PUBLISH_IN_FLIGHT",
    "CODE_SOLD",
    "CODE_STATUS_LOCKED",
    "ERROR_PUBLISH_FAILED",
    "ERROR_UPDATE_FAILED",
    "ERROR_WITHDRAW_FAILED",
    "MAX_REFRESH_ITEMS",
    "WARN_BELOW_FLOOR",
    "RefreshItemPlan",
    "RefreshOutcome",
    "RefreshPlan",
    "RefreshRow",
    "RefreshRowOutcome",
    "RefreshTarget",
    "plan_refresh",
    "refresh_listings",
]

