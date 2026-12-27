"""API contract for the Step 1 system endpoints."""

from __future__ import annotations

from app.db.enums import ProductStatus


def test_health_returns_200_and_ok(client) -> None:
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "ebay-lister-backend"
    assert body["version"] == "0.1.0"
    assert body["database"]["ok"] is True
    assert body["database"]["dialect"] == "sqlite"
    assert body["database"]["error"] is None
    assert body["data_dirs"]["ok"] is True
    assert body["data_dirs"]["missing"] == []


def test_config_exposes_non_secret_defaults(client) -> None:
    response = client.get("/api/v1/config")

    assert response.status_code == 200
    body = response.json()
    assert body["marketplace_id"] == "EBAY_US"
    assert body["currency"] == "USD"
    assert body["listing_format"] == "fixed_price"
    assert body["default_condition"] == "USED_EXCELLENT"
    assert body["bulk_chunk_size"] == 25
    assert body["vision_model"] == "gemini-3.5-flash-lite"
    assert body["label_layout"] == "avery_5160"
    assert body["sku_defaults"] == {"prefix": "SKU", "padding": 4, "separator": "-"}
    assert body["features"] == {
        "gemini_configured": False,
        "ebay_configured": False,
        "r2_configured": False,
        "watcher_enabled": False,
        "xero_configured": False,
    }
    # No credential material may ever leak through /config.
    serialised = response.text
    for secret_key in ("api_key", "secret", "refresh_token", "access_key"):
        assert secret_key not in serialised


def test_config_reports_data_directories(client) -> None:
    body = client.get("/api/v1/config").json()
    assert body["paths"]["inbox"].endswith("/data/inbox")
    assert body["paths"]["labels"].endswith("/data/labels")
    assert body["paths"]["derived_ai"].endswith("/data/derived/ai")


def test_stats_is_zeroed_on_a_fresh_database(client) -> None:
    response = client.get("/api/v1/stats")

    assert response.status_code == 200
    body = response.json()
    assert body["total_products"] == 0
    assert body["total_skus"] == 0
    assert body["total_photos"] == 0
    assert body["pending_review"] == 0
    assert body["approved_not_published"] == 0
    assert body["orphan_photos"] == 0
    assert set(body["products_by_status"]) == {status.value for status in ProductStatus}
    assert all(count == 0 for count in body["products_by_status"].values())


def test_phase2_notification_stub_returns_501(client) -> None:
    response = client.post("/api/v1/ebay/notifications", json={"notificationId": "abc"})

    assert response.status_code == 501
    error = response.json()["error"]
    assert error["code"] == "NOT_IMPLEMENTED"
    assert "Phase 2" in error["message"]


def test_phase2_listings_stub_returns_501(client) -> None:
    response = client.get("/api/v1/listings")

    assert response.status_code == 501
    assert response.json()["error"]["code"] == "NOT_IMPLEMENTED"


def test_unknown_route_uses_uniform_error_envelope(client) -> None:
    response = client.get("/api/v1/does-not-exist")

    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "NOT_FOUND", "message": "Not Found", "details": {}}
    }


def test_method_not_allowed_uses_uniform_error_envelope(client) -> None:
    response = client.delete("/api/v1/health")

    assert response.status_code == 405
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_cors_allows_the_vite_dev_origin(client) -> None:
    response = client.get("/api/v1/health", headers={"Origin": "http://localhost:5173"})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_docs_are_available(client) -> None:
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert "/api/v1/health" in schema["paths"]
    assert "/api/v1/config" in schema["paths"]
    assert "/api/v1/stats" in schema["paths"]
