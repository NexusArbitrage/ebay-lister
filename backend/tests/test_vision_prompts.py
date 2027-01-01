"""The prompt renderer and the deterministic post-processor (PLAN.md §5.2 / §5.3).

Pure functions on purpose: no database, no network, no FastAPI. If a rule can only be
upheld by the model's goodwill it is not tested here — those live in
:func:`app.services.vision.prompts.enforce_listing_rules` and that is exactly what these
tests pin down.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from app.services.listing_rules import (
    MSG_ACCESSORY_TITLE,
    MSG_SERVER_RAM_CONTRADICTION,
    apply_uk_spelling,
    listing_copy_errors,
    sanitize_listing_copy,
    strip_accessory_title_mentions,
    strip_markdown_and_emoji,
    tidy_listing_copy,
)
from app.services.vision.base import AspectHint, ListingContext, ResolvedFacts, VisionResult
from app.services.vision.prompts import (
    DEFAULT_SEO_RULES,
    MAX_PROMPT_ASPECT_VALUES,
    MAX_PROMPT_ASPECTS,
    PROMPT_VERSION,
    TEMPLATE_NAME,
    build_response_schema,
    enforce_listing_rules,
    normalise_seo_rules,
    render_prompt,
    render_rule_instructions,
)


def result(**overrides: Any) -> VisionResult:
    """A model answer with everything filled in, so each test can vary one field."""
    payload: dict[str, Any] = {
        "title": "Screen Stars Vintage Band Tee Black Cotton Large",
        "description": "Black cotton t-shirt with a printed band graphic.\n\nSingle stitch hems.",
        "brand": "Screen Stars",
        "category_suggestion": "Men's T-Shirts",
        "item_specifics": [{"name": "Type", "value": "T-Shirt"}, {"name": "Size", "value": "L"}],
        "suggested_condition_code": "USED_GOOD",
        "confidence": 0.8,
    }
    payload.update(overrides)
    return VisionResult.model_validate(payload)


def context(**overrides: Any) -> ListingContext:
    """A listing context with every optional block filled in."""
    payload: dict[str, Any] = {
        "sku_code": "SKU-0001",
        "seo_rules": dict(DEFAULT_SEO_RULES),
        "notes": "small repair at the left cuff",
        "product_code": "774920",
        "category_hints": ("Men's T-Shirts", "Vintage Tees"),
        "photo_count": 2,
    }
    payload.update(overrides)
    return ListingContext(**payload)


# --------------------------------------------------------------------------- #
# Rule normalisation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("junk", [None, "nonsense", 42, [], {"title_max_chars": "wide"}])
def test_normalise_falls_back_to_defaults_for_unusable_values(junk: Any) -> None:
    assert normalise_seo_rules(junk) == DEFAULT_SEO_RULES


def test_normalise_clamps_and_coerces_every_field() -> None:
    rules = normalise_seo_rules(
        {
            "title_max_chars": 5,  # below the floor
            "seo_optimize": "yes",  # not a bool, ignored
            "forbid_box_mentions": False,
            "banned_words": ["  Replica ", "", 7],
        }
    )

    assert rules["title_max_chars"] == 20
    assert rules["seo_optimize"] is DEFAULT_SEO_RULES["seo_optimize"]
    assert rules["forbid_box_mentions"] is False
    assert rules["banned_words"] == ["replica", "7"]
    assert normalise_seo_rules({"title_max_chars": 500})["title_max_chars"] == 80


def test_rule_instructions_track_the_toggles() -> None:
    default = render_rule_instructions(DEFAULT_SEO_RULES)
    assert "at most 80 characters" in default
    assert "- SEO:" in default
    assert "never mention the box" in default
    assert "Accessory-free title" in default
    assert "Server memory" in default
    assert "never use rep, reps, replica, replicas" in default
    assert "bare number" in default

    stripped = render_rule_instructions(
        {
            **DEFAULT_SEO_RULES,
            "title_max_chars": 60,
            "seo_optimize": False,
            "forbid_box_mentions": False,
            "forbid_condition_words_in_description": False,
            "omit_condition_section_unless_flawed": False,
            "forbid_accessory_title_mentions": False,
            "forbid_server_ram_contradictions": False,
            "banned_words": [],
            "append_bare_product_code": False,
        }
    )
    assert "at most 60 characters" in stripped
    assert "- SEO:" not in stripped
    assert "never mention the box" not in stripped
    assert "Condition wording" not in stripped
    assert "Condition section" not in stripped
    assert "Accessory-free title" not in stripped
    assert "Server memory" not in stripped
    # The hard floor survives even when the stored list is empty.
    assert "never use rep, reps, replica, replicas" in stripped
    assert "bare number" not in stripped


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def test_render_prompt_falls_back_to_the_builtin_template() -> None:
    rendered = render_prompt(None, context())

    assert rendered.prompt_version == PROMPT_VERSION
    assert rendered.template_name == TEMPLATE_NAME
    assert rendered.template_id is None
    assert rendered.model is None
    assert rendered.provider is None

    prompt = rendered.user_prompt
    assert "2 images" in prompt
    assert "SKU: SKU-0001" in prompt
    assert "Product code (printed on the item or its packaging): 774920" in prompt
    assert "Seller's notes — treat as fact" in prompt
    assert "Categories this seller has used recently: Men's T-Shirts, Vintage Tees" in prompt
    assert rendered.rule_instructions in prompt
    assert "Return the JSON object now." in prompt
    assert "You are a meticulous eBay listing specialist" in rendered.system_prompt

    # The schema is the one the provider is asked to honour.
    assert rendered.response_schema["required"] == [
        "title",
        "description",
        "item_specifics",
        "confidence",
    ]
    # Gemini's Developer API cannot express a string map, so aspects are a list of pairs.
    assert rendered.response_schema["properties"]["item_specifics"]["type"] == "array"


def test_render_prompt_omits_empty_blocks() -> None:
    rendered = render_prompt(
        None,
        context(notes="   ", product_code=None, category_hints=(), photo_count=1),
    )

    assert "Seller's notes" not in rendered.user_prompt
    assert "Product code (printed on the item" not in rendered.user_prompt
    assert "Categories this seller has used recently" not in rendered.user_prompt
    assert "1 image," in rendered.user_prompt  # singular, and not "1 images"


# --------------------------------------------------------------------------- #
# Category aspect hints
# --------------------------------------------------------------------------- #
def test_aspect_hints_render_required_and_selection_only_lines() -> None:
    hints = (
        AspectHint(
            name="Brand",
            is_required=True,
            selection_only=True,
            allowed_values=("Nike", "Adidas"),
        ),
        AspectHint(name="Size"),
    )

    prompt = render_prompt(None, context(aspect_hints=hints)).user_prompt

    assert "Item specifics for this category (eBay's own list):" in prompt
    assert "- Brand (required; use one of: Nike, Adidas)" in prompt
    assert "- Size (optional)" in prompt
    assert "Answer every required aspect under its exact name" in prompt


def test_no_hints_means_no_aspect_block() -> None:
    assert "Item specifics for this category" not in render_prompt(None, context()).user_prompt


def test_aspect_hints_are_appended_to_a_stored_template_without_the_placeholder() -> None:
    """The seeded row predates the block, so it is appended rather than silently dropped."""
    rendered = render_prompt(StoredTemplate(), context(aspect_hints=(AspectHint(name="Brand"),)))

    assert rendered.user_prompt.startswith("SKU-0001 | 2 images |  | ")
    assert "Item specifics for this category (eBay's own list):" in rendered.user_prompt
    assert rendered.user_prompt.endswith(
        "Answer every required aspect under its exact name, and use a listed value verbatim "
        "wherever one is given."
    )


def test_the_aspect_block_and_its_value_lists_are_capped() -> None:
    many = tuple(AspectHint(name=f"Colour {index}") for index in range(MAX_PROMPT_ASPECTS + 5))
    capped = render_prompt(None, context(aspect_hints=many)).user_prompt
    assert f"- Colour {MAX_PROMPT_ASPECTS - 1} (optional)" in capped
    assert f"- Colour {MAX_PROMPT_ASPECTS} (optional)" not in capped

    values = tuple(f"Value {index}" for index in range(MAX_PROMPT_ASPECT_VALUES + 5))
    rendered = render_prompt(
        None,
        context(
            aspect_hints=(
                AspectHint(name="Brand", selection_only=True, allowed_values=values),
            )
        ),
    ).user_prompt
    assert f"Value {MAX_PROMPT_ASPECT_VALUES - 1}" in rendered
    assert f"Value {MAX_PROMPT_ASPECT_VALUES}" not in rendered


@dataclass
class StoredTemplate:
    """Stand-in for a ``prompt_templates`` row (rendering only reads attributes)."""

    system_prompt: str = "Custom system prompt."
    user_prompt_template: str = "{sku_code} | {photo_count} | {nope} | {rule_instructions}"
    response_schema: dict[str, Any] = None  # type: ignore[assignment]
    version: str = "v7"
    name: str = "custom"
    provider: str = "gemini"
    model: str = "gemini-2.5-flash"
    id: int = 42


def test_render_prompt_uses_a_stored_template_and_ignores_unknown_placeholders() -> None:
    rendered = render_prompt(StoredTemplate(), context())

    assert rendered.template_id == 42
    assert rendered.template_name == "custom"
    assert rendered.prompt_version == "v7"
    assert rendered.model == "gemini-2.5-flash"
    assert rendered.provider == "gemini"
    assert rendered.system_prompt == "Custom system prompt."
    assert rendered.user_prompt.startswith("SKU-0001 | 2 images |  | ")
    # An empty response_schema column falls back to the built-in contract.
    assert rendered.response_schema == build_response_schema()


def test_render_prompt_survives_a_broken_template() -> None:
    broken = StoredTemplate(user_prompt_template="Write the listing for {sku_code", version="")

    rendered = render_prompt(broken, context())

    # Unbalanced braces: the raw template is passed through rather than raising.
    assert rendered.user_prompt == "Write the listing for {sku_code"
    assert rendered.prompt_version == PROMPT_VERSION


def test_build_response_schema_returns_an_independent_copy() -> None:
    first = build_response_schema()
    first["required"].append("brand")
    first["properties"]["title"]["type"] = "integer"
    first["properties"]["item_specifics"]["items"]["required"].append("unit")

    assert "brand" not in build_response_schema()["required"]
    assert build_response_schema()["properties"]["title"]["type"] == "string"
    assert build_response_schema()["properties"]["item_specifics"]["items"]["required"] == [
        "name",
        "value",
    ]


# --------------------------------------------------------------------------- #
# Enforcement
# --------------------------------------------------------------------------- #
def test_title_is_clamped_on_a_word_boundary() -> None:
    draft = result(title="Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee")
    rules = {**DEFAULT_SEO_RULES, "title_max_chars": 40}

    title = enforce_listing_rules(draft, rules).title

    assert len(title) <= 40
    assert title == "Vintage Band Graphic T-Shirt Black"


def test_title_shorter_than_the_limit_is_only_tidied() -> None:
    draft = result(title="  Oversized   Wool   Coat  ")

    assert enforce_listing_rules(draft, DEFAULT_SEO_RULES).title == "Oversized Wool Coat"


def test_banned_words_are_removed_whole_word_only() -> None:
    draft = result(
        brand="Replica",
        description="Replica of a 1978 tour shirt. Reproduction print, not an original.",
    )

    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES)

    assert cleaned.title == "Screen Stars Vintage Band Tee Black Cotton Large"
    assert "Replica of" not in cleaned.description
    assert cleaned.description.startswith("of a 1978 tour shirt.")
    # "Reproduction" merely contains "rep" — a whole-word rule must leave it alone.
    assert "Reproduction print" in cleaned.description
    assert cleaned.brand is None  # a banned word must not survive as the brand


def test_product_code_is_appended_bare_exactly_once() -> None:
    draft = result(
        description="Black cotton tee.\n\nProduct code: 774920\n\nSingle stitch hems.",
    )

    description = enforce_listing_rules(draft, DEFAULT_SEO_RULES, "774920").description

    assert description.count("774920") == 1
    assert description.endswith("\n\n774920")
    assert "Product code" not in description
    assert "Single stitch hems." in description


def test_product_code_is_quietly_dropped_when_the_rule_is_off() -> None:
    rules = {**DEFAULT_SEO_RULES, "append_bare_product_code": False}
    draft = result(description="Black cotton tee.\n\nProduct code: 774920")

    description = enforce_listing_rules(draft, rules, "774920").description

    assert description == "Black cotton tee.\n\nProduct code: 774920"


def test_no_product_code_means_no_footer() -> None:
    draft = result(description="Black cotton tee.")

    assert enforce_listing_rules(draft, DEFAULT_SEO_RULES, None).description == "Black cotton tee."
    assert enforce_listing_rules(draft, DEFAULT_SEO_RULES, "  ").description == "Black cotton tee."


def test_enforcement_is_idempotent() -> None:
    draft = result(
        title=(
            "Replica Screen Stars Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee 1982"
        ),
        description="Replica tee.\n\nProduct code: 774920\n\nLight wear to the print.",
        brand="Replica",
    )
    rules = {**DEFAULT_SEO_RULES, "title_max_chars": 45}

    once = enforce_listing_rules(draft, rules, "774920")
    twice = enforce_listing_rules(once, rules, "774920")

    assert once == twice
    assert len(once.title) <= 45
    assert once.description.endswith("\n\n774920")


# --------------------------------------------------------------------------- #
# P4 copy guardrails
# --------------------------------------------------------------------------- #
def test_hard_banned_words_are_whole_word_and_cannot_be_configured_away() -> None:
    draft = result(
        title="Replica Screen Stars Tee 774920",
        description="Reps are not sold here. Repair and replacement parts are fine.",
        brand="Replicas",
    )

    cleaned = enforce_listing_rules(
        draft,
        {**DEFAULT_SEO_RULES, "banned_words": []},
        "774920",
    )

    assert cleaned.title == "Screen Stars Tee"
    assert cleaned.description.startswith("are not sold here.")
    assert "Repair and replacement parts are fine." in cleaned.description
    assert cleaned.brand is None


def test_a_condition_section_is_removed_unless_the_notes_report_a_flaw() -> None:
    draft = result(
        description=(
            "Black cotton tee with a printed graphic.\n\n"
            "Condition: Excellent\n\n"
            "No issues at all, ready to wear."
        )
    )

    without_flaw = enforce_listing_rules(draft, DEFAULT_SEO_RULES, notes=None)
    with_flaw = enforce_listing_rules(
        draft, DEFAULT_SEO_RULES, notes="small stain on the left cuff"
    )

    assert "Condition" not in without_flaw.description
    assert "No issues at all" not in without_flaw.description
    assert "Black cotton tee" in without_flaw.description
    assert "Condition: Excellent" in with_flaw.description


def test_notes_negations_do_not_create_a_flaw_section_excuse() -> None:
    draft = result(description="Black tee.\n\nCondition: Excellent\n\nClean throughout.")

    for notes in ("no flaws", "no scratches or wear", "flawless", "no repairs needed"):
        cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES, notes=notes)
        assert "Condition" not in cleaned.description, notes


def test_condition_claims_and_packaging_promises_are_stripped_but_flaws_survive() -> None:
    draft = result(
        description=(
            "This is brand new with tags. Comes with the original box. "
            "Good condition, light stain on the cuff."
        )
    )

    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES, notes=None)

    assert "brand new" not in cleaned.description.lower()
    assert "box" not in cleaned.description.lower()
    assert "good condition" not in cleaned.description.lower()
    assert "light stain on the cuff" in cleaned.description


def test_a_draft_that_is_entirely_guardrail_copy_does_not_fall_back_to_the_original() -> None:
    draft = result(title="Replica", description="BNIB. Brand new with tags, in the box.")

    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES, notes=None)

    assert cleaned.title == "Item"
    assert cleaned.description == "See photos for details."
    assert "replica" not in cleaned.title.lower()
    assert "bnib" not in cleaned.description.lower()
    assert "box" not in cleaned.description.lower()


def test_bnib_bnwt_unboxed_and_no_box_are_covered() -> None:
    draft = result(description="BNIB. BNWT. Unboxed, no box. Black cotton tee.")

    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES, notes=None)

    assert cleaned.description == "Black cotton tee."


def test_used_for_storage_is_not_a_condition_claim() -> None:
    draft = result(description="Used for storage only. Black cotton tee.")

    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES, notes=None)

    assert cleaned.description.startswith("Used for storage only.")


def test_the_bare_product_code_footer_tracks_code_changes() -> None:
    draft = result(
        title="Screen Stars Tee 222",
        description="Black cotton tee.\n\nProduct code: 111\n\n111",
    )

    cleaned = enforce_listing_rules(
        draft,
        DEFAULT_SEO_RULES,
        "222",
        previous_code="111",
    )

    assert cleaned.title == "Screen Stars Tee"
    assert "111" not in cleaned.description
    assert cleaned.description.endswith("\n\n222")
    assert cleaned.description.count("222") == 1


# --------------------------------------------------------------------------- #
# v2 copy tidy: plain text + British English
# --------------------------------------------------------------------------- #
def test_tidy_listing_copy_turns_markdown_into_plain_british_text() -> None:
    messy = (
        "## Vintage Tee\n\n"
        "**Soft** cotton in a classic gray color with _centre_ seam.\n\n"
        "* Comfortable fit\n"
        "* Bold 80s print 👕\n"
    )

    tidy = tidy_listing_copy(messy)

    assert tidy == (
        "Vintage Tee\n\n"
        "Soft cotton in a classic grey colour with centre seam.\n\n"
        "- Comfortable fit\n"
        "- Bold 80s print"
    )
    # Idempotent: running it again changes nothing.
    assert tidy_listing_copy(tidy) == tidy


def test_uk_spelling_keeps_case_and_leaves_substrings_alone() -> None:
    assert apply_uk_spelling("Color, COLOR, Center seam.") == "Colour, COLOUR, Centre seam."
    assert apply_uk_spelling("Colorful character") == "Colorful character"
    assert strip_markdown_and_emoji("Plain **bold** text 🔥.") == "Plain bold text."


def test_enforcement_tidies_model_copy_before_the_code_footer() -> None:
    draft = result(
        title="**Vintage** Gray Tee 👕",
        description="## Details\n\n**Soft** cotton, *gray* color.\n\n* Clean hem\n* No holes",
    )

    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES, "774920", notes=None)

    assert cleaned.title == "Vintage Grey Tee"
    assert "*" not in cleaned.title
    assert "#" not in cleaned.description
    assert "Soft cotton, grey colour." in cleaned.description
    assert "- Clean hem" in cleaned.description
    assert "- No holes" in cleaned.description
    assert cleaned.description.endswith("\n\n774920")


# --------------------------------------------------------------------------- #
# Prompt v3 guardrails (still carried forward by v4)
# --------------------------------------------------------------------------- #
def test_prompt_v3_carries_ram_label_decoding_and_accessory_free_title_rule() -> None:
    rendered = render_prompt(None, context(category_hints=()))

    assert "-R / trailing R = ECC Registered RDIMM" in rendered.system_prompt
    assert "-L / trailing L = LRDIMM" in rendered.system_prompt
    assert "never SO-DIMM or consumer Desktop DIMM" in rendered.user_prompt
    assert "never append accessory clauses" in rendered.user_prompt
    assert "no accessory mentions" in rendered.response_schema["properties"]["title"]["description"]
    assert "- Accessory-free title:" in rendered.rule_instructions
    assert "- Server memory:" in rendered.rule_instructions


# --------------------------------------------------------------------------- #
# Prompt v4 guardrails — condition comes from the notes, default is plain Used
# --------------------------------------------------------------------------- #
def test_prompt_v4_sends_the_condition_policy_on_every_surface() -> None:
    rendered = render_prompt(None, context(category_hints=(), notes="Vintage band tee"))

    assert PROMPT_VERSION == "v6"
    assert rendered.prompt_version == "v6"
    assert 'USED_EXCELLENT (eBay\'s plain "Used")' in rendered.system_prompt
    assert "Never answer NEW, NEW_OTHER" in rendered.system_prompt
    assert "the photos alone never make an item new" in rendered.user_prompt
    assert "decide the condition code" in rendered.user_prompt
    assert "- Condition: answer suggested_condition_code" in rendered.rule_instructions
    description = rendered.response_schema["properties"]["suggested_condition_code"]["description"]
    assert "USED_EXCELLENT" in description
    assert "never make an item new" in description
    # The copy guardrails are untouched: the condition rule never asks for a condition claim.
    assert "Condition:" not in rendered.rule_instructions.replace(
        "- Condition: answer suggested_condition_code", ""
    )


# --------------------------------------------------------------------------- #
# Prompt v5 — verified facts from the grounded lookup, photos own what's included
# --------------------------------------------------------------------------- #
def verified_facts(**overrides: Any) -> ResolvedFacts:
    """The facts a grounded lookup returns for a Fire Stick 4K Max label."""
    payload: dict[str, Any] = {
        "matched": True,
        "matched_code": "LY73PR",
        "product_name": "Amazon Fire TV Stick 4K Max (1st generation)",
        "brand": "Amazon",
        "generation": "1st generation (2021)",
        "mpn": "LY73PR",
        "specs": [{"name": "Connectivity", "value": "Wi-Fi 6"}],
        "sources": ["https://www.amazon.co.uk/dp/B08MQZXN1X"],
        "confidence": 0.84,
    }
    payload.update(overrides)
    return ResolvedFacts.model_validate(payload)


def test_prompt_v5_injects_the_verified_facts_and_keeps_the_photos_authoritative() -> None:
    rendered = render_prompt(None, context(resolved_facts=verified_facts()))

    assert PROMPT_VERSION == "v6"
    assert "Verified product facts" in rendered.user_prompt
    assert "- Product: Amazon Fire TV Stick 4K Max (1st generation)" in rendered.user_prompt
    assert "- Generation: 1st generation (2021)" in rendered.user_prompt
    assert "- MPN: LY73PR" in rendered.user_prompt
    assert "- Connectivity: Wi-Fi 6" in rendered.user_prompt
    assert "- Sources: https://www.amazon.co.uk/dp/B08MQZXN1X" in rendered.user_prompt
    # Inclusion and the remote type stay a photo question, in the block and in the system prompt.
    assert "verified strictly from the photos" in rendered.user_prompt
    assert "a basic non-voice remote versus a voice remote" in rendered.system_prompt
    assert "never claim a remote, feature or accessory you cannot see" in rendered.system_prompt


def test_no_verified_facts_means_no_facts_block() -> None:
    matched = render_prompt(None, context(resolved_facts=verified_facts(matched=False)))

    assert "Verified product facts" not in matched.user_prompt
    assert "Verified product facts" not in render_prompt(None, context()).user_prompt


def test_a_template_without_the_facts_placeholder_still_receives_them() -> None:
    """A v4 row stays active until re-seeded, so the block is appended rather than dropped."""
    rendered = render_prompt(
        StoredTemplate(), context(resolved_facts=verified_facts())
    )

    assert rendered.user_prompt.startswith("SKU-0001 | 2 images |  | ")
    assert "Verified product facts" in rendered.user_prompt
    assert rendered.user_prompt.endswith("describe only what the photos show.")


def test_the_identify_and_lookup_prompt_contracts_render() -> None:
    from app.services.vision.prompts import (
        IDENTIFY_RESPONSE_SCHEMA,
        LOOKUP_RESPONSE_SCHEMA,
        render_identify_prompt,
        render_lookup_prompt,
    )

    identify = render_identify_prompt(sku_code="SKU-0001", photo_count=2, notes="label on back")
    lookup = render_lookup_prompt(brand="Amazon", codes=["LY73PR", "2AE6S-0948"])

    assert identify.response_schema == IDENTIFY_RESPONSE_SCHEMA
    assert "2 images" in identify.user_prompt
    assert "label on back" in identify.user_prompt
    assert "transcribe what is printed, character by character" in identify.system_prompt
    assert lookup.response_schema == LOOKUP_RESPONSE_SCHEMA
    assert "LY73PR, 2AE6S-0948" in lookup.user_prompt
    assert "FCC ID / IC ID" in lookup.system_prompt
    assert "at least one" in lookup.system_prompt


# --------------------------------------------------------------------------- #
# Prompt v6 — a multipack is counted, and a unit MPN never overrides the count
# --------------------------------------------------------------------------- #
def multipack_facts() -> ResolvedFacts:
    return ResolvedFacts.model_validate(
        {
            "matched": True,
            "matched_code": "PG-545XL",
            "product_name": "Canon PG-545XL / CL-546XL ink cartridge multipack",
            "brand": "Canon",
            "mpn": "8288B004",
            "is_multipack": True,
            "pack_quantity": 3,
            "items": [
                {"code": "PG-545XL", "quantity": 2, "colour": "black", "mpn": "8287B001"},
                {"code": "CL-546XL", "quantity": 1, "colour": "colour", "mpn": "8288B001"},
            ],
            "specs": [{"name": "Pack Size", "value": "3"}],
            "sources": ["https://www.canon.co.uk/ink/pg-545xl-cl-546xl/"],
            "confidence": 0.82,
        }
    )


def test_prompt_v6_counts_the_units_of_a_multipack() -> None:
    rendered = render_prompt(None, context(resolved_facts=multipack_facts()))

    assert "- Pack: 3 units in total (a multipack, not a single unit)" in rendered.user_prompt
    assert "- Contains 2 x PG-545XL (black) — 8287B001" in rendered.user_prompt
    assert "- Contains 1 x CL-546XL (colour) — 8288B001" in rendered.user_prompt
    # A verified MPN describes one unit and never shrinks the pack the photos show.
    assert "A verified MPN names one unit, never the pack" in rendered.user_prompt
    assert "A verified MPN names one unit, never the" in rendered.system_prompt
    assert "Count the physical units in the photos" in rendered.system_prompt
    # The listing rules from v1-v5 survive the bump untouched.
    assert 'USED_EXCELLENT (eBay\'s plain "Used")' in rendered.system_prompt
    assert "British English" in rendered.system_prompt
    assert "- Product code: never write a product code" in rendered.rule_instructions


def test_a_single_unit_facts_block_has_no_pack_lines() -> None:
    rendered = render_prompt(None, context(resolved_facts=verified_facts()))

    assert "- Pack:" not in rendered.user_prompt
    assert "- Contains" not in rendered.user_prompt


def test_the_lookup_prompt_spells_out_the_pack_the_photos_show() -> None:
    from app.services.vision import IdentifiedItem
    from app.services.vision.prompts import render_lookup_prompt

    items = [
        IdentifiedItem(code="PG-545XL", quantity=2, colour="black", variant="XL"),
        IdentifiedItem(code="CL-546XL", quantity=1, colour="colour", variant="XL"),
    ]
    packed = render_lookup_prompt(
        brand="Canon",
        codes=["PG-545XL", "CL-546XL", "PG-545"],
        product_type="ink cartridge multipack",
        items=items,
    )
    single = render_lookup_prompt(brand="Canon", codes=["PG-545XL"])

    assert "Units counted in the photos: 3 (a multipack, not a single unit)" in packed.user_prompt
    assert "- 2 x PG-545XL (XL, black)" in packed.user_prompt
    assert "- 1 x CL-546XL (XL, colour)" in packed.user_prompt
    assert "Units counted" not in single.user_prompt
    assert "items" in packed.response_schema["properties"]
    assert "is_multipack" in packed.response_schema["properties"]


def test_accessory_title_clauses_drop_trailing_descriptors_and_keep_remotes() -> None:
    assert strip_accessory_title_mentions(
        "TomTom Via 52 sat nav GPS device with mount and in-car charger black screen"
    ) == "TomTom Via 52 sat nav GPS device"
    assert strip_accessory_title_mentions(
        "Amazon Fire TV Stick streaming media player with remote control and cable black"
    ) == "Amazon Fire TV Stick streaming media player with remote control"
    assert strip_accessory_title_mentions("Fire TV with Alexa Voice Remote") == (
        "Fire TV with Alexa Voice Remote"
    )
    # Garment sleeve lengths are not accessory nouns.
    assert strip_accessory_title_mentions(
        "Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee"
    ) == "Vintage Band Graphic T-Shirt Black Cotton Short Sleeve Tee"

    draft = result(
        title="TomTom Via 52 sat nav GPS device with mount and in-car charger black screen"
    )
    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES)
    assert cleaned.title == "TomTom Via 52 sat nav GPS device"


def test_accessory_title_rule_exempts_genuine_accessory_leaf_categories() -> None:
    title = "TomTom Via 52 sat nav GPS device with mount and in-car charger black screen"
    assert strip_accessory_title_mentions(title, category_name="Chargers & Cradles") == title
    errors = listing_copy_errors(
        title=title,
        description="Black sat nav with a clear screen.",
        brand=None,
        item_specifics={},
        seo_rules=DEFAULT_SEO_RULES,
        notes=None,
        category_name="Chargers & Cradles",
    )
    assert "title" not in errors


def test_accessory_and_server_ram_guardrails_honour_their_toggles() -> None:
    rules = {
        **DEFAULT_SEO_RULES,
        "forbid_accessory_title_mentions": False,
        "forbid_server_ram_contradictions": False,
    }
    title = "TomTom Via 52 sat nav GPS device with mount and in-car charger black screen"
    errors = listing_copy_errors(
        title=title,
        description="Hynix PC4-3200AA-R ECC Registered RDIMM server memory.",
        brand=None,
        item_specifics={"Form Factor": "SO-DIMM"},
        seo_rules=rules,
        notes=None,
    )
    assert errors == {}

    cleaned = sanitize_listing_copy(
        title="Hynix 16GB DDR4 Laptop Memory SO-DIMM with mount",
        description="Hynix PC4-3200AA-R ECC Registered RDIMM server memory.",
        brand=None,
        item_specifics={"Form Factor": "SO-DIMM"},
        seo_rules=rules,
        notes=None,
        product_code=None,
    )
    assert cleaned.title == "Hynix 16GB DDR4 Laptop Memory SO-DIMM with mount"
    assert cleaned.item_specifics["Form Factor"] == "SO-DIMM"


def test_accessory_title_rule_returns_a_field_mapped_error() -> None:
    errors = listing_copy_errors(
        title="Amazon Fire TV Stick streaming media player with remote control and cable black",
        description="Streaming media player with voice remote.",
        brand=None,
        item_specifics={},
        seo_rules=DEFAULT_SEO_RULES,
        notes=None,
    )
    assert MSG_ACCESSORY_TITLE.format(term="cable") in errors["title"]


def test_server_ram_requires_a_trailing_jedec_r_or_l_suffix() -> None:
    laptop_errors = listing_copy_errors(
        title="Hynix 16GB DDR4 Laptop Memory SO-DIMM",
        description="Hynix PC3L-12800S 1600MHz laptop memory module.",
        brand="Hynix",
        item_specifics={"Form Factor": "SO-DIMM"},
        seo_rules=DEFAULT_SEO_RULES,
        notes=None,
    )
    assert laptop_errors == {}

    server_errors = listing_copy_errors(
        title="Hynix 16GB DDR4 Laptop Memory SO-DIMM",
        description="Hynix PC4-3200AA-R ECC Registered RDIMM server memory.",
        brand="Hynix",
        item_specifics={"Form Factor": "SO-DIMM"},
        seo_rules=DEFAULT_SEO_RULES,
        notes=None,
    )
    assert server_errors["title"] == MSG_SERVER_RAM_CONTRADICTION
    assert server_errors["item_specifics"] == MSG_SERVER_RAM_CONTRADICTION


def test_server_ram_contradictions_are_corrected_from_a_known_label() -> None:
    draft = result(
        title="Hynix 16GB DDR4 Laptop Memory SO-DIMM",
        description="Hynix PC4-3200AA-R ECC Registered RDIMM server memory.",
        item_specifics=[
            {"name": "Form Factor", "value": "SO-DIMM"},
            {"name": "Type", "value": "DDR4 SDRAM"},
        ],
    )

    cleaned = enforce_listing_rules(draft, DEFAULT_SEO_RULES)

    assert "Laptop" not in cleaned.title
    assert "SO-DIMM" not in cleaned.title
    assert "Server Memory" in cleaned.title
    assert "RDIMM" in cleaned.title
    assert cleaned.item_specifics["Form Factor"] == "RDIMM"


def test_ambiguous_server_ram_label_is_left_for_validation() -> None:
    rules = DEFAULT_SEO_RULES
    errors = listing_copy_errors(
        title="Hynix 16GB DDR4 Laptop Memory SO-DIMM",
        description="Hynix 1Rx4 DDR4 memory module.",
        brand="Hynix",
        item_specifics={"Form Factor": "SO-DIMM"},
        seo_rules=rules,
        notes=None,
    )
    assert errors["title"] == MSG_SERVER_RAM_CONTRADICTION
    assert errors["item_specifics"] == MSG_SERVER_RAM_CONTRADICTION

    cleaned = sanitize_listing_copy(
        title="Hynix 16GB DDR4 Laptop Memory SO-DIMM",
        description="Hynix 1Rx4 DDR4 memory module.",
        brand="Hynix",
        item_specifics={"Form Factor": "SO-DIMM"},
        seo_rules=rules,
        notes=None,
        product_code=None,
    )
    # 1Rx4 is server-only but does not identify RDIMM vs LRDIMM, so sanitising does not guess.
    assert cleaned.title == "Hynix 16GB DDR4 Laptop Memory SO-DIMM"
    assert cleaned.item_specifics["Form Factor"] == "SO-DIMM"
