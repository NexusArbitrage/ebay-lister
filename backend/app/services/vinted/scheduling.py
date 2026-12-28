"""Stage 2B: the paced publish scheduler — the first writes that act on **Vinted**.

Three Dotb routes, all behind ``VINTED_WRITE_ENABLED`` **and**
``VINTED_DIRECT_PUBLISH_ENABLED`` (``dotb._require_write("publish", …)`` refuses before the
transport is touched) because they do have a Vinted footprint:

* ``POST /items/{id}/schedule`` — one item, one moment. ``publish: true`` queues the publish;
  ``publish: false`` only creates the **Vinted draft** (nothing goes live), and that is a
  one-way step: once the item is ``imported`` the Dotb API can no longer edit it.
* ``DELETE /items/{id}/schedule`` — take a queued item back off the queue.
* ``POST /items/schedule`` — many items in one call, each with its own ``scheduled_at``.

**The moments are ours.** Dotb's bulk schedule does no spacing of its own ("you choose the
spacing yourself"), and twenty listings in one minute is exactly the pattern Vinted restricts
accounts for, so every moment comes from :func:`app.services.vinted.pacing.plan_publish_slots`:
strictly increasing, inside the local publishing window, at most ``max_publishes_per_day`` per
local day (counting what is already queued) and never sooner than ``min_lead_minutes`` from now.
A caller may still pass an explicit moment for a single listing — it is honoured as long as it
is at least ``min_lead_minutes`` ahead.

What lands on the row: ``schedule_id``, ``schedule_status``, ``publish_wanted``, ``publish_at``
(naive UTC, like every other datetime column here) and ``raw`` (Dotb's answer); the status moves
to ``SCHEDULED`` (``publish: true``) or ``VINTED_DRAFT`` (``publish: false``). A cancel clears
the queue fields and leaves the row at ``VINTED_DRAFT`` — the item is still on Vinted's side, so
it is **not** editable again (``listings.editable`` stays ``False``).
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import VintedListingStatus
from app.models.vinted import VintedListing
from app.services.vinted import listing_mapper
from app.services.vinted import listings as listings_service
from app.services.vinted.base import VintedProvider
from app.services.vinted.errors import (
    VintedError,
    VintedItemInvalidError,
    VintedItemNotEditableError,
    VintedWriteDisabledError,
)
from app.services.vinted.pacing import PacingPolicy, plan_publish_slots

logger = get_logger("vinted.scheduling")

#: The statuses a schedule may start from: still unpublished, not already queued.
SCHEDULABLE_STATUSES: tuple[VintedListingStatus, ...] = (
    VintedListingStatus.LOCAL,
    VintedListingStatus.PENDING,
    VintedListingStatus.VINTED_DRAFT,
    VintedListingStatus.FAILED,
)


@dataclass(frozen=True, slots=True)
class ScheduleOutcome:
    """What one schedule (or one cancel) did — the moment is aware, in the policy timezone."""

    listing: VintedListing
    schedule_id: str | None
    publish: bool
    publish_at: datetime | None
    dotb_calls: int
    warnings: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class BulkScheduleOutcome:
    """What one ``POST /items/schedule`` did: one :class:`ScheduleOutcome` per listing."""

    items: tuple[ScheduleOutcome, ...]
    publish: bool
    dotb_calls: int

    @property
    def scheduled(self) -> int:
        """How many listings the batch queued."""
        return len(self.items)


# --------------------------------------------------------------------------- #
# the pacing inputs
# --------------------------------------------------------------------------- #
def pacing_policy(db: Session, settings: Settings | None = None) -> PacingPolicy:
    """The pacing knobs as stored in ``app_settings['vinted.listing']``."""
    return PacingPolicy.from_settings(listings_service.listing_settings(db, settings))


def queued_moments(db: Session, *, exclude_listing_ids: Iterable[int] = ()) -> list[datetime]:
    """Every moment already queued on a live schedule (aware UTC), for the per-day cap.

    Both kinds count: a queued publish (``SCHEDULED``) and a queued Vinted draft
    (``VINTED_DRAFT``) — each one is a job on Dotb's side. A finished schedule
    (``schedule_finished_at`` set) is history and stops counting.
    """
    excluded = set(exclude_listing_ids)
    rows = db.scalars(
        select(VintedListing).where(
            VintedListing.publish_at.is_not(None),
            VintedListing.schedule_finished_at.is_(None),
            VintedListing.status.in_(
                (VintedListingStatus.SCHEDULED, VintedListingStatus.VINTED_DRAFT)
            ),
        )
    )
    return [
        _aware_utc(row.publish_at)
        for row in rows
        if row.publish_at is not None and row.id not in excluded
    ]


def require_schedulable(listing: VintedListing) -> None:
    """Refuse a listing that cannot be scheduled, before any Dotb call is spent."""
    if listing.vinted_id is not None:
        raise VintedItemNotEditableError(
            "This listing is already live on Vinted — there is nothing left to schedule.",
            reason="pushed_to_vinted",
            details={"listing_id": listing.id, "vinted_id": listing.vinted_id},
        )
    if listing.schedule_id is not None:
        raise VintedItemNotEditableError(
            "This listing is already queued in a publish schedule — cancel that schedule first.",
            reason="scheduled",
            details={"listing_id": listing.id, "schedule_id": listing.schedule_id},
        )
    if listing.status not in SCHEDULABLE_STATUSES:
        raise VintedItemNotEditableError(
            f"A listing with status {listing.status.value} cannot be scheduled.",
            reason="status",
            details={"listing_id": listing.id, "status": listing.status.value},
        )
    if not (listing.dotb_item_id or "").strip():
        raise VintedItemInvalidError(
            "Prepare the Dotb draft before scheduling it — there is no item id yet.",
            field="dotb_item_id",
            details={"listing_id": listing.id},
        )


# --------------------------------------------------------------------------- #
# datetime plumbing (the columns are naive UTC, the API answers in the policy zone)
# --------------------------------------------------------------------------- #
def _aware_utc(moment: datetime, zone: ZoneInfo | None = None) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=zone or UTC)
    return moment.astimezone(UTC)


def _utc_naive(moment: datetime) -> datetime:
    """The value a ``DateTime`` column stores (SQLite hands it back naive — plan D15)."""
    return _aware_utc(moment).replace(tzinfo=None)


def _now(now: datetime | None, zone: ZoneInfo) -> datetime:
    """``now`` for the planner: aware, defaulting to the current UTC moment."""
    if now is None:
        return utcnow().replace(tzinfo=UTC)
    return _aware_utc(now, zone)


def _check_explicit_moment(moment: datetime, *, now: datetime, policy: PacingPolicy) -> datetime:
    """An owner-picked moment: only the lead time is enforced (the window is advisory)."""
    earliest = now + timedelta(minutes=policy.min_lead_minutes)
    if moment < earliest:
        raise VintedItemInvalidError(
            "Pick a moment that is at least "
            f"{policy.min_lead_minutes} minutes from now — the schedule has to reach Dotb first.",
            field="publish_at",
            details={"publish_at": moment.isoformat(), "earliest": earliest.isoformat()},
        )
    return moment


def _plan(
    db: Session,
    count: int,
    *,
    policy: PacingPolicy,
    now: datetime,
    rng: random.Random | None,
    exclude_listing_ids: Iterable[int] = (),
) -> list[datetime]:
    """``count`` paced moments (aware, in the policy zone), counting what is already queued."""
    return plan_publish_slots(
        count,
        now=now,
        policy=policy,
        already=queued_moments(db, exclude_listing_ids=exclude_listing_ids),
        rng=rng,
    )


# --------------------------------------------------------------------------- #
# absorbing Dotb's answer
# --------------------------------------------------------------------------- #
def _schedule_id_from(answer: Mapping[str, Any]) -> str | None:
    """Dotb's schedule id — ``schedule_id``, ``id`` or ``job_id``, top level or nested."""
    for key in ("schedule_id", "id", "job_id"):
        value = answer.get(key)
        if value not in (None, ""):
            return str(value)
    nested = answer.get("schedule")
    if isinstance(nested, Mapping):
        return _schedule_id_from(nested)
    return None


def _schedule_status_from(answer: Mapping[str, Any], *, publish: bool) -> str:
    """Dotb's own word for the job, or a sensible one of ours when it sends none."""
    for key in ("status", "schedule_status", "state"):
        value = answer.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "scheduled" if publish else "draft"


def _absorb_answer(
    listing: VintedListing, answer: Mapping[str, Any] | None, *, publish: bool
) -> str | None:
    """Copy Dotb's schedule answer onto the row and return the schedule id (if any)."""
    payload = dict(answer) if isinstance(answer, Mapping) else {}
    schedule_id = _schedule_id_from(payload)
    listing.schedule_id = schedule_id
    listing.schedule_status = _schedule_status_from(payload, publish=publish)
    if payload:
        listing.raw = payload
    return schedule_id


# --------------------------------------------------------------------------- #
# the three writes
# --------------------------------------------------------------------------- #
def _zone(policy: PacingPolicy) -> ZoneInfo:
    """The policy's zone, or a 422 when the pacing knobs are unusable."""
    try:
        return policy.validate()
    except ValueError as exc:
        raise ValidationAppError(f"The Vinted publishing settings are invalid: {exc}") from exc


def _explicit_moment(value: datetime | str, zone: ZoneInfo) -> datetime:
    """A caller-supplied moment as an aware datetime (validated by the mapper first)."""
    try:
        text = listing_mapper.schedule_moment(value)
    except VintedItemInvalidError as exc:
        raise VintedItemInvalidError(exc.message, field="publish_at") from exc
    return datetime.fromisoformat(text).astimezone(zone)


def schedule_publish(
    db: Session,
    listing: VintedListing,
    *,
    client: VintedProvider,
    settings: Settings | None = None,
    publish: bool = True,
    publish_at: datetime | str | None = None,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> ScheduleOutcome:
    """Queue **one** listing: ``POST /items/{id}/schedule`` (one Dotb call).

    Without ``publish_at`` the moment is planned by the pacer (the same rules a batch gets), so
    a single listing never lands at 03:00 or on a full day either. With ``publish_at`` the
    owner's moment is used as given, as long as it is at least ``min_lead_minutes`` away.
    ``publish=False`` creates the Vinted draft instead of queueing the publish.
    """
    require_schedulable(listing)
    policy = pacing_policy(db, settings)
    zone = _zone(policy)
    moment_now = _now(now, zone)
    if publish_at is not None:
        moment = _check_explicit_moment(
            _explicit_moment(publish_at, zone), now=moment_now, policy=policy
        )
    else:
        moment = _plan(
            db, 1, policy=policy, now=moment_now, rng=rng, exclude_listing_ids=[listing.id]
        )[0]
    payload = listing_mapper.build_schedule_payload(
        item_id=listing.dotb_item_id, scheduled_at=moment, publish=publish
    )
    calls_before = listings_service.dotb_calls(client)
    try:
        answer = client.schedule_publish(str(listing.dotb_item_id), payload)
    except VintedWriteDisabledError:
        # A shut env gate is configuration, not Dotb's answer about this listing: re-raise
        # before the handler below so it never dirties ``last_error`` on the row.
        raise
    except VintedError as exc:
        listing.last_error = str(exc)
        # Committed, not flushed: the request session closes without committing on an error,
        # and the reason Dotb refused the schedule has to survive for the UI to show it.
        db.commit()
        raise
    _absorb_answer(listing, answer, publish=publish)
    listing.publish_wanted = bool(publish)
    listing.publish_at = _utc_naive(moment)
    listing.status = (
        VintedListingStatus.SCHEDULED if publish else VintedListingStatus.VINTED_DRAFT
    )
    listing.last_error = None
    db.commit()
    warnings: tuple[str, ...] = ()
    if listing.schedule_id is None:
        logger.warning("Dotb returned no schedule id for item %s", listing.dotb_item_id)
        warnings = ("Dotb did not return a schedule id — cancel by item id.",)
    return ScheduleOutcome(
        listing=listing,
        schedule_id=listing.schedule_id,
        publish=bool(publish),
        publish_at=moment.astimezone(zone),
        dotb_calls=listings_service.dotb_calls(client) - calls_before,
        warnings=warnings,
    )


def cancel_scheduled_publish(
    db: Session,
    listing: VintedListing,
    *,
    client: VintedProvider,
    settings: Settings | None = None,
) -> ScheduleOutcome:
    """Take one queued listing back off the queue: ``DELETE /items/{id}/schedule``.

    The row keeps its Vinted-side identity and lands at ``VINTED_DRAFT``: the item exists on
    Vinted, so it is **not** editable again (Dotb has no photo-delete route) — only a fresh
    schedule is possible.
    """
    del settings  # the client already carries the publish gate
    if listing.schedule_id is None:
        raise VintedItemNotEditableError(
            "This listing is not queued in a publish schedule — there is nothing to cancel.",
            reason="not_scheduled",
            details={"listing_id": listing.id, "status": listing.status.value},
        )
    calls_before = listings_service.dotb_calls(client)
    try:
        answer = client.cancel_scheduled_publish(str(listing.dotb_item_id))
    except VintedWriteDisabledError:
        raise
    except VintedError as exc:
        listing.last_error = str(exc)
        db.commit()
        raise
    was_publish = bool(listing.publish_wanted)
    listing.schedule_id = None
    listing.schedule_status = None
    listing.publish_wanted = None
    listing.publish_at = None
    listing.status = VintedListingStatus.VINTED_DRAFT
    listing.last_error = None
    if isinstance(answer, Mapping) and answer:
        listing.raw = dict(answer)
    db.commit()
    return ScheduleOutcome(
        listing=listing,
        schedule_id=None,
        publish=was_publish,
        publish_at=None,
        dotb_calls=listings_service.dotb_calls(client) - calls_before,
    )


def _answers_by_item(answer: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]]:
    """Index a ``POST /items/schedule`` answer by Dotb item id (missing ids stay unrouted)."""
    if not isinstance(answer, Mapping):
        return {}
    rows = answer.get("items") or answer.get("results") or answer.get("data") or []
    indexed: dict[str, Mapping[str, Any]] = {}
    if isinstance(rows, (list, tuple)):
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            item_id = row.get("item_id") or row.get("dotb_item_id") or row.get("id")
            if item_id not in (None, ""):
                indexed[str(item_id)] = row
    return indexed


def schedule_bulk_publish(
    db: Session,
    rows: Iterable[VintedListing],
    *,
    client: VintedProvider,
    settings: Settings | None = None,
    publish: bool = True,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> BulkScheduleOutcome:
    """Queue a **batch** in one call: ``POST /items/schedule`` (one Dotb call, whatever N is).

    Every row is checked before the call, so one refused listing means no listing is queued.
    The moments come from the pacer, counting the schedules that are already queued against
    each local day's cap. Dotb's answer is matched back to the rows **by item id** — a row the
    answer does not mention keeps the planned moment and an empty ``schedule_id`` (the warning
    says so), which is still enough to stop it being edited or scheduled twice.
    """
    listings = list(rows)
    if not listings:
        raise VintedItemInvalidError("There is nothing to schedule.", field="items")
    for listing in listings:
        require_schedulable(listing)
    policy = pacing_policy(db, settings)
    zone = _zone(policy)
    moment_now = _now(now, zone)
    moments = _plan(
        db,
        len(listings),
        policy=policy,
        now=moment_now,
        rng=rng,
        exclude_listing_ids=[row.id for row in listings],
    )
    payload = listing_mapper.build_bulk_schedule_payload(
        [(row.dotb_item_id, moment) for row, moment in zip(listings, moments, strict=True)],
        publish=publish,
    )
    calls_before = listings_service.dotb_calls(client)
    try:
        answer = client.schedule_bulk_publish(payload)
    except VintedWriteDisabledError:
        raise
    except VintedError as exc:
        for listing in listings:
            listing.last_error = str(exc)
        db.commit()
        raise
    by_item = _answers_by_item(answer)
    outcomes: list[ScheduleOutcome] = []
    for listing, moment in zip(listings, moments, strict=True):
        entry = by_item.get(str(listing.dotb_item_id), {})
        _absorb_answer(listing, entry, publish=publish)
        listing.publish_wanted = bool(publish)
        listing.publish_at = _utc_naive(moment)
        listing.status = (
            VintedListingStatus.SCHEDULED if publish else VintedListingStatus.VINTED_DRAFT
        )
        listing.last_error = None
        warnings: tuple[str, ...] = ()
        if listing.schedule_id is None:
            warnings = ("Dotb did not confirm this item — cancel by item id.",)
        outcomes.append(
            ScheduleOutcome(
                listing=listing,
                schedule_id=listing.schedule_id,
                publish=bool(publish),
                publish_at=moment.astimezone(zone),
                dotb_calls=0,
                warnings=warnings,
            )
        )
    db.commit()
    total_calls = listings_service.dotb_calls(client) - calls_before
    return BulkScheduleOutcome(
        items=tuple(outcomes), publish=bool(publish), dotb_calls=total_calls
    )


__all__ = [
    "SCHEDULABLE_STATUSES",
    "BulkScheduleOutcome",
    "ScheduleOutcome",
    "cancel_scheduled_publish",
    "pacing_policy",
    "queued_moments",
    "require_schedulable",
    "schedule_bulk_publish",
    "schedule_publish",
]

