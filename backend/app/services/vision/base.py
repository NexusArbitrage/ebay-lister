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
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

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


class VisionError(Exception):
    """Base class for anything that goes wrong talking to a vision model."""

    code = "VISION_ERROR"


class VisionSchemaError(VisionError):
    """The model answered with something that is not a valid :class:`VisionResult`."""

    code = "VISION_SCHEMA_INVALID"


class VisionProviderError(VisionError):
    """The provider failed in transit (HTTP error, timeout, missing API key)."""

    code = "VISION_PROVIDER_ERROR"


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
    category_hints: tuple[str, ...] = ()
    photo_count: int = 0
    #: Aspect requirements of the picked category. Empty until a category is chosen *and* its
    #: aspects are cached — the first ingest therefore drafts blind, and regenerating after the
    #: operator picks a category is what fills the category-required specifics.
    aspect_hints: tuple[AspectHint, ...] = ()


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


ResponseT = TypeVar("ResponseT", VisionResponse, AspectFillResponse)


def run_with_retries(
    attempt: Callable[[], ResponseT],
    *,
    max_retries: int,
    sleep: Callable[[float], None] = time.sleep,
    backoff_seconds: float = 0.5,
) -> ResponseT:
    """Call ``attempt`` until it yields a validated response.

    ``attempt`` is expected to raise :class:`VisionSchemaError` (unusable answer) or
    :class:`VisionProviderError` (transport failure); both are retried, because a model
    that emits malformed JSON once usually gets it right on the second try. When the
    budget is exhausted the last error is re-raised so the caller can record it.
    """
    attempts = max(1, max_retries + 1)
    last_error: VisionError | None = None

    for index in range(attempts):
        if index:
            sleep(min(backoff_seconds * (2 ** (index - 1)), 5.0))
        try:
            return attempt()
        except VisionError as exc:
            last_error = exc
            logger.warning(
                "Vision attempt %s/%s failed (%s): %s", index + 1, attempts, exc.code, exc
            )

    assert last_error is not None  # the loop always runs at least once
    # Let callers report how many provider calls a failure actually cost (budget/telemetry).
    last_error.attempts = index + 1  # type: ignore[attr-defined]
    raise last_error


def summarise_images(images: Sequence[ImageInput]) -> list[int]:
    """Photo ids in send order — persisted as ``ai_generations.photo_ids``."""
    return [image.photo_id for image in images]


__all__ = [
    "DESCRIPTION_HARD_LIMIT",
    "DEVELOPER_API_UNSUPPORTED_SCHEMA_KEYWORDS",
    "ITEM_SPECIFICS_LIMIT",
    "ITEM_SPECIFICS_SCHEMA",
    "AspectFillResponse",
    "AspectFillResult",
    "AspectHint",
    "ImageInput",
    "ItemSpecific",
    "ListingContext",
    "TITLE_HARD_LIMIT",
    "VisionError",
    "VisionProvider",
    "VisionProviderError",
    "VisionRequest",
    "VisionResponse",
    "VisionResult",
    "VisionSchemaError",
    "parse_aspect_fill_result",
    "parse_vision_result",
    "prepare_response_schema",
    "run_with_retries",
    "sanitise_response_schema",
    "strip_code_fence",
    "summarise_images",
]
