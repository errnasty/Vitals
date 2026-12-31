"""The exercises offered in the logger, in Garmin's own vocabulary.

Garmin knows 1,800; a picker needs the few dozen people actually do. Anything the watch
names that is not listed here still works: it is shown by its own name.

`pattern` is what Strength is scored on. Only lifts whose load compares across people as
a multiple of bodyweight have one: a curl or a leg press tells you little about that.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, get_args

SQUAT = "squat"
HINGE = "hinge"
PUSH = "push"
PRESS = "press"
PULL = "pull"

PATTERN_LABELS = {
    SQUAT: "Squat",
    HINGE: "Deadlift",
    PUSH: "Bench press",
    PRESS: "Overhead press",
    PULL: "Row or pull-up",
}


@dataclass(frozen=True, slots=True)
class Exercise:
    category: str
    name: str
    label: str
    pattern: str | None = None
    # The body is part of the load: a pull-up with 10 kg on a belt lifts 10 kg plus you.
    bodyweight: bool = False
    # A dumbbell is entered as the weight of one, and both are lifted.
    pair: bool = False


def _e(
    category: str,
    name: str,
    label: str,
    pattern: str | None = None,
    *,
    bodyweight: bool = False,
    pair: bool = False,
) -> Exercise:
    return Exercise(category, name, label, pattern, bodyweight, pair)


CATALOGUE: tuple[Exercise, ...] = (
    _e("SQUAT", "BARBELL_BACK_SQUAT", "Back squat", SQUAT),
    _e("SQUAT", "BARBELL_FRONT_SQUAT", "Front squat", SQUAT),
    _e("SQUAT", "GOBLET_SQUAT", "Goblet squat"),
    _e("SQUAT", "LEG_PRESS", "Leg press"),
    _e("SQUAT", "BARBELL_HACK_SQUAT", "Hack squat"),
    _e("LUNGE", "DUMBBELL_BULGARIAN_SPLIT_SQUAT", "Bulgarian split squat"),
    _e("LUNGE", "DUMBBELL_LUNGE", "Dumbbell lunge"),
    _e("LUNGE", "BARBELL_LUNGE", "Barbell lunge"),
    _e("DEADLIFT", "BARBELL_DEADLIFT", "Deadlift", HINGE),
    _e("DEADLIFT", "SUMO_DEADLIFT", "Sumo deadlift", HINGE),
    _e("DEADLIFT", "TRAP_BAR_DEADLIFT", "Trap bar deadlift", HINGE),
    _e("DEADLIFT", "ROMANIAN_DEADLIFT", "Romanian deadlift", HINGE),
    _e("HIP_RAISE", "BARBELL_HIP_THRUST_WITH_BENCH", "Hip thrust"),
    _e("LEG_CURL", "WEIGHTED_LEG_CURL", "Leg curl"),
    _e("CRUNCH", "LEG_EXTENSIONS", "Leg extension"),
    _e("CALF_RAISE", "WEIGHTED_STANDING_CALF_RAISE", "Standing calf raise"),
    _e("CALF_RAISE", "WEIGHTED_SEATED_CALF_RAISE", "Seated calf raise"),
    _e("BENCH_PRESS", "BARBELL_BENCH_PRESS", "Bench press", PUSH),
    _e("BENCH_PRESS", "INCLINE_BARBELL_BENCH_PRESS", "Incline bench press", PUSH),
    _e("BENCH_PRESS", "DUMBBELL_BENCH_PRESS", "Dumbbell bench press", PUSH, pair=True),
    _e("BENCH_PRESS", "INCLINE_DUMBBELL_BENCH_PRESS", "Incline dumbbell press", PUSH, pair=True),
    _e("FLYE", "DUMBBELL_FLYE", "Dumbbell flye"),
    _e("FLYE", "CABLE_CROSSOVER", "Cable crossover"),
    _e("PUSH_UP", "PUSH_UP", "Push-up"),
    _e("SHOULDER_PRESS", "OVERHEAD_BARBELL_PRESS", "Overhead press", PRESS),
    _e("SHOULDER_PRESS", "MILITARY_PRESS", "Military press", PRESS),
    _e("SHOULDER_PRESS", "DUMBBELL_SHOULDER_PRESS", "Dumbbell shoulder press", PRESS, pair=True),
    _e("LATERAL_RAISE", "DUMBBELL_LATERAL_RAISE", "Lateral raise"),
    _e("ROW", "FACE_PULL", "Face pull"),
    _e("PULL_UP", "PULL_UP", "Pull-up", PULL, bodyweight=True),
    _e("PULL_UP", "WEIGHTED_PULL_UP", "Weighted pull-up", PULL, bodyweight=True),
    _e("PULL_UP", "CHIN_UP", "Chin-up", PULL, bodyweight=True),
    _e("PULL_UP", "WEIGHTED_CHIN_UP", "Weighted chin-up", PULL, bodyweight=True),
    _e("PULL_UP", "LAT_PULLDOWN", "Lat pulldown", PULL),
    _e("ROW", "BARBELL_ROW", "Barbell row", PULL),
    _e("ROW", "BENT_OVER_ROW_WITH_BARBELL", "Bent-over row", PULL),
    _e("ROW", "DUMBBELL_ROW", "Dumbbell row"),
    _e("ROW", "SEATED_CABLE_ROW", "Seated cable row", PULL),
    _e("ROW", "T_BAR_ROW", "T-bar row", PULL),
    _e("SHRUG", "BARBELL_SHRUG", "Shrug"),
    _e("CURL", "BARBELL_BICEPS_CURL", "Barbell curl"),
    _e("CURL", "DUMBBELL_BICEPS_CURL", "Dumbbell curl"),
    _e("CURL", "DUMBBELL_HAMMER_CURL", "Hammer curl"),
    _e("CURL", "CABLE_BICEPS_CURL", "Cable curl"),
    _e("TRICEPS_EXTENSION", "BODY_WEIGHT_DIP", "Dip"),
    _e("TRICEPS_EXTENSION", "ROPE_PRESSDOWN", "Triceps pressdown"),
    _e("TRICEPS_EXTENSION", "LYING_EZ_BAR_TRICEPS_EXTENSION", "Skull crusher"),
    _e("PLANK", "PLANK", "Plank"),
    _e("LEG_RAISE", "HANGING_LEG_RAISE", "Hanging leg raise"),
    _e("CRUNCH", "CABLE_CRUNCH", "Cable crunch"),
    _e("SIT_UP", "SIT_UP", "Sit-up"),
    # Without weights, for a session at home.
    _e("SQUAT", "AIR_SQUAT", "Bodyweight squat"),
    _e("SQUAT", "STEP_UP", "Step-up"),
    _e("LUNGE", "LUNGE", "Walking lunge"),
    _e("HIP_RAISE", "HIP_RAISE", "Glute bridge"),
    _e("HIP_RAISE", "SINGLE_LEG_HIP_RAISE", "Single-leg bridge"),
    _e("CALF_RAISE", "STANDING_CALF_RAISE", "Bodyweight calf raise"),
    _e("PUSH_UP", "PIKE_PUSH_UP", "Pike push-up"),
    _e("ROW", "INVERTED_ROW", "Inverted row"),
    _e("HYPEREXTENSION", "SUPERMAN_FROM_FLOOR", "Superman"),
    _e("PLANK", "SIDE_PLANK", "Side plank"),
    _e("PLANK", "MOUNTAIN_CLIMBER", "Mountain climber"),
    _e("CRUNCH", "BICYCLE_CRUNCH", "Bicycle crunch"),
    _e("HIP_STABILITY", "DEAD_BUG", "Dead bug"),
)

BY_NAME = {exercise.name: exercise for exercise in CATALOGUE}

# The watch often recognises the movement but not the variation ("BENCH_PRESS", no
# name). These categories are one lift, near enough to score.
_CATEGORY_PATTERN = {"BENCH_PRESS": PUSH, "DEADLIFT": HINGE, "SHOULDER_PRESS": PRESS}


def find(category: str | None, name: str | None) -> Exercise | None:
    if name:
        return BY_NAME.get(name)
    if category in _CATEGORY_PATTERN:
        return Exercise(category, "", label_for(category, None), _CATEGORY_PATTERN[category])
    return None


def label_for(category: str | None, name: str | None) -> str:
    known = BY_NAME.get(name) if name else None
    if known is not None:
        return known.label
    raw = name or category
    if not raw or raw == "UNKNOWN":
        return "Unknown exercise"
    return raw.strip("_").replace("_", " ").capitalize()


# ── the part of the body it trains ──────────────────────────────────────────────

Part = Literal["chest", "shoulders", "arms", "core", "back", "legs"]
PARTS: tuple[Part, ...] = ("chest", "shoulders", "arms", "core", "back", "legs")

# One main part each, so a set is counted once. By category, since that covers all of
# Garmin's exercises and is often all the watch knows. What works everything (cardio,
# warm-ups, battle ropes) is left out rather than guessed at.
_CATEGORY_PART: dict[str, Part] = {
    "BENCH_PRESS": "chest",
    "FLYE": "chest",
    "PUSH_UP": "chest",
    "LATERAL_RAISE": "shoulders",
    "SHOULDER_PRESS": "shoulders",
    "SHOULDER_STABILITY": "shoulders",
    "CURL": "arms",
    "TRICEPS_EXTENSION": "arms",
    "CARRY": "core",
    "CHOP": "core",
    "CORE": "core",
    "CRUNCH": "core",
    "LEG_RAISE": "core",
    "PLANK": "core",
    "SIT_UP": "core",
    "HYPEREXTENSION": "back",
    "PULL_UP": "back",
    "ROW": "back",
    "SHRUG": "back",
    "CALF_RAISE": "legs",
    "DEADLIFT": "legs",
    "HIP_RAISE": "legs",
    "HIP_STABILITY": "legs",
    "HIP_SWING": "legs",
    "LEG_CURL": "legs",
    "LUNGE": "legs",
    "OLYMPIC_LIFT": "legs",
    "PLYO": "legs",
    "SLED": "legs",
    "SQUAT": "legs",
}
# Where Garmin files an exercise under something else.
_NAME_PART: dict[str, Part] = {"LEG_EXTENSIONS": "legs", "FACE_PULL": "shoulders"}


def _category(category: str | None, name: str | None) -> str | None:
    if category is None or category == "UNKNOWN":
        known = BY_NAME.get(name) if name else None
        return known.category if known else None
    return category


def part_of(category: str | None, name: str | None) -> Part | None:
    """The part an exercise mainly trains. None when the watch didn't recognise it."""
    if name in _NAME_PART:
        return _NAME_PART[name]
    category = _category(category, name)
    return _CATEGORY_PART.get(category) if category else None


# ── the muscles it works ────────────────────────────────────────────────────────

Muscle = Literal[
    "chest",
    "shoulders",
    "biceps",
    "triceps",
    "forearms",
    "abs",
    "obliques",
    "traps",
    "lats",
    "lower_back",
    "glutes",
    "quads",
    "hamstrings",
    "adductors",
    "calves",
]

MUSCLES: tuple[Muscle, ...] = get_args(Muscle)


@dataclass(frozen=True, slots=True)
class Worked:
    """The muscles an exercise is done for, and those that help."""

    main: tuple[Muscle, ...]
    also: tuple[Muscle, ...] = ()


# By category, as for the parts. What works everything is left out here too.
_CATEGORY_MUSCLES: dict[str, Worked] = {
    "BENCH_PRESS": Worked(("chest",), ("triceps", "shoulders")),
    "FLYE": Worked(("chest",), ("shoulders",)),
    "PUSH_UP": Worked(("chest",), ("triceps", "shoulders", "abs")),
    "LATERAL_RAISE": Worked(("shoulders",), ("traps",)),
    "SHOULDER_PRESS": Worked(("shoulders",), ("triceps", "traps")),
    "SHOULDER_STABILITY": Worked(("shoulders",), ("traps",)),
    "CURL": Worked(("biceps",), ("forearms",)),
    "TRICEPS_EXTENSION": Worked(("triceps",)),
    "CARRY": Worked(("forearms", "abs"), ("traps", "obliques")),
    "CHOP": Worked(("obliques",), ("abs", "shoulders")),
    "CORE": Worked(("abs",), ("obliques",)),
    "CRUNCH": Worked(("abs",), ("obliques",)),
    "LEG_RAISE": Worked(("abs",), ("obliques",)),
    "PLANK": Worked(("abs",), ("obliques", "shoulders")),
    "SIT_UP": Worked(("abs",), ("obliques",)),
    "HYPEREXTENSION": Worked(("lower_back",), ("glutes", "hamstrings")),
    "PULL_UP": Worked(("lats",), ("biceps", "forearms", "traps")),
    "ROW": Worked(("lats", "traps"), ("biceps", "forearms", "shoulders")),
    "SHRUG": Worked(("traps",), ("forearms",)),
    "CALF_RAISE": Worked(("calves",)),
    "DEADLIFT": Worked(("glutes", "hamstrings", "lower_back"), ("quads", "traps", "forearms")),
    "HIP_RAISE": Worked(("glutes",), ("hamstrings",)),
    "HIP_STABILITY": Worked(("glutes",), ("adductors", "abs")),
    "HIP_SWING": Worked(("glutes", "hamstrings"), ("lower_back", "shoulders")),
    "LEG_CURL": Worked(("hamstrings",), ("calves",)),
    "LUNGE": Worked(("quads", "glutes"), ("hamstrings", "adductors")),
    "OLYMPIC_LIFT": Worked(("glutes", "quads"), ("hamstrings", "traps", "shoulders")),
    "PLYO": Worked(("quads", "glutes"), ("hamstrings", "calves")),
    "SLED": Worked(("quads", "glutes"), ("hamstrings", "calves")),
    "SQUAT": Worked(("quads", "glutes"), ("hamstrings", "adductors", "lower_back")),
}
_NAME_MUSCLES: dict[str, Worked] = {
    "LEG_EXTENSIONS": Worked(("quads",)),
    "FACE_PULL": Worked(("shoulders", "traps"), ("biceps",)),
    "LEG_PRESS": Worked(("quads",), ("glutes", "hamstrings")),
    "ROMANIAN_DEADLIFT": Worked(("hamstrings", "glutes"), ("lower_back", "forearms")),
    "SUMO_DEADLIFT": Worked(("glutes", "hamstrings", "adductors"), ("quads", "lower_back")),
    "DUMBBELL_HAMMER_CURL": Worked(("biceps", "forearms")),
    "BODY_WEIGHT_DIP": Worked(("triceps", "chest"), ("shoulders",)),
}


def muscles_of(category: str | None, name: str | None) -> Worked | None:
    """What an exercise works. None when the watch didn't recognise it."""
    if name in _NAME_MUSCLES:
        return _NAME_MUSCLES[name]
    category = _category(category, name)
    return _CATEGORY_MUSCLES.get(category) if category else None
