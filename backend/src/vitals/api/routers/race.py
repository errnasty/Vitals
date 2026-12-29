"""The race someone is training for: the time left, this week's running, and their pace."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from vitals import clock, training
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.db.models import Activity
from vitals.stats.load import RACES, load

router = APIRouter(tags=["race"])

# Predictions wobble from day to day, so a change is only read off over a while.
LOOK_BACK = timedelta(days=56)
LEAST_APART = timedelta(days=14)
USUAL_WEEKS = 4


class PredictionView(BaseModel):
    seconds: int
    date: date


class RaceWeek(BaseModel):
    start: date
    done_m: int
    # From the plan when it says so, otherwise their usual week. None with neither.
    target_m: int | None
    source: Literal["plan", "usual"] | None


class RaceResponse(BaseModel):
    distance: str
    label: str
    target_s: int
    date: date | None
    days_left: int | None
    predicted: PredictionView | None
    earlier: PredictionView | None
    # there: fast enough already. on_pace, behind: if they go on improving as they have been.
    # None when there is too little to say, or the race has been.
    pace: Literal["there", "on_pace", "behind"] | None
    week: RaceWeek


def judge(
    target: float, now: PredictionView | None, earlier: PredictionView | None, days_left: int | None
) -> Literal["there", "on_pace", "behind"] | None:
    if now is None or (days_left is not None and days_left < 0):
        return None
    if now.seconds <= target:
        return "there"
    if days_left is None or earlier is None:
        return None
    a_day = (earlier.seconds - now.seconds) / (now.date - earlier.date).days
    return "on_pace" if now.seconds - max(0.0, a_day) * days_left <= target else "behind"


@router.get("/race", response_model=RaceResponse | None)
async def race(user: CurrentUserDep, session: SessionDep) -> RaceResponse | None:
    """None without a race goal."""
    today = clock.today(user.timezone)
    inputs = await load(session, user_id=user.id, start=today, end=today)
    goal = inputs.goal
    if goal is None or goal.race_distance not in RACES or goal.race_target_s is None:
        return None

    now = earlier = None
    if inputs.prediction(today) is not None:
        last = [p for p in inputs.races if p.calendar_date <= today][-1]
        now = PredictionView(seconds=round(last.value), date=last.calendar_date)
        first = next((p for p in inputs.races if p.calendar_date >= now.date - LOOK_BACK), last)
        if now.date - first.calendar_date >= LEAST_APART:
            earlier = PredictionView(seconds=round(first.value), date=first.calendar_date)

    monday = today - timedelta(days=today.weekday())
    since = monday - timedelta(weeks=USUAL_WEEKS)
    begin, until = clock.bounds(since, today, user.timezone)
    runs = await session.execute(
        select(Activity.started_at, Activity.distance_m).where(
            Activity.user_id == user.id,
            Activity.activity_type.contains("run"),
            Activity.started_at >= begin,
            Activity.started_at < until,
        )
    )
    done = before = 0.0
    for started, metres in runs:
        if clock.day_of(started, user.timezone) >= monday:
            done += metres or 0
        else:
            before += metres or 0
    planned = sum(
        p.distance_m or 0
        for p in await training.load(
            session,
            user_id=user.id,
            timezone=user.timezone,
            start=monday,
            end=monday + timedelta(days=6),
        )
        if p.kind and "run" in p.kind
    )
    target, source = planned or before / USUAL_WEEKS, "plan" if planned else "usual"
    days_left = (goal.race_date - today).days if goal.race_date else None
    return RaceResponse(
        distance=goal.race_distance,
        label=RACES[goal.race_distance][1],
        target_s=goal.race_target_s,
        date=goal.race_date,
        days_left=days_left,
        predicted=now,
        earlier=earlier,
        pace=judge(goal.race_target_s, now, earlier, days_left),
        week=RaceWeek(
            start=monday,
            done_m=round(done),
            target_m=round(target) or None,
            source=source if round(target) else None,  # type: ignore[arg-type]
        ),
    )
