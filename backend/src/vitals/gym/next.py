"""What to do at the gym next, and how much to lift.

Read off the person's own log. The sessions they repeat are told apart by the exercises in
them, and the next one is the one they haven't done for longest. Each exercise then starts
from the last time it was done: a little more if every set was finished, the same again if
not. No database in here.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta

from vitals.gym import catalogue
from vitals.gym.log import SetEntry

# How far back a routine is looked for, and how lately it must have been done to count.
LOOK_BACK = timedelta(weeks=8)
CURRENT = timedelta(weeks=4)
# Two sessions sharing this much of their exercises are the same one, done again.
ALIKE = 0.5
LEAST_EXERCISES = 2
LEAST_TIMES = 2
# After this long away, last time's weight is enough of a start.
BREAK = timedelta(weeks=3)

HEAVY_KG = 60.0
STEP_KG = 2.5
# A step is a big jump on a small weight, so those earn it with reps first.
BIG_JUMP = 0.1
REPS_FIRST = 12
FEW_REPS = 3
HOLD_STEP_S = 5


@dataclass(frozen=True, slots=True)
class Session:
    id: uuid.UUID
    day: date
    sets: Sequence[SetEntry]

    @property
    def exercises(self) -> list[str]:
        """In the order they were done."""
        return list(dict.fromkeys(name for s in self.sets if (name := _name(s))))


@dataclass(frozen=True, slots=True)
class Suggestion:
    category: str | None
    exercise: str | None
    sets: list[SetEntry]
    why: str


@dataclass(frozen=True, slots=True)
class Plan:
    like: Session
    # More than one routine is on the go, so this one's turn is worth saying.
    turns: bool
    exercises: list[Suggestion]


def _name(row: SetEntry) -> str | None:
    """What was done. The watch may know only the kind ("BENCH_PRESS"), or nothing at all."""
    if not (row.reps or row.duration_s):
        return None
    return row.exercise or (row.category if row.category != "UNKNOWN" else None)


def _alike(a: Session, b: Session) -> bool:
    one, two = set(a.exercises), set(b.exercises)
    return len(one & two) / len(one | two) >= ALIKE


def plan(sessions: Sequence[Session], today: date) -> Plan | None:
    """`sessions` newest first. None when nothing has been repeated lately."""
    lately = [
        s
        for s in sessions
        if today - LOOK_BACK <= s.day <= today and len(s.exercises) >= LEAST_EXERCISES
    ]
    if not lately:
        return None
    routines: list[list[Session]] = []
    for session in lately:
        # Compared with the latest of each, so a routine may change slowly over time.
        same = next((r for r in routines if _alike(r[0], session)), None)
        if same is None:
            routines.append([session])
        else:
            same.append(session)
    current = [r for r in routines if len(r) >= LEAST_TIMES and r[0].day >= lately[0].day - CURRENT]
    if not current:
        return None
    like = min((r[0] for r in current), key=lambda s: s.day)
    return Plan(
        like=like,
        turns=len(current) > 1,
        exercises=[_suggest(name, sessions, today) for name in like.exercises],
    )


def _suggest(name: str, sessions: Sequence[Session], today: date) -> Suggestion:
    """From the last time it was done, in whichever session that was."""
    last = next(s for s in sessions if name in s.exercises)
    sets = [s for s in last.sets if _name(s) == name]
    away = today - last.day
    if away > BREAK:
        weeks = away.days // 7
        return _said(sets, sets, f"{weeks} weeks since the last time, so the same as then.")

    top = max(s.weight_kg or 0 for s in sets)
    # The lighter ones before it were a warm-up, and stay as they were.
    work = [s for s in sets if (s.weight_kg or 0) == top]
    if not all(s.reps for s in work):
        held = min(s.duration_s or 0 for s in work)
        longer = [replace(s, duration_s=held + HOLD_STEP_S) if s in work else s for s in sets]
        return _said(sets, longer, f"{HOLD_STEP_S} seconds longer than last time.")

    reps = [s.reps or 0 for s in work]
    aim = reps[0]
    if min(reps) < aim:
        done = ", ".join(str(r) for r in reps)
        steady = [replace(s, reps=aim) if s in work else s for s in sets]
        at = f"Stay at {top:g} kg and aim" if top else "Aim"
        return _said(sets, steady, f"Last time was {done}. {at} for {aim} every set.")

    step = _step(work[0], top)
    if not top or aim < FEW_REPS or (step / top > BIG_JUMP and aim < REPS_FIRST):
        more = [replace(s, reps=(s.reps or 0) + 1) if s in work else s for s in sets]
        each = "One more rep a set" if len(work) > 1 else "One more rep"
        return _said(sets, more, f"{each} than last time.")
    heavier = [replace(s, weight_kg=top + step) if s in work else s for s in sets]
    return _said(sets, heavier, f"You finished every set, so {step:g} kg more.")


def _step(row: SetEntry, weight: float) -> float:
    known = catalogue.find(row.category, row.exercise)
    if known and known.pattern in (catalogue.SQUAT, catalogue.HINGE) and weight >= HEAVY_KG:
        return STEP_KG * 2
    # Dumbbells that go up in twos.
    return STEP_KG if weight % STEP_KG == 0 or weight % 2 else 2.0


def _said(before: Sequence[SetEntry], sets: list[SetEntry], why: str) -> Suggestion:
    return Suggestion(before[0].category, before[0].exercise, sets, why)
