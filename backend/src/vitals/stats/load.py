"""Reading what the stats need, once, and evaluating them for any number of days."""

from __future__ import annotations

import uuid
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals.analytics import canonical as gold
from vitals.db.models import DerivedDaily, GymSet, GymWorkout, UserGoal
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import Point, daily_series
from vitals.stats import compute
from vitals.stats.compute import Lift, Stat

RACES = {
    "5k": (silver.RACE_PREDICTION_5K, "5 km"),
    "10k": (silver.RACE_PREDICTION_10K, "10 km"),
    "half": (silver.RACE_PREDICTION_HALF, "Half marathon"),
    "marathon": (silver.RACE_PREDICTION_MARATHON, "Marathon"),
}
# How old a reading may be and still describe today.
STALE_WEIGHT_DAYS = 180
STALE_VO2MAX_DAYS = 60
STALE_FITNESS_DAYS = 7
STALE_RACE_DAYS = 30
WEEKS_LOOKBACK = 84


@dataclass
class Inputs:
    lifts: list[Lift]
    weights: list[Point]
    vo2max: list[Point]
    vo2max_trend: list[tuple[date, float]]
    fitness: list[tuple[date, float, float]]
    races: list[Point]
    goal: UserGoal | None

    def bodyweight(self, day: date) -> tuple[float, date] | None:
        """The scale if it has spoken recently, otherwise what was typed in."""
        measured = _latest([(p.calendar_date, p.value) for p in self.weights], day)
        typed = None
        if self.goal is not None and self.goal.bodyweight_kg and self.goal.bodyweight_on:
            typed = (self.goal.bodyweight_on, self.goal.bodyweight_kg)
        fresh = measured is not None and (day - measured[0]).days <= STALE_WEIGHT_DAYS
        if measured and fresh and (typed is None or typed[0] <= measured[0]):
            return measured[1], measured[0]
        if typed is not None:
            return typed[1], typed[0]
        return (measured[1], measured[0]) if measured else None

    def strength(self, day: date) -> Stat:
        weight = self.bodyweight(day)
        return compute.strength(self.lifts, weight[0] if weight else None, day)

    def prediction(self, day: date) -> float | None:
        held = _latest([(p.calendar_date, p.value) for p in self.races], day)
        return held[1] if held and (day - held[0]).days <= STALE_RACE_DAYS else None

    def stamina(self, day: date) -> Stat:
        trend = _latest(self.vo2max_trend, day)
        vo2max = trend[1] if trend and (day - trend[0]).days <= STALE_VO2MAX_DAYS else None
        load = _latest([(d, (v, c)) for d, v, c in self.fitness], day)
        if load and (day - load[0]).days > STALE_FITNESS_DAYS:
            load = None
        weeks = {
            (day - p.calendar_date).days // 7
            for p in self.vo2max
            if day - timedelta(days=WEEKS_LOOKBACK) < p.calendar_date <= day
        }
        predicted = self.prediction(day)
        target = self.goal.race_target_s if self.goal else None
        return compute.stamina(
            vo2max=vo2max,
            vo2max_weeks=len(weeks),
            fitness=load[1][0] if load else None,
            fitness_coverage=load[1][1] if load else 0.0,
            race_ratio=target / predicted if target and predicted else None,
        )


def _latest[T](series: Sequence[tuple[date, T]], day: date) -> tuple[date, T] | None:
    index = bisect_right([d for d, _ in series], day)
    return series[index - 1] if index else None


async def load(session: AsyncSession, *, user_id: uuid.UUID, start: date, end: date) -> Inputs:
    """Enough to evaluate both stats on every day from `start` to `end`."""
    since = start - timedelta(days=WEEKS_LOOKBACK)
    goal = await session.get(UserGoal, user_id)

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
            GymWorkout.performed_on > since,
            GymWorkout.performed_on <= end,
        )
    )
    derived = (
        await session.execute(
            select(
                DerivedDaily.metric,
                DerivedDaily.calendar_date,
                DerivedDaily.value,
                DerivedDaily.coverage,
            )
            .where(
                DerivedDaily.user_id == user_id,
                DerivedDaily.metric.in_((gold.CTL, gold.VO2MAX_TREND)),
                DerivedDaily.calendar_date > since,
                DerivedDaily.calendar_date <= end,
            )
            .order_by(DerivedDaily.calendar_date)
        )
    ).all()

    async def series(metric: str, first: date) -> list[Point]:
        return await daily_series(session, user_id=user_id, metric=metric, start=first, end=end)

    race = RACES.get(goal.race_distance or "") if goal else None
    return Inputs(
        lifts=[Lift(*row) for row in sets],
        weights=await series(silver.WEIGHT, start - timedelta(days=STALE_WEIGHT_DAYS)),
        vo2max=await series(silver.VO2MAX_RUNNING, since)
        or await series(silver.VO2MAX_CYCLING, since),
        vo2max_trend=[(d, v) for m, d, v, _ in derived if m == gold.VO2MAX_TREND],
        fitness=[(d, v, c) for m, d, v, c in derived if m == gold.CTL],
        races=await series(race[0], since) if race else [],
        goal=goal,
    )
