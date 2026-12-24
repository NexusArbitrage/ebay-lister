"""Gemini adapter (``google-genai``) — the only module that talks to Google.

The SDK is imported at module scope but this module is imported lazily by
:mod:`app.services.vision.factory`, so ``VISION_PROVIDER=fake`` (and the whole test suite)
never pays for it.

Retries live here rather than in ``ai_service``: a malformed answer must be retried *with
the same prompt*, and that is exactly what :func:`run_with_resilience` does. This adapter
only contributes what is Gemini-specific: turning an SDK exception into a
:class:`VisionProviderError` that carries the HTTP status (so a permanent ``400`` is not
retried and a ``503``/``429`` is) plus any ``Retry-After`` hint, and the try order
``[GEMINI_MODEL, GEMINI_FALLBACK_MODEL]``.
"""

from __future__ import annotations

import time
from typing import Any

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.vision.base import (
    AspectFillResponse,
    VisionProviderError,
    VisionRequest,
    VisionResponse,
    model_attempt_order,
    parse_aspect_fill_result,
    parse_vision_result,
    retry_after_seconds,
    run_with_resilience,
)

logger = get_logger("vision.gemini")


def _describe(exc: BaseException) -> str:
    """Short, log-safe description of an SDK exception."""
    message = str(exc).strip() or exc.__class__.__name__
    return message[:500]


def _api_error_type() -> type[BaseException] | None:
    """``google.genai.errors.APIError``, or ``None`` if the SDK cannot be imported.

    Guarded because this runs inside an ``except`` block: a broken install must not replace the
    provider failure we are trying to report with an ``ImportError``.
    """
    try:
        from google.genai.errors import APIError
    except Exception as exc:  # noqa: BLE001 - optional dependency at error-reporting time
        logger.warning("google-genai errors module unavailable: %s", _describe(exc))
        return None
    return APIError


def _provider_error(exc: BaseException) -> VisionProviderError:
    """Wrap an SDK exception, keeping the HTTP status and ``Retry-After`` hint.

    A ``google.genai.errors.APIError`` carries ``.code`` (``429``, ``503`` …) and
    ``.response.headers``. Anything else (timeout, connection reset, SDK bug) has no status,
    which :attr:`VisionProviderError.retryable` treats as a retryable transport failure.
    """
    status_code: int | None = None
    retry_after: float | None = None
    api_error = _api_error_type()
    if api_error is not None and isinstance(exc, api_error):
        raw_code = getattr(exc, "code", None)
        if isinstance(raw_code, int):
            status_code = raw_code
        headers = getattr(getattr(exc, "response", None), "headers", None)
        if headers is not None:
            try:
                retry_after = retry_after_seconds(headers.get("Retry-After"))
            except Exception as header_error:  # noqa: BLE001 - never mask the real failure
                logger.warning("Unreadable Retry-After header: %s", _describe(header_error))
    return VisionProviderError(
        f"Gemini call failed: {_describe(exc)}",
        status_code=status_code,
        retry_after=retry_after,
    )


class GeminiVisionProvider:
    """``VisionProvider`` backed by ``client.models.generate_content``."""

    name = "gemini"

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._client: Any | None = None

    @property
    def default_model(self) -> str:
        return self._settings.gemini_model

    # -- client ---------------------------------------------------------- #
    def _client_or_raise(self) -> Any:
        """Build (once) the SDK client, honouring base URL and timeout settings."""
        if not self._settings.gemini_api_key:
            raise VisionProviderError(
                "GEMINI_API_KEY is not configured; set it in .env or run with VISION_PROVIDER=fake."
            )
        if self._client is None:
            from google import genai
            from google.genai import types

            options = types.HttpOptions(
                base_url=self._settings.gemini_api_base_url,
                timeout=self._settings.gemini_timeout_seconds * 1000,
            )
            self._client = genai.Client(api_key=self._settings.gemini_api_key, http_options=options)
        return self._client

    def validate_model(self) -> tuple[bool, str | None]:
        """Cheap startup probe: does ``GEMINI_MODEL`` exist for this key?

        Returns ``(ok, detail)``; a failure is logged as a warning rather than raised, so a
        typo in the model name does not stop the API from booting.
        """
        try:
            model = self._client_or_raise().models.get(model=self.default_model)
        except Exception as exc:  # noqa: BLE001 - any SDK/network error is a soft failure
            return False, _describe(exc)
        return True, getattr(model, "name", None)

    # -- generation ------------------------------------------------------ #
    def generate(self, request: VisionRequest) -> VisionResponse:
        return run_with_resilience(
            lambda model: self._attempt(request, model),
            models=self._models_for(request),
            max_retries=self._settings.gemini_max_retries,
            fallback_max_retries=self._settings.gemini_fallback_max_retries,
            backoff_seconds=self._settings.gemini_retry_backoff_seconds,
            max_backoff_seconds=self._settings.gemini_retry_max_backoff_seconds,
            jitter=self._settings.gemini_retry_jitter,
        )

    def _models_for(self, request: VisionRequest) -> list[str]:
        """Try order: the requested (or configured) model, then ``GEMINI_FALLBACK_MODEL``."""
        return model_attempt_order(
            request.model or self.default_model, self._settings.gemini_fallback_model
        )

    def _attempt(self, request: VisionRequest, model: str) -> VisionResponse:
        from google.genai import types

        client = self._client_or_raise()
        contents: list[Any] = [types.Part.from_text(text=request.user_prompt)]
        contents.extend(
            types.Part.from_bytes(data=image.read_bytes(), mime_type=image.mime_type)
            for image in request.images
        )
        config = types.GenerateContentConfig(
            system_instruction=request.system_prompt,
            temperature=(
                self._settings.gemini_temperature
                if request.temperature is None
                else request.temperature
            ),
            response_mime_type="application/json",
            # Already sanitised by ``VisionRequest``: the Developer API refuses
            # ``additionalProperties`` ("only supported in Gemini Enterprise Agent Platform
            # mode"), so the aspects travel as a list of {name, value} objects.
            response_schema=request.response_schema,
        )

        started = time.perf_counter()
        try:
            response = client.models.generate_content(model=model, contents=contents, config=config)
        except Exception as exc:  # noqa: BLE001 - surface as a classified provider error
            raise _provider_error(exc) from exc
        latency_ms = int((time.perf_counter() - started) * 1000)

        raw = self._raw_text(response)
        result = parse_vision_result(raw)
        usage = getattr(response, "usage_metadata", None)
        return VisionResponse(
            result=result,
            raw_response=raw,
            latency_ms=latency_ms,
            model=model,
            provider=self.name,
            input_tokens=getattr(usage, "prompt_token_count", None),
            output_tokens=getattr(usage, "candidates_token_count", None),
        )

    # -- text-only aspect fill (Session B) ------------------------------- #
    def generate_aspects(self, request: VisionRequest) -> AspectFillResponse:
        """Text-only call (``images=()``) that answers the missing item specifics."""
        return run_with_resilience(
            lambda model: self._attempt_aspects(request, model),
            models=self._models_for(request),
            max_retries=self._settings.gemini_max_retries,
            fallback_max_retries=self._settings.gemini_fallback_max_retries,
            backoff_seconds=self._settings.gemini_retry_backoff_seconds,
            max_backoff_seconds=self._settings.gemini_retry_max_backoff_seconds,
            jitter=self._settings.gemini_retry_jitter,
        )

    def _attempt_aspects(self, request: VisionRequest, model: str) -> AspectFillResponse:
        from google.genai import types

        client = self._client_or_raise()
        contents: list[Any] = [types.Part.from_text(text=request.user_prompt)]
        contents.extend(
            types.Part.from_bytes(data=image.read_bytes(), mime_type=image.mime_type)
            for image in request.images
        )
        config = types.GenerateContentConfig(
            system_instruction=request.system_prompt,
            temperature=(
                self._settings.gemini_temperature
                if request.temperature is None
                else request.temperature
            ),
            response_mime_type="application/json",
            response_schema=request.response_schema,
        )

        started = time.perf_counter()
        try:
            response = client.models.generate_content(model=model, contents=contents, config=config)
        except Exception as exc:  # noqa: BLE001 - surface as a classified provider error
            raise _provider_error(exc) from exc
        latency_ms = int((time.perf_counter() - started) * 1000)

        raw = self._raw_text(response)
        result = parse_aspect_fill_result(raw)
        usage = getattr(response, "usage_metadata", None)
        return AspectFillResponse(
            result=result,
            raw_response=raw,
            latency_ms=latency_ms,
            model=model,
            provider=self.name,
            input_tokens=getattr(usage, "prompt_token_count", None),
            output_tokens=getattr(usage, "candidates_token_count", None),
        )

    @staticmethod
    def _raw_text(response: Any) -> str:
        """``response.text`` can raise on a blocked/empty candidate; treat that as empty."""
        try:
            return response.text or ""
        except Exception as exc:  # noqa: BLE001 - report the block reason via schema error
            logger.warning("Gemini response had no text part: %s", _describe(exc))
            return ""


__all__ = ["GeminiVisionProvider"]
