"""``/api/v1/settings`` and the Phase 2 stubs that must stay stubs."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import object_storage_dependency
from app.services.storage.base import StorageError
from app.services.storage.healthcheck import HEALTHCHECK_KEY

from ebay_factory import make_storage


@pytest.fixture
def storage(client) -> Iterator[object]:
    """Inject a fake image host; the storage test endpoint then runs the real round-trip."""
    backend = make_storage()
    overrides = client.app.dependency_overrides
    overrides[object_storage_dependency] = lambda: backend
    try:
        yield backend
    finally:
        overrides.pop(object_storage_dependency, None)


def test_settings_are_listed_by_key(client) -> None:
    response = client.get("/api/v1/settings")

    assert response.status_code == 200, response.text
    keys = [item["key"] for item in response.json()["items"]]
    assert keys == sorted(keys)
    assert "listing.defaults" in keys
    assert "listing.seo_rules" in keys
    assert "ebay.default_policies" in keys
    assert "ebay.postage_presets" in keys


def test_the_postage_presets_are_editable_from_the_settings_page(client) -> None:
    """Re-pointing a parcel class at a re-created eBay policy must not need a deployment."""
    document = {
        "default": "large_letter",
        "presets": {
            "large_letter": {"label": "Large Letter", "fulfillment_policy_id": "6000000000"},
            "small_parcel": {"label": "Small Parcel", "fulfillment_policy_id": "6000000001"},
        },
    }

    response = client.put("/api/v1/settings/ebay.postage_presets", json={"value": document})

    assert response.status_code == 200, response.text
    assert response.json()["value"] == document

    after = client.get("/api/v1/settings").json()["items"]
    stored = next(item for item in after if item["key"] == "ebay.postage_presets")
    assert stored["value"]["default"] == "large_letter"
    assert stored["value"]["presets"]["small_parcel"]["fulfillment_policy_id"] == "6000000001"


def test_an_editable_setting_can_be_updated(client) -> None:
    before = client.get("/api/v1/settings").json()["items"]
    defaults = next(item for item in before if item["key"] == "listing.defaults")
    assert defaults["value"]["currency"] == "USD"

    updated = client.put(
        "/api/v1/settings/listing.defaults",
        json={"value": {"currency": "GBP", "quantity": 1, "condition_code": "USED_GOOD"}},
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["value"]["currency"] == "GBP"
    after = client.get("/api/v1/settings").json()["items"]
    assert (
        next(item for item in after if item["key"] == "listing.defaults")["value"]["currency"]
        == "GBP"
    )


def test_non_editable_settings_are_rejected(client) -> None:
    for key in ("vision.defaults", "sku.defaults", "does.not.exist"):
        response = client.put(f"/api/v1/settings/{key}", json={"value": {"x": 1}})
        assert response.status_code == 422, key
        assert response.json()["error"]["code"] == "SETTING_NOT_EDITABLE"


def test_storage_test_round_trips_and_cleans_up(client, storage) -> None:
    response = client.post("/api/v1/settings/storage/test")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["backend"] == "local_fake"
    assert body["key"] == HEALTHCHECK_KEY
    assert body["url"].endswith(HEALTHCHECK_KEY)
    # Uploaded, verified, then removed — the bucket stays clean.
    assert storage.uploaded == [HEALTHCHECK_KEY]
    assert storage.deleted == [HEALTHCHECK_KEY]
    assert storage.exists(HEALTHCHECK_KEY) is False


def test_storage_test_reports_a_broken_backend(client) -> None:
    class Broken:
        name = "broken"

        def upload(self, local_path, key, content_type):
            raise StorageError("no such bucket", code="R2_BUCKET_MISSING")

        def exists(self, key):  # pragma: no cover - never reached
            return False

        def delete(self, key):  # pragma: no cover - never reached
            return None

        def public_url(self, key):  # pragma: no cover - never reached
            return key

    overrides = client.app.dependency_overrides
    overrides[object_storage_dependency] = lambda: Broken()
    try:
        response = client.post("/api/v1/settings/storage/test")
    finally:
        overrides.pop(object_storage_dependency, None)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["error_code"] == "R2_BUCKET_MISSING"
    assert "no such bucket" in body["error"]


def test_phase_two_endpoints_are_still_501(client) -> None:
    notification = client.post("/api/v1/ebay/notifications", json={})
    assert notification.status_code == 501
    assert notification.json()["error"]["code"] == "NOT_IMPLEMENTED"

    listings = client.get("/api/v1/listings")
    assert listings.status_code == 501
    assert listings.json()["error"]["code"] == "NOT_IMPLEMENTED"
