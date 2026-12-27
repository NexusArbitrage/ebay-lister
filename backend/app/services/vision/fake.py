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
from collections.abc import Callable
from typing import Any, TypeVar

from app.core.config import Settings, get_settings
from app.services.vision.base import (
    AspectFillResponse,
    AspectFillResult,
    IdentifyResponse,
    LookupResponse,
    VisionGroundingUnsupportedError,
    VisionProvider,
    VisionProviderError,
    VisionRequest,
    VisionResponse,
    model_attempt_order,
    parse_aspect_fill_result,
    parse_identification,
    parse_lookup_result,
    parse_vision_result,
    run_with_resilience,
)

_ResponseT = TypeVar(
    "_ResponseT", VisionResponse, AspectFillResponse, IdentifyResponse, LookupResponse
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

#: What the fake "reads" on the label photos. Empty by default: a test that wants the
#: identify → resolve path to run scripts its own payload, so every other test keeps drafting
#: from the photos alone and pays for one identify call and no lookup.
DEFAULT_IDENTIFY_PAYLOAD: dict[str, Any] = {
    "printed_codes": [],
    "brand": None,
    "product_type": None,
    "label_visible": False,
    "confidence": 0.0,
}

#: What the fake grounded lookup answers when no payload override is supplied: no match.
DEFAULT_LOOKUP_PAYLOAD: dict[str, Any] = {
    "matched": False,
    "matched_code": None,
    "product_name": None,
    "brand": None,
    "generation": None,
    "mpn": None,
    "specs": [],
    "sources": [],
    "confidence": 0.0,
}


class FakeVisionProvider(VisionProvider):
    """A provider that answers from :data:`DEFAULT_PAYLOAD`.

    ``transient_attempts`` / ``error_attempts`` / ``invalid_attempts`` make the first N calls
    fail in a specific way, which is how the retry, fallback and ``status=ERROR`` paths are
    tested offline: a transient failure carries HTTP ``503`` (retried, and the trigger for the
    fallback model), an error is a transport failure with no status, and an invalid answer is
    prose instead of JSON.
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
        transient_attempts: int = 0,
        aspect_error_attempts: int = 0,
        aspect_transient_attempts: int = 0,
        latency_ms: int = 12,
        identify_payload: dict[str, Any] | None = None,
        lookup_payload: dict[str, Any] | None = None,
        identify_error_attempts: int = 0,
        identify_invalid_attempts: int = 0,
        lookup_error_attempts: int = 0,
        lookup_invalid_attempts: int = 0,
        lookup_unsupported_attempts: int = 0,
    ) -> None:
        self._settings = settings or get_settings()
        self._payload = payload or DEFAULT_PAYLOAD
        self._aspect_payload = aspect_payload or DEFAULT_ASPECT_FILL_PAYLOAD
        # Public and swappable: a test that scripts a second unit's label mid-test just
        # reassigns it, without rebuilding the provider (which would reset the call counters).
        self.identify_payload = (
            identify_payload if identify_payload is not None else DEFAULT_IDENTIFY_PAYLOAD
        )
        self.lookup_payload = (
            lookup_payload if lookup_payload is not None else DEFAULT_LOOKUP_PAYLOAD
        )
        self.invalid_attempts = invalid_attempts
        self.error_attempts = error_attempts
        self.transient_attempts = transient_attempts
        self.aspect_error_attempts = aspect_error_attempts
        self.aspect_transient_attempts = aspect_transient_attempts
        # The pre-pass knobs are per call type, so a test that scripts "the first draft fails"
        # keeps meaning exactly that: the draft's counters are untouched by identify/lookup.
        self.identify_error_attempts = identify_error_attempts
        self.identify_invalid_attempts = identify_invalid_attempts
        self.lookup_error_attempts = lookup_error_attempts
        self.lookup_invalid_attempts = lookup_invalid_attempts
        self.lookup_unsupported_attempts = lookup_unsupported_attempts
        self.latency_ms = latency_ms
        #: Draft (``generate``) calls only, so existing failure scripts keep their numbering.
        self.calls = 0
        self.aspect_calls = 0
        self.identify_calls = 0
        self.lookup_calls = 0

    @property
    def default_model(self) -> str:
        return f"fake-{self._settings.gemini_prompt_version}"

    def reset(self) -> None:
        """Zero the call counters (tests assert on them, so they must be resettable)."""
        self.calls = 0
        self.aspect_calls = 0
        self.identify_calls = 0
        self.lookup_calls = 0

    def generate(self, request: VisionRequest) -> VisionResponse:
        return self._resilient(
            lambda model: self._attempt(request, model),
            models=self._models_for(request),
        )

    def _attempt(self, request: VisionRequest, model: str) -> VisionResponse:
        self.calls += 1
        started = time.perf_counter()

        if self.calls <= self.transient_attempts:
            raise VisionProviderError(
                f"Fake 503 UNAVAILABLE (attempt {self.calls}).", status_code=503
            )
        if self.calls <= self.transient_attempts + self.error_attempts:
            raise VisionProviderError(f"Fake transport failure (attempt {self.calls}).")

        if self.calls <= self.transient_attempts + self.error_attempts + self.invalid_attempts:
            raw = "Sure! Here is the listing you asked for, in prose rather than JSON."
        else:
            raw = json.dumps(self._payload)

        result = parse_vision_result(raw)
        elapsed_ms = int((time.perf_counter() - started) * 1000) + self.latency_ms
        return VisionResponse(
            result=result,
            raw_response=raw,
            latency_ms=elapsed_ms,
            model=model,
            provider=self.name,
            input_tokens=len(request.user_prompt) // 4 + 258 * max(len(request.images), 1),
            output_tokens=len(raw) // 4,
        )

    # -- text-only aspect fill (Session B) ------------------------------- #
    def generate_aspects(self, request: VisionRequest) -> AspectFillResponse:
        return self._resilient(
            lambda model: self._aspect_attempt(request, model),
            models=self._models_for(request),
        )

    def _aspect_attempt(self, request: VisionRequest, model: str) -> AspectFillResponse:
        self.aspect_calls += 1
        started = time.perf_counter()
        if self.aspect_calls <= self.aspect_transient_attempts:
            raise VisionProviderError(
                f"Fake aspect-fill 503 UNAVAILABLE (attempt {self.aspect_calls}).",
                status_code=503,
            )
        if self.aspect_calls <= self.aspect_transient_attempts + self.aspect_error_attempts:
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
            model=model,
            provider=self.name,
            input_tokens=len(request.user_prompt) // 4,
            output_tokens=len(raw) // 4,
        )

    # -- printed-code identification (prompt v5) -------------------------- #
    def identify(self, request: VisionRequest) -> IdentifyResponse:
        return self._resilient(
            lambda model: self._identify_attempt(request, model),
            models=self._models_for(request),
        )

    def _identify_attempt(self, request: VisionRequest, model: str) -> IdentifyResponse:
        self.identify_calls += 1
        started = time.perf_counter()
        if self.identify_calls <= self.identify_error_attempts:
            raise VisionProviderError(
                f"Fake identify transport failure (attempt {self.identify_calls})."
            )
        if self.identify_calls <= self.identify_error_attempts + self.identify_invalid_attempts:
            raw = "I can see a label, but here it is in prose rather than JSON."
        else:
            raw = json.dumps(self.identify_payload)
        result = parse_identification(raw)
        elapsed_ms = int((time.perf_counter() - started) * 1000) + self.latency_ms
        return IdentifyResponse(
            result=result,
            raw_response=raw,
            latency_ms=elapsed_ms,
            model=model,
            provider=self.name,
            input_tokens=len(request.user_prompt) // 4 + 258 * max(len(request.images), 1),
            output_tokens=len(raw) // 4,
        )

    # -- grounded model lookup (prompt v5) -------------------------------- #
    def lookup(self, request: VisionRequest) -> LookupResponse:
        return self._resilient(
            lambda model: self._lookup_attempt(request, model),
            models=self._models_for(request),
        )

    def _lookup_attempt(self, request: VisionRequest, model: str) -> LookupResponse:
        self.lookup_calls += 1
        started = time.perf_counter()
        if self.lookup_calls <= self.lookup_unsupported_attempts:
            raise VisionGroundingUnsupportedError(
                f"Fake model {model} cannot run a grounded lookup."
            )
        if self.lookup_calls <= self.lookup_error_attempts:
            raise VisionProviderError(
                f"Fake lookup transport failure (attempt {self.lookup_calls})."
            )
        if self.lookup_calls <= self.lookup_error_attempts + self.lookup_invalid_attempts:
            raw = "According to a shop page, it is probably the newer version."
        else:
            raw = json.dumps(self.lookup_payload)
        result = parse_lookup_result(raw)
        elapsed_ms = int((time.perf_counter() - started) * 1000) + self.latency_ms
        return LookupResponse(
            result=result,
            raw_response=raw,
            latency_ms=elapsed_ms,
            model=model,
            provider=self.name,
            input_tokens=len(request.user_prompt) // 4,
            output_tokens=len(raw) // 4,
            grounded=True,
        )

    # -- shared retry plumbing ------------------------------------------- #
    def _models_for(self, request: VisionRequest) -> list[str]:
        """Try order: the requested (or default) model, then ``GEMINI_FALLBACK_MODEL``."""
        return model_attempt_order(
            request.model or self.default_model, self._settings.gemini_fallback_model
        )

    def _resilient(
        self, attempt_for_model: Callable[[str], _ResponseT], *, models: list[str]
    ) -> _ResponseT:
        """The production retry policy, minus the wall-clock wait (offline tests never sleep)."""
        return run_with_resilience(
            attempt_for_model,
            models=models,
            max_retries=self._settings.gemini_max_retries,
            fallback_max_retries=self._settings.gemini_fallback_max_retries,
            backoff_seconds=self._settings.gemini_retry_backoff_seconds,
            max_backoff_seconds=self._settings.gemini_retry_max_backoff_seconds,
            jitter=self._settings.gemini_retry_jitter,
            sleep=lambda _seconds: None,
        )


__all__ = [
    "DEFAULT_ASPECT_FILL_PAYLOAD",
    "DEFAULT_IDENTIFY_PAYLOAD",
    "DEFAULT_LOOKUP_PAYLOAD",
    "DEFAULT_PAYLOAD",
    "FakeVisionProvider",
]
