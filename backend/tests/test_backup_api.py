"""``/api/v1/backups`` contract tests.

The fake bucket is injected through ``backup_store_dependency`` (the same way storage tests
inject the fake image host), so a manual backup runs the real snapshot → gzip → upload code
against the test SQLite database without a single network call.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import backup_store_dependency, settings_dependency
from app.core.exceptions import ExternalServiceError
from app.services import backup_service

from backup_factory import DEFAULT_BACKUP_BUCKET, FakeBackupStore
from ebay_factory import make_settings


def _backup_settings(**overrides: object):
    values: dict[str, object] = {
        "r2_account_id": "test-account",
        "r2_backup_bucket": DEFAULT_BACKUP_BUCKET,
        "r2_access_key_id": "test-key-id",
        "r2_secret_access_key": "test-secret",
        "r2_backup_enabled": True,
    }
    values.update(overrides)
    return make_settings(**values)


@pytest.fixture
def backup_api(client) -> Iterator[tuple[object, FakeBackupStore]]:
    """Configure R2 backups and inject an in-memory bucket for the duration of one test."""
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)
    overrides = client.app.dependency_overrides
    previous_settings = overrides.get(settings_dependency)
    previous_store = overrides.get(backup_store_dependency)
    overrides[settings_dependency] = lambda: settings
    overrides[backup_store_dependency] = lambda: store
    try:
        yield settings, store
    finally:
        if previous_settings is None:
            overrides.pop(settings_dependency, None)
        else:
            overrides[settings_dependency] = previous_settings
        if previous_store is None:
            overrides.pop(backup_store_dependency, None)
        else:
            overrides[backup_store_dependency] = previous_store


def test_status_reports_an_unconfigured_install(client) -> None:
    response = client.get("/api/v1/backups/status")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is False
    assert body["enabled"] is False
    assert body["bucket"] == ""
    assert body["prefix"] == "db/"
    assert body["due_now"] is False
    assert body["running"] is False
    assert body["latest"] is None
    assert body["last_success"] is None
    assert body["recent"] == []


def test_run_without_configuration_is_422(client) -> None:
    response = client.post("/api/v1/backups/run")

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "BACKUP_NOT_CONFIGURED"


def test_status_reports_the_configured_schedule(client, backup_api) -> None:
    response = client.get("/api/v1/backups/status")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["enabled"] is True
    assert body["bucket"] == DEFAULT_BACKUP_BUCKET
    assert body["prefix"] == "db/"
    assert body["interval_hours"] == 24
    assert body["retention_days"] == 30
    assert body["due_now"] is True
    assert body["next_due_at"] is None
    assert body["recent"] == []


def test_run_backs_up_and_the_status_card_shows_it(client, backup_api) -> None:
    _, store = backup_api

    response = client.post("/api/v1/backups/run")

    assert response.status_code == 200, response.text
    body = response.json()
    run = body["run"]
    assert run["status"] == "SUCCEEDED"
    assert run["trigger"] == "MANUAL"
    assert run["bucket"] == DEFAULT_BACKUP_BUCKET
    assert run["error"] is None
    # 39 tables before 0026 added ``vinted_listings``.
    assert run["table_count"] == 40
    assert len(run["sha256"]) == 64
    assert run["object_key"].startswith("db/ebay-lister-")
    assert run["object_key"].endswith(".sqlite3.gz")
    assert run["compressed_bytes"] == len(store.read_bytes(run["object_key"]))
    assert body["pruned"] == []
    assert store.uploaded == [run["object_key"]]

    status = client.get("/api/v1/backups/status")
    assert status.status_code == 200, status.text
    card = status.json()
    assert card["latest"]["id"] == run["id"]
    assert card["last_success"]["id"] == run["id"]
    assert [entry["id"] for entry in card["recent"]] == [run["id"]]
    # A fresh success means the schedule is no longer due and has a next-run timestamp.
    assert card["due_now"] is False
    assert card["next_due_at"] is not None
    assert card["running"] is False


def test_run_is_allowed_while_the_automatic_schedule_is_paused(client, backup_api) -> None:
    """``R2_BACKUP_ENABLED=false`` pauses the timer only — the button still backs up."""
    _, store = backup_api
    paused = _backup_settings(r2_backup_enabled=False)
    client.app.dependency_overrides[settings_dependency] = lambda: paused

    status = client.get("/api/v1/backups/status").json()
    assert status["enabled"] is False
    assert status["configured"] is True

    response = client.post("/api/v1/backups/run")

    assert response.status_code == 200, response.text
    assert response.json()["run"]["status"] == "SUCCEEDED"
    assert len(store.uploaded) == 1


def test_run_while_another_backup_is_running_is_409(client, backup_api) -> None:
    _, store = backup_api

    assert backup_service._RUN_LOCK.acquire(blocking=False)
    try:
        response = client.post("/api/v1/backups/run")
    finally:
        backup_service._RUN_LOCK.release()

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "BACKUP_IN_PROGRESS"
    assert store.uploaded == []


def test_an_upload_failure_is_502_and_the_card_shows_the_failed_attempt(client, backup_api) -> None:
    _, store = backup_api
    store.fail_upload = ExternalServiceError("R2 said no", code="BACKUP_UPLOAD_FAILED")

    response = client.post("/api/v1/backups/run")

    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "BACKUP_UPLOAD_FAILED"

    card = client.get("/api/v1/backups/status").json()
    assert card["latest"]["status"] == "FAILED"
    assert "R2 said no" in card["latest"]["error"]
    assert card["last_success"] is None
    assert card["due_now"] is True
