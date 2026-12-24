"""Retry, backoff, ``Retry-After`` and fallback-model behaviour of the vision layer.

The retry loop lives in :func:`app.services.vision.base.run_with_resilience`, so prompts,
``VisionRequest``, ``VisionResult`` and the response schema are untouched by design. These
tests drive that loop directly — with an injected ``sleep`` and a seeded ``rng``, so no test
ever waits — and then through :class:`GeminiVisionProvider` with only the network call
replaced by scripted outcomes, which is what proves the adapter classifies a real
``google.genai.errors.APIError`` and wires ``GEMINI_FALLBACK_MODEL`` in.
"""

from __future__ import annotations

import json
import random
import time
from email.utils import formatdate
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.core.config import Settings, get_settings
from app.services.vision.base import (
    AspectFillResponse,
    VisionError,
    VisionProviderError,
    VisionRequest,
    VisionResponse,
    VisionSchemaError,
    model_attempt_order,
    parse_vision_result,
    retry_after_seconds,
    run_with_resilience,
    run_with_retries,
)
from app.services.vision.fake import DEFAULT_ASPECT_FILL_PAYLOAD, DEFAULT_PAYLOAD
from app.services.vision.gemini import GeminiVisionProvider


def response_for(model: str = "primary") -> VisionResponse:
    """A valid response, as a successful attempt would return it."""
    return VisionResponse(
        result=parse_vision_result(json.dumps(DEFAULT_PAYLOAD)),
        raw_response=json.dumps(DEFAULT_PAYLOAD),
        latency_ms=5,
        model=model,
        provider="test",
    )


def scripted(outcomes: list[Any]) -> Any:
    """An ``attempt`` callable that plays ``outcomes`` in order (raising exceptions)."""

    def attempt() -> VisionResponse:
        outcome = outcomes.pop(0)
        if isinstance(outcome, VisionError):
            raise outcome
        return outcome

    return attempt


# --------------------------------------------------------------------------- #
# Configuration defaults and Retry-After parsing
# --------------------------------------------------------------------------- #
def test_the_backoff_policy_defaults_are_the_documented_ones() -> None:
    fields = Settings.model_fields

    assert fields["gemini_max_retries"].default == 2
    assert fields["gemini_fallback_max_retries"].default == 1
    assert fields["gemini_retry_backoff_seconds"].default == 2.0
    assert fields["gemini_retry_max_backoff_seconds"].default == 12.0
    assert fields["gemini_retry_jitter"].default == 0.5
    assert fields["gemini_fallback_model"].default == ""


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("3", 3.0),
        (" 1.5 ", 1.5),
        ("0", 0.0),
        ("-4", 0.0),  # a negative hint is nonsense; clamp rather than sleep backwards
        ("Thu, 01 Jan 1970 00:00:00 GMT", 0.0),  # a date in the past: no delay
        ("soon", None),  # malformed: ignored, never raises
        ("", None),
        (None, None),
    ],
)
def test_retry_after_seconds_parses_both_wire_forms(
    header: str | None, expected: float | None
) -> None:
    assert retry_after_seconds(header) == expected


def test_retry_after_seconds_accepts_an_http_date_in_the_future() -> None:
    header = formatdate(time.time() + 5, usegmt=True)

    parsed = retry_after_seconds(header)

    assert parsed is not None
    assert 0.0 < parsed <= 5.0


# --------------------------------------------------------------------------- #
# Backoff shape
# --------------------------------------------------------------------------- #
def test_a_503_is_retried_until_the_model_answers() -> None:
    sleeps: list[float] = []
    attempt = scripted(
        [
            VisionProviderError("503 UNAVAILABLE", status_code=503),
            VisionProviderError("503 UNAVAILABLE", status_code=503),
            response_for(),
        ]
    )

    response = run_with_retries(
        attempt,
        max_retries=2,
        backoff_seconds=2.0,
        max_backoff_seconds=12.0,
        jitter=0.5,
        rng=random.Random(7),
        sleep=sleeps.append,
    )

    assert response.attempts == 3
    # 2s and 4s of exponential growth, each scaled by a factor in [1 - jitter, 1] = [0.5, 1].
    assert len(sleeps) == 2
    assert 1.0 <= sleeps[0] <= 2.0
    assert 2.0 <= sleeps[1] <= 4.0
    # The jitter comes from the injected rng, so the delays are reproducible, not wall-clock luck.
    rng = random.Random(7)
    assert sleeps == pytest.approx(
        [2.0 * (1 - 0.5 * rng.random()), 4.0 * (1 - 0.5 * rng.random())]
    )


def test_without_jitter_the_delay_is_pure_exponential_and_capped() -> None:
    sleeps: list[float] = []
    attempt = scripted([VisionProviderError("503 UNAVAILABLE", status_code=503)] * 5)

    with pytest.raises(VisionProviderError):
        run_with_retries(
            attempt,
            max_retries=4,
            backoff_seconds=2.0,
            max_backoff_seconds=5.0,
            jitter=0.0,
            sleep=sleeps.append,
        )

    assert sleeps == [2.0, 4.0, 5.0, 5.0]


def test_a_retry_after_hint_is_honoured_and_capped_by_the_ceiling() -> None:
    sleeps: list[float] = []
    attempt = scripted(
        [
            VisionProviderError("429 RESOURCE_EXHAUSTED", status_code=429, retry_after=7.0),
            # Google can ask for minutes; the ceiling is what keeps a bulk run moving.
            VisionProviderError("429 RESOURCE_EXHAUSTED", status_code=429, retry_after=600.0),
            response_for(),
        ]
    )

    run_with_retries(
        attempt,
        max_retries=2,
        backoff_seconds=2.0,
        max_backoff_seconds=12.0,
        jitter=0.5,
        rng=random.Random(1),
        sleep=sleeps.append,
    )

    # 7s is above the jittered exponential (1-2s) so the hint wins; 600s is capped at 12s.
    assert sleeps == [7.0, 12.0]


# --------------------------------------------------------------------------- #
# Which failures are retried at all
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_transient_statuses_are_retried(status: int) -> None:
    sleeps: list[float] = []
    attempt = scripted([VisionProviderError(f"{status} transient", status_code=status)] * 3)

    with pytest.raises(VisionProviderError) as excinfo:
        run_with_retries(
            attempt, max_retries=2, backoff_seconds=2.0, jitter=0.0, sleep=sleeps.append
        )

    assert sleeps == [2.0, 4.0]
    assert excinfo.value.attempts == 3
    assert excinfo.value.retryable is True


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_a_permanent_status_is_raised_at_once_without_sleeping(status: int) -> None:
    calls = 0
    sleeps: list[float] = []

    def attempt() -> VisionResponse:
        nonlocal calls
        calls += 1
        raise VisionProviderError(f"{status} refused", status_code=status)

    with pytest.raises(VisionProviderError) as excinfo:
        run_with_retries(attempt, max_retries=2, sleep=sleeps.append)

    assert calls == 1
    assert sleeps == []
    assert excinfo.value.attempts == 1
    assert excinfo.value.status_code == status
    assert excinfo.value.retryable is False
    # The error code the generation row records does not change: no new code, no new UI path.
    assert excinfo.value.code == "VISION_PROVIDER_ERROR"


def test_a_transport_failure_without_a_status_is_still_retried() -> None:
    attempt = scripted([VisionProviderError("connection reset by peer")] * 3)

    with pytest.raises(VisionProviderError) as excinfo:
        run_with_retries(
            attempt, max_retries=2, backoff_seconds=0.0, sleep=lambda _seconds: None
        )

    assert excinfo.value.attempts == 3
    assert excinfo.value.status_code is None
    assert excinfo.value.retryable is True
    assert excinfo.value.code == "VISION_PROVIDER_ERROR"


def test_a_schema_error_is_still_retried() -> None:
    attempt = scripted([VisionSchemaError("invalid JSON"), response_for()])

    response = run_with_retries(attempt, max_retries=2, backoff_seconds=0.0, sleep=lambda _s: None)

    assert response.attempts == 2


# --------------------------------------------------------------------------- #
# Fallback model
# --------------------------------------------------------------------------- #
def test_the_fallback_model_is_only_reached_after_the_primary_spends_its_retries() -> None:
    seen: list[str] = []
    sleeps: list[float] = []

    def attempt_for_model(model: str) -> VisionResponse:
        seen.append(model)
        raise VisionProviderError("503 UNAVAILABLE", status_code=503)

    with pytest.raises(VisionProviderError) as excinfo:
        run_with_resilience(
            attempt_for_model,
            models=["primary", "fallback"],
            max_retries=2,
            fallback_max_retries=1,
            backoff_seconds=2.0,
            jitter=0.0,
            sleep=sleeps.append,
        )

    assert seen == ["primary", "primary", "primary", "fallback", "fallback"]
    # 2s + 4s on the primary, 2s on the fallback's single retry; switching costs no extra sleep.
    assert sleeps == [2.0, 4.0, 2.0]
    # Five billable calls, all of them reported so the daily budget cannot under-count.
    assert excinfo.value.attempts == 5
    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "VISION_PROVIDER_ERROR"


def test_a_fallback_answer_reports_the_total_attempts_across_models() -> None:
    seen: list[str] = []

    def attempt_for_model(model: str) -> VisionResponse:
        seen.append(model)
        if model == "primary":
            raise VisionProviderError("429 RESOURCE_EXHAUSTED", status_code=429)
        return response_for(model)

    response = run_with_resilience(
        attempt_for_model,
        models=["primary", "fallback"],
        max_retries=2,
        fallback_max_retries=1,
        backoff_seconds=0.0,
        sleep=lambda _seconds: None,
    )

    assert seen == ["primary", "primary", "primary", "fallback"]
    assert response.model == "fallback"
    assert response.attempts == 4


@pytest.mark.parametrize(
    ("error", "expected_calls"),
    [
        # A permanent status is not retried, so it never earns a second model either.
        (VisionProviderError("400 INVALID_ARGUMENT", status_code=400), 1),
        (VisionProviderError("500 INTERNAL", status_code=500), 2),
        (VisionProviderError("connection reset by peer"), 2),
        (VisionSchemaError("invalid JSON"), 2),
    ],
)
def test_a_fallback_model_is_reserved_for_capacity_errors(
    error: VisionError, expected_calls: int
) -> None:
    seen: list[str] = []

    def attempt_for_model(model: str) -> VisionResponse:
        seen.append(model)
        raise error

    with pytest.raises(type(error)) as excinfo:
        run_with_resilience(
            attempt_for_model,
            models=["primary", "fallback"],
            max_retries=1,
            fallback_max_retries=1,
            backoff_seconds=0.0,
            sleep=lambda _seconds: None,
        )

    assert seen == ["primary"] * expected_calls
    assert excinfo.value.attempts == expected_calls


@pytest.mark.parametrize(
    ("primary", "fallback", "expected"),
    [
        ("gemini-3.5-flash-lite", "", ["gemini-3.5-flash-lite"]),
        ("gemini-3.5-flash-lite", None, ["gemini-3.5-flash-lite"]),
        ("gemini-3.5-flash-lite", "   ", ["gemini-3.5-flash-lite"]),
        ("gemini-3.5-flash-lite", "gemini-3.5-pro", ["gemini-3.5-flash-lite", "gemini-3.5-pro"]),
        ("gemini-3.5-flash-lite", " gemini-3.5-flash-lite ", ["gemini-3.5-flash-lite"]),
        (None, "gemini-3.5-pro", ["gemini-3.5-pro"]),
        ("", None, []),
    ],
)
def test_model_attempt_order_drops_blanks_and_duplicates(
    primary: str | None, fallback: str | None, expected: list[str]
) -> None:
    assert model_attempt_order(primary, fallback) == expected


def test_the_resilience_loop_needs_at_least_one_model() -> None:
    with pytest.raises(ValueError):
        run_with_resilience(
            lambda _model: response_for(),
            models=["", "  "],
            max_retries=0,
            sleep=lambda _seconds: None,
        )


# --------------------------------------------------------------------------- #
# Gemini adapter: status classification, hints and the fallback model
# --------------------------------------------------------------------------- #
class _StubModels:
    """``client.models`` that plays scripted outcomes and records what was sent."""

    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[str, list[Any], Any]] = []

    def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
        self.calls.append((model, contents, config))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    @property
    def models(self) -> list[str]:
        return [model for model, _contents, _config in self.calls]


def api_error(status: int, *, retry_after: str | None = None) -> Exception:
    """A real ``google.genai.errors.APIError``, shaped as the SDK raises one."""
    from google.genai.errors import APIError

    headers = {} if retry_after is None else {"Retry-After": retry_after}
    request = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta")
    response = httpx.Response(status, headers=headers, request=request)
    body = {
        "error": {
            "code": status,
            "status": "UNAVAILABLE",
            "message": "The model is overloaded. Please try again later.",
        }
    }
    return APIError(status, body, response)


def gemini_answer(payload: dict[str, Any] | None = None) -> Any:
    """What ``client.models.generate_content`` returns on success."""
    return SimpleNamespace(
        text=json.dumps(payload if payload is not None else DEFAULT_PAYLOAD),
        usage_metadata=None,
    )


def gemini_provider(
    outcomes: list[Any], **overrides: Any
) -> tuple[GeminiVisionProvider, _StubModels]:
    """A real adapter whose only fake part is the HTTP call."""
    settings = get_settings().model_copy(
        update={"gemini_api_key": "test-key", **overrides}
    )
    provider = GeminiVisionProvider(settings)
    models = _StubModels(outcomes)
    provider._client = SimpleNamespace(models=models)  # the one test seam
    return provider, models


def vision_request() -> VisionRequest:
    return VisionRequest(
        system_prompt="You write eBay listings.",
        user_prompt="Describe this item from its photos.",
        images=(),
        response_schema={"type": "object"},
        prompt_version="v1",
    )


def test_a_503_is_retried_with_the_same_prompt_and_schema() -> None:
    provider, models = gemini_provider([api_error(503), api_error(503), gemini_answer()])

    response = provider.generate(vision_request())

    assert models.models == ["gemini-3.5-flash-lite"] * 3
    _model, first_contents, first_config = models.calls[0]
    for _model, contents, config in models.calls[1:]:
        assert contents[0].text == first_contents[0].text
        assert config.system_instruction == first_config.system_instruction
        assert config.response_schema == first_config.response_schema
    assert response.model == "gemini-3.5-flash-lite"
    assert response.attempts == 3


def test_a_400_is_not_retried_and_keeps_its_status() -> None:
    provider, models = gemini_provider([api_error(400)])

    with pytest.raises(VisionProviderError) as excinfo:
        provider.generate(vision_request())

    assert models.models == ["gemini-3.5-flash-lite"]
    assert excinfo.value.status_code == 400
    assert excinfo.value.code == "VISION_PROVIDER_ERROR"
    assert excinfo.value.attempts == 1


@pytest.mark.parametrize(
    ("header", "expected"),
    [("3", 3.0), ("1.5", 1.5), ("soon", None), (None, None)],
)
def test_a_429_carries_its_retry_after_hint(header: str | None, expected: float | None) -> None:
    provider, models = gemini_provider([api_error(429, retry_after=header)], gemini_max_retries=0)

    with pytest.raises(VisionProviderError) as excinfo:
        provider.generate(vision_request())

    assert models.models == ["gemini-3.5-flash-lite"]
    assert excinfo.value.status_code == 429
    assert excinfo.value.retry_after == expected


def test_the_configured_fallback_model_is_tried_when_503_persists() -> None:
    provider, models = gemini_provider(
        [api_error(503), api_error(503), api_error(503), gemini_answer()],
        gemini_fallback_model="gemini-3.5-pro",
    )

    response = provider.generate(vision_request())

    assert models.models == [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.5-pro",
    ]
    assert response.model == "gemini-3.5-pro"
    assert response.attempts == 4


def test_aspect_fill_is_retried_and_falls_back_the_same_way() -> None:
    provider, models = gemini_provider(
        [
            api_error(503),
            api_error(503),
            api_error(503),
            gemini_answer(DEFAULT_ASPECT_FILL_PAYLOAD),
        ],
        gemini_fallback_model="gemini-3.5-pro",
    )

    response: AspectFillResponse = provider.generate_aspects(vision_request())

    assert models.models == [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash-lite",
        "gemini-3.5-pro",
    ]
    assert response.model == "gemini-3.5-pro"
    assert response.attempts == 4

