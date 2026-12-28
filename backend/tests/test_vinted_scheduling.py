"""HTTP contract for the Stage 2B paced publish schedule — the first writes that act on Vinted.

Three routes, all behind **both** gates (``VINTED_WRITE_ENABLED`` and
``VINTED_DIRECT_PUBLISH_ENABLED``):

* ``POST /vinted/listings/{id}/schedule`` — one item, one moment (pacer's or explicit);
* ``DELETE /vinted/listings/{id}/schedule`` — off the queue, row lands at ``VINTED_DRAFT``;
* ``POST /vinted/listings/schedule`` — one paced batch, **one** ``POST /items/schedule``.

Every test drives the real app with the fake Dotb behind ``vinted_client_dependency``. The
clock is the real one, so the pacing assertions here are structural (strictly increasing,
inside the local publishing window, never more than ``max_publishes_per_day`` on a local day,
a batch is exactly one Dotb call); ``tests/test_vinted_pacing.py`` pins the exact arithmetic.
The two tests that pass ``now``/``rng`` themselves compare the call against the pacer's plan
slot for slot. Refusals are covered too: what cannot be queued (already live, already queued,
never pushed, too soon), a Dotb refusal (502, the row unchanged, the reason kept), a missing
schedule id (a warning, not a failure) and a shut gate on all three routes.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from app.api.deps import settings_dependency, vinted_client_dependency
from app.db.base import session_scope
from app.db.enums import VintedListingStatus
from app.models.vinted import VintedListing
from app.services.vinted import scheduling
from app.services.vinted.pacing import PacingPolicy, daily_counts, plan_publish_slots

from vinted_factory import (
    ACCOUNT_ID,
    API_PREFIX,
    ITEM_ID,
    FakeDotb,
    make_vinted_client,
    make_vinted_settings,
    seed_product,
)

VINTED = "/api/v1/vinted"
LISTINGS = f"{VINTED}/listings"
SETTINGS = f"{VINTED}/listing-settings"
ITEM_PATH = f"{API_PREFIX}/items"
LONDON = ZoneInfo("Europe/London")

#: Both gates open — what anything with a Vinted footprint needs.
GATES_OPEN: dict[str, Any] = {
    "vinted_write_enabled": True,
    "vinted_direct_publish_enabled": True,
}


@dataclass
class Stage2B:
    """The app wired to a fake Dotb with **both** gates open, one account and one product."""

    client: Any
    fake: FakeDotb
    product_id: int
    settings: Any

    # --- wiring ----------------------------------------------------------- #
    def reconfigure(self, **overrides: Any) -> None:
        """Swap the settings (a closed gate …) and re-wire the overrides."""
        self.settings = make_vinted_settings(**(GATES_OPEN | overrides))
        self._wire()

    def _wire(self) -> None:
        settings = self.settings
        overrides = self.client.app.dependency_overrides
        overrides[settings_dependency] = lambda: settings
        overrides[vinted_client_dependency] = lambda: make_vinted_client(self.fake, settings)

    # --- shortcuts -------------------------------------------------------- #
    def opt_in(self, dotb_account_id: str = ACCOUNT_ID) -> dict[str, Any]:
        response = self.client.put(
            f"{VINTED}/selling-account",
            json={"dotb_account_id": dotb_account_id, "is_selling": True, "is_default": True},
        )
        assert response.status_code == 200, response.text
        return response.json()

    def draft(self, **body: Any) -> dict[str, Any]:
        body.setdefault("product_id", self.product_id)
        response = self.client.post(LISTINGS, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    def pushed(self, **body: Any) -> dict[str, Any]:
        """A draft pushed to Dotb — what a schedule starts from (it needs ``dotb_item_id``)."""
        draft = self.draft(**body)
        response = self.client.post(f"{LISTINGS}/{draft['id']}/push")
        assert response.status_code == 200, response.text
        self.fake.requests.clear()
        return response.json()["listing"]

    def pushed_many(self, count: int) -> list[dict[str, Any]]:
        """``count`` pushed listings, each on its own seeded product (one row per product)."""
        rows: list[dict[str, Any]] = []
        for index in range(1, count + 1):
            product_id = seed_product(f"SKU-010{index}", sequence=100 + index)
            draft = self.draft(
                product_id=product_id,
                title=f"Denim jacket {index}",
                catalog_id=1234,
                status_id=6,
                size_id=3,
            )
            response = self.client.post(f"{LISTINGS}/{draft['id']}/push")
            assert response.status_code == 200, response.text
            rows.append(response.json()["listing"])
        self.fake.requests.clear()
        return rows

    def schedule(self, listing_id: int, **body: Any) -> Any:
        return self.client.post(f"{LISTINGS}/{listing_id}/schedule", json=body)

    def cancel(self, listing_id: int) -> Any:
        return self.client.delete(f"{LISTINGS}/{listing_id}/schedule")

    def bulk(self, listing_ids: list[int], **body: Any) -> Any:
        return self.client.post(
            f"{LISTINGS}/schedule", json={"listing_ids": listing_ids, **body}
        )

    def read(self, listing_id: int) -> dict[str, Any]:
        response = self.client.get(f"{LISTINGS}/{listing_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def set_pacing(self, **changes: Any) -> dict[str, Any]:
        response = self.client.put(SETTINGS, json=changes)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
def stage2b(client) -> Iterator[Stage2B]:
    """One mirrored Vinted account (via a sync) plus a seeding product; **both** gates open."""
    fake = FakeDotb()
    env = Stage2B(
        client=client,
        fake=fake,
        product_id=seed_product("SKU-0001"),
        settings=make_vinted_settings(**GATES_OPEN),
    )
    env._wire()
    try:
        # The mirror sync is the only way an account row appears (a sync never opts it in).
        assert client.post(f"{VINTED}/sync").status_code == 200
        fake.requests.clear()
        yield env
    finally:
        overrides = client.app.dependency_overrides
        overrides.pop(settings_dependency, None)
        overrides.pop(vinted_client_dependency, None)


def _schedule_calls(fake: FakeDotb) -> list[Any]:
    """Every ``*/schedule`` write the fake saw, in the order it saw them."""
    return [record for record in fake.requests if record.path.endswith("/schedule")]


def _error(response: Any) -> dict[str, Any]:
    """The error envelope of a refused request."""
    return response.json()["error"]


def _row(listing_id: int) -> VintedListing:
    with session_scope() as db:
        listing = db.get(VintedListing, listing_id)
        assert listing is not None
        return listing


def _set_status(listing_id: int, status: VintedListingStatus) -> None:
    """Force a row into a status a schedule should refuse (no API path sets these)."""
    with session_scope() as db:
        listing = db.get(VintedListing, listing_id)
        assert listing is not None
        listing.status = status


def _mark_live(listing_id: int, *, vinted_id: int = 987_654_321) -> None:
    """Pretend Dotb imported the item: ``vinted_id`` set, status ``LIVE``."""
    with session_scope() as db:
        listing = db.get(VintedListing, listing_id)
        assert listing is not None
        listing.vinted_id = vinted_id
        listing.status = VintedListingStatus.LIVE
        listing.dotb_item_status = "imported"


# --------------------------------------------------------------------------- #
# one listing: POST /items/{id}/schedule
# --------------------------------------------------------------------------- #
def test_the_route_queues_one_listing_with_one_schedule_call(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dotb_calls"] == 1
    assert body["publish"] is True
    assert body["warnings"] == []
    assert body["schedule_id"] == "sched-0001"

    calls = _schedule_calls(stage2b.fake)
    assert [record.method for record in calls] == ["POST"]
    assert calls[0].path == f"{ITEM_PATH}/{ITEM_ID}/schedule"
    sent = calls[0].json_body()
    assert sent["item_id"] == ITEM_ID
    assert sent["publish"] is True
    # Dotb's documented rule: ISO 8601 **with** an offset.
    planned = datetime.fromisoformat(sent["scheduled_at"])
    assert planned.utcoffset() is not None
    assert datetime.fromisoformat(body["publish_at"]) == planned

    queued = body["listing"]
    assert queued["status"] == "SCHEDULED"
    assert queued["schedule_id"] == "sched-0001"
    assert queued["schedule_status"] == "scheduled"
    assert queued["publish_wanted"] is True
    assert datetime.fromisoformat(queued["publish_at"]) == planned
    assert queued["vinted_id"] is None
    assert queued["last_error"] is None
    # On the queue is not editable any more: only a cancel brings it back off.
    assert queued["editable"] is False
    assert stage2b.fake.schedules[ITEM_ID]["scheduled_at"] == sent["scheduled_at"]


def test_the_planned_moment_is_inside_the_publishing_window(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    before = datetime.now(UTC)

    body = stage2b.schedule(listing["id"]).json()

    planned = datetime.fromisoformat(body["publish_at"])
    local = planned.astimezone(LONDON)
    # min_lead_minutes (5) keeps the moment far enough ahead for Dotb to pick the job up.
    assert planned > before + timedelta(minutes=4)
    assert 8 <= local.hour < 20


def test_publish_false_only_creates_the_vinted_draft(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)

    response = stage2b.schedule(listing["id"], publish=False)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["publish"] is False
    assert body["dotb_calls"] == 1
    sent = _schedule_calls(stage2b.fake)[0].json_body()
    assert sent["publish"] is False
    queued = body["listing"]
    assert queued["status"] == "VINTED_DRAFT"
    assert queued["publish_wanted"] is False
    assert queued["schedule_status"] == "draft"
    assert queued["schedule_id"] == "sched-0001"
    assert queued["editable"] is False


def test_an_explicit_moment_is_used_as_given(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    chosen = (datetime.now(UTC) + timedelta(days=3)).replace(
        hour=3, minute=7, second=0, microsecond=0
    )

    response = stage2b.schedule(listing["id"], publish_at=chosen.isoformat())

    assert response.status_code == 200, response.text
    body = response.json()
    sent = _schedule_calls(stage2b.fake)[0].json_body()
    assert datetime.fromisoformat(sent["scheduled_at"]) == chosen
    assert datetime.fromisoformat(body["publish_at"]) == chosen
    # 03:07 is outside the 8–20 window: the window is advisory for an owner-picked moment.
    assert datetime.fromisoformat(body["publish_at"]).astimezone(LONDON).hour < 8


def test_a_moment_inside_the_lead_time_is_a_422(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    soon = datetime.now(UTC) + timedelta(minutes=1)

    response = stage2b.schedule(listing["id"], publish_at=soon.isoformat())

    assert response.status_code == 422, response.text
    error = _error(response)
    assert error["code"] == "VINTED_ITEM_INVALID"
    assert error["details"]["field"] == "publish_at"
    assert _schedule_calls(stage2b.fake) == []
    assert stage2b.read(listing["id"])["status"] == "PENDING"


def test_a_moment_in_the_past_is_a_422(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    past = datetime.now(UTC) - timedelta(hours=1)

    response = stage2b.schedule(listing["id"], publish_at=past.isoformat())

    assert response.status_code == 422
    assert _error(response)["details"]["field"] == "publish_at"
    assert _schedule_calls(stage2b.fake) == []


def test_a_draft_with_no_dotb_item_cannot_be_scheduled(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    draft = stage2b.draft(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)

    response = stage2b.schedule(draft["id"])

    assert response.status_code == 422, response.text
    error = _error(response)
    assert error["code"] == "VINTED_ITEM_INVALID"
    assert error["details"]["field"] == "dotb_item_id"
    assert _schedule_calls(stage2b.fake) == []
    assert stage2b.read(draft["id"])["status"] == "LOCAL"


def test_a_listing_already_on_the_queue_is_a_409(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    assert stage2b.schedule(listing["id"]).status_code == 200
    stage2b.fake.requests.clear()

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 409, response.text
    error = _error(response)
    assert error["code"] == "VINTED_ITEM_NOT_EDITABLE"
    assert error["details"]["reason"] == "scheduled"
    assert error["details"]["schedule_id"] == "sched-0001"
    assert stage2b.fake.requests == []


def test_a_live_listing_cannot_be_scheduled(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    _mark_live(listing["id"])

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 409, response.text
    error = _error(response)
    assert error["code"] == "VINTED_ITEM_NOT_EDITABLE"
    assert error["details"]["reason"] == "pushed_to_vinted"
    assert _schedule_calls(stage2b.fake) == []


def test_a_listing_in_any_other_status_is_a_409(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    _set_status(listing["id"], VintedListingStatus.ENDED)

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 409, response.text
    error = _error(response)
    assert error["code"] == "VINTED_ITEM_NOT_EDITABLE"
    assert error["details"]["reason"] == "status"
    assert _schedule_calls(stage2b.fake) == []


def test_an_unknown_listing_id_is_a_404(stage2b: Stage2B) -> None:
    stage2b.opt_in()

    response = stage2b.schedule(9_999_999)

    assert response.status_code == 404
    assert _schedule_calls(stage2b.fake) == []


def test_a_dotb_refusal_is_a_502_and_the_row_stays_where_it_was(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    stage2b.fake.fail("POST", f"{ITEM_PATH}/{ITEM_ID}/schedule", status=500, message="Dotb down")

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 502, response.text
    assert _error(response)["code"] == "DOTB_API_ERROR"
    row = stage2b.read(listing["id"])
    assert row["status"] == "PENDING"
    assert row["schedule_id"] is None
    assert row["publish_at"] is None
    assert row["last_error"] is not None
    # The reason survives the failed request: it is committed, not just flushed.
    stored = _row(listing["id"])
    assert stored.last_error is not None
    assert stored.schedule_id is None
    assert stored.publish_at is None
    assert stage2b.fake.schedules == {}


def test_a_missing_schedule_id_warns_instead_of_failing(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    stage2b.fake.omit_schedule_id = True

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schedule_id"] is None
    assert body["warnings"] == ["Dotb did not return a schedule id — cancel by item id."]
    queued = body["listing"]
    # The job exists on Dotb's side, so the row is on the queue even without an id to show.
    assert queued["status"] == "SCHEDULED"
    assert queued["publish_at"] is not None
    assert queued["editable"] is False
    # And it cannot be scheduled a second time: SCHEDULED is not a schedulable status.
    second = stage2b.schedule(listing["id"])
    assert second.status_code == 409
    assert _error(second)["details"]["reason"] == "status"


def test_a_fixed_clock_and_generator_give_the_exact_planned_moment(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    client_ = make_vinted_client(stage2b.fake, stage2b.settings)
    fixed_now = datetime(2026, 12, 28, 10, 2, tzinfo=UTC)

    with session_scope() as db:
        row = db.get(VintedListing, listing["id"])
        assert row is not None
        outcome = scheduling.schedule_publish(
            db,
            row,
            client=client_,
            settings=stage2b.settings,
            now=fixed_now,
            rng=random.Random(7),
        )

    planned = plan_publish_slots(1, now=fixed_now, policy=PacingPolicy(), rng=random.Random(7))
    assert planned[0].isoformat() == "2026-12-28T10:07:00+00:00"
    sent = _schedule_calls(stage2b.fake)[0].json_body()
    assert sent["scheduled_at"] == planned[0].isoformat()
    assert outcome.publish_at == planned[0]
    assert outcome.schedule_id == "sched-0001"
    assert outcome.dotb_calls == 1
    assert outcome.warnings == ()


# --------------------------------------------------------------------------- #
# taking it back off the queue: DELETE /items/{id}/schedule
# --------------------------------------------------------------------------- #
def test_a_cancel_takes_the_listing_off_the_queue(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    assert stage2b.schedule(listing["id"]).status_code == 200
    stage2b.fake.requests.clear()

    response = stage2b.cancel(listing["id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["dotb_calls"] == 1
    assert body["schedule_id"] is None
    assert body["publish_at"] is None
    assert body["publish"] is True
    assert body["warnings"] == []

    calls = _schedule_calls(stage2b.fake)
    assert [record.method for record in calls] == ["DELETE"]
    assert calls[0].path == f"{ITEM_PATH}/{ITEM_ID}/schedule"
    assert stage2b.fake.schedules == {}

    row = body["listing"]
    assert row["status"] == "VINTED_DRAFT"
    assert row["schedule_id"] is None
    assert row["schedule_status"] is None
    assert row["publish_wanted"] is None
    assert row["publish_at"] is None
    assert row["vinted_id"] is None
    # The cancel leaves it on VINTED_DRAFT: no longer a Dotb pending item, so not editable
    # again — only a fresh schedule can move it on.
    assert row["editable"] is False


def test_a_cancel_with_nothing_queued_is_a_409(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)

    response = stage2b.cancel(listing["id"])

    assert response.status_code == 409, response.text
    error = _error(response)
    assert error["code"] == "VINTED_ITEM_NOT_EDITABLE"
    assert error["details"]["reason"] == "not_scheduled"
    assert stage2b.fake.requests == []


def test_a_cancelled_listing_can_be_scheduled_again(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    assert stage2b.schedule(listing["id"]).status_code == 200
    assert stage2b.cancel(listing["id"]).status_code == 200

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 200, response.text
    assert response.json()["schedule_id"] == "sched-0002"


# --------------------------------------------------------------------------- #
# a paced batch: POST /vinted/listings/schedule
# --------------------------------------------------------------------------- #
def test_a_batch_is_one_dotb_call_whatever_the_size(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(3)

    response = stage2b.bulk([row["id"] for row in listings])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scheduled"] == 3
    assert body["publish"] is True
    assert body["dotb_calls"] == 1

    calls = _schedule_calls(stage2b.fake)
    assert len(calls) == 1
    assert calls[0].method == "POST"
    assert calls[0].path == f"{ITEM_PATH}/schedule"
    sent = calls[0].json_body()["items"]
    # One entry per listing, in the order they were asked for, each with its own moment.
    assert [entry["item_id"] for entry in sent] == [row["dotb_item_id"] for row in listings]
    assert all(entry["publish"] is True for entry in sent)

    items = body["items"]
    assert [item["listing"]["id"] for item in items] == [row["id"] for row in listings]
    for entry, item in zip(sent, items, strict=True):
        assert item["listing"]["status"] == "SCHEDULED"
        assert item["listing"]["schedule_id"] == item["schedule_id"]
        assert datetime.fromisoformat(entry["scheduled_at"]) == datetime.fromisoformat(
            item["publish_at"]
        )
    # Three listings, three schedule ids, three separate jobs on Dotb's side.
    assert len({item["schedule_id"] for item in items}) == 3
    assert len(stage2b.fake.schedules) == 3


def test_the_batch_moments_are_paced_apart_inside_the_window(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(4)

    body = stage2b.bulk([row["id"] for row in listings]).json()

    moments = sorted(datetime.fromisoformat(item["publish_at"]) for item in body["items"])
    assert len(set(moments)) == 4
    for earlier, later in zip(moments, moments[1:], strict=False):
        # The seeded spacing is 8–25 minutes: two listings never share a slot.
        assert later - earlier >= timedelta(minutes=8)
    assert all(8 <= moment.astimezone(LONDON).hour < 20 for moment in moments)


def test_no_local_day_carries_more_than_its_cap(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    stage2b.set_pacing(max_publishes_per_day=2)
    listings = stage2b.pushed_many(5)

    body = stage2b.bulk([row["id"] for row in listings]).json()

    assert body["scheduled"] == 5
    per_day = daily_counts(
        [datetime.fromisoformat(item["publish_at"]) for item in body["items"]],
        timezone="Europe/London",
    )
    assert max(per_day.values()) <= 2
    # Five listings at two a day need at least three local days.
    assert len(per_day) >= 3


def test_a_day_already_full_pushes_the_batch_to_the_next_day(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    stage2b.set_pacing(max_publishes_per_day=1)
    listings = stage2b.pushed_many(2)
    assert stage2b.schedule(listings[0]["id"]).status_code == 200
    stage2b.fake.requests.clear()

    body = stage2b.bulk([listings[1]["id"]]).json()

    queued = datetime.fromisoformat(stage2b.read(listings[0]["id"])["publish_at"])
    planned = datetime.fromisoformat(body["items"][0]["publish_at"])
    assert planned.astimezone(LONDON).date() > queued.astimezone(LONDON).date()


def test_a_batch_with_one_unschedulable_listing_queues_nothing(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(2)
    _mark_live(listings[1]["id"])

    response = stage2b.bulk([row["id"] for row in listings])

    assert response.status_code == 409, response.text
    error = _error(response)
    assert error["code"] == "VINTED_ITEM_NOT_EDITABLE"
    assert error["details"]["listing_id"] == listings[1]["id"]
    # Checked before the call: the other listing is untouched as well.
    assert _schedule_calls(stage2b.fake) == []
    assert stage2b.read(listings[0]["id"])["status"] == "PENDING"
    assert stage2b.read(listings[0]["id"])["schedule_id"] is None
    assert stage2b.fake.schedules == {}


def test_a_batch_with_a_listing_that_was_never_pushed_is_a_422(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    draft = stage2b.draft(
        product_id=seed_product("SKU-0102", sequence=102),
        title="Denim jacket 2",
        catalog_id=1234,
        status_id=6,
        size_id=3,
    )
    stage2b.fake.requests.clear()

    response = stage2b.bulk([listing["id"], draft["id"]])

    assert response.status_code == 422, response.text
    assert _error(response)["details"]["listing_id"] == draft["id"]
    assert _schedule_calls(stage2b.fake) == []
    assert stage2b.fake.schedules == {}


def test_a_batch_with_an_unknown_listing_id_is_a_404(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)

    response = stage2b.bulk([listing["id"], 9_999_999])

    assert response.status_code == 404
    assert _schedule_calls(stage2b.fake) == []
    assert stage2b.read(listing["id"])["status"] == "PENDING"


def test_a_batch_of_duplicate_ids_is_refused_before_anything_runs(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)

    response = stage2b.bulk([listing["id"], listing["id"]])

    assert response.status_code == 422
    assert _schedule_calls(stage2b.fake) == []
    assert stage2b.fake.schedules == {}


def test_an_empty_batch_is_refused(stage2b: Stage2B) -> None:
    stage2b.opt_in()

    response = stage2b.bulk([])

    assert response.status_code == 422
    assert stage2b.fake.requests == []


def test_a_batch_with_publish_false_only_creates_vinted_drafts(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(2)

    response = stage2b.bulk([row["id"] for row in listings], publish=False)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["publish"] is False
    assert body["dotb_calls"] == 1
    sent = _schedule_calls(stage2b.fake)[0].json_body()["items"]
    assert [entry["publish"] for entry in sent] == [False, False]
    for item in body["items"]:
        assert item["publish"] is False
        assert item["listing"]["status"] == "VINTED_DRAFT"
        assert item["listing"]["publish_wanted"] is False
        assert item["listing"]["editable"] is False


def test_a_batch_refused_by_dotb_records_the_error_on_every_row(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(2)
    stage2b.fake.fail("POST", f"{ITEM_PATH}/schedule", status=500, message="Dotb down")

    response = stage2b.bulk([row["id"] for row in listings])

    assert response.status_code == 502, response.text
    assert _error(response)["code"] == "DOTB_API_ERROR"
    for row in listings:
        stored = stage2b.read(row["id"])
        assert stored["status"] == "PENDING"
        assert stored["schedule_id"] is None
        assert stored["publish_at"] is None
        assert stored["last_error"] is not None
    assert stage2b.fake.schedules == {}


def test_a_batch_dotb_did_not_confirm_warns_per_item(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(2)
    stage2b.fake.omit_schedule_id = True

    response = stage2b.bulk([row["id"] for row in listings])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scheduled"] == 2
    for item in body["items"]:
        assert item["schedule_id"] is None
        assert item["warnings"] == ["Dotb did not confirm this item — cancel by item id."]
        # No id, but the moment is recorded and the row is on the queue.
        assert item["listing"]["status"] == "SCHEDULED"
        assert item["publish_at"] is not None


def test_a_batch_with_a_fixed_clock_sends_the_pacers_plan(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(3)
    client_ = make_vinted_client(stage2b.fake, stage2b.settings)
    fixed_now = datetime(2026, 12, 28, 10, 2, tzinfo=UTC)

    with session_scope() as db:
        rows = [db.get(VintedListing, row["id"]) for row in listings]
        assert all(row is not None for row in rows)
        outcome = scheduling.schedule_bulk_publish(
            db,
            rows,
            client=client_,
            settings=stage2b.settings,
            now=fixed_now,
            rng=random.Random(11),
        )

    planned = plan_publish_slots(3, now=fixed_now, policy=PacingPolicy(), rng=random.Random(11))
    sent = _schedule_calls(stage2b.fake)[0].json_body()["items"]
    assert [entry["scheduled_at"] for entry in sent] == [slot.isoformat() for slot in planned]
    assert [item.publish_at for item in outcome.items] == planned
    assert outcome.scheduled == 3
    assert outcome.dotb_calls == 1


# --------------------------------------------------------------------------- #
# both gates guard all three routes
# --------------------------------------------------------------------------- #
def test_a_schedule_is_refused_while_the_publish_gate_is_shut(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    stage2b.reconfigure(vinted_direct_publish_enabled=False)

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 409, response.text
    error = _error(response)
    assert error["code"] == "VINTED_WRITE_DISABLED"
    assert error["details"]["gate"] == "publish"
    assert error["details"]["direct_publish_enabled"] is False
    # Refused before the transport was touched: nothing on Dotb, row untouched.
    assert stage2b.fake.requests == []
    stored = stage2b.read(listing["id"])
    assert stored["status"] == "PENDING"
    assert stored["schedule_id"] is None
    assert stored["publish_at"] is None
    # A shut env gate is configuration, not Dotb refusing the listing: no error on the row.
    assert stored["last_error"] is None


def test_a_schedule_is_refused_while_the_write_gate_is_shut(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    stage2b.reconfigure(vinted_write_enabled=False)

    response = stage2b.schedule(listing["id"])

    assert response.status_code == 409, response.text
    assert _error(response)["details"]["write_enabled"] is False
    assert stage2b.fake.requests == []
    stored = stage2b.read(listing["id"])
    assert stored["status"] == "PENDING"
    assert stored["last_error"] is None


def test_a_batch_is_refused_while_the_publish_gate_is_shut(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listings = stage2b.pushed_many(2)
    stage2b.reconfigure(vinted_direct_publish_enabled=False)

    response = stage2b.bulk([row["id"] for row in listings])

    assert response.status_code == 409, response.text
    assert _error(response)["code"] == "VINTED_WRITE_DISABLED"
    assert stage2b.fake.requests == []
    for row in listings:
        stored = stage2b.read(row["id"])
        assert stored["status"] == "PENDING"
        # A shut env gate must not stamp the refusal on every row in the batch.
        assert stored["last_error"] is None


def test_a_cancel_is_refused_while_the_publish_gate_is_shut(stage2b: Stage2B) -> None:
    stage2b.opt_in()
    listing = stage2b.pushed(title="Denim jacket", catalog_id=1234, status_id=6, size_id=3)
    assert stage2b.schedule(listing["id"]).status_code == 200
    stage2b.fake.requests.clear()
    stage2b.reconfigure(vinted_direct_publish_enabled=False)

    response = stage2b.cancel(listing["id"])

    assert response.status_code == 409, response.text
    assert _error(response)["code"] == "VINTED_WRITE_DISABLED"
    assert stage2b.fake.requests == []
    stored = stage2b.read(listing["id"])
    # Still queued: the shut gate refused the cancel, it did not half-apply it.
    assert stored["status"] == "SCHEDULED"
    assert stored["schedule_id"] == "sched-0001"
    assert stored["publish_at"] is not None
    assert stored["last_error"] is None

