"""The gym log, and the pull that fills it while someone stands by the rack."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, or_, select, update

from vitals import clock
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.db.models import (
    GARMIN_TOKENS,
    Activity,
    Credential,
    GymSet,
    GymWorkout,
    SourceConnection,
)
from vitals.db.models.gym import FROM_PERSON
from vitals.gym import catalogue
from vitals.gym import log as gym
from vitals.logging import get_logger
from vitals.sources.garmin import SOURCE
from vitals.sources.garmin.endpoints import STRENGTH_TYPES

log = get_logger(__name__)
router = APIRouter(tags=["gym"])

ON_DEMAND_EVERY = timedelta(minutes=10)
MAX_SETS = 200


class SetView(BaseModel):
    category: str | None
    exercise: str | None
    label: str
    reps: int | None
    weight_kg: float | None
    duration_s: float | None
    source: str


class WorkoutView(BaseModel):
    id: uuid.UUID
    date: date
    name: str
    started_at: datetime | None
    minutes: int | None
    from_garmin: bool
    # False for a draft the watch filled in and nobody has looked at.
    reviewed: bool
    sets: list[SetView]
    volume_kg: int


class WorkoutsResponse(BaseModel):
    workouts: list[WorkoutView]
    more: bool


class ExerciseView(BaseModel):
    category: str
    exercise: str
    label: str
    bodyweight: bool
    last_reps: int | None = None
    last_weight_kg: float | None = None


class SetInput(BaseModel):
    category: str | None = Field(default=None, max_length=64, pattern=r"^[A-Z0-9_]+$")
    exercise: str | None = Field(default=None, max_length=96, pattern=r"^[A-Z0-9_]+$")
    reps: int | None = Field(default=None, ge=0, le=1000)
    weight_kg: float | None = Field(default=None, ge=0, le=1000)
    duration_s: float | None = Field(default=None, ge=0, le=86400)


class WorkoutInput(BaseModel):
    date: date
    name: str | None = Field(default=None, max_length=120)
    minutes: int | None = Field(default=None, ge=1, le=1440)
    sets: list[SetInput] = Field(max_length=MAX_SETS)

    @model_validator(mode="after")
    def _not_empty(self) -> WorkoutInput:
        if not self.sets:
            raise ValueError("a workout needs at least one set")
        return self


def _view(workout: GymWorkout) -> WorkoutView:
    volume = 0.0
    for row in workout.sets:
        exercise = catalogue.find(row.category, row.exercise)
        hands = 2 if exercise is not None and exercise.pair else 1
        volume += (row.weight_kg or 0) * (row.reps or 0) * hands
    return WorkoutView(
        id=workout.id,
        date=workout.performed_on,
        name=workout.name or "Workout",
        started_at=workout.started_at,
        minutes=round(workout.duration_s / 60) if workout.duration_s else None,
        from_garmin=workout.activity_external_id is not None,
        reviewed=workout.reviewed,
        sets=[_set_view(row) for row in workout.sets],
        volume_kg=round(volume),
    )


def _set_view(row: GymSet) -> SetView:
    return SetView(
        category=row.category,
        exercise=row.exercise,
        label=catalogue.label_for(row.category, row.exercise),
        reps=row.reps,
        weight_kg=row.weight_kg,
        duration_s=row.duration_s,
        source=row.source,
    )


@router.get("/gym/workouts", response_model=WorkoutsResponse)
async def workouts(
    user: CurrentUserDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: Annotated[date | None, Query(description="Only days earlier than this")] = None,
) -> WorkoutsResponse:
    rows = await gym.recent(session, user_id=user.id, limit=limit + 1, before=before)
    return WorkoutsResponse(workouts=[_view(row) for row in rows[:limit]], more=len(rows) > limit)


@router.get("/gym/exercises", response_model=list[ExerciseView])
async def exercises(user: CurrentUserDep, session: SessionDep) -> list[ExerciseView]:
    """What the picker offers: the lifts this person does, then everything else."""
    used = await gym.last_used(session, user_id=user.id)
    mine = [
        ExerciseView(
            category=row.category or "UNKNOWN",
            exercise=name,
            label=catalogue.label_for(row.category, name),
            bodyweight=bool((known := catalogue.BY_NAME.get(name)) and known.bodyweight),
            last_reps=row.reps,
            last_weight_kg=row.weight_kg,
        )
        for name, row in used.items()
    ]
    rest = [
        ExerciseView(category=e.category, exercise=e.name, label=e.label, bodyweight=e.bodyweight)
        for e in catalogue.CATALOGUE
        if e.name not in used
    ]
    return sorted(mine, key=lambda e: e.label) + rest


def _check_day(day: date, timezone: str) -> None:
    if day > clock.today(timezone):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "that day has not happened yet")


def _entries(body: WorkoutInput) -> list[gym.SetEntry]:
    return [
        gym.SetEntry(s.category, s.exercise, s.reps, s.weight_kg, s.duration_s) for s in body.sets
    ]


@router.post("/gym/workouts", response_model=WorkoutView, status_code=status.HTTP_201_CREATED)
async def create(body: WorkoutInput, user: CurrentUserDep, session: SessionDep) -> WorkoutView:
    _check_day(body.date, user.timezone)
    user_id = user.id
    workout = GymWorkout(
        user_id=user_id,
        performed_on=body.date,
        name=body.name,
        duration_s=body.minutes * 60 if body.minutes else None,
        reviewed=True,
        sets=[],
    )
    session.add(workout)
    await session.flush()
    await gym.replace_sets(session, workout, _entries(body), source=FROM_PERSON)
    await session.commit()
    return _view(workout)


async def _mine(session: SessionDep, user_id: uuid.UUID, workout_id: uuid.UUID) -> GymWorkout:
    workout = await gym.get(session, user_id=user_id, workout_id=workout_id)
    if workout is None:
        # The same answer whether it is missing or someone else's.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such workout")
    return workout


@router.get("/gym/workouts/{workout_id}", response_model=WorkoutView)
async def read_one(workout_id: uuid.UUID, user: CurrentUserDep, session: SessionDep) -> WorkoutView:
    return _view(await _mine(session, user.id, workout_id))


@router.put("/gym/workouts/{workout_id}", response_model=WorkoutView)
async def save(
    workout_id: uuid.UUID, body: WorkoutInput, user: CurrentUserDep, session: SessionDep
) -> WorkoutView:
    workout = await _mine(session, user.id, workout_id)
    _check_day(body.date, user.timezone)
    # The watch knows when a recorded session happened; only a typed one can be moved.
    if workout.activity_external_id is None:
        workout.performed_on = body.date
        workout.duration_s = body.minutes * 60 if body.minutes else None
    if body.name is not None:
        workout.name = body.name or None
    workout.reviewed = True
    await gym.replace_sets(session, workout, _entries(body), source=FROM_PERSON)
    await session.commit()
    return _view(workout)


@router.delete("/gym/workouts/{workout_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove(workout_id: uuid.UUID, user: CurrentUserDep, session: SessionDep) -> None:
    await gym.delete(session, await _mine(session, user.id, workout_id))


# ── today, on demand ────────────────────────────────────────────────────────────


class TodaySync(BaseModel):
    # fetched: Garmin was asked just now. recent: it was asked under ten minutes ago.
    state: Literal["fetched", "recent", "not_connected", "failed"]
    # Strength sessions Garmin has for today. Zero after a fetch means the watch has
    # not synced yet.
    sessions: int
    next_check_at: datetime | None
    detail: str | None = None


@router.post("/sync/today", response_model=TodaySync)
async def sync_today(user: CurrentUserDep, session: SessionDep) -> TodaySync:
    """Fetch today's activities now. Answers when they are in the gym log."""
    from vitals.ingest.pipeline import build_garmin_source
    from vitals.normalize import normalize

    user_id, timezone = user.id, user.timezone
    today = clock.today(timezone)

    async def found() -> int:
        begin, end = clock.bounds(today, today, timezone)
        return (
            await session.scalar(
                select(func.count())
                .select_from(Activity)
                .where(
                    Activity.user_id == user_id,
                    Activity.activity_type.in_(STRENGTH_TYPES),
                    Activity.started_at >= begin,
                    Activity.started_at < end,
                )
            )
            or 0
        )

    has_tokens = await session.scalar(
        select(Credential.id).where(Credential.user_id == user_id, Credential.name == GARMIN_TOKENS)
    )
    if has_tokens is None:
        return TodaySync(state="not_connected", sessions=await found(), next_check_at=None)

    now = datetime.now(UTC)
    # One statement decides who may ask, so two taps cannot both be first.
    claimed = await session.scalar(
        update(SourceConnection)
        .where(
            SourceConnection.user_id == user_id,
            SourceConnection.source == SOURCE,
            or_(
                SourceConnection.on_demand_at.is_(None),
                SourceConnection.on_demand_at <= now - ON_DEMAND_EVERY,
            ),
        )
        .values(on_demand_at=now)
        .returning(SourceConnection.id)
    )
    await session.commit()
    if claimed is None:
        last = await session.scalar(
            select(SourceConnection.on_demand_at).where(
                SourceConnection.user_id == user_id, SourceConnection.source == SOURCE
            )
        )
        return TodaySync(
            state="recent" if last else "not_connected",
            sessions=await found(),
            next_check_at=last + ON_DEMAND_EVERY if last else None,
        )

    next_check = now + ON_DEMAND_EVERY
    try:
        source = build_garmin_source(session, user_id=user_id, timezone=timezone)
        outcome = await source.today()
        if outcome.ok:
            since = today - timedelta(days=1)
            await normalize(session, user_id=user_id, source=SOURCE, start=since)
            await gym.import_garmin(session, user_id=user_id, since=since)
    except Exception as exc:  # noqa: BLE001 - the logger works by hand regardless
        log.error("gym.today_failed", error=f"{type(exc).__name__}: {exc}")
        await session.rollback()
        return TodaySync(
            state="failed",
            sessions=await found(),
            next_check_at=next_check,
            detail="Garmin could not be reached.",
        )
    return TodaySync(
        state="fetched" if outcome.ok else "failed",
        sessions=await found(),
        next_check_at=next_check,
        detail=None if outcome.ok else "Garmin could not be reached.",
    )
