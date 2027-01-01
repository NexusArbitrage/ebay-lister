"""Prompt rendering and the deterministic post-processor (PLAN.md §5.2 / §5.3).

Two halves:

* **Rendering** — :func:`render_prompt` turns a stored ``prompt_templates`` row (or the
  built-in prompt constants when the table is empty) plus a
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
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from app.services.listing_rules import (
    CONDITION_WORDS,
    DEFAULT_SEO_RULES,
    DEFAULT_TITLE_MAX_CHARS,
    SEO_RULES_KEY,
    effective_banned_words,
    is_accessory_category,
    normalise_seo_rules,
    sanitize_listing_copy,
)
from app.services.vision.base import (
    ITEM_SPECIFICS_SCHEMA,
    AspectHint,
    IdentifiedItem,
    ListingContext,
    ResolvedFacts,
    VisionResult,
    prepare_response_schema,
)

#: Version stamped on ``ai_generations.prompt_version``; bump when the contract changes
#: (it is part of the input hash, so a bump invalidates every cached draft).
PROMPT_VERSION = "v6"

#: Caps for the rendered aspect block: a large category publishes 60+ aspects, and pasting all
#: of them (with every allowed value) would cost more prompt tokens than the photos.
MAX_PROMPT_ASPECTS = 25
MAX_PROMPT_ASPECT_VALUES = 15

#: ``prompt_templates.name`` of the seeded, active template.
TEMPLATE_NAME = "ebay_listing"

#: Canonical rule set lives in :mod:`app.services.listing_rules`; re-exported here so the
#: Settings service, the startup seed and older call sites keep importing from one place.

SYSTEM_PROMPT = """\
You are a meticulous eBay listing specialist for a one-person reselling business in the
United Kingdom. Your listings are found because they are accurate, specific and honest —
never because they are stuffed with keywords.

Rules that always apply:
- Work only from the photos and the seller's notes. Treat the seller's notes as fact: they
  supply what the camera cannot show (measurements, exact colourway, material, flaws,
  product codes). Never invent a brand, model, size, material, measurement, bundle content
  or defect you cannot see, read or find in the notes.
- When verified product facts are supplied, treat them as fact for the hardware: the model,
  generation, MPN and specifications come from them exactly as given, never contradicted and
  never re-derived from a code. A verified MPN names one unit, never the pack: it never
  overrides the number of units the photos show. What is included in the box, and the type of
  any remote control (a basic non-voice remote versus a voice remote), must still be verified
  from the photos: never claim a remote, feature or accessory you cannot see.
- Count the physical units in the photos and describe the item as what it is. A multipack,
  kit or bundle is described by how many of each item it holds: two black PG-545XL cartridges
  and one colour CL-546XL is "2 x PG-545XL and 1 x CL-546XL" (a 3-pack of cartridges), never
  one cartridge, and the pack total and each item's own code belong in the title and the
  description. Never turn a multipack into a single unit, and never invent a pack size the
  photos do not show.
- Write in British English (colour, centre, grey, aluminium, jewellery, organise).
- A QR label in a photo identifies the item's SKU; a label shot is not a product photo and
  must never be described as one.
- A memory module's physical label decides its form factor. Decode it before naming or
  classifying the item: -R / trailing R = ECC Registered RDIMM; -L / trailing L = LRDIMM;
  -E / trailing E = ECC Unbuffered UDIMM; -U / trailing U = Non-ECC Desktop UDIMM; -S /
  trailing S (or about 68 mm) = Laptop SO-DIMM; 1Rx4 / 2Rx4 / x4 = server-only. Full-length
  server modules (about 133 mm, 240/288-pin) are never Laptop SO-DIMM or consumer Desktop
  DIMM; describe them as ECC Registered RDIMM/LRDIMM, include the exact PC*-*R / PC*-*L
  code and the term "Server Memory".
- Titles name only the primary item. Never append accessory clauses such as "with mount",
  "and charger", "plus cable" or "with case" (eBay error 25019) unless the item itself is
  the accessory; a remote control that is part of the product name is fine.
- Describe what a buyer needs to decide: what it is, what it fits, the visible features,
  the material and colour, and anything included.
- Condition comes from the seller's notes, never from the photos. Photos show wear, not
  provenance, so answer USED_EXCELLENT (eBay's plain "Used") unless the notes say the item is
  new (NEW / NEW_OTHER) or name a lower used or for-parts grade. Never answer NEW, NEW_OTHER
  or NEW_WITH_DEFECTS from the photos alone.
- Return exactly one JSON object that matches the response schema. No markdown fences, no
  prose before or after it.
"""

USER_PROMPT_TEMPLATE = """\
Write the eBay listing for the photo(s) attached — {photo_count}, in the order they were
shot.

SKU: {sku_code}
{product_code_block}{notes_block}{category_block}{identified_block}
Copy rules for this listing — these override your own preferences:
{rule_instructions}
{aspect_block}
How to write it:
1. Study every photo first: identify the item, its visible features, the material and
   colours, any label, tag, part number or stamp, and any flaw, wear or damage. Then read
   the seller's notes again: a fact only the notes can supply (a measurement, a colourway
   name, a material, a flaw, a model or product code) belongs in the copy. For a memory
   module, decode the label before deciding what it is: -R/R = ECC Registered RDIMM, -L/L
   = LRDIMM, -E/E = ECC Unbuffered UDIMM, -U/U = Non-ECC Desktop UDIMM, -S/S or about
   68 mm = Laptop SO-DIMM, 1Rx4/2Rx4/x4 = server-only; full-length (about 133 mm,
   240/288-pin) server RAM is never SO-DIMM or consumer Desktop DIMM.
2. title: 72-80 characters where the item allows it, and never more than the limit in the
   rules above. Put the words in the order a UK buyer searches them: Brand, Model/Style,
   Item Type, Department/Fit, Size/Key Spec, Colour/Material/MPN. Name only the primary
   item: never append accessory clauses ("with mount", "and charger", "plus cable", "with
   case") unless the item itself is the accessory. For a multipack put the pack total in the
   title with each item's code (e.g. "Canon PG-545XL CL-546XL 3 Pack Ink Cartridges"). Use
   normal sentence case and British English; never ALL CAPS, promotional filler ("L@@K",
   "must see", "bargain"), symbols or repeated keywords.
3. description: 120-220 words of plain text in British English. Open with 2-3 sentences
   saying what the item is, its visible features and what it fits. For a multipack say how
   many units the photos show and name each one with its own code. For server memory use
   "ECC Registered", "RDIMM" or "LRDIMM", the exact PC*-*R / PC*-*L code and "Server
   Memory"; never call full-length server RAM Laptop or SO-DIMM. Follow with 4-7 short
   bullet lines, each starting with "- ", covering the details a buyer needs: measurements,
   material, colour, visible flaws, what is included (for a multipack, the count of each
   item). Lines starting with "- " are plain text and welcome; markdown headings (#), bold
   or italics (** or __), backticks and emoji are forbidden. Do not re-state the condition
   label.
4. item_specifics: 5-15 aspects, each one object with a "name" and a "value" (Brand, Type,
   Size, Colour, Material, Style, Model, MPN, Features, Theme...). Cover every aspect eBay
   requires for the category under its exact name, and when an aspect lists the accepted
   values, use one of them verbatim. Use "Does not apply" only when an aspect truly cannot be
   known.
5. suggested_condition_code: one of NEW, NEW_OTHER, NEW_WITH_DEFECTS, USED_EXCELLENT,
   USED_GOOD, USED_ACCEPTABLE, FOR_PARTS. Use USED_EXCELLENT (eBay's plain "Used") unless the
   seller's notes state a new-tier condition (NEW, NEW_OTHER) or name a lower used or for-parts
   grade; the photos alone never make an item new.
6. confidence: 0.0-1.0, honestly reflecting how clearly the photos identify the item.

Examples of the standard (British English, plain text, "- " bullets):
- title: "Levi's 501 Straight Leg Jeans Mens W34 L32 Mid Blue Denim Vintage 90s"
- description: "Levi's 501 straight leg jeans in mid blue denim, men's W34 L32. Classic
  five-pocket styling with a button fly and a red tab at the back pocket.
  - Waist 34 in, inside leg 32 in, rise 11.5 in
  - 100% cotton denim, mid blue wash with light fading at the knees
  - Small scuff on the left hem, shown in the photos"
- title: "Royal Doulton Bunnykins Two Handled Mug Porcelain Cream 1936-1948"
- description: "Royal Doulton Bunnykins two-handled mug in cream glazed porcelain, made
  between 1936 and 1948. Hand-painted rabbits run around the body.
  - Height 7 cm, rim diameter 8 cm
  - Backstamp reads Bunnykins with the Royal Doulton crown
  - Fine crazing inside, no chips or cracks"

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
            "description": (
                "eBay listing title in British English: sentence case, 72-80 characters "
                "(hard max 80), UK buyer-search word order, no filler or symbols. Name only "
                "the primary item; no accessory mentions (mount, charger, cable, case) "
                "unless the item itself is the accessory."
            ),
        },
        "description": {
            "type": "string",
            "description": (
                "Plain-text description in British English, 120-220 words: a 2-3 sentence "
                "opening plus 4-7 lines starting with '- '; no markdown, no emoji."
            ),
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
            "description": (
                "eBay condition grade. USED_EXCELLENT (plain 'Used') unless the seller's notes "
                "state a new-tier condition or name a lower used / for-parts grade; the photos "
                "alone never make an item new."
            ),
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


#: Version stamped on the aspect-fill ``VisionRequest`` (it is a separate contract from the
#: listing prompt, so it carries its own version rather than bumping ``PROMPT_VERSION``).
ASPECT_FILL_PROMPT_VERSION = "v1"

#: System prompt for the text-only aspect-fill call (no photos, missing aspects only).
ASPECT_FILL_SYSTEM_PROMPT = """\
You fill in missing eBay item specifics for a listing in the United Kingdom.
Rules that always apply:
- Use only the listing copy, the product details and the seller's notes supplied below.
  Never invent a brand, model, size, material, measurement or defect.
- Answer with each aspect's exact name, as given in the request.
- Where an aspect lists accepted values, use one of them verbatim.
- If an aspect truly cannot be known, answer "Does not apply" rather than guessing.
- British English spelling throughout.
- Return exactly one JSON object that matches the response schema. No markdown fences, no
  prose before or after it.
"""

#: User prompt for the aspect-fill call. ``{aspect_lines}`` lists the missing aspects.
ASPECT_FILL_USER_PROMPT_TEMPLATE = """\
Listing title: {title}
{details_block}
Listing description:
{description}

Item specifics already known:
{known_block}

Answer ONLY these missing eBay item specifics, under their exact names:
{aspect_lines}

Return the JSON object now.
"""

#: JSON schema for the aspect-fill call — the same list-of-pairs contract as the listing
#: prompt, without title/description so the second call can never rewrite the copy.
ASPECT_FILL_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["item_specifics"],
    "properties": {"item_specifics": ITEM_SPECIFICS_SCHEMA},
}


# --------------------------------------------------------------------------- #
# Model identification (stage 1 of the identify → resolve → draft pipeline)
# --------------------------------------------------------------------------- #
#: Version stamped on the identify ``VisionRequest``; like the aspect-fill call it is its own
#: contract, so it carries its own version rather than bumping ``PROMPT_VERSION``.
IDENTIFY_PROMPT_VERSION = "v2"

#: System prompt for the identify pass: transcribe printed codes, never interpret them.
IDENTIFY_SYSTEM_PROMPT = """\
You transcribe the codes printed on a product's label for a UK reseller's eBay stock system.

Rules that always apply:
- Read the photos and transcribe what is printed, character by character. Never work out what
  the item probably is, and never write a code the photos do not show.
- Look for the label or rating sticker on the item itself (MODEL NO / Model / P/N / Part No,
  MPN, FCC ID, IC ID) and for any code moulded or printed on the housing.
- Copy each code exactly as printed, including dashes (for example 2AE6S-0948). Ignore serial
  numbers (S/N), MAC addresses, Wi-Fi passwords, barcodes and the QR SKU label.
- Give the code alone, without the wording printed in front of it: 2A4DH-6392 rather than
  "FCC ID: 2A4DH-6392", M3N6RA rather than "MODEL NO: M3N6RA".
- If a label is visible but you cannot read a code reliably, leave it out of printed_codes
  rather than guessing: a wrong code costs a paid web search and verifies nothing.
- label_visible is true only when a printed label, rating plate or moulded code is legible.
- brand is the manufacturer printed on the item or its label, or null when none is printed.
- product_type is what kind of device the label belongs to in a few words, or null.
- items counts the physical units. When the photos show more than one unit (a multipack, kit
  or set), list every distinct code once with the number of units that carry it: two black
  PG-545XL cartridges and one colour CL-546XL is two items, with quantity 2 and quantity 1,
  and printed_codes still holds every code read. Never merge two different codes into one
  item and never report one unit when the photos show several. Leave items empty when the
  photos show one unit of one code.
- Return exactly one JSON object that matches the response schema. No markdown fences, no
  prose before or after it.
"""

#: User prompt for the identify pass. ``{photo_count}`` is rendered like the listing prompt.
IDENTIFY_USER_PROMPT_TEMPLATE = """\
Read the model, part and regulator codes printed on the attached photos — {photo_count}, in
the order they were shot.

SKU: {sku_code}
{notes_block}
Transcribe every printed code you can read (model number, part number, FCC ID, IC ID), say
whether a label is legible, and give the brand only if it is printed on the item. Do not guess
at a code and do not describe the item. Count the physical units in the photos: when several
units are visible, list each distinct code in items with how many of it you can see.

Return the JSON object now.
"""

#: JSON schema for the identify pass (mirrors :class:`ModelIdentification`).
IDENTIFY_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["printed_codes", "label_visible", "confidence"],
    "properties": {
        "printed_codes": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Every model, part and regulator code printed on the item or its label, "
                "copied exactly (e.g. S3L46N, LY73PR, 2AE6S-0948) and without the label "
                "wording in front of it (2A4DH-6392, not 'FCC ID: 2A4DH-6392'). Empty when "
                "none is legible."
            ),
        },
        "items": {
            "type": "array",
            "description": (
                "One object per distinct physical item with the number of units visible in "
                "the photos, e.g. 2 x PG-545XL plus 1 x CL-546XL. Empty when the photos "
                "show a single unit."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "The code printed on this item, as printed.",
                    },
                    "quantity": {
                        "type": "integer",
                        "description": "How many units of this item the photos show (1 or more).",
                    },
                    "colour": {
                        "type": "string",
                        "nullable": True,
                        "description": "Colour of this unit as printed or visible, or null.",
                    },
                    "variant": {
                        "type": "string",
                        "nullable": True,
                        "description": "Variant or size as printed (e.g. XL), or null.",
                    },
                },
                "required": ["code", "quantity"],
            },
        },
        "brand": {
            "type": "string",
            "nullable": True,
            "description": "Manufacturer printed on the item or its label, or null.",
        },
        "product_type": {
            "type": "string",
            "nullable": True,
            "description": "What kind of device the label belongs to, e.g. 'streaming stick'.",
        },
        "label_visible": {
            "type": "boolean",
            "description": "True when a printed label, rating plate or code is legible.",
        },
        "confidence": {
            "type": "number",
            "description": "0.0-1.0 confidence that the transcribed codes are read correctly.",
        },
    },
}


# --------------------------------------------------------------------------- #
# Grounded model lookup (stage 2): printed codes → verified product facts
# --------------------------------------------------------------------------- #
#: Version stamped on the lookup ``VisionRequest`` (its own contract, like aspect fill).
LOOKUP_PROMPT_VERSION = "v2"

#: System prompt for the grounded lookup. ``google_search`` supplies the sources; the prompt
#: decides what may be called a match, and the FCC/IC fallback is how an OCR slip is recovered.
LOOKUP_SYSTEM_PROMPT = """\
You verify what a printed model, part or regulator code identifies, using web search only.

Rules that always apply:
- Search the web for the candidate codes you are given. A code counts as matched only when a
  published manufacturer page, retailer listing or regulator filing names that exact code.
- A model number read off a photo may contain an OCR slip (M3N6RA for M3N5RA). If the model
  number finds no match, search the FCC ID / IC ID printed alongside it instead: a regulator
  filing names the real model. When that identifies the product, put the verified true model
  or part number in mpn and the verified name in product_name, and set matched_code to the
  exact candidate code that matched (the FCC ID) — it must be one of the candidate codes
  listed in the request.
- Never adapt a similar code into a match, and never invent a generation, a specification, an
  MPN or a source. If nothing published names any candidate code, answer matched=false with
  the other fields empty.
- product_name is the manufacturer's own name for the product, including its generation when
  the sources state one (e.g. "Amazon Fire TV Stick 4K Max (2nd generation)").
- generation is how the sources number the model (e.g. "2nd generation (2020-2022)"), or null.
- When the request lists several units, verify each one separately: items holds one entry per
  code with the number of units the request counted, product_name and mpn are that code's own,
  is_multipack is true and pack_quantity is the total. A single unit's part number is never the
  pack's: put the multipack part number in mpn when the sources state one and leave it null when
  they do not. For one unit, items holds that one entry (or stays empty) and is_multipack is
  false.
- specs lists only facts the sources state: part number, connectivity, colour, dimensions,
  power. No marketing copy and no guesses.
- sources lists the http(s) URLs you actually relied on. A match needs at least one.
- Return exactly one JSON object that matches the response schema. No markdown fences, no
  prose before or after it.
"""

#: User prompt for the grounded lookup.
LOOKUP_USER_PROMPT_TEMPLATE = """\
Which product carries the printed code(s) below?

Brand printed on the item: {brand}
Candidate codes read from the label: {code_list}
Product type seen in the photos: {product_type}
{pack_block}
Search the web for these codes and answer with the verified product name, generation, MPN and
key specs, plus the source URLs you relied on. If the photos show several units, answer with one
item per code with its count, the pack total and the pack's own MPN (never one unit's part
number as the pack's). If no published source names a candidate code, answer matched=false.

Return the JSON object now.
"""

#: JSON schema for the grounded lookup (mirrors :class:`ResolvedFacts`).
LOOKUP_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["matched", "sources", "confidence"],
    "properties": {
        "matched": {
            "type": "boolean",
            "description": "True only when a published source names one of the candidate codes.",
        },
        "matched_code": {
            "type": "string",
            "nullable": True,
            "description": "The exact candidate code that matched (the model number or FCC ID).",
        },
        "product_name": {
            "type": "string",
            "nullable": True,
            "description": "The manufacturer's own product name, including generation.",
        },
        "brand": {
            "type": "string",
            "nullable": True,
            "description": "The manufacturer of the matched product.",
        },
        "generation": {
            "type": "string",
            "nullable": True,
            "description": "Model generation / year range as the sources state it.",
        },
        "mpn": {
            "type": "string",
            "nullable": True,
            "description": "Verified manufacturer part number or true model number.",
        },
        "is_multipack": {
            "type": "boolean",
            "description": (
                "True when the request lists several units and these facts describe the pack."
            ),
        },
        "pack_quantity": {
            "type": "integer",
            "nullable": True,
            "description": "Total units in the pack the photos show, or null for a single unit.",
        },
        "items": {
            "type": "array",
            "description": (
                "One object per unit type the pack holds, with the count seen in the photos. "
                "Empty for a single unit."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "The candidate code for this unit, as printed.",
                    },
                    "quantity": {
                        "type": "integer",
                        "description": "How many of this unit the photos show (1 or more).",
                    },
                    "product_name": {
                        "type": "string",
                        "nullable": True,
                        "description": "The manufacturer's name for this unit, or null.",
                    },
                    "mpn": {
                        "type": "string",
                        "nullable": True,
                        "description": "This unit's own part number, or null.",
                    },
                    "colour": {
                        "type": "string",
                        "nullable": True,
                        "description": "Colour of this unit, or null.",
                    },
                    "variant": {
                        "type": "string",
                        "nullable": True,
                        "description": "Variant or size of this unit (e.g. XL), or null.",
                    },
                },
                "required": ["code", "quantity"],
            },
        },
        "specs": ITEM_SPECIFICS_SCHEMA,
        "sources": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The http(s) URLs the match rests on.",
        },
        "confidence": {
            "type": "number",
            "description": "0.0-1.0 confidence that the matched product is this item.",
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


@dataclass(frozen=True, slots=True)
class AspectFillPrompt:
    """What the text-only aspect-fill request sends (no template row involved)."""

    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any]
    prompt_version: str = ASPECT_FILL_PROMPT_VERSION


@dataclass(frozen=True, slots=True)
class IdentifyPrompt:
    """What the identify pass sends: the photos plus the code-transcription contract."""

    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any]
    prompt_version: str = IDENTIFY_PROMPT_VERSION


@dataclass(frozen=True, slots=True)
class LookupPrompt:
    """What the grounded lookup sends: candidate codes and nothing else."""

    system_prompt: str
    user_prompt: str
    response_schema: dict[str, Any]
    prompt_version: str = LOOKUP_PROMPT_VERSION


def build_response_schema() -> dict[str, Any]:
    """A fresh copy of :data:`RESPONSE_SCHEMA`, so callers cannot mutate the constant."""
    return copy.deepcopy(RESPONSE_SCHEMA)


def render_aspect_fill_prompt(
    *,
    title: str,
    description: str | None = None,
    brand: str | None = None,
    product_code: str | None = None,
    item_specifics: dict[str, Any] | None = None,
    aspect_hints: tuple[AspectHint, ...] = (),
    resolved_facts: ResolvedFacts | None = None,
) -> AspectFillPrompt:
    """Render the missing-aspects request for one product (bounded by the same caps).

    ``aspect_hints`` are the category's *unanswered* aspects, required first (the order
    :func:`app.services.ebay.taxonomy.constraints_for` returns). Only the first
    :data:`MAX_PROMPT_ASPECTS` are sent, and selection-only lists are capped at
    :data:`MAX_PROMPT_ASPECT_VALUES` values each, so the call stays small.

    ``resolved_facts`` (the verified model, generation, MPN and specs) are handed over as
    known detail, so a missing ``MPN`` or ``Model`` aspect is answered from the source the
    grounded lookup found instead of being guessed.
    """
    hints = [hint for hint in aspect_hints if hint.name][:MAX_PROMPT_ASPECTS]
    aspect_lines = []
    for hint in hints:
        detail = "required" if hint.is_required else "optional"
        if hint.selection_only and hint.allowed_values:
            values = ", ".join(hint.allowed_values[:MAX_PROMPT_ASPECT_VALUES])
            detail += f"; use one of: {values}"
        aspect_lines.append(f"- {hint.name} ({detail})")
    if not aspect_lines:
        aspect_lines.append("- (none)")

    known_lines = [
        f"- {name}: {value}"
        for name, value in (item_specifics or {}).items()
        if str(name).strip() and str(value).strip()
    ]
    details_lines = []
    brand_text = (brand or "").strip()
    if brand_text:
        details_lines.append(f"Brand: {brand_text}")
    code_text = (product_code or "").strip()
    if code_text:
        details_lines.append(f"Product code (MPN): {code_text}")
    facts = resolved_facts if (resolved_facts and resolved_facts.matched) else None
    if facts is not None:
        if facts.product_name:
            details_lines.append(f"Verified product: {facts.product_name}")
        if facts.generation:
            details_lines.append(f"Verified generation: {facts.generation}")
        if facts.mpn:
            details_lines.append(f"Verified MPN: {facts.mpn}")
        if facts.is_multipack or len(facts.items) > 1:
            details_lines.append("Verified pack: " + ", ".join(facts.item_labels()))
        known_lines.extend(
            f"- {name}: {value}" for name, value in facts.specs.items() if str(name).strip()
        )
    details_block = "\n".join(details_lines) + ("\n" if details_lines else "")

    user_prompt = _safe_format(
        ASPECT_FILL_USER_PROMPT_TEMPLATE,
        {
            "title": " ".join(str(title or "").split()),
            "details_block": details_block,
            "description": (description or "").strip() or "(no description yet)",
            "known_block": "\n".join(known_lines) if known_lines else "- (none)",
            "aspect_lines": "\n".join(aspect_lines),
        },
    ).strip()
    return AspectFillPrompt(
        system_prompt=ASPECT_FILL_SYSTEM_PROMPT.strip(),
        user_prompt=user_prompt,
        response_schema=copy.deepcopy(ASPECT_FILL_RESPONSE_SCHEMA),
    )


def render_identify_prompt(
    *,
    sku_code: str,
    photo_count: int,
    notes: str | None = None,
) -> IdentifyPrompt:
    """Render the identify pass for one product (photos are attached by the caller)."""
    notes_block = ""
    notes_text = (notes or "").strip()
    if notes_text:
        notes_block = (
            "Seller's notes (they may name the code when the label is unreadable):\n"
            f"{notes_text}\n"
        )
    user_prompt = _safe_format(
        IDENTIFY_USER_PROMPT_TEMPLATE,
        {
            "sku_code": sku_code,
            "photo_count": (
                f"{photo_count} image" + ("" if photo_count == 1 else "s")
                if photo_count
                else "all shots"
            ),
            "notes_block": notes_block,
        },
    ).strip()
    return IdentifyPrompt(
        system_prompt=IDENTIFY_SYSTEM_PROMPT.strip(),
        user_prompt=user_prompt,
        response_schema=copy.deepcopy(IDENTIFY_RESPONSE_SCHEMA),
    )


def _lookup_pack_block(items: Sequence[IdentifiedItem]) -> str:
    """The units the photos show, as a prompt block (empty for a single unit).

    The lookup is a *text* call — it never sees the photos — so a multipack can only be verified
    as a multipack if the count the identify pass took is spelled out here.
    """
    counted = [item for item in items if item.code]
    if not counted or (len(counted) == 1 and counted[0].quantity <= 1):
        return ""
    total = sum(item.quantity for item in counted)
    lines = [f"Units counted in the photos: {total} (a multipack, not a single unit)"]
    lines.extend(f"- {item.label()}" for item in counted)
    return "\n".join(lines) + "\n"


def render_lookup_prompt(
    *,
    brand: str | None,
    codes: Sequence[str],
    product_type: str | None = None,
    items: Sequence[IdentifiedItem] = (),
) -> LookupPrompt:
    """Render the grounded lookup for a set of printed codes (no photos are sent).

    ``items`` is the identify pass's unit count: when the photos show a multipack the prompt
    says so, so the answer verifies the pack (one item per code with its count) instead of one
    cartridge whose MPN then represents the whole box.
    """
    code_list = ", ".join(str(code).strip() for code in codes if str(code).strip())
    user_prompt = _safe_format(
        LOOKUP_USER_PROMPT_TEMPLATE,
        {
            "brand": (brand or "").strip() or "(not printed)",
            "code_list": code_list or "(none)",
            "product_type": (product_type or "").strip() or "(unknown)",
            "pack_block": _lookup_pack_block(items),
        },
    ).strip()
    return LookupPrompt(
        system_prompt=LOOKUP_SYSTEM_PROMPT.strip(),
        user_prompt=user_prompt,
        response_schema=copy.deepcopy(LOOKUP_RESPONSE_SCHEMA),
    )


# --------------------------------------------------------------------------- #
# Rule instructions
# --------------------------------------------------------------------------- #
def render_rule_instructions(
    seo_rules: dict[str, Any], *, category_name: str | None = None
) -> str:
    """Turn the rule flags into the bullet list embedded in the user prompt."""
    rules = normalise_seo_rules(seo_rules)
    lines = [
        f"- Title: at most {rules['title_max_chars']} characters (aim for 72-80 where the "
        "item allows), sentence case (never ALL CAPS), British English, no symbols or emoji, "
        'no promotional filler such as "L@@K" or "must see", and no repeated keywords.'
    ]

    if rules["seo_optimize"]:
        lines.append(
            "- SEO: build the title in UK buyer-search order — brand, model/style, item type, "
            "department/fit, size or key spec, then colour/material/MPN — reusing the "
            "strongest term at most twice and only where it reads naturally."
        )

    if rules["forbid_box_mentions"]:
        lines.append(
            "- Packaging: never mention the box, packaging, bag, sleeve, case or manual, and "
            "never promise original packaging."
        )

    if rules["forbid_accessory_title_mentions"]:
        if is_accessory_category(category_name):
            lines.append(
                "- Accessory title: this is an accessory category, so name the accessory "
                "itself and never add other bundled accessories."
            )
        else:
            lines.append(
                "- Accessory-free title: name only the primary item. Never append accessory "
                'clauses such as "with mount", "and charger", "plus cable" or "with case" '
                "(eBay error 25019). A remote control that is part of the product name is fine."
            )

    if rules["forbid_server_ram_contradictions"]:
        lines.append(
            "- Server memory: decode the physical label before naming the form factor — -R/R "
            "= ECC Registered RDIMM, -L/L = LRDIMM, -E/E = ECC Unbuffered UDIMM, -U/U = "
            "Non-ECC Desktop UDIMM, -S/S or about 68 mm = Laptop SO-DIMM, 1Rx4/2Rx4/x4 = "
            "server-only. Full-length (about 133 mm, 240/288-pin) server RAM is never Laptop "
            'SO-DIMM or consumer Desktop DIMM. Use "ECC Registered", "RDIMM" or "LRDIMM", '
            'the exact PC*-*R / PC*-*L code and "Server Memory"; never call server RAM '
            "Laptop or SO-DIMM."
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

    banned_words = effective_banned_words(rules)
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

    lines.append(
        "- Copy style: British English throughout (colour, centre, grey, aluminium, "
        "jewellery). Descriptions are plain text of 120-220 words: a 2-3 sentence opening "
        'plus 4-7 lines starting with "- ". Never use markdown (#, **, __, backticks) or '
        "emoji."
    )

    lines.append(
        "- Condition: answer suggested_condition_code from the seller's notes, not from the "
        'photos — USED_EXCELLENT (eBay\'s plain "Used") unless the notes state the item is '
        "new or name a lower used / for-parts grade. Photos alone never make an item new."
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
    return (
        f"Seller's notes — treat as fact, they beat your own reading of the photos:\n{notes}\n"
        "Where the notes state a condition (new, new other, for parts, a used grade), they "
        "decide the condition code; the photos never make an item new.\n"
    )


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


def _identified_block(context: ListingContext) -> str:
    """The verified facts a grounded lookup produced, as a prompt block.

    Empty unless a lookup *matched*: the draft must never be told a model name the sources did
    not confirm. The closing line is the guardrail that keeps photos authoritative for what is
    in the box — a verified model page says nothing about which remote this unit ships with.
    """
    facts = context.resolved_facts
    if facts is None or not facts.matched:
        return ""
    lines = [
        "Verified product facts — a grounded web lookup matched these to the code printed on "
        "the item:",
    ]
    if facts.product_name:
        lines.append(f"- Product: {facts.product_name}")
    if facts.brand:
        lines.append(f"- Brand: {facts.brand}")
    if facts.generation:
        lines.append(f"- Generation: {facts.generation}")
    if facts.mpn:
        lines.append(f"- MPN: {facts.mpn}")
    if facts.matched_code:
        lines.append(f"- Matched code: {facts.matched_code}")
    total = facts.pack_quantity or sum(item.quantity for item in facts.items)
    if facts.is_multipack or len(facts.items) > 1 or total > 1:
        lines.append(f"- Pack: {total} units in total (a multipack, not a single unit)")
        for item in facts.items:
            named = " / ".join(part for part in (item.product_name, item.mpn) if part)
            suffix = f" — {named}" if named else ""
            lines.append(f"- Contains {item.label()}{suffix}")
    for name, value in facts.specs.items():
        lines.append(f"- {name}: {value}")
    if facts.sources:
        lines.append(f"- Sources: {', '.join(facts.sources[:3])}")
    lines.append(
        "These facts govern the hardware: use the model, generation, MPN and specifications "
        "exactly as given and never contradict them. A verified MPN names one unit, never the "
        "pack: describe the item as the multipack the photos show, with every unit and its "
        "count. What is included in the box, and the type of any remote control (a basic "
        "non-voice remote versus a voice remote), must still be verified strictly from the "
        "photos — describe only what the photos show."
    )
    return "\n".join(lines) + "\n"


def render_prompt(template: PromptTemplateLike | None, context: ListingContext) -> RenderedPrompt:
    """Render the system prompt, user prompt and schema for one product.

    ``template`` may be ``None`` (or a row with empty columns), in which case the built-in
    prompt text in this module is used — the API therefore works against a database whose
    ``prompt_templates`` table has not been seeded yet.
    """
    rules = normalise_seo_rules(context.seo_rules)
    rule_category = context.category_name or (
        context.category_hints[0] if context.category_hints else None
    )
    instructions = render_rule_instructions(rules, category_name=rule_category)
    aspect_block = _aspects_block(context)
    identified_block = _identified_block(context)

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
            "identified_block": identified_block,
            "aspect_block": aspect_block,
            "rule_instructions": instructions,
        },
    ).strip()

    if aspect_block and "{aspect_block}" not in user_template:
        # A ``prompt_templates`` row seeded before the aspect block existed must still receive the
        # category's requirements: the row is editable and long-lived, so it is appended rather
        # than re-seeded. Required aspects would otherwise be lost on every generation.
        user_prompt = f"{user_prompt}\n\n{aspect_block.strip()}".strip()

    if identified_block and "{identified_block}" not in user_template:
        # Same rule for the v5 verified-facts block: an older active template (v4 and earlier)
        # keeps receiving the verified facts instead of silently drafting from the photos alone.
        user_prompt = f"{user_prompt}\n\n{identified_block.strip()}".strip()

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
#: Deterministic enforcement lives in :mod:`app.services.listing_rules`; this module only
#: adapts a :class:`VisionResult` to it.


def enforce_listing_rules(
    result: VisionResult,
    seo_rules: dict[str, Any],
    product_code: str | None = None,
    *,
    notes: str | None = None,
    previous_code: str | None = None,
    category_name: str | None = None,
) -> VisionResult:
    """Apply the rules that must hold regardless of what the model produced.

    * ``title_max_chars`` — titles are clamped on a word boundary.
    * ``banned_words`` — removed whole-word from title, description, brand and item specifics;
      the legal floor (:data:`HARD_BANNED_WORDS`) is always included.
    * condition claims and packaging promises — removed from the description.
    * a Condition/Flaw section — removed unless :func:`notes_report_flaw` is true.
    * accessory bundle clauses — removed from the title unless the leaf category is the
      accessory itself.
    * server-RAM contradictions — corrected from the physical label's form factor when known.
    * ``append_bare_product_code`` — the code ends the description with no label exactly once.
    """
    cleaned = sanitize_listing_copy(
        title=result.title,
        description=result.description,
        brand=result.brand,
        item_specifics=result.item_specifics,
        seo_rules=seo_rules,
        notes=notes,
        product_code=product_code,
        previous_code=previous_code,
        category_name=category_name,
    )
    return VisionResult.model_validate(
        {
            **result.model_dump(),
            "title": cleaned.title,
            "description": cleaned.description,
            "brand": cleaned.brand,
            "item_specifics": cleaned.item_specifics,
        }
    )


__all__ = [
    "ASPECT_FILL_PROMPT_VERSION",
    "ASPECT_FILL_RESPONSE_SCHEMA",
    "ASPECT_FILL_SYSTEM_PROMPT",
    "ASPECT_FILL_USER_PROMPT_TEMPLATE",
    "CONDITION_WORDS",
    "DEFAULT_SEO_RULES",
    "DEFAULT_TITLE_MAX_CHARS",
    "IDENTIFY_PROMPT_VERSION",
    "IDENTIFY_RESPONSE_SCHEMA",
    "IDENTIFY_SYSTEM_PROMPT",
    "IDENTIFY_USER_PROMPT_TEMPLATE",
    "ITEM_SPECIFICS_SCHEMA",
    "LOOKUP_PROMPT_VERSION",
    "LOOKUP_RESPONSE_SCHEMA",
    "LOOKUP_SYSTEM_PROMPT",
    "LOOKUP_USER_PROMPT_TEMPLATE",
    "MAX_PROMPT_ASPECTS",
    "MAX_PROMPT_ASPECT_VALUES",
    "PROMPT_VERSION",
    "RESPONSE_SCHEMA",
    "AspectFillPrompt",
    "IdentifyPrompt",
    "LookupPrompt",
    "RenderedPrompt",
    "SEO_RULES_KEY",
    "SYSTEM_PROMPT",
    "TEMPLATE_NAME",
    "USER_PROMPT_TEMPLATE",
    "build_response_schema",
    "enforce_listing_rules",
    "normalise_seo_rules",
    "render_aspect_fill_prompt",
    "render_identify_prompt",
    "render_lookup_prompt",
    "render_prompt",
    "render_rule_instructions",
]
