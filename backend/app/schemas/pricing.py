"""Margin schemas (P5): the fee assumptions, one live quote and the inventory totals.

All money is **pence**, the unit ``products.price_cents`` already stores, so the API never
carries a float that could lose a penny. Percentages are the one exception — ``12.8`` is what an
owner types on the Settings card and what eBay publishes, and the calculator converts it to a
``Decimal`` rate itself. Every nullable profit field means "unknown", never zero: a draft without
a COGS has ``net_profit_cents: null``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PostageAssumptionRead(BaseModel):
    """One parcel class's cost / buyer-paid postage, with the label the UI shows."""

    preset: str
    label: str
    cost_cents: int
    charged_cents: int
    #: The class an item that names none of them ships under (one per document).
    is_default: bool = False


class MarginDefaultsRead(BaseModel):
    """``app_settings['pricing.margin_defaults']`` as the Settings card renders it."""

    currency: str
    final_value_fee_percent: float
    fixed_fee_cents: int
    ad_rate_percent: float
    default_preset: str
    postage: list[PostageAssumptionRead] = Field(default_factory=list)
    description: str


class PostageAssumptionUpdate(BaseModel):
    """One parcel class's cost / buyer-paid postage, in pence."""

    model_config = ConfigDict(extra="forbid")

    preset: str = Field(min_length=1, max_length=64)
    cost_cents: int = Field(ge=0)
    charged_cents: int = Field(ge=0)


class MarginDefaultsUpdate(BaseModel):
    """Body for ``PUT /api/v1/pricing/defaults``.

    ``postage`` is optional so the card can save the rates alone; when it is sent it is the
    complete list (the four built-ins are re-added on read even if it is not).
    """

    model_config = ConfigDict(extra="forbid")

    currency: str | None = Field(default=None, min_length=3, max_length=3)
    final_value_fee_percent: float = Field(ge=0, le=100)
    fixed_fee_cents: int = Field(ge=0)
    ad_rate_percent: float = Field(ge=0, le=100)
    postage: list[PostageAssumptionUpdate] | None = None


class MarginQuoteRequest(BaseModel):
    """Body for ``POST /api/v1/pricing/quote`` — the live preview beside the price field.

    Everything is optional: an unpriced draft (``price_cents: null``) still gets its fees and a
    break-even price, and a missing ``cost_cents`` still gets its fees but no profit figure.
    """

    model_config = ConfigDict(extra="forbid")

    price_cents: int | None = Field(default=None, ge=0)
    cost_cents: int | None = Field(default=None, ge=0)
    postage_cost_cents: int | None = Field(default=None, ge=0)
    postage_preset: str | None = Field(default=None, max_length=64)
    #: The item's Promoted Listings override; ``None`` prices the account default, ``0`` no ad.
    ad_rate_pct: float | None = None


class MarginBreakdownRead(BaseModel):
    """One item's margin, line by line (mirrors ``pricing.MarginBreakdown``).

    The fee fields are always filled in when a price exists; ``net_profit_cents``,
    ``margin_percent`` and ``roi_percent`` are ``null`` when the COGS is unknown, and every
    money field is ``null`` when the item has no price yet.
    """

    model_config = ConfigDict(from_attributes=True)

    currency: str
    price_cents: int | None = None
    buyer_postage_cents: int = 0
    gross_cents: int | None = None
    final_value_fee_percent: float = 0.0
    final_value_fee_cents: int | None = None
    fixed_fee_cents: int = 0
    ad_rate_percent: float = 0.0
    #: ``product`` when the item's own override applied, else the account default.
    ad_rate_source: Literal["product", "default"] = "default"
    ad_fee_cents: int | None = None
    total_fees_cents: int | None = None
    cost_cents: int | None = None
    cost_known: bool = False
    postage_cost_cents: int = 0
    postage_cost_source: Literal["product", "preset"] = "preset"
    postage_preset: str = ""
    net_profit_cents: int | None = None
    margin_percent: float | None = None
    roi_percent: float | None = None
    break_even_price_cents: int | None = None


class MarginSummaryRead(BaseModel):
    """Portfolio totals for the inventory KPI bar (mirrors ``pricing.MarginSummary``)."""

    model_config = ConfigDict(from_attributes=True)

    currency: str = "GBP"
    items: int = 0
    cost_known: int = 0
    cost_missing: int = 0
    net_profit_items: int = 0
    gross_cents: int = 0
    fees_cents: int = 0
    postage_cents: int = 0
    cogs_cents: int = 0
    net_profit_cents: int | None = None
    margin_percent: float | None = None


__all__ = [
    "MarginBreakdownRead",
    "MarginDefaultsRead",
    "MarginDefaultsUpdate",
    "MarginQuoteRequest",
    "MarginSummaryRead",
    "PostageAssumptionRead",
    "PostageAssumptionUpdate",
]
