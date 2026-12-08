"""Shared API dependencies."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.base import get_db
from app.services.ebay.client import EbayClient
from app.services.ebay.factory import get_ebay_client
from app.services.storage import ObjectStorage, get_object_storage

#: Request-scoped SQLAlchemy session.
DbSession = Annotated[Session, Depends(get_db)]


def settings_dependency() -> Settings:
    """Injectable settings (overridable in tests via ``app.dependency_overrides``)."""
    return get_settings()


SettingsDep = Annotated[Settings, Depends(settings_dependency)]


def object_storage_dependency(settings: SettingsDep) -> ObjectStorage:
    """Image hosting for this request (R2 when configured, the local fake otherwise)."""
    return get_object_storage(settings)


StorageDep = Annotated[ObjectStorage, Depends(object_storage_dependency)]


def ebay_client_dependency(settings: SettingsDep) -> EbayClient:
    """The shared, call-metered eBay client.

    Tests override this dependency with a client built on ``httpx.MockTransport`` so the whole
    suite runs offline while still exercising the real request/response/ledger code.
    """
    return get_ebay_client(settings)


EbayClientDep = Annotated[EbayClient, Depends(ebay_client_dependency)]

__all__ = [
    "DbSession",
    "EbayClientDep",
    "SettingsDep",
    "StorageDep",
    "ebay_client_dependency",
    "object_storage_dependency",
    "settings_dependency",
]
