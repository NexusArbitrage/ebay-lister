"""Settings endpoints (PLAN.md §4.8) — the tunables and the R2 health check.

Only a whitelist of keys is writable. Everything else in ``app_settings`` (prompt defaults,
SKU defaults, ingest extensions) is either seed data or owned by another module, and letting
the UI overwrite it would be a way to break the pipeline from the settings page.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import DbSession, StorageDep
from app.core.exceptions import ValidationAppError
from app.schemas.settings import (
    SettingRead,
    SettingsListResponse,
    SettingUpdate,
    StorageTestResponse,
)
from app.services import settings_service
from app.services.storage import test_storage

router = APIRouter(tags=["settings"])

#: Keys the Settings page may edit (see the module docstring).
EDITABLE_SETTINGS = frozenset(
    {
        "listing.defaults",
        "listing.seo_rules",
        "ebay.default_policies",
        "ebay.marketplace",
        # Parcel classes → fulfillment policy ids (P3). Editable so re-pointing a preset at a
        # re-created eBay policy is a settings edit, not a deployment.
        "ebay.postage_presets",
        # The UK margin assumptions (P5). The dedicated card is ``PUT /pricing/defaults``, which
        # normalises what it saves; this entry keeps the raw JSON reachable from the same table
        # every other tunable lives in.
        "pricing.margin_defaults",
        # Promoted Listings campaign link + auto-advertise switch (P6). The dedicated card can
        # also verify/create the campaign; this entry keeps the raw document editable here.
        "ebay.promoted_listings",
        # Two-way inventory sync policy (Seller Hub reconciliation): content drift handling,
        # missing-listing grace window and the auto-end switch.
        "ebay.sync_policy",
        # UK VAT status for the Finances breakdown (P9): scheme, standard rate, flat rate and
        # whether eBay fees are VAT-inclusive. Seeded by migration 0014 as NONE.
        "accounting.uk_vat",
        # The Xero chart-of-accounts mapping (LMB40-LMB49 + tax types, the export tax type,
        # zero-rated order overrides, the Verified flag and the two opt-in COGS accounts).
        # Seeded by migration 0016; pushes stay blocked until Verified is ticked.
        "accounting.xero_mapping",
        # The Vinted seller identity printed on invoices (migration 0018, backfilled by 0019):
        # legal/trading name, address, VAT/company numbers and the place of registration.
        "accounting.seller_identity",
        # The Vinted invoicing document (migration 0018, backfilled by 0019): the switch, the
        # invoice/credit-note prefixes and counters, the VAT rate, when a document is issued,
        # the zero-rated catalog ids and the two hold/auto-issue switches. Editing these
        # issues local documents only — 0 Dotb calls.
        "accounting.vinted_invoicing",
    }
)


@router.get("/settings", response_model=SettingsListResponse, summary="Every app setting")
def list_settings(db: DbSession) -> SettingsListResponse:
    """All rows, ordered by key, so the UI can render a stable table."""
    return SettingsListResponse(
        items=[
            SettingRead.model_validate(setting) for setting in settings_service.list_settings(db)
        ]
    )


@router.put(
    "/settings/{key}",
    response_model=SettingRead,
    summary="Update one editable setting",
    responses={
        404: {"description": "Unknown setting key"},
        422: {"description": "That key is not editable from the UI"},
    },
)
def update_setting(key: str, payload: SettingUpdate, db: DbSession) -> SettingRead:
    """Replace one setting's value (the row must already exist and be whitelisted)."""
    if key not in EDITABLE_SETTINGS:
        raise ValidationAppError(
            f"{key!r} cannot be edited from the API.",
            code="SETTING_NOT_EDITABLE",
            details={"key": key, "editable": sorted(EDITABLE_SETTINGS)},
        )
    setting = settings_service.update_value(db, key, payload.value)
    db.commit()
    db.refresh(setting)
    return SettingRead.model_validate(setting)


@router.post(
    "/settings/storage/test",
    response_model=StorageTestResponse,
    summary="Round-trip a tiny object through the configured image host",
)
def storage_test(storage: StorageDep) -> StorageTestResponse:
    """Upload, verify and delete ``_healthcheck/ping.txt`` (never raises)."""
    result = test_storage(storage)
    return StorageTestResponse(
        ok=result.ok,
        backend=result.backend,
        key=result.key,
        url=result.url,
        error=result.error,
        error_code=result.error_code,
        latency_ms=result.latency_ms,
    )


__all__ = ["EDITABLE_SETTINGS", "router"]
