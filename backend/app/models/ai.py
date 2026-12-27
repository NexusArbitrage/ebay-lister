"""AI generation attempts and the versioned prompt templates that drive them."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow
from app.db.enums import AiGenerationStatus, AiTrigger, enum_type

if TYPE_CHECKING:
    from app.models.product import Product


class AiGeneration(Base):
    """One vision-model call for one product.

    The full request/response is retained so a bad draft can be audited and replayed;
    ``input_hash`` de-duplicates identical re-runs.
    """

    __tablename__ = "ai_generations"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="gemini", server_default="gemini"
    )
    model: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(sa.String(16))
    photo_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: Secondary provider call(s) this generation spent (the text-only aspect-fill call).
    #: Counted by ``ai_service.calls_today`` so the daily budget stays honest without a
    #: second ``ai_generations`` row (which would pollute history and ``latest_generation``).
    aux_provider_calls: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    photo_ids: Mapped[list[int] | None] = mapped_column(sa.JSON)
    input_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    status: Mapped[AiGenerationStatus] = mapped_column(
        enum_type(AiGenerationStatus, "ck_ai_generations_status"),
        nullable=False,
        default=AiGenerationStatus.PENDING,
        server_default=AiGenerationStatus.PENDING.value,
    )
    triggered_by: Mapped[AiTrigger] = mapped_column(
        enum_type(AiTrigger, "ck_ai_generations_triggered_by"),
        nullable=False,
        default=AiTrigger.PIPELINE,
        server_default=AiTrigger.PIPELINE.value,
    )

    result: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    #: Verified facts (``ResolvedFacts``) the grounded lookup produced for this draft, so the
    #: reviewer can see what the model was told and why (prompt v5). ``NULL`` when nothing was
    #: verified — the draft then rests on the photos and the seller's notes alone.
    resolved_facts: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    raw_response: Mapped[str | None] = mapped_column(sa.Text)
    latency_ms: Mapped[int | None] = mapped_column(sa.Integer)
    input_tokens: Mapped[int | None] = mapped_column(sa.Integer)
    output_tokens: Mapped[int | None] = mapped_column(sa.Integer)
    error_code: Mapped[str | None] = mapped_column(sa.String(64))
    error_message: Mapped[str | None] = mapped_column(sa.Text)

    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    product: Mapped[Product] = relationship(back_populates="ai_generations")

    __table_args__ = (
        sa.CheckConstraint("photo_count >= 0", name="ck_ai_generations_photo_count_non_negative"),
        sa.Index("ix_ai_generations_product_created", "product_id", "created_at"),
        sa.Index("ix_ai_generations_input_hash", "input_hash"),
        sa.Index("ix_ai_generations_status", "status"),
    )


class AiIdentification(Base):
    """The printed codes the identify pass read off one product's photo set.

    Cached per ``(product, photo_digest, prompt_version)``: the identify call is a paid vision
    call, and the same photos re-drafted (forced re-roll, new notes, new category) must not pay
    for it again. A changed photo set changes ``photo_digest`` and re-identifies.
    """

    __tablename__ = "ai_identifications"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    #: SHA-256 over the ordered ``sha256:revision`` list of the photos that were sent.
    photo_digest: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    prompt_version: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    #: ``ModelIdentification.model_dump()`` — the codes as read, never an interpretation.
    payload: Mapped[dict[str, Any]] = mapped_column(sa.JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        sa.UniqueConstraint(
            "product_id",
            "photo_digest",
            "prompt_version",
            name="uq_ai_identifications_product_photo_version",
        ),
        sa.Index("ix_ai_identifications_product_created", "product_id", "created_at"),
    )


class AiModelLookup(Base):
    """Verified (or negatively answered) facts for one printed-code set.

    ``lookup_key`` is :func:`app.services.model_lookup.compute_lookup_key` over the normalised
    brand and candidate codes, so the same Fire Stick label photographed on two SKUs is one
    paid search, not two. A **positive** row never expires (a product's real model does not
    change); a **negative** row carries ``expires_at`` (``GEMINI_LOOKUP_NO_MATCH_TTL_DAYS``) so
    a code that was undocumented last month is looked up again later.

    ``brand`` and ``matched_code`` are stored normalised and indexed: a later unit whose label
    shows only part of the code set (the model number without its FCC ID) still finds the
    positive row it can trust.
    """

    __tablename__ = "ai_model_lookups"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    lookup_key: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: Normalised brand that was searched, or ``""`` when the label named none.
    brand: Mapped[str] = mapped_column(
        sa.String(64), nullable=False, default="", server_default=""
    )
    #: The normalised candidate codes the lookup was asked about.
    codes: Mapped[list[str] | None] = mapped_column(sa.JSON)
    matched: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )
    matched_code: Mapped[str | None] = mapped_column(sa.String(64))
    product_name: Mapped[str | None] = mapped_column(sa.String(255))
    generation: Mapped[str | None] = mapped_column(sa.String(128))
    mpn: Mapped[str | None] = mapped_column(sa.String(64))
    confidence: Mapped[float | None] = mapped_column(sa.Float)
    #: The full ``ResolvedFacts`` document (specs and sources included).
    payload: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    #: ``NULL`` for a positive row (never expires); a negative row expires after the TTL.
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    __table_args__ = (
        sa.UniqueConstraint("lookup_key", name="uq_ai_model_lookups_lookup_key"),
        sa.Index("ix_ai_model_lookups_brand_matched_code", "brand", "matched_code"),
        sa.Index("ix_ai_model_lookups_matched", "matched"),
    )


class PromptTemplate(Base):
    """A versioned prompt. Swapping prompts/models is a data change, not a code change."""

    __tablename__ = "prompt_templates"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    name: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    version: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    provider: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="gemini", server_default="gemini"
    )
    model: Mapped[str | None] = mapped_column(sa.String(64))
    system_prompt: Mapped[str] = mapped_column(sa.Text, nullable=False)
    user_prompt_template: Mapped[str] = mapped_column(sa.Text, nullable=False)
    response_schema: Mapped[dict[str, Any]] = mapped_column(
        sa.JSON, nullable=False, default=dict, server_default=sa.text("'{}'")
    )
    is_active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    __table_args__ = (
        sa.UniqueConstraint("name", "version", name="uq_prompt_templates_name_version"),
        sa.Index("ix_prompt_templates_name_active", "name", "is_active"),
    )
