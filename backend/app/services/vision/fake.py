"""Deterministic stand-in provider (``VISION_PROVIDER=fake``).

Used by the test suite and by anyone who wants to exercise the listing pipeline without a
Google key. It is *not* a stub of the pipeline: it runs the same
:func:`~app.services.vision.base.run_with_retries` loop and the same
:func:`~app.services.vision.base.parse_vision_result` validation as the Gemini adapter, so
cache, retry, error-recording and enforcement behave exactly as they do in production —
only the bytes come from this file instead of the network.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any

from app.core.config import Settings, get_settings
from app.services.vision.base import (
    AspectFillResponse,
    AspectFillResult,
    VisionProvider,
    VisionProviderError,
    VisionRequest,
    VisionResponse,
    parse_aspect_fill_result,
    parse_vision_result,
    run_with_retries,
)

#: What the fake "sees" when no payload override is supplied. Deliberately naive copy so
#: that :func:`~app.services.vision.prompts.enforce_listing_rules` has work to do in tests.
DEFAULT_PAYLOAD: dict[str, Any] = {
    "title": "Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee",
    "description": (
        "Black cotton t-shirt with a printed band graphic across the front.\n\n"
        "- Short sleeves\n"
        "- Ribbed crew neck\n"
        "- Single stitch hems\n\n"
        "Light wear to the print, no holes and no stains."
    ),
    "brand": "Screen Stars",
    "category_suggestion": "Men's T-Shirts",
    "suggested_category_id": "15687",
    "item_specifics": [
        {"name": "Brand", "value": "Screen Stars"},
        {"name": "Type", "value": "T-Shirt"},
        {"name": "Size", "value": "L"},
        {"name": "Colour", "value": "Black"},
        {"name": "Material", "value": "Cotton"},
        {"name": "Style", "value": "Graphic Tee"},
        {"name": "Theme", "value": "Music"},
    ],
    "suggested_condition_code": "USED_GOOD",
    "confidence": 0.86,
}

#: What the fake answers for the text-only aspect-fill call (Session B). Deliberately a small
#: fixed map: the service filters it to the missing aspects it asked about and canonicalises
#: selection-only values, so tests can pin "filled" vs "off-list" behaviour offline.
DEFAULT_ASPECT_FILL_PAYLOAD: dict[str, Any] = {
    "item_specifics": [
        {"name": "Brand", "value": "Nike"},
        {"name": "Colour", "value": "Black"},
        {"name": "Material", "value": "Cotton"},
        {"name": "Type", "value": "T-Shirt"},
    ]
}


class FakeVisionProvider(VisionProvider):
    """A provider that answers from :data:`DEFAULT_PAYLOAD`.

    ``invalid_attempts`` / ``error_attempts`` make the first N calls fail in a specific
    way, which is how the retry and ``status=ERROR`` paths are tested offline.
    """

    name = "fake"

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        payload: dict[str, Any] | None = None,
        aspect_payload: dict[str, Any] | None = None,
        invalid_attempts: int = 0,
        error_attempts: int = 0,
        aspect_error_attempts: int = 0,
        latency_ms: int = 12,
    ) -> None:
        self._settings = settings or get_settings()
        self._payload = payload or DEFAULT_PAYLOAD
        self._aspect_payload = aspect_payload or DEFAULT_ASPECT_FILL_PAYLOAD
        self.invalid_attempts = invalid_attempts
        self.error_attempts = error_attempts
        self.aspect_error_attempts = aspect_error_attempts
        self.latency_ms = latency_ms
        self.calls = 0
        self.aspect_calls = 0

    @property
    def default_model(self) -> str:
        return f"fake-{self._settings.gemini_prompt_version}"

    def reset(self) -> None:
        """Zero the call counters (tests assert on them, so they must be resettable)."""
        self.calls = 0
        self.aspect_calls = 0

    def generate(self, request: VisionRequest) -> VisionResponse:
        attempts = 0

        def attempt() -> VisionResponse:
            nonlocal attempts
            attempts += 1
            return replace(self._attempt(request), attempts=attempts)

        return run_with_retries(
            attempt,
            max_retries=self._settings.gemini_max_retries,
            sleep=lambda _seconds: None,
        )

    def _attempt(self, request: VisionRequest) -> VisionResponse:
        self.calls += 1
        started = time.perf_counter()

        if self.calls <= self.error_attempts:
            raise VisionProviderError(f"Fake transport failure (attempt {self.calls}).")

        if self.calls <= self.error_attempts + self.invalid_attempts:
            raw = "Sure! Here is the listing you asked for, in prose rather than JSON."
        else:
            raw = json.dumps(self._payload)

        result = parse_vision_result(raw)
        elapsed_ms = int((time.perf_counter() - started) * 1000) + self.latency_ms
        return VisionResponse(
            result=result,
            raw_response=raw,
            latency_ms=elapsed_ms,
            model=request.model or self.default_model,
            provider=self.name,
            input_tokens=len(request.user_prompt) // 4 + 258 * max(len(request.images), 1),
            output_tokens=len(raw) // 4,
        )

    # -- text-only aspect fill (Session B) ------------------------------- #
    def generate_aspects(self, request: VisionRequest) -> AspectFillResponse:
        attempts = 0

        def attempt() -> AspectFillResponse:
            nonlocal attempts
            attempts += 1
            return replace(self._aspect_attempt(request), attempts=attempts)

        return run_with_retries(
            attempt,
            max_retries=self._settings.gemini_max_retries,
            sleep=lambda _seconds: None,
        )

    def _aspect_attempt(self, request: VisionRequest) -> AspectFillResponse:
        self.aspect_calls += 1
        started = time.perf_counter()
        if self.aspect_calls <= self.aspect_error_attempts:
            raise VisionProviderError(
                f"Fake aspect-fill transport failure (attempt {self.aspect_calls})."
            )
        raw = json.dumps(self._aspect_payload)
        result: AspectFillResult = parse_aspect_fill_result(raw)
        elapsed_ms = int((time.perf_counter() - started) * 1000) + self.latency_ms
        return AspectFillResponse(
            result=result,
            raw_response=raw,
            latency_ms=elapsed_ms,
            model=request.model or self.default_model,
            provider=self.name,
            input_tokens=len(request.user_prompt) // 4,
            output_tokens=len(raw) // 4,
        )


__all__ = ["DEFAULT_ASPECT_FILL_PAYLOAD", "DEFAULT_PAYLOAD", "FakeVisionProvider"]
