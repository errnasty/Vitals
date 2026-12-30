"""One year of training, added up."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import select

from vitals import clock
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.body import ActivityView, activity_view, seconds_of, type_label
from vitals.db.models import Activity, GymSet, GymWorkout
from vitals.gym import catalogue
from vitals.gym import log as gym

router = APIRouter(tags=["year"])

MOST_KINDS = 4
MOST_LIFTS = 3
# What someone lifted when they began, against their best.
BEGINNING = timedelta(days=30)


class KindView(BaseModel):
    type: str
    label: str
    count: int
    seconds: int
    distance_m: int


class LiftView(BaseModel):
    label: str
    weight_kg: float
    reps: int | None
    date: date
    # How much more than in their first month of it. None for a lift that began later than that.
    gained_kg: float | None


class YearResponse(BaseModel):
    year: int
    activities: int
    seconds: int
    active_days: int
    kinds: list[KindView]
    longest_run: ActivityView | None
    gym_sessions: int
    lifted_kg: int
    lifts: list[LiftView]


@router.get("/year", response_model=YearResponse)
async def year(
    user: CurrentUserDep,
    session: SessionDep,
    year: Annotated[int, Query(ge=2000, le=2100)],
) -> YearResponse:
    first, last = date(year, 1, 1), date(year, 12, 31)
    begin, until = clock.bounds(first, last, user.timezone)
    rows = list(
        await session.scalars(
            select(Activity).where(
                Activity.user_id == user.id,
                Activity.started_at >= begin,
                Activity.started_at < until,
            )
        )
    )
    kinds: dict[str, KindView] = {}
    days: set[date] = set()
    for row in rows:
        assert row.started_at is not None  # filtered above
        kind = row.activity_type or "other"
        held = kinds.setdefault(
            kind, KindView(type=kind, label=type_label(kind), count=0, seconds=0, distance_m=0)
        )
        held.count += 1
        held.seconds += round(seconds_of(row))
        held.distance_m += round(row.distance_m or 0)
        days.add(clock.day_of(row.started_at, user.timezone))
    runs = [r for r in rows if "run" in (r.activity_type or "") and r.distance_m]

    sets = (
        await session.execute(
            select(
                GymWorkout.id,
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
                GymWorkout.performed_on >= first,
                GymWorkout.performed_on <= last,
            )
        )
    ).all()
    lifts: dict[str, list[tuple[date, float, int | None]]] = {}
    for _, day, category, exercise, reps, weight in sets:
        # A set the watch couldn't name says nothing about a lift.
        if weight and catalogue.find(category, exercise):
            lifts.setdefault(catalogue.label_for(category, exercise), []).append(
                (day, weight, reps)
            )

    def best(label: str) -> LiftView:
        done = sorted(lifts[label])
        top = max(done, key=lambda s: (s[1], s[2] or 0, s[0]))
        began = done[0][0]
        opening = max(w for d, w, _ in done if d <= began + BEGINNING)
        later = done[-1][0] > began + BEGINNING
        return LiftView(
            label=label,
            weight_kg=top[1],
            reps=top[2],
            date=top[0],
            gained_kg=round(top[1] - opening, 1) if later else None,
        )

    return YearResponse(
        year=year,
        activities=len(rows),
        seconds=sum(k.seconds for k in kinds.values()),
        active_days=len(days),
        kinds=sorted(kinds.values(), key=lambda k: -k.seconds)[:MOST_KINDS],
        longest_run=(
            activity_view(max(runs, key=lambda r: r.distance_m or 0), user.timezone)
            if runs
            else None
        ),
        gym_sessions=len({s[0] for s in sets}),
        lifted_kg=round(sum(gym.lifted(s[2], s[3], s[5] or 0, s[4] or 0) for s in sets)),
        lifts=[best(label) for label in sorted(lifts, key=lambda x: -len(lifts[x]))[:MOST_LIFTS]],
    )
