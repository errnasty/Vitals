"""The figures someone is compared with the rest of the world on.

Only the figures: what they are worth against published studies is worked out by the app,
which knows the person's age and sex. Neither is stored here.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from vitals import clock
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.body import seconds_of
from vitals.db.models import Activity, AppUser, GymSet, GymWorkout, PersonalRecord
from vitals.gym import catalogue
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import Point, daily_series
from vitals.stats.compute import (
    BEST_DAYS,
    MAX_REPS,
    Lift,
    load_of,
    one_rep_max,
    weekly_volume,
)
from vitals.stats.load import STALE_FITNESS_DAYS, STALE_RACE_DAYS, STALE_VO2MAX_DAYS, load

router = APIRouter(tags=["world"])

# Long enough that a week off or a bad night doesn't move a rank.
RECENT_DAYS = 30
WEEKS = 4
HISTORY_WEEKS = 12
# How many days of readings an average needs before it says anything.
ENOUGH_HEART, ENOUGH_ACTIVE = 7, 14
YEAR = timedelta(days=365)
FIVE_KM_RECORD = 3
FIVE_KM = 5000

LiftKey = Literal["squat", "bench", "deadlift"]
# Only the lifts that competitions hold, and the ones that are never heavier.
# None: the watch knew the movement but not the variation.
LIFTS: dict[LiftKey, tuple[str, frozenset[str | None]]] = {
    "squat": (catalogue.SQUAT, frozenset({"BARBELL_BACK_SQUAT", "BARBELL_FRONT_SQUAT"})),
    "bench": (
        catalogue.PUSH,
        frozenset(
            {
                "BARBELL_BENCH_PRESS",
                "INCLINE_BARBELL_BENCH_PRESS",
                "DUMBBELL_BENCH_PRESS",
                "INCLINE_DUMBBELL_BENCH_PRESS",
                None,
            }
        ),
    ),
    "deadlift": (
        catalogue.HINGE,
        frozenset({"BARBELL_DEADLIFT", "SUMO_DEADLIFT", "ROMANIAN_DEADLIFT", None}),
    ),
}
OtherKey = Literal["press", "pull"]
# Lifts no competition holds, by the pattern they share.
OTHERS: dict[OtherKey, str] = {"press": catalogue.PRESS, "pull": catalogue.PULL}
PULL_UPS = frozenset({"PULL_UP", "CHIN_UP", "WEIGHTED_PULL_UP", "WEIGHTED_CHIN_UP"})


class FiveKmView(BaseModel):
    seconds: int
    # A prediction is the watch's own guess, for someone who hasn't run one this year.
    source: Literal["run", "prediction"]
    date: date


class LiftView(BaseModel):
    key: LiftKey
    # The estimated best single, and what it is in bodyweights.
    weight_kg: float
    ratio: float
    date: date


class OtherLiftView(BaseModel):
    key: OtherKey
    # Which of them it was: "Lat pulldown".
    label: str
    weight_kg: float
    ratio: float
    date: date


class PullUpsView(BaseModel):
    reps: int
    date: date


class WorldResponse(BaseModel):
    today: date
    vo2max: float | None
    resting_hr: float | None
    # Moderate and vigorous minutes a week, each counted once.
    active_minutes: int | None
    five_km: FiveKmView | None
    longest_run_m: int | None
    lifts: list[LiftView]
    other_lifts: list[OtherLiftView]
    # Lifts are there, but not what the person weighs.
    needs_weight: bool
    pull_ups: PullUpsView | None
    # After twelve weeks without a lift to compare: the day of the last one. The lifts,
    # pull-ups and gym days are then from the weeks before that day, so that a break
    # neither raises nor lowers a rank.
    lifts_as_of: date | None
    # Days with a gym session, a week. None for someone who has never logged one.
    gym_days: float | None
    # Weight times repetitions a week, in bodyweights, from the same four weeks.
    weekly_volume: float | None
    # Training load carried over 42 days.
    training_load: float | None


class WorldWeeksResponse(BaseModel):
    weeks: list[WorldResponse]


def average(points: Sequence[Point], enough: int) -> float | None:
    return sum(p.value for p in points) / len(points) if len(points) >= enough else None


def active_minutes(moderate: Sequence[Point], vigorous: Sequence[Point]) -> int | None:
    """A week's worth, from the days the watch was worn."""
    days: dict[date, float] = {}
    for point in (*moderate, *vigorous):
        days[point.calendar_date] = days.get(point.calendar_date, 0) + point.value
    return round(sum(days.values()) / len(days) * 7) if len(days) >= ENOUGH_ACTIVE else None


def best_lifts(lifts: Sequence[Lift], bodyweight: float, day: date) -> list[LiftView]:
    best: dict[LiftKey, LiftView] = {}
    for lift in lifts:
        if not lift.weight_kg or not lift.reps or lift.reps > MAX_REPS:
            continue
        if not day - timedelta(days=BEST_DAYS) < lift.day <= day:
            continue
        exercise = catalogue.find(lift.category, lift.exercise)
        load = load_of(lift, exercise, bodyweight)
        for key, (pattern, names) in LIFTS.items():
            if exercise is None or exercise.pattern != pattern or lift.exercise not in names:
                continue
            assert load is not None  # it has a weight
            maximum = one_rep_max(load, lift.reps)
            if key not in best or maximum > best[key].weight_kg:
                best[key] = LiftView(
                    key=key, weight_kg=maximum, ratio=maximum / bodyweight, date=lift.day
                )
    return [best[key] for key in LIFTS if key in best]


def best_others(lifts: Sequence[Lift], bodyweight: float, day: date) -> list[OtherLiftView]:
    """The best overhead press, and the best row, pulldown or pull-up."""
    best: dict[OtherKey, OtherLiftView] = {}
    for lift in lifts:
        if not lift.reps or lift.reps > MAX_REPS:
            continue
        if not day - timedelta(days=BEST_DAYS) < lift.day <= day:
            continue
        exercise = catalogue.find(lift.category, lift.exercise)
        load = load_of(lift, exercise, bodyweight)
        if exercise is None or not load:
            continue
        for key, pattern in OTHERS.items():
            maximum = one_rep_max(load, lift.reps)
            if exercise.pattern != pattern or (key in best and maximum <= best[key].weight_kg):
                continue
            best[key] = OtherLiftView(
                key=key,
                label=catalogue.label_for(lift.category, lift.exercise),
                weight_kg=maximum,
                ratio=maximum / bodyweight,
                date=lift.day,
            )
    return [best[key] for key in OTHERS if key in best]


def most_pull_ups(lifts: Sequence[Lift], day: date) -> PullUpsView | None:
    done = [
        PullUpsView(reps=lift.reps, date=lift.day)
        for lift in lifts
        if lift.exercise in PULL_UPS
        and lift.reps
        and day - timedelta(days=BEST_DAYS) < lift.day <= day
    ]
    return max(done, key=lambda p: (p.reps, p.date), default=None)


async def last_lift(session: AsyncSession, user_id: uuid.UUID) -> date | None:
    """The last day with a lift that is compared, however long ago."""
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
            GymWorkout.user_id == user_id,
            GymWorkout.hidden.is_(False),
            GymSet.reps.between(1, MAX_REPS),
        )
        .order_by(GymWorkout.performed_on.desc())
    )
    for row in sets:
        lift = Lift(*row)
        # What they weigh has no say in whether it counts.
        if best_lifts([lift], 1, lift.day) or best_others([lift], 1, lift.day):
            return lift.day
    return None


async def world_on(session: AsyncSession, user: AppUser, today: date) -> WorldResponse:
    """The figures as they stood on `today`, from nothing that came after it."""
    recent = today - timedelta(days=RECENT_DAYS - 1)
    month = today - timedelta(days=7 * WEEKS - 1)

    async def series(metric: str, start: date) -> list[Point]:
        return await daily_series(session, user_id=user.id, metric=metric, start=start, end=today)

    inputs = await load(session, user_id=user.id, start=today, end=today)
    trend = inputs.vo2max_trend[-1] if inputs.vo2max_trend else None
    fitness = inputs.fitness[-1] if inputs.fitness else None
    weight = inputs.bodyweight(today)

    begin, until = clock.bounds(today - YEAR, today, user.timezone)
    runs = list(
        await session.scalars(
            select(Activity)
            .options(
                load_only(
                    Activity.started_at,
                    Activity.distance_m,
                    Activity.duration_s,
                    Activity.moving_duration_s,
                )
            )
            .where(
                Activity.user_id == user.id,
                Activity.started_at >= begin,
                Activity.started_at < until,
                Activity.activity_type.contains("run"),
                Activity.distance_m > 0,
            )
        )
    )
    # A longer run at this pace went through five kilometres at least this fast.
    fives = [
        FiveKmView(
            seconds=round(seconds_of(run) * FIVE_KM / run.distance_m),
            source="run",
            date=clock.day_of(run.started_at, user.timezone),
        )
        for run in runs
        if run.started_at and run.distance_m and run.distance_m >= FIVE_KM and seconds_of(run)
    ]
    for record in await session.scalars(
        select(PersonalRecord).where(
            PersonalRecord.user_id == user.id,
            PersonalRecord.type_id == FIVE_KM_RECORD,
            PersonalRecord.achieved_at >= begin,
            PersonalRecord.achieved_at < until,
            PersonalRecord.value > 0,
        )
    ):
        assert record.achieved_at is not None  # filtered above
        fives.append(
            FiveKmView(
                seconds=round(record.value),
                source="run",
                date=clock.day_of(record.achieved_at, user.timezone),
            )
        )
    if not fives:
        since = today - timedelta(days=STALE_RACE_DAYS)
        fives = [
            FiveKmView(seconds=round(p.value), source="prediction", date=p.calendar_date)
            for p in (await series(silver.RACE_PREDICTION_5K, since))[-1:]
        ]

    begin_recent, _ = clock.bounds(recent, today, user.timezone)
    lately = [
        round(r.distance_m or 0) for r in runs if r.started_at and r.started_at >= begin_recent
    ]
    lifts = best_lifts(inputs.lifts, weight[0] if weight else 1, today)
    others = best_others(inputs.lifts, weight[0] if weight else 1, today)
    as_of = None if lifts or others else await last_lift(session, user.id)
    # A date typed ahead isn't a break.
    if as_of and as_of < today:
        inputs = await load(session, user_id=user.id, start=as_of, end=as_of)
        weight = inputs.bodyweight(as_of) or weight
        lifts = best_lifts(inputs.lifts, weight[0] if weight else 1, as_of)
        others = best_others(inputs.lifts, weight[0] if weight else 1, as_of)
    else:
        as_of = None
    trained_until = as_of or today
    sessions = select(func.count(func.distinct(GymWorkout.performed_on))).where(
        GymWorkout.user_id == user.id,
        GymWorkout.hidden.is_(False),
        GymWorkout.performed_on <= trained_until,
    )
    ever = await session.scalar(sessions)
    gym_days = await session.scalar(
        sessions.where(GymWorkout.performed_on > trained_until - timedelta(days=7 * WEEKS))
    )
    return WorldResponse(
        today=today,
        vo2max=trend[1] if trend and (today - trend[0]).days <= STALE_VO2MAX_DAYS else None,
        resting_hr=average(await series(silver.RESTING_HR, recent), ENOUGH_HEART),
        active_minutes=active_minutes(
            await series(silver.INTENSITY_MINUTES_MODERATE, month),
            await series(silver.INTENSITY_MINUTES_VIGOROUS, month),
        ),
        five_km=min(fives, key=lambda f: f.seconds, default=None),
        longest_run_m=max(lately, default=None),
        lifts=lifts if weight else [],
        other_lifts=others if weight else [],
        needs_weight=bool(lifts or others) and weight is None,
        pull_ups=most_pull_ups(inputs.lifts, trained_until),
        lifts_as_of=as_of,
        gym_days=round((gym_days or 0) / WEEKS, 2) if ever else None,
        weekly_volume=round(weekly_volume(inputs.lifts, weight[0], trained_until), 1)
        if ever and weight
        else None,
        training_load=round(fitness[1], 1)
        if fitness and (today - fitness[0]).days <= STALE_FITNESS_DAYS
        else None,
    )


@router.get("/world", response_model=WorldResponse)
async def world(
    user: CurrentUserDep,
    session: SessionDep,
    day: Annotated[date | None, Query(alias="date", description="Default: today")] = None,
) -> WorldResponse:
    """The figures as they stand today, or as they stood on an earlier day."""
    today = clock.today(user.timezone)
    if day is not None and day > today:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "that day hasn't happened yet")
    return await world_on(session, user, day or today)


@router.get("/world/weeks", response_model=WorldWeeksResponse)
async def world_weeks(user: CurrentUserDep, session: SessionDep) -> WorldWeeksResponse:
    """The same figures a week apart, oldest first and today last."""
    today = clock.today(user.timezone)
    return WorldWeeksResponse(
        weeks=[
            await world_on(session, user, today - timedelta(weeks=ago))
            for ago in reversed(range(HISTORY_WEEKS))
        ]
    )
