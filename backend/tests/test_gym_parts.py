"""Which part of the body an exercise counts towards, and the muscles it works."""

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


# Which muscles make up each part, to hold the two tables to each other.
MAKE_UP = {
    "chest": {"chest"},
    "shoulders": {"shoulders"},
    "arms": {"biceps", "triceps", "forearms"},
    "core": {"abs", "obliques"},
    "back": {"traps", "lats", "lower_back"},
    "legs": {"glutes", "quads", "hamstrings", "adductors", "calves"},
}


def test_the_muscles_agree_with_the_part() -> None:
    for category, part in catalogue._CATEGORY_PART.items():
        worked = catalogue.muscles_of(category, None)
        assert worked is not None, category
        assert MAKE_UP[part] & set(worked.main), category
    for e in catalogue.CATALOGUE:
        worked = catalogue.muscles_of(e.category, e.name)
        part = catalogue.part_of(e.category, e.name)
        assert worked is not None and part is not None, e.label
        assert MAKE_UP[part] & set(worked.main), e.label
        assert not set(worked.main) & set(worked.also), e.label


def test_a_known_exercise_says_more_than_its_kind() -> None:
    press = catalogue.muscles_of("SQUAT", "LEG_PRESS")
    assert press is not None and press.main == ("quads",)
    assert catalogue.muscles_of("CARDIO", "JUMPING_JACKS") is None
    assert catalogue.muscles_of("UNKNOWN", None) is None
