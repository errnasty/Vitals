"""What changed, and whether it matters: the sums behind the Trends screen.

A line on its own leaves the reading to the person. Each trend here also says, in words,
how far it has moved since the start of the period and whether that is good news, and
stays quiet about a wobble: every measure has a smallest change worth mentioning.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from vitals.api import format as fmt

Tone = Literal["good", "watch"]
Series = list[tuple[date, float]]

SMOOTH_DAYS = 7
# Fewer readings than this in a week say more about the days missed than the week.
SMOOTH_NEEDS = 3
# How much of a period has to be covered before its two ends are worth comparing.
MIN_SPAN = timedelta(days=14)
# A band needs a good few weeks behind it to be called usual.
BAND_NEEDS = 42


@dataclass(frozen=True, slots=True)
class Measure:
    key: str
    label: str
    say: Callable[[float], str]
    # The smallest change that is more than noise.
    enough: float
    # Which way is good: 1 up, -1 down, 0 neither.
    better: int
    about: str
    more: str = "higher"
    less: str = "lower"
    # Written differently as a difference: 0.5 hours is "30m".
    say_change: Callable[[float], str] | None = None


@dataclass(frozen=True, slots=True)
class Change:
    text: str
    tone: Tone | None
    # How many times the smallest change worth mentioning. 0 when it held steady.
    size: float


def smooth(points: Series) -> Series:
    """The average of the last seven days, on each day with a reading."""
    days = [day for day, _ in points]
    out: Series = []
    for index, (day, _) in enumerate(points):
        first = bisect_left(days, day - timedelta(days=SMOOTH_DAYS - 1))
        window = [value for _, value in points[first : index + 1]]
        if len(window) >= SMOOTH_NEEDS:
            out.append((day, sum(window) / len(window)))
    return out


def between(points: Series, start: date, end: date) -> Series:
    days = [day for day, _ in points]
    return points[bisect_left(days, start) : bisect_right(days, end)]


def band(points: Series) -> tuple[float, float] | None:
    """Where this person mostly is: the middle 60% of what they have been."""
    if len(points) < BAND_NEEDS:
        return None
    values = sorted(value for _, value in points)
    return values[len(values) // 5], values[-1 - len(values) // 5]


def ago(first: date, start: date, days: int) -> str:
    """ "3 months ago", or the date when the readings only begin later than that."""
    if first - start <= timedelta(days=max(3, days // 10)):
        named = {30: "a month ago", 90: "3 months ago", 365: "a year ago"}
        return named.get(days, f"{days} days ago")
    return f"on {first.day} {first:%B}"


def change(measure: Measure, points: Series, start: date, days: int) -> Change | None:
    """The end of a line against its beginning. None when there is too little to compare."""
    if len(points) < 2 or points[-1][0] - points[0][0] < MIN_SPAN:
        return None
    then = ago(points[0][0], start, days)
    moved = points[-1][1] - points[0][1]
    if abs(moved) < measure.enough:
        return Change(f"About the same as {then}", None, 0.0)
    word = measure.more if moved > 0 else measure.less
    by = (measure.say_change or measure.say)(abs(moved))
    tone: Tone | None = None
    if measure.better:
        tone = "good" if moved * measure.better > 0 else "watch"
    return Change(f"{by} {word} than {then}", tone, abs(moved) / measure.enough)


# ── training, week by week ──────────────────────────────────────────────────────

Kind = Literal["run", "ride", "swim", "walk", "gym", "other"]
KINDS: tuple[tuple[Kind, str], ...] = (
    ("gym", "Gym"),
    ("run", "Running"),
    ("ride", "Cycling"),
    ("swim", "Swimming"),
    ("walk", "Walking"),
    ("other", "Other"),
)
_WORDS: tuple[tuple[Kind, tuple[str, ...]], ...] = (
    ("run", ("run",)),
    ("swim", ("swim",)),
    ("ride", ("cycl", "biking", "bike", "ride", "bmx")),
    ("walk", ("walk", "hik", "ruck")),
    ("gym", ("strength", "hiit")),
)
# A jump smaller than this is an ordinary busy week.
JUMP = 1.5
JUMP_S = 3600


def kind_of(activity_type: str | None) -> Kind:
    name = activity_type or ""
    return next((kind for kind, words in _WORDS if any(w in name for w in words)), "other")


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def training(weeks: Sequence[float]) -> Change | None:
    """Seconds trained each week, oldest first, the last of them still going."""
    whole = weeks[:-1]
    if len(whole) >= 5 and any(whole[-5:-1]):
        usual = sum(whole[-5:-1]) / 4
        if whole[-1] > usual * JUMP and whole[-1] - usual > JUMP_S:
            return Change(
                f"Last week was {whole[-1] / usual:.1f} times your usual. "
                "An easier week now lets it sink in",
                "watch",
                2.0,
            )
    if len(whole) < 8 or not any(whole[-8:]):
        return None
    now, before = sum(whole[-4:]) / 4, sum(whole[-8:-4]) / 4
    said = f"{fmt.duration(now)} a week over the last 4 full weeks"
    moved = now - before
    if abs(moved) < 1800:
        return Change(f"{said}, about the same as the 4 before", None, 0.0)
    word = "more" if moved > 0 else "less"
    return Change(
        f"{said}, {fmt.duration(abs(moved))} {word} than the 4 before",
        "good" if moved > 0 else None,
        abs(moved) / 1800,
    )


def halves(points: Series) -> Series:
    """A lift's first and latest sessions, two of each, so one off day decides nothing."""
    if len(points) < 4:
        return points
    first, last = points[:2], points[-2:]
    return [
        (first[0][0], sum(v for _, v in first) / 2),
        (last[-1][0], sum(v for _, v in last) / 2),
    ]
