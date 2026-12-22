"""Keeping uploaded activities, and working out what a watch would have measured.

An upload is written straight to the activity table, because there is nothing to fetch
again: the file itself is kept beside it, and what the detail screen draws is kept as
one payload. `prepare` then fills in what everything above silver expects.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import uuid
from bisect import bisect_right
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vitals.analytics import pace
from vitals.analytics.series import load_of
from vitals.db.models import (
    Activity,
    ActivityDetail,
    AppUser,
    GymSet,
    GymWorkout,
    MetricDaily,
    RawFile,
    RawPayload,
    SourceConnection,
)
from vitals.db.models.gym import FROM_PERSON
from vitals.ingest import files
from vitals.ingest.raw_store import RawRecord, RawStore
from vitals.logging import get_logger
from vitals.normalize import canonical as silver
from vitals.normalize.fit import summarise
from vitals.profile.fit import max_hr
from vitals.sources.files import PAGE, SOURCE
from vitals.sources.files.read import Recording, Unreadable, check, read
from vitals.sources.files.sports import on_foot, settle
from vitals.sources.garmin.endpoints import STRENGTH_TYPES
from vitals.sources.healthkit import SOURCE as APPLE

log = get_logger(__name__)

# Two recordings of one outing rarely start on the same second.
SAME_START = timedelta(minutes=2)
GENTLE_TYPES = STRENGTH_TYPES | {"yoga", "pilates"}


@dataclass(frozen=True, slots=True)
class Upload:
    """One activity as it arrives. With no file, the numbers were typed in somewhere."""

    file: str | None = None
    name: str | None = None
    kind: str | None = None
    # What to call it when neither the file nor `kind` says.
    guess: str | None = None
    started_at: datetime | None = None
    seconds: float | None = None
    metres: float | None = None
    # What a phone measured beside a file that holds only the route.
    avg_hr: float | None = None
    max_hr: float | None = None
    calories: float | None = None


async def add(
    session: AsyncSession, *, user_id: uuid.UUID, upload: Upload
) -> tuple[Activity, bool]:
    """Store one activity. Hands back the row, and whether it is new."""
    fmt, blob, found = await asyncio.to_thread(_open, upload)
    for name in ("avg_hr", "max_hr", "calories"):
        setattr(found, name, getattr(found, name) or getattr(upload, name))
    held = await _same(session, user_id, found)
    if held is not None:
        return held, False

    details = await asyncio.to_thread(summarise, found.streams)
    moving = found.moving_s or found.duration_s
    row = Activity(
        user_id=user_id,
        source=SOURCE,
        external_id=f"{SOURCE}-{int(found.started_at.timestamp())}",
        name=(upload.name or found.name or "")[:255].strip() or None,
        activity_type=settle(upload.kind, found.kind, upload.guess),
        started_at=found.started_at,
        duration_s=found.duration_s,
        moving_duration_s=found.moving_s,
        distance_m=found.distance_m,
        elevation_gain_m=found.ascent_m,
        elevation_loss_m=found.descent_m,
        avg_speed_mps=found.distance_m / moving if found.distance_m else None,
        max_speed_mps=found.max_speed_mps,
        calories=found.calories,
        avg_hr=found.avg_hr,
        max_hr=found.max_hr,
        avg_power=found.avg_power,
        max_power=found.max_power,
        normalized_power=details.normalized_power,
        computed_at=datetime.now(UTC),
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        # The same file twice in one batch. The other copy is on its way in.
        await session.rollback()
        held = await _same(session, user_id, found)
        if held is None:  # pragma: no cover - it was there a moment ago
            raise
        return held, False

    if len(found.streams):
        session.add(
            ActivityDetail(
                user_id=user_id,
                activity_id=row.id,
                source=SOURCE,
                external_id=row.external_id,
                **asdict(details),
            )
        )
    await _touch(session, user_id)
    day = found.started_at.date()
    page = {
        "laps": [asdict(lap) for lap in found.laps],
        "samples": [asdict(sample) for sample in found.samples()],
        "cadence": found.cadence,
    }
    await RawStore(session, user_id=user_id, source=SOURCE).store(
        [RawRecord(PAGE, page, calendar_date=day, entity_key=row.external_id)]
    )
    if blob:
        await files.put(
            session,
            user_id=user_id,
            source=SOURCE,
            kind=fmt,
            entity_key=row.external_id,
            content=blob,
            calendar_date=day,
        )
    return row, True


def _open(upload: Upload) -> tuple[str, bytes, Recording]:
    if upload.file is not None:
        try:
            return read(base64.b64decode(upload.file, validate=True))
        except binascii.Error as exc:
            raise Unreadable("This file didn't arrive in one piece.") from exc
    if upload.started_at is None or not upload.seconds:
        raise Unreadable("This activity has no file, and no time or duration either.")
    found = Recording(
        kind=None,
        started_at=upload.started_at,
        duration_s=upload.seconds,
        distance_m=upload.metres or None,
    )
    check(found)
    return "none", b"", found


async def _same(session: AsyncSession, user_id: uuid.UUID, found: Recording) -> Activity | None:
    """What is already held for this outing, from here or from a watch."""
    row: Activity | None = await session.scalar(
        select(Activity)
        .where(
            Activity.user_id == user_id,
            Activity.started_at.between(
                found.started_at - SAME_START, found.started_at + SAME_START
            ),
        )
        .limit(1)
    )
    return row


async def _connection(session: AsyncSession, user_id: uuid.UUID) -> SourceConnection | None:
    row: SourceConnection | None = await session.scalar(
        select(SourceConnection).where(
            SourceConnection.user_id == user_id, SourceConnection.source == SOURCE
        )
    )
    return row


async def _touch(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Note that this person uploads, which is what puts them in the scheduled rebuild."""
    now = datetime.now(UTC)
    row = pg_insert(SourceConnection).values(
        id=uuid.uuid4(), user_id=user_id, source=SOURCE, status="active", last_attempt_at=now
    )
    await session.execute(
        row.on_conflict_do_update(
            constraint="uq_source_connection_user_id_source", set_={"last_attempt_at": now}
        )
    )


async def held(session: AsyncSession, *, user_id: uuid.UUID) -> int:
    """How many activities this person has uploaded."""
    return (
        await session.scalar(
            select(func.count()).where(Activity.user_id == user_id, Activity.source == SOURCE)
        )
        or 0
    )


async def starts(session: AsyncSession, *, user_id: uuid.UUID) -> list[int]:
    """When everything held began, wherever it came from."""
    rows = await session.scalars(
        select(Activity.started_at).where(
            Activity.user_id == user_id, Activity.started_at.is_not(None)
        )
    )
    return sorted(int(moment.timestamp()) for moment in rows if moment)


async def people(session: AsyncSession, *, email: str | None = None) -> list[AppUser]:
    """Everyone whose figures come at least partly from uploads or from Apple Health."""
    sends = select(SourceConnection.user_id).where(SourceConnection.source.in_((SOURCE, APPLE)))
    statement = (
        select(AppUser)
        .where(AppUser.id.in_(sends), AppUser.is_active)
        .order_by(AppUser.created_at, AppUser.id)
    )
    if email is not None:
        statement = statement.where(AppUser.email == email.lower())
    return list(await session.scalars(statement))


async def find(session: AsyncSession, *, user_id: uuid.UUID, activity_id: str) -> Activity | None:
    """One uploaded activity, only if it is this person's."""
    row: Activity | None = await session.scalar(
        select(Activity).where(
            Activity.user_id == user_id,
            Activity.source == SOURCE,
            Activity.external_id == activity_id,
        )
    )
    return row


async def remove(session: AsyncSession, row: Activity) -> None:
    """Forget an uploaded activity, its file, and a gym entry nobody has filled in."""
    user_id, key = row.user_id, row.external_id
    day = row.started_at.date() if row.started_at else None
    await _let_go(session, user_id, [key])
    for table in (RawFile, RawPayload):
        await session.execute(
            delete(table).where(
                table.user_id == user_id, table.source == SOURCE, table.entity_key == key
            )
        )
    await session.delete(row)
    connection = await _connection(session, user_id)
    if connection is not None and day is not None:
        # The gap it leaves has to be worked out again from that day on.
        connection.backfill_cursor = min(connection.backfill_cursor or day, day)
    await session.commit()


async def _let_go(session: AsyncSession, user_id: uuid.UUID, keys: list[str]) -> None:
    """Part the gym log from activities that are going. What a person typed stays."""
    mine = (GymWorkout.user_id == user_id, GymWorkout.activity_external_id.in_(keys))
    typed = (
        select(GymSet.id)
        .where(GymSet.workout_id == GymWorkout.id, GymSet.source == FROM_PERSON)
        .exists()
    )
    kept = or_(GymWorkout.reviewed, typed)
    await session.execute(
        delete(GymWorkout).where(*mine, ~kept).execution_options(synchronize_session=False)
    )
    await session.execute(
        update(GymWorkout)
        .where(*mine)
        .values(activity_external_id=None)
        .execution_options(synchronize_session=False)
    )


async def prepare(session: AsyncSession, *, user_id: uuid.UUID) -> date | None:
    """Bring what depends on uploads up to date, and say from which day it changed.

    None when nothing did. Safe to run again: it works from what is stored.
    """
    connection = await _connection(session, user_id)
    if connection is None:
        return None
    since_last = connection.last_success_at
    started = datetime.now(UTC)
    await _drop_replaced(session, user_id)

    rows = list(
        await session.scalars(
            select(Activity)
            .where(
                Activity.user_id == user_id,
                Activity.source == SOURCE,
                Activity.started_at.is_not(None),
            )
            .order_by(Activity.started_at)
        )
    )
    changed = [
        row.started_at.date()
        for row in rows
        if row.started_at and (since_last is None or row.computed_at > since_last)
    ]
    if connection.backfill_cursor is not None:
        changed.append(connection.backfill_cursor)

    readings = await _write_vo2max(session, user_id, rows)
    _fill_load(rows, readings)
    if not rows:
        await session.delete(connection)
    else:
        connection.backfill_cursor = None
        connection.last_success_at = started
    await session.commit()
    log.info("files.prepared", activities=len(rows), changed=len(changed))
    return min(changed, default=None)


async def _drop_replaced(session: AsyncSession, user_id: uuid.UUID) -> None:
    """A watch connected later brings its own copy of an outing, and knows more about it."""
    watch = aliased(Activity)
    keys = list(
        await session.scalars(
            select(Activity.external_id)
            .join(
                watch,
                (watch.user_id == Activity.user_id)
                & (watch.source != SOURCE)
                & watch.started_at.between(
                    Activity.started_at - SAME_START, Activity.started_at + SAME_START
                ),
            )
            .where(Activity.user_id == user_id, Activity.source == SOURCE)
            .distinct()
        )
    )
    if not keys:
        return
    await _let_go(session, user_id, keys)
    await session.execute(
        delete(Activity).where(
            Activity.user_id == user_id,
            Activity.source == SOURCE,
            Activity.external_id.in_(keys),
        )
    )


async def _write_vo2max(
    session: AsyncSession, user_id: uuid.UUID, rows: list[Activity]
) -> dict[date, float]:
    ceiling = max_hr([row.max_hr for row in rows if row.max_hr])
    runs = [
        pace.Run(row.started_at.date(), row.distance_m, _moving(row), row.avg_hr)
        for row in rows
        if row.started_at and row.distance_m and _moving(row) and _runs(row)
    ]
    readings = pace.vo2max(runs, ceiling.value if ceiling else None)
    await session.execute(
        delete(MetricDaily).where(MetricDaily.user_id == user_id, MetricDaily.source == SOURCE)
    )
    session.add_all(
        MetricDaily(
            user_id=user_id,
            metric=silver.VO2MAX_RUNNING,
            calendar_date=day,
            source=SOURCE,
            value=value,
            unit=silver.unit_for(silver.VO2MAX_RUNNING),
        )
        for day, value in readings.items()
    )
    await session.flush()
    return readings


def _moving(row: Activity) -> float:
    return row.moving_duration_s or row.duration_s or 0.0


def _runs(row: Activity) -> bool:
    # A treadmill's distance is the shoe's guess, but it is the only one there is.
    return "run" in (row.activity_type or "")


def _fill_load(rows: list[Activity], readings: dict[date, float]) -> None:
    """Give an outing with no heart rate the load its pace implies, or a typical one."""
    days = sorted(readings)
    for row in rows:
        seconds = _moving(row)
        if row.avg_hr or row.training_load is not None or not row.started_at or not seconds:
            continue
        if on_foot(row.activity_type) and row.distance_m:
            index = bisect_right(days, row.started_at.date())
            best = readings[days[index - 1]] if index else None
            share = pace.effort(row.distance_m, seconds, best, running=_runs(row))
        else:
            share = pace.GENTLE if row.activity_type in GENTLE_TYPES else pace.MODERATE
        row.training_load = load_of(seconds / 60, share)
