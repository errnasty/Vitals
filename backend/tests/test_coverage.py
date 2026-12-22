"""Telling an empty day from a forgotten one, and filling the forgotten ones."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_garmin_source import TODAY, FakeGarmin, _connection, _source
from vitals.db.models import Activity, AppUser, ExerciseSet, FetchMark, RawPayload
from vitals.ingest import coverage
from vitals.ingest.raw_store import RawRecord, RawStore
from vitals.normalize import normalize
from vitals.sources.garmin.client import GarminError
from vitals.sources.garmin.endpoints import dates_inside, split_dated
from vitals.sources.garmin.plan import plan_repair

YESTERDAY = TODAY - timedelta(days=1)


class Quiet(FakeGarmin):
    """A Garmin with nothing for some methods."""

    def __init__(self, *, empty: set[str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.empty = empty or set()

    async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        answer = await super().call(method, *args, **kwargs)
        return [] if method in self.empty else answer


def _status(report: coverage.Coverage, endpoint: str, day: date) -> str:
    return next(t for t in report.types if t.endpoint == endpoint).days[day]


async def test_an_empty_answer_is_not_a_gap(pg_session: AsyncSession, pg_user: AppUser) -> None:
    source = await _source(pg_session, pg_user, Quiet(empty={"get_spo2_data"}))
    before = await source.coverage(since=YESTERDAY)
    assert _status(before, "spo2", YESTERDAY) == coverage.MISSING

    await source.incremental(days=7)

    after = await source.coverage(since=YESTERDAY)
    assert _status(after, "spo2", YESTERDAY) == coverage.EMPTY
    assert _status(after, "respiration", YESTERDAY) == coverage.DATA


async def test_a_day_fetched_before_it_ended_is_a_gap(
    pg_session: AsyncSession, pg_user: AppUser
) -> None:
    """An outage starting mid-day leaves half a day that looks like a whole one."""
    await RawStore(pg_session, user_id=pg_user.id, source="garmin").store(
        [RawRecord("user_summary", {"totalSteps": 900}, calendar_date=YESTERDAY)]
    )
    noon = datetime(YESTERDAY.year, YESTERDAY.month, YESTERDAY.day, 12, tzinfo=UTC)
    await pg_session.execute(update(RawPayload).values(last_seen_at=noon))
    await pg_session.commit()
    source = await _source(pg_session, pg_user, FakeGarmin())

    report = await source.coverage(since=YESTERDAY)
    assert _status(report, "user_summary", YESTERDAY) == coverage.PARTIAL

    await source.repair(max_requests=50)
    report = await source.coverage(since=YESTERDAY)
    assert _status(report, "user_summary", YESTERDAY) == coverage.DATA


async def test_repair_fills_every_gap_then_goes_quiet(
    pg_session: AsyncSession, pg_user: AppUser
) -> None:
    client = FakeGarmin()
    source = await _source(pg_session, pg_user, client)
    since = TODAY - timedelta(days=5)

    outcome = await source.repair(max_requests=500, since=since)
    assert outcome.status == "success"
    assert (await source.coverage(since=since)).complete

    client.calls.clear()
    again = await source.repair(max_requests=500, since=since)
    assert (again.requests, client.calls) == (0, [])


async def test_repair_respects_its_budget(pg_session: AsyncSession, pg_user: AppUser) -> None:
    client = FakeGarmin()
    source = await _source(pg_session, pg_user, client)
    await source.repair(max_requests=9, since=TODAY - timedelta(days=60))
    assert 0 < len(client.calls) <= 9


async def test_a_refused_day_is_given_up_on(pg_session: AsyncSession, pg_user: AppUser) -> None:
    client = FakeGarmin(errors={"get_spo2_data": GarminError("400")})
    source = await _source(pg_session, pg_user, client)
    for _ in range(coverage.GIVE_UP_AFTER + 2):
        await source.repair(max_requests=100, since=YESTERDAY)

    assert client.count("get_spo2_data") == coverage.GIVE_UP_AFTER
    report = await source.coverage(since=YESTERDAY)
    assert _status(report, "spo2", YESTERDAY) == coverage.REFUSED
    assert report.complete


async def test_an_optional_endpoint_failing_leaves_the_run_successful(
    pg_session: AsyncSession, pg_user: AppUser
) -> None:
    client = FakeGarmin(errors={"get_lactate_threshold": GarminError("404 for this watch")})
    outcome = await (await _source(pg_session, pg_user, client)).incremental(days=7)
    assert outcome.status == "success"


async def test_sets_are_fetched_only_for_strength_and_read_again_while_fresh(
    pg_session: AsyncSession, pg_user: AppUser
) -> None:
    def session_of(key: int, kind: str) -> dict[str, Any]:
        return {
            "activityId": key,
            "startTimeLocal": f"{YESTERDAY} 07:00:00",
            "date": YESTERDAY.isoformat(),
            "activityType": {"typeKey": kind},
        }

    client = FakeGarmin(activities=[session_of(1, "strength_training"), session_of(2, "running")])
    source = await _source(pg_session, pg_user, client)
    await source.incremental(days=7)
    await source.incremental(days=7)

    asked = [args for method, args in client.calls if method == "get_activity_exercise_sets"]
    assert asked == [("1",), ("1",)]
    assert client.count("get_activity_hr_in_timezones") == 2
    assert client.count("get_activity") == 2


async def test_repair_reaches_activities_from_before_a_detail_existed(
    pg_session: AsyncSession, pg_user: AppUser
) -> None:
    pg_session.add(
        Activity(
            user_id=pg_user.id,
            source="garmin",
            external_id="77",
            activity_type="strength_training",
            started_at=datetime(2026, 8, 1, 7, tzinfo=UTC),
        )
    )
    await pg_session.commit()
    client = FakeGarmin()
    source = await _source(pg_session, pg_user, client)
    await source.repair(max_requests=1000, since=date(2026, 7, 30))
    assert client.count("get_activity_exercise_sets") == 1
    # A recording Garmin has nothing for is asked about once, not every six hours.
    await source.repair(max_requests=1000, since=date(2026, 7, 30))
    assert client.count("download_activity") == 1


async def test_a_deleted_set_disappears(pg_session: AsyncSession, pg_user: AppUser) -> None:
    store = RawStore(pg_session, user_id=pg_user.id, source="garmin")

    async def positions(count: int) -> list[int]:
        payload = {
            "exerciseSets": [{"setType": "ACTIVE", "repetitionCount": n + 5} for n in range(count)]
        }
        await store.store([RawRecord("activity_exercise_sets", payload, entity_key="9")])
        await normalize(pg_session, user_id=pg_user.id)
        rows = await pg_session.execute(select(ExerciseSet.position).order_by(ExerciseSet.position))
        return list(rows.scalars())

    assert await positions(3) == [0, 1, 2]
    assert await positions(2) == [0, 1]


async def test_the_breaker_lets_one_run_try_again(
    pg_session: AsyncSession, pg_user: AppUser
) -> None:
    client = FakeGarmin()
    source = await _source(pg_session, pg_user, client)
    await source.incremental(days=1)
    connection = await _connection(pg_session, pg_user)

    connection.consecutive_failures = 5
    connection.last_attempt_at = datetime.now(UTC)
    await pg_session.commit()
    assert (await source.incremental(days=1)).status == "degraded"

    connection.consecutive_failures = 5
    connection.last_attempt_at = datetime.now(UTC) - timedelta(hours=2)
    await pg_session.commit()
    client.calls.clear()
    # The fake never reports successes to the governor, so what matters is that it tried.
    await source.incremental(days=1)
    assert client.calls


async def test_marks_belong_to_one_person(pg_session: AsyncSession, pg_user: AppUser) -> None:
    await (await _source(pg_session, pg_user, FakeGarmin())).repair(
        max_requests=100, since=YESTERDAY
    )
    other = AppUser(email="other@example.com", id=__import__("uuid").uuid4())
    pg_session.add(other)
    await pg_session.commit()
    report = await coverage.load(pg_session, user_id=other.id, since=YESTERDAY, until=YESTERDAY)
    assert all(t.count(coverage.MISSING) == 1 for t in report.types)
    owners = await pg_session.execute(select(FetchMark.user_id).distinct())
    assert set(owners.scalars()) <= {pg_user.id}


# ── planning, without a database ────────────────────────────────────────────────


def test_the_last_month_comes_before_older_history() -> None:
    old, new = TODAY - timedelta(days=200), TODAY - timedelta(days=2)
    plan = plan_repair({"spo2": [old, new], "respiration": [old, new]}, today=TODAY, limit=99)
    assert [(c.endpoint, c.calendar_date) for c in plan] == [
        ("spo2", new),
        ("respiration", new),
        ("spo2", old),
        ("respiration", old),
    ]


def test_old_readiness_is_one_request_per_four_weeks() -> None:
    days = [TODAY - timedelta(days=n) for n in range(1, 57)]
    plan = plan_repair({"training_readiness": days}, today=TODAY, limit=99)
    assert [c.method for c in plan] == ["get_training_readiness_range"] * 2


def test_an_envelope_still_says_which_days_it_covers() -> None:
    envelope = {
        "startDate": "2026-08-01",
        "avg": 41,
        "hillScoreDTOList": [{"calendarDate": "2026-08-03"}, {"calendarDate": "2026-08-05"}],
    }
    assert dates_inside(envelope) == {date(2026, 8, 3), date(2026, 8, 5)}
    assert split_dated([{"calendarDate": "2026-08-03"}]) is not None
