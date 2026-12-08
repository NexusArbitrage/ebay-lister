"""In-memory / temp-directory storage used by every test and by a credential-less dev box.

Two jobs:

* **Tests** need a storage backend with no network, plus an inspection surface —
  :attr:`LocalFakeStorage.uploaded` and :attr:`LocalFakeStorage.upload_count` are what the
  publisher tests assert on ("photos upload once, a second run uploads nothing").
* **Development** must boot with blank R2 credentials, so
  :func:`app.services.storage.factory.get_object_storage` falls back to this backend. The
  URLs it returns are deterministic but unreachable, which is exactly what a dry run wants.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
from pathlib import Path

from app.services.storage.base import StorageError

#: Public base URL handed out by the fake backend (``https://fake-cdn.local/<key>``).
FAKE_CDN_BASE_URL = "https://fake-cdn.local"


class LocalFakeStorage:
    """``ObjectStorage`` that copies files into a temporary directory."""

    name = "local_fake"

    def __init__(
        self,
        root: Path | None = None,
        *,
        base_url: str = FAKE_CDN_BASE_URL,
    ) -> None:
        self._root = (
            Path(root)
            if root is not None
            else Path(tempfile.mkdtemp(prefix="ebay-lister-storage-"))
        )
        self._root.mkdir(parents=True, exist_ok=True)
        self._base_url = base_url.rstrip("/")
        self._objects: dict[str, Path] = {}
        self._lock = threading.Lock()
        #: Every key written, in order (duplicates included — that is the point).
        self.uploaded: list[str] = []
        #: Every key removed, in order.
        self.deleted: list[str] = []

    # -- inspection ------------------------------------------------------ #
    @property
    def root(self) -> Path:
        return self._root

    @property
    def upload_count(self) -> int:
        return len(self.uploaded)

    @property
    def keys(self) -> list[str]:
        with self._lock:
            return sorted(self._objects)

    def path_for(self, key: str) -> Path:
        return self._root / key.replace("/", "__")

    def read_bytes(self, key: str) -> bytes:
        try:
            with self._lock:
                path = self._objects[key]
        except KeyError as exc:  # pragma: no cover - only a test-authoring mistake
            raise StorageError(f"{key!r} was never uploaded to the fake backend.") from exc
        return path.read_bytes()

    def reset(self) -> None:
        """Forget everything and empty the temp directory (tests reuse one instance)."""
        with self._lock:
            self._objects.clear()
            self.uploaded.clear()
            self.deleted.clear()
        for entry in self._root.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)

    # -- ObjectStorage --------------------------------------------------- #
    def upload(self, local_path: Path, key: str, content_type: str) -> str:
        source = Path(local_path)
        if not source.is_file():
            raise StorageError(f"Cannot upload {source}: file does not exist.")
        target = self.path_for(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        with self._lock:
            self._objects[key] = target
            self.uploaded.append(key)
        return self.public_url(key)

    def exists(self, key: str) -> bool:
        with self._lock:
            path = self._objects.get(key)
        return path is not None and path.is_file()

    def delete(self, key: str) -> None:
        with self._lock:
            path = self._objects.pop(key, None)
            self.deleted.append(key)
        if path is not None:
            path.unlink(missing_ok=True)

    def public_url(self, key: str) -> str:
        return f"{self._base_url}/{key.lstrip('/')}"


__all__ = ["FAKE_CDN_BASE_URL", "LocalFakeStorage"]
