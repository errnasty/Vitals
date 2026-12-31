"""Everything a training plan is made from, in one answer: what Garmin has planned, what
was done, how rested they are, and what they lift.

The plan itself lives in the app. This only reads, and the sentences are the same ones Ask
is given, so nothing a person wrote on their days is in here.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals import clock, training
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers import about
from vitals.api.routers.body import seconds_of
from vitals.api.routers.gym import ExerciseView, exercises
from vitals.api.routers.race import RaceResponse, race
from vitals.api.routers.training import PlannedView, planned_view
from vitals.db.models import Activity, ActivityZone, AppUser, GymSet, GymWorkout, VitalsScore
from vitals.gym import catalogue, load
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import daily_series
from vitals.sources.garmin.endpoints import STRENGTH_TYPES
from vitals.stats.compute import Lift

router = APIRouter(tags=["planning"])

# This week and the next, from its Monday.
PLAN_DAYS = 14
# What was done, for telling a missed session from a finished one.
DONE_WEEKS = 4


class DoneView(BaseModel):
    """One thing done. A gym session recorded by a watch is only here once."""

    date: date
    kind: str
    name: str
    minutes: int | None
    distance_km: float | None
    parts: list[catalogue.Part]
    workout_id: str | None
    activity_id: str | None


class Readiness(BaseModel):
    date: date
    value: int


class UsualView(BaseModel):
    """A reading's average over the last 7 days, against the person's own normal range."""

    now: float
    low: float
    high: float
    state: Literal["low", "usual", "high"]


class LoadView(BaseModel):
    """What their body is used to, and how it is coping: what the plan's limits come from."""

    # Of the last 30 days.
    longest_run_km: float | None
    longest_run_min: int | None
    # The four full weeks before this one, oldest first.
    run_km: list[float]
    # Of running time in the last 28 days, in percent.
    easy_share: int | None
    # Of the last 7 days, and a usual week's before those.
    sets: dict[catalogue.Part, int]
    usual_sets: dict[catalogue.Part, float]
    # By exercise, from the best set of the last 8 weeks.
    one_rep_max: dict[str, float]
    hrv: UsualView | None
    resting_hr: UsualView | None
    # A night's, on average over the last 7.
    sleep_h: float | None


class PlanningResponse(BaseModel):
    today: date
    # What Garmin's plan is called, when they all belong to one.
    name: str | None
    garmin: list[PlannedView]
    done: list[DoneView]
    readiness: Readiness | None
    load: LoadView
    race: RaceResponse | None
    exercises: list[ExerciseView]
    about: list[about.Section]


@router.get("/planning", response_model=PlanningResponse)
async def planning(user: CurrentUserDep, session: SessionDep) -> PlanningResponse:
    today = clock.today(user.timezone)
    monday = today - timedelta(days=today.weekday())
    since = monday - timedelta(weeks=DONE_WEEKS)
    planned = await training.load(
        session,
        user_id=user.id,
        timezone=user.timezone,
        start=monday,
        end=monday + timedelta(days=PLAN_DAYS - 1),
    )
    names = {p.plan for p in planned if p.plan}

    gym = list(
        await session.scalars(
            select(GymWorkout)
            .where(
                GymWorkout.user_id == user.id,
                GymWorkout.hidden.is_(False),
                GymWorkout.performed_on >= since,
                GymWorkout.performed_on <= today,
            )
            .order_by(GymWorkout.performed_on.desc())
        )
    )
    logged = {w.activity_external_id for w in gym if w.activity_external_id}
    # Far enough back for the longest run lately too.
    begin, until = clock.bounds(
        min(since, today - timedelta(days=load.LONGEST_DAYS)), today, user.timezone
    )
    activities = list(
        await session.scalars(
            select(Activity)
            .where(
                Activity.user_id == user.id,
                Activity.started_at >= begin,
                Activity.started_at < until,
            )
            .order_by(Activity.started_at.desc())
        )
    )
    done = [
        DoneView(
            date=w.performed_on,
            kind="gym",
            name=w.name or "Workout",
            minutes=round(w.duration_s / 60) if w.duration_s else None,
            distance_km=None,
            parts=[p for p in catalogue.PARTS if p in _parts(w)],
            workout_id=str(w.id),
            activity_id=w.activity_external_id,
        )
        for w in gym
    ]
    for row in activities:
        assert row.started_at is not None  # filtered above
        kind = row.activity_type or "other"
        if row.external_id in logged or "walk" in kind:
            continue
        done.append(
            DoneView(
                date=clock.day_of(row.started_at, user.timezone),
                kind="gym" if kind in STRENGTH_TYPES else "run" if "run" in kind else kind,
                name=row.name or "Activity",
                minutes=round(seconds_of(row) / 60),
                distance_km=round(row.distance_m / 1000, 1) if row.distance_m else None,
                parts=[],
                workout_id=None,
                activity_id=row.external_id,
            )
        )
    done.sort(key=lambda d: d.date, reverse=True)

    score = await session.scalar(
        select(VitalsScore)
        .where(
            VitalsScore.user_id == user.id,
            VitalsScore.trusted,
            VitalsScore.calendar_date > today - timedelta(days=3),
            VitalsScore.calendar_date <= today,
        )
        .order_by(VitalsScore.calendar_date.desc())
        .limit(1)
    )
    sections = await about.for_the_plan(session, user, today)
    return PlanningResponse(
        today=today,
        name=names.pop() if len(names) == 1 else None,
        garmin=[planned_view(p) for p in planned],
        done=done,
        readiness=Readiness(date=score.calendar_date, value=round(score.score)) if score else None,
        load=await _load(session, user, today, activities),
        race=await race(user, session),
        exercises=await exercises(user, session),
        about=sections,
    )


async def _load(
    session: AsyncSession, user: AppUser, today: date, activities: list[Activity]
) -> LoadView:
    """`activities` reach back four full weeks before this one, and at least 30 days."""
    monday = today - timedelta(days=today.weekday())
    runs = [
        (clock.day_of(row.started_at, user.timezone), row)
        for row in activities
        if row.started_at is not None and "run" in (row.activity_type or "")
    ]
    lately = [row for day, row in runs if (today - day).days < load.LONGEST_DAYS]
    weeks = [0.0] * load.WEEKS
    for day, row in runs:
        ago = (monday - day).days
        if 0 < ago <= 7 * load.WEEKS:
            weeks[-1 - (ago - 1) // 7] += (row.distance_m or 0) / 1000

    ids = [row.external_id for day, row in runs if (today - day).days < 28]
    zones = await session.execute(
        select(ActivityZone.zone, func.sum(ActivityZone.seconds))
        .where(ActivityZone.user_id == user.id, ActivityZone.activity_external_id.in_(ids))
        .group_by(ActivityZone.zone)
    )
    sets = await session.execute(
        select(
            GymWorkout.performed_on,
            GymSet.category,
            GymSet.exercise,
            GymSet.reps,
            GymSet.weight_kg,
        )
        .join(GymSet, GymSet.workout_id == GymWorkout.id)
        .where(
            GymWorkout.user_id == user.id,
            GymWorkout.hidden.is_(False),
            GymWorkout.performed_on > today - timedelta(days=load.LIFT_DAYS),
            GymWorkout.performed_on <= today,
            or_(GymSet.reps > 0, GymSet.duration_s > 0),
        )
    )
    lifts = [Lift(*row) for row in sets]
    recent, before = load.sets_by_part(lifts, today)

    async def series(metric: str, days: int) -> list[tuple[date, float]]:
        points = await daily_series(
            session,
            user_id=user.id,
            metric=metric,
            start=today - timedelta(days=days),
            end=today,
        )
        return [(p.calendar_date, p.value) for p in points]

    span = load.RECENT_DAYS + load.NORMAL_DAYS
    hrv = load.usual(await series(silver.HRV_OVERNIGHT_AVG, span), today, logs=True)
    resting = load.usual(await series(silver.RESTING_HR, span), today)
    slept = [v for _, v in await series(silver.SLEEP_DURATION, load.RECENT_DAYS - 1)]
    return LoadView(
        longest_run_km=max((round((r.distance_m or 0) / 1000, 1) for r in lately), default=None),
        longest_run_min=max((round(seconds_of(r) / 60) for r in lately), default=None),
        run_km=[round(km, 1) for km in weeks],
        easy_share=load.easy_share(dict(zones.tuples().all())),
        sets=recent,
        usual_sets=before,
        one_rep_max=load.maxes(lifts, today),
        hrv=_usual(hrv),
        resting_hr=_usual(resting),
        sleep_h=round(sum(slept) / len(slept) / 3600, 1) if slept else None,
    )


def _usual(reading: load.Usual | None) -> UsualView | None:
    if reading is None:
        return None
    return UsualView(
        now=round(reading.now, 1),
        low=round(reading.low, 1),
        high=round(reading.high, 1),
        state=reading.state,
    )


# A set or two of something doesn't make a session about it.
LEAST_SETS = 3


def _parts(workout: GymWorkout) -> set[catalogue.Part]:
    sets: dict[catalogue.Part, int] = defaultdict(int)
    for row in workout.sets:
        part = catalogue.part_of(row.category, row.exercise)
        if part and (row.reps or row.duration_s):
            sets[part] += 1
    return {part for part, count in sets.items() if count >= LEAST_SETS}
