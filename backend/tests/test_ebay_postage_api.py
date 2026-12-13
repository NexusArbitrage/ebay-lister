"""``GET /api/v1/ebay/postage-presets`` — the pickers' list, served from ``app_settings`` (P3).

Both editors (review form, inventory drawer) render their Postage dropdown from this one
route, so neither has to know the document's shape: they get the four built-ins, the account
default and the "this preset inherits" flag. It reads a local row, so it answers with no eBay
credentials configured at all — which is also what makes it safe for the UI to call on mount.
"""

from __future__ import annotations

from typing import Any

from app.services import settings_service
from app.services.ebay import postage
from sqlalchemy.orm import Session

PRESETS = "/api/v1/ebay/postage-presets"


def _store_document(db: Session, document: Any) -> None:
    """Point ``ebay.postage_presets`` at ``document`` for this test.

    The migrated database is shared by the whole session, so each test states the document it
    asserts on instead of inheriting whatever the previous module left behind; conftest's
    autouse ``restore_ai_settings`` puts the seeded row back afterwards.
    """
    settings_service.set_value(
        db, postage.POSTAGE_PRESETS_KEY, document, description=postage.POSTAGE_PRESETS_DESCRIPTION
    )
    db.commit()


def test_the_default_document_is_served_without_touching_ebay(client, db_session) -> None:
    _store_document(db_session, postage.default_postage_presets())

    response = client.get(PRESETS)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["default"] == postage.DEFAULT_PRESET_NAME == "small_parcel"
    assert [item["name"] for item in body["items"]] == [
        "large_letter",
        "small_parcel",
        "medium_parcel",
        "tracked",
    ]
    assert body["items"][1]["label"] == "Small Parcel"
    # A fresh install ships under the account default, so every preset says it inherits.
    assert all(item["inherits_default"] for item in body["items"])
    assert all(item["fulfillment_policy_id"] == "" for item in body["items"])


def test_a_configured_policy_id_and_an_owner_added_preset_are_reported(
    client, db_session
) -> None:
    _store_document(
        db_session,
        {
            "default": "next_day_courier",
            "presets": {
                "medium_parcel": {
                    "label": "Medium (RM 48)",
                    "fulfillment_policy_id": " 6000000002 ",
                },
                "next_day_courier": {
                    "label": "Next Day",
                    "fulfillment_policy_id": "6000000009",
                },
            },
        },
    )

    body = client.get(PRESETS).json()

    assert body["default"] == "next_day_courier"
    names = [item["name"] for item in body["items"]]
    # Built-ins keep their order, the owner's own class comes after them.
    assert names[:4] == ["large_letter", "small_parcel", "medium_parcel", "tracked"]
    assert names[-1] == "next_day_courier"
    medium = next(item for item in body["items"] if item["name"] == "medium_parcel")
    assert medium["label"] == "Medium (RM 48)"
    # Trimmed when the document is read, so the picker never shows a padded id.
    assert medium["fulfillment_policy_id"] == "6000000002"
    assert medium["inherits_default"] is False
    tracked = next(item for item in body["items"] if item["name"] == "tracked")
    assert tracked["inherits_default"] is True


def test_a_half_written_document_still_serves_the_four_built_ins(client, db_session) -> None:
    # Settings is hand-edited JSON: a default naming a preset that is not there, a preset that
    # is not an object and an unknown class must not leave the dropdowns with nothing to show.
    _store_document(
        db_session,
        {
            "default": "carrier_pigeon",
            "presets": {"large_letter": "Royal Mail 24", "pigeon_post": {}},
        },
    )

    body = client.get(PRESETS).json()

    assert body["default"] == "small_parcel"
    assert [item["name"] for item in body["items"]] == [
        "large_letter",
        "small_parcel",
        "medium_parcel",
        "tracked",
        "pigeon_post",
    ]
    # A bare string is not a preset entry: the built-in label survives.
    assert body["items"][0]["label"] == "Large Letter"
    # An empty entry keeps its name, title-cased, and inherits the account default.
    assert body["items"][-1]["label"] == "Pigeon Post"
    assert body["items"][-1]["inherits_default"] is True


