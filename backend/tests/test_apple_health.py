"""Apple Health, end to end: what is kept, what outranks it, and what it makes possible."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_body_api import (
    ME,
    OTHER,
    SERVICE_KEY,
    TODAY,
    USER_ID,
    ClientFactory,
    client,
    user,
)
from tests.test_files_read import START, gpx
from tests.test_uploads_api import _file
from vitals.analytics.series import load_inputs
from vitals.db.models import Activity, AppUser, MetricDaily, SleepSession, VitalsScore
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import daily_series
from vitals.workers import jobs

__all__ = ["client", "user"]


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITALS_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _night(day: date, *, asleep_h: float = 7.5, stages: bool = True) -> dict[str, Any]:
    woke = datetime(day.year, day.month, day.day, 6, 30, tzinfo=UTC)
    asleep = int(asleep_h * 3600)
    night: dict[str, Any] = {
        "date": day.isoformat(),
        "started_at": (woke - timedelta(seconds=asleep + 1200)).isoformat(),
        "ended_at": woke.isoformat(),
        "asleep_s": asleep,
    }
    if stages:
        night |= {"deep_s": 4200, "rem_s": 5400, "light_s": asleep - 9600, "awake_s": 1200}
    return night


def _day(day: date, **figures: float) -> dict[str, Any]:
    return {"date": day.isoformat(), **figures}


def _run(days_ago: int) -> dict[str, Any]:
    at = datetime.now(UTC).replace(hour=1, minute=0) - timedelta(days=days_ago)
    return {
        "started_at": at.isoformat(),
        "seconds": 1800,
        "type": "Running",
        "metres": 6000,
        "avg_hr": 150,
        "calories": 400,
    }


async def _send(http: httpx.AsyncClient, body: Any, headers: dict[str, str] = ME) -> Any:
    answer = await http.post("/apple-health", json=body, headers=headers)
    assert answer.status_code == 200, answer.text
    return answer.json()


async def test_weeks_of_it_give_a_readiness_with_no_garmin_at_all(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    days = [TODAY - timedelta(days=n) for n in range(60)]
    body = {
        "days": [
            _day(d, resting_hr=52 + n % 3, hrv_ms=55 + n % 5, steps=9000, weight_kg=70.5)
            for n, d in enumerate(days)
        ],
        "nights": [_night(d) for d in days],
        "workouts": [_run(n) for n in range(1, 40, 3)],
    }
    async with client() as http:
        first = await _send(http, body)
        assert first == {"days": 60, "nights": 60, "workouts": 13, "changed": True}
        again = await _send(http, body)
        assert (again["workouts"], again["changed"]) == (0, False)

        today = (await http.get("/today", headers=ME)).json()
        status = (await http.get("/garmin/status", headers=ME)).json()
        about = (await http.get("/about", headers=ME)).text
        elsewhere = (await http.get("/today", headers=OTHER)).json()
    assert today["score"] is not None
    assert {h["key"] for h in today["headlines"]} >= {"sleep", "resting_hr"}
    assert status["needs_login"] and status["apple_at"] and status["uploads"] == 13
    assert "resting heart rate" in about
    assert elsewhere["score"] is None

    held = await pg_session.scalar(select(Activity).limit(1))
    assert held is not None and (held.avg_hr, held.calories) == (150, 400)
    assert held.activity_type == "running"


async def test_a_day_that_grows_is_replaced_and_worked_out_again(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        await _send(http, {"days": [_day(TODAY, steps=400), _day(TODAY, steps=900)]})
        assert (await _send(http, {"days": [_day(TODAY, steps=5000)]}))["changed"]
        # An hour's steps sent alone are part of the day, not all of it.
        assert not (await _send(http, {"days": [_day(TODAY, steps=300)]}))["changed"]
        # Later parts of a big export wait for the last one.
        old = TODAY - timedelta(days=30)
        await _send(http, {"nights": [_night(old)], "finish": False})
        before = await pg_session.scalar(select(func.count()).select_from(VitalsScore))
        assert before == 0
        await _send(http, {})
    assert await pg_session.scalar(select(func.count()).select_from(VitalsScore))
    held = {
        (m.metric, m.calendar_date): (m.value, m.unit)
        for m in await pg_session.scalars(select(MetricDaily))
    }
    assert held[(silver.STEPS, TODAY)] == (5000, "count")
    assert held[(silver.SLEEP_DURATION, old)] == (7.5 * 3600, "s")


async def test_garmin_leads_and_the_two_kinds_of_hrv_never_mix(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    yesterday = TODAY - timedelta(days=1)
    earlier = TODAY - timedelta(days=2)
    woke = datetime(TODAY.year, TODAY.month, TODAY.day, 7, tzinfo=UTC)
    pg_session.add_all(
        [
            MetricDaily(
                user_id=USER_ID,
                metric=metric,
                calendar_date=day,
                source="garmin",
                value=value,
                unit=silver.unit_for(metric),
            )
            for metric, day, value in (
                (silver.RESTING_HR, TODAY, 48),
                (silver.HRV_OVERNIGHT_AVG, TODAY, 80),
                (silver.HRV_OVERNIGHT_AVG, yesterday, 82),
            )
        ]
        + [
            SleepSession(
                user_id=USER_ID,
                source="garmin",
                calendar_date=TODAY,
                started_at=woke - timedelta(hours=8),
                ended_at=woke,
                duration_s=7 * 3600,
            )
        ]
    )
    await pg_session.commit()
    async with client() as http:
        await _send(
            http,
            {
                "days": [_day(d, resting_hr=60, hrv_ms=40) for d in (TODAY, yesterday, earlier)],
                "nights": [_night(TODAY, asleep_h=5), _night(yesterday)],
            },
        )

    async def series(metric: str) -> dict[date, float]:
        points = await daily_series(pg_session, user_id=USER_ID, metric=metric)
        return {p.calendar_date: p.value for p in points}

    assert await series(silver.RESTING_HR) == {TODAY: 48, yesterday: 60, earlier: 60}
    # The day only Apple covered stays a gap.
    assert await series(silver.HRV_OVERNIGHT_AVG) == {TODAY: 80, yesterday: 82}
    inputs = await load_inputs(pg_session, user_id=USER_ID, metrics=[], start=yesterday, end=TODAY)
    assert inputs.nights[TODAY].duration_s == 7 * 3600
    assert inputs.nights[yesterday].duration_s == int(7.5 * 3600)


async def test_a_route_from_the_phone_keeps_the_heart_rate_beside_it(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        body = _file(gpx(heart=None), type="Running", avg_hr=149, max_hr=171, calories=380)
        answer = await http.post("/uploads", json=body, headers=ME)
        assert answer.status_code == 200, answer.text
        # The same outing, now in a delivery from the phone.
        workout = {**_run(1), "started_at": START.isoformat()}
        assert (await _send(http, {"workouts": [workout]}))["workouts"] == 0
    row = await pg_session.scalar(select(Activity))
    assert row is not None
    assert (row.avg_hr, row.max_hr, row.calories) == (149, 171, 380)


async def test_the_phone_gets_in_by_the_service_key_only(
    client: ClientFactory, user: AppUser
) -> None:
    path = f"/internal/users/{USER_ID}/apple-health"
    body = {"days": [_day(TODAY, steps=100)]}
    async with client() as http:
        assert (await http.post(path, json=body, headers=ME)).status_code == 404
        assert (await http.post("/apple-health", json=body)).status_code == 401
    async with client(VITALS_SERVICE_KEY=SERVICE_KEY) as http:
        key = {"X-Service-Key": SERVICE_KEY}
        assert (await http.post(path, json=body, headers=ME)).status_code == 401
        assert (await http.post(path, json=body, headers=key)).json()["changed"]
        nobody = f"/internal/users/{uuid.uuid4()}/apple-health"
        assert (await http.post(nobody, json=body, headers=key)).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"days": [{"date": "2026-01-01", "resting_hr": 900}]},
        {"nights": [{**_night(date(2026, 1, 2)), "ended_at": "2025-12-01T06:00:00Z"}]},
        {"workouts": [{"started_at": "2026-01-01T06:00:00", "seconds": 60}]},
    ],
)
async def test_what_cannot_be_right_is_refused(
    client: ClientFactory, user: AppUser, body: dict[str, Any]
) -> None:
    async with client() as http:
        assert (await http.post("/apple-health", json=body, headers=ME)).status_code == 422


async def test_the_scheduled_run_moves_them_on_a_day(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with client() as http:
        await _send(http, {"days": [_day(TODAY, steps=100)]})
    seen: list[uuid.UUID] = []

    async def _seen(_: AsyncSession, *, user_id: uuid.UUID) -> None:
        seen.append(user_id)

    class Maker:
        def __call__(self) -> Any:
            return self

        async def __aenter__(self) -> AsyncSession:
            return pg_session

        async def __aexit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: Maker())
    monkeypatch.setattr(jobs, "rebuild_uploads", _seen)
    await jobs._refresh_uploads(email=None)
    assert seen == [USER_ID]
