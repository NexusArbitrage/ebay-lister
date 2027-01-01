"""Request/response models for the Vision AI endpoints (PLAN.md §4.5).

``AiGenerationRead`` is the audit view of one attempt — raw response included, because the
whole point of ``ai_generations`` is that a bad draft can be explained. The generate/job
models wrap :class:`~app.schemas.product.ProductRead`, so the UI never has to merge two
payloads to render a review card.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import AiGenerationStatus, AiTrigger
from app.schemas.common import UtcDatetime
from app.schemas.product import ProductRead
from app.services.ai_job_service import AiJob, AiJobItem, AiJobItemStatus, AiJobStatus
from app.services.ai_service import GenerateOutcome, PromptPreview
from app.services.vision.base import ResolvedFacts, VisionResult


class AiGenerationRead(BaseModel):
    """One row of ``ai_generations`` — the history/audit entry."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    provider: str
    model: str
    prompt_version: str | None = None
    photo_count: int = 0
    aux_provider_calls: int = 0
    photo_ids: list[int] | None = None
    input_hash: str
    status: AiGenerationStatus
    triggered_by: AiTrigger

    result: VisionResult | None = None
    #: Verified facts the draft was written from (prompt v5). ``None`` when nothing was verified.
    resolved_facts: ResolvedFacts | None = None
    raw_response: str | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: UtcDatetime


class GenerateRequest(BaseModel):
    """Body for ``POST /api/v1/products/{product_id}/generate``.

    ``force`` bypasses the ``input_hash`` cache: use it to re-roll an unchanged photo set,
    not to recover from an error (a failed attempt never populates the cache).

    ``refresh_facts`` goes further and re-runs the identify → resolve pre-pass, ignoring the
    cached label read and the cached lookup: two extra paid calls that replace facts which are
    cached but wrong. ``force`` alone never changes the facts a draft is written from.
    """

    model_config = ConfigDict(extra="forbid")

    force: bool = Field(False, description="Ignore a cached generation for identical inputs")
    refresh_facts: bool = Field(
        False,
        description=(
            "Re-read the label and re-verify the product facts, ignoring both lookup caches "
            "(two extra provider calls)"
        ),
    )


class GenerateResponse(BaseModel):
    """Result of one generation, with the refreshed product attached.

    ``succeeded=False`` means the provider failed *after* retries; the response still
    carries the ``generation`` row that explains why, so the UI can show the error inline.
    """

    generation: AiGenerationRead
    product: ProductRead
    cached: bool
    provider_calls: int
    succeeded: bool
    #: The verified facts (product name, generation, MPN, sources) the draft was written from,
    #: copied out of the generation row so the review card does not have to dig for them.
    #: ``None`` when nothing was verified — the draft then rests on the photos and the notes.
    resolved_facts: ResolvedFacts | None = None
    #: Non-fatal problems (eBay unreachable, no suggestions, no printed code on the label, the
    #: lookup matched nothing, aspect auto-fill skipped/failed). The generation still succeeded.
    warnings: list[str] = Field(default_factory=list)

    @classmethod
    def from_outcome(cls, outcome: GenerateOutcome) -> GenerateResponse:
        generation = AiGenerationRead.model_validate(outcome.generation)
        return cls(
            generation=generation,
            product=ProductRead.model_validate(outcome.product),
            cached=outcome.cached,
            provider_calls=outcome.provider_calls,
            succeeded=outcome.succeeded,
            resolved_facts=generation.resolved_facts,
            warnings=list(outcome.warnings),
        )


class AiApplyResponse(BaseModel):
    """Result of ``POST /products/{id}/generations/{gen_id}/apply`` — a rollback."""

    generation: AiGenerationRead
    product: ProductRead


class AiJobItemRead(BaseModel):
    """Per-product progress inside a job."""

    product_id: int
    status: AiJobItemStatus
    generation_id: int | None = None
    error_code: str | None = None
    error_message: str | None = None

    @classmethod
    def from_item(cls, item: AiJobItem) -> AiJobItemRead:
        return cls(
            product_id=item.product_id,
            status=item.status,
            generation_id=item.generation_id,
            error_code=item.error_code,
            error_message=item.error_message,
        )


class AiJobRead(BaseModel):
    """``POST /api/v1/ai/jobs`` and ``GET /api/v1/ai/jobs/{job_id}``."""

    id: str
    status: AiJobStatus
    force: bool
    product_count: int
    completed: int
    succeeded: int
    failed: int
    provider_calls: int
    error_code: str | None = None
    error_message: str | None = None
    created_at: UtcDatetime
    started_at: UtcDatetime | None = None
    finished_at: UtcDatetime | None = None
    items: list[AiJobItemRead]

    @classmethod
    def from_job(cls, job: AiJob) -> AiJobRead:
        return cls(
            id=job.id,
            status=job.status,
            force=job.force,
            product_count=len(job.items),
            completed=job.completed,
            succeeded=job.succeeded,
            failed=job.failed,
            provider_calls=job.provider_calls,
            error_code=job.error_code,
            error_message=job.error_message,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            items=[AiJobItemRead.from_item(item) for item in job.items],
        )


class AiJobRequest(BaseModel):
    """Body for ``POST /api/v1/ai/jobs`` (``MAX_JOB_PRODUCTS`` products per job)."""

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] = Field(
        min_length=1, description="Products to generate; duplicates are collapsed"
    )
    force: bool = False


class PromptPreviewRequest(BaseModel):
    """Body for ``POST /api/v1/ai/preview-prompt``.

    Everything is optional: send ``product_id`` alone to see the prompt a real generation
    would send, or add ``seo_rules`` / ``notes`` / ``product_code`` overrides to see the
    effect of a *proposed* change without saving it or calling the model.
    """

    model_config = ConfigDict(extra="forbid")

    product_id: int
    seo_rules: dict[str, Any] | None = Field(
        None, description="Rule set to render instead of the stored listing.seo_rules"
    )
    notes: str | None = None
    product_code: str | None = None


class PromptPreviewResponse(BaseModel):
    """The rendered prompt, the rules behind it and the photos it refers to."""

    product_id: int
    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any]
    rule_instructions: str
    prompt_version: str
    template_id: int | None = None
    template_name: str
    model: str | None = None
    provider: str | None = None
    seo_rules: dict[str, Any]
    photo_ids: list[int]

    @classmethod
    def from_preview(cls, product_id: int, preview: PromptPreview) -> PromptPreviewResponse:
        rendered = preview.rendered
        return cls(
            product_id=product_id,
            system_prompt=rendered.system_prompt,
            user_prompt=rendered.user_prompt,
            response_schema=rendered.response_schema,
            rule_instructions=rendered.rule_instructions,
            prompt_version=rendered.prompt_version,
            template_id=rendered.template_id,
            template_name=rendered.template_name,
            model=rendered.model,
            provider=rendered.provider,
            seo_rules=preview.seo_rules,
            photo_ids=preview.photo_ids,
        )


class PromptTemplateRead(BaseModel):
    """One ``prompt_templates`` row as the settings page shows it."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    version: str
    provider: str
    model: str | None = None
    system_prompt: str
    user_prompt_template: str
    response_schema: dict[str, Any]
    is_active: bool
    created_at: UtcDatetime


class PromptTemplateListResponse(BaseModel):
    active_id: int | None = None
    items: list[PromptTemplateRead]


class PromptTemplateActivateRequest(BaseModel):
    """Body for ``PUT /api/v1/ai/prompt-templates`` — activation, not editing.

    Editing the text is deliberately *not* exposed as a write endpoint yet: a new prompt
    version should be a new row (``seed_prompt.py`` / a later settings UI), so history
    stays attributable to an immutable template.
    """

    model_config = ConfigDict(extra="forbid")

    template_id: int


class SeoRulesResponse(BaseModel):
    """The effective rule set (stored values merged over the built-in defaults)."""

    rules: dict[str, Any]
    defaults: dict[str, Any]


class SeoRulesUpdate(BaseModel):
    """Body for ``PUT /api/v1/ai/rules``; unknown keys are rejected by the endpoint."""

    model_config = ConfigDict(extra="forbid")

    rules: dict[str, Any]
