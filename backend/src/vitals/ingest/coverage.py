"""Which days exist, which are missing, and which Garmin simply has nothing for.

The question "is my data complete?" has three answers per day, not two. Bronze can show
that a day is there. It cannot tell a day the watch was in a drawer from a day nobody
ever asked about, because an empty answer leaves no payload. `fetch_mark` keeps the
empty answers and the refusals, and this module puts the two together:

* **data** — a payload for that day, fetched after the day was over;
* **empty** — Garmin was asked after the day was over and had nothing;
* **refused** — Garmin kept failing on it, and we stopped asking;
* **partial** — last fetched while the day was still going, so it may be half a day;
* **missing** — never asked.

The last two are gaps. `vitals coverage` prints them and the repair pass fills them.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vitals.db.bulk import chunked
from vitals.db.models import Activity, FetchMark, MetricDaily, RawFile, RawPayload
from vitals.db.models.training import MARK_DATA, MARK_EMPTY, MARK_ERROR
from vitals.normalize import canonical as c
from vitals.sources.garmin.endpoints import (
    ACTIVITY_DETAIL,
    DAILY_ENDPOINTS,
    RANGE_ENDPOINTS,
    ActivityDetail,
    Kind,
)

SOURCE = "garmin"
DATA = "data"
EMPTY = "empty"
REFUSED = "refused"
PARTIAL = "partial"
MISSING = "missing"
GAPS = frozenset({PARTIAL, MISSING})

# Failures in a row before a day or an activity is left alone.
GIVE_UP_AFTER = 3
FIT = "fit"

# Endpoints answered per day. Weekly ones have no days to be missing, and the one-rep
# estimate only exists for today: asking about last month answers with this month.
DAY_ENDPOINTS: tuple[str, ...] = tuple(
    e.name
    for e in (*RANGE_ENDPOINTS, *DAILY_ENDPOINTS)
    if e.kind is not Kind.WEEKLY and e.name not in ("one_rep_max", "weekly_intensity_minutes")
)


@dataclass(frozen=True, slots=True)
class TypeCoverage:
    """One kind of data across the window."""

    endpoint: str
    days: dict[date, str]

    def count(self, *statuses: str) -> int:
        return sum(1 for status in self.days.values() if status in statuses)

    @property
    def gaps(self) -> list[date]:
        return sorted(day for day, status in self.days.items() if status in GAPS)


@dataclass(frozen=True, slots=True)
class DetailCoverage:
    """One kind of per-activity detail."""

    name: str
    expected: int
    have: int
    # Ids still worth asking for, newest first.
    wanted: list[tuple[str, date | None]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Coverage:
    since: date
    until: date
    types: list[TypeCoverage]
    details: list[DetailCoverage]

    @property
    def gaps(self) -> dict[str, list[date]]:
        return {t.endpoint: t.gaps for t in self.types if t.gaps}

    @property
    def complete(self) -> bool:
        return not self.gaps and not any(d.wanted for d in self.details)


def _settled(day: date, checked_at: datetime) -> bool:
    """Whether an answer was collected after the day it is about had finished."""
    return checked_at >= datetime.combine(day + timedelta(days=1), time.min, tzinfo=UTC)


async def first_day(session: AsyncSession, *, user_id: uuid.UUID) -> date | None:
    """The first day the watch recorded a person rather than a zero."""
    found: date | None = await session.scalar(
        select(func.min(MetricDaily.calendar_date)).where(
            MetricDaily.user_id == user_id,
            MetricDaily.source == SOURCE,
            MetricDaily.metric.in_((c.STEPS, c.RESTING_HR, c.SLEEP_DURATION)),
            MetricDaily.value > 0,
        )
    )
    return found


async def load(session: AsyncSession, *, user_id: uuid.UUID, since: date, until: date) -> Coverage:
    """Coverage of every daily data type and all activity detail over a window."""
    span = [since + timedelta(days=n) for n in range((until - since).days + 1)]
    status: dict[tuple[str, date], str] = {}

    marks = await session.execute(
        select(
            FetchMark.endpoint,
            FetchMark.calendar_date,
            FetchMark.outcome,
            FetchMark.failures,
            FetchMark.checked_at,
        ).where(
            FetchMark.user_id == user_id,
            FetchMark.source == SOURCE,
            FetchMark.calendar_date.between(since, until),
        )
    )
    for endpoint, day, outcome, failures, checked_at in marks.all():
        if outcome == MARK_ERROR:
            status[endpoint, day] = REFUSED if failures >= GIVE_UP_AFTER else MISSING
        elif not _settled(day, checked_at):
            status[endpoint, day] = PARTIAL
        else:
            status[endpoint, day] = DATA if outcome == MARK_DATA else EMPTY

    rows = await session.execute(
        select(RawPayload.endpoint, RawPayload.calendar_date, func.max(RawPayload.last_seen_at))
        .where(
            RawPayload.user_id == user_id,
            RawPayload.source == SOURCE,
            RawPayload.entity_key.is_(None),
            RawPayload.calendar_date.between(since, until),
        )
        .group_by(RawPayload.endpoint, RawPayload.calendar_date)
    )
    for endpoint, day, seen_at in rows.all():
        if day is None:  # pragma: no cover - excluded by the range above
            continue
        if _settled(day, seen_at):
            status[endpoint, day] = DATA
        # A half-day payload is a gap unless Garmin has since refused to complete it.
        elif status.get((endpoint, day)) not in (DATA, REFUSED):
            status[endpoint, day] = PARTIAL

    types = [
        TypeCoverage(name, {day: status.get((name, day), MISSING) for day in span})
        for name in DAY_ENDPOINTS
    ]
    return Coverage(
        since=since,
        until=until,
        types=types,
        details=await _details(session, user_id=user_id, since=since, until=until),
    )


async def _details(
    session: AsyncSession, *, user_id: uuid.UUID, since: date, until: date
) -> list[DetailCoverage]:
    activities = (
        await session.execute(
            select(Activity.external_id, Activity.activity_type, Activity.started_at)
            .where(
                Activity.user_id == user_id,
                Activity.source == SOURCE,
                func.date(Activity.started_at).between(since, until),
            )
            .order_by(Activity.started_at.desc())
        )
    ).all()

    out: list[DetailCoverage] = []
    for detail in ACTIVITY_DETAIL:
        relevant = [
            (key, started.date() if started else None)
            for key, kind, started in activities
            if detail.applies_to(kind)
        ]
        done = await answered_entities(session, user_id=user_id, endpoint=detail.name)
        wanted = [pair for pair in relevant if pair[0] not in done]
        out.append(DetailCoverage(detail.name, len(relevant), len(relevant) - len(wanted), wanted))

    recorded = set(
        (
            await session.execute(
                select(RawFile.entity_key).where(
                    RawFile.user_id == user_id, RawFile.source == SOURCE, RawFile.kind == FIT
                )
            )
        ).scalars()
    ) | await answered_entities(session, user_id=user_id, endpoint=FIT)
    everything = [(key, started.date() if started else None) for key, _, started in activities]
    wanted = [pair for pair in everything if pair[0] not in recorded]
    out.append(DetailCoverage(FIT, len(everything), len(everything) - len(wanted), wanted))
    return out


async def answered_entities(
    session: AsyncSession, *, user_id: uuid.UUID, endpoint: str
) -> set[str]:
    """Activity ids that need no further asking: held, empty, or given up on."""
    held = await session.execute(
        select(RawPayload.entity_key)
        .where(
            RawPayload.user_id == user_id,
            RawPayload.source == SOURCE,
            RawPayload.endpoint == endpoint,
            RawPayload.entity_key.is_not(None),
        )
        .distinct()
    )
    marked = await session.execute(
        select(FetchMark.entity_key).where(
            FetchMark.user_id == user_id,
            FetchMark.source == SOURCE,
            FetchMark.endpoint == endpoint,
            FetchMark.entity_key.is_not(None),
            (FetchMark.outcome != MARK_ERROR) | (FetchMark.failures >= GIVE_UP_AFTER),
        )
    )
    return {key for key in (*held.scalars(), *marked.scalars()) if key is not None}


async def missing_details(
    session: AsyncSession, *, user_id: uuid.UUID, activity_id: str, kind: str | None
) -> list[ActivityDetail]:
    """What Garmin has not been asked about this one activity yet."""
    held = await session.scalars(
        select(RawPayload.endpoint).where(
            RawPayload.user_id == user_id,
            RawPayload.source == SOURCE,
            RawPayload.entity_key == activity_id,
        )
    )
    marked = await session.scalars(
        select(FetchMark.endpoint).where(
            FetchMark.user_id == user_id,
            FetchMark.source == SOURCE,
            FetchMark.entity_key == activity_id,
            (FetchMark.outcome != MARK_ERROR) | (FetchMark.failures >= GIVE_UP_AFTER),
        )
    )
    done = {*held, *marked}
    return [d for d in ACTIVITY_DETAIL if d.applies_to(kind) and d.name not in done]


async def mark(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    endpoint: str,
    outcomes: Iterable[tuple[date | None, str | None, str]],
) -> None:
    """Record what came back for each (day, activity) asked about."""
    now = datetime.now(UTC)
    rows = [
        {
            "id": uuid.uuid4(),
            "user_id": user_id,
            "source": SOURCE,
            "endpoint": endpoint,
            "calendar_date": day,
            "entity_key": key,
            "outcome": outcome,
            "failures": 1 if outcome == MARK_ERROR else 0,
            "checked_at": now,
        }
        for day, key, outcome in outcomes
    ]
    for group in chunked(rows):
        insert = pg_insert(FetchMark).values(group)
        await session.execute(
            insert.on_conflict_do_update(
                constraint="uq_fetch_mark_question",
                set_={
                    "outcome": insert.excluded.outcome,
                    "checked_at": insert.excluded.checked_at,
                    "failures": case(
                        (insert.excluded.outcome == MARK_ERROR, FetchMark.failures + 1),
                        else_=0,
                    ),
                },
            )
        )
    await session.commit()


def outcomes_for(
    window: tuple[date, date], with_data: Collection[date], stored_by_day: bool
) -> list[tuple[date | None, str | None, str]]:
    """Marks for a finished call: the empty days, and the days inside an unsplit answer.

    A day that has its own payload needs no mark; the payload is the evidence.
    """
    start, end = window
    marks: list[tuple[date | None, str | None, str]] = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        if day not in with_data:
            marks.append((day, None, MARK_EMPTY))
        elif not stored_by_day:
            marks.append((day, None, MARK_DATA))
    return marks
