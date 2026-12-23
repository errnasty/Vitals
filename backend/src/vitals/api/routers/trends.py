"""The long view: how someone's training, recovery and body have changed, in words and lines."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vitals import clock
from vitals.analytics import canonical as gold
from vitals.api import format as fmt
from vitals.api import trends as t
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.body import seconds_of
from vitals.db.models import Activity, AppUser, DerivedDaily, GymSet, GymWorkout, VitalsScore
from vitals.gym import catalogue
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import daily_series
from vitals.stats.compute import MAX_REPS, one_rep_max

router = APIRouter(tags=["trends"])

# Long enough to say what is usual for someone, whatever period is on screen.
USUAL_DAYS = 180
WEEKS = {30: 8, 90: 13}
YEAR_OF_WEEKS = 52
SLEEP_NEEDED_H = 7.0
# A lift done this often in the period has a line worth drawing.
LIFT_SESSIONS = 3
MOST_LIFTS = 4
HIGHLIGHTS = 3
HOUR = 3600


class TrendPoint(BaseModel):
    date: date
    value: float
    text: str


class TrendView(BaseModel):
    key: str
    group: Literal["recovery", "fitness", "strength"]
    label: str
    latest: str
    # How it has moved since the start of the period. None with too little to compare.
    said: str | None
    tone: t.Tone | None
    # What the measure is, for whoever doesn't know.
    about: str | None
    # Where this person mostly is, to draw as a band.
    usual: tuple[float, float] | None
    # A line to aim for, and what it is.
    level: float | None
    level_label: str | None
    points: list[TrendPoint]


class WeekKind(BaseModel):
    kind: t.Kind
    hours: float


class Week(BaseModel):
    start: date
    total: str
    # "Running 2h 10m (24.3 km), Gym 1h 5m"
    detail: str
    kinds: list[WeekKind]


class KindView(BaseModel):
    kind: t.Kind
    label: str


class Training(BaseModel):
    said: str | None
    tone: t.Tone | None
    # The kinds there are any of, the most time first.
    kinds: list[KindView]
    weeks: list[Week]


class Highlight(BaseModel):
    label: str
    said: str
    tone: t.Tone


class TrendsResponse(BaseModel):
    days: int
    highlights: list[Highlight]
    training: Training | None
    trends: list[TrendView]


def _plain(unit: str, places: int = 0) -> Callable[[float], str]:
    return lambda value: f"{fmt.number(value, places=places)} {unit}".strip()


def _hours(value: float) -> str:
    return fmt.duration(value * HOUR)


SCORE = t.Measure("readiness", "Readiness", _plain(""), 4, 1, "How recovered you were, out of 100.")
SLEEP = t.Measure("sleep", "Sleep", _hours, 0.25, 1, "", more="more", less="less")
RESTING = t.Measure(
    "resting_hr",
    "Resting heart rate",
    _plain("bpm"),
    1.5,
    -1,
    "It drifts down as you get fitter, and up with tiredness, illness or alcohol.",
)
HRV = t.Measure(
    "hrv",
    "Overnight HRV",
    _plain("ms"),
    3,
    1,
    "How much the gap between heartbeats varies. Staying in or above your band means "
    "you're recovering well.",
)
FITNESS = t.Measure(
    "fitness",
    "Training base",
    _plain(""),
    3,
    1,
    "How much training you've built up over the last six weeks. Hard and long sessions add "
    "the most, and it fades when you rest.",
)
VO2MAX = t.Measure(
    "vo2max",
    "VO₂max",
    _plain("", 1),
    0.5,
    1,
    "How much oxygen you can use at full effort. Your watch works it out from pace and heart rate.",
)
WEIGHT = t.Measure(
    "weight",
    "Weight",
    _plain("kg", 1),
    0.5,
    0,
    "Smoothed over two weeks, because water moves a scale more than anything else.",
    more="heavier",
    less="lighter",
)
STEPS = t.Measure("steps", "Steps a day", _plain(""), 500, 1, "", more="more", less="fewer")


def _view(
    measure: t.Measure,
    group: Literal["recovery", "fitness", "strength"],
    line: t.Series,
    start: date,
    days: int,
    *,
    usual: bool = False,
    level: tuple[float, str] | None = None,
    about: str | None = None,
    compare: t.Series | None = None,
) -> tuple[TrendView, float] | None:
    """A trend and how far it moved. None without a line to draw."""
    points = [p for p in line if p[0] > start]
    if len(points) < 2:
        return None
    moved = t.change(measure, compare if compare is not None else points, start, days)
    return TrendView(
        key=measure.key,
        group=group,
        label=measure.label,
        latest=measure.say(points[-1][1]),
        said=moved.text if moved else None,
        tone=moved.tone if moved else None,
        about=about or measure.about or None,
        usual=t.band(line) if usual else None,
        level=level[0] if level else None,
        level_label=level[1] if level else None,
        points=[TrendPoint(date=d, value=round(v, 3), text=measure.say(v)) for d, v in points],
    ), moved.size if moved else 0.0


@router.get("/trends", response_model=TrendsResponse)
async def trends(
    user: CurrentUserDep,
    session: SessionDep,
    days: Annotated[int, Query(ge=7, le=365)] = 90,
) -> TrendsResponse:
    today = clock.today(user.timezone)
    start = today - timedelta(days=days)
    since = today - timedelta(days=max(days, USUAL_DAYS))

    async def daily(metric: str) -> t.Series:
        held = await daily_series(session, user_id=user.id, metric=metric, start=since, end=today)
        return [(p.calendar_date, p.value) for p in held]

    derived = await _derived(session, user.id, since, today)
    score = await _score(session, user.id, since, today)
    nights = [(day, value / HOUR) for day, value in await daily(silver.SLEEP_DURATION)]
    found = [
        _view(
            SLEEP,
            "recovery",
            t.smooth(nights),
            start,
            days,
            level=(SLEEP_NEEDED_H, "7 hours, the least most adults need"),
            about=_enough_sleep([(day, h) for day, h in nights if day > start]),
        ),
        _view(
            RESTING,
            "recovery",
            t.smooth(await daily(silver.RESTING_HR)),
            start,
            days,
            usual=True,
        ),
        _view(
            HRV,
            "recovery",
            t.smooth(await daily(silver.HRV_OVERNIGHT_AVG)),
            start,
            days,
            usual=True,
        ),
        _view(SCORE, "recovery", t.smooth(score), start, days),
        _view(FITNESS, "fitness", derived[gold.CTL], start, days),
        _view(VO2MAX, "fitness", derived[gold.VO2MAX_TREND], start, days),
        _view(STEPS, "fitness", t.smooth(await daily(silver.STEPS)), start, days),
        _view(WEIGHT, "fitness", derived[gold.WEIGHT_TREND], start, days),
        *await _lifts(session, user.id, start, today, days),
    ]
    drawn = [view for view in found if view is not None]
    training, jump = await _training(session, user, today, WEEKS.get(days, YEAR_OF_WEEKS))

    told = [
        (size, Highlight(label=view.label, said=view.said, tone=view.tone))
        for view, size in drawn
        if view.said and view.tone
    ]
    if training and training.said and training.tone:
        told.append((jump, Highlight(label="Training", said=training.said, tone=training.tone)))
    told.sort(key=lambda item: -item[0])
    return TrendsResponse(
        days=days,
        highlights=[highlight for _, highlight in told[:HIGHLIGHTS]],
        training=training,
        trends=[view for view, _ in drawn],
    )


def _enough_sleep(nights: t.Series) -> str | None:
    if not nights:
        return None
    enough = sum(hours >= SLEEP_NEEDED_H for _, hours in nights)
    return f"7 hours or more on {enough} of {len(nights)} nights."


async def _derived(
    session: AsyncSession, user_id: uuid.UUID, start: date, end: date
) -> dict[str, t.Series]:
    rows = await session.execute(
        select(DerivedDaily.metric, DerivedDaily.calendar_date, DerivedDaily.value)
        .where(
            DerivedDaily.user_id == user_id,
            DerivedDaily.metric.in_((gold.CTL, gold.VO2MAX_TREND, gold.WEIGHT_TREND)),
            DerivedDaily.calendar_date > start,
            DerivedDaily.calendar_date <= end,
        )
        .order_by(DerivedDaily.calendar_date)
    )
    held: dict[str, t.Series] = defaultdict(list)
    for metric, day, value in rows:
        held[metric].append((day, value))
    return held


async def _score(session: AsyncSession, user_id: uuid.UUID, start: date, end: date) -> t.Series:
    rows = await session.execute(
        select(VitalsScore.calendar_date, VitalsScore.score)
        .where(
            VitalsScore.user_id == user_id,
            VitalsScore.calendar_date > start,
            VitalsScore.calendar_date <= end,
        )
        .order_by(VitalsScore.calendar_date)
    )
    return [(day, value) for day, value in rows]


async def _lifts(
    session: AsyncSession, user_id: uuid.UUID, start: date, end: date, days: int
) -> list[tuple[TrendView, float] | None]:
    """The lifts done most often, by what their best set says could be lifted once."""
    rows = await session.execute(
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
            GymWorkout.performed_on > start,
            GymWorkout.performed_on <= end,
            GymSet.exercise.is_not(None),
            GymSet.reps.between(1, MAX_REPS),
            GymSet.weight_kg > 0,
        )
    )
    best: dict[str, dict[date, float]] = defaultdict(dict)
    category: dict[str, str | None] = {}
    for day, kind, name, reps, weight in rows:
        category[name] = kind
        best[name][day] = max(best[name].get(day, 0.0), one_rep_max(weight, reps))
    often = sorted(
        (item for item in best.items() if len(item[1]) >= LIFT_SESSIONS),
        key=lambda item: (-len(item[1]), item[0]),
    )[:MOST_LIFTS]
    views = []
    for name, by_day in often:
        line = sorted(by_day.items())
        measure = t.Measure(
            f"lift_{name.lower()}",
            catalogue.label_for(category[name], name),
            _plain("kg"),
            1.5,
            1,
            f"What your best set each day says you could lift once. {len(line)} sessions.",
            more="more",
            less="less",
        )
        views.append(_view(measure, "strength", line, start, days, compare=t.halves(line)))
    return views


async def _training(
    session: AsyncSession, user: AppUser, today: date, count: int
) -> tuple[Training | None, float]:
    first = t.monday(today) - timedelta(weeks=count - 1)
    begin, finish = clock.bounds(first, today, user.timezone)
    rows = list(
        await session.scalars(
            select(Activity).where(
                Activity.user_id == user.id,
                Activity.started_at >= begin,
                Activity.started_at < finish,
            )
        )
    )
    if not rows:
        return None, 0.0
    starts = [first + timedelta(weeks=n) for n in range(count)]
    seconds: dict[date, dict[t.Kind, float]] = {start: defaultdict(float) for start in starts}
    metres: dict[date, float] = defaultdict(float)
    for row in rows:
        assert row.started_at is not None  # the query leaves out the undated
        week = t.monday(clock.day_of(row.started_at, user.timezone))
        kind = t.kind_of(row.activity_type)
        # A watch left running all day is not a day's training.
        seconds[week][kind] += min(seconds_of(row), 24 * HOUR)
        if kind == "run":
            metres[week] += row.distance_m or 0
    said = t.training([sum(seconds[start].values()) for start in starts])
    spent = {kind: sum(week.get(kind, 0.0) for week in seconds.values()) for kind, _ in t.KINDS}
    kinds = sorted(
        ((kind, label) for kind, label in t.KINDS if spent[kind]),
        key=lambda item: (item[0] == "other", -spent[item[0]]),
    )
    return Training(
        said=said.text if said else None,
        tone=said.tone if said else None,
        kinds=[KindView(kind=kind, label=label) for kind, label in kinds],
        weeks=[_week(start, seconds[start], metres[start], kinds) for start in starts],
    ), said.size if said else 0.0


def _week(
    start: date, seconds: dict[t.Kind, float], metres: float, kinds: Sequence[tuple[t.Kind, str]]
) -> Week:
    def parts() -> Iterable[str]:
        for kind, label in kinds:
            if not seconds.get(kind):
                continue
            far = f" ({metres / 1000:.1f} km)" if kind == "run" and metres else ""
            yield f"{label} {fmt.duration(seconds[kind])}{far}"

    return Week(
        start=start,
        total=fmt.duration(sum(seconds.values())),
        detail=", ".join(parts()),
        kinds=[
            WeekKind(kind=kind, hours=round(seconds.get(kind, 0.0) / HOUR, 3)) for kind, _ in kinds
        ],
    )
