"""Turning what the watch recorded into the person's own gym log.

Three rules hold everywhere here:

* A workout nobody has saved is Garmin's draft, and follows Garmin.
* A workout somebody saved is theirs. A re-sync never changes a set in it.
* One session is one workout. When the watch catches up with something already logged by
  hand, the activity attaches to that entry and the typed weights stay.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vitals import clock
from vitals.db.models import Activity, AppUser, ExerciseSet, GymSet, GymWorkout
from vitals.db.models.gym import FROM_GARMIN, FROM_PERSON
from vitals.gym import catalogue
from vitals.sources.garmin.endpoints import STRENGTH_TYPES

# How far apart a hand-logged workout and a recorded one may be and still be the same.
MATCH_WINDOW = timedelta(hours=3)


@dataclass(frozen=True, slots=True)
class SetEntry:
    category: str | None
    exercise: str | None
    reps: int | None
    weight_kg: float | None
    duration_s: float | None = None

    @classmethod
    def of(cls, row: ExerciseSet | GymSet) -> SetEntry:
        return cls(row.category, row.exercise, row.reps, row.weight_kg, row.duration_s)


@dataclass
class Imported:
    created: int = 0
    updated: int = 0
    attached: int = 0


# Anything longer was a break, and anything shorter is the watch splitting one set in two.
REST_S = (5, 1200)


async def rests(session: AsyncSession, workout: GymWorkout) -> dict[int, int]:
    """Seconds of rest after a set and before the next of the same exercise, by position.

    From the times on the watch. They only fit while the log has as many sets as the watch
    counted, so after one was added or taken out there are none.
    """
    if workout.activity_external_id is None:
        return {}
    recorded = list(
        await session.scalars(
            select(ExerciseSet)
            .where(
                ExerciseSet.user_id == workout.user_id,
                ExerciseSet.activity_external_id == workout.activity_external_id,
            )
            .order_by(ExerciseSet.position)
        )
    )
    if len(recorded) != len(workout.sets):
        return {}
    found: dict[int, int] = {}
    timed = zip(pairwise(workout.sets), pairwise(recorded), strict=True)
    for (done, then), (watch, after) in timed:
        if (done.category, done.exercise) != (then.category, then.exercise):
            continue
        if watch.started_at is None or after.started_at is None or watch.duration_s is None:
            continue
        rest = (after.started_at - watch.started_at).total_seconds() - watch.duration_s
        if REST_S[0] <= rest <= REST_S[1]:
            found[done.position] = round(rest)
    return found


async def import_garmin(
    session: AsyncSession, *, user_id: uuid.UUID, since: date | None = None
) -> Imported:
    """Bring the log level with the strength sessions held in silver. Idempotent."""
    user = await session.get(AppUser, user_id)
    timezone = user.timezone if user else None

    statement = select(Activity).where(
        Activity.user_id == user_id,
        Activity.activity_type.in_(STRENGTH_TYPES),
        Activity.started_at.is_not(None),
    )
    if since is not None:
        statement = statement.where(
            Activity.started_at >= clock.bounds(since, since, timezone)[0] - timedelta(days=1)
        )
    activities = list(await session.scalars(statement.order_by(Activity.started_at)))
    if not activities:
        return Imported()

    ids = [activity.external_id for activity in activities]
    recorded: dict[str, list[SetEntry]] = {}
    for row in await session.scalars(
        select(ExerciseSet)
        .where(ExerciseSet.user_id == user_id, ExerciseSet.activity_external_id.in_(ids))
        .order_by(ExerciseSet.position)
    ):
        recorded.setdefault(row.activity_external_id, []).append(SetEntry.of(row))
    known = {
        workout.activity_external_id: workout
        for workout in await session.scalars(
            select(GymWorkout).where(
                GymWorkout.user_id == user_id, GymWorkout.activity_external_id.in_(ids)
            )
        )
    }

    result = Imported()
    for activity in activities:
        sets = recorded.get(activity.external_id, [])
        workout = known.get(activity.external_id)
        if workout is not None:
            if (
                not workout.reviewed
                and not workout.hidden
                and sets != [SetEntry.of(s) for s in workout.sets]
            ):
                await replace_sets(session, workout, sets, source=FROM_GARMIN)
                result.updated += 1
            continue

        assert activity.started_at is not None  # filtered above
        day = clock.day_of(activity.started_at, timezone)
        match = await _logged_by_hand(session, user_id, activity, day, timezone)
        try:
            async with session.begin_nested():
                if match is not None:
                    match.activity_external_id = activity.external_id
                    match.started_at = activity.started_at
                    match.duration_s = activity.duration_s
                    if not match.sets:
                        await replace_sets(session, match, sets, source=FROM_GARMIN)
                    await session.flush()
                    result.attached += 1
                else:
                    session.add(
                        GymWorkout(
                            user_id=user_id,
                            performed_on=day,
                            started_at=activity.started_at,
                            duration_s=activity.duration_s,
                            name=activity.name[:120] if activity.name else None,
                            activity_external_id=activity.external_id,
                            sets=_rows(user_id, sets, FROM_GARMIN),
                        )
                    )
                    await session.flush()
                    result.created += 1
        except IntegrityError:
            # The nightly sync and an opened logger met here. The other one's row stands.
            continue
    await session.commit()
    return result


async def _logged_by_hand(
    session: AsyncSession,
    user_id: uuid.UUID,
    activity: Activity,
    day: date,
    timezone: str | None,
) -> GymWorkout | None:
    """The hand-logged workout this activity is the recording of, if there is one."""
    assert activity.started_at is not None
    begin = _aware(activity.started_at)
    end = begin + timedelta(seconds=activity.duration_s or 0)
    candidates = await session.scalars(
        select(GymWorkout).where(
            GymWorkout.user_id == user_id,
            GymWorkout.performed_on == day,
            GymWorkout.activity_external_id.is_(None),
            GymWorkout.hidden.is_(False),
        )
    )
    best: tuple[timedelta, GymWorkout] | None = None
    for workout in candidates:
        moment = workout.started_at
        if moment is None and clock.day_of(workout.created_at, timezone) == day:
            # Logged the same day with no time given: people log as they finish.
            moment = workout.created_at
        # Logged on a later day, nothing but the date is known, and the date matches.
        gap = timedelta(0) if moment is None else _distance(_aware(moment), begin, end)
        if gap <= MATCH_WINDOW and (best is None or gap < best[0]):
            best = (gap, workout)
    return best[1] if best else None


def _distance(moment: datetime, begin: datetime, end: datetime) -> timedelta:
    if moment < begin:
        return begin - moment
    return max(moment - end, timedelta(0))


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _rows(user_id: uuid.UUID, sets: Sequence[SetEntry], source: str) -> list[GymSet]:
    return [
        GymSet(
            user_id=user_id,
            position=position,
            category=entry.category,
            exercise=entry.exercise,
            reps=entry.reps,
            weight_kg=entry.weight_kg,
            duration_s=entry.duration_s,
            source=source,
        )
        for position, entry in enumerate(sets)
    ]


async def replace_sets(
    session: AsyncSession, workout: GymWorkout, sets: Sequence[SetEntry], *, source: str
) -> None:
    before = {SetEntry.of(row) for row in workout.sets if row.source == FROM_GARMIN}
    workout.sets.clear()
    # Positions are unique, so the old rows have to be gone before the new ones arrive.
    await session.flush()
    rows = _rows(workout.user_id, sets, source)
    for row, entry in zip(rows, sets, strict=True):
        if source == FROM_PERSON and entry in before:
            row.source = FROM_GARMIN
    workout.sets.extend(rows)
    workout.updated_at = datetime.now(UTC)


async def get(
    session: AsyncSession, *, user_id: uuid.UUID, workout_id: uuid.UUID
) -> GymWorkout | None:
    """One workout, only if it is this person's."""
    row: GymWorkout | None = await session.scalar(
        select(GymWorkout).where(
            GymWorkout.id == workout_id,
            GymWorkout.user_id == user_id,
            GymWorkout.hidden.is_(False),
        )
    )
    return row


def lifted(category: str | None, exercise: str | None, weight: float, reps: int) -> float:
    """What one set comes to: its weight, times its reps, times two for a pair of dumbbells."""
    known = catalogue.find(category, exercise)
    return weight * reps * (2 if known is not None and known.pair else 1)


def volume(sets: Iterable[GymSet]) -> int:
    """All the weight moved, in kg. A set without a weight adds nothing."""
    return round(sum(lifted(s.category, s.exercise, s.weight_kg or 0, s.reps or 0) for s in sets))


async def volumes(
    session: AsyncSession, *, user_id: uuid.UUID, activity_ids: Sequence[str]
) -> dict[str, int]:
    """The same, for the recorded sessions among these activities that have any."""
    rows = await session.scalars(
        select(GymWorkout).where(
            GymWorkout.user_id == user_id,
            GymWorkout.hidden.is_(False),
            GymWorkout.activity_external_id.in_(activity_ids),
        )
    )
    return {
        w.activity_external_id: total
        for w in rows
        if w.activity_external_id and (total := volume(w.sets))
    }


async def recent(
    session: AsyncSession, *, user_id: uuid.UUID, limit: int, before: date | None = None
) -> list[GymWorkout]:
    statement = select(GymWorkout).where(
        GymWorkout.user_id == user_id, GymWorkout.hidden.is_(False)
    )
    if before is not None:
        statement = statement.where(GymWorkout.performed_on < before)
    return list(
        await session.scalars(
            statement.order_by(
                GymWorkout.performed_on.desc(),
                func.coalesce(GymWorkout.started_at, GymWorkout.created_at).desc(),
            ).limit(limit)
        )
    )


async def delete(session: AsyncSession, workout: GymWorkout) -> None:
    if workout.activity_external_id is None:
        await session.delete(workout)
    else:
        workout.hidden = True
    await session.commit()


async def restore(
    session: AsyncSession, *, user_id: uuid.UUID, workout_id: uuid.UUID
) -> GymWorkout | None:
    """Puts back a watch's session that `delete` took out. A typed one is gone for good."""
    row: GymWorkout | None = await session.scalar(
        select(GymWorkout).where(GymWorkout.id == workout_id, GymWorkout.user_id == user_id)
    )
    if row is not None and row.hidden:
        row.hidden = False
        await session.commit()
    return row


async def last_used(session: AsyncSession, *, user_id: uuid.UUID) -> dict[str, GymSet]:
    """The most recent weighted set of each exercise, to pre-fill the next one."""
    rows = await session.scalars(
        select(GymSet)
        .join(GymWorkout, GymWorkout.id == GymSet.workout_id)
        .where(
            GymSet.user_id == user_id,
            GymSet.exercise.is_not(None),
            GymWorkout.hidden.is_(False),
        )
        .order_by(GymSet.exercise, GymWorkout.performed_on.desc(), GymSet.position.desc())
        .distinct(GymSet.exercise)
    )
    return {row.exercise: row for row in rows if row.exercise}


async def earlier_sets(
    session: AsyncSession, workout: GymWorkout
) -> list[tuple[GymWorkout, GymSet]]:
    """Every set of this workout's exercises from days before it, newest first."""
    names = {row.exercise for row in workout.sets if row.exercise}
    if not names:
        return []
    rows = await session.execute(
        select(GymWorkout, GymSet)
        .join(GymSet, GymSet.workout_id == GymWorkout.id)
        .where(
            GymWorkout.user_id == workout.user_id,
            GymWorkout.hidden.is_(False),
            GymWorkout.performed_on < workout.performed_on,
            GymSet.exercise.in_(names),
        )
        .order_by(GymWorkout.performed_on.desc(), GymWorkout.id, GymSet.position)
    )
    return [(row[0], row[1]) for row in rows.all()]
