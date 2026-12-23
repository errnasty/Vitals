"""Turning a date window into a list of API calls, without making any.

Planning is pure and separate from execution for three reasons: `vitals sync --dry-run`
can show exactly what a run would cost before it costs it, the request count of a
multi-year backfill is assertable in a unit test, and the trailing-window arithmetic —
the part that quietly decides whether we make 30 requests a day or 300 — is testable
without a Garmin account.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from vitals.sources.garmin.endpoints import (
    COACH_WEEK,
    DAILY_ENDPOINTS,
    HISTORY_RANGE,
    PLANNED_WORKOUTS,
    RANGE_ENDPOINTS,
    SNAPSHOT_ENDPOINTS,
    Endpoint,
    Kind,
    chunks,
)

# One call covering the whole window, then per-activity detail. Chunked in backfill so
# a single call cannot expand into hundreds of internal pagination requests the
# governor never sees.
ACTIVITY_WINDOW_DAYS = 90

# How far ahead planned workouts are asked for.
PLAN_WEEKS = 4


@dataclass(frozen=True, slots=True)
class PlannedCall:
    """One governed request, and where its response belongs in bronze."""

    endpoint: str
    method: str
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] = field(default_factory=dict)
    # Set for per-day endpoints: the day we file the response under, taken from the
    # request rather than from the payload's local timestamps.
    calendar_date: date | None = None
    window: tuple[date, date] | None = None
    # The catalogue entry behind this call; None for the activity list.
    spec: Endpoint | None = None

    @property
    def optional(self) -> bool:
        return self.spec is not None and self.spec.optional

    @property
    def cost(self) -> int:
        return self.spec.cost if self.spec is not None else 1

    def describe(self) -> str:
        arguments = ", ".join(str(a) for a in self.args)
        if self.kwargs:
            arguments += ", " + ", ".join(f"{k}={v}" for k, v in self.kwargs.items())
        return f"{self.endpoint:<26} {self.method}({arguments})"


def _iso(day: date) -> str:
    return day.isoformat()


def _range_calls(endpoint: Endpoint, start: date, end: date) -> list[PlannedCall]:
    calls: list[PlannedCall] = []
    for chunk_start, chunk_end in chunks(start, end, endpoint.max_span_days):
        if endpoint.kind is Kind.WEEKLY:
            # get_weekly_stress(end, weeks=N): expressed backwards from the end date.
            weeks = max(1, ((chunk_end - chunk_start).days // 7) + 1)
            calls.append(
                PlannedCall(
                    endpoint.name,
                    endpoint.method,
                    (_iso(chunk_end),),
                    {"weeks": weeks},
                    window=(chunk_start, chunk_end),
                    spec=endpoint,
                )
            )
        else:
            window = (_iso(chunk_start), _iso(chunk_end))
            names = endpoint.window_names
            calls.append(
                PlannedCall(
                    endpoint.name,
                    endpoint.method,
                    () if names else window,
                    dict(endpoint.kwargs)
                    | (dict(zip(names, window, strict=True)) if names else {}),
                    window=(chunk_start, chunk_end),
                    spec=endpoint,
                )
            )
    return calls


def _day_call(endpoint: Endpoint, day: date) -> PlannedCall:
    return PlannedCall(
        endpoint.name,
        endpoint.method,
        (_iso(day),),
        dict(endpoint.kwargs),
        calendar_date=day,
        window=(day, day),
        spec=endpoint,
    )


def plan_incremental(*, today: date, days: int = 7) -> list[PlannedCall]:
    """The daily run: a trailing window on the range endpoints, plus recent per-day ones.

    The trailing window is the whole trick behind retroactive revisions. Garmin
    recomputes sleep scores and training status days after the fact; re-asking for the
    last week every run catches every one of those for a handful of requests, and
    bronze's content hashing means the unchanged days cost nothing but the request.
    """
    start = today - timedelta(days=max(0, days - 1))
    calls: list[PlannedCall] = []

    for endpoint in RANGE_ENDPOINTS:
        if endpoint.in_incremental:
            calls.extend(_range_calls(endpoint, start, today))

    for endpoint in DAILY_ENDPOINTS:
        if not endpoint.in_incremental:
            continue
        for offset in range(min(endpoint.recent_days, days)):
            day = today - timedelta(days=offset)
            calls.append(_day_call(endpoint, day))

    for endpoint in SNAPSHOT_ENDPOINTS:
        calls.append(
            PlannedCall(endpoint.name, endpoint.method, (), dict(endpoint.kwargs), spec=endpoint)
        )

    calls.extend(_training_calls(today))

    calls.append(
        PlannedCall(
            "activities",
            "get_activities_by_date",
            (_iso(start), _iso(today)),
            window=(start, today),
        )
    )
    return calls


def _training_calls(today: date) -> list[PlannedCall]:
    """What is planned. Whole weeks, so the same question is asked all week long and
    bronze keeps a new version only when the plan changes."""
    monday = today - timedelta(days=today.weekday())
    end = monday + timedelta(weeks=PLAN_WEEKS, days=-1)
    questions = (
        (
            PLANNED_WORKOUTS,
            f'workoutScheduleSummariesScalar(startDate:"{monday}", endDate:"{end}")',
        ),
        (
            COACH_WEEK,
            f'trainingPlanScalar(calendarDate:"{monday}", lang:"en-US", firstDayOfWeek:"monday")',
        ),
    )
    return [
        PlannedCall(endpoint.name, endpoint.method, ({"query": f"query{{{ask}}}"},), spec=endpoint)
        for endpoint, ask in questions
    ]


def plan_backfill(*, start: date, end: date) -> list[PlannedCall]:
    """The one-off history pull: range endpoints only, deliberately.

    Per-day endpoints have no range variant, so covering years of them would be one
    request per endpoint per day — tens of thousands, for data the range endpoints
    largely already carry. History comes from the range endpoints; the per-day detail
    accrues from here on, every day, in the incremental run.
    """
    calls: list[PlannedCall] = []
    for endpoint in RANGE_ENDPOINTS:
        if endpoint.in_backfill:
            calls.extend(_range_calls(endpoint, start, end))

    for chunk_start, chunk_end in chunks(start, end, ACTIVITY_WINDOW_DAYS):
        calls.append(
            PlannedCall(
                "activities",
                "get_activities_by_date",
                (_iso(chunk_start), _iso(chunk_end)),
                window=(chunk_start, chunk_end),
            )
        )
    return calls


def plan_repair(
    gaps: Mapping[str, Collection[date]], *, today: date, limit: int, recent_days: int = 30
) -> list[PlannedCall]:
    """Calls that would fill known gaps, the most useful first, at most `limit` requests.

    Order is the design: the last month before anything older, then newest first, taking
    one day of every type before the next day of any. A run that is cut short leaves
    complete recent days behind rather than a finished history of one metric.
    """
    since_recent = today - timedelta(days=recent_days)
    by_name = {e.name: e for e in (*DAILY_ENDPOINTS, *RANGE_ENDPOINTS)} | HISTORY_RANGE
    order = {name: index for index, name in enumerate(by_name)}

    ranked: list[tuple[tuple[int, int, int], PlannedCall]] = []
    for name, days in gaps.items():
        endpoint = by_name.get(name)
        if endpoint is None or endpoint.kind is Kind.WEEKLY:
            continue
        if endpoint.kind is Kind.RANGE:
            calls = [
                call
                for start, end in _spans(sorted(days))
                for call in _range_calls(endpoint, start, end)
            ]
        else:
            calls = [_day_call(endpoint, day) for day in days]
        for call in calls:
            newest = call.window[1] if call.window else today
            older = 0 if newest >= since_recent else 1
            ranked.append(((older, -newest.toordinal(), order[name]), call))

    ranked.sort(key=lambda pair: pair[0])
    chosen: list[PlannedCall] = []
    spent = 0
    for _, call in ranked:
        if spent + call.cost > limit:
            break
        chosen.append(call)
        spent += call.cost
    return chosen


def _spans(days: list[date], bridge: int = 7) -> list[tuple[date, date]]:
    """Runs of days, joined across short breaks: one range request covers both sides."""
    spans: list[tuple[date, date]] = []
    for day in days:
        if spans and (day - spans[-1][1]).days <= bridge:
            spans[-1] = (spans[-1][0], day)
        else:
            spans.append((day, day))
    return spans


def describe_plan(calls: list[PlannedCall]) -> str:
    """A human-readable plan, for `--dry-run`."""
    lines = [call.describe() for call in calls]
    per_endpoint: dict[str, int] = {}
    for call in calls:
        per_endpoint[call.endpoint] = per_endpoint.get(call.endpoint, 0) + 1

    summary = ", ".join(f"{name}×{count}" for name, count in sorted(per_endpoint.items()))
    lines.append("")
    lines.append(f"{len(calls)} request(s) before per-activity detail: {summary}")
    return "\n".join(lines)
