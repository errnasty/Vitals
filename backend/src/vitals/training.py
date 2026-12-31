"""The training plan Garmin holds: what is planned on which day, and what was done.

Read straight from the last answers in bronze. Garmin says it in two places, the calendar
and its own coach, in the same words, so a workout in both is counted once. The shape is
an unofficial one, so anything missing or odd is left out rather than guessed at.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals import clock
from vitals.db.models import Activity, RawPayload
from vitals.logging import get_logger
from vitals.sources.garmin import SOURCE
from vitals.sources.garmin.endpoints import COACH_WEEK, PLANNED_WORKOUTS, STRENGTH_TYPES

log = get_logger(__name__)

# Garmin's gateway answers an error with no data at all. The answer before it still holds.
VERSIONS = 5

_FAMILIES = ("run", "cycl", "bik", "swim", "walk", "hik", "row")


@dataclass(frozen=True, slots=True)
class Planned:
    day: date
    name: str | None
    # Garmin's word for the sport: "running", "strength_training".
    kind: str | None
    duration_s: float | None
    distance_m: float | None
    rest: bool = False
    race: bool = False
    plan: str | None = None
    # The recording of it, once it is done.
    activity_id: str | None = None
    # Garmin's number for the workout, by which one that came from the app is known.
    workout_id: str | None = None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and value > 0 else None


def _text(value: Any) -> str | None:
    return value.strip()[:120] or None if isinstance(value, str) else None


def _one(item: Any, plan: str | None) -> Planned | None:
    if not isinstance(item, dict):
        return None
    try:
        day = date.fromisoformat(str(item.get("scheduleDate"))[:10])
    except ValueError:
        return None
    name, rest = _text(item.get("workoutName")), bool(item.get("isRestDay"))
    if not name and not rest:
        return None
    done = item.get("associatedActivityId")
    return Planned(
        day=day,
        name=name,
        kind=_text(item.get("workoutType")),
        duration_s=_number(item.get("estimatedDurationInSecs")),
        distance_m=_number(item.get("estimatedDistanceInMeters")),
        rest=rest,
        race=bool(item.get("race")),
        plan=_text(item.get("tpPlanName")) or plan,
        activity_id=str(done) if done else None,
        workout_id=str(number) if (number := item.get("workoutId")) else None,
    )


def read(endpoint: str, payload: Any) -> list[Planned] | None:
    """The workouts in one answer. None when Garmin didn't really answer."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    groups: list[tuple[str | None, Any]]
    if endpoint == PLANNED_WORKOUTS.name:
        groups = [(None, data.get("workoutScheduleSummariesScalar"))]
    else:
        coach = data.get("trainingPlanScalar") or {}
        plans = coach.get("trainingPlanWorkoutScheduleDTOS") if isinstance(coach, dict) else None
        groups = [
            (_text(p.get("planName")), p.get("workoutScheduleSummaries"))
            for p in plans or []
            if isinstance(p, dict)
        ]
    return [
        planned
        for plan, items in groups
        if isinstance(items, list)
        for item in items
        if (planned := _one(item, plan)) is not None
    ]


def merge(lists: Iterable[list[Planned]]) -> list[Planned]:
    """By day, each workout once, and a rest day only where nothing else is planned."""
    found: dict[tuple[date, str | None, str | None], Planned] = {}
    for planned in (p for items in lists for p in items):
        key = (planned.day, planned.name, planned.kind)
        held = found.get(key)
        # Done in either place is done, and only the coach may name the plan.
        found[key] = (
            replace(
                held,
                activity_id=held.activity_id or planned.activity_id,
                plan=held.plan or planned.plan,
            )
            if held
            else planned
        )
    busy = {p.day for p in found.values() if not p.rest}
    return sorted(
        (p for p in found.values() if not p.rest or p.day not in busy), key=lambda p: p.day
    )


def _family(kind: str | None) -> str | None:
    if not kind:
        return None
    if kind in STRENGTH_TYPES:
        return "strength"
    return next((f.replace("bik", "cycl") for f in _FAMILIES if f in kind), kind)


def _keys(payload: Any, depth: int = 0) -> Any:
    """The names in an answer, down to one workout."""
    if isinstance(payload, dict):
        return {k: _keys(v, depth + 1) for k, v in payload.items()} if depth < 6 else "…"
    if isinstance(payload, list):
        return [_keys(payload[0], depth + 1)] if payload else []
    return type(payload).__name__


async def load(
    session: AsyncSession, *, user_id: uuid.UUID, timezone: str | None, start: date, end: date
) -> list[Planned]:
    answers: list[list[Planned]] = []
    for endpoint in (PLANNED_WORKOUTS.name, COACH_WEEK.name):
        payloads = list(
            await session.scalars(
                select(RawPayload.payload)
                .where(
                    RawPayload.user_id == user_id,
                    RawPayload.source == SOURCE,
                    RawPayload.endpoint == endpoint,
                )
                .order_by(RawPayload.last_seen_at.desc())
                .limit(VERSIONS)
            )
        )
        answer = next((a for p in payloads if (a := read(endpoint, p)) is not None), None)
        if payloads and not answer:
            # No plan, or one worded in a way not seen before. Names only, no values.
            log.info("training.nothing_read", endpoint=endpoint, keys=_keys(payloads[0]))
        answers.append(answer or [])
    planned = [p for p in merge(answers) if start <= p.day <= end]
    if not any(p.activity_id is None and not p.rest for p in planned):
        return planned

    # The watch often tells of the run before the plan hears about it.
    begin, until = clock.bounds(start, end, timezone)
    recorded: dict[tuple[date, str | None], list[str]] = {}
    for activity in await session.scalars(
        select(Activity)
        .where(
            Activity.user_id == user_id,
            Activity.started_at >= begin,
            Activity.started_at < until,
        )
        .order_by(Activity.started_at)
    ):
        assert activity.started_at is not None  # filtered above
        key = (clock.day_of(activity.started_at, timezone), _family(activity.activity_type))
        recorded.setdefault(key, []).append(activity.external_id)
    taken = {p.activity_id for p in planned}
    out: list[Planned] = []
    for p in planned:
        if p.activity_id is None and not p.rest and p.kind:
            free = [a for a in recorded.get((p.day, _family(p.kind)), []) if a not in taken]
            if free:
                taken.add(free[0])
                p = replace(p, activity_id=free[0])  # noqa: PLW2901
        out.append(p)
    return out
