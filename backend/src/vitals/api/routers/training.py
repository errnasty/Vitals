"""Training over days: what is planned next, and what was done and slept until now."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import select

from vitals import clock, training
from vitals.api import format as fmt
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.body import seconds_of
from vitals.db.models import Activity
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import daily_series

router = APIRouter(tags=["training"])

DAYS_AHEAD = 7


class DayView(BaseModel):
    date: date
    # The night that ended that morning.
    asleep_s: int | None
    # Moving time, walks aside. None when nothing is known about the day.
    trained_s: int | None


class DaysResponse(BaseModel):
    days: list[DayView]


class PlannedView(BaseModel):
    date: date
    name: str | None
    type: str | None
    duration: str | None
    distance: str | None
    rest: bool
    race: bool
    activity_id: str | None
    workout_id: str | None = None


class PlanResponse(BaseModel):
    today: date
    # What the plan is called, when they all belong to one.
    name: str | None
    workouts: list[PlannedView]


def planned_view(p: training.Planned) -> PlannedView:
    return PlannedView(
        date=p.day,
        name=p.name,
        type=p.kind,
        duration=fmt.duration(p.duration_s) if p.duration_s else None,
        distance=f"{p.distance_m / 1000:.1f} km" if p.distance_m else None,
        rest=p.rest,
        race=p.race,
        activity_id=p.activity_id,
        workout_id=p.workout_id,
    )


@router.get("/training-plan", response_model=PlanResponse)
async def training_plan(user: CurrentUserDep, session: SessionDep) -> PlanResponse:
    """Today and the six days after it. Empty without a plan."""
    today = clock.today(user.timezone)
    planned = await training.load(
        session,
        user_id=user.id,
        timezone=user.timezone,
        start=today,
        end=today + timedelta(days=DAYS_AHEAD - 1),
    )
    names = {p.plan for p in planned if p.plan}
    return PlanResponse(
        today=today,
        name=names.pop() if len(names) == 1 else None,
        workouts=[planned_view(p) for p in planned],
    )


@router.get("/days", response_model=DaysResponse)
async def days(
    user: CurrentUserDep,
    session: SessionDep,
    days: Annotated[int, Query(ge=1, le=366)] = 180,
) -> DaysResponse:
    """Sleep and training by day, up to yesterday, from the first day anything is known."""
    today = clock.today(user.timezone)
    start, end = today - timedelta(days=days), today - timedelta(days=1)
    asleep = {
        p.calendar_date: round(p.value)
        for p in await daily_series(
            session, user_id=user.id, metric=silver.SLEEP_DURATION, start=start, end=end
        )
    }
    begin, until = clock.bounds(start, end, user.timezone)
    trained: dict[date, float] = {}
    for row in await session.scalars(
        select(Activity).where(
            Activity.user_id == user.id, Activity.started_at >= begin, Activity.started_at < until
        )
    ):
        assert row.started_at is not None  # filtered above
        day = clock.day_of(row.started_at, user.timezone)
        walked = "walk" in (row.activity_type or "")
        trained[day] = trained.get(day, 0) + (0 if walked else seconds_of(row))
    known = asleep.keys() | trained.keys()
    if not known:
        return DaysResponse(days=[])
    first = min(known)
    return DaysResponse(
        days=[
            DayView(
                date=day,
                asleep_s=asleep.get(day),
                trained_s=round(trained.get(day, 0)) if day in known else None,
            )
            for day in (first + timedelta(days=n) for n in range((end - first).days + 1))
        ]
    )
