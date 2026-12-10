"""The response schema must be expressible by the Gemini **Developer** API.

A free-form property map (``additionalProperties``) exists only in Vertex / Enterprise mode, so a
request that carries one dies before a token is spent::

    additionalProperties is only supported in Gemini Enterprise Agent Platform mode,
    not in Gemini Developer API mode.

Two layers keep that from happening: the built-in schema describes ``item_specifics`` as a list of
name/value objects, and anything a stored ``prompt_templates.response_schema`` row still says is
prepared on its way out — the aspect node is upgraded to that list, then the Vertex-only keywords
are stripped. The last test runs the installed SDK's own validation over both.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

import pytest
from app.services.vision.base import (
    DEVELOPER_API_UNSUPPORTED_SCHEMA_KEYWORDS,
    ItemSpecific,
    ListingContext,
    VisionRequest,
    VisionResult,
    prepare_response_schema,
    sanitise_response_schema,
)
from app.services.vision.prompts import build_response_schema, render_prompt

#: Exactly what a v1 install has in ``prompt_templates.response_schema`` — and the reason the
#: Developer API refused the request.
LEGACY_ITEM_SPECIFICS: dict[str, Any] = {
    "type": "object",
    "description": "Flat eBay aspect names mapped to string values.",
    "additionalProperties": {"type": "string"},
}


def schema_keywords(node: Any) -> set[str]:
    """Every JSON Schema keyword used anywhere inside ``node``."""
    if isinstance(node, dict):
        keywords = set(node)
        for value in node.values():
            keywords |= schema_keywords(value)
        return keywords
    if isinstance(node, list):
        found: set[str] = set()
        for item in node:
            found |= schema_keywords(item)
        return found
    return set()


def legacy_schema() -> dict[str, Any]:
    """The built-in schema with ``item_specifics`` as a stored v1 row has it."""
    schema = build_response_schema()
    schema["properties"]["item_specifics"] = copy.deepcopy(LEGACY_ITEM_SPECIFICS)
    return schema


def assert_developer_api_safe(schema: dict[str, Any]) -> None:
    """Assert the Gemini Developer API would accept ``schema``."""
    offending = schema_keywords(schema) & DEVELOPER_API_UNSUPPORTED_SCHEMA_KEYWORDS
    assert offending == set()


def draft(**overrides: Any) -> dict[str, Any]:
    """A complete model answer, so each test can vary one field."""
    payload: dict[str, Any] = {
        "title": "Screen Stars Vintage Band Tee Black Cotton Large",
        "description": "Black cotton t-shirt with a printed band graphic.",
        "brand": "Screen Stars",
        "item_specifics": [{"name": "Type", "value": "T-Shirt"}, {"name": "Size", "value": "L"}],
        "confidence": 0.8,
    }
    payload.update(overrides)
    return payload


@dataclass
class StoredTemplate:
    """Stand-in for a ``prompt_templates`` row (only the columns rendering reads)."""

    response_schema: dict[str, Any] = field(default_factory=legacy_schema)
    system_prompt: str = "Custom system prompt."
    user_prompt_template: str = "SKU {sku_code}"
    version: str = "v1"
    name: str = "ebay_listing"
    provider: str = "gemini"
    model: str | None = None
    id: int = 7


# --------------------------------------------------------------------------- #
# The built-in schema
# --------------------------------------------------------------------------- #
def test_builtin_schema_never_uses_a_developer_api_only_keyword() -> None:
    assert_developer_api_safe(build_response_schema())


def test_item_specifics_is_a_list_of_name_value_objects() -> None:
    schema = build_response_schema()

    node = schema["properties"]["item_specifics"]
    assert node["type"] == "array"
    assert node["items"]["type"] == "object"
    assert set(node["items"]["properties"]) == {"name", "value"}
    assert node["items"]["required"] == ["name", "value"]
    # Still mandatory: a listing without aspects cannot be published.
    assert "item_specifics" in schema["required"]


def test_the_legacy_map_shape_is_what_the_developer_api_rejects() -> None:
    # Guards the premise of this module: if the stored row were harmless, sanitising would be
    # dead code rather than the thing that unblocks every generation.
    node = legacy_schema()["properties"]["item_specifics"]

    assert node["additionalProperties"] == {"type": "string"}
    assert "additionalProperties" in schema_keywords(legacy_schema())


def test_build_response_schema_hands_out_deep_copies() -> None:
    schema = build_response_schema()
    schema["properties"]["item_specifics"]["items"]["properties"]["name"]["type"] = "integer"

    fresh = build_response_schema()["properties"]["item_specifics"]["items"]["properties"]["name"]
    assert fresh["type"] == "string"


# --------------------------------------------------------------------------- #
# Sanitising a schema that predates the contract
# --------------------------------------------------------------------------- #
def test_sanitise_drops_the_key_at_any_depth_without_mutating_the_input() -> None:
    nested: dict[str, Any] = {
        "type": "object",
        "properties": {
            "item_specifics": {
                "type": "array",
                "items": {"type": "object", "additionalProperties": {"type": "string"}},
            }
        },
        "patternProperties": {"^x": {"type": "string"}},
    }
    original = copy.deepcopy(nested)

    cleaned = sanitise_response_schema(nested)

    assert_developer_api_safe(cleaned)
    assert nested == original  # the caller's dict (a DB row) is never rewritten in place
    assert cleaned["properties"]["item_specifics"]["items"]["type"] == "object"


def test_sanitise_keeps_the_description_the_model_reads() -> None:
    node = sanitise_response_schema(legacy_schema())["properties"]["item_specifics"]

    # Only the unsupported keyword goes: the object stays a legal, described schema, and
    # ``VisionResult`` flattens whatever the model fills it with.
    assert node["type"] == "object"
    assert node["description"] == "Flat eBay aspect names mapped to string values."


def test_sanitise_is_idempotent_and_survives_junk() -> None:
    once = sanitise_response_schema(legacy_schema())

    assert sanitise_response_schema(once) == once
    assert sanitise_response_schema(None) == {}
    assert sanitise_response_schema({}) == {}


def test_a_rendered_prompt_is_always_safe_to_send() -> None:
    rendered = render_prompt(StoredTemplate(), ListingContext(sku_code="SKU-0001"))

    assert_developer_api_safe(rendered.response_schema)
    assert "item_specifics" in rendered.response_schema["properties"]


def test_a_stored_legacy_template_renders_with_the_list_contract() -> None:
    # Sanitising alone leaves a property-less object, which the model fills with ``{}`` (measured
    # live), so a stored v1 row is upgraded to the array shape rather than merely made legal.
    rendered = render_prompt(StoredTemplate(), ListingContext(sku_code="SKU-0001"))

    node = rendered.response_schema["properties"]["item_specifics"]
    assert node["type"] == "array"
    assert node["items"]["required"] == ["name", "value"]


def test_a_request_prepares_the_schema_it_is_handed() -> None:
    # Belt and braces: providers are also built by scripts that skip ``render_prompt``.
    request = VisionRequest(
        system_prompt="s", user_prompt="u", images=(), response_schema=legacy_schema()
    )

    assert_developer_api_safe(request.response_schema)
    assert request.response_schema["properties"]["item_specifics"]["type"] == "array"

    untouched = VisionRequest(
        system_prompt="s", user_prompt="u", images=(), response_schema=build_response_schema()
    )
    assert untouched.response_schema == build_response_schema()


def test_only_the_aspect_node_is_upgraded() -> None:
    # A hand-written schema that uses a property map somewhere else must be left alone (beyond
    # dropping the keyword), not silently rewritten into a list of aspects.
    schema = build_response_schema()
    schema["properties"]["notes_by_language"] = {
        "type": "object",
        "additionalProperties": {"type": "string"},
    }

    prepared = prepare_response_schema(schema)

    assert_developer_api_safe(prepared)
    assert prepared["properties"]["notes_by_language"] == {"type": "object"}
    assert prepared["properties"]["item_specifics"]["type"] == "array"


def test_preparing_a_schema_never_mutates_the_stored_row() -> None:
    stored = legacy_schema()
    original = copy.deepcopy(stored)

    prepare_response_schema(stored)

    assert stored == original


# --------------------------------------------------------------------------- #
# Parsing: the list on the wire becomes the dict the rest of the app wants
# --------------------------------------------------------------------------- #
def test_item_specifics_maps_the_wire_list_back_to_a_dict() -> None:
    result = VisionResult.model_validate(
        draft(
            item_specifics=[
                {"name": "  Size ", "value": " L "},
                {"name": "Colour", "value": ["Black", " Grey"]},
                {"name": "", "value": "dropped"},
                {"name": "Missing value"},
                "not a pair",
            ]
        )
    )

    assert result.item_specifics == {"Size": "L", "Colour": "Black, Grey"}


def test_item_specifics_still_accepts_the_legacy_object_shape() -> None:
    # A stored v1 template (sanitised to an unconstrained object) still parses.
    result = VisionResult.model_validate(draft(item_specifics={"Type": "T-Shirt", "Size": "L"}))

    assert result.item_specifics == {"Type": "T-Shirt", "Size": "L"}


def test_item_specifics_are_capped_and_clipped() -> None:
    result = VisionResult.model_validate(
        draft(
            item_specifics=[{"name": f"Aspect {index}", "value": "x" * 300} for index in range(40)]
        )
    )

    assert len(result.item_specifics) == 25
    assert all(len(value) <= 255 for value in result.item_specifics.values())


def test_unusable_specifics_degrade_to_an_empty_map() -> None:
    for junk in (None, "nonsense", 42, []):
        assert VisionResult.model_validate(draft(item_specifics=junk)).item_specifics == {}


def test_item_specific_is_the_documented_wire_shape() -> None:
    assert ItemSpecific.model_validate({"name": "Size", "value": "L"}).name == "Size"


# --------------------------------------------------------------------------- #
# The installed SDK's own Developer-API validation (offline)
# --------------------------------------------------------------------------- #
def test_the_sdk_accepts_the_schema_we_send_and_rejects_the_stored_one() -> None:
    """Run the exact check that failed in production, without a network call.

    ``process_schema`` is private API, so the test skips if a future ``google-genai`` release
    moves it — a silent skip beats a false failure.
    """
    transformers = pytest.importorskip("google.genai._transformers")

    class DeveloperApiClient:
        """The only thing ``process_schema`` reads from a real client: whether this is Vertex."""

        vertexai = False

    # What a stored v1 row sent: the SDK refuses it, which is the reported bug.
    with pytest.raises(ValueError, match="additionalProperties"):
        transformers.process_schema(copy.deepcopy(legacy_schema()), DeveloperApiClient())

    # What we send now, and what a legacy row is sanitised into: accepted.
    transformers.process_schema(copy.deepcopy(build_response_schema()), DeveloperApiClient())
    legacy_request = VisionRequest(
        system_prompt="s", user_prompt="u", images=(), response_schema=legacy_schema()
    )
    transformers.process_schema(copy.deepcopy(legacy_request.response_schema), DeveloperApiClient())
