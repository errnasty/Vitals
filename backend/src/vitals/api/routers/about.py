"""What the app's Ask may read about someone's body, as sentences a model can quote.

Every number is worked out here and arrives with its unit and its date, because a model
handed a bare `52` will decide for itself what it was. Totals are complete rather than
sampled, so "how far did I run in March" is read off a line and never added up. The notes
a person writes on their days are left out: those are never shown to a model.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals import clock
from vitals.api import format as fmt
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.body import (
    PartView,
    activity_view,
    fmt_clock,
    stamina_parts,
    strength_parts,
    type_label,
)
from vitals.db.models import (
    Activity,
    AppUser,
    GymSet,
    GymWorkout,
    PersonalRecord,
    VitalsScore,
)
from vitals.gym import catalogue
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import daily_series
from vitals.sources.files.sports import on_foot
from vitals.stats.compute import Stat, one_rep_max
from vitals.stats.load import RACES, Inputs, load

router = APIRouter(tags=["about"])

MONTHS = 24
READING_MONTHS = 13
RECENT_ACTIVITIES = 25
RECENT_SESSIONS = 8
MOST_EXERCISES = 30
# A pace over less than this says more about the GPS than the runner.
PACED_FROM_M = 3000

READINGS = (
    (silver.SLEEP_DURATION, "sleep"),
    (silver.RESTING_HR, "resting heart rate"),
    (silver.HRV_OVERNIGHT_AVG, "overnight HRV"),
    (silver.STEPS, "steps"),
    (silver.STRESS_AVG, "stress"),
    (silver.WEIGHT, "weight"),
    (silver.VO2MAX_RUNNING, "VO2max"),
)


class Section(BaseModel):
    title: str
    lines: list[str]


class AboutResponse(BaseModel):
    as_of: date
    sections: list[Section]


@router.get("/about", response_model=AboutResponse)
async def about(user: CurrentUserDep, session: SessionDep) -> AboutResponse:
    today = clock.today(user.timezone)
    activities = list(
        await session.scalars(
            select(Activity)
            .where(Activity.user_id == user.id, Activity.started_at.is_not(None))
            .order_by(Activity.started_at.desc())
        )
    )
    sections = [
        Section(title=title, lines=lines)
        for title, lines in (
            ("Strength and Stamina, each out of 100", await _stats(session, user, today)),
            ("Sleep, heart and weight", await _readings(session, user.id, today)),
            ("Activities, by month", _months(activities, user, today)),
            ("Activities, all time", _all_time(activities, user)),
            ("Latest activities", _latest(activities, user)),
            ("Personal records", await _records(session, user.id)),
            ("Gym: best set of each exercise", await _exercises(session, user.id)),
            ("Gym: latest sessions", await _sessions(session, user.id)),
        )
        if lines
    ]
    return AboutResponse(as_of=today, sections=sections)


async def for_the_plan(session: AsyncSession, user: AppUser, today: date) -> list[Section]:
    """The part of this a training plan needs: how they are now, and the last sessions."""
    recent = list(
        await session.scalars(
            select(Activity)
            .where(Activity.user_id == user.id, Activity.started_at.is_not(None))
            .order_by(Activity.started_at.desc())
            .limit(RECENT_ACTIVITIES)
        )
    )
    readings = await _readings(session, user.id, today)
    sections = {
        "Strength and Stamina, each out of 100": await _stats(session, user, today),
        "Sleep, heart and weight": [line for line in readings if " averages: " not in line],
        "Latest activities": _latest(recent, user),
        "Gym: latest sessions": await _sessions(session, user.id),
    }
    return [Section(title=title, lines=lines) for title, lines in sections.items() if lines]


async def _stats(session: AsyncSession, user: AppUser, today: date) -> list[str]:
    then = today - timedelta(days=90)
    inputs = await load(session, user_id=user.id, start=then, end=today)
    lines = _stat("Strength", inputs.strength(today), inputs.strength(then))
    lines += _parts(strength_parts(inputs, today))
    lines += _stat("Stamina", inputs.stamina(today), inputs.stamina(then))
    lines += _parts(stamina_parts(inputs, today))
    score = await session.scalar(
        select(VitalsScore)
        .where(
            VitalsScore.user_id == user.id,
            VitalsScore.trusted,
            VitalsScore.calendar_date > today - timedelta(days=7),
        )
        .order_by(VitalsScore.calendar_date.desc())
        .limit(1)
    )
    if score is not None:
        lines.append(f"Readiness: {round(score.score)} out of 100 on {score.calendar_date}")
    lines += _goal(inputs, today)
    return lines


def _stat(name: str, now: Stat, before: Stat) -> list[str]:
    if now.value is None or not now.trusted:
        return [f"{name}: not enough data for a score yet (so far: {now.progress})"]
    said = f"{name}: {round(now.value)} out of 100"
    if before.trusted and before.value is not None:
        said += f"; 90 days ago {round(before.value)}"
    return [said]


def _parts(parts: Iterable[PartView]) -> list[str]:
    return [f"- {p.label}: {p.display} ({p.detail}), worth {p.points} of 100" for p in parts]


def _goal(inputs: Inputs, today: date) -> list[str]:
    goal = inputs.goal
    if goal is None or goal.race_distance not in RACES:
        return []
    said = f"Race goal: {RACES[goal.race_distance][1]}"
    if goal.race_target_s:
        said += f" in {fmt_clock(goal.race_target_s)}"
    if goal.race_date:
        said += f" on {goal.race_date} ({(goal.race_date - today).days} days from today)"
    predicted = inputs.prediction(today)
    if predicted is not None:
        said += f"; predicted today: {fmt_clock(predicted)}"
    return [said]


async def _readings(session: AsyncSession, user_id: uuid.UUID, today: date) -> list[str]:
    first = (today.replace(day=1) - timedelta(days=31 * (READING_MONTHS - 1))).replace(day=1)
    lines: list[str] = []
    monthly: dict[str, list[str]] = defaultdict(list)
    for metric, label in READINGS:
        points = await daily_series(session, user_id=user_id, metric=metric, start=first, end=today)
        if not points:
            continue
        unit = silver.unit_for(metric)
        by_month: dict[str, list[float]] = defaultdict(list)
        for point in points:
            by_month[f"{point.calendar_date:%Y-%m}"].append(point.value)
        for month, values in by_month.items():
            monthly[month].append(f"{label} {_read(sum(values) / len(values), unit)}")
        week = [p.value for p in points if p.calendar_date > today - timedelta(days=7)]
        last = points[-1]
        said = f"{label.capitalize()}: {_read(last.value, unit)} on {last.calendar_date}"
        if len(week) > 1:
            said += f"; average of the last 7 days {_read(sum(week) / len(week), unit)}"
        lines.append(said)
    return lines + [
        f"{month} averages: {', '.join(monthly[month])}" for month in sorted(monthly, reverse=True)
    ]


def _read(value: float, unit: str) -> str:
    return fmt.metric(value, unit) if unit != "bpm" else f"{round(value)} bpm"


@dataclass
class _Total:
    count: int = 0
    metres: float = 0.0
    seconds: float = 0.0
    climb: float = 0.0
    longest: float = 0.0
    rows: list[Activity] = field(default_factory=list)

    def add(self, row: Activity) -> None:
        self.count += 1
        self.metres += row.distance_m or 0
        self.seconds += _seconds(row)
        self.climb += row.elevation_gain_m or 0
        self.rows.append(row)

    def said(self, kind: str) -> str:
        parts = [f"{self.count} {'time' if self.count == 1 else 'times'}"]
        if self.metres:
            parts.append(f"{self.metres / 1000:.1f} km")
        parts.append(fmt.duration(self.seconds))
        return f"{type_label(kind)} {', '.join(parts)}"


def _seconds(row: Activity) -> float:
    return (row.moving_duration_s if row.distance_m else None) or row.duration_s or 0


def _months(activities: list[Activity], user: AppUser, today: date) -> list[str]:
    since = f"{today - timedelta(days=round(30.44 * (MONTHS - 1))):%Y-%m}"
    totals: dict[str, dict[str, _Total]] = defaultdict(lambda: defaultdict(_Total))
    for row in activities:
        assert row.started_at is not None
        month = f"{clock.day_of(row.started_at, user.timezone):%Y-%m}"
        if month >= since:
            totals[month][row.activity_type or "other"].add(row)
    return [f"{month}: {_listed(totals[month])}" for month in sorted(totals, reverse=True)]


def _listed(kinds: dict[str, _Total]) -> str:
    ordered = sorted(kinds.items(), key=lambda item: -item[1].count)
    return "; ".join(total.said(kind) for kind, total in ordered)


def _all_time(activities: list[Activity], user: AppUser) -> list[str]:
    totals: dict[str, _Total] = defaultdict(_Total)
    for row in activities:
        totals[row.activity_type or "other"].add(row)
    lines = []
    for kind, total in sorted(totals.items(), key=lambda item: -item[1].count):
        first = min(_day(row, user) for row in total.rows)
        said = f"{total.said(kind)}, since {first}"
        far = max(total.rows, key=lambda r: r.distance_m or 0)
        if far.distance_m:
            said += f"; longest {far.distance_m / 1000:.1f} km on {_day(far, user)}"
        paced = [r for r in total.rows if (r.distance_m or 0) >= PACED_FROM_M and _seconds(r)]
        if on_foot(kind) and paced:
            quick = min(paced, key=lambda r: _seconds(r) / (r.distance_m or 1))
            metres = quick.distance_m or 1
            said += (
                f"; fastest average pace over at least {PACED_FROM_M // 1000} km "
                f"{fmt_clock(1000 * _seconds(quick) / metres)} per km "
                f"({metres / 1000:.1f} km on {_day(quick, user)})"
            )
        lines.append(said)
    return lines


def _day(row: Activity, user: AppUser) -> date:
    assert row.started_at is not None  # the undated are never loaded
    return clock.day_of(row.started_at, user.timezone)


def _latest(activities: list[Activity], user: AppUser) -> list[str]:
    lines = []
    for row in activities[:RECENT_ACTIVITIES]:
        view = activity_view(row, user.timezone)
        parts = [view.name, type_label(view.type), view.distance, view.duration, view.avg_hr]
        lines.append(f"{view.date}: {', '.join(dict.fromkeys(p for p in parts if p))}")
    return lines


async def _records(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    rows = await session.scalars(
        select(PersonalRecord)
        .where(PersonalRecord.user_id == user_id, PersonalRecord.label.is_not(None))
        .order_by(PersonalRecord.type_id)
    )
    return [
        f"{row.label}: "
        + (fmt_clock(row.value) if row.unit == "s" else f"{row.value / 1000:.2f} km")
        + (f" on {row.achieved_at.date()}" if row.achieved_at else "")
        for row in rows
    ]


def _set(row: GymSet) -> str:
    if row.weight_kg and row.reps:
        return f"{row.weight_kg:g} kg × {row.reps}"
    if row.reps:
        return f"{row.reps} reps"
    return f"{row.weight_kg:g} kg" if row.weight_kg else fmt.duration(row.duration_s)


async def _exercises(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    rows = await session.execute(
        select(GymSet, GymWorkout.performed_on)
        .join(GymWorkout, GymWorkout.id == GymSet.workout_id)
        .where(GymSet.user_id == user_id, GymWorkout.hidden.is_(False))
    )
    sets: dict[str, list[tuple[GymSet, date]]] = defaultdict(list)
    for row, day in rows.all():
        if row.reps or row.weight_kg:
            sets[catalogue.label_for(row.category, row.exercise)].append((row, day))

    def worth(pair: tuple[GymSet, date]) -> tuple[float, int]:
        row = pair[0]
        heavy = one_rep_max(row.weight_kg, row.reps) if row.weight_kg and row.reps else 0.0
        return heavy, row.reps or 0

    def days(name: str) -> int:
        return len({day for _, day in sets[name]})

    lines = []
    for name in sorted(sets, key=days, reverse=True)[:MOST_EXERCISES]:
        best, day = max(sets[name], key=worth)
        count = days(name)
        lines.append(
            f"{name}: {_set(best)} on {day} ({count} {'session' if count == 1 else 'sessions'})"
        )
    return lines


async def _sessions(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    workouts = await session.scalars(
        select(GymWorkout)
        .where(GymWorkout.user_id == user_id, GymWorkout.hidden.is_(False))
        .order_by(GymWorkout.performed_on.desc(), GymWorkout.started_at.desc().nulls_last())
        .limit(RECENT_SESSIONS)
    )
    lines = []
    for workout in workouts:
        done: dict[str, list[str]] = defaultdict(list)
        for row in workout.sets:
            done[catalogue.label_for(row.category, row.exercise)].append(_set(row))
        what = "; ".join(f"{name} {', '.join(sets)}" for name, sets in done.items())
        lines.append(f"{workout.performed_on}: {what or workout.name or 'no sets written down'}")
    return lines
