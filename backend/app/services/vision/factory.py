"""Provider selection: ``VISION_PROVIDER`` → one cached provider instance.

Keeping construction here means ``ai_service`` never imports the Google SDK, and a test can
swap the provider by setting ``VISION_PROVIDER=fake`` (or by injecting a provider
explicitly, which is what ``tests/test_ai_service.py`` does).
"""

from __future__ import annotations

from functools import lru_cache

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.vision.base import VisionProvider

logger = get_logger("vision.factory")

#: Providers this build knows how to construct.
SUPPORTED_PROVIDERS = ("gemini", "fake")


@lru_cache(maxsize=len(SUPPORTED_PROVIDERS))
def _build(provider_name: str) -> VisionProvider:
    if provider_name == "fake":
        from app.services.vision.fake import FakeVisionProvider

        return FakeVisionProvider(get_settings())
    if provider_name == "gemini":
        from app.services.vision.gemini import GeminiVisionProvider

        return GeminiVisionProvider(get_settings())
    raise ValueError(f"Unsupported vision provider: {provider_name!r}")


def get_vision_provider(settings: Settings | None = None) -> VisionProvider:
    """Return the configured provider (built once per name, then reused)."""
    settings = settings or get_settings()
    name = (settings.vision_provider or "gemini").strip().lower()
    if name not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported VISION_PROVIDER {name!r}; expected one of {SUPPORTED_PROVIDERS}."
        )
    return _build(name)


def reset_vision_provider() -> None:
    """Drop the cached provider (tests and ``reload`` use this)."""
    _build.cache_clear()


__all__ = ["SUPPORTED_PROVIDERS", "get_vision_provider", "reset_vision_provider"]
