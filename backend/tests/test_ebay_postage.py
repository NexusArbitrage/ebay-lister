"""Postage presets — the pure document logic behind ``ebay.postage_presets`` (P3).

Nothing here touches a session or eBay: :mod:`app.services.ebay.postage` is a plain
document-in/preset-out module, so the rules that matter (a blank id inherits, an unknown name is
``None`` rather than a silent default) are pinned without a database.
"""

from __future__ import annotations

from app.services.ebay import postage

FULL_DOCUMENT = {
    "default": "medium_parcel",
    "presets": {
        "large_letter": {"label": "Large Letter", "fulfillment_policy_id": "6000000000"},
        "small_parcel": {"label": "Small Parcel", "fulfillment_policy_id": "6000000001"},
        "medium_parcel": {"label": "Medium Parcel", "fulfillment_policy_id": "6000000002"},
        "tracked": {"label": "Tracked", "fulfillment_policy_id": ""},
    },
}


def test_the_seeded_document_defines_the_four_parcel_classes() -> None:
    document = postage.default_postage_presets()

    assert document["default"] == postage.DEFAULT_PRESET_NAME == "small_parcel"
    assert postage.preset_names(document) == [
        "large_letter",
        "small_parcel",
        "medium_parcel",
        "tracked",
    ]
    # Every id starts blank: a fresh install ships under whatever the account default resolves
    # to, which is the same behaviour every pre-P3 listing had.
    assert all(preset.inherits_default for preset in postage.presets(document))


def test_normalise_merges_a_partial_document_over_the_defaults() -> None:
    document = postage.normalise_postage_presets(
        {"presets": {"small_parcel": {"fulfillment_policy_id": " 6000000001 "}}}
    )

    # The other three built-ins survive even though the stored row omitted them.
    assert postage.preset_names(document) == [
        "large_letter",
        "small_parcel",
        "medium_parcel",
        "tracked",
    ]
    # A label the owner never set falls back to the seeded one, not to the raw key.
    assert document["presets"]["small_parcel"] == {
        "label": "Small Parcel",
        "fulfillment_policy_id": "6000000001",
    }
    assert document["presets"]["large_letter"]["label"] == "Large Letter"


def test_normalise_keeps_extra_presets_and_honours_a_known_default() -> None:
    document = postage.normalise_postage_presets(
        {
            "default": "next_day_courier",
            "presets": {
                "next_day_courier": {"label": "Next Day", "fulfillment_policy_id": "6000000009"},
            },
        }
    )

    assert "next_day_courier" in document["presets"]
    assert document["presets"]["next_day_courier"]["fulfillment_policy_id"] == "6000000009"
    # An owner-added class may be the default: the Settings radio offers every row, and a
    # default that is present is never second-guessed.
    assert document["default"] == "next_day_courier"


def test_normalise_repairs_a_default_whose_class_is_gone() -> None:
    document = postage.normalise_postage_presets(
        {"default": "carrier_pigeon", "presets": {"next_day_courier": {"label": "Next Day"}}}
    )

    # The picker must never pre-select a class the owner deleted, so a dangling default falls
    # back to the seeded one rather than leaving the queue with no choice at all.
    assert document["default"] == "small_parcel"
    assert "next_day_courier" in document["presets"]


def test_normalise_lower_cases_names_and_survives_junk() -> None:
    document = postage.normalise_postage_presets(
        {
            "default": "  SMALL_PARCEL  ",
            "presets": {"  MEDIUM_PARCEL ": {"label": "  Bigger  ", "fulfillment_policy_id": 42}},
        }
    )

    assert document["default"] == "small_parcel"
    assert "medium_parcel" in document["presets"]
    assert document["presets"]["medium_parcel"] == {
        "label": "Bigger",
        "fulfillment_policy_id": "42",
    }
    assert postage.normalise_postage_presets(None)["default"] == "small_parcel"
    assert postage.normalise_postage_presets(["not", "a", "dict"])["default"] == "small_parcel"


def test_find_preset_is_case_insensitive_and_never_guesses() -> None:
    assert postage.find_preset(FULL_DOCUMENT, "SMALL_PARCEL").fulfillment_policy_id == "6000000001"
    assert postage.find_preset(FULL_DOCUMENT, " small_parcel ") is not None
    # ``None`` — not the default preset — is what the mapper turns into a 422.
    assert postage.find_preset(FULL_DOCUMENT, "pigeon_post") is None
    assert postage.find_preset(FULL_DOCUMENT, "") is None
    # An unconfigured key still resolves, because the built-ins always exist.
    assert postage.find_preset(None, "tracked").fulfillment_policy_id == ""


def test_default_preset_follows_the_document_and_falls_back() -> None:
    assert postage.default_preset(FULL_DOCUMENT).name == "medium_parcel"
    assert postage.default_preset({}).name == postage.DEFAULT_PRESET_NAME
    assert postage.default_preset({"default": "gone"}).name == postage.DEFAULT_PRESET_NAME


def test_inherits_default_means_a_blank_policy_id() -> None:
    assert postage.PostagePreset(name="tracked", label="Tracked").inherits_default is True
    pinned = postage.PostagePreset(
        name="small_parcel", label="Small Parcel", fulfillment_policy_id="6000000001"
    )
    assert pinned.inherits_default is False
