"""What to fetch, and how the response becomes bronze rows.

Declarative on purpose: the fetch plan is data, so `vitals sync --dry-run` can print
exactly which calls a run would make (and how many) without touching Garmin, and a
future endpoint is one row here rather than another branch in the sync loop.

The economics this encodes: **range endpoints, not per-day loops.** A year of resting
heart rate is one request through `get_rhr_daily(start, end)` and 365 through
`get_rhr_day(day)`. Backfill uses only range endpoints; the handful of genuinely
per-day endpoints run for recent days alone, where they are cheap.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from enum import Enum
from typing import Any

# Keys Garmin uses for "the day this record is about", in the order worth trying.
# Only ever used to *split* a range response into per-day rows; the day a per-day
# endpoint was asked for is the day we file it under, no guessing involved.
DATE_KEYS: tuple[str, ...] = (
    "calendarDate",
    "calendar_date",
    "date",
    "statisticsStartDate",
    "startDate",
    "wellnessStartDate",
)


# Chunk long backfills ourselves rather than handing Garmin a decade in one call.
# Two reasons: several endpoints reject spans beyond about a year, and the library
# chunks some of them *internally* — turning one call into a hundred requests the
# governor never sees, at whatever rate the library feels like. Our chunk is one
# governed, jittered request.
DEFAULT_SPAN_DAYS = 365
# Garmin's documented per-request limit on these two.
SLEEP_STEPS_SPAN_DAYS = 28


class Kind(Enum):
    """How the method is called."""

    RANGE = "range"  # method(start, end)
    DAY = "day"  # method(day)
    WEEKLY = "weekly"  # method(end, weeks=N)
    NO_ARGS = "no_args"  # method()


@dataclass(frozen=True, slots=True)
class Endpoint:
    name: str
    method: str
    kind: Kind
    # Garmin's own per-request span limit. None means "one request covers any span":
    # the library either chunks internally or the endpoint genuinely accepts a year.
    max_span_days: int | None = None
    in_backfill: bool = True
    in_incremental: bool = True
    # Per-day endpoints worth running for the last N days rather than only today,
    # because Garmin revises them retroactively.
    recent_days: int = 1
    # Extra keyword arguments the method needs on every call. `get_race_predictions`
    # is the reason this exists: it accepts either no parameters or all three, and
    # handing it a range without `_type` raises a plain ValueError.
    kwargs: tuple[tuple[str, Any], ...] = ()
    # Requests the library really makes for one call, so the governor charges for all.
    cost: int = 1
    # Data that not every watch or account has. Garmin refusing it is normal, so a
    # failure is recorded against the day and never makes the whole run "partial".
    optional: bool = False
    # Several entries can share a day, so a day is stored as the list of them — the
    # same shape the per-day version of the endpoint returns.
    group_days: bool = False
    # Never split into days, because the parts only mean something together.
    whole: bool = False
    # Parameter names for the window, where the method will not take it by position.
    window_names: tuple[str, str] | None = None
    note: str = ""


# Range endpoints: the backbone of both backfill and the daily trailing window.
RANGE_ENDPOINTS: tuple[Endpoint, ...] = (
    Endpoint(
        "rhr_daily",
        "get_rhr_daily",
        Kind.RANGE,
        DEFAULT_SPAN_DAYS,
        note="wellness-stats, ~1 year per request",
    ),
    Endpoint("calories_daily", "get_calories_daily", Kind.RANGE, DEFAULT_SPAN_DAYS),
    Endpoint(
        "sleep_daily",
        "get_sleep_daily",
        Kind.RANGE,
        SLEEP_STEPS_SPAN_DAYS,
        note="Garmin caps this endpoint at 28 days",
    ),
    Endpoint(
        "daily_steps",
        "get_daily_steps",
        Kind.RANGE,
        SLEEP_STEPS_SPAN_DAYS,
        note="Garmin caps this endpoint at 28 days",
    ),
    Endpoint("hrv_range", "get_hrv_data_range", Kind.RANGE, DEFAULT_SPAN_DAYS),
    Endpoint(
        "body_battery",
        "get_body_battery",
        Kind.RANGE,
        SLEEP_STEPS_SPAN_DAYS,
        note="same wellness cap as sleep and steps; a year returns HTTP 400",
    ),
    Endpoint("max_metrics", "get_max_metrics_range", Kind.RANGE, DEFAULT_SPAN_DAYS, note="VO2max"),
    Endpoint("hill_score", "get_hill_score", Kind.RANGE, DEFAULT_SPAN_DAYS),
    Endpoint("endurance_score", "get_endurance_score", Kind.RANGE, DEFAULT_SPAN_DAYS),
    Endpoint(
        "race_predictions",
        "get_race_predictions",
        Kind.RANGE,
        DEFAULT_SPAN_DAYS,
        # All three or none: a start and end without `_type` is a ValueError, not a
        # Garmin error, so it used to escape the connector and kill the whole run.
        kwargs=(("_type", "daily"),),
    ),
    Endpoint("body_composition", "get_body_composition", Kind.RANGE, DEFAULT_SPAN_DAYS),
    Endpoint(
        "weekly_intensity_minutes", "get_weekly_intensity_minutes", Kind.RANGE, DEFAULT_SPAN_DAYS
    ),
    # Running threshold heart rate, pace and power. Three requests inside one call.
    Endpoint(
        "lactate_threshold",
        "get_lactate_threshold",
        Kind.RANGE,
        DEFAULT_SPAN_DAYS,
        kwargs=(("latest", False),),
        cost=3,
        optional=True,
        whole=True,
        window_names=("start_date", "end_date"),
    ),
    # weeks= is capped at 52 per request, so the chunk is a year minus a day.
    Endpoint("weekly_stress", "get_weekly_stress", Kind.WEEKLY, 364),
)

# No range variant exists, so these run for recent days only. Fetching years of them
# would cost one request per endpoint per day — thousands, for data the range
# endpoints largely already cover.
DAILY_ENDPOINTS: tuple[Endpoint, ...] = (
    Endpoint("training_readiness", "get_training_readiness", Kind.DAY, in_backfill=False),
    Endpoint("training_status", "get_training_status", Kind.DAY, in_backfill=False),
    # Detailed stages, beyond the summary in sleep_daily. Revised retroactively.
    Endpoint("sleep_detail", "get_sleep_data", Kind.DAY, in_backfill=False, recent_days=3),
    Endpoint("all_day_stress", "get_all_day_stress", Kind.DAY, in_backfill=False, recent_days=2),
    Endpoint("spo2", "get_spo2_data", Kind.DAY, in_backfill=False, recent_days=2),
    Endpoint("respiration", "get_respiration_data", Kind.DAY, in_backfill=False, recent_days=2),
    Endpoint("user_summary", "get_user_summary", Kind.DAY, in_backfill=False, recent_days=2),
    Endpoint(
        "body_battery_events", "get_body_battery_events", Kind.DAY, in_backfill=False, recent_days=2
    ),
    # Garmin's own strength estimates, one entry per exercise it has seen enough of.
    Endpoint("one_rep_max", "get_one_rep_max", Kind.DAY, in_backfill=False, optional=True),
)

# The state of the account right now, stored undated: bronze keeps a new version only
# when the answer changes, which makes the history of these a by-product.
SNAPSHOT_ENDPOINTS: tuple[Endpoint, ...] = (
    Endpoint(
        "personal_records",
        "get_personal_record",
        Kind.NO_ARGS,
        in_backfill=False,
        kwargs=(("include_history", True),),
        optional=True,
    ),
)

# What is planned, from Garmin's calendar and from its own coach. Both are questions put
# to Garmin's query gateway, so what is asked is built with the dates (plan.py). Stored
# undated, like a snapshot, and read back by `vitals.training`: nothing goes into silver.
PLANNED_WORKOUTS = Endpoint(
    "planned_workouts",
    "query_garmin_graphql",
    Kind.NO_ARGS,
    in_backfill=False,
    optional=True,
    note="workouts on the Garmin calendar, a training plan's included",
)
COACH_WEEK = Endpoint(
    "coach_week",
    "query_garmin_graphql",
    Kind.NO_ARGS,
    in_backfill=False,
    optional=True,
    note="this week of an active Garmin Coach plan, rest days included",
)

# How the past is filled in for data the daily run asks about one day at a time.
# Readiness has a range version; it is used here rather than daily because the per-day
# call is the one with a track record, and this one only has to work eventually.
HISTORY_RANGE: dict[str, Endpoint] = {
    "training_readiness": Endpoint(
        "training_readiness",
        "get_training_readiness_range",
        Kind.RANGE,
        SLEEP_STEPS_SPAN_DAYS,
        optional=True,
        group_days=True,
    ),
}


@dataclass(frozen=True, slots=True)
class ActivityDetail:
    """Fetched once per activity, keyed by activity id rather than by date."""

    name: str
    method: str
    # Garmin's activity type keys this applies to; None means every activity.
    types: frozenset[str] | None = None
    optional: bool = False

    def applies_to(self, activity_type: str | None) -> bool:
        return self.types is None or activity_type in self.types


STRENGTH_TYPES = frozenset({"strength_training", "hiit"})

ACTIVITY_DETAIL: tuple[ActivityDetail, ...] = (
    ActivityDetail("activity", "get_activity"),
    ActivityDetail("activity_details", "get_activity_details"),
    ActivityDetail("activity_splits", "get_activity_splits"),
    ActivityDetail("activity_hr_zones", "get_activity_hr_in_timezones", optional=True),
    ActivityDetail(
        "activity_exercise_sets",
        "get_activity_exercise_sets",
        types=STRENGTH_TYPES,
        optional=True,
    ),
)
ACTIVITY_ENDPOINTS: tuple[str, ...] = tuple(d.name for d in ACTIVITY_DETAIL)

ALL_ENDPOINTS: tuple[Endpoint, ...] = RANGE_ENDPOINTS + DAILY_ENDPOINTS + SNAPSHOT_ENDPOINTS
BY_NAME: dict[str, Endpoint] = {e.name: e for e in ALL_ENDPOINTS}


def chunks(start: date, end: date, span_days: int | None) -> Iterator[tuple[date, date]]:
    """Split an inclusive window into request-sized pieces."""
    if start > end:
        return
    if span_days is None:
        yield start, end
        return
    cursor = start
    while cursor <= end:
        chunk_end = min(cursor + timedelta(days=span_days - 1), end)
        yield cursor, chunk_end
        cursor = chunk_end + timedelta(days=1)


def derive_date(item: Any, keys: tuple[str, ...] = DATE_KEYS) -> date | None:
    """Best-effort calendar date for one item of a range response."""
    if not isinstance(item, dict):
        return None
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and len(value) >= 10:
            try:
                return date.fromisoformat(value[:10])
            except ValueError:
                continue
    return None


def split_dated(payload: Any) -> list[tuple[date, Any]] | None:
    """Split a range response into (day, item) pairs, or None if it does not split.

    Two shapes are handled: a plain list of dated records, and a container dict holding
    one such list (`{"hrvSummaries": [...]}`). Anything else is stored whole — bronze is
    verbatim provider JSON, so an unrecognised shape loses nothing; phase 3's
    normalizers are where a payload is finally interpreted.
    """
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        candidates = [v for v in payload.values() if isinstance(v, list) and v]
        if len(candidates) != 1:
            return None
        items = candidates[0]
    else:
        return None

    if not items:
        return None

    pairs: list[tuple[date, Any]] = []
    for item in items:
        day = derive_date(item)
        if day is None:
            # All or nothing: a half-split response would file some days correctly and
            # silently bury the rest inside a blob.
            return None
        pairs.append((day, item))
    return pairs


def dates_inside(payload: Any, depth: int = 0) -> set[date]:
    """Every day mentioned in a response that was stored whole.

    Some endpoints wrap their days in a summary envelope under a name that differs per
    endpoint. Which days had data is still answerable without knowing the name.
    """
    found: set[date] = set()
    if depth > 4:
        return found
    if isinstance(payload, dict):
        # Biometric history names its days by period: `from` and `until`.
        day = derive_date(payload, (*DATE_KEYS, "from"))
        # Only leaves: the envelope's own `startDate` is the question, not an answer.
        nested = [v for v in payload.values() if isinstance(v, dict | list) and v]
        if day is not None and not any(dates_inside(v, depth + 1) for v in nested):
            found.add(day)
        for value in nested:
            found |= dates_inside(value, depth + 1)
    elif isinstance(payload, list):
        for item in payload:
            found |= dates_inside(item, depth + 1)
    return found
