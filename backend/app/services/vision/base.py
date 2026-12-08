"""The vision-provider contract: images in, a validated :class:`VisionResult` out.

Everything in ``app.services.vision`` is deliberately free of database and FastAPI
imports — a provider is a pure function of a :class:`VisionRequest`. That keeps the
Gemini adapter swappable for :class:`~app.services.vision.fake.FakeVisionProvider`
(``VISION_PROVIDER=fake``) and makes the retry/schema rules testable without a network
or a session.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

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


class VisionResult(BaseModel):
    """One listing draft as the model must return it.

    The model is given the JSON schema built by
    :func:`app.services.vision.prompts.build_response_schema`, then this model is the
    second, authoritative gate. ``title`` is clamped rather than rejected: a 90-character
    title is a style problem, not a protocol violation, and the deterministic
    post-processor trims it to ``listing.seo_rules.title_max_chars`` anyway.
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
        """Flatten whatever the model sent into ``{aspect: string}`` pairs."""
        if not isinstance(value, dict):
            return {}
        specifics: dict[str, str] = {}
        for raw_key, raw_value in value.items():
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
class ListingContext:
    """Everything the prompt needs besides the photos."""

    sku_code: str
    seo_rules: dict[str, Any] = field(default_factory=dict)
    notes: str | None = None
    product_code: str | None = None
    category_hints: tuple[str, ...] = ()
    photo_count: int = 0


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


class VisionProvider(Protocol):
    """What ``ai_service`` needs from any provider (Gemini, the fake, a future model)."""

    name: str

    @property
    def default_model(self) -> str:  # pragma: no cover - protocol declaration
        ...

    def generate(self, request: VisionRequest) -> VisionResponse:  # pragma: no cover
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


def run_with_retries(
    attempt: Callable[[], VisionResponse],
    *,
    max_retries: int,
    sleep: Callable[[float], None] = time.sleep,
    backoff_seconds: float = 0.5,
) -> VisionResponse:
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
    "ITEM_SPECIFICS_LIMIT",
    "ImageInput",
    "ListingContext",
    "TITLE_HARD_LIMIT",
    "VisionError",
    "VisionProvider",
    "VisionProviderError",
    "VisionRequest",
    "VisionResponse",
    "VisionResult",
    "VisionSchemaError",
    "parse_vision_result",
    "run_with_retries",
    "strip_code_fence",
    "summarise_images",
]
