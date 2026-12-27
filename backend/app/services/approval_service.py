"""Approval rules — the single gate between a ``DRAFT`` and an ``APPROVED`` listing.

PLAN.md §4.4 defines the contract, and two details are load-bearing:

* **`storage_bin` and `product_code` never block approval** (plan decision A3). They stay
  editable before *and* after publishing, so a half-finished shelf label must not stop an
  item going live. They are still patchable in any status.
* **Every failure is a field map, not a sentence.** ``422`` carries
  ``details.fields = {"price_cents": "Set a price before approving."}`` so the review form
  can highlight exactly the inputs that need attention instead of showing one generic blob.

The category check is deliberately soft: it verifies ``category_id`` against
``ebay_categories`` *only when that cache has rows for the configured marketplace*. Before
Step 6's taxonomy sync the table is empty, and Step 5 has to work standalone — so a non-empty
id is accepted then and re-verified (against a real tree) once the cache exists. When the cache
*does* know the id, it must be a **leaf**: eBay creates an offer for a parent category but
refuses to *publish* it, and that failure lands on the last stage after the offer exists.

Item specifics follow the same shape of rule: the requirements come from the cached aspects of
the picked leaf category (``ebay_category_aspects``), and an unwarmed cache means "nothing to
enforce" rather than a block — so a draft stays approvable while eBay is unreachable.

Three checks were added after run 9 lost seven of eight items at eBay with failures a local
check could have caught first — and each keeps that same "no cache, no check" leniency:

* the **condition** must be one the leaf category publishes (``ebay_category_conditions``, the
  durable half of the Sell Metadata cache — ``25021``);
* item specifics carry **typed values**: a ``NUMBER`` aspect needs a number, no value may exceed
  eBay's 65-character ceiling, and ``MULTI`` strings are judged after splitting (``25002``);
* the **return policy** a category-root rule selects must be 30-day / seller-paid for a P&A
  listing (``25123``, see :func:`check_return_policy`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.exceptions import ConflictError, ValidationAppError
from app.db.base import utcnow
from app.db.enums import EbayPolicyType, PhotoStatus, ProductStatus, StatusActor
from app.models.ebay import EbayCategory, EbayPolicy
from app.models.product import Product, ProductStatusHistory
from app.schemas.product import TITLE_MAX_CHARS
from app.services import listing_rules, listing_service, settings_service
from app.services.ebay import mapper, metadata, taxonomy

#: The single error code the review UI keys on to render inline field errors.
APPROVAL_ERROR_CODE: Final = "APPROVAL_VALIDATION_FAILED"

#: Photo states that count as "the listing has an image".
LISTING_PHOTO_STATUSES: Final = (PhotoStatus.INGESTED, PhotoStatus.UPLOADED)

#: Messages are shown verbatim under each field, so they are short and actionable.
MSG_TITLE_MISSING: Final = "A title is required."
MSG_TITLE_TOO_LONG: Final = f"Keep the title to {TITLE_MAX_CHARS} characters or fewer."
MSG_PRICE_MISSING: Final = "Set a price before approving."
MSG_PRICE_NOT_POSITIVE: Final = "The price must be greater than zero."
MSG_CONDITION_MISSING: Final = "Choose a condition."
MSG_CATEGORY_MISSING: Final = "Choose an eBay category."
MSG_CATEGORY_UNKNOWN: Final = "That category id is not in the cached eBay category tree."
MSG_CATEGORY_NOT_LEAF: Final = (
    "That category has sub-categories; choose the most specific (leaf) category."
)
MSG_PHOTOS_MISSING: Final = "Keep at least one photo in the listing."
MSG_SPECIFICS_REQUIRED: Final = (
    "eBay requires these item specifics for this category: {names}."
)
MSG_SPECIFICS_SELECTION: Final = "{name} must be one of: {allowed}."
MSG_SPECIFICS_NUMBER: Final = "{name} must be a number."
MSG_SPECIFICS_TOO_LONG: Final = "{name} values must be {limit} characters or fewer."
MSG_RETURN_POLICY_NOT_COMPLIANT: Final = (
    "eBay only accepts a 30-day, seller-paid return policy in this category (error 25123) and "
    "the configured policy {policy_id} is not one: {problems}."
)
MSG_RETURN_POLICY_SUGGESTION: Final = (
    " Compliant cached policies: {policy_ids}. Pick one under Settings → eBay → P&A return "
    "policy."
)

#: The inventory editor's code for an aspect-only rejection (the review queue uses
#: :data:`APPROVAL_ERROR_CODE`).
ASPECTS_INVALID_CODE: Final = "ASPECTS_INVALID"


@dataclass(frozen=True, slots=True)
class ApprovalOutcome:
    """The product after a transition plus the audit row it wrote."""

    product: Product
    history: ProductStatusHistory


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_for_approval(
    db: Session, product: Product, *, marketplace_id: str | None = None
) -> dict[str, str]:
    """Return ``{field: message}`` for everything blocking approval (empty means ready).

    Every rule runs even when an earlier one failed, so the operator sees the whole list in
    one pass instead of fixing fields one round trip at a time.
    """
    errors: dict[str, str] = {}

    title = (product.title or "").strip()
    if not title:
        errors["title"] = MSG_TITLE_MISSING
    elif len(title) > TITLE_MAX_CHARS:
        errors["title"] = MSG_TITLE_TOO_LONG

    if product.price_cents is None:
        errors["price_cents"] = MSG_PRICE_MISSING
    elif product.price_cents <= 0:
        errors["price_cents"] = MSG_PRICE_NOT_POSITIVE

    if not (product.condition_code or "").strip():
        errors["condition_code"] = MSG_CONDITION_MISSING
    else:
        condition_error = check_condition(db, product, marketplace_id=marketplace_id)
        if condition_error is not None:
            errors["condition_code"] = condition_error

    category_error = check_category(db, product, marketplace_id=marketplace_id)
    if category_error is not None:
        errors["category_id"] = category_error

    specifics_error = check_item_specifics(db, product)
    if specifics_error is not None:
        errors["item_specifics"] = specifics_error

    return_error = check_return_policy(db, product, marketplace_id=marketplace_id)
    if return_error is not None:
        errors["return_policy"] = return_error

    if listing_photo_count(db, product) < 1:
        errors["photos"] = MSG_PHOTOS_MISSING

    # Copy rules run last so they cannot hide a more fundamental missing field. They are the
    # same deterministic rules the generator enforces, applied here to whatever reached the row
    # (AI output, a manual patch, or an old draft written before a rule existed).
    copy_errors = listing_rules.listing_copy_errors(
        title=title,
        description=product.description or "",
        brand=product.brand,
        item_specifics=product.item_specifics,
        seo_rules=settings_service.seo_rules(db),
        notes=product.notes,
        product_code=product.product_code,
        category_name=product.category_name,
        require_product_code_footer=True,
    )
    for field, message in copy_errors.items():
        errors.setdefault(field, message)

    return errors


def check_item_specifics(
    db: Session,
    product: Product,
    *,
    changes: dict[str, Any] | None = None,
) -> str | None:
    """``None`` when the category's cached aspect rules are met, else the message to show.

    The rules come from ``ebay_category_aspects`` (:mod:`app.services.ebay.taxonomy`), which the
    review UI warms by calling ``GET /api/v1/ebay/categories/{id}/aspects`` when a leaf category
    is picked. **No cache means no check**: before any lookup — and for a category eBay publishes
    nothing for — the gate stays open, exactly like :func:`check_category` before the tree sync.
    That keeps a draft approvable when eBay is unreachable, and only ever refuses an item once
    the answer is known locally.

    Two kinds of failure, both field-mapped onto ``item_specifics``:

    * a required aspect with no value at all;
    * a ``SELECTION_ONLY`` aspect whose value is not on eBay's list (compared case-insensitively,
      because that is how :func:`taxonomy.canonical_value` repairs it at publish time).

    ``Brand`` / ``MPN`` count as answered by ``products.brand`` / ``products.product_code``: the
    mapper mirrors those columns into the aspects, so demanding the same value twice would block
    a perfectly publishable item. Either spelling in :data:`taxonomy.ASPECT_ALIASES` answers the
    other as well — a draft holding ``MPN: Does not apply`` satisfies a category that asks for
    ``Manufacturer Part Number``, which is the name eBay varies by leaf.

    ``changes`` lets the inventory editor validate an *edit* before it is applied: a key it names
    wins over the product's own column (an omitted key means "unchanged").

    Two more typed rules come from the same cache, both of them eBay ``25002`` rejections the
    payload can only answer by *dropping* the value, which is why they are refused here instead:

    * a ``NUMBER`` aspect (``Durability Guarantee``) whose value is not a number — ``Does not
      apply`` included, the placeholder run 9 sent for item 25;
    * a value longer than eBay's 65-character ceiling, measured after ``MULTI`` splitting so a
      comma-joined ``Features`` string is judged part by part.
    """
    overridden = changes or {}
    category_id = str(overridden.get("category_id", product.category_id) or "").strip()
    if not category_id:
        return None  # check_category already reports the missing category

    constraints = taxonomy.constraints_for(db, category_id)
    if not constraints:
        return None  # never fetched (or eBay published nothing): nothing to enforce

    specifics = overridden.get("item_specifics", product.item_specifics) or {}
    if not isinstance(specifics, dict):
        specifics = {}
    extras = _column_aspects(
        overridden.get("brand", product.brand),
        overridden.get("product_code", product.product_code),
    )

    messages: list[str] = []
    missing = taxonomy.missing_required(constraints, specifics, extra_aspects=extras)
    if missing:
        messages.append(
            MSG_SPECIFICS_REQUIRED.format(names=", ".join(aspect.name for aspect in missing))
        )
    for aspect, values in taxonomy.invalid_selection(
        constraints, specifics, extra_aspects=extras
    ):
        messages.append(
            MSG_SPECIFICS_SELECTION.format(
                name=aspect.name, allowed=", ".join(aspect.allowed_values)
            )
            + f" Got: {', '.join(values)}."
        )
    for aspect, values in taxonomy.invalid_numeric(constraints, specifics, extra_aspects=extras):
        messages.append(
            MSG_SPECIFICS_NUMBER.format(name=aspect.name) + f" Got: {', '.join(values)}."
        )
    for aspect, values in taxonomy.overlong_values(constraints, specifics, extra_aspects=extras):
        messages.append(
            MSG_SPECIFICS_TOO_LONG.format(
                name=aspect.name, limit=taxonomy.MAX_ASPECT_VALUE_CHARS
            )
            + f" Got: {', '.join(values)}."
        )
    return " ".join(messages) or None


def check_condition(
    db: Session,
    product: Product,
    *,
    marketplace_id: str | None = None,
    changes: dict[str, Any] | None = None,
) -> str | None:
    """``None`` when the category publishes this grade, else the message to show.

    The grades come from ``ebay_category_conditions`` — the durable half of the Sell Metadata
    cache (migration ``0021``) — so this costs **0 eBay calls** even in a process that never
    opened the conditions dropdown (the publish worker). That is the check whose absence lost
    run 9 six of eight items: ``USED_GOOD`` against a category that publishes only
    ``1000``/``1500``/``3000`` was sent as written and eBay answered ``25021``.

    The verdict is :func:`app.services.ebay.mapper.resolve_condition`'s own — the same function
    :func:`mapper.build_inventory_item_payload` calls — so a grade that resolves (``USED_GOOD``
    collapses to ``USED_EXCELLENT`` ``3000`` when the category allows it) passes here and is sent
    as that resolved grade, and anything unmappable is refused before eBay is paid.

    No cached grades for the category means **no check**: the mapper will send the grade as
    written, exactly as it did before the lookup ever ran, so an unwarmed category stays
    approvable rather than blocked on a cache nobody filled.
    """
    overridden = changes or {}
    code = str(overridden.get("condition_code", product.condition_code) or "").strip()
    if not code:
        return MSG_CONDITION_MISSING
    category_id = str(overridden.get("category_id", product.category_id) or "").strip()
    if not category_id:
        return None  # check_category already reports the missing category

    marketplace = marketplace_id or get_settings().ebay_marketplace_id
    options = metadata.load_conditions(db, marketplace, category_id)
    if options is None:
        options = metadata.cached_conditions(marketplace, category_id)
    if not options:
        return None
    try:
        mapper.resolve_condition(code, options, category_id=category_id)
    except ValidationAppError as exc:
        return exc.message
    return None


def _column_aspects(brand: str | None, mpn: str | None) -> dict[str, str]:
    """Aspect values the product's own columns already satisfy (the mapper's ``BrandMPN`` pair)."""
    extras: dict[str, str] = {}
    brand_text = (brand or "").strip()
    mpn_text = (mpn or "").strip()
    if brand_text:
        extras.update({name: brand_text for name in mapper.BRAND_ASPECT_NAMES})
    if mpn_text:
        extras.update({name: mpn_text for name in mapper.MPN_ASPECT_NAMES})
    return extras


def check_category(
    db: Session, product: Product, *, marketplace_id: str | None = None
) -> str | None:
    """``None`` when the category is acceptable, else the message to show."""
    category_id = (product.category_id or "").strip()
    if not category_id:
        return MSG_CATEGORY_MISSING

    marketplace = marketplace_id or get_settings().ebay_marketplace_id
    cached = int(
        db.scalar(
            select(func.count())
            .select_from(EbayCategory)
            .where(EbayCategory.marketplace_id == marketplace)
        )
        or 0
    )
    if not cached:
        # Step 6 has not synced the taxonomy yet: accept any non-empty id.
        return None

    known = db.scalar(
        select(EbayCategory).where(
            EbayCategory.marketplace_id == marketplace,
            EbayCategory.category_id == category_id,
        )
    )
    if known is None:
        return f"{MSG_CATEGORY_UNKNOWN} ({category_id})"
    if not known.is_leaf:
        # eBay happily creates an offer in a parent category but refuses to publish it, so
        # catch it here — one local check instead of a failure on the very last stage.
        return f"{MSG_CATEGORY_NOT_LEAF} ({category_id})"
    return None


def check_return_policy(
    db: Session,
    product: Product,
    *,
    marketplace_id: str | None = None,
    changes: dict[str, Any] | None = None,
) -> str | None:
    """``None`` when the return policy this listing will carry is allowed in its category.

    eBay refuses an offer under Vehicle Parts & Accessories whose return policy is not accepted,
    ≥30 days and seller-paid (``25123``) — seven of run 9's eight items. The policy that will be
    sent is :func:`mapper.return_policy_for_category`'s answer (the ``return_policy_rules`` entry
    for the category's root, or the account default when no rule matches), so this gate and the
    payload always agree.

    Nothing known locally means **no check**, like every other cache-backed rule here: no rule
    for the category, no cached row for the policy, or no ``raw`` terms on that row all stay
    open (0 eBay calls). Only a cached policy whose own terms fail is refused.
    """
    overridden = changes or {}
    category_id = str(overridden.get("category_id", product.category_id) or "").strip()
    if not category_id:
        return None  # check_category already reports the missing category

    marketplace = marketplace_id or get_settings().ebay_marketplace_id
    rule = mapper.return_policy_for_category(db, category_id, marketplace_id=marketplace)
    if rule is None:
        return None

    policies = list(
        db.scalars(
            select(EbayPolicy).where(
                EbayPolicy.policy_type == EbayPolicyType.RETURN,
                EbayPolicy.marketplace_id == marketplace,
            )
        )
    )
    chosen = next(
        (policy for policy in policies if policy.ebay_policy_id == rule.return_policy_id), None
    )
    if chosen is None or chosen.raw is None:
        return None  # terms not cached: nothing local to judge
    problems = mapper.return_policy_compliance(chosen.raw)
    if not problems:
        return None

    message = MSG_RETURN_POLICY_NOT_COMPLIANT.format(
        policy_id=rule.return_policy_id, problems="; ".join(problems)
    )
    compliant = [
        policy.ebay_policy_id
        for policy in policies
        if policy.raw is not None and not mapper.return_policy_compliance(policy.raw)
    ]
    if compliant:
        message += MSG_RETURN_POLICY_SUGGESTION.format(
            policy_ids=", ".join(sorted(set(compliant)))
        )
    return message


def listing_photo_count(db: Session, product: Product) -> int:
    """Photos that would actually be published (label shots and exclusions excluded)."""
    return len(listing_service.active_photos(db, product))


# --------------------------------------------------------------------------- #
# Transitions
# --------------------------------------------------------------------------- #
def approve_product(
    db: Session, product_id: int, *, marketplace_id: str | None = None
) -> ApprovalOutcome:
    """``DRAFT`` → ``APPROVED``, or a ``409``/``422`` explaining why not.

    The status gate raises ``409 Conflict`` because an already-approved product is a state
    conflict, not a bad payload; every field-level problem raises ``422`` so the form can
    highlight inputs.
    """
    product = listing_service.get_product(db, product_id)
    if product.status is not ProductStatus.DRAFT:
        raise _status_conflict(product, ProductStatus.DRAFT)

    errors = validate_for_approval(db, product, marketplace_id=marketplace_id)
    if errors:
        raise ValidationAppError(
            "This listing cannot be approved yet.",
            code=APPROVAL_ERROR_CODE,
            details={"fields": errors, "product_id": product.id},
        )

    history = record_status(
        db, product, ProductStatus.APPROVED, reason="Approved from the review queue"
    )
    return ApprovalOutcome(product=product, history=history)


def unapprove_product(db: Session, product_id: int) -> ApprovalOutcome:
    """``APPROVED`` → ``DRAFT``: send an approved-but-unpublished item back for edits."""
    product = listing_service.get_product(db, product_id)
    if product.status is not ProductStatus.APPROVED:
        raise _status_conflict(product, ProductStatus.APPROVED)
    history = record_status(
        db, product, ProductStatus.DRAFT, reason="Sent back to review from the queue"
    )
    return ApprovalOutcome(product=product, history=history)


def archive_product(db: Session, product_id: int) -> ApprovalOutcome:
    """Soft-delete: hide the product everywhere and stamp ``archived_at``."""
    product = listing_service.get_product(db, product_id)
    if product.status is ProductStatus.ARCHIVED:
        raise _status_conflict(product, ProductStatus.ARCHIVED)
    history = record_status(db, product, ProductStatus.ARCHIVED, reason="Archived by the user")
    product.archived_at = utcnow()
    return ApprovalOutcome(product=product, history=history)


def record_status(
    db: Session,
    product: Product,
    to_status: ProductStatus,
    *,
    reason: str | None = None,
    actor: StatusActor = StatusActor.USER,
) -> ProductStatusHistory:
    """Flip ``product.status`` and append the audit row in one place.

    Capturing ``from_status`` before the assignment is the whole point: history rows must
    describe the transition as it happened, even if the product is moved again later.
    """
    history = ProductStatusHistory(
        product_id=product.id,
        from_status=product.status,
        to_status=to_status,
        reason=reason,
        actor=actor,
    )
    product.status = to_status
    product.updated_at = utcnow()
    db.add(history)
    return history


def get_product_history(db: Session, product_id: int) -> list[ProductStatusHistory]:
    """Chronological audit trail (oldest first), so the UI can read it top-down."""
    listing_service.get_product(db, product_id)
    return list(
        db.scalars(
            select(ProductStatusHistory)
            .where(ProductStatusHistory.product_id == product_id)
            .order_by(ProductStatusHistory.created_at, ProductStatusHistory.id)
        )
    )


def _status_conflict(product: Product, expected: ProductStatus) -> ConflictError:
    return ConflictError(
        f"Product {product.id} is {product.status.value}; expected {expected.value}.",
        code="INVALID_STATUS_TRANSITION",
        details={
            "product_id": product.id,
            "status": product.status.value,
            "expected": expected.value,
        },
    )


__all__ = [
    "APPROVAL_ERROR_CODE",
    "ASPECTS_INVALID_CODE",
    "ApprovalOutcome",
    "approve_product",
    "archive_product",
    "check_category",
    "check_condition",
    "check_item_specifics",
    "check_return_policy",
    "get_product_history",
    "listing_photo_count",
    "record_status",
    "unapprove_product",
    "validate_for_approval",
]
