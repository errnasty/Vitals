"""What to do at the gym next: whose turn it is, and how much more to lift."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from vitals.gym.log import SetEntry
from vitals.gym.next import Plan, Session, plan

TODAY = date(2026, 12, 23)
SQUAT = "BARBELL_BACK_SQUAT"
BENCH = "BARBELL_BENCH_PRESS"
ROW = "BARBELL_ROW"
PRESS = "OVERHEAD_BARBELL_PRESS"
CURL = "DUMBBELL_BICEPS_CURL"


def sets(name: str, weight: float | None, *reps: int) -> list[SetEntry]:
    return [SetEntry("X", name, r, weight) for r in reps]


def on(ago: int, *groups: list[SetEntry]) -> Session:
    return Session(uuid.uuid4(), TODAY - timedelta(days=ago), [s for g in groups for s in g])


def why(done: list[SetEntry], ago: int = 3) -> tuple[str, list[tuple[int | None, float | None]]]:
    """What is suggested for one exercise after doing `done`."""
    other = sets(ROW, 50, 8)
    result = plan([on(ago, done, other), on(ago + 4, done, other)], TODAY)
    assert result is not None
    first = result.exercises[0]
    return first.why, [(s.reps, s.weight_kg) for s in first.sets]


def test_the_routine_not_done_for_longest_is_next() -> None:
    legs, push = (
        (sets(SQUAT, 80, 5, 5), sets(CURL, 12, 10)),
        (sets(BENCH, 60, 8), sets(PRESS, 40, 8)),
    )
    log = [on(2, *push), on(4, *legs), on(7, *push), on(9, *legs)]
    result = plan(log, TODAY)
    assert isinstance(result, Plan)
    assert result.like is log[1]
    assert result.turns
    assert [e.exercise for e in result.exercises] == [SQUAT, CURL]


def test_a_routine_that_was_dropped_is_not_brought_back() -> None:
    old, new = (sets(SQUAT, 80, 5), sets(ROW, 50, 8)), (sets(BENCH, 60, 8), sets(PRESS, 40, 8))
    result = plan([on(1, *new), on(5, *new), on(40, *old), on(44, *old)], TODAY)
    assert result is not None
    assert (result.exercises[0].exercise, result.turns) == (BENCH, False)


def test_says_nothing_without_something_repeated() -> None:
    legs, push = (sets(SQUAT, 80, 5), sets(ROW, 50, 8)), (sets(BENCH, 60, 8), sets(PRESS, 40, 8))
    assert plan([], TODAY) is None
    assert plan([on(2, *legs), on(4, *push)], TODAY) is None
    assert plan([on(70, *legs), on(75, *legs)], TODAY) is None
    # The watch counted reps but recognised nothing.
    unknown = [SetEntry("UNKNOWN", None, 10, None)] * 6
    assert plan([on(2, unknown), on(4, unknown)], TODAY) is None


@pytest.mark.parametrize(
    ("done", "expected", "said"),
    [
        (sets(BENCH, 60, 8, 8, 8), [(8, 62.5)] * 3, "2.5 kg more"),
        (sets(SQUAT, 100, 5, 5), [(5, 105)] * 2, "5 kg more"),
        # The warm-up stays what it was.
        (sets(BENCH, 40, 10) + sets(BENCH, 60, 8, 8), [(10, 40), (8, 62.5), (8, 62.5)], "more"),
        (sets(BENCH, 60, 8, 8, 6), [(8, 60)] * 3, "Last time was 8, 8, 6. Stay at 60 kg"),
        # 2.5 kg is a lot on 12 kg.
        (sets(CURL, 12, 10, 10), [(11, 12)] * 2, "One more rep a set"),
        (sets(CURL, 12, 12, 12), [(12, 14)] * 2, "2 kg more"),
        (sets(CURL, 12.5, 12), [(12, 15)], "2.5 kg more"),
        # A heaviest-ever single is no reason to try a heavier one.
        (sets(SQUAT, 140, 1), [(2, 140)], "One more rep"),
        (sets("PULL_UP", None, 8, 8), [(9, None)] * 2, "One more rep"),
        (sets("PULL_UP", None, 8, 6), [(8, None)] * 2, "Aim for 8 every set"),
    ],
)
def test_how_much_more(
    done: list[SetEntry], expected: list[tuple[int | None, float | None]], said: str
) -> None:
    reason, suggested = why(done)
    assert suggested == expected
    assert said in reason


def test_the_kind_is_enough_when_the_watch_knows_no_more() -> None:
    session = [SetEntry("BENCH_PRESS", None, 8, 60.0), SetEntry("CURL", None, 12, 25.0)]
    result = plan([on(2, session), on(5, session)], TODAY)
    assert result is not None
    assert [(e.category, e.exercise, e.sets[0].weight_kg) for e in result.exercises] == [
        ("BENCH_PRESS", None, 62.5),
        ("CURL", None, 27.5),
    ]


def test_a_hold_gets_longer() -> None:
    planks = [SetEntry("PLANK", "PLANK", None, None, s) for s in (60.0, 50.0)]
    result = plan([on(2, planks, sets(ROW, 50, 8)), on(5, planks, sets(ROW, 50, 8))], TODAY)
    assert result is not None
    assert [s.duration_s for s in result.exercises[0].sets] == [55, 55]


def test_after_a_break_it_starts_where_it_left_off() -> None:
    reason, suggested = why(sets(BENCH, 60, 8, 8), ago=25)
    assert suggested == [(8, 60)] * 2
    assert reason.startswith("3 weeks since")


def test_the_latest_weight_counts_wherever_it_was_lifted() -> None:
    legs, push = (
        (sets(SQUAT, 80, 5), sets(CURL, 20, 12)),
        (sets(BENCH, 60, 8), sets(CURL, 25, 12), sets(PRESS, 40, 8)),
    )
    result = plan([on(1, *push), on(3, *legs), on(6, *push), on(8, *legs)], TODAY)
    assert result is not None
    assert [(e.exercise, e.sets[0].weight_kg) for e in result.exercises] == [
        (SQUAT, 85),
        (CURL, 27.5),
    ]
