"""The vision-provider contract: images in, a validated :class:`VisionResult` out.

Everything in ``app.services.vision`` is deliberately free of database and FastAPI
imports — a provider is a pure function of a :class:`VisionRequest`. That keeps the
Gemini adapter swappable for :class:`~app.services.vision.fake.FakeVisionProvider`
(``VISION_PROVIDER=fake``) and makes the retry/schema rules testable without a network
or a session.
"""

from __future__ import annotations

import copy
import json
import random
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app.core.logging import get_logger

logger = get_logger("vision")

#: eBay's hard ceiling for a listing title. :func:`enforce_listing_rules` can only ever
#: shorten a title further (``listing.seo_rules.title_max_chars``).
TITLE_HARD_LIMIT = 80

#: Longest description accepted from a model (``ai_generations.raw_response`` is 64 KB).
DESCRIPTION_HARD_LIMIT = 8000

#: Flat string key/value pairs, as eBay item specifics need them.
ITEM_SPECIFICS_LIMIT = 25

#: JSON Schema keywords that only exist in Gemini's Vertex/Enterprise mode. The **Developer**
#: API rejects any request carrying one ("additionalProperties is only supported in Gemini
#: Enterprise Agent Platform mode"), so :func:`sanitise_response_schema` strips them first.
DEVELOPER_API_UNSUPPORTED_SCHEMA_KEYWORDS = frozenset(
    {
        "additionalItems",
        "additionalProperties",
        "patternProperties",
        "unevaluatedItems",
        "unevaluatedProperties",
    }
)

#: One eBay aspect on the wire. Gemini's Developer API cannot describe a ``dict[str, str]``
#: (``additionalProperties`` is Vertex-only), so the model is asked for a list of name/value
#: objects and :class:`VisionResult` maps them back to ``{aspect: value}``.
ITEM_SPECIFICS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "description": (
        "5-15 eBay aspects, one object per aspect, e.g. a name of Size with a value of L. "
        "Never one object keyed by aspect name."
    ),
    "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "eBay aspect name, e.g. Size."},
            "value": {"type": "string", "description": "Aspect value as text, e.g. L."},
        },
        "required": ["name", "value"],
    },
}

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


#: HTTP statuses Google answers while the model is momentarily unusable. Every other status
#: (a ``400`` for a malformed request, a ``401`` for a bad key) is a permanent failure and must
#: not be retried — retrying it only burns budget and delays the error the reviewer needs to
#: see. Mirrors the retryable set the eBay client uses (``app.services.ebay.client``).
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

#: The transient statuses that are worth trying a *different* model for. A ``500``/``502`` is
#: usually a per-request fault, whereas ``503 UNAVAILABLE`` / ``429 RESOURCE_EXHAUSTED`` mean the
#: primary model itself is out of capacity — exactly what ``GEMINI_FALLBACK_MODEL`` is for.
FALLBACK_STATUS_CODES = frozenset({429, 503})


class VisionError(Exception):
    """Base class for anything that goes wrong talking to a vision model."""

    code = "VISION_ERROR"

    #: Metered provider calls this failure cost; stamped by :func:`run_with_resilience`.
    attempts: int = 1


class VisionSchemaError(VisionError):
    """The model answered with something that is not a valid :class:`VisionResult`."""

    code = "VISION_SCHEMA_INVALID"


class VisionProviderError(VisionError):
    """The provider failed in transit (HTTP error, timeout, missing API key).

    ``status_code`` is the HTTP/gRPC status Google answered with, or ``None`` when the call
    never got that far (timeout, connection reset). ``retry_after`` carries a parsed
    ``Retry-After`` hint in seconds when one was sent. Both are optional and additive: every
    pre-existing ``VisionProviderError("message")`` keeps working and stays retryable, while a
    status the API will keep refusing (``400``, ``401``, ``403``, ``404`` ...) is now recognised
    as permanent by :attr:`retryable`.
    """

    code = "VISION_PROVIDER_ERROR"

    def __init__(
        self,
        message: str = "",
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        """Whether another attempt could succeed: a transport error, a ``429`` or a ``5xx``."""
        return self.status_code is None or self.status_code in RETRYABLE_STATUS_CODES


class VisionGroundingUnsupportedError(VisionProviderError):
    """The configured model cannot run a grounded (web-search) lookup.

    Permanent by construction: retrying the same request cannot make the model support
    ``google_search``, and moving to the fallback model would pay for a second refusal. The
    caller degrades to the photo-only draft with a warning instead.
    """

    code = "VISION_GROUNDING_UNSUPPORTED"

    def __init__(self, message: str = "") -> None:
        super().__init__(message)

    @property
    def retryable(self) -> bool:
        """Never: an unsupported tool is a property of the model, not of the moment."""
        return False


class ItemSpecific(BaseModel):
    """One eBay aspect exactly as the response schema asks for it.

    Gemini's Developer API cannot describe a ``dict[str, str]`` — a free-form property map is the
    one thing its schema dialect lacks — so the wire shape is a list of these and
    :class:`VisionResult` maps them back to ``{aspect: value}`` after validation.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    name: str
    value: str


def _flatten_item_specifics(value: Any) -> dict[str, str]:
    """Flatten either wire shape into ``{aspect: string}`` pairs.

    The response schema asks for ``[{"name": "Size", "value": "L"}]``; a template stored
    before that contract changed — or a model that ignores the guidance — may answer with a
    plain object instead. Both are accepted, because either one is a usable listing and the
    only unacceptable outcome is throwing the whole answer away over formatting.
    """
    pairs: list[tuple[Any, Any]] = []
    if isinstance(value, dict):
        pairs = list(value.items())
    elif isinstance(value, (list, tuple)):
        for entry in value:
            if not isinstance(entry, dict):
                continue  # not a pair at all: skip it rather than sink the draft
            name = entry.get("name")
            if isinstance(entry.get("value"), (list, tuple)) and str(name or "").strip():
                # eBay aspects are often multi-valued; the join below renders the parts.
                pairs.append((name, entry["value"]))
                continue
            try:
                specific = ItemSpecific.model_validate(entry)
            except ValidationError:
                continue  # a pair without a name or a value
            pairs.append((specific.name, specific.value))
    else:
        return {}

    specifics: dict[str, str] = {}
    for raw_key, raw_value in pairs:
        key = " ".join(str(raw_key).split())
        if not key:
            continue
        if isinstance(raw_value, (list, tuple)):
            rendered = ", ".join(
                " ".join(str(item).split()) for item in raw_value if str(item).strip()
            )
        else:
            rendered = " ".join(str(raw_value).split())
        if not rendered:
            continue
        specifics[key[:64]] = rendered[:255]
    return dict(list(specifics.items())[:ITEM_SPECIFICS_LIMIT])


class VisionResult(BaseModel):
    """One listing draft as the model must return it.

    The model is given the JSON schema built by
    :func:`app.services.vision.prompts.build_response_schema`, then this model is the
    second, authoritative gate. ``title`` is clamped rather than rejected: a 90-character
    title is a style problem, not a protocol violation, and the deterministic
    post-processor trims it to ``listing.seo_rules.title_max_chars`` anyway.

    ``item_specifics`` stays a plain ``{aspect: value}`` map because that is what every
    consumer wants (the product column, the eBay aspect mapper, the review form); the list of
    :class:`ItemSpecific` objects exists only on the wire, where the Developer API demands it.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    brand: str | None = None
    category_suggestion: str | None = None
    suggested_category_id: str | None = None
    item_specifics: dict[str, str] = Field(default_factory=dict)
    suggested_condition_code: str | None = None
    confidence: float = 0.0

    @field_validator("title")
    @classmethod
    def _clamp_title(cls, value: str) -> str:
        collapsed = " ".join(value.split())
        if len(collapsed) <= TITLE_HARD_LIMIT:
            return collapsed
        return collapsed[:TITLE_HARD_LIMIT].rstrip(" -,:;.")

    @field_validator("description")
    @classmethod
    def _clamp_description(cls, value: str) -> str:
        return value.strip()[:DESCRIPTION_HARD_LIMIT]

    @field_validator("brand", "category_suggestion", "suggested_category_id")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        return cleaned or None

    @field_validator("item_specifics", mode="before")
    @classmethod
    def _normalise_specifics(cls, value: Any) -> dict[str, str]:
        """Flatten either wire shape into ``{aspect: string}`` pairs (see the helper)."""
        return _flatten_item_specifics(value)

    @field_validator("confidence")
    @classmethod
    def _clamp_confidence(cls, value: float) -> float:
        return min(max(float(value), 0.0), 1.0)


class AspectFillResult(BaseModel):
    """The text-only aspect-fill call's answer: just an ``{aspect: value}`` map.

    Deliberately not a :class:`VisionResult`: the second call has no photos and must not be
    allowed to rewrite the title or description — it may only answer the missing aspects the
    prompt listed.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    item_specifics: dict[str, str] = Field(default_factory=dict)

    @field_validator("item_specifics", mode="before")
    @classmethod
    def _normalise_specifics(cls, value: Any) -> dict[str, str]:
        return _flatten_item_specifics(value)


#: Most printed codes one label is allowed to contribute to a lookup.
MAX_PRINTED_CODES = 12

#: Longest printed code accepted (an FCC ID with a grantee prefix is ~14 characters).
MAX_CODE_CHARS = 32

#: Most distinct physical items one identification may list (a multipack's cartridge types).
MAX_IDENTIFIED_ITEMS = 12

#: Most units a single identified item may claim: a 20-pack of batteries is not a typo, a
#: 500-pack from a model that miscounted is.
MAX_ITEM_QUANTITY = 99

#: Most source URLs kept from one grounded lookup (the reviewer needs one or two to check).
MAX_LOOKUP_SOURCES = 5

#: Separators that carry no meaning in a printed code (``PG-545XL`` == ``PG545XL``). Kept local
#: so this module stays free of any service import (``model_lookup`` imports *this* module).
_ITEM_CODE_NOISE = re.compile(r"[^A-Z0-9]")


def _item_code_key(value: str | None) -> str:
    """Comparison form of an item code: upper-case ``A-Z0-9`` only."""
    return _ITEM_CODE_NOISE.sub("", str(value or "").upper())


def _clean_optional_text(value: str | None) -> str | None:
    """Collapse whitespace and turn an empty string into ``None``."""
    if value is None:
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def _clamp_quantity(value: Any) -> int:
    """A physical unit count: whole number, at least 1, capped at :data:`MAX_ITEM_QUANTITY`."""
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        return 1
    return min(max(number, 1), MAX_ITEM_QUANTITY)


class IdentifiedItem(BaseModel):
    """One distinct item in the photos, with the number of physical units that carry it.

    A single-unit product is one item with ``quantity=1`` (or no items at all). A multipack is
    what this model exists for: two black PG-545XL cartridges and one colour CL-546XL are two
    items with quantities 2 and 1, never one item called "PG-545". The count is what stops the
    grounded lookup — and therefore the draft — collapsing a pack into the single cartridge its
    MPN names.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    #: The code printed on this item, exactly as printed (no guesses).
    code: str = ""
    #: How many physical units of this item the photos show.
    quantity: int = 1
    #: Colour as printed or visible (``black``), or ``None``.
    colour: str | None = None
    #: Variant / size / capacity as printed (``XL``), or ``None``.
    variant: str | None = None

    @field_validator("code", mode="before")
    @classmethod
    def _clean_code(cls, value: Any) -> str:
        return " ".join(str(value or "").split()).strip(" .,;:-").upper()[:MAX_CODE_CHARS]

    @field_validator("colour", "variant")
    @classmethod
    def _clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("quantity", mode="before")
    @classmethod
    def _clean_quantity(cls, value: Any) -> int:
        return _clamp_quantity(value)

    def label(self) -> str:
        """``"2 x PG-545XL (black)"`` — the one-line form the prompts render."""
        head = f"{self.quantity} x {self.code}".strip()
        detail = ", ".join(part for part in (self.variant, self.colour) if part)
        return f"{head} ({detail})" if detail else head


class ModelIdentification(BaseModel):
    """What the identify pass read off the photos: printed model/part/regulator codes.

    Deliberately tiny and code-only: this pass answers *what is printed on the item*, never
    what the item is. :mod:`app.services.model_lookup` turns the codes into verified facts
    with a grounded web search, so a misread code can only cost a lookup, never a fact.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    #: Codes exactly as printed (``S3L46N``, ``LY73PR``, ``2AE6S-0948``), no guesses.
    printed_codes: list[str] = Field(default_factory=list)
    #: Distinct physical items with their unit counts (empty when the pass could not count).
    items: list[IdentifiedItem] = Field(default_factory=list)
    brand: str | None = None
    #: What kind of thing the label belongs to, e.g. ``streaming stick``.
    product_type: str | None = None
    #: Whether any printed label was legible at all (drives the "photograph the label" warning).
    label_visible: bool = False
    confidence: float = 0.0

    @field_validator("items", mode="before")
    @classmethod
    def _normalise_items(cls, value: Any) -> list[IdentifiedItem]:
        """Keep the plausible items and merge repeats of one code into a single count.

        An entry with no code is dropped rather than failing the whole identification: the
        transcript is still usable, it just cannot count that item.
        """
        if value is None:
            return []
        raw: list[Any]
        if isinstance(value, dict):
            raw = [value]
        elif isinstance(value, (list, tuple)):
            raw = list(value)
        else:
            return []
        merged: dict[str, IdentifiedItem] = {}
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            try:
                item = IdentifiedItem.model_validate(entry)
            except ValidationError:
                continue
            key = _item_code_key(item.code)
            if not key:
                continue
            previous = merged.get(key)
            if previous is not None:
                item = previous.model_copy(
                    update={"quantity": _clamp_quantity(previous.quantity + item.quantity)}
                )
            merged[key] = item
        return list(merged.values())[:MAX_IDENTIFIED_ITEMS]

    @property
    def pack_quantity(self) -> int:
        """How many physical units the photos show in total (at least 1)."""
        return sum(item.quantity for item in self.items) or 1

    @property
    def is_multipack(self) -> bool:
        """True when the photos show more than one unit, or more than one kind of item."""
        return len(self.items) > 1 or self.pack_quantity > 1

    @field_validator("printed_codes", mode="before")
    @classmethod
    def _normalise_codes(cls, value: Any) -> list[str]:
        """Accept a list (or a comma/space separated string) and keep the plausible codes.

        ``"none"``/``"n/a"`` answers and one-character noise are dropped, case is normalised
        and duplicates collapse: the list is only ever used as lookup candidates.
        """
        if value is None:
            return []
        raw: list[Any]
        if isinstance(value, str):
            raw = re.split(r"[,\n;]+", value)
        elif isinstance(value, (list, tuple)):
            raw = list(value)
        else:
            return []
        codes: list[str] = []
        for entry in raw:
            cleaned = " ".join(str(entry).split()).strip(" .,;:-")
            if not cleaned or cleaned.lower() in {"none", "n/a", "na", "unknown", "n/a."}:
                continue
            if len(cleaned) < 2:
                continue
            code = cleaned.upper()[:MAX_CODE_CHARS]
            if code not in codes:
                codes.append(code)
        return codes[:MAX_PRINTED_CODES]

    @field_validator("brand", "product_type")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        return cleaned or None

    @field_validator("confidence")
    @classmethod
    def _clamp_confidence(cls, value: float) -> float:
        return min(max(float(value), 0.0), 1.0)


class ResolvedItem(BaseModel):
    """One unit type inside a verified pack: its code, how many, and what the sources call it.

    ``quantity`` is the physical count the photos showed (not the retailer's pack claim), so a
    three-cartridge multipack is ``2 x PG-545XL`` plus ``1 x CL-546XL``.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    code: str = ""
    quantity: int = 1
    #: The manufacturer's name for this unit, when the sources name it.
    product_name: str | None = None
    #: This unit's own part number, when the sources give one.
    mpn: str | None = None
    colour: str | None = None
    variant: str | None = None

    @field_validator("code", mode="before")
    @classmethod
    def _clean_code(cls, value: Any) -> str:
        return " ".join(str(value or "").split()).strip(" .,;:-").upper()[:MAX_CODE_CHARS]

    @field_validator("product_name", "mpn", "colour", "variant")
    @classmethod
    def _clean_optional(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("quantity", mode="before")
    @classmethod
    def _clean_quantity(cls, value: Any) -> int:
        return _clamp_quantity(value)

    def label(self) -> str:
        """``"2 x PG-545XL (XL, black)"`` — the line the prompts and the facts block render."""
        head = f"{self.quantity} x {self.code}".strip()
        detail = ", ".join(part for part in (self.variant, self.colour) if part)
        return f"{head} ({detail})" if detail else head


class ResolvedFacts(BaseModel):
    """Verified facts about one item — the output of the grounded lookup and the cache row.

    ``matched`` is ``False`` for a negative answer (the code matched nothing published). Every
    other field is only trustworthy when ``matched`` is ``True``: the writer in
    :mod:`app.services.model_lookup` refuses facts without a code match, a source URL, the
    minimum confidence and a brand/name overlap.

    For a multipack, ``items`` carries the units the sources verified and ``pack_quantity`` the
    total the photos showed: a unit's MPN (``8287B001``) describes one cartridge, never the
    three-cartridge box it was sold in, so the pack size is stated separately and explicitly.
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    matched: bool = False
    #: The exact candidate code the lookup matched (the model number, or the FCC ID when the
    #: printed model number turned out to be an OCR slip).
    matched_code: str | None = None
    product_name: str | None = None
    brand: str | None = None
    #: Generation / model year as the sources state it, e.g. ``2nd generation (2020)``.
    generation: str | None = None
    mpn: str | None = None
    #: Verified specs (``Part Number``, ``Connectivity`` …) flattened to ``{name: value}``.
    specs: dict[str, str] = Field(default_factory=dict)
    sources: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    #: The codes the lookup was asked about — kept so a partial-label cache hit can be traced.
    queried_codes: list[str] = Field(default_factory=list)
    #: True when these facts describe a pack of several units rather than one item.
    is_multipack: bool = False
    #: The units the pack holds, one entry per distinct code, with its physical count.
    items: list[ResolvedItem] = Field(default_factory=list)
    #: Total physical units the photos showed (``None`` when the pack was never counted).
    pack_quantity: int | None = None

    @field_validator("matched_code", "product_name", "brand", "generation", "mpn")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        return _clean_optional_text(value)

    @field_validator("items", mode="before")
    @classmethod
    def _normalise_items(cls, value: Any) -> list[ResolvedItem]:
        """Keep the items that name a code; a malformed entry never sinks the answer."""
        if value is None:
            return []
        raw: list[Any]
        if isinstance(value, dict):
            raw = [value]
        elif isinstance(value, (list, tuple)):
            raw = list(value)
        else:
            return []
        items: list[ResolvedItem] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            try:
                item = ResolvedItem.model_validate(entry)
            except ValidationError:
                continue
            if _item_code_key(item.code):
                items.append(item)
        return items[:MAX_IDENTIFIED_ITEMS]

    @field_validator("pack_quantity", mode="before")
    @classmethod
    def _clean_pack_quantity(cls, value: Any) -> int | None:
        if value is None or value == "":
            return None
        return _clamp_quantity(value)

    @model_validator(mode="after")
    def _derive_pack(self) -> ResolvedFacts:
        """Keep the pack fields consistent with the item list.

        A lookup that lists two cartridges *is* a multipack even if it forgot to say so, and
        the total is the sum of the counts it gave. A single unit stays a single unit.
        """
        total = sum(item.quantity for item in self.items)
        if total:
            if self.pack_quantity is None:
                self.pack_quantity = total
            if total > 1 or len(self.items) > 1:
                self.is_multipack = True
        return self

    def item_labels(self) -> list[str]:
        """One ``"2 x PG-545XL (black)"`` line per verified unit type, in order."""
        return [item.label() for item in self.items]

    @field_validator("specs", mode="before")
    @classmethod
    def _normalise_specs(cls, value: Any) -> dict[str, str]:
        return _flatten_item_specifics(value)

    @field_validator("sources", mode="before")
    @classmethod
    def _normalise_sources(cls, value: Any) -> list[str]:
        """Keep only http(s) URLs, deduplicated and capped: a source must be checkable."""
        if value is None:
            return []
        raw = [value] if isinstance(value, str) else value
        if not isinstance(raw, (list, tuple)):
            return []
        urls: list[str] = []
        for entry in raw:
            text = str(entry).strip()
            if not text.lower().startswith(("http://", "https://")):
                continue
            if text not in urls:
                urls.append(text[:500])
        return urls[:MAX_LOOKUP_SOURCES]

    @field_validator("queried_codes", mode="before")
    @classmethod
    def _normalise_queried_codes(cls, value: Any) -> list[str]:
        if value is None:
            return []
        raw = [value] if isinstance(value, str) else value
        if not isinstance(raw, (list, tuple)):
            return []
        return [str(entry).strip().upper()[:MAX_CODE_CHARS] for entry in raw if str(entry).strip()]

    @field_validator("confidence")
    @classmethod
    def _clamp_confidence(cls, value: float) -> float:
        return min(max(float(value), 0.0), 1.0)


@dataclass(frozen=True, slots=True)
class ImageInput:
    """One photo handed to the provider (already downscaled to ``AI_IMAGE_MAX_DIMENSION``)."""

    photo_id: int
    path: Path
    mime_type: str = "image/jpeg"

    def read_bytes(self) -> bytes:
        """Raw JPEG bytes (read lazily, so a cache hit never touches the disk)."""
        return self.path.read_bytes()


@dataclass(frozen=True, slots=True)
class AspectHint:
    """One aspect the selected eBay category asks for (a prompt input, not a result field).

    ``selection_only`` aspects can only be answered with one of ``allowed_values``: the renderer
    prints that list and the approval gate refuses anything else, so the model is handed the
    vocabulary instead of guessing it.
    """

    name: str
    is_required: bool = False
    selection_only: bool = False
    allowed_values: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Stable JSON shape — used by the prompt block and by the generation cache digest."""
        return {
            "name": self.name,
            "required": self.is_required,
            "selection_only": self.selection_only,
            "values": list(self.allowed_values),
        }


@dataclass(frozen=True, slots=True)
class ListingContext:
    """Everything the prompt needs besides the photos."""

    sku_code: str
    seo_rules: dict[str, Any] = field(default_factory=dict)
    notes: str | None = None
    product_code: str | None = None
    #: The product's leaf category name, used for category-specific guardrails (accessories).
    category_name: str | None = None
    category_hints: tuple[str, ...] = ()
    photo_count: int = 0
    #: Aspect requirements of the picked category. Empty until a category is chosen *and* its
    #: aspects are cached — the first ingest therefore drafts blind, and regenerating after the
    #: operator picks a category is what fills the category-required specifics.
    aspect_hints: tuple[AspectHint, ...] = ()
    #: Facts a grounded web lookup verified against the printed model/FCC code (prompt v5).
    #: ``None`` when nothing was verified: the prompt then says nothing about a model, exactly
    #: as it did before the lookup existed.
    resolved_facts: ResolvedFacts | None = None


def _sanitise_schema_node(node: Any, dropped: list[str], path: str) -> Any:
    """Recursively rebuild ``node`` without the Developer-API-only keywords."""
    if isinstance(node, dict):
        cleaned: dict[str, Any] = {}
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            if key in DEVELOPER_API_UNSUPPORTED_SCHEMA_KEYWORDS:
                dropped.append(child)
                continue
            cleaned[key] = _sanitise_schema_node(value, dropped, child)
        return cleaned
    if isinstance(node, list):
        return [
            _sanitise_schema_node(item, dropped, f"{path}[{index}]")
            for index, item in enumerate(node)
        ]
    return node


def sanitise_response_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Return ``schema`` minus the keywords the Gemini Developer API cannot accept.

    ``prompt_templates.response_schema`` is editable and outlives upgrades, so a row seeded by an
    older version can still describe ``item_specifics`` as
    ``{"type": "object", "additionalProperties": {"type": "string"}}`` — the exact shape that
    makes every generation fail with *"additionalProperties is only supported in Gemini
    Enterprise Agent Platform mode"*. Dropping the key makes the request legal, but the model then
    has no property names to fill and answers with an empty object (measured live), which is why
    :func:`prepare_response_schema` also upgrades the aspect node to the list contract.

    A fresh dict is returned; the input is never mutated.
    """
    dropped: list[str] = []
    cleaned = _sanitise_schema_node(schema or {}, dropped, "")
    if dropped:
        logger.warning(
            "Removed schema keyword(s) the Gemini Developer API rejects: %s. Update the stored "
            "response schema (or re-seed the prompt template) to stop this.",
            ", ".join(dropped),
        )
    return cleaned


def _upgrade_item_specifics(schema: dict[str, Any]) -> dict[str, Any]:
    """Give a pre-array ``item_specifics`` node the canonical list-of-pairs shape.

    A ``prompt_templates`` row seeded before the list contract still describes the aspects as a
    free-form object. Sanitising makes that request legal, but a schema with no property names
    leaves the model nothing to fill and it answers with an empty map (measured live), silently
    costing every listing its aspects. Replacing the node is safe because the old shape cannot be
    sent at all, and :class:`VisionResult` still accepts an object if a model insists.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    node = properties.get("item_specifics")
    if not isinstance(node, dict) or node.get("type") == "array":
        return schema

    logger.info("Upgraded a stored item_specifics schema to the list-of-pairs contract")
    return {
        **schema,
        "properties": {**properties, "item_specifics": copy.deepcopy(ITEM_SPECIFICS_SCHEMA)},
    }


def prepare_response_schema(schema: dict[str, Any] | None) -> dict[str, Any]:
    """Turn a stored/edited schema into one the Gemini Developer API accepts.

    The two steps that make a legacy ``prompt_templates`` row usable: upgrade the aspect node to
    the list-of-pairs contract, then strip the keywords the Developer API only supports in
    Vertex/Enterprise mode. Applied by :class:`VisionRequest`, so no provider can be handed a
    schema that fails before the call is made. The input is never mutated.
    """
    return sanitise_response_schema(_upgrade_item_specifics(schema or {}))


@dataclass(frozen=True, slots=True)
class VisionRequest:
    """A fully rendered request — what a provider actually sends."""

    system_prompt: str
    user_prompt: str
    images: tuple[ImageInput, ...]
    response_schema: dict[str, Any]
    model: str | None = None
    prompt_version: str | None = None
    temperature: float | None = None

    def __post_init__(self) -> None:
        """Guarantee the schema is one the Developer API accepts, whoever built the request.

        Preparation happens here rather than in the Gemini adapter so that *every* provider (and
        every test) sees the same schema, and a stored ``prompt_templates`` row can never cause a
        request that fails before it is sent.
        """
        object.__setattr__(self, "response_schema", prepare_response_schema(self.response_schema))


@dataclass(frozen=True, slots=True)
class VisionResponse:
    """A validated result plus the telemetry that lands on ``ai_generations``."""

    result: VisionResult
    raw_response: str
    latency_ms: int
    model: str
    provider: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 1


@dataclass(frozen=True, slots=True)
class AspectFillResponse:
    """A validated aspect-fill answer plus the telemetry the budget needs."""

    result: AspectFillResult
    raw_response: str
    latency_ms: int
    model: str
    provider: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 1


@dataclass(frozen=True, slots=True)
class IdentifyResponse:
    """A validated identify answer plus the telemetry the budget needs."""

    result: ModelIdentification
    raw_response: str
    latency_ms: int
    model: str
    provider: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 1


@dataclass(frozen=True, slots=True)
class LookupResponse:
    """A validated grounded-lookup answer plus its telemetry.

    ``grounded`` records whether the request actually carried the web-search tool: the schema
    fallback retries without a ``response_schema`` but never without grounding, so a ``False``
    here means the provider answered ungrounded and the facts must be discarded by the caller.
    """

    result: ResolvedFacts
    raw_response: str
    latency_ms: int
    model: str
    provider: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 1
    grounded: bool = True


class VisionProvider(Protocol):
    """What ``ai_service`` needs from any provider (Gemini, the fake, a future model)."""

    name: str

    @property
    def default_model(self) -> str:  # pragma: no cover - protocol declaration
        ...

    def generate(self, request: VisionRequest) -> VisionResponse:  # pragma: no cover
        ...

    def generate_aspects(self, request: VisionRequest) -> AspectFillResponse:  # pragma: no cover
        """Text-only call that answers missing item specifics (``images=()``)."""
        ...

    def identify(self, request: VisionRequest) -> IdentifyResponse:  # pragma: no cover
        """Vision call that transcribes the model/part/regulator codes printed on the photos."""
        ...

    def lookup(self, request: VisionRequest) -> LookupResponse:  # pragma: no cover
        """Grounded (web-search) call that verifies what a printed code identifies."""
        ...


def strip_code_fence(raw: str) -> str:
    """Remove a ```json … ``` wrapper the model may have added despite instructions."""
    return _FENCE_RE.sub("", raw.strip()).strip()


def parse_vision_result(raw: str) -> VisionResult:
    """Turn raw model text into a :class:`VisionResult` or raise ``VisionSchemaError``."""
    if not raw or not raw.strip():
        raise VisionSchemaError("The model returned an empty response.")
    payload = strip_code_fence(raw)
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise VisionSchemaError(f"The model returned invalid JSON: {exc.msg}") from exc
    if not isinstance(decoded, dict):
        raise VisionSchemaError("The model returned JSON that is not an object.")
    try:
        return VisionResult.model_validate(decoded)
    except ValidationError as exc:
        errors = exc.errors()
        first = errors[0] if errors else {"msg": "invalid payload", "loc": ()}
        location = ".".join(str(part) for part in first.get("loc", ())) or "result"
        raise VisionSchemaError(
            f"The model response does not match the schema ({location}: {first.get('msg')})."
        ) from exc


def parse_aspect_fill_result(raw: str) -> AspectFillResult:
    """Turn the aspect-fill call's raw text into an :class:`AspectFillResult` or raise."""
    if not raw or not raw.strip():
        raise VisionSchemaError("The model returned an empty response.")
    payload = strip_code_fence(raw)
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise VisionSchemaError(f"The model returned invalid JSON: {exc.msg}") from exc
    if not isinstance(decoded, dict):
        raise VisionSchemaError("The model returned JSON that is not an object.")
    try:
        return AspectFillResult.model_validate(decoded)
    except ValidationError as exc:
        errors = exc.errors()
        first = errors[0] if errors else {"msg": "invalid payload", "loc": ()}
        location = ".".join(str(part) for part in first.get("loc", ())) or "result"
        raise VisionSchemaError(
            f"The model response does not match the schema ({location}: {first.get('msg')})."
        ) from exc


def _decode_json_object(raw: str) -> dict[str, Any]:
    """Decode a model answer into a JSON object or raise ``VisionSchemaError``."""
    if not raw or not raw.strip():
        raise VisionSchemaError("The model returned an empty response.")
    payload = strip_code_fence(raw)
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise VisionSchemaError(f"The model returned invalid JSON: {exc.msg}") from exc
    if not isinstance(decoded, dict):
        raise VisionSchemaError("The model returned JSON that is not an object.")
    return decoded


def _validation_message(exc: ValidationError) -> str:
    """The first Pydantic error as one readable line, in the shape the tests assert on."""
    errors = exc.errors()
    first = errors[0] if errors else {"msg": "invalid payload", "loc": ()}
    location = ".".join(str(part) for part in first.get("loc", ())) or "result"
    return f"The model response does not match the schema ({location}: {first.get('msg')})."


def parse_identification(raw: str) -> ModelIdentification:
    """Turn the identify pass's raw text into a :class:`ModelIdentification` or raise."""
    decoded = _decode_json_object(raw)
    try:
        return ModelIdentification.model_validate(decoded)
    except ValidationError as exc:
        raise VisionSchemaError(_validation_message(exc)) from exc


def parse_lookup_result(raw: str) -> ResolvedFacts:
    """Turn the grounded lookup's raw text into :class:`ResolvedFacts` or raise.

    Only the *shape* is validated here: whether the answer is trustworthy is
    :func:`app.services.model_lookup.validate_facts`' job, because that needs the candidate
    codes the request was built from.
    """
    decoded = _decode_json_object(raw)
    try:
        return ResolvedFacts.model_validate(decoded)
    except ValidationError as exc:
        raise VisionSchemaError(_validation_message(exc)) from exc


ResponseT = TypeVar(
    "ResponseT", VisionResponse, AspectFillResponse, IdentifyResponse, LookupResponse
)

#: Upper bound for one backoff sleep (seconds) when the caller configures none.
MAX_BACKOFF_SECONDS = 12.0


def retry_after_seconds(value: str | None) -> float | None:
    """``Retry-After`` header → seconds, or ``None`` when it is absent or unusable.

    Both wire forms are understood: a number of seconds (negatives clamp to ``0.0``) and an
    HTTP-date (converted to a delay from *now*, clamped at ``0.0`` when it is already past).
    Anything else — a blank header, junk, an unparseable date — yields ``None`` instead of
    raising, because a malformed header must never turn a retryable ``429`` into a crash.
    """
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return max(float(raw), 0.0)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def model_attempt_order(primary: str | None, fallback: str | None = None) -> list[str]:
    """The models to try, in order: the primary and (when configured) one fallback.

    Blanks are dropped and duplicates collapse, so a ``GEMINI_FALLBACK_MODEL`` that names the
    primary model is a no-op rather than a second identical round of paid attempts.
    """
    names: list[str] = []
    for name in (primary, fallback):
        cleaned = (name or "").strip()
        if cleaned and cleaned not in names:
            names.append(cleaned)
    return names


def _backoff_delay(
    index: int,
    *,
    backoff_seconds: float,
    max_backoff_seconds: float,
    jitter: float,
    rng: random.Random,
    retry_after: float | None,
) -> float:
    """Delay before retry ``index`` (1-based), with jitter and any server-supplied hint.

    Exponential: ``backoff_seconds * 2 ** (index - 1)``, capped at ``max_backoff_seconds``, then
    scaled by a random factor in ``[1 - jitter, 1]`` so a batch of products that hit the same
    outage does not march back in lockstep. A ``Retry-After`` hint is applied *after* the
    jitter, so the server's own instruction is honoured in full (capped at the same ceiling).
    """
    cap = max(float(max_backoff_seconds), 0.0)
    delay = min(max(float(backoff_seconds), 0.0) * (2 ** (index - 1)), cap)
    fraction = min(max(float(jitter), 0.0), 1.0)
    if fraction and delay > 0:
        delay *= 1.0 - fraction * rng.random()
    if retry_after is not None:
        delay = max(delay, min(max(float(retry_after), 0.0), cap))
    return max(delay, 0.0)


def _run_attempts(
    attempt: Callable[[], ResponseT],
    *,
    max_retries: int,
    backoff_seconds: float,
    max_backoff_seconds: float,
    jitter: float,
    rng: random.Random,
    sleep: Callable[[float], None],
) -> ResponseT:
    """One model's retry loop: ``attempt`` until it answers or the retries are spent."""
    attempts = max(1, max_retries + 1)
    last_error: VisionError | None = None

    for index in range(attempts):
        if index:
            delay = _backoff_delay(
                index,
                backoff_seconds=backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
                jitter=jitter,
                rng=rng,
                retry_after=getattr(last_error, "retry_after", None),
            )
            logger.warning(
                "Vision retry %s/%s in %.2fs after %s",
                index,
                attempts - 1,
                delay,
                getattr(last_error, "code", "VISION_ERROR"),
            )
            if delay > 0:
                sleep(delay)
        try:
            return attempt()
        except VisionError as exc:
            last_error = exc
            logger.warning(
                "Vision attempt %s/%s failed (%s): %s", index + 1, attempts, exc.code, exc
            )
            if isinstance(exc, VisionProviderError) and not exc.retryable:
                logger.warning(
                    "Vision provider answered HTTP %s; a permanent failure is not retried",
                    exc.status_code,
                )
                break

    assert last_error is not None  # the loop always runs at least once
    # Let callers report how many provider calls a failure actually cost (budget/telemetry).
    last_error.attempts = index + 1
    raise last_error


def _may_fall_back(exc: VisionError) -> bool:
    """Only ``429``/``503`` justify another model; anything else would fail the same way."""
    return isinstance(exc, VisionProviderError) and exc.status_code in FALLBACK_STATUS_CODES


def _counting_attempt(
    attempt: Callable[[], ResponseT], calls: list[int]
) -> Callable[[], ResponseT]:
    """Stamp each answer with the running attempt number: every attempt is a metered call."""

    def counted() -> ResponseT:
        calls[0] += 1
        return replace(attempt(), attempts=calls[0])

    return counted


def _model_attempt(
    attempt_for_model: Callable[[str], ResponseT], model: str, calls: list[int]
) -> Callable[[], ResponseT]:
    """Bind one model to the shared call counter so ``attempts`` counts every metered call."""
    return _counting_attempt(lambda: attempt_for_model(model), calls)


def run_with_resilience(
    attempt_for_model: Callable[[str], ResponseT],
    *,
    models: Sequence[str],
    max_retries: int,
    fallback_max_retries: int = 0,
    backoff_seconds: float = 2.0,
    max_backoff_seconds: float = MAX_BACKOFF_SECONDS,
    jitter: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> ResponseT:
    """Call ``attempt_for_model`` until one model yields a validated response.

    ``models`` is the try order: the first entry is the primary model, any later entry is a
    fallback that is only reached when the previous model spent its retries on a **transient**
    failure (``429``/``503`` — see :data:`FALLBACK_STATUS_CODES`). A schema error or a
    permanent HTTP status never moves to another model: a different model would fail the same
    way, or worse, paper over a misconfigured request.

    Every attempt is a metered, billable call, so ``attempts`` on the returned response (or on
    the raised error) counts all calls across all models and the daily budget stays honest.
    """
    names: list[str] = []
    for name in models:
        cleaned = (name or "").strip()
        if cleaned and cleaned not in names:
            names.append(cleaned)
    if not names:
        raise ValueError("run_with_resilience needs at least one model name.")

    random_source = rng or random.Random()
    calls = [0]

    for position, model in enumerate(names):
        try:
            return _run_attempts(
                _model_attempt(attempt_for_model, model, calls),
                max_retries=max_retries if position == 0 else fallback_max_retries,
                backoff_seconds=backoff_seconds,
                max_backoff_seconds=max_backoff_seconds,
                jitter=jitter,
                rng=random_source,
                sleep=sleep,
            )
        except VisionError as exc:
            exc.attempts = calls[0]
            next_model = names[position + 1] if position + 1 < len(names) else None
            if next_model is None or not _may_fall_back(exc):
                raise
            logger.warning(
                "Vision model %s is unavailable (HTTP %s after %s call(s)); falling back to %s",
                model,
                getattr(exc, "status_code", None),
                calls[0],
                next_model,
            )

    raise AssertionError("unreachable: the last model always returns or raises")  # pragma: no cover


def run_with_retries(
    attempt: Callable[[], ResponseT],
    *,
    max_retries: int,
    sleep: Callable[[float], None] = time.sleep,
    backoff_seconds: float = 2.0,
    max_backoff_seconds: float = MAX_BACKOFF_SECONDS,
    jitter: float = 0.5,
    rng: random.Random | None = None,
) -> ResponseT:
    """Call ``attempt`` until it yields a validated response (one model, no fallback).

    ``attempt`` is expected to raise :class:`VisionSchemaError` (unusable answer) or
    :class:`VisionProviderError` (transport failure); both are retried, because a model
    that emits malformed JSON once usually gets it right on the second try. A provider error
    carrying a permanent HTTP status (:attr:`VisionProviderError.retryable` is ``False``) is
    raised at once, without sleeping. When the retries are spent the last error is re-raised
    so the caller can record it. :func:`run_with_resilience` is the model-aware superset.
    """
    return _run_attempts(
        _counting_attempt(attempt, [0]),
        max_retries=max_retries,
        backoff_seconds=backoff_seconds,
        max_backoff_seconds=max_backoff_seconds,
        jitter=jitter,
        rng=rng or random.Random(),
        sleep=sleep,
    )


def summarise_images(images: Sequence[ImageInput]) -> list[int]:
    """Photo ids in send order — persisted as ``ai_generations.photo_ids``."""
    return [image.photo_id for image in images]


__all__ = [
    "DESCRIPTION_HARD_LIMIT",
    "DEVELOPER_API_UNSUPPORTED_SCHEMA_KEYWORDS",
    "FALLBACK_STATUS_CODES",
    "ITEM_SPECIFICS_LIMIT",
    "ITEM_SPECIFICS_SCHEMA",
    "MAX_BACKOFF_SECONDS",
    "MAX_CODE_CHARS",
    "MAX_IDENTIFIED_ITEMS",
    "MAX_ITEM_QUANTITY",
    "MAX_LOOKUP_SOURCES",
    "MAX_PRINTED_CODES",
    "RETRYABLE_STATUS_CODES",
    "AspectFillResponse",
    "AspectFillResult",
    "AspectHint",
    "IdentifiedItem",
    "IdentifyResponse",
    "ImageInput",
    "ItemSpecific",
    "ListingContext",
    "LookupResponse",
    "ModelIdentification",
    "ResolvedFacts",
    "ResolvedItem",
    "TITLE_HARD_LIMIT",
    "VisionError",
    "VisionGroundingUnsupportedError",
    "VisionProvider",
    "VisionProviderError",
    "VisionRequest",
    "VisionResponse",
    "VisionResult",
    "VisionSchemaError",
    "model_attempt_order",
    "parse_aspect_fill_result",
    "parse_identification",
    "parse_lookup_result",
    "parse_vision_result",
    "prepare_response_schema",
    "retry_after_seconds",
    "run_with_resilience",
    "run_with_retries",
    "sanitise_response_schema",
    "strip_code_fence",
    "summarise_images",
]
