"""The gym log, and the pull that fills it while someone stands by the rack."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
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
from vitals.gym import next as coming
from vitals.logging import get_logger
from vitals.sources.files import SOURCE as FILE_SOURCE
from vitals.sources.garmin import SOURCE
from vitals.sources.garmin.endpoints import STRENGTH_TYPES
from vitals.stats.compute import MAX_REPS, one_rep_max

log = get_logger(__name__)
router = APIRouter(tags=["gym"])

ON_DEMAND_EVERY = timedelta(minutes=10)
MAX_SETS = 200
# Enough sessions to see a routine in, and to find when each exercise was last done.
ROUTINE_SESSIONS = 60
# What counts as trained lately, and how long after the last session that's still worth showing.
TRAINED_DAYS = 14
TRAINED_WITHIN = timedelta(weeks=8)


class SetView(BaseModel):
    category: str | None
    exercise: str | None
    label: str
    # What it mainly trains. None for something the watch didn't recognise.
    part: catalogue.Part | None
    reps: int | None
    weight_kg: float | None
    duration_s: float | None
    # How long they rested before the next set of it, by the watch. Only in one workout's detail.
    rest_s: int | None = None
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


class LastTime(BaseModel):
    workout_id: uuid.UUID
    date: date
    best: str


class ExerciseReport(BaseModel):
    """One exercise in one workout, beside the last time it was done."""

    label: str
    sets: list[SetView]
    volume_kg: int
    # The set that says most: the heaviest for its reps, or the longest.
    best: str | None
    # What that set suggests could be lifted once.
    one_rep_max_kg: float | None
    last: LastTime | None
    # The best set against last time's: "+2.5 kg", "+2 reps". None when it is the same.
    change: str | None
    improved: bool
    # Better than every earlier workout, of which there is at least one.
    record: bool
    # What it is done for, and what helps. Empty when the watch didn't recognise it.
    main: list[catalogue.Muscle]
    also: list[catalogue.Muscle]


class Muscles(BaseModel):
    """What a whole session worked, from the head down. A muscle is in one list only."""

    main: list[catalogue.Muscle]
    also: list[catalogue.Muscle]
    # Sets of an exercise nobody has named, so they count towards nothing.
    unknown: int


class WorkoutDetail(WorkoutView):
    # The watch's recording of this session.
    activity_id: str | None
    exercises: list[ExerciseReport]
    muscles: Muscles


class WorkoutsResponse(BaseModel):
    workouts: list[WorkoutView]
    more: bool


class ExerciseView(BaseModel):
    category: str
    exercise: str
    label: str
    bodyweight: bool
    # Entered as the weight of one dumbbell, and both are lifted.
    pair: bool
    part: catalogue.Part | None = None
    last_reps: int | None = None
    last_weight_kg: float | None = None


class NextExercise(BaseModel):
    label: str
    sets: list[SetView]
    # In words: why this much.
    why: str


class NextSession(BaseModel):
    # The session it is modelled on, and whether it takes turns with others.
    like: uuid.UUID
    like_date: date
    turns: bool
    exercises: list[NextExercise]


class Trained(BaseModel):
    """Sets done lately, by the part of the body they train."""

    days: int
    parts: dict[catalogue.Part, int]
    # Sets nobody has named the exercise of, so they count towards no part.
    unknown: int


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
    return WorkoutView(
        id=workout.id,
        date=workout.performed_on,
        name=workout.name or "Workout",
        started_at=workout.started_at,
        minutes=round(workout.duration_s / 60) if workout.duration_s else None,
        from_garmin=workout.activity_external_id is not None
        and not workout.activity_external_id.startswith(FILE_SOURCE),
        reviewed=workout.reviewed,
        sets=[_set_view(row) for row in workout.sets],
        volume_kg=gym.volume(workout.sets),
    )


def _set_view(row: GymSet | gym.SetEntry, rest_s: int | None = None) -> SetView:
    return SetView(
        category=row.category,
        exercise=row.exercise,
        label=catalogue.label_for(row.category, row.exercise),
        part=catalogue.part_of(row.category, row.exercise),
        reps=row.reps,
        weight_kg=row.weight_kg,
        duration_s=row.duration_s,
        rest_s=rest_s,
        source=row.source if isinstance(row, GymSet) else FROM_PERSON,
    )


# ── one workout, exercise by exercise ───────────────────────────────────────────


def _kg(value: float) -> str:
    return f"{value:g} kg"


def _worth(row: GymSet) -> tuple[int, float]:
    """How good a set is, comparable within one exercise.

    Weight for reps beats reps alone, which beats time: a set of pull-ups with a belt
    is a better one than the same set without.
    """
    if row.weight_kg and row.reps:
        return 3, one_rep_max(row.weight_kg, min(row.reps, MAX_REPS))
    if row.reps:
        return 2, float(row.reps)
    return (1, row.duration_s) if row.duration_s else (0, 0.0)


def _best(sets: Iterable[GymSet]) -> GymSet | None:
    best = max(sets, key=_worth, default=None)
    return best if best is not None and _worth(best)[0] else None


def _said(row: GymSet) -> str:
    if row.reps:
        return f"{_kg(row.weight_kg)} × {row.reps}" if row.weight_kg else f"{row.reps} reps"
    held = f"{round(row.duration_s or 0)} sec"
    return f"{_kg(row.weight_kg)}, {held}" if row.weight_kg else held


def _change(now: GymSet, then: GymSet) -> str | None:
    """The plainest true difference between two best sets."""
    weight = (now.weight_kg or 0) - (then.weight_kg or 0)
    if weight:
        return f"{'+' if weight > 0 else '−'}{_kg(abs(weight))}"
    if now.reps and then.reps:
        reps = now.reps - then.reps
        unit = "rep" if abs(reps) == 1 else "reps"
        return f"{'+' if reps > 0 else '−'}{abs(reps)} {unit}" if reps else None
    held = round((now.duration_s or 0) - (then.duration_s or 0))
    return f"{'+' if held > 0 else '−'}{abs(held)} sec" if held else None


def _reports(
    workout: GymWorkout,
    earlier: Sequence[tuple[GymWorkout, GymSet]],
    rests: dict[int, int],
) -> list[ExerciseReport]:
    done: dict[tuple[str | None, str | None], list[GymSet]] = {}
    for row in workout.sets:
        done.setdefault((row.category, row.exercise), []).append(row)

    reports: list[ExerciseReport] = []
    for (category, name), sets in done.items():
        past = [(w, s) for w, s in earlier if name and s.exercise == name]
        best = _best(sets)
        lifted = best is not None and _worth(best)[0] == 3
        last = _best(s for w, s in past if w.id == past[0][0].id) if past else None
        ever = _best(s for _, s in past)
        worked = catalogue.muscles_of(category, name) or catalogue.Worked(())
        reports.append(
            ExerciseReport(
                label=catalogue.label_for(category, name),
                sets=[_set_view(row, rests.get(row.position)) for row in sets],
                volume_kg=gym.volume(sets),
                best=_said(best) if best else None,
                one_rep_max_kg=round(_worth(best)[1], 1)
                if best and lifted and (best.reps or 0) > 1
                else None,
                last=LastTime(
                    workout_id=past[0][0].id, date=past[0][0].performed_on, best=_said(last)
                )
                if last
                else None,
                change=_change(best, last) if best and last else None,
                improved=bool(best and last and _worth(best) > _worth(last)),
                record=bool(best and ever and _worth(best) > _worth(ever)),
                main=list(worked.main),
                also=list(worked.also),
            )
        )
    return reports


def _muscles(reports: Sequence[ExerciseReport]) -> Muscles:
    main = {muscle for report in reports for muscle in report.main}
    also = {muscle for report in reports for muscle in report.also} - main
    return Muscles(
        main=[m for m in catalogue.MUSCLES if m in main],
        also=[m for m in catalogue.MUSCLES if m in also],
        unknown=sum(len(report.sets) for report in reports if not report.main),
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


@router.get("/gym/next", response_model=NextSession | None)
async def next_session(user: CurrentUserDep, session: SessionDep) -> NextSession | None:
    """What to do next time, from the sessions this person repeats. None without any."""
    rows = await gym.recent(session, user_id=user.id, limit=ROUTINE_SESSIONS)
    plan = coming.plan(
        [
            coming.Session(row.id, row.performed_on, [gym.SetEntry.of(s) for s in row.sets])
            for row in rows
        ],
        clock.today(user.timezone),
    )
    if plan is None:
        return None
    return NextSession(
        like=plan.like.id,
        like_date=plan.like.day,
        turns=plan.turns,
        exercises=[
            NextExercise(
                label=catalogue.label_for(e.category, e.exercise),
                sets=[_set_view(s) for s in e.sets],
                why=e.why,
            )
            for e in plan.exercises
        ],
    )


@router.get("/gym/trained", response_model=Trained | None)
async def trained(user: CurrentUserDep, session: SessionDep) -> Trained | None:
    """Sets for each part of the body in the last two weeks. None for who isn't at the gym."""
    today = clock.today(user.timezone)
    rows = await session.execute(
        select(GymWorkout.performed_on, GymSet.category, GymSet.exercise)
        .join(GymSet, GymSet.workout_id == GymWorkout.id)
        .where(
            GymWorkout.user_id == user.id,
            GymWorkout.hidden.is_(False),
            GymWorkout.performed_on > today - TRAINED_WITHIN,
            GymWorkout.performed_on <= today,
            or_(GymSet.reps > 0, GymSet.duration_s > 0),
        )
    )
    done = rows.all()
    if not done:
        return None
    since = today - timedelta(days=TRAINED_DAYS)
    counts: Counter[catalogue.Part | None] = Counter(
        catalogue.part_of(category, name) for day, category, name in done if day > since
    )
    return Trained(
        days=TRAINED_DAYS,
        parts={part: counts[part] for part in catalogue.PARTS},
        unknown=counts[None],
    )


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
            pair=bool(known and known.pair),
            part=catalogue.part_of(row.category, name),
            last_reps=row.reps,
            last_weight_kg=row.weight_kg,
        )
        for name, row in used.items()
    ]
    rest = [
        ExerciseView(
            category=e.category,
            exercise=e.name,
            label=e.label,
            bodyweight=e.bodyweight,
            pair=e.pair,
            part=catalogue.part_of(e.category, e.name),
        )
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


@router.get("/gym/workouts/{workout_id}", response_model=WorkoutDetail)
async def read_one(
    workout_id: uuid.UUID, user: CurrentUserDep, session: SessionDep
) -> WorkoutDetail:
    workout = await _mine(session, user.id, workout_id)
    reports = _reports(
        workout, await gym.earlier_sets(session, workout), await gym.rests(session, workout)
    )
    return WorkoutDetail(
        **_view(workout).model_dump(),
        activity_id=workout.activity_external_id,
        exercises=reports,
        muscles=_muscles(reports),
    )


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


@router.post("/gym/workouts/{workout_id}/restore", status_code=status.HTTP_204_NO_CONTENT)
async def restore(workout_id: uuid.UUID, user: CurrentUserDep, session: SessionDep) -> None:
    """Undoes a delete, for a session that came from a watch."""
    if await gym.restore(session, user_id=user.id, workout_id=workout_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such workout")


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
