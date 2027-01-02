"""Strength, Stamina, activities by day, and the few things only the person knows."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals import clock
from vitals.api import format as fmt
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.db.models import Activity, AppUser, UserGoal
from vitals.gym import log as gym
from vitals.gym.catalogue import PATTERN_LABELS
from vitals.sources.garmin.endpoints import STRENGTH_TYPES
from vitals.stats.compute import Stat, weekly_volume
from vitals.stats.load import RACES, Inputs, load

router = APIRouter(tags=["body"])

HISTORY_WEEKS = 12
MAX_ACTIVITY_DAYS = 31
WHOLE_DAY_S = 86400


# ── stats ───────────────────────────────────────────────────────────────────────


class StatView(BaseModel):
    value: int | None
    coverage: float
    trusted: bool
    # Set while there is too little to go on: "4 of 6 weeks".
    progress: str | None


class StatsResponse(BaseModel):
    as_of: date
    strength: StatView
    stamina: StatView


class PartView(BaseModel):
    label: str
    display: str
    detail: str
    points: int


class HistoryPoint(BaseModel):
    date: date
    value: int


class StatDetailResponse(BaseModel):
    as_of: date
    stat: StatView
    # Seven days ago, so the change can be shown next to the number.
    previous: int | None
    parts: list[PartView]
    history: list[HistoryPoint]


def stat_view(stat: Stat) -> StatView:
    return StatView(
        value=round(stat.value) if stat.value is not None else None,
        coverage=round(stat.coverage, 2),
        trusted=stat.trusted,
        progress=None if stat.trusted else stat.progress,
    )


async def stats_for(session: AsyncSession, user: AppUser, day: date | None = None) -> StatsResponse:
    day = day or clock.today(user.timezone)
    inputs = await load(session, user_id=user.id, start=day, end=day)
    return StatsResponse(
        as_of=day,
        strength=stat_view(inputs.strength(day)),
        stamina=stat_view(inputs.stamina(day)),
    )


@router.get("/stats", response_model=StatsResponse)
async def stats(
    user: CurrentUserDep,
    session: SessionDep,
    day: Annotated[date | None, Query(alias="date", description="Default: today")] = None,
) -> StatsResponse:
    """The stats as they stand today, or as they stood on an earlier day."""
    if day is not None and day > clock.today(user.timezone):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "that day hasn't happened yet")
    return await stats_for(session, user, day)


def strength_parts(inputs: Inputs, day: date) -> list[PartView]:
    stat = inputs.strength(day)
    parts = [
        PartView(
            label=PATTERN_LABELS[best.pattern],
            display=f"{fmt.number(best.one_rep_max)} kg",
            detail=f"{best.label} · {best.ratio:.2f}× bodyweight",
            points=round(best.points),
        )
        for best in stat.bests
    ]
    weight = inputs.bodyweight(day)
    if stat.value is not None and weight:
        volume = weekly_volume(inputs.lifts, weight[0], day)
        parts.append(
            PartView(
                label="Weekly volume",
                display=f"{volume:.0f}× bodyweight",
                detail="weight × reps a week, over the last four weeks",
                points=round(stat.parts["volume"]),
            )
        )
    return parts


def stamina_parts(inputs: Inputs, day: date) -> list[PartView]:
    stat = inputs.stamina(day)
    out: list[PartView] = []
    if "vo2max" in stat.parts:
        value = [v for d, v in inputs.vo2max_trend if d <= day][-1]
        out.append(
            PartView(
                label="VO₂max",
                display=fmt.number(value, places=1),
                detail="how much oxygen you can use, smoothed",
                points=round(stat.parts["vo2max"]),
            )
        )
    if "fitness" in stat.parts:
        value = [v for d, v, _ in inputs.fitness if d <= day][-1]
        out.append(
            PartView(
                label="Fitness",
                display=fmt.number(value),
                detail="training load carried over 42 days",
                points=round(stat.parts["fitness"]),
            )
        )
    if "race" in stat.parts and inputs.goal is not None:
        predicted = inputs.prediction(day)
        assert predicted is not None and inputs.goal.race_target_s is not None
        out.append(
            PartView(
                label=RACES[inputs.goal.race_distance or ""][1],
                display=fmt_clock(predicted),
                detail=f"predicted today · goal {fmt_clock(inputs.goal.race_target_s)}",
                points=round(stat.parts["race"]),
            )
        )
    return out


def fmt_clock(seconds: float) -> str:
    hours, rest = divmod(round(seconds), 3600)
    minutes, left = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{left:02d}" if hours else f"{minutes}:{left:02d}"


@router.get("/stats/{name}", response_model=StatDetailResponse)
async def stat_detail(
    name: Literal["strength", "stamina"], user: CurrentUserDep, session: SessionDep
) -> StatDetailResponse:
    day = clock.today(user.timezone)
    first = day - timedelta(weeks=HISTORY_WEEKS - 1)
    inputs = await load(session, user_id=user.id, start=first, end=day)
    evaluate = inputs.strength if name == "strength" else inputs.stamina

    history = []
    for week in range(HISTORY_WEEKS):
        then = first + timedelta(weeks=week)
        stat = evaluate(then)
        if stat.trusted and stat.value is not None:
            history.append(HistoryPoint(date=then, value=round(stat.value)))
    before = evaluate(day - timedelta(days=7))
    return StatDetailResponse(
        as_of=day,
        stat=stat_view(evaluate(day)),
        previous=round(before.value) if before.trusted and before.value is not None else None,
        parts=(strength_parts if name == "strength" else stamina_parts)(inputs, day),
        history=history,
    )


# ── activities ──────────────────────────────────────────────────────────────────


class ActivityView(BaseModel):
    id: str
    date: date
    name: str
    # Garmin's own type key, which is what a skill's source is matched on.
    type: str
    started_at: str
    # Moving time: standing at a crossing is not practice.
    seconds: int
    duration: str
    distance: str | None
    avg_hr: str | None
    # All the weight moved in a gym session. Only the log looks it up.
    volume_kg: int | None = None


class ActivitiesResponse(BaseModel):
    start: date
    end: date
    activities: list[ActivityView]


class ActivityType(BaseModel):
    type: str
    label: str
    count: int


class ActivityLogResponse(BaseModel):
    activities: list[ActivityView]
    more: bool
    # Every type this person has, most frequent first.
    types: list[ActivityType]


def type_label(kind: str) -> str:
    return kind.replace("_", " ").capitalize()


def seconds_of(row: Activity) -> float:
    # Strength work barely moves the GPS, so its moving time reads near zero.
    return (row.moving_duration_s if row.distance_m else None) or row.duration_s or 0


def activity_view(row: Activity, timezone: str) -> ActivityView:
    assert row.started_at is not None  # every query here leaves out the undated
    kind = row.activity_type or "other"
    seconds = seconds_of(row)
    return ActivityView(
        id=row.external_id,
        date=clock.day_of(row.started_at, timezone),
        name=row.name or type_label(kind),
        type=kind,
        started_at=row.started_at.isoformat(),
        seconds=min(round(seconds), WHOLE_DAY_S),
        duration=fmt.duration(seconds),
        distance=f"{row.distance_m / 1000:.1f} km" if row.distance_m else None,
        avg_hr=f"{round(row.avg_hr)} bpm" if row.avg_hr else None,
    )


async def activities_between(
    session: AsyncSession, user: AppUser, start: date, end: date
) -> ActivitiesResponse:
    begin, finish = clock.bounds(start, end, user.timezone)
    rows = await session.scalars(
        select(Activity)
        .where(
            Activity.user_id == user.id,
            Activity.started_at >= begin,
            Activity.started_at < finish,
        )
        .order_by(Activity.started_at.desc())
    )
    views = [activity_view(row, user.timezone) for row in rows]
    return ActivitiesResponse(start=start, end=end, activities=views)


def activity_range(day: date | None, until: date | None, timezone: str) -> tuple[date, date]:
    end = until or day or clock.today(timezone)
    start = day or end - timedelta(days=6)
    if end < start or (end - start).days >= MAX_ACTIVITY_DAYS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"ask for between 1 and {MAX_ACTIVITY_DAYS} days",
        )
    return start, end


@router.get("/activities", response_model=ActivitiesResponse)
async def activities(
    user: CurrentUserDep,
    session: SessionDep,
    day: Annotated[date | None, Query(alias="date", description="Default: the last week")] = None,
    until: Annotated[date | None, Query(description="Last day; default: `date` alone")] = None,
) -> ActivitiesResponse:
    return await activities_between(session, user, *activity_range(day, until, user.timezone))


@router.get("/activities/log", response_model=ActivityLogResponse)
async def activity_log(
    user: CurrentUserDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before: Annotated[AwareDatetime | None, Query(description="Only those started earlier")] = None,
    kind: Annotated[str | None, Query(alias="type", max_length=64)] = None,
) -> ActivityLogResponse:
    """Every activity there is, newest first, a page at a time."""
    mine = (Activity.user_id == user.id, Activity.started_at.is_not(None))
    known = func.coalesce(Activity.activity_type, "other")
    counts = await session.execute(
        select(known, func.count())
        .where(*mine)
        .group_by(known)
        .order_by(func.count().desc(), known)
    )
    statement = select(Activity).where(*mine)
    if before is not None:
        statement = statement.where(Activity.started_at < before)
    if kind is not None:
        statement = statement.where(known == kind)
    rows = list(
        await session.scalars(statement.order_by(Activity.started_at.desc()).limit(limit + 1))
    )
    page = [activity_view(row, user.timezone) for row in rows[:limit]]
    lifted = await gym.volumes(
        session,
        user_id=user.id,
        activity_ids=[a.id for a in page if a.type in STRENGTH_TYPES],
    )
    for view in page:
        view.volume_kg = lifted.get(view.id)
    return ActivityLogResponse(
        activities=page,
        more=len(rows) > limit,
        types=[ActivityType(type=t, label=type_label(t), count=n) for t, n in counts],
    )


# ── what only the person knows ──────────────────────────────────────────────────


class BodySettings(BaseModel):
    timezone: str
    race_distance: str | None
    race_target_s: int | None
    race_date: date | None
    # The weight Strength uses today, and where it came from.
    bodyweight_kg: float | None
    bodyweight_source: Literal["scale", "manual"] | None


class BodySettingsUpdate(BaseModel):
    """Only the fields sent are changed. Sending null clears one."""

    timezone: str | None = Field(default=None, max_length=64)
    race_distance: Literal["5k", "10k", "half", "marathon"] | None = None
    race_target_s: int | None = Field(default=None, ge=600, le=12 * 3600)
    race_date: date | None = None
    bodyweight_kg: float | None = Field(default=None, ge=25, le=300)


async def _settings(session: AsyncSession, user_id: uuid.UUID, timezone: str) -> BodySettings:
    day = clock.today(timezone)
    inputs = await load(session, user_id=user_id, start=day, end=day)
    goal, weight = inputs.goal, inputs.bodyweight(day)
    typed = bool(
        weight and goal and goal.bodyweight_kg == weight[0] and goal.bodyweight_on == weight[1]
    )
    return BodySettings(
        timezone=timezone,
        race_distance=goal.race_distance if goal else None,
        race_target_s=goal.race_target_s if goal else None,
        race_date=goal.race_date if goal else None,
        bodyweight_kg=round(weight[0], 1) if weight else None,
        bodyweight_source=None if weight is None else "manual" if typed else "scale",
    )


@router.get("/body/settings", response_model=BodySettings)
async def read_settings(user: CurrentUserDep, session: SessionDep) -> BodySettings:
    return await _settings(session, user.id, user.timezone)


@router.put("/body/settings", response_model=BodySettings)
async def write_settings(
    body: BodySettingsUpdate, user: CurrentUserDep, session: SessionDep
) -> BodySettings:
    sent = body.model_dump(exclude_unset=True)
    if "timezone" in sent:
        name = sent.pop("timezone")
        if not name or not clock.is_zone(name):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "unknown timezone")
        user.timezone = name
    if sent:
        goal = await session.get(UserGoal, user.id)
        if goal is None:
            goal = UserGoal(user_id=user.id)
            session.add(goal)
        for key, value in sent.items():
            setattr(goal, key, value)
        if "bodyweight_kg" in sent:
            goal.bodyweight_on = (
                clock.today(user.timezone) if sent["bodyweight_kg"] is not None else None
            )
        if (goal.race_distance is None) != (goal.race_target_s is None):
            await session.rollback()
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, "a race goal needs a distance and a time"
            )
    timezone, user_id = user.timezone, user.id
    await session.commit()
    return await _settings(session, user_id, timezone)
