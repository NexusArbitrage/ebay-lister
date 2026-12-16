"""Pricing endpoints (P5) — the UK fee assumptions and the live margin quote.

Every route here is arithmetic over one ``app_settings`` row: **0 eBay calls** beyond the token
cache, which is what lets the review page re-price on each keystroke and the inventory page show
a profit total on every load. The assumptions are editable so a category-level fee change (or a
promotion) is a Settings edit rather than a deployment — the same rule ``ebay.postage_presets``
follows.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from sqlalchemy.orm import Session

from app.api.deps import DbSession
from app.core.exceptions import ValidationAppError
from app.schemas.pricing import (
    MarginBreakdownRead,
    MarginDefaultsRead,
    MarginDefaultsUpdate,
    MarginQuoteRequest,
    PostageAssumptionRead,
)
from app.services import pricing, settings_service
from app.services.ebay import postage

router = APIRouter(tags=["pricing"])


def _labels(db: Session) -> tuple[dict[str, str], str]:
    """Parcel-class labels and the account default, from the P3 presets document."""
    document = postage.normalise_postage_presets(
        settings_service.get_value(db, postage.POSTAGE_PRESETS_KEY)
    )
    presets = postage.presets(document)
    return {preset.name: preset.label for preset in presets}, postage.default_preset(document).name


def _defaults_response(db: Session, document: dict[str, Any]) -> MarginDefaultsRead:
    """Render the normalised document with the labels the postage card already uses."""
    labels, default_preset = _labels(db)
    return MarginDefaultsRead(
        currency=str(document["currency"]),
        final_value_fee_percent=float(document["final_value_fee_percent"]),
        fixed_fee_cents=int(document["fixed_fee_cents"]),
        ad_rate_percent=float(document["ad_rate_percent"]),
        default_preset=default_preset,
        postage=[
            PostageAssumptionRead(
                preset=name,
                label=labels.get(name, name.replace("_", " ").title()),
                cost_cents=int(entry["cost_cents"]),
                charged_cents=int(entry["charged_cents"]),
                is_default=name == default_preset,
            )
            for name, entry in document["postage"].items()
        ],
        description=pricing.MARGIN_DEFAULTS_DESCRIPTION,
    )


def _document_from_update(
    payload: MarginDefaultsUpdate, stored: dict[str, Any]
) -> dict[str, Any]:
    """Merge the card's fields over the stored document, then normalise the result."""
    document = dict(stored)
    if payload.currency is not None:
        document["currency"] = payload.currency
    document["final_value_fee_percent"] = payload.final_value_fee_percent
    document["fixed_fee_cents"] = payload.fixed_fee_cents
    document["ad_rate_percent"] = payload.ad_rate_percent
    if payload.postage is not None:
        document["postage"] = {
            entry.preset.strip().lower(): {
                "cost_cents": entry.cost_cents,
                "charged_cents": entry.charged_cents,
            }
            for entry in payload.postage
        }
    return pricing.normalise_margin_defaults(document)


@router.get(
    "/pricing/defaults",
    response_model=MarginDefaultsRead,
    summary="Margin assumptions, normalised (0 eBay calls)",
)
def read_margin_defaults(db: DbSession) -> MarginDefaultsRead:
    """The fee percentages and per-parcel postage the calculator uses right now."""
    return _defaults_response(db, pricing.margin_defaults(db))


@router.put(
    "/pricing/defaults",
    response_model=MarginDefaultsRead,
    summary="Save the margin assumptions (0 eBay calls)",
    responses={422: {"description": "A percentage outside 0–100 or a negative pence amount"}},
)
def update_margin_defaults(payload: MarginDefaultsUpdate, db: DbSession) -> MarginDefaultsRead:
    """Replace the assumptions and return them normalised (the card's save-and-reload path)."""
    document = _document_from_update(payload, pricing.margin_defaults(db))
    settings_service.set_value(
        db,
        pricing.MARGIN_DEFAULTS_KEY,
        document,
        description=pricing.MARGIN_DEFAULTS_DESCRIPTION,
    )
    db.commit()
    return _defaults_response(db, document)


@router.post(
    "/pricing/quote",
    response_model=MarginBreakdownRead,
    summary="Price one item from the stored assumptions (0 eBay calls)",
    responses={422: {"description": "Negative money, or an ad rate outside the allowed shapes"}},
)
def quote(payload: MarginQuoteRequest, db: DbSession) -> MarginBreakdownRead:
    """The live preview beside the price field — nothing is stored and nothing is fetched.

    A blank ``postage_preset`` prices under the account default class, so an item that names no
    parcel class still gets the postage its listing would inherit. ``ad_rate_pct`` previews the
    item's own Promoted Listings override (``None`` = account default, ``0`` = no ad fee).
    """
    if payload.ad_rate_pct is not None:
        error = pricing.ad_rate_pct_error(payload.ad_rate_pct)
        if error is not None:
            raise ValidationAppError(
                "The Promoted Listings ad rate is out of range.",
                code=pricing.AD_RATE_OUT_OF_RANGE_CODE,
                details={"fields": {"ad_rate_pct": error}},
            )
    _, default_preset = _labels(db)
    breakdown = pricing.compute_margin(
        payload.price_cents,
        cost_cents=payload.cost_cents,
        postage_cost_cents=payload.postage_cost_cents,
        postage_preset=payload.postage_preset or default_preset,
        ad_rate_pct=pricing.normalise_ad_rate_pct(payload.ad_rate_pct),
        defaults=pricing.margin_defaults(db),
    )
    return MarginBreakdownRead.model_validate(breakdown)


__all__ = ["router"]
