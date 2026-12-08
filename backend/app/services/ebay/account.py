"""Business-policy cache sync (PLAN.md §4.7 / D10 / §10.3).

Exactly **three** calls — one per policy type — and never per publish. Phase 1 assumes the
policies already exist on the account (§10.3); this module only mirrors them so an offer can
be built locally with no account lookup.

eBay's policy list responses carry no "default" flag, so the first policy of each type is
marked ``is_default`` and its id is written into ``app_settings['ebay.default_policies']``
(without clobbering values the owner already set). That makes a fresh install publishable
right after one sync, while the Settings page can still override any of the three.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import EbayPolicyType
from app.models.ebay import EbayPolicy
from app.services import settings_service
from app.services.ebay.client import EbayClient
from app.services.ebay.mapper import DEFAULT_POLICIES_KEY

logger = get_logger("ebay.account")

#: Sell Account endpoints and the JSON key each one returns.
FULFILLMENT_POLICY_PATH = "/sell/account/v1/fulfillment_policy"
PAYMENT_POLICY_PATH = "/sell/account/v1/payment_policy"
RETURN_POLICY_PATH = "/sell/account/v1/return_policy"

#: ``(policy type, endpoint, collection key)`` — three calls, in this order.
POLICY_SOURCES: tuple[tuple[EbayPolicyType, str, str], ...] = (
    (EbayPolicyType.FULFILLMENT, FULFILLMENT_POLICY_PATH, "fulfillmentPolicies"),
    (EbayPolicyType.PAYMENT, PAYMENT_POLICY_PATH, "paymentPolicies"),
    (EbayPolicyType.RETURN, RETURN_POLICY_PATH, "returnPolicies"),
)

#: The id field inside each policy object.
_POLICY_ID_FIELDS = {
    EbayPolicyType.FULFILLMENT: "fulfillmentPolicyId",
    EbayPolicyType.PAYMENT: "paymentPolicyId",
    EbayPolicyType.RETURN: "returnPolicyId",
}

DEFAULT_POLICIES_DESCRIPTION = (
    "eBay policy ids used by the publisher; filled by POST /api/v1/ebay/sync/policies."
)


@dataclass(slots=True)
class PolicySyncResult:
    """What one ``POST /ebay/sync/policies`` did."""

    marketplace_id: str
    fetched_at: datetime
    #: Cached policy counts per type (also the total number of rows touched).
    counts: dict[str, int] = field(default_factory=dict)
    #: Ids written into ``app_settings['ebay.default_policies']`` by this sync.
    defaults_applied: dict[str, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.counts.values())


def sync_policies(
    db: Session, client: EbayClient, *, settings: Settings | None = None
) -> PolicySyncResult:
    """Fetch and cache all three policy types (3 eBay calls, never more)."""
    resolved = settings or get_settings()
    marketplace = resolved.ebay_marketplace_id
    fetched_at = utcnow()
    result = PolicySyncResult(marketplace_id=marketplace, fetched_at=fetched_at)

    default_ids: dict[str, str] = {}
    for policy_type, path, collection in POLICY_SOURCES:
        payload = client.get_json(path, params={"marketplace_id": marketplace})
        entries = payload.get(collection)
        policies: list[dict[str, Any]] = (
            [entry for entry in entries if isinstance(entry, dict)]
            if isinstance(entries, list)
            else []
        )
        result.counts[policy_type.value] = len(policies)

        for position, policy in enumerate(policies):
            policy_id = str(policy.get(_POLICY_ID_FIELDS[policy_type]) or "").strip()
            if not policy_id:
                continue
            # First policy of each type becomes the default (eBay exposes no default flag).
            is_default = position == 0
            _upsert_policy(
                db,
                policy_type=policy_type,
                policy_id=policy_id,
                marketplace=marketplace,
                name=policy.get("name"),
                description=policy.get("description"),
                is_default=is_default,
                raw=policy,
                fetched_at=fetched_at,
            )
            if is_default:
                default_ids[policy_type.value.lower()] = policy_id

        logger.info(
            "Cached %s %s policies for %s", len(policies), policy_type.value.lower(), marketplace
        )

    result.defaults_applied = _remember_defaults(db, default_ids)
    db.flush()
    return result


def _upsert_policy(
    db: Session,
    *,
    policy_type: EbayPolicyType,
    policy_id: str,
    marketplace: str,
    name: Any,
    description: Any,
    is_default: bool,
    raw: dict[str, Any],
    fetched_at: datetime,
) -> EbayPolicy:
    """Insert or refresh one cached policy row."""
    existing = db.scalar(
        select(EbayPolicy).where(
            EbayPolicy.policy_type == policy_type,
            EbayPolicy.ebay_policy_id == policy_id,
            EbayPolicy.marketplace_id == marketplace,
        )
    )
    if existing is None:
        existing = EbayPolicy(
            policy_type=policy_type,
            ebay_policy_id=policy_id,
            marketplace_id=marketplace,
        )
        db.add(existing)
    existing.name = str(name) if name else None
    existing.description = str(description) if description else None
    existing.is_default = is_default
    existing.raw = raw
    existing.fetched_at = fetched_at
    return existing


def _remember_defaults(db: Session, discovered: dict[str, str]) -> dict[str, str]:
    """Persist newly discovered default ids without overwriting operator choices."""
    stored = settings_service.get_value(db, DEFAULT_POLICIES_KEY, {}) or {}
    if not isinstance(stored, dict):
        stored = {}
    updated = dict(stored)
    applied: dict[str, str] = {}
    for key, policy_id in discovered.items():
        if not str(updated.get(key) or "").strip():
            updated[key] = policy_id
            applied[key] = policy_id
    if applied:
        settings_service.set_value(
            db, DEFAULT_POLICIES_KEY, updated, description=DEFAULT_POLICIES_DESCRIPTION
        )
        logger.info("Stored default eBay policies: %s", applied)
    return applied


def list_policies(db: Session, *, marketplace_id: str | None = None) -> list[EbayPolicy]:
    """Cached policies, newest first (the Settings page groups them by type)."""
    statement = select(EbayPolicy)
    if marketplace_id:
        statement = statement.where(EbayPolicy.marketplace_id == marketplace_id)
    return list(
        db.scalars(statement.order_by(EbayPolicy.policy_type, EbayPolicy.fetched_at.desc()))
    )


__all__ = [
    "FULFILLMENT_POLICY_PATH",
    "PAYMENT_POLICY_PATH",
    "POLICY_SOURCES",
    "RETURN_POLICY_PATH",
    "PolicySyncResult",
    "list_policies",
    "sync_policies",
]
