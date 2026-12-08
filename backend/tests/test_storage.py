"""Storage backends: R2 wiring (no network), the local fake and the health check."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from app.services.storage import (
    LocalFakeStorage,
    R2Storage,
    StorageError,
    build_key,
    get_object_storage,
    guess_content_type,
    healthcheck,
    reset_object_storage,
)
from app.services.storage.healthcheck import HEALTHCHECK_KEY
from botocore.exceptions import ClientError

from ebay_factory import make_settings, make_storage


def _r2_settings():
    return make_settings(
        r2_account_id="abc123",
        r2_bucket="listing-photos",
        r2_access_key_id="key",
        r2_secret_access_key="secret",
        r2_public_base_url="https://cdn.example.com",
        r2_key_prefix="ebay/",
    )


class FakeS3:
    """The three ``S3Client`` methods ``R2Storage`` uses, in memory."""

    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []
        self.deletes: list[str] = []
        self.objects: dict[str, bytes] = {}
        self.head_error: Exception | None = None
        self.put_error: Exception | None = None

    def put_object(self, **kwargs: Any) -> None:
        if self.put_error is not None:
            raise self.put_error
        self.puts.append(kwargs)
        self.objects[kwargs["Key"]] = b"stored"

    def head_object(self, **kwargs: Any) -> None:
        if self.head_error is not None:
            raise self.head_error
        if kwargs["Key"] not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")

    def delete_object(self, **kwargs: Any) -> None:
        self.deletes.append(kwargs["Key"])
        self.objects.pop(kwargs["Key"], None)


def _r2_with(fake: FakeS3) -> R2Storage:
    storage = R2Storage(_r2_settings())
    storage._client = fake  # type: ignore[assignment]
    return storage


def _photo(tmp_path: Path) -> Path:
    path = tmp_path / "02.jpg"
    path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")
    return path


# --------------------------------------------------------------------------- #
# R2
# --------------------------------------------------------------------------- #
def test_r2_requires_credentials() -> None:
    with pytest.raises(StorageError) as excinfo:
        R2Storage(make_settings())

    assert excinfo.value.code == "R2_NOT_CONFIGURED"


def test_r2_upload_sets_content_type_and_cache_control(tmp_path: Path) -> None:
    fake = FakeS3()
    storage = _r2_with(fake)

    url = storage.upload(_photo(tmp_path), "ebay/SKU-0001/02.jpg", "image/jpeg")

    assert url == "https://cdn.example.com/ebay/SKU-0001/02.jpg"
    put = fake.puts[0]
    assert put["Bucket"] == "listing-photos"
    assert put["Key"] == "ebay/SKU-0001/02.jpg"
    assert put["ContentType"] == "image/jpeg"
    assert put["CacheControl"].startswith("public")


def test_r2_exists_maps_a_404_to_false_and_other_errors_to_storage_errors() -> None:
    fake = FakeS3()
    storage = _r2_with(fake)

    assert storage.exists("ebay/missing.jpg") is False

    fake.objects["ebay/present.jpg"] = b"x"
    assert storage.exists("ebay/present.jpg") is True

    fake.head_error = ClientError({"Error": {"Code": "403", "Message": "Denied"}}, "HeadObject")
    with pytest.raises(StorageError):
        storage.exists("ebay/present.jpg")


def test_r2_upload_failure_becomes_a_storage_error(tmp_path: Path) -> None:
    fake = FakeS3()
    fake.put_error = ClientError(
        {"Error": {"Code": "NoSuchBucket", "Message": "gone"}}, "PutObject"
    )
    storage = _r2_with(fake)

    with pytest.raises(StorageError) as excinfo:
        storage.upload(_photo(tmp_path), "ebay/SKU-0001/02.jpg", "image/jpeg")

    assert "NoSuchBucket" in str(excinfo.value)


def test_r2_delete_and_public_url(tmp_path: Path) -> None:
    fake = FakeS3()
    storage = _r2_with(fake)

    storage.delete("ebay/SKU-0001/02.jpg")

    assert fake.deletes == ["ebay/SKU-0001/02.jpg"]
    assert storage.public_url("/ebay/a.jpg") == "https://cdn.example.com/ebay/a.jpg"


# --------------------------------------------------------------------------- #
# Keys
# --------------------------------------------------------------------------- #
def test_build_key_prefixes_and_sanitises() -> None:
    assert build_key("SKU-0001", "02.jpg", prefix="ebay/") == "ebay/SKU-0001/02.jpg"
    assert build_key("sku 0001", "my photo.jpg") == "sku-0001/my-photo.jpg"


def test_guess_content_type_defaults_to_jpeg(tmp_path: Path) -> None:
    assert guess_content_type(tmp_path / "02.jpg") == "image/jpeg"
    assert guess_content_type(tmp_path / "02.png") == "image/png"
    assert guess_content_type(tmp_path / "photo.unknown") == "image/jpeg"


# --------------------------------------------------------------------------- #
# Local fake
# --------------------------------------------------------------------------- #
def test_local_fake_storage_round_trip(tmp_path: Path) -> None:
    storage = LocalFakeStorage()
    source = _photo(tmp_path)

    url = storage.upload(source, "ebay/SKU-0001/02.jpg", "image/jpeg")

    assert url == "https://fake-cdn.local/ebay/SKU-0001/02.jpg"
    assert storage.exists("ebay/SKU-0001/02.jpg") is True
    assert storage.upload_count == 1
    assert storage.read_bytes("ebay/SKU-0001/02.jpg") == source.read_bytes()

    storage.delete("ebay/SKU-0001/02.jpg")
    assert storage.exists("ebay/SKU-0001/02.jpg") is False
    assert storage.deleted == ["ebay/SKU-0001/02.jpg"]

    # Deleting twice is a no-op, like S3.
    storage.delete("ebay/SKU-0001/02.jpg")


def test_local_fake_storage_reports_a_missing_source(tmp_path: Path) -> None:
    storage = LocalFakeStorage()

    with pytest.raises(StorageError):
        storage.upload(tmp_path / "nope.jpg", "ebay/x.jpg", "image/jpeg")


# --------------------------------------------------------------------------- #
# Factory
# --------------------------------------------------------------------------- #
def test_factory_returns_the_fake_without_credentials() -> None:
    reset_object_storage()
    storage = get_object_storage(make_settings())

    assert storage.name == "local_fake"
    assert get_object_storage(make_settings()) is storage


def test_factory_returns_r2_when_configured() -> None:
    reset_object_storage()
    storage = get_object_storage(_r2_settings())

    assert isinstance(storage, R2Storage)
    reset_object_storage()


# --------------------------------------------------------------------------- #
# Health check
# --------------------------------------------------------------------------- #
def test_health_check_uploads_verifies_and_deletes() -> None:
    storage = make_storage()

    result = healthcheck.test_storage(storage)

    assert result.ok is True
    assert result.backend == "local_fake"
    assert result.key == HEALTHCHECK_KEY
    assert result.url is not None and result.url.endswith(HEALTHCHECK_KEY)
    assert result.latency_ms >= 0
    assert storage.uploaded == [HEALTHCHECK_KEY]
    assert storage.deleted == [HEALTHCHECK_KEY]


def test_health_check_never_raises() -> None:
    class Broken:
        name = "broken"

        def upload(self, local_path: Path, key: str, content_type: str) -> str:
            raise StorageError("credentials expired", code="R2_AUTH_FAILED")

        def exists(self, key: str) -> bool:  # pragma: no cover - never reached
            return False

        def delete(self, key: str) -> None:  # pragma: no cover - never reached
            return None

        def public_url(self, key: str) -> str:  # pragma: no cover - never reached
            return key

    result = healthcheck.test_storage(Broken())  # type: ignore[arg-type]

    assert result.ok is False
    assert result.error_code == "R2_AUTH_FAILED"
    assert result.error == "credentials expired"
