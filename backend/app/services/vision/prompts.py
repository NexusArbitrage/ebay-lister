"""Prompt rendering and the deterministic post-processor (PLAN.md §5.2 / §5.3).

Two halves:

* **Rendering** — :func:`render_prompt` turns a stored ``prompt_templates`` row (or the
  built-in ``PROMPT_V1`` constants when the table is empty) plus a
  :class:`~app.services.vision.base.ListingContext` into the exact system prompt, user
  prompt and JSON schema a provider receives. ``listing.seo_rules`` is *rendered into the
  prompt text*, which is why editing that setting changes the model's output.
* **Enforcement** — :func:`enforce_listing_rules` applies the rules that must not depend on
  the model's goodwill: title length, banned words, and the bare product code at the
  bottom of the description.

Nothing here touches the database, the network or FastAPI.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Protocol

from app.services.vision.base import (
    ITEM_SPECIFICS_SCHEMA,
    TITLE_HARD_LIMIT,
    ListingContext,
    VisionResult,
    prepare_response_schema,
)

#: ``app_settings`` key holding the structured SEO rules.
SEO_RULES_KEY = "listing.seo_rules"

#: Version stamped on ``ai_generations.prompt_version``; bump when the contract changes
#: (it is part of the input hash, so a bump invalidates every cached draft).
PROMPT_VERSION = "v1"

#: Caps for the rendered aspect block: a large category publishes 60+ aspects, and pasting all
#: of them (with every allowed value) would cost more prompt tokens than the photos.
MAX_PROMPT_ASPECTS = 25
MAX_PROMPT_ASPECT_VALUES = 15

#: ``prompt_templates.name`` of the seeded, active template.
TEMPLATE_NAME = "ebay_listing"

#: Default title length — eBay's own limit. ``seo_rules.title_max_chars`` may lower it.
DEFAULT_TITLE_MAX_CHARS = TITLE_HARD_LIMIT

#: Canonical rule set. The migration, the startup seed and the renderer all fall back to
#: this, so a missing or partial ``listing.seo_rules`` row still yields a sane prompt.
DEFAULT_SEO_RULES: dict[str, Any] = {
    "title_max_chars": DEFAULT_TITLE_MAX_CHARS,
    "seo_optimize": True,
    "forbid_box_mentions": True,
    "forbid_condition_words_in_description": True,
    "omit_condition_section_unless_flawed": True,
    "banned_words": ["rep", "replica"],
    "append_bare_product_code": True,
}

#: Condition words that must stay out of the description prose.
CONDITION_WORDS = (
    "brand new",
    "new with tags",
    "new without tags",
    "like new",
    "pre-owned",
    "preowned",
    "pre-loved",
    "used",
    "excellent condition",
    "great condition",
    "good condition",
    "mint",
    "flawless",
)

SYSTEM_PROMPT = """\
You are a meticulous eBay listing specialist for a one-person reselling business. Your
listings are found because they are accurate, specific and honest — never because they are
stuffed with keywords.

Rules that always apply:
- Work only from the photos and the seller's notes. Never invent a brand, model, size,
  material, measurement, bundle content or defect you cannot see or read.
- A QR label in a photo identifies the item's SKU; a label shot is not a product photo and
  must never be described as one.
- Describe what a buyer needs to decide: what it is, what it fits, the visible features,
  the material and colour, and anything included.
- Return exactly one JSON object that matches the response schema. No markdown fences, no
  prose before or after it.
"""

USER_PROMPT_TEMPLATE = """\
Write the eBay listing for the photo(s) attached — {photo_count}, in the order they were
shot.

SKU: {sku_code}
{product_code_block}{notes_block}{category_block}
Copy rules for this listing — these override your own preferences:
{rule_instructions}
{aspect_block}
How to write it:
1. Study every photo first: identify the item, its visible features, the material and
   colours, any label, tag, part number or stamp, and any flaw, wear or damage.
2. title: front-load the words a buyer would search for (brand, type, model, key feature,
   size when visible), stay inside the length rule, use normal sentence case, and never pad
   with synonyms or filler words.
3. description: plain text with short paragraphs or single-line dashes. Say what it is,
   what makes it useful, what is included, and any flaw you can see. Do not re-state the
   condition label.
4. item_specifics: 5-15 aspects, each one object with a "name" and a "value" (Brand, Type,
   Size, Colour, Material, Style, Model, MPN, Features, Theme...). Cover every aspect eBay
   requires for the category under its exact name, and when an aspect lists the accepted
   values, use one of them verbatim. Use "Does not apply" only when an aspect truly cannot be
   known.
5. suggested_condition_code: one of NEW, NEW_OTHER, NEW_WITH_DEFECTS, USED_EXCELLENT,
   USED_GOOD, USED_ACCEPTABLE, FOR_PARTS.
6. confidence: 0.0-1.0, honestly reflecting how clearly the photos identify the item.

Return the JSON object now.
"""

#: JSON Schema handed to the provider (mirrors :class:`VisionResult`). ``item_specifics`` is
#: :data:`~app.services.vision.base.ITEM_SPECIFICS_SCHEMA` — a list of name/value objects, because
#: the Gemini Developer API cannot describe a string map.
RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["title", "description", "item_specifics", "confidence"],
    "properties": {
        "title": {
            "type": "string",
            "description": "eBay listing title, sentence case, at most 80 characters.",
        },
        "description": {
            "type": "string",
            "description": "Plain-text description with short line breaks.",
        },
        "brand": {
            "type": "string",
            "nullable": True,
            "description": "Brand or manufacturer, only when visible or stated.",
        },
        "category_suggestion": {
            "type": "string",
            "nullable": True,
            "description": "Short eBay category name, e.g. 'Men's T-Shirts'.",
        },
        "suggested_category_id": {
            "type": "string",
            "nullable": True,
            "description": "eBay category id, only when you are confident it is correct.",
        },
        "item_specifics": ITEM_SPECIFICS_SCHEMA,
        "suggested_condition_code": {
            "type": "string",
            "nullable": True,
            "enum": [
                "NEW",
                "NEW_OTHER",
                "NEW_WITH_DEFECTS",
                "USED_EXCELLENT",
                "USED_GOOD",
                "USED_ACCEPTABLE",
                "FOR_PARTS",
            ],
        },
        "confidence": {
            "type": "number",
            "description": "0.0-1.0 confidence that the photos identify the item.",
        },
    },
}


class PromptTemplateLike(Protocol):
    """The columns of ``prompt_templates`` that rendering needs (avoids a DB import).

    The annotations mirror :class:`app.models.ai.PromptTemplate` exactly — protocol
    attributes are invariant, so a ``str`` column must not be declared ``str | None``.
    """

    id: int
    name: str
    version: str
    provider: str
    model: str | None
    system_prompt: str
    user_prompt_template: str
    response_schema: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RenderedPrompt:
    """Exactly what will be (or was) sent, plus where it came from."""

    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any]
    prompt_version: str
    rule_instructions: str
    template_id: int | None = None
    template_name: str = TEMPLATE_NAME
    model: str | None = None
    provider: str | None = None


def build_response_schema() -> dict[str, Any]:
    """A fresh copy of :data:`RESPONSE_SCHEMA`, so callers cannot mutate the constant."""
    return copy.deepcopy(RESPONSE_SCHEMA)


# --------------------------------------------------------------------------- #
# Rule normalisation
# --------------------------------------------------------------------------- #
_BOOL_RULES = (
    "seo_optimize",
    "forbid_box_mentions",
    "forbid_condition_words_in_description",
    "omit_condition_section_unless_flawed",
    "append_bare_product_code",
)


def normalise_seo_rules(value: Any) -> dict[str, Any]:
    """Merge a stored ``listing.seo_rules`` value over :data:`DEFAULT_SEO_RULES`.

    Stored JSON is user-editable, so every field is coerced defensively: a missing or
    malformed key falls back to its default instead of breaking a generation.
    """
    rules = dict(DEFAULT_SEO_RULES)
    if not isinstance(value, dict):
        return rules

    title_max = value.get("title_max_chars", rules["title_max_chars"])
    if isinstance(title_max, int) and not isinstance(title_max, bool):
        rules["title_max_chars"] = max(20, min(title_max, TITLE_HARD_LIMIT))

    for key in _BOOL_RULES:
        raw = value.get(key)
        if isinstance(raw, bool):
            rules[key] = raw

    banned = value.get("banned_words")
    if isinstance(banned, list):
        rules["banned_words"] = [str(word).strip().lower() for word in banned if str(word).strip()]

    return rules


def render_rule_instructions(seo_rules: dict[str, Any]) -> str:
    """Turn the rule flags into the bullet list embedded in the user prompt."""
    rules = normalise_seo_rules(seo_rules)
    lines = [
        f"- Title: at most {rules['title_max_chars']} characters, sentence case (never ALL "
        'CAPS), no promotional filler such as "L@@K" or "must see", and no repeated '
        "keywords."
    ]

    if rules["seo_optimize"]:
        lines.append(
            "- SEO: lead the title with the terms a buyer actually searches for (brand, item "
            "type, model, defining feature). Reuse the strongest term at most twice, and only "
            "where it reads naturally."
        )

    if rules["forbid_box_mentions"]:
        lines.append(
            "- Packaging: never mention the box, packaging, bag, sleeve, case or manual, and "
            "never promise original packaging."
        )

    if rules["forbid_condition_words_in_description"]:
        condition_list = ", ".join(CONDITION_WORDS)
        lines.append(
            "- Condition wording: keep condition words out of the description "
            f"({condition_list}). The condition is chosen separately through "
            "suggested_condition_code."
        )

    if rules["omit_condition_section_unless_flawed"]:
        lines.append(
            "- Condition section: assume the item is fully functional and shows only normal "
            "signs of use. Include a Condition section only when a photo or the seller's notes "
            "shows a real flaw, and then describe only that flaw."
        )

    banned_words = rules["banned_words"]
    if banned_words:
        lines.append(
            "- Banned words: never use "
            + ", ".join(banned_words)
            + " (or their variants) in the title, description or item specifics."
        )

    if rules["append_bare_product_code"]:
        lines.append(
            "- Product code: never write a product code into the description or title; it is "
            "appended automatically as a bare number."
        )

    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
class _SafeValues(dict[str, str]):
    """``str.format_map`` helper: unknown placeholders render as an empty string."""

    def __missing__(self, key: str) -> str:  # noqa: D105 - trivial mapping hook
        return ""


def _safe_format(template: str, values: dict[str, str]) -> str:
    """Format a possibly hand-edited template without ever raising."""
    try:
        return template.format_map(_SafeValues(values))
    except (ValueError, IndexError):  # unbalanced braces in an edited template
        return template


def _product_code_block(context: ListingContext, rules: dict[str, Any]) -> str:
    code = (context.product_code or "").strip()
    if not code:
        return ""
    if rules["append_bare_product_code"]:
        return (
            f"Product code (printed on the item or its packaging): {code}\n"
            "It is appended to the bottom of the description automatically — do not repeat it "
            "in the title or description.\n"
        )
    return f"Product code: {code}\n"


def _notes_block(context: ListingContext) -> str:
    notes = (context.notes or "").strip()
    if not notes:
        return ""
    return f"Seller's notes — treat as fact, they beat your own reading of the photos:\n{notes}\n"


def _category_block(context: ListingContext) -> str:
    hints = [hint for hint in context.category_hints if hint]
    if not hints:
        return ""
    return f"Categories this seller has used recently: {', '.join(hints)}\n"


def _aspects_block(context: ListingContext) -> str:
    """The picked category's aspect rules as a bullet list (empty when no category is known).

    Only the first :data:`MAX_PROMPT_ASPECTS` aspects and :data:`MAX_PROMPT_ASPECT_VALUES` values
    are rendered: required aspects come first from the cache, so a huge category costs a bounded
    number of prompt tokens instead of a second page of vocabulary.
    """
    hints = [hint for hint in context.aspect_hints if hint.name][:MAX_PROMPT_ASPECTS]
    if not hints:
        return ""

    lines = ["Item specifics for this category (eBay's own list):"]
    for hint in hints:
        detail = "required" if hint.is_required else "optional"
        if hint.selection_only and hint.allowed_values:
            values = ", ".join(hint.allowed_values[:MAX_PROMPT_ASPECT_VALUES])
            detail += f"; use one of: {values}"
        lines.append(f"- {hint.name} ({detail})")
    lines.append(
        "Answer every required aspect under its exact name, and use a listed value verbatim "
        "wherever one is given."
    )
    return "\n".join(lines) + "\n"


def render_prompt(template: PromptTemplateLike | None, context: ListingContext) -> RenderedPrompt:
    """Render the system prompt, user prompt and schema for one product.

    ``template`` may be ``None`` (or a row with empty columns), in which case the built-in
    ``PROMPT_V1`` text in this module is used — the API therefore works against a database
    whose ``prompt_templates`` table has not been seeded yet.
    """
    rules = normalise_seo_rules(context.seo_rules)
    instructions = render_rule_instructions(rules)
    aspect_block = _aspects_block(context)

    system_prompt = (getattr(template, "system_prompt", None) or SYSTEM_PROMPT).strip()
    user_template = getattr(template, "user_prompt_template", None) or USER_PROMPT_TEMPLATE
    user_prompt = _safe_format(
        user_template,
        {
            "sku_code": context.sku_code,
            "photo_count": (
                f"{context.photo_count} image" + ("" if context.photo_count == 1 else "s")
                if context.photo_count
                else "all shots"
            ),
            "product_code_block": _product_code_block(context, rules),
            "notes_block": _notes_block(context),
            "category_block": _category_block(context),
            "aspect_block": aspect_block,
            "rule_instructions": instructions,
        },
    ).strip()

    if aspect_block and "{aspect_block}" not in user_template:
        # A ``prompt_templates`` row seeded before the aspect block existed must still receive the
        # category's requirements: the row is editable and long-lived, so it is appended rather
        # than re-seeded. Required aspects would otherwise be lost on every generation.
        user_prompt = f"{user_prompt}\n\n{aspect_block.strip()}".strip()

    schema = prepare_response_schema(
        getattr(template, "response_schema", None) or build_response_schema()
    )

    return RenderedPrompt(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        # A stored row may predate the list-of-pairs contract (or be hand-edited): the preview
        # therefore shows exactly the schema that will be sent.
        response_schema=schema,
        prompt_version=getattr(template, "version", None) or PROMPT_VERSION,
        rule_instructions=instructions,
        template_id=getattr(template, "id", None),
        template_name=getattr(template, "name", None) or TEMPLATE_NAME,
        model=getattr(template, "model", None),
        provider=getattr(template, "provider", None),
    )


# --------------------------------------------------------------------------- #
# Deterministic post-processing
# --------------------------------------------------------------------------- #
#: ``Product code: 774920`` / ``MPN - 774920`` — the labelled forms we strip before
#: appending the bare code ourselves (only when the rule asks for it).
_CODE_LABEL_RE = re.compile(
    r"(?im)^[^\n]*\b(?:product|item|model|mpn|part)\s*(?:code|number|no\.?)\b[^\n]*$"
)

_SPACE_TIDY_RE = re.compile(r"[ \t]{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _banned_pattern(banned_words: list[str]) -> re.Pattern[str] | None:
    words = [word for word in banned_words if word]
    if not words:
        return None
    alternation = "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True))
    return re.compile(rf"\b(?:{alternation})\b", re.IGNORECASE)


def _strip_banned(text: str, pattern: re.Pattern[str] | None) -> str:
    """Remove whole-word matches, then repair the whitespace the removal left behind."""
    if not pattern or not text:
        return text
    cleaned = pattern.sub("", text)
    cleaned = _SPACE_TIDY_RE.sub(" ", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    return cleaned.strip()


def _clamp_title(title: str, limit: int) -> str:
    """Trim to ``limit`` on a word boundary so the title never ends mid-word."""
    collapsed = " ".join(title.split())
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" -,:;.!?")


def _append_product_code(description: str, code: str) -> str:
    """Drop any labelled mention of the code, then append it bare at the bottom."""
    body = _CODE_LABEL_RE.sub("", description)
    body = _MULTI_BLANK_RE.sub("\n\n", body).strip()

    lines = [line for line in body.splitlines() if line.strip()]
    if lines and lines[-1].strip().lower() == code.lower():
        lines.pop()
    body = "\n".join(lines).strip()

    return f"{body}\n\n{code}" if body else code


def enforce_listing_rules(
    result: VisionResult, seo_rules: dict[str, Any], product_code: str | None = None
) -> VisionResult:
    """Apply the rules that must hold regardless of what the model produced.

    * ``title_max_chars`` — titles are clamped on a word boundary.
    * ``banned_words`` — removed whole-word, case-insensitively, from title, description
      and brand.
    * ``append_bare_product_code`` — the code ends the description with no label; a code
      the model already wrote itself is removed first so it appears exactly once.
    """
    rules = normalise_seo_rules(seo_rules)
    pattern = _banned_pattern(rules["banned_words"])

    raw_title = result.title
    title = _clamp_title(_strip_banned(raw_title, pattern), rules["title_max_chars"]) or raw_title
    description = _strip_banned(result.description, pattern) or result.description.strip()

    code = (product_code or "").strip()
    if code and rules["append_bare_product_code"]:
        description = _append_product_code(description, code)

    brand = result.brand
    if brand is not None:
        stripped_brand = _strip_banned(brand, pattern).strip(" -,")
        brand = stripped_brand or None

    return VisionResult.model_validate(
        {
            **result.model_dump(),
            "title": title,
            "description": description,
            "brand": brand,
        }
    )


__all__ = [
    "CONDITION_WORDS",
    "DEFAULT_SEO_RULES",
    "DEFAULT_TITLE_MAX_CHARS",
    "ITEM_SPECIFICS_SCHEMA",
    "MAX_PROMPT_ASPECTS",
    "MAX_PROMPT_ASPECT_VALUES",
    "PROMPT_VERSION",
    "RESPONSE_SCHEMA",
    "RenderedPrompt",
    "SEO_RULES_KEY",
    "SYSTEM_PROMPT",
    "TEMPLATE_NAME",
    "USER_PROMPT_TEMPLATE",
    "build_response_schema",
    "enforce_listing_rules",
    "normalise_seo_rules",
    "render_prompt",
    "render_rule_instructions",
]
