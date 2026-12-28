"""Anti-ban pacing: when a batch of Vinted publishes should actually happen.

Dotb's bulk ``POST /items/schedule`` does **no** spacing of its own — the doc says "you choose
the spacing yourself" (Dotb only serialises the publishes per account). Publishing twenty
listings in one minute is exactly the pattern Vinted restricts accounts for, so the spacing is
ours: :func:`plan_publish_slots` is a **pure** function that turns "N items to publish" into N
strictly increasing, timezone-aware moments.

The rules it enforces, all configurable through ``app_settings['vinted.listing']``:

* strictly increasing slots, each gap drawn uniformly from
  ``[publish_spacing_min_minutes, publish_spacing_max_minutes]`` (default 8–25 minutes);
* every slot inside the local publishing window (``publish_window_start_hour`` 8 to
  ``publish_window_end_hour`` 20 in ``publish_timezone`` ``Europe/London``) — a publish that
  would land at 03:00 waits for the window to open;
* at most ``max_publishes_per_day`` (20) slots per local calendar day, counting the slots
  already scheduled;
* the first slot is never sooner than ``min_lead_minutes`` (5) from now — the extension needs
  a moment to pick the job up;
* every returned datetime carries a real UTC offset (the Dotb spec wants an ISO 8601 string
  *with* an offset), which is why the slots are returned in the policy's own timezone.

The randomness is an injected :class:`random.Random`, so a test seeds it and gets exact
slots — the production call passes ``None`` and gets a fresh generator.
"""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: The seeded defaults (mirrors the ``vinted.listing`` settings document, migration 0026).
DEFAULT_SPACING_MIN_MINUTES = 8
DEFAULT_SPACING_MAX_MINUTES = 25
DEFAULT_WINDOW_START_HOUR = 8
DEFAULT_WINDOW_END_HOUR = 20
DEFAULT_TIMEZONE = "Europe/London"
DEFAULT_MAX_PER_DAY = 20
DEFAULT_MIN_LEAD_MINUTES = 5


def _as_int(raw: Any, default: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value


@dataclass(frozen=True, slots=True)
class PacingPolicy:
    """The pacing knobs (defaults are the seeded ``vinted.listing`` values)."""

    spacing_min_minutes: int = DEFAULT_SPACING_MIN_MINUTES
    spacing_max_minutes: int = DEFAULT_SPACING_MAX_MINUTES
    window_start_hour: int = DEFAULT_WINDOW_START_HOUR
    window_end_hour: int = DEFAULT_WINDOW_END_HOUR
    timezone: str = DEFAULT_TIMEZONE
    max_per_day: int = DEFAULT_MAX_PER_DAY
    min_lead_minutes: int = DEFAULT_MIN_LEAD_MINUTES

    @classmethod
    def from_settings(cls, raw: Mapping[str, Any] | None) -> PacingPolicy:
        """Build a policy from the stored ``vinted.listing`` document (missing keys default)."""
        stored = raw if isinstance(raw, Mapping) else {}
        return cls(
            spacing_min_minutes=_as_int(
                stored.get("publish_spacing_min_minutes"), DEFAULT_SPACING_MIN_MINUTES
            ),
            spacing_max_minutes=_as_int(
                stored.get("publish_spacing_max_minutes"), DEFAULT_SPACING_MAX_MINUTES
            ),
            window_start_hour=_as_int(
                stored.get("publish_window_start_hour"), DEFAULT_WINDOW_START_HOUR
            ),
            window_end_hour=_as_int(
                stored.get("publish_window_end_hour"), DEFAULT_WINDOW_END_HOUR
            ),
            timezone=str(stored.get("publish_timezone") or DEFAULT_TIMEZONE),
            max_per_day=_as_int(stored.get("max_publishes_per_day"), DEFAULT_MAX_PER_DAY),
            min_lead_minutes=_as_int(
                stored.get("min_lead_minutes"), DEFAULT_MIN_LEAD_MINUTES
            ),
        )

    def validate(self) -> ZoneInfo:
        """Check the knobs and return the zone (raises ``ValueError`` on a bad setting)."""
        if self.spacing_min_minutes <= 0:
            raise ValueError("publish_spacing_min_minutes must be greater than zero")
        if self.spacing_max_minutes < self.spacing_min_minutes:
            raise ValueError("publish_spacing_max_minutes must not be below the minimum")
        if not (0 <= self.window_start_hour < 24) or not (0 <= self.window_end_hour <= 24):
            raise ValueError("the publishing window hours must be within 0–24")
        if self.window_end_hour <= self.window_start_hour:
            raise ValueError("the publishing window must end after it starts")
        if self.max_per_day < 1:
            raise ValueError("max_publishes_per_day must be at least 1")
        if self.min_lead_minutes < 0:
            raise ValueError("min_lead_minutes must not be negative")
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:  # pragma: no cover - bad config
            raise ValueError(f"unknown publish_timezone {self.timezone!r}") from exc


def _window_open(day: date, hour: int, tz: ZoneInfo) -> datetime:
    """The moment the publishing window opens on ``day`` (timezone-aware).

    ``hour`` may be ``24`` (a window that closes at midnight, which the settings allow): that
    boundary is midnight at the *start* of the next local day, not a 24th hour.
    """
    if hour >= 24:
        return datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
    return datetime.combine(day, time(hour=hour), tzinfo=tz)


def _next_window_start(moment: datetime, policy: PacingPolicy, tz: ZoneInfo) -> datetime:
    """The first allowed moment at or after ``moment`` (same day, or the next window)."""
    local = moment.astimezone(tz)
    today_open = _window_open(local.date(), policy.window_start_hour, tz)
    today_close = _window_open(local.date(), policy.window_end_hour, tz)
    if local < today_open:
        return today_open
    if local >= today_close:
        return _window_open(local.date() + timedelta(days=1), policy.window_start_hour, tz)
    return local


def plan_publish_slots(
    count: int,
    *,
    now: datetime,
    policy: PacingPolicy | None = None,
    already: Iterable[datetime] = (),
    rng: random.Random | None = None,
) -> list[datetime]:
    """Plan ``count`` publish moments, strictly increasing, paced and inside the window.

    ``now`` must be timezone-aware (a naive datetime is read as UTC). ``already`` are the
    moments already scheduled, counted against each local day's cap. The returned datetimes
    are timezone-aware in ``policy.timezone``, so ``isoformat()`` carries a real offset.
    """
    resolved = policy or PacingPolicy()
    tz = resolved.validate()
    if count <= 0:
        return []
    if now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    generator = rng or random.Random()

    used: Counter[date] = Counter()
    for moment in already:
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=tz)
        used[moment.astimezone(tz).date()] += 1

    earliest = now + timedelta(minutes=resolved.min_lead_minutes)
    cursor = earliest.astimezone(tz)
    slots: list[datetime] = []
    # A generous guard: each item needs at most one day-skip plus one gap.
    for _ in range(count):
        candidate = _next_window_start(cursor, resolved, tz)
        while used[candidate.date()] >= resolved.max_per_day:
            candidate = _window_open(
                candidate.date() + timedelta(days=1), resolved.window_start_hour, tz
            )
        slots.append(candidate)
        used[candidate.date()] += 1
        gap_minutes = generator.randint(
            resolved.spacing_min_minutes, resolved.spacing_max_minutes
        )
        cursor = candidate + timedelta(minutes=gap_minutes)
    return slots


def plan_slot_isoformats(
    count: int,
    *,
    now: datetime,
    policy: PacingPolicy | None = None,
    already: Iterable[datetime] = (),
    rng: random.Random | None = None,
) -> list[str]:
    """The same plan as ISO 8601 strings (the exact ``scheduled_at`` values Dotb wants)."""
    return [
        slot.isoformat()
        for slot in plan_publish_slots(
            count, now=now, policy=policy, already=already, rng=rng
        )
    ]


def daily_counts(
    moments: Sequence[datetime], *, timezone: str = DEFAULT_TIMEZONE
) -> dict[str, int]:
    """How many moments fall on each local calendar day (``{"2026-12-28": 3}``)."""
    try:
        tz = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):  # pragma: no cover - bad config
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    counts: Counter[str] = Counter()
    for moment in moments:
        aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=tz)
        counts[aware.astimezone(tz).date().isoformat()] += 1
    return dict(counts)


__all__ = [
    "DEFAULT_MAX_PER_DAY",
    "DEFAULT_MIN_LEAD_MINUTES",
    "DEFAULT_SPACING_MAX_MINUTES",
    "DEFAULT_SPACING_MIN_MINUTES",
    "DEFAULT_TIMEZONE",
    "DEFAULT_WINDOW_END_HOUR",
    "DEFAULT_WINDOW_START_HOUR",
    "PacingPolicy",
    "daily_counts",
    "plan_publish_slots",
    "plan_slot_isoformats",
]
