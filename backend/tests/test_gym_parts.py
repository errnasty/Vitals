"""Which part of the body an exercise counts towards."""

from __future__ import annotations

import pytest

from vitals.gym import catalogue


def test_every_exercise_in_the_picker_has_a_part() -> None:
    assert [e.label for e in catalogue.CATALOGUE if not catalogue.part_of(e.category, e.name)] == []
    assert {catalogue.part_of(e.category, e.name) for e in catalogue.CATALOGUE} == set(
        catalogue.PARTS
    )


@pytest.mark.parametrize(
    ("category", "name", "part"),
    [
        ("BENCH_PRESS", None, "chest"),
        ("DEADLIFT", "ROMANIAN_DEADLIFT", "legs"),
        # Garmin files these two under crunches and rows.
        ("CRUNCH", "LEG_EXTENSIONS", "legs"),
        ("ROW", "FACE_PULL", "shoulders"),
        # Known by name alone, and one that isn't in the picker.
        (None, "BARBELL_ROW", "back"),
        ("CURL", "SOME_OTHER_CURL", "arms"),
        ("UNKNOWN", None, None),
        ("CARDIO", "JUMPING_JACKS", None),
        (None, None, None),
    ],
)
def test_the_part_an_exercise_trains(
    category: str | None, name: str | None, part: str | None
) -> None:
    assert catalogue.part_of(category, name) == part
