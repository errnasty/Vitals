"""The two 0-100 numbers, as pure functions of what is held.

Both are calibrated against fixed points rather than against your own past, unlike the
Vitals score: a character sheet stat has to mean the same thing next year. The points
assume nothing about age or sex, because neither is stored. They are written as named
constants so they can be argued with.

**Coverage** is how much of what the number needs is actually there. Below `TRUSTED_AT`
the caller must show progress towards a score rather than the score.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

from vitals.gym import catalogue

TRUSTED_AT = 0.8
WEEKS_NEEDED = 6

# ── Strength ────────────────────────────────────────────────────────────────────
# Bests fade from the record after twelve weeks; volume looks at four.
BEST_DAYS = 84
VOLUME_DAYS = 28
LIFT_WEIGHT, VOLUME_WEIGHT = 0.75, 0.25
# A set of thirteen says more about endurance than about a one-rep maximum.
MAX_REPS = 12
PATTERNS_NEEDED = 3
# The lightest barbell there is in most gyms. Less than this was in one hand.
LIGHTEST_BAR_KG = 15
# Estimated one-rep max as a multiple of bodyweight that a committed amateur reaches
# after some years. Worth 80; the curve below says what fractions of it are worth.
ADVANCED = {
    catalogue.SQUAT: 2.0,
    catalogue.HINGE: 2.4,
    catalogue.PUSH: 1.5,
    catalogue.PRESS: 0.95,
    catalogue.PULL: 1.5,
}
LIFT_CURVE = ((0.0, 0.0), (0.4, 25.0), (0.65, 50.0), (1.0, 80.0), (1.3, 100.0))
# Weekly tonnage in multiples of bodyweight: 100 is about 8 tonnes a week at 80 kg.
VOLUME_CURVE = ((0.0, 0.0), (50.0, 40.0), (100.0, 65.0), (200.0, 90.0), (300.0, 100.0))

# ── Stamina ─────────────────────────────────────────────────────────────────────
VO2MAX_CURVE = ((25.0, 0.0), (35.0, 30.0), (45.0, 60.0), (55.0, 85.0), (65.0, 100.0))
FITNESS_CURVE = ((0.0, 0.0), (25.0, 35.0), (50.0, 60.0), (80.0, 85.0), (110.0, 100.0))
# Goal time over predicted time: 1.0 is a goal already within reach.
RACE_CURVE = ((0.70, 0.0), (0.85, 45.0), (0.95, 80.0), (1.0, 100.0))
VO2MAX_WEIGHT, FITNESS_WEIGHT, RACE_WEIGHT = 0.5, 0.3, 0.2


@dataclass(frozen=True, slots=True)
class Lift:
    """One set, with its workout's day."""

    day: date
    category: str | None
    exercise: str | None
    reps: int | None
    weight_kg: float | None


@dataclass(frozen=True, slots=True)
class Best:
    pattern: str
    label: str
    one_rep_max: float
    ratio: float
    points: float
    day: date


@dataclass
class Stat:
    value: float | None
    coverage: float
    # What is missing, in words: "4 of 6 weeks", "bodyweight", or None when trusted.
    progress: str | None = None
    parts: dict[str, float] = field(default_factory=dict)
    bests: list[Best] = field(default_factory=list)

    @property
    def trusted(self) -> bool:
        return self.value is not None and self.coverage >= TRUSTED_AT


def interpolate(value: float, points: Sequence[tuple[float, float]]) -> float:
    if value <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        if value <= x1:
            return y0 + (y1 - y0) * (value - x0) / (x1 - x0)
    return points[-1][1]


def one_rep_max(weight_kg: float, reps: int) -> float:
    """Epley. A single is itself; the formula would add 3% to it."""
    return weight_kg if reps <= 1 else weight_kg * (1 + reps / 30)


def load_of(lift: Lift, exercise: catalogue.Exercise | None, bodyweight: float) -> float | None:
    if exercise is not None and exercise.bodyweight:
        return bodyweight + (lift.weight_kg or 0)
    if not lift.weight_kg:
        return None
    if exercise is None:
        return lift.weight_kg
    # A watch that knew the press but not the kind of it, holding less than a bar weighs.
    unnamed = not exercise.name and exercise.pattern in (catalogue.PUSH, catalogue.PRESS)
    in_each_hand = exercise.pair or (unnamed and lift.weight_kg < LIGHTEST_BAR_KG)
    return lift.weight_kg * (2 if in_each_hand else 1)


def weekly_volume(lifts: Sequence[Lift], bodyweight: float, day: date) -> float:
    """Weight times repetitions a week, in bodyweights, over the four weeks up to `day`."""
    volume = 0.0
    for lift in lifts:
        if not lift.reps or not day - timedelta(days=VOLUME_DAYS) < lift.day <= day:
            continue
        load = load_of(lift, catalogue.find(lift.category, lift.exercise), bodyweight)
        volume += (load or 0) * lift.reps
    return volume / (VOLUME_DAYS / 7) / bodyweight


def strength(lifts: Sequence[Lift], bodyweight: float | None, day: date) -> Stat:
    window = [
        lift for lift in lifts if day - timedelta(days=BEST_DAYS) < lift.day <= day and lift.reps
    ]
    if not bodyweight:
        return Stat(None, 0.0, "bodyweight" if window else "a first workout")

    bests: dict[str, Best] = {}
    weeks: set[int] = set()
    for lift in window:
        exercise = catalogue.find(lift.category, lift.exercise)
        load = load_of(lift, exercise, bodyweight)
        if load is None or not lift.reps:
            continue
        weeks.add((day - lift.day).days // 7)
        if exercise is None or exercise.pattern is None or lift.reps > MAX_REPS:
            continue
        maximum = one_rep_max(load, lift.reps)
        held = bests.get(exercise.pattern)
        if held is None or maximum > held.one_rep_max:
            ratio = maximum / bodyweight
            bests[exercise.pattern] = Best(
                pattern=exercise.pattern,
                label=catalogue.label_for(lift.category, lift.exercise),
                one_rep_max=maximum,
                ratio=ratio,
                points=interpolate(ratio / ADVANCED[exercise.pattern], LIFT_CURVE),
                day=lift.day,
            )

    if not bests:
        return Stat(None, 0.0, "a first workout" if not weeks else "a main lift")
    lifted = sum(best.points for best in bests.values()) / len(bests)
    worked = interpolate(weekly_volume(window, bodyweight, day), VOLUME_CURVE)
    by_weeks = min(1.0, len(weeks) / WEEKS_NEEDED)
    by_lifts = min(1.0, len(bests) / PATTERNS_NEEDED)
    coverage = min(by_weeks, by_lifts)
    progress = None
    if coverage < TRUSTED_AT:
        progress = (
            f"{len(weeks)} of {WEEKS_NEEDED} weeks"
            if by_weeks <= by_lifts
            else f"{len(bests)} of {PATTERNS_NEEDED} main lifts"
        )
    return Stat(
        value=LIFT_WEIGHT * lifted + VOLUME_WEIGHT * worked,
        coverage=coverage,
        progress=progress,
        parts={"lifts": lifted, "volume": worked},
        bests=sorted(bests.values(), key=lambda best: -best.points),
    )


def stamina(
    *,
    vo2max: float | None,
    vo2max_weeks: int,
    fitness: float | None,
    fitness_coverage: float,
    race_ratio: float | None = None,
) -> Stat:
    """`race_ratio` is goal time over predicted time; None without a goal or prediction."""
    parts: dict[str, tuple[float, float]] = {}
    if vo2max is not None:
        parts["vo2max"] = (VO2MAX_WEIGHT, interpolate(vo2max, VO2MAX_CURVE))
    if fitness is not None:
        parts["fitness"] = (FITNESS_WEIGHT, interpolate(fitness, FITNESS_CURVE))
    if race_ratio is not None:
        parts["race"] = (RACE_WEIGHT, interpolate(race_ratio, RACE_CURVE))
    if vo2max is None and fitness is None:
        return Stat(None, 0.0, "a first synced run")

    by_vo2max = min(1.0, vo2max_weeks / WEEKS_NEEDED) if vo2max is not None else 0.0
    by_fitness = fitness_coverage if fitness is not None else 0.0
    coverage = (VO2MAX_WEIGHT * by_vo2max + FITNESS_WEIGHT * by_fitness) / (
        VO2MAX_WEIGHT + FITNESS_WEIGHT
    )
    total = sum(weight for weight, _ in parts.values())
    progress = None
    if coverage < TRUSTED_AT:
        progress = (
            "a run of 10 minutes"
            if vo2max is None
            else f"{min(int(coverage * WEEKS_NEEDED), WEEKS_NEEDED - 1)} of {WEEKS_NEEDED} weeks"
        )
    return Stat(
        value=sum(weight * points for weight, points in parts.values()) / total,
        coverage=coverage,
        progress=progress,
        parts={name: points for name, (_, points) in parts.items()},
    )
