"""What a run says about fitness when no watch is there to say it.

Garmin measures VO2max and training load itself. For someone who only has the files of
their runs, both are worked out from speed and time, and from heart rate where there is
any. The formulas are the published ones; the result is an estimate and is labelled so.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median

# What resting costs, in the same ml/kg/min as everything here.
RESTING = 3.5
# Used only to weigh a walk by someone who has never recorded a run.
TYPICAL_VO2MAX = 40.0
# An estimate describes the six weeks before it, the span fitness itself is judged over.
WINDOW_DAYS = 42
MIN_METRES, MIN_MINUTES, MAX_MINUTES = 1500.0, 6.0, 240.0
# Below half of maximum the line between heart rate and effort no longer holds.
MIN_EFFORT = 0.5
PLAUSIBLE = (15.0, 90.0)
# How hard an hour counts as when all that is known is that it happened: a steady ride,
# and a session of weights or yoga.
MODERATE, GENTLE = 0.5, 0.35


@dataclass(frozen=True, slots=True)
class Run:
    day: date
    metres: float
    seconds: float
    avg_hr: float | None = None


def cost(mps: float, *, running: bool) -> float:
    """Oxygen a speed takes on the flat: Daniels and Gilbert running, ACSM walking."""
    metres_a_minute = mps * 60
    if not running:
        return RESTING + 0.1 * metres_a_minute
    return -4.60 + 0.182258 * metres_a_minute + 0.000104 * metres_a_minute**2


def sustainable(minutes: float) -> float:
    """The share of VO2max a race of this length can be run at (Daniels and Gilbert)."""
    return (
        0.8 + 0.1894393 * math.exp(-0.012778 * minutes) + 0.2989558 * math.exp(-0.1932605 * minutes)
    )


def _usable(run: Run) -> bool:
    return run.metres >= MIN_METRES and MIN_MINUTES <= run.seconds / 60 <= MAX_MINUTES


def by_pace(run: Run) -> float | None:
    """At least this much: right for a race, low for an easy run."""
    if not _usable(run):
        return None
    return _plausible(cost(run.metres / run.seconds, running=True) / sustainable(run.seconds / 60))


def by_heart(run: Run, max_hr: float | None) -> float | None:
    """From how hard the heart worked for that speed, by Swain's line."""
    if not _usable(run) or not run.avg_hr or not max_hr:
        return None
    effort = (100 * run.avg_hr / max_hr - 37) / 64
    if not MIN_EFFORT <= effort <= 1.0:
        return None
    return _plausible(cost(run.metres / run.seconds, running=True) / effort)


def _plausible(value: float) -> float | None:
    return value if PLAUSIBLE[0] <= value <= PLAUSIBLE[1] else None


def vo2max(runs: Sequence[Run], max_hr: float | None) -> dict[date, float]:
    """An estimate for each day with a run, from that run and the six weeks before it.

    The best pace is a floor, so the highest is taken. The heart-rate estimates scatter
    either side of the truth, so the middle one is.
    """
    found: dict[date, float] = {}
    ordered = sorted(runs, key=lambda r: r.day)
    first = 0
    for i, run in enumerate(ordered):
        while ordered[first].day <= run.day - timedelta(days=WINDOW_DAYS):
            first += 1
        recent = ordered[first : i + 1]
        paced = [v for r in recent if (v := by_pace(r)) is not None]
        hearts = [v for r in recent if (v := by_heart(r, max_hr)) is not None]
        options = [*([max(paced)] if paced else []), *([median(hearts)] if hearts else [])]
        if options:
            found[run.day] = round(max(options), 1)
    return found


def effort(metres: float, seconds: float, vo2max: float | None, *, running: bool) -> float:
    """How much of what they have this took, from 0 to 1, the way a heart rate would say."""
    best = vo2max or TYPICAL_VO2MAX
    used = (cost(metres / seconds, running=running) - RESTING) / (best - RESTING)
    return max(0.0, min(1.0, used))
