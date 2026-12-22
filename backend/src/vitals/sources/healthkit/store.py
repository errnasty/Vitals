"""Keeping what Apple Health sends.

Everything is an upsert, because the same day comes again and again: an app on a phone
sends today's steps every hour, and an export carries ten years each time. Only what
differs from what is held counts as a change, so a repeat costs no recalculation.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vitals.db.models import MetricDaily, SleepSession, SourceConnection
from vitals.normalize import canonical as silver
from vitals.sources.files import SOURCE as FILE_SOURCE
from vitals.sources.healthkit import SOURCE

# Apple gives heart-rate variability as SDNN over a few minutes, now and then through the
# day; Garmin gives RMSSD over the night. Both rise with recovery and neither converts to
# the other, which is why the resolver never mixes the two in one series.
METRICS = {
    "resting_hr": silver.RESTING_HR,
    "hrv_ms": silver.HRV_OVERNIGHT_AVG,
    "steps": silver.STEPS,
    "weight_kg": silver.WEIGHT,
    "body_fat_pct": silver.BODY_FAT_PCT,
    "vo2max": silver.VO2MAX_RUNNING,
}
# More rows than this in one statement and Postgres runs out of parameters.
AT_ONCE = 1000


@dataclass(frozen=True, slots=True)
class Reading:
    day: date
    metric: str
    value: float


@dataclass(frozen=True, slots=True)
class AppleNight:
    """One night, dated by the morning it ended."""

    day: date
    started_at: datetime
    ended_at: datetime
    asleep_s: int
    # None when the phone knew only that someone was asleep, not how deeply.
    deep_s: int | None = None
    rem_s: int | None = None
    light_s: int | None = None
    awake_s: int | None = None

    def readings(self) -> list[Reading]:
        parts = {
            silver.SLEEP_DURATION: self.asleep_s,
            silver.SLEEP_DEEP: self.deep_s,
            silver.SLEEP_REM: self.rem_s,
            silver.SLEEP_LIGHT: self.light_s,
            silver.SLEEP_AWAKE: self.awake_s,
        }
        return [Reading(self.day, metric, float(v)) for metric, v in parts.items() if v is not None]


async def save(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    readings: Sequence[Reading],
    nights: Sequence[AppleNight],
) -> date | None:
    """Store readings and nights. Hands back the first day that changed, if any did."""
    # The last of two for one day wins: Postgres refuses to write a row twice at once.
    last = {(r.metric, r.day): r for r in (*readings, *(p for n in nights for p in n.readings()))}
    changed: list[date] = []
    rows = [
        {
            "id": uuid.uuid4(),
            "user_id": user_id,
            "metric": r.metric,
            "calendar_date": r.day,
            "source": SOURCE,
            "value": r.value,
            "unit": silver.unit_for(r.metric),
        }
        for r in last.values()
    ]
    for start in range(0, len(rows), AT_ONCE):
        metrics = pg_insert(MetricDaily).values(rows[start : start + AT_ONCE])
        changed += await session.scalars(
            metrics.on_conflict_do_update(
                constraint="uq_metric_daily_point",
                set_={"value": metrics.excluded.value, "computed_at": func.now()},
                # A day's steps only grow: a smaller count is part of a day, sent alone.
                where=and_(
                    MetricDaily.value.is_distinct_from(metrics.excluded.value),
                    or_(
                        MetricDaily.metric != silver.STEPS,
                        metrics.excluded.value > MetricDaily.value,
                    ),
                ),
            ).returning(MetricDaily.calendar_date)
        )

    slept = [
        {
            "id": uuid.uuid4(),
            "user_id": user_id,
            "source": SOURCE,
            "calendar_date": n.day,
            "started_at": n.started_at,
            "ended_at": n.ended_at,
            "duration_s": n.asleep_s,
            "deep_s": n.deep_s,
            "rem_s": n.rem_s,
            "light_s": n.light_s,
            "awake_s": n.awake_s,
        }
        for n in {n.day: n for n in nights}.values()
    ]
    for start in range(0, len(slept), AT_ONCE):
        sessions = pg_insert(SleepSession).values(slept[start : start + AT_ONCE])
        written = ("started_at", "ended_at", "duration_s", "deep_s", "rem_s", "light_s", "awake_s")
        changed += await session.scalars(
            sessions.on_conflict_do_update(
                constraint="uq_sleep_session_night",
                set_={
                    **{name: sessions.excluded[name] for name in written},
                    "computed_at": func.now(),
                },
                where=or_(
                    *(
                        getattr(SleepSession, name).is_distinct_from(sessions.excluded[name])
                        for name in written
                    )
                ),
            ).returning(SleepSession.calendar_date)
        )

    await _touch(session, user_id, min(changed, default=None))
    await session.commit()
    return min(changed, default=None)


async def _touch(session: AsyncSession, user_id: uuid.UUID, changed: date | None) -> None:
    """Note that something arrived, and from which day the figures above it are now old."""
    now = datetime.now(UTC)
    row = pg_insert(SourceConnection).values(
        id=uuid.uuid4(),
        user_id=user_id,
        source=SOURCE,
        status="active",
        last_attempt_at=now,
        backfill_cursor=changed,
    )
    await session.execute(
        row.on_conflict_do_update(
            constraint="uq_source_connection_user_id_source",
            set_={
                "last_attempt_at": now,
                # `least` skips nulls, so days still waiting to be redone are kept.
                "backfill_cursor": func.least(
                    SourceConnection.backfill_cursor, row.excluded.backfill_cursor
                ),
            },
        )
    )
    # Hearing from the phone means a day with no workout was a day off, not a gap.
    await session.execute(
        update(SourceConnection)
        .where(SourceConnection.user_id == user_id, SourceConnection.source == FILE_SOURCE)
        .values(last_attempt_at=now)
    )


async def connection(session: AsyncSession, user_id: uuid.UUID) -> SourceConnection | None:
    row: SourceConnection | None = await session.scalar(
        select(SourceConnection).where(
            SourceConnection.user_id == user_id, SourceConnection.source == SOURCE
        )
    )
    return row


async def waiting(session: AsyncSession, *, user_id: uuid.UUID) -> date | None:
    """The first day that changed since the figures above were last worked out."""
    held = await connection(session, user_id)
    return held.backfill_cursor if held else None


async def settled(session: AsyncSession, *, user_id: uuid.UUID, since: date) -> None:
    """Everything from `since` on has been worked out. A day sent meanwhile stays waiting."""
    await session.execute(
        update(SourceConnection)
        .where(
            SourceConnection.user_id == user_id,
            SourceConnection.source == SOURCE,
            SourceConnection.backfill_cursor >= since,
        )
        .values(backfill_cursor=None, last_success_at=datetime.now(UTC))
    )
    await session.commit()
