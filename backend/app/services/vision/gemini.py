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
    MAX_LOOKUP_SOURCES,
    AspectFillResponse,
    IdentifyResponse,
    LookupResponse,
    VisionGroundingUnsupportedError,
    VisionProviderError,
    VisionRequest,
    VisionResponse,
    VisionSchemaError,
    model_attempt_order,
    parse_aspect_fill_result,
    parse_identification,
    parse_lookup_result,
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


def _looks_like_unsupported_grounding(message: str) -> bool:
    """Whether a failure says this model cannot run the web-search tool at all."""
    text = message.lower()
    if "google_search" not in text and "search" not in text and "tool" not in text:
        return False
    return "not supported" in text or "unsupported" in text or "not available" in text


def _looks_like_schema_tool_conflict(message: str) -> bool:
    """Whether a failure says ``response_schema`` cannot be combined with the search tool."""
    text = message.lower()
    schema_named = "response_schema" in text or "response schema" in text
    tool_named = "google_search" in text or "tool" in text
    return schema_named and tool_named


class GeminiVisionProvider:
    """``VisionProvider`` backed by ``client.models.generate_content``."""

    name = "gemini"

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._client: Any | None = None
        #: Models that answered "response_schema cannot be combined with a tool". Learned at
        #: runtime, per process: once a model has refused the schema, the lookup sends the
        #: schema-less grounded request straight away instead of paying for the refusal again.
        self._lookup_schema_blocked: set[str] = set()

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

    # -- printed-code identification (prompt v5) -------------------------- #
    def identify(self, request: VisionRequest) -> IdentifyResponse:
        """Vision call that transcribes the codes printed on the label photos."""
        return run_with_resilience(
            lambda model: self._attempt_identify(request, model),
            models=self._models_for(request),
            max_retries=self._settings.gemini_max_retries,
            fallback_max_retries=self._settings.gemini_fallback_max_retries,
            backoff_seconds=self._settings.gemini_retry_backoff_seconds,
            max_backoff_seconds=self._settings.gemini_retry_max_backoff_seconds,
            jitter=self._settings.gemini_retry_jitter,
        )

    def _attempt_identify(self, request: VisionRequest, model: str) -> IdentifyResponse:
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
        result = parse_identification(raw)
        usage = getattr(response, "usage_metadata", None)
        return IdentifyResponse(
            result=result,
            raw_response=raw,
            latency_ms=latency_ms,
            model=model,
            provider=self.name,
            input_tokens=getattr(usage, "prompt_token_count", None),
            output_tokens=getattr(usage, "candidates_token_count", None),
        )

    # -- grounded model lookup (prompt v5) -------------------------------- #
    def lookup(self, request: VisionRequest) -> LookupResponse:
        """Web-grounded call: which product carries the printed code?

        ``google_search`` is attached to the request, so the answer rests on pages the model
        actually read. Whether ``response_schema`` may travel with a tool is not guaranteed by
        the Developer API: a refusal naming both is remembered for the model and the retry goes
        out schema-less (JSON is still requested by mime type). A model that cannot ground at
        all raises :class:`VisionGroundingUnsupportedError`, which is permanent — no retry, no
        fallback model, just a warning on the draft.
        """
        return run_with_resilience(
            lambda model: self._attempt_lookup(request, model),
            models=self._models_for(request),
            max_retries=self._settings.gemini_max_retries,
            fallback_max_retries=self._settings.gemini_fallback_max_retries,
            backoff_seconds=self._settings.gemini_retry_backoff_seconds,
            max_backoff_seconds=self._settings.gemini_retry_max_backoff_seconds,
            jitter=self._settings.gemini_retry_jitter,
        )

    def _lookup_config(self, request: VisionRequest, *, with_schema: bool) -> Any:
        """The grounded request config: the search tool always, the schema when it is allowed."""
        from google.genai import types

        options: dict[str, Any] = {
            "system_instruction": request.system_prompt,
            "temperature": (
                self._settings.gemini_temperature
                if request.temperature is None
                else request.temperature
            ),
            "response_mime_type": "application/json",
            "tools": [types.Tool(google_search=types.GoogleSearch())],
        }
        if with_schema:
            options["response_schema"] = request.response_schema
        return types.GenerateContentConfig(**options)

    def _attempt_lookup(self, request: VisionRequest, model: str) -> LookupResponse:
        from google.genai import types

        client = self._client_or_raise()
        with_schema = bool(request.response_schema) and model not in self._lookup_schema_blocked
        contents = [types.Part.from_text(text=request.user_prompt)]
        config = self._lookup_config(request, with_schema=with_schema)

        started = time.perf_counter()
        try:
            response = client.models.generate_content(
                model=model, contents=contents, config=config
            )
        except Exception as exc:  # noqa: BLE001 - surface as a classified provider error
            message = _describe(exc)
            if _looks_like_unsupported_grounding(message):
                raise VisionGroundingUnsupportedError(
                    f"{model} cannot run a grounded lookup: {message}"
                ) from exc
            if with_schema and _looks_like_schema_tool_conflict(message):
                # Remember the refusal and let the retry loop re-send without the schema: this
                # metered refusal is counted as the attempt, like any other paid attempt.
                self._lookup_schema_blocked.add(model)
                logger.warning(
                    "Grounded lookup for %s rejected response_schema; retrying without it: %s",
                    model,
                    message,
                )
                raise VisionSchemaError(
                    "The grounded lookup request was refused with a response schema; retrying "
                    "without it."
                ) from exc
            raise _provider_error(exc) from exc
        latency_ms = int((time.perf_counter() - started) * 1000)

        raw = self._raw_text(response)
        result = parse_lookup_result(raw)
        sources = list(result.sources)
        for uri in self._grounding_sources(response):
            if uri not in sources:
                sources.append(uri)
        result = result.model_copy(update={"sources": sources[:MAX_LOOKUP_SOURCES]})
        usage = getattr(response, "usage_metadata", None)
        return LookupResponse(
            result=result,
            raw_response=raw,
            latency_ms=latency_ms,
            model=model,
            provider=self.name,
            input_tokens=getattr(usage, "prompt_token_count", None),
            output_tokens=getattr(usage, "candidates_token_count", None),
            # Grounding is attached to every attempt: the schema is what falls back, not the tool.
            grounded=True,
        )

    @staticmethod
    def _grounding_sources(response: Any) -> list[str]:
        """The web pages the grounding metadata says the answer came from."""
        urls: list[str] = []
        for candidate in getattr(response, "candidates", None) or []:
            metadata = getattr(candidate, "grounding_metadata", None)
            for chunk in getattr(metadata, "grounding_chunks", None) or []:
                web = getattr(chunk, "web", None)
                uri = getattr(web, "uri", None)
                if not isinstance(uri, str) or not uri.startswith(("http://", "https://")):
                    continue
                if uri not in urls:
                    urls.append(uri)
        return urls[:MAX_LOOKUP_SOURCES]

    @staticmethod
    def _raw_text(response: Any) -> str:
        """``response.text`` can raise on a blocked/empty candidate; treat that as empty."""
        try:
            return response.text or ""
        except Exception as exc:  # noqa: BLE001 - report the block reason via schema error
            logger.warning("Gemini response had no text part: %s", _describe(exc))
            return ""


__all__ = ["GeminiVisionProvider"]
