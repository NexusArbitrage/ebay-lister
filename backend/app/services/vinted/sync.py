"""The Vinted mirror sync — **read-only** against Dotb.

``sync_vinted`` pulls three things into SQLite and derives the rest locally:

1. **Accounts** (``GET /accounts``) — one row per Vinted account.
2. **Orders** (``GET /orders``, keyset-paginated over the lookback window) — upserted by
   ``dotb_order_id``, items upserted by ``dotb_order_item_id`` (items removed from the order
   are deleted) and re-linked to the local product by SKU. A new order or one whose
   ``status_updated_at`` moved is refreshed with ``GET /orders/{id}`` (flow events included)
   while the per-run refresh budget (``VINTED_MAX_ORDER_REFRESHES``) lasts.
3. **Events** (``GET /events`` + anything the dormant webhook receiver stored) — stored once
   per Dotb event id. Order events refresh their order; anything else (``publish.*`` …) is
   stored and marked ``IGNORED``.

At the end, any local ``DELIVERED_HOLD`` row whose ``estimated_clear_at`` has passed is
swept to ``CLEARED_AVAILABLE`` (``cleared_at = estimated_clear_at``) so orders that are no
longer inside the lookback window still clear. Then the Vinted dispatch rows are derived
(:func:`app.services.vinted.dispatch.record_vinted_units` — 0 Dotb calls): every pickable
``(order, SKU)`` becomes one ``dispatch_units`` row on the ``VINTED`` channel, and the count is
reported as ``dispatch_units_recorded`` (it is not stored on the run row — no migration).
Finally, **only** when the invoicing switch and ``auto_issue_on_sync`` are both on, the Phase 1B
auto-issue runs locally
(:func:`app.services.vinted.invoicing.generate_invoices` — 0 Dotb calls): it issues the due
invoices plus the linked credit notes for invoiced orders that have since been refunded or
cancelled, and records the counts in ``vinted_sync_runs.invoices_issued`` and
``vinted_sync_runs.credit_notes_issued``.

SQLite discipline: the initial ``RUNNING`` run row is committed **before** the first Dotb
call, and every unit that interleaves network I/O with writes commits as soon as the write
is done (per account fetch, per order, per event). The write lock is therefore never held
across an HTTP request, and a crash mid-run leaves only idempotent partial progress plus a
run row that :func:`sync_vinted` finalises as ``FAILED``.

Nothing here writes to Dotb: the provider's write methods all raise
:class:`~app.services.vinted.errors.VintedWriteDisabledError`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import (
    SyncRunStatus,
    SyncTrigger,
    VintedEventStatus,
    VintedOrderLifecycle,
)
from app.models.product import Product
from app.models.vinted import (
    VintedAccount,
    VintedEvent,
    VintedOrder,
    VintedOrderItem,
    VintedSyncRun,
)
from app.services.vinted import dispatch as vinted_dispatch
from app.services.vinted import invoicing as vinted_invoicing
from app.services.vinted.base import ORDER_EVENT_TYPES, ORDERS_INCLUDE, VintedProvider
from app.services.vinted.errors import VintedApiError, VintedNotConfiguredError
from app.services.vinted.mapper import (
    clean_text,
    extract_order_id_from_event,
    is_order_event,
    map_account,
    map_order,
    map_order_item,
    parse_datetime,
)

logger = get_logger("vinted.sync")

#: What the list call expands: enough to upsert the row and its items, without flow events.
LIST_INCLUDE = "items,buyer,account"

#: Hard caps so one sync can never walk an unbounded feed (or a looping cursor).
MAX_ORDER_PAGES = 20
MAX_EVENT_PAGES = 5
ORDER_PAGE_SIZE = 100
EVENT_PAGE_SIZE = 100

#: The polled event types: comma-joined for ``GET /events``.
EVENT_TYPES = ",".join(ORDER_EVENT_TYPES)

#: Clamp for the lookback window (1 day … 365 days).
MIN_LOOKBACK_DAYS = 1
MAX_LOOKBACK_DAYS = 365


@dataclass(frozen=True, slots=True)
class SyncOutcome:
    """What one ``sync_vinted`` run did, in the shape the API and the worker report."""

    run_id: int | None
    trigger: str
    status: str
    window_start: datetime | None
    window_end: datetime | None
    dotb_calls: int = 0
    accounts_synced: int = 0
    orders_fetched: int = 0
    orders_created: int = 0
    orders_upserted: int = 0
    items_upserted: int = 0
    items_removed: int = 0
    products_linked: int = 0
    events_fetched: int = 0
    events_processed: int = 0
    events_ignored: int = 0
    events_failed: int = 0
    orders_cleared: int = 0
    invoices_issued: int = 0
    credit_notes_issued: int = 0
    #: Dispatch pick rows written by this run's Vinted derivation (Phase 2B, 0 Dotb calls).
    dispatch_units_recorded: int = 0
    errors: tuple[str, ...] = ()
    started_at: datetime | None = None
    finished_at: datetime | None = None


class _VintedSyncer:
    """One sync's working state: counters, caches and the upsert helpers."""

    def __init__(
        self,
        db: Session,
        client: VintedProvider,
        *,
        settings: Settings,
        now: datetime,
        query_start: datetime,
    ) -> None:
        self.db = db
        self.client = client
        self.settings = settings
        self.now = now
        self.query_start = query_start
        self.refreshes_left = max(0, int(settings.vinted_max_order_refreshes))

        self.errors: list[str] = []
        self.accounts_synced = 0
        self.orders_fetched = 0
        self.orders_created = 0
        self.items_upserted = 0
        self.items_removed = 0
        self.products_linked = 0
        self.events_fetched = 0
        self.events_processed = 0
        self.events_ignored = 0
        self.events_failed = 0
        self.orders_cleared = 0
        self.invoices_issued = 0
        self.credit_notes_issued = 0
        self.dispatch_units_recorded = 0

        self._touched_orders: set[str] = set()
        self._product_cache: dict[str, int | None] = {}
        self._account_rows: dict[str, int] = {}

    # -- helpers --------------------------------------------------------- #
    def _error(self, message: str) -> None:
        self.errors.append(message)
        logger.warning("Vinted sync: %s", message)

    def _product_id_for_sku(self, sku: str) -> int | None:
        """``products.id`` whose ``sku_code`` equals ``sku`` (cached per sync)."""
        if sku not in self._product_cache:
            self._product_cache[sku] = self.db.scalar(
                select(Product.id).where(Product.sku_code == sku)
            )
        return self._product_cache[sku]

    def _account_row_id(self, payload: Mapping[str, Any]) -> int | None:
        account = payload.get("account")
        if not isinstance(account, Mapping):
            return None
        account_id = str(account.get("id") or "").strip()
        if not account_id:
            return None
        return self._account_rows.get(account_id)

    # -- accounts -------------------------------------------------------- #
    def sync_accounts(self) -> None:
        """Upsert every account ``GET /accounts`` returns, then release the write lock."""
        accounts = self.client.list_accounts()
        for payload in accounts:
            if not isinstance(payload, Mapping):
                continue
            account_id = str(payload.get("id") or "").strip()
            if not account_id:
                continue
            values = map_account(payload, now=self.now, scopes=self.settings.dotb_api_scopes)
            existing = self.db.scalar(
                select(VintedAccount).where(VintedAccount.dotb_account_id == account_id)
            )
            if existing is None:
                existing = VintedAccount(first_seen_at=self.now, **values)
                self.db.add(existing)
            else:
                for key, value in values.items():
                    setattr(existing, key, value)
            self.db.flush()
            self._account_rows[account_id] = existing.id
            self.accounts_synced += 1
        self.db.commit()

    # -- orders ---------------------------------------------------------- #
    def sync_orders(self, *, from_date: str) -> None:
        """Walk ``GET /orders`` over the window, upserting each order as it arrives."""
        cursor: str | None = None
        pages = 0
        while True:
            page = self.client.list_orders(
                from_date=from_date,
                limit=ORDER_PAGE_SIZE,
                cursor=cursor,
                sort="order_date",
                include=LIST_INCLUDE,
            )
            pages += 1
            for payload in page.data:
                self._ingest_list_order(payload)
            if not page.has_more or not page.next_cursor or pages >= MAX_ORDER_PAGES:
                break
            cursor = page.next_cursor

    def _ingest_list_order(self, payload: Mapping[str, Any]) -> None:
        order_id = str(payload.get("id") or "").strip()
        if not order_id:
            self._error("order payload without an id was skipped")
            return
        self.orders_fetched += 1
        existing = self.db.scalar(
            select(VintedOrder).where(VintedOrder.dotb_order_id == order_id)
        )
        incoming_status_at = parse_datetime(payload.get("status_updated_at"))
        needs_refresh = existing is None or (
            incoming_status_at is not None and incoming_status_at != existing.status_updated_at
        )
        try:
            if needs_refresh and self.refreshes_left > 0:
                self._refresh_order(order_id, fallback=payload)
            else:
                self._upsert_order(payload)
        except Exception as exc:  # noqa: BLE001 - one bad order must not abort the walk
            self.db.rollback()
            self._error(f"order {order_id}: {exc}")
            return
        self.db.commit()

    def _refresh_order(
        self, order_id: str, *, fallback: Mapping[str, Any] | None = None
    ) -> VintedOrder | None:
        """``GET /orders/{id}`` (one call), then upsert the richer payload + its flow events."""
        self.refreshes_left -= 1
        try:
            order_payload = self.client.get_order(order_id, include=ORDERS_INCLUDE)
        except Exception as exc:  # noqa: BLE001 - fall back to the list payload
            self._error(f"order {order_id} refresh failed: {exc}")
            if fallback is not None:
                self._upsert_order(fallback)
            return None
        if not isinstance(order_payload, Mapping) or not str(order_payload.get("id") or "").strip():
            if fallback is not None:
                self._upsert_order(fallback)
            return None
        row = self._upsert_order(order_payload)
        self._ingest_flow_events(order_payload, order_id=row.dotb_order_id)
        return row


    def _upsert_order(self, payload: Mapping[str, Any]) -> VintedOrder:
        """Insert or update one order row and its items (no commit — the caller owns it)."""
        order_id = str(payload.get("id") or "").strip()
        if not order_id:
            raise VintedApiError("Order payload carries no id.", endpoint="/orders")
        existing = self.db.scalar(
            select(VintedOrder).where(VintedOrder.dotb_order_id == order_id)
        )
        values = map_order(
            payload,
            now=self.now,
            account_row_id=self._account_row_id(payload),
            current=existing,
            clear_hold_days=int(self.settings.vinted_clear_hold_days),
        )
        if existing is None:
            row = VintedOrder(first_seen_at=self.now, **values)
            self.db.add(row)
            self.db.flush()
            self.orders_created += 1
        else:
            row = existing
            for key, value in values.items():
                setattr(row, key, value)
            self.db.flush()
        self._touched_orders.add(order_id)
        self._ingest_items(row, payload)
        return row

    def _ingest_items(self, order_row: VintedOrder, payload: Mapping[str, Any]) -> None:
        """Upsert items by ``dotb_order_item_id``; delete the ones the order no longer has.

        The item list is only present when the payload carries ``items`` (the list call and
        the detail refresh both do); a payload without it leaves the existing items untouched.
        """
        raw_items = payload.get("items")
        if not isinstance(raw_items, list):
            return
        incoming: dict[str, Mapping[str, Any]] = {}
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get("id") or "").strip()
            if item_id:
                incoming[item_id] = item
        existing_rows = {
            item.dotb_order_item_id: item
            for item in self.db.scalars(
                select(VintedOrderItem).where(VintedOrderItem.order_id == order_row.id)
            )
        }
        for item_id, item_payload in incoming.items():
            row = existing_rows.pop(item_id, None)
            sku = clean_text(item_payload.get("sku"), 64)
            if sku:
                # A non-blank SKU always re-derives the product link (None = no local match).
                product_id = self._product_id_for_sku(sku)
            else:
                # A blank SKU never clears an existing link.
                product_id = row.product_id if row is not None else None
            values = map_order_item(
                item_payload,
                now=self.now,
                currency=order_row.currency,
                product_id=product_id,
            )
            if row is None:
                self.db.add(
                    VintedOrderItem(
                        order_id=order_row.id, first_seen_at=self.now, **values
                    )
                )
                if values["product_id"] is not None:
                    self.products_linked += 1
            else:
                previous_product_id = row.product_id
                for key, value in values.items():
                    setattr(row, key, value)
                if values["product_id"] is not None and previous_product_id != values["product_id"]:
                    self.products_linked += 1
            self.items_upserted += 1
        for orphan in existing_rows.values():
            self.db.delete(orphan)
            self.items_removed += 1
        self.db.flush()

    def _ingest_flow_events(self, order_payload: Mapping[str, Any], *, order_id: str) -> None:
        """Store the order's ``flow_events`` timeline as already-processed ``order.flow`` rows."""
        flow_events = order_payload.get("flow_events")
        if not isinstance(flow_events, list):
            return
        for entry in flow_events:
            if not isinstance(entry, Mapping):
                continue
            flow_type = clean_text(entry.get("type"), 64)
            created_at = parse_datetime(entry.get("created_at"))
            if not flow_type or created_at is None:
                continue
            event_id = f"flow:{order_id}:{flow_type}:{created_at.isoformat()}"
            self._store_event(
                event_id=event_id,
                source="POLL",
                event_type="order.flow",
                dotb_order_id=order_id,
                created_at=created_at,
                payload={
                    "order_id": order_id,
                    "flow_type": flow_type,
                    "created_at": entry.get("created_at"),
                },
                status=VintedEventStatus.PROCESSED,
            )


    # -- events ---------------------------------------------------------- #
    def _store_event(
        self,
        *,
        event_id: str,
        source: str,
        event_type: str,
        dotb_order_id: str | None,
        created_at: datetime | None,
        payload: Mapping[str, Any],
        status: VintedEventStatus = VintedEventStatus.PENDING,
    ) -> bool:
        """Insert one event unless its ``event_id`` is already stored (``True`` = new)."""
        existing = self.db.scalar(select(VintedEvent.id).where(VintedEvent.event_id == event_id))
        if existing is not None:
            return False
        self.db.add(
            VintedEvent(
                event_id=event_id,
                source=source,
                event_type=event_type,
                dotb_order_id=dotb_order_id,
                created_at=created_at,
                received_at=self.now,
                status=status,
                processed_at=self.now if status is not VintedEventStatus.PENDING else None,
                payload=dict(payload),
            )
        )
        self.db.flush()
        return True

    def sync_events(self, *, since: datetime) -> None:
        """Poll ``GET /events`` from ``since`` and store every unseen event as ``PENDING``."""
        since_text = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        cursor: str | None = None
        pages = 0
        while True:
            page = self.client.list_events(
                types=EVENT_TYPES,
                since=since_text,
                limit=EVENT_PAGE_SIZE,
                cursor=cursor,
            )
            pages += 1
            for event in page.data:
                if not isinstance(event, Mapping):
                    continue
                event_id = str(event.get("id") or "").strip()
                if not event_id:
                    continue
                stored = self._store_event(
                    event_id=event_id,
                    source="POLL",
                    event_type=clean_text(event.get("type"), 64) or "unknown",
                    dotb_order_id=extract_order_id_from_event(event),
                    created_at=parse_datetime(event.get("created_at")),
                    payload=event,
                )
                if stored:
                    self.events_fetched += 1
            self.db.commit()
            if not page.has_more or not page.next_cursor or pages >= MAX_EVENT_PAGES:
                break
            cursor = page.next_cursor


    def process_pending_events(self) -> None:
        """Act on every ``PENDING`` event: refresh its order, or mark it ``IGNORED``."""
        pending = list(
            self.db.scalars(
                select(VintedEvent)
                .where(VintedEvent.status == VintedEventStatus.PENDING)
                .order_by(VintedEvent.id)
            )
        )
        for event in pending:
            event_type = event.event_type or ""
            if not is_order_event(event_type):
                self._ignore_event(event, f"event type {event_type!r} is not handled in Phase 1A")
                self.db.commit()
                continue
            payload = event.payload if isinstance(event.payload, Mapping) else None
            order_id = event.dotb_order_id or extract_order_id_from_event(payload)
            if not order_id:
                self._ignore_event(event, "event payload carries no order id")
                self.db.commit()
                continue
            event.dotb_order_id = order_id
            if self.refreshes_left <= 0:
                # No refresh budget left this run: leave it PENDING for the next sync.
                self.db.commit()
                continue
            self.refreshes_left -= 1
            try:
                order_payload = self.client.get_order(order_id, include=ORDERS_INCLUDE)
                if not isinstance(order_payload, Mapping) or not str(
                    order_payload.get("id") or ""
                ).strip():
                    raise VintedApiError(
                        f"Dotb returned no order for {order_id}.", endpoint=f"/orders/{order_id}"
                    )
                row = self._upsert_order(order_payload)
                self._ingest_flow_events(order_payload, order_id=row.dotb_order_id)
            except Exception as exc:  # noqa: BLE001 - one failed event must not abort the run
                self.db.rollback()
                self._fail_event(event.event_id, str(exc) or exc.__class__.__name__)
                self.db.commit()
                continue
            event.status = VintedEventStatus.PROCESSED
            event.processed_at = self.now
            event.error = None
            event.attempts += 1
            self.events_processed += 1
            self.db.commit()

    def _ignore_event(self, event: VintedEvent, reason: str) -> None:
        event.status = VintedEventStatus.IGNORED
        event.error = reason[:1000]
        event.processed_at = self.now
        self.events_ignored += 1

    def _fail_event(self, event_id: str, message: str) -> None:
        """Re-read the event after a rollback and record the failure (attempts included)."""
        event = self.db.scalar(select(VintedEvent).where(VintedEvent.event_id == event_id))
        if event is not None:
            event.status = VintedEventStatus.FAILED
            event.error = message[:1000]
            event.processed_at = self.now
            event.attempts += 1
        self.events_failed += 1
        self._error(f"event {event_id}: {message}")

    # -- sweep ----------------------------------------------------------- #
    def sweep_delivered_holds(self) -> int:
        """Clear every local ``DELIVERED_HOLD`` whose ``estimated_clear_at`` has passed."""
        result = self.db.execute(
            update(VintedOrder)
            .where(VintedOrder.lifecycle_state == VintedOrderLifecycle.DELIVERED_HOLD)
            .where(VintedOrder.estimated_clear_at.is_not(None))
            .where(VintedOrder.estimated_clear_at <= self.now)
            .values(
                lifecycle_state=VintedOrderLifecycle.CLEARED_AVAILABLE,
                cleared_at=VintedOrder.estimated_clear_at,
            )
        )
        cleared = int(getattr(result, "rowcount", 0) or 0)
        self.db.commit()
        self.db.expire_all()
        self.orders_cleared = cleared
        return cleared

    # -- dispatch (Phase 2B, local only) --------------------------------- #
    def record_dispatch(self) -> int:
        """Derive the Vinted pick list from the mirror after the sweep (0 Dotb calls).

        Every pickable ``(order, SKU)`` becomes one ``dispatch_units`` row on the ``VINTED``
        channel; rows already stamped ``picked_at`` are left alone. A failure is recorded on the
        run row and rolled back rather than failing the sync — the mirror work is already
        committed, and a missing pick row is fixable with ``POST /dispatch/vinted/refresh``.
        """
        try:
            outcome = vinted_dispatch.record_vinted_units(self.db, now=self.now)
            self.db.commit()
        except Exception as exc:  # noqa: BLE001 - a dispatch derivation must never abort the sync
            self.db.rollback()
            self.dispatch_units_recorded = 0
            self._error(f"dispatch: {exc}")
            return 0
        self.dispatch_units_recorded = outcome.written
        return self.dispatch_units_recorded

    # -- invoicing (Phase 1B, local only) -------------------------------- #
    def issue_due_invoices(self) -> int:
        """Issue due invoices and credit notes after the sweep when auto-issue is on (0 calls).

        Off by default and doubly gated (``enabled`` **and** ``auto_issue_on_sync``); the
        same local run also credits invoiced orders that have since been refunded or
        cancelled. A failure is recorded on the run row and rolled back rather than failing
        the sync — the mirror work is already committed.
        """
        try:
            config = vinted_invoicing.load_invoicing_settings(self.db)
            if not (config.enabled and config.auto_issue_on_sync):
                return 0
            outcome = vinted_invoicing.generate_invoices(
                self.db, now=self.now, require_enabled=False
            )
            self.db.commit()
        except Exception as exc:  # noqa: BLE001 - invoicing must never abort the sync
            self.db.rollback()
            self.invoices_issued = 0
            self.credit_notes_issued = 0
            self._error(f"invoicing: {exc}")
            return 0
        self.invoices_issued = len(outcome.invoices)
        self.credit_notes_issued = len(outcome.credit_notes)
        return self.invoices_issued


def _finalize_run(
    db: Session,
    run_id: int,
    *,
    status: SyncRunStatus,
    syncer: _VintedSyncer,
    dotb_calls: int,
    finished_at: datetime,
    extra_errors: list[str] | None = None,
) -> None:
    """Write the terminal run row (its own short transaction) and commit it."""
    run = db.get(VintedSyncRun, run_id)
    if run is None:
        return
    run.status = status
    run.accounts_synced = syncer.accounts_synced
    run.orders_fetched = syncer.orders_fetched
    run.orders_created = syncer.orders_created
    run.orders_upserted = len(syncer._touched_orders)
    run.items_upserted = syncer.items_upserted
    run.items_removed = syncer.items_removed
    run.products_linked = syncer.products_linked
    run.events_fetched = syncer.events_fetched
    run.events_processed = syncer.events_processed
    run.events_ignored = syncer.events_ignored
    run.events_failed = syncer.events_failed
    run.orders_cleared = syncer.orders_cleared
    run.invoices_issued = syncer.invoices_issued
    run.credit_notes_issued = syncer.credit_notes_issued
    run.dotb_calls = max(0, int(dotb_calls))
    errors = [*syncer.errors, *(extra_errors or [])]
    run.errors = errors or None
    run.finished_at = finished_at
    db.commit()


def sync_vinted(
    db: Session,
    client: VintedProvider,
    *,
    settings: Settings,
    triggered_by: SyncTrigger = SyncTrigger.MANUAL,
    lookback_days: int | None = None,
    now: datetime | None = None,
) -> SyncOutcome:
    """Mirror accounts, orders, items and events from Dotb (read-only), then sweep holds.

    Raises :class:`VintedNotConfiguredError` before anything is written when
    ``DOTB_API_TOKEN`` is blank; a top-level Dotb failure is recorded on the run row as
    ``FAILED`` and re-raised. Per-order and per-event failures are collected on the run row
    and make the run ``COMPLETED_WITH_ERRORS`` instead.
    """
    if not settings.dotb_configured:
        raise VintedNotConfiguredError()
    trigger = (
        triggered_by
        if isinstance(triggered_by, SyncTrigger)
        else SyncTrigger(str(triggered_by).strip().upper())
    )
    moment = now or utcnow()
    requested_lookback = (
        int(lookback_days) if lookback_days is not None else int(settings.vinted_sync_lookback_days)
    )
    lookback = max(MIN_LOOKBACK_DAYS, min(requested_lookback, MAX_LOOKBACK_DAYS))
    overlap = max(0, int(settings.vinted_sync_overlap_days))
    window_start = moment - timedelta(days=lookback)
    window_end = moment
    query_start = window_start - timedelta(days=overlap)

    run = VintedSyncRun(
        trigger=trigger,
        status=SyncRunStatus.RUNNING,
        window_start=window_start,
        window_end=window_end,
        started_at=moment,
    )
    db.add(run)
    # Commit the RUNNING row before the first outbound call: SQLite must not hold a write
    # lock open across network I/O.
    db.commit()
    run_id = int(run.id)

    calls_before = client.calls
    syncer = _VintedSyncer(
        db, client, settings=settings, now=moment, query_start=query_start
    )
    try:
        syncer.sync_accounts()
        syncer.sync_orders(from_date=query_start.date().isoformat())
        syncer.sync_events(since=query_start)
        syncer.process_pending_events()
        syncer.sweep_delivered_holds()
        syncer.record_dispatch()
        syncer.issue_due_invoices()
    except Exception as exc:
        db.rollback()
        message = str(exc) or exc.__class__.__name__
        logger.warning("Vinted sync failed: %s", message)
        _finalize_run(
            db,
            run_id,
            status=SyncRunStatus.FAILED,
            syncer=syncer,
            dotb_calls=client.calls - calls_before,
            finished_at=utcnow(),
            extra_errors=[message],
        )
        raise

    finished_at = utcnow()
    status = (
        SyncRunStatus.COMPLETED_WITH_ERRORS if syncer.errors else SyncRunStatus.COMPLETED
    )
    dotb_calls = max(0, client.calls - calls_before)
    _finalize_run(
        db,
        run_id,
        status=status,
        syncer=syncer,
        dotb_calls=dotb_calls,
        finished_at=finished_at,
    )
    logger.info(
        "Vinted sync %s: %d order(s) (%d new), %d item(s), %d event(s), %d cleared, "
        "%d pick row(s), %d invoice(s), %d credit note(s), %d Dotb call(s)",
        status.value,
        syncer.orders_fetched,
        syncer.orders_created,
        syncer.items_upserted,
        syncer.events_fetched,
        syncer.orders_cleared,
        syncer.dispatch_units_recorded,
        syncer.invoices_issued,
        syncer.credit_notes_issued,
        dotb_calls,
    )
    return SyncOutcome(
        run_id=run_id,
        trigger=trigger.value,
        status=status.value,
        window_start=window_start,
        window_end=window_end,
        dotb_calls=dotb_calls,
        accounts_synced=syncer.accounts_synced,
        orders_fetched=syncer.orders_fetched,
        orders_created=syncer.orders_created,
        orders_upserted=len(syncer._touched_orders),
        items_upserted=syncer.items_upserted,
        items_removed=syncer.items_removed,
        products_linked=syncer.products_linked,
        events_fetched=syncer.events_fetched,
        events_processed=syncer.events_processed,
        events_ignored=syncer.events_ignored,
        events_failed=syncer.events_failed,
        orders_cleared=syncer.orders_cleared,
        invoices_issued=syncer.invoices_issued,
        credit_notes_issued=syncer.credit_notes_issued,
        dispatch_units_recorded=syncer.dispatch_units_recorded,
        errors=tuple(syncer.errors),
        started_at=moment,
        finished_at=finished_at,
    )


__all__ = [
    "EVENT_PAGE_SIZE",
    "EVENT_TYPES",
    "LIST_INCLUDE",
    "MAX_EVENT_PAGES",
    "MAX_ORDER_PAGES",
    "ORDER_PAGE_SIZE",
    "SyncOutcome",
    "sync_vinted",
]
