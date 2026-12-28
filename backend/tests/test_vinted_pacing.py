"""The pacing rules: every ``scheduled_at`` a schedule sends comes from here.

``plan_publish_slots`` is pure — a seeded :class:`random.Random` makes the gaps exact, so these
tests assert the four anti-ban rules directly: strictly increasing slots, a uniform gap inside
``[min, max]``, the local publishing window, the per-local-day cap (counting what is already
queued) and the ``min_lead_minutes`` lead on the first slot.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from app.services.vinted.pacing import (
    DEFAULT_MAX_PER_DAY,
    DEFAULT_MIN_LEAD_MINUTES,
    DEFAULT_SPACING_MAX_MINUTES,
    DEFAULT_SPACING_MIN_MINUTES,
    DEFAULT_TIMEZONE,
    DEFAULT_WINDOW_END_HOUR,
    DEFAULT_WINDOW_START_HOUR,
    PacingPolicy,
    daily_counts,
    plan_publish_slots,
    plan_slot_isoformats,
)

LONDON = ZoneInfo(DEFAULT_TIMEZONE)


def _now(day: str = "2026-12-28", hour: int = 9, minute: int = 0) -> datetime:
    """An aware London moment on ``day`` (winter: London is UTC+0)."""
    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}:00").replace(tzinfo=LONDON)


def _gaps(slots: list[datetime]) -> list[float]:
    return [
        (later - earlier).total_seconds() / 60
        for earlier, later in zip(slots, slots[1:], strict=False)
    ]


# --------------------------------------------------------------------------- #
# spacing, ordering and the window
# --------------------------------------------------------------------------- #
def test_slots_are_strictly_increasing_with_a_gap_inside_the_range() -> None:
    slots = plan_publish_slots(6, now=_now(), rng=random.Random(2026))

    assert len(slots) == 6
    assert all(later > earlier for earlier, later in zip(slots, slots[1:], strict=False))
    for gap in _gaps(slots):
        assert DEFAULT_SPACING_MIN_MINUTES <= gap <= DEFAULT_SPACING_MAX_MINUTES
    for slot in slots:
        assert slot.tzinfo is not None
        assert (slot.hour, slot.minute) >= (DEFAULT_WINDOW_START_HOUR, 0)
        assert slot.hour < DEFAULT_WINDOW_END_HOUR
        assert slot.date().isoformat() == "2026-12-28"


def test_a_seeded_generator_gives_exact_slots() -> None:
    policy = PacingPolicy(spacing_min_minutes=10, spacing_max_minutes=20, min_lead_minutes=5)
    slots = plan_publish_slots(4, now=_now(hour=10), policy=policy, rng=random.Random(7))

    # The gaps are the seeded draws: the first slot is now + lead, then one draw per gap.
    draws = random.Random(7)
    expected = datetime.fromisoformat("2026-12-28T10:05:00").replace(tzinfo=LONDON)
    expected_slots = [expected]
    for _ in range(3):
        expected = expected + timedelta(minutes=draws.randint(10, 20))
        expected_slots.append(expected)

    assert slots == expected_slots


def test_the_same_seed_replays_the_same_plan_and_another_seed_does_not() -> None:
    first = plan_publish_slots(5, now=_now(), rng=random.Random(11))
    again = plan_publish_slots(5, now=_now(), rng=random.Random(11))
    other = plan_publish_slots(5, now=_now(), rng=random.Random(12))

    assert first == again
    assert first != other


def test_nothing_planned_for_zero_or_a_negative_count() -> None:
    assert plan_publish_slots(0, now=_now()) == []
    assert plan_publish_slots(-3, now=_now()) == []


def test_the_first_slot_is_at_least_the_lead_time_away() -> None:
    policy = PacingPolicy(min_lead_minutes=45, spacing_min_minutes=8, spacing_max_minutes=8)
    slots = plan_publish_slots(1, now=_now(hour=9), policy=policy, rng=random.Random(1))

    assert slots[0] == _now(hour=9, minute=45)
    assert DEFAULT_MIN_LEAD_MINUTES < policy.min_lead_minutes


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # 03:00 is before the window opens: the first slot waits for 08:00 the same day.
        (_now(hour=3), _now(hour=DEFAULT_WINDOW_START_HOUR)),
        # 21:00 is after it closed: the first slot is 08:00 tomorrow.
        (_now(hour=21), _now(day="2026-12-29", hour=DEFAULT_WINDOW_START_HOUR)),
    ],
)
def test_a_moment_outside_the_window_waits_for_the_next_opening(
    now: datetime, expected: datetime
) -> None:
    policy = PacingPolicy(min_lead_minutes=0)
    slots = plan_publish_slots(1, now=now, policy=policy, rng=random.Random(1))

    assert slots == [expected]


def test_a_gap_that_would_cross_the_window_close_rolls_to_the_next_day() -> None:
    policy = PacingPolicy(spacing_min_minutes=60, spacing_max_minutes=60, min_lead_minutes=0)
    slots = plan_publish_slots(2, now=_now(hour=19, minute=30), policy=policy)

    assert slots == [_now(hour=19, minute=30), _now(day="2026-12-29", hour=8)]


def test_a_window_that_closes_at_midnight_runs_round_the_clock() -> None:
    policy = PacingPolicy(
        window_start_hour=0,
        window_end_hour=24,
        min_lead_minutes=0,
        spacing_min_minutes=8,
        spacing_max_minutes=8,
    )

    slots = plan_publish_slots(2, now=_now(hour=23, minute=30), policy=policy)

    # 23:30 is inside a 00:00–24:00 window: no waiting for tomorrow's opening.
    assert slots == [_now(hour=23, minute=30), _now(hour=23, minute=38)]


def test_a_naive_now_is_read_in_the_policy_timezone() -> None:
    naive = datetime.fromisoformat("2026-12-28T09:00:00")
    aware = plan_publish_slots(1, now=_now(), rng=random.Random(3))
    from_naive = plan_publish_slots(1, now=naive, rng=random.Random(3))

    assert from_naive == aware


# --------------------------------------------------------------------------- #
# the per-day cap, counting what is already queued
# --------------------------------------------------------------------------- #
def test_the_daily_cap_counts_the_moments_already_queued() -> None:
    policy = PacingPolicy(max_per_day=2, min_lead_minutes=0)
    already = [_now(hour=9, minute=0), _now(hour=9, minute=30)]

    slots = plan_publish_slots(
        2, now=_now(hour=10), policy=policy, already=already, rng=random.Random(5)
    )

    # Today is full, so both slots land tomorrow (and stay under tomorrow's cap).
    assert [slot.date().isoformat() for slot in slots] == ["2026-12-29", "2026-12-29"]
    assert slots[0].hour == DEFAULT_WINDOW_START_HOUR


def test_a_partly_full_day_still_takes_a_slot_before_rolling_over() -> None:
    policy = PacingPolicy(max_per_day=2, min_lead_minutes=0, spacing_max_minutes=8)
    already = [_now(hour=9, minute=0)]

    slots = plan_publish_slots(
        2, now=_now(hour=10), policy=policy, already=already, rng=random.Random(5)
    )

    assert slots[0].date().isoformat() == "2026-12-28"
    assert slots[1].date().isoformat() == "2026-12-29"
    assert slots[1].hour == DEFAULT_WINDOW_START_HOUR


def test_a_long_batch_rolls_one_day_at_a_time_never_past_the_cap() -> None:
    policy = PacingPolicy(max_per_day=1, min_lead_minutes=0)

    slots = plan_publish_slots(3, now=_now(hour=10), policy=policy, rng=random.Random(9))

    assert [slot.date().isoformat() for slot in slots] == [
        "2026-12-28",
        "2026-12-29",
        "2026-12-30",
    ]
    assert daily_counts(slots) == {"2026-12-28": 1, "2026-12-29": 1, "2026-12-30": 1}


def test_the_cap_counts_a_queued_moment_by_its_local_day_not_its_utc_day() -> None:
    policy = PacingPolicy(max_per_day=1, min_lead_minutes=0)
    # 23:30 UTC on 28 December is 23:30 in London — the same local day.
    already = [datetime(2026, 12, 28, 23, 30, tzinfo=UTC)]
    slots = plan_publish_slots(
        1, now=_now(hour=10), policy=policy, already=already, rng=random.Random(4)
    )

    assert slots[0].date().isoformat() == "2026-12-29"


def test_the_default_policy_caps_a_day_at_twenty() -> None:
    policy = PacingPolicy(spacing_min_minutes=1, spacing_max_minutes=1, min_lead_minutes=0)

    slots = plan_publish_slots(25, now=_now(hour=8), policy=policy)

    counts = daily_counts(slots)
    assert DEFAULT_MAX_PER_DAY == 20
    assert counts["2026-12-28"] == DEFAULT_MAX_PER_DAY
    assert counts["2026-12-29"] == 5
    assert max(counts.values()) <= DEFAULT_MAX_PER_DAY


# --------------------------------------------------------------------------- #
# the offsets Dotb insists on
# --------------------------------------------------------------------------- #
def test_winter_slots_carry_the_london_offset() -> None:
    policy = PacingPolicy(min_lead_minutes=0, spacing_min_minutes=8, spacing_max_minutes=8)

    slots = plan_publish_slots(2, now=_now(day="2026-12-28", hour=9), policy=policy)

    assert [slot.isoformat() for slot in slots] == [
        "2026-12-28T09:00:00+00:00",
        "2026-12-28T09:08:00+00:00",
    ]


def test_summer_slots_carry_the_bst_offset() -> None:
    policy = PacingPolicy(min_lead_minutes=0, spacing_min_minutes=8, spacing_max_minutes=8)
    now = datetime(2026, 7, 1, 8, 0, tzinfo=UTC)

    slots = plan_publish_slots(1, now=now, policy=policy)

    # 08:00 UTC is 09:00 in London in July: the slot reads as local, with +01:00.
    assert slots[0].isoformat() == "2026-07-01T09:00:00+01:00"


def test_the_isoformats_are_what_dotb_accepts() -> None:
    strings = plan_slot_isoformats(3, now=_now(), rng=random.Random(2))

    assert len(strings) == 3
    for text in strings:
        moment = datetime.fromisoformat(text)
        assert moment.tzinfo is not None
        assert moment.utcoffset() is not None
    assert strings == sorted(strings)


# --------------------------------------------------------------------------- #
# the policy document and the invalid knobs
# --------------------------------------------------------------------------- #
def test_the_policy_defaults_match_the_seeded_settings() -> None:
    policy = PacingPolicy.from_settings({})

    assert policy == PacingPolicy()
    assert policy.spacing_min_minutes == DEFAULT_SPACING_MIN_MINUTES == 8
    assert policy.spacing_max_minutes == DEFAULT_SPACING_MAX_MINUTES == 25
    assert policy.window_start_hour == DEFAULT_WINDOW_START_HOUR == 8
    assert policy.window_end_hour == DEFAULT_WINDOW_END_HOUR == 20
    assert policy.timezone == DEFAULT_TIMEZONE == "Europe/London"
    assert policy.max_per_day == DEFAULT_MAX_PER_DAY == 20
    assert policy.min_lead_minutes == DEFAULT_MIN_LEAD_MINUTES == 5


def test_the_policy_reads_the_stored_document_as_integers() -> None:
    policy = PacingPolicy.from_settings(
        {
            "publish_spacing_min_minutes": "12",
            "publish_spacing_max_minutes": 30,
            "publish_window_start_hour": "7",
            "publish_window_end_hour": "22",
            "publish_timezone": "Europe/Paris",
            "max_publishes_per_day": "5",
            "min_lead_minutes": "15",
        }
    )

    assert policy == PacingPolicy(
        spacing_min_minutes=12,
        spacing_max_minutes=30,
        window_start_hour=7,
        window_end_hour=22,
        timezone="Europe/Paris",
        max_per_day=5,
        min_lead_minutes=15,
    )
    assert policy.validate() == ZoneInfo("Europe/Paris")


def test_a_junk_knob_falls_back_to_its_default() -> None:
    policy = PacingPolicy.from_settings(
        {"max_publishes_per_day": "plenty", "publish_timezone": ""}
    )

    assert policy.max_per_day == DEFAULT_MAX_PER_DAY
    assert policy.timezone == DEFAULT_TIMEZONE


@pytest.mark.parametrize(
    "policy",
    [
        PacingPolicy(spacing_min_minutes=0),
        PacingPolicy(spacing_min_minutes=20, spacing_max_minutes=10),
        PacingPolicy(window_start_hour=24),
        PacingPolicy(window_end_hour=8, window_start_hour=8),
        PacingPolicy(max_per_day=0),
        PacingPolicy(min_lead_minutes=-1),
        PacingPolicy(timezone="Mars/Olympus_Mons"),
    ],
)
def test_an_unusable_policy_raises_a_value_error(policy: PacingPolicy) -> None:
    with pytest.raises(ValueError):
        policy.validate()


def test_planning_with_an_unusable_policy_refuses() -> None:
    with pytest.raises(ValueError):
        plan_publish_slots(1, now=_now(), policy=PacingPolicy(max_per_day=0))


# --------------------------------------------------------------------------- #
# daily_counts
# --------------------------------------------------------------------------- #
def test_daily_counts_groups_by_the_local_day() -> None:
    moments = [
        datetime(2026, 12, 28, 9, 0, tzinfo=UTC),
        datetime(2026, 12, 28, 23, 30, tzinfo=UTC),
        # 23:30 UTC in July is 00:30 the next day in London.
        datetime(2026, 7, 1, 23, 30, tzinfo=UTC),
        datetime.fromisoformat("2026-07-02T08:00:00+01:00"),
    ]

    assert daily_counts(moments) == {"2026-12-28": 2, "2026-07-02": 2}


def test_daily_counts_reads_a_naive_moment_in_the_given_zone() -> None:
    moments = [datetime(2026, 12, 28, 9, 0)]

    assert daily_counts(moments) == {"2026-12-28": 1}
