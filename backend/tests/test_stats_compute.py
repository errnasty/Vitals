"""Strength and Stamina as arithmetic, with no database in sight."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from vitals.gym import catalogue
from vitals.stats import compute
from vitals.stats.compute import Lift, interpolate, one_rep_max, stamina, strength

DAY = date(2026, 12, 20)


def _lift(name: str, weight: float | None, reps: int = 5, days_ago: int = 0) -> Lift:
    exercise = catalogue.BY_NAME[name]
    return Lift(DAY - timedelta(days=days_ago), exercise.category, name, reps, weight)


def _six_weeks(**weights: float) -> list[Lift]:
    return [_lift(n, w, days_ago=7 * week) for week in range(6) for n, w in weights.items()]


def test_epley_leaves_a_single_alone() -> None:
    assert one_rep_max(100, 1) == 100
    assert one_rep_max(100, 5) == pytest.approx(116.67, abs=0.01)


def test_interpolation_is_clamped_at_both_ends() -> None:
    curve = ((10.0, 0.0), (20.0, 50.0), (30.0, 100.0))
    assert [interpolate(x, curve) for x in (0, 10, 15, 25, 99)] == [0, 0, 25, 75, 100]


def test_a_full_record_is_trusted() -> None:
    stat = strength(
        _six_weeks(BARBELL_BACK_SQUAT=100, BARBELL_DEADLIFT=130, BARBELL_BENCH_PRESS=80), 75, DAY
    )
    assert stat.trusted and stat.progress is None
    assert stat.value is not None and 50 < stat.value < 80
    assert {best.pattern for best in stat.bests} == {"squat", "hinge", "push"}


def test_stronger_scores_higher_and_heavier_people_need_more() -> None:
    lifts = _six_weeks(BARBELL_BACK_SQUAT=100, BARBELL_DEADLIFT=130, BARBELL_BENCH_PRESS=80)
    more = _six_weeks(BARBELL_BACK_SQUAT=120, BARBELL_DEADLIFT=150, BARBELL_BENCH_PRESS=90)
    base = strength(lifts, 75, DAY).value
    assert base is not None
    assert (strength(more, 75, DAY).value or 0) > base > (strength(lifts, 95, DAY).value or 0)


def test_few_weeks_and_few_lifts_each_say_what_is_missing() -> None:
    four = [x for x in _six_weeks(BARBELL_BACK_SQUAT=100, BARBELL_DEADLIFT=130, PULL_UP=0)]
    four = [x for x in four if (DAY - x.day).days < 28]
    assert strength(four, 75, DAY).progress == "4 of 6 weeks"
    assert not strength(four, 75, DAY).trusted
    assert strength(_six_weeks(BARBELL_BENCH_PRESS=80), 75, DAY).progress == "1 of 3 main lifts"


def test_missing_bodyweight_is_named_rather_than_guessed() -> None:
    stat = strength(_six_weeks(BARBELL_BENCH_PRESS=80), None, DAY)
    assert (stat.value, stat.progress) == (None, "bodyweight")


def test_nothing_logged_is_not_a_score_of_zero() -> None:
    assert strength([], 75, DAY).value is None
    # Curls alone: training, but nothing the stat compares.
    assert strength(_six_weeks(BARBELL_BICEPS_CURL=30), 75, DAY).progress == "a main lift"


def test_a_pull_up_lifts_the_person_and_dumbbells_come_in_pairs() -> None:
    pull = strength([_lift("PULL_UP", None, reps=1)], 80, DAY)
    assert pull.bests[0].one_rep_max == 80
    pair = strength([_lift("DUMBBELL_BENCH_PRESS", 30, reps=1)], 80, DAY)
    assert pair.bests[0].one_rep_max == 60


def test_high_reps_count_as_volume_but_not_as_a_best() -> None:
    lifts = [_lift("BARBELL_BENCH_PRESS", 60, reps=5), _lift("BARBELL_BENCH_PRESS", 59, reps=30)]
    assert strength(lifts, 80, DAY).bests[0].one_rep_max == pytest.approx(70)


def test_future_and_forgotten_sets_are_ignored() -> None:
    lifts = [
        _lift("BARBELL_BENCH_PRESS", 200, days_ago=-1),
        _lift("BARBELL_BENCH_PRESS", 200, days_ago=compute.BEST_DAYS),
        _lift("BARBELL_BENCH_PRESS", 60, reps=1),
    ]
    assert strength(lifts, 80, DAY).bests[0].one_rep_max == 60


def test_every_scored_pattern_has_a_standard_and_a_name() -> None:
    patterns = {e.pattern for e in catalogue.CATALOGUE if e.pattern}
    assert patterns == set(compute.ADVANCED) == set(catalogue.PATTERN_LABELS)


def _stamina(**over: float | int | None) -> compute.Stat:
    base: dict[str, float | int | None] = {
        "vo2max": 45,
        "vo2max_weeks": 6,
        "fitness": 50,
        "fitness_coverage": 1.0,
    }
    return stamina(**(base | over))  # type: ignore[arg-type]


def test_stamina_without_a_goal_is_complete() -> None:
    stat = _stamina()
    assert stat.trusted and stat.value == pytest.approx(60)


def test_a_race_goal_moves_stamina_but_not_its_coverage() -> None:
    near, far = _stamina(race_ratio=1.0), _stamina(race_ratio=0.75)
    assert (near.value or 0) > 60 > (far.value or 0)
    assert near.coverage == far.coverage == _stamina().coverage


def test_thin_stamina_says_how_far_along_it_is() -> None:
    stat = _stamina(vo2max_weeks=4, fitness_coverage=4 / 6)
    assert (stat.trusted, stat.progress) == (False, "4 of 6 weeks")
    assert _stamina(vo2max=None, vo2max_weeks=0).progress == "a run of 10 minutes"
    assert _stamina(vo2max=None, vo2max_weeks=0, fitness=None).value is None


@pytest.mark.parametrize(
    ("name", "category", "label"),
    [
        ("BARBELL_DEADLIFT", "DEADLIFT", "Deadlift"),
        ("ZERCHER_SQUAT", "SQUAT", "Zercher squat"),
        (None, "BENCH_PRESS", "Bench press"),
        (None, None, "Unknown exercise"),
    ],
)
def test_every_set_has_a_readable_name(name: str | None, category: str | None, label: str) -> None:
    assert catalogue.label_for(category, name) == label
