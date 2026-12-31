"""How much training someone's body is used to, and how it is coping.

What the plan's limits are worked out from, so that none of them is a guess of a model's.
Each figure follows a study; docs in the app name them. No database in here.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from statistics import fmean, stdev
from typing import Literal

from vitals.gym import catalogue
from vitals.stats.compute import Lift, one_rep_max

# One run over a tenth longer than the longest of the last 30 days is where injuries went up
# among 5,205 runners with Garmin watches (Frandsen et al., BJSM 2025).
LONGEST_DAYS = 30
WEEKS = 4
# Best sets older than this say little about today.
LIFT_DAYS = 56
# Epley drifts apart from what people really lift beyond this many reps.
MOST_REPS = 12

# The usual rule of HRV-guided training: the last week's average against one's own normal
# range, which is half a standard deviation either side of the mean.
RECENT_DAYS = 7
NORMAL_DAYS = 60
LEAST_RECENT = 4
LEAST_NORMAL = 21
WIDTH = 0.5
# Less than this of heart rate zones is too little to split.
LEAST_ZONED_S = 2 * 3600


@dataclass(frozen=True, slots=True)
class Usual:
    """A reading's average over the last week, and where it normally is."""

    now: float
    low: float
    high: float

    @property
    def state(self) -> Literal["low", "usual", "high"]:
        return "low" if self.now < self.low else "high" if self.now > self.high else "usual"


def usual(points: Iterable[tuple[date, float]], today: date, *, logs: bool = False) -> Usual | None:
    """None until there is enough to know what is normal. `logs` for HRV, which is skewed."""
    recent, normal = [], []
    for day, value in points:
        age = (today - day).days
        if value <= 0 or age < 0:
            continue
        kept = math.log(value) if logs else value
        if age < RECENT_DAYS:
            recent.append(kept)
        elif age < RECENT_DAYS + NORMAL_DAYS:
            normal.append(kept)
    if len(recent) < LEAST_RECENT or len(normal) < LEAST_NORMAL:
        return None
    middle, width = fmean(normal), WIDTH * stdev(normal)
    back = math.exp if logs else float
    return Usual(now=back(fmean(recent)), low=back(middle - width), high=back(middle + width))


def sets_by_part(
    lifts: Sequence[Lift], today: date
) -> tuple[dict[catalogue.Part, int], dict[catalogue.Part, float]]:
    """Sets in the last 7 days, and a week's average over the four weeks before those."""
    recent: dict[catalogue.Part, int] = defaultdict(int)
    before: dict[catalogue.Part, int] = defaultdict(int)
    for lift in lifts:
        part = catalogue.part_of(lift.category, lift.exercise)
        age = (today - lift.day).days
        if part is None or age < 0:
            continue
        if age < 7:
            recent[part] += 1
        elif age < 7 * (WEEKS + 1):
            before[part] += 1
    parts = catalogue.PARTS
    return {p: recent[p] for p in parts}, {p: round(before[p] / WEEKS, 1) for p in parts}


def maxes(lifts: Sequence[Lift], today: date) -> dict[str, float]:
    """The most each exercise could be lifted once, by its best set lately."""
    best: dict[str, float] = {}
    for lift in lifts:
        recent = 0 <= (today - lift.day).days < LIFT_DAYS
        if not (recent and lift.exercise and lift.weight_kg and lift.reps):
            continue
        known = catalogue.find(lift.category, lift.exercise)
        # What hangs from a belt at pull-ups isn't all that's lifted.
        if lift.reps <= MOST_REPS and not (known and known.bodyweight):
            kg = one_rep_max(lift.weight_kg, lift.reps)
            best[lift.exercise] = max(best.get(lift.exercise, 0), round(kg, 1))
    return best


def easy_share(seconds: dict[int, float]) -> int | None:
    """The part of running time in the first two heart rate zones, in percent."""
    total = sum(seconds.values())
    if total < LEAST_ZONED_S:
        return None
    return round(100 * (seconds.get(1, 0) + seconds.get(2, 0)) / total)
