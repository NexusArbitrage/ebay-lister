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
from app.services.storage.r2_backup import BackupStore, get_backup_store
from app.services.vinted.dotb import DotbVintedClient
from app.services.vinted.factory import get_vinted_client
from app.services.xero.client import XeroClient
from app.services.xero.factory import get_xero_client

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


def backup_store_dependency(settings: SettingsDep) -> BackupStore | None:
    """The private R2 backup bucket client, or ``None`` when ``R2_BACKUP_*`` is blank.

    Tests override this with an in-memory store so ``POST /backups/run`` never touches R2.
    """
    return get_backup_store(settings)


BackupStoreDep = Annotated[BackupStore | None, Depends(backup_store_dependency)]


def xero_client_dependency(settings: SettingsDep) -> XeroClient:
    """The shared Xero client (manual-only: built even when dormant, never called then).

    Tests override this dependency with a client built on ``httpx.MockTransport`` so the whole
    suite runs offline while still exercising the real request/error code.
    """
    return get_xero_client(settings)


XeroClientDep = Annotated[XeroClient, Depends(xero_client_dependency)]


def vinted_client_dependency(settings: SettingsDep) -> DotbVintedClient:
    """The shared Dotb (Vinted) client — the mirror reads plus the Stage 2A pending items.

    The client itself is where the gates live: ``VINTED_WRITE_ENABLED`` opens the Dotb
    pending-item writes, and the Vinted-side ones (``schedule_publish`` …) refuse until
    Stage 2B implements them.

    Tests override this dependency with a client built on ``httpx.MockTransport`` (or a fake
    provider) so the whole suite runs offline while still exercising the real request code.
    """
    return get_vinted_client(settings)


VintedClientDep = Annotated[DotbVintedClient, Depends(vinted_client_dependency)]

__all__ = [
    "BackupStoreDep",
    "DbSession",
    "EbayClientDep",
    "SettingsDep",
    "StorageDep",
    "VintedClientDep",
    "XeroClientDep",
    "backup_store_dependency",
    "ebay_client_dependency",
    "object_storage_dependency",
    "settings_dependency",
    "vinted_client_dependency",
    "xero_client_dependency",
]
