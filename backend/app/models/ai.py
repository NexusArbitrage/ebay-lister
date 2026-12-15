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
