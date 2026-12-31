"""What someone's body is used to, which the plan's limits are worked out from."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from vitals.gym.load import easy_share, maxes, sets_by_part, usual
from vitals.stats.compute import Lift

TODAY = date(2026, 12, 31)


def ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def readings(week: float, before: list[float]) -> list[tuple[date, float]]:
    return [(ago(n), week) for n in range(7)] + [(ago(7 + n), v) for n, v in enumerate(before)]


@pytest.mark.parametrize(("week", "state"), [(52, "low"), (60, "usual"), (68, "high")])
def test_a_week_against_ones_own_normal(week: float, state: str) -> None:
    normal = usual(readings(week, [55, 65] * 15), TODAY, logs=True)
    assert normal is not None
    assert normal.state == state
    assert 55 < normal.low < 60 < normal.high < 65


def test_too_few_nights_say_nothing() -> None:
    assert usual(readings(60, [60] * 20), TODAY) is None
    assert usual([(ago(n), 60.0) for n in range(7, 60)], TODAY) is None


def squat(days: int, reps: int = 5, kg: float | None = 80) -> Lift:
    return Lift(ago(days), "SQUAT", "BARBELL_BACK_SQUAT", reps, kg)


def test_sets_are_counted_by_the_week() -> None:
    lifts = [squat(0), squat(6), *[squat(7)] * 6, *[squat(34)] * 2, squat(35)]
    recent, before = sets_by_part(lifts, TODAY)
    assert (recent["legs"], before["legs"], recent["chest"]) == (2, 2.0, 0)


def test_the_best_set_lately_says_what_can_be_lifted_once() -> None:
    pull_up = Lift(TODAY, "PULL_UP", "PULL_UP", 5, 10)
    lifts = [squat(0), squat(3, 6, 90), squat(3, 20, 80), squat(56, 5, 120), pull_up]
    # Twenty reps say little, and so does a set from two months ago.
    assert maxes(lifts, TODAY) == {"BARBELL_BACK_SQUAT": 108}


def test_easy_running_is_the_first_two_zones() -> None:
    assert easy_share({1: 1800, 2: 5400, 3: 1200, 4: 600}) == 80
    assert easy_share({2: 3600}) is None
