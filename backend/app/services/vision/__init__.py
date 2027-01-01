"""Vision AI listing engine (Step 4).

Public surface, so callers do not have to know the module layout::

    from app.services.vision import get_vision_provider, render_prompt, VisionResult

* :mod:`.base` — the provider protocol, :class:`VisionResult`, retry/parse helpers.
* :mod:`.prompts` — ``render_prompt``, the SEO rule renderer, ``enforce_listing_rules``.
* :mod:`.gemini` — the ``google-genai`` adapter (lazy: only imported when selected).
* :mod:`.fake` — deterministic provider for ``VISION_PROVIDER=fake`` and the tests.
* :mod:`.factory` — settings → provider instance.
"""

from __future__ import annotations

from app.services.vision.base import (
    AspectFillResponse,
    AspectFillResult,
    AspectHint,
    IdentifiedItem,
    IdentifyResponse,
    ImageInput,
    ItemSpecific,
    ListingContext,
    LookupResponse,
    ModelIdentification,
    ResolvedFacts,
    ResolvedItem,
    VisionError,
    VisionGroundingUnsupportedError,
    VisionProvider,
    VisionProviderError,
    VisionRequest,
    VisionResponse,
    VisionResult,
    VisionSchemaError,
    parse_aspect_fill_result,
    parse_identification,
    parse_lookup_result,
    parse_vision_result,
    prepare_response_schema,
    run_with_retries,
    sanitise_response_schema,
    summarise_images,
)
from app.services.vision.factory import (
    SUPPORTED_PROVIDERS,
    get_vision_provider,
    reset_vision_provider,
)
from app.services.vision.prompts import (
    ASPECT_FILL_PROMPT_VERSION,
    DEFAULT_SEO_RULES,
    IDENTIFY_PROMPT_VERSION,
    LOOKUP_PROMPT_VERSION,
    PROMPT_VERSION,
    SEO_RULES_KEY,
    AspectFillPrompt,
    IdentifyPrompt,
    LookupPrompt,
    RenderedPrompt,
    build_response_schema,
    enforce_listing_rules,
    normalise_seo_rules,
    render_aspect_fill_prompt,
    render_identify_prompt,
    render_lookup_prompt,
    render_prompt,
    render_rule_instructions,
)

__all__ = [
    "ASPECT_FILL_PROMPT_VERSION",
    "DEFAULT_SEO_RULES",
    "IDENTIFY_PROMPT_VERSION",
    "LOOKUP_PROMPT_VERSION",
    "AspectFillPrompt",
    "AspectFillResponse",
    "AspectFillResult",
    "AspectHint",
    "IdentifiedItem",
    "IdentifyPrompt",
    "IdentifyResponse",
    "ImageInput",
    "ItemSpecific",
    "ListingContext",
    "LookupPrompt",
    "LookupResponse",
    "ModelIdentification",
    "PROMPT_VERSION",
    "RenderedPrompt",
    "ResolvedFacts",
    "ResolvedItem",
    "SEO_RULES_KEY",
    "SUPPORTED_PROVIDERS",
    "VisionError",
    "VisionGroundingUnsupportedError",
    "VisionProvider",
    "VisionProviderError",
    "VisionRequest",
    "VisionResponse",
    "VisionResult",
    "VisionSchemaError",
    "build_response_schema",
    "enforce_listing_rules",
    "get_vision_provider",
    "normalise_seo_rules",
    "parse_aspect_fill_result",
    "parse_identification",
    "parse_lookup_result",
    "parse_vision_result",
    "prepare_response_schema",
    "render_aspect_fill_prompt",
    "render_identify_prompt",
    "render_lookup_prompt",
    "render_prompt",
    "render_rule_instructions",
    "reset_vision_provider",
    "run_with_retries",
    "sanitise_response_schema",
    "summarise_images",
]
