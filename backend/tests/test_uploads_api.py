"""Uploading activities, end to end: what lands, what is refused, what the stats make of it."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_body_api import ME, OTHER, TODAY, USER_ID, ClientFactory, client, user
from tests.test_files_read import START, gpx
from vitals.db.models import (
    Activity,
    ActivityDetail,
    AppUser,
    DerivedDaily,
    GymWorkout,
    MetricDaily,
    RawFile,
    RawPayload,
    SourceConnection,
)
from vitals.sources.files.rebuild import rebuild
from vitals.workers import jobs

__all__ = ["client", "user"]


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VITALS_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _file(blob: bytes, **more: Any) -> dict[str, Any]:
    return {"file": base64.b64encode(blob).decode(), **more}


def _typed(days_ago: int, *, metres: float = 5000, seconds: float = 1500, kind: str = "Run") -> Any:
    at = datetime.now(UTC).replace(hour=1, minute=0) - timedelta(days=days_ago)
    return {"started_at": at.isoformat(), "seconds": seconds, "metres": metres, "type": kind}


async def _send(http: httpx.AsyncClient, body: Any, headers: dict[str, str] = ME) -> Any:
    answer = await http.post("/uploads", json=body, headers=headers)
    assert answer.status_code == 200, answer.text
    return answer.json()


async def test_a_file_becomes_an_activity_with_a_route_laps_and_traces(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        first = await _send(http, _file(gpx(), name="Bedok loop"))
        again = await _send(http, _file(gpx()))
        assert (first["state"], again["state"]) == ("added", "held")
        assert first["id"] == again["id"] == f"file-{int(START.timestamp())}"

        held = (await http.get("/uploads", headers=ME)).json()
        assert held == {"starts": [int(START.timestamp())]}
        assert (await http.get("/uploads", headers=OTHER)).json() == {"starts": []}

        shown = (await http.get(f"/activities/{first['id']}", headers=ME)).json()
        fetched = await http.post(f"/activities/{first['id']}/fetch", headers=ME)
        hidden = await http.get(f"/activities/{first['id']}", headers=OTHER)
        status = (await http.get("/garmin/status", headers=ME)).json()
    assert shown["name"] == "Bedok loop" and shown["type"] == "running"
    assert shown["uploaded"] and not shown["pending"]
    assert shown["route"].startswith("M")
    assert len(shown["laps"]) == 6 and shown["laps"][0]["speed"] == "5:00 /km"
    assert {t["metric"] for t in shown["traces"]} == {"heart_rate", "pace", "elevation"}
    figures = {f["label"]: f["value"] for f in shown["figures"]}
    assert figures["Distance"] == "6.00 km" and figures["Cadence"] == "170 steps/min"
    assert fetched.json() == {"state": "nothing"}
    assert hidden.status_code == 404
    assert (status["connected"], status["uploads"]) == (False, 1)
    kept = await pg_session.scalar(select(RawFile.kind).where(RawFile.source == "file"))
    assert kept == "gpx"


async def test_one_from_the_watch_is_not_added_twice(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    pg_session.add(
        Activity(
            user_id=USER_ID,
            source="garmin",
            external_id="77",
            activity_type="running",
            started_at=START + timedelta(seconds=40),
            duration_s=1800,
        )
    )
    await pg_session.commit()
    async with client() as http:
        answer = await _send(http, _file(gpx()))
    assert (answer["state"], answer["id"]) == ("held", "77")


async def test_a_watch_connected_later_takes_over_what_was_uploaded(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        await _send(http, _file(gpx()))
        await http.post("/uploads/finish", headers=ME)
    pg_session.add(
        Activity(
            user_id=USER_ID,
            source="garmin",
            external_id="78",
            activity_type="running",
            started_at=START,
            duration_s=1800,
        )
    )
    await pg_session.commit()
    await rebuild(pg_session, user_id=USER_ID)
    assert list(await pg_session.scalars(select(Activity.external_id))) == ["78"]


async def test_a_bad_file_says_why_and_leaves_nothing(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        for body in (_file(b"holiday photo"), {"file": "!!"}, {"name": "nothing at all"}):
            answer = await http.post("/uploads", json=body, headers=ME)
            assert answer.status_code == 422 and answer.json()["detail"].endswith(".")
        unsigned = await http.post("/uploads", json=_file(gpx()))
    assert unsigned.status_code == 401
    assert await pg_session.scalar(select(func.count()).select_from(Activity)) == 0


async def test_runs_with_only_time_and_distance_give_a_stamina(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    """A phone in a pocket: no heart rate, no VO2max, no resting days marked by a watch."""
    async with client() as http:
        for days_ago in range(0, 70, 3):
            await _send(http, _typed(days_ago))
        done = (await http.post("/uploads/finish", headers=ME)).json()
        detail = (await http.get("/stats/stamina", headers=ME)).json()
        today = (await http.get("/today", headers=ME)).json()
    assert done["activities"] == 24
    stamina = done["stats"]["stamina"]
    assert stamina["trusted"] and 30 < stamina["value"] < 80
    assert {p["label"] for p in detail["parts"]} == {"VO₂max", "Fitness"}
    # Sleep and recovery need a watch, so there is no readiness and no nagging about it.
    assert today["score"] is None and today["sync_warning"] is None


async def test_time_off_lowers_fitness(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        for days_ago in range(30, 90, 2):
            await _send(http, _typed(days_ago))
        await http.post("/uploads/finish", headers=ME)
    held = await pg_session.scalars(select(DerivedDaily).where(DerivedDaily.metric == "ctl"))
    rows = {row.calendar_date: row.value for row in held}
    assert rows[TODAY] < 0.6 * rows[TODAY - timedelta(days=30)]


async def test_gym_sessions_join_the_log_without_pretending_to_know_the_sets(
    client: ClientFactory, user: AppUser
) -> None:
    async with client() as http:
        added = await _send(http, _typed(1, metres=0, seconds=3600, kind="Weight Training"))
        await http.post("/uploads/finish", headers=ME)
        (workout,) = (await http.get("/gym/workouts", headers=ME)).json()["workouts"]
        shown = (await http.get(f"/activities/{added['id']}", headers=ME)).json()
    assert workout["minutes"] == 60 and workout["sets"] == []
    assert workout["from_garmin"] is False
    assert shown["workout_id"] == workout["id"]


async def test_deleting_an_upload_takes_its_file_and_its_effect_away(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        await _send(http, _typed(5, kind="Weight Training"))
        run = await _send(http, _file(gpx()))
        await http.post("/uploads/finish", headers=ME)
        assert (await http.delete(f"/uploads/{run['id']}", headers=OTHER)).status_code == 404
        assert (await http.delete(f"/uploads/{run['id']}", headers=ME)).status_code == 204
        assert (await http.get(f"/activities/{run['id']}", headers=ME)).status_code == 404
        (left,) = (await http.get("/activities/log", headers=ME)).json()["activities"]
        assert (await http.delete(f"/uploads/{left['id']}", headers=ME)).status_code == 204
        assert (await http.get("/garmin/status", headers=ME)).json()["uploads"] == 0
    for table in (
        ActivityDetail,
        DerivedDaily,
        GymWorkout,
        MetricDaily,
        RawFile,
        RawPayload,
        SourceConnection,
    ):
        assert await pg_session.scalar(select(func.count()).select_from(table)) == 0, table


async def test_a_workout_someone_filled_in_outlives_its_recording(
    client: ClientFactory, user: AppUser
) -> None:
    async with client() as http:
        added = await _send(http, _typed(1, metres=0, seconds=3600, kind="Weight Training"))
        await http.post("/uploads/finish", headers=ME)
        (workout,) = (await http.get("/gym/workouts", headers=ME)).json()["workouts"]
        body = {
            "date": workout["date"],
            "sets": [{"category": "BENCH_PRESS", "exercise": None, "reps": 5, "weight_kg": 60}],
        }
        saved = await http.put(f"/gym/workouts/{workout['id']}", json=body, headers=ME)
        assert saved.status_code == 200, saved.text
        await http.delete(f"/uploads/{added['id']}", headers=ME)
        (kept,) = (await http.get("/gym/workouts", headers=ME)).json()["workouts"]
    assert kept["sets"][0]["reps"] == 5


async def test_the_schedule_keeps_people_without_a_watch_up_to_date(
    client: ClientFactory,
    user: AppUser,
    pg_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with client() as http:
        await _send(http, _typed(3))
    done: list[Any] = []

    async def note(session: AsyncSession, *, user_id: Any) -> None:
        done.append(user_id)

    class Maker:
        def __call__(self) -> Any:
            return self

        async def __aenter__(self) -> AsyncSession:
            return pg_session

        async def __aexit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr(jobs, "get_sessionmaker", lambda: Maker())
    monkeypatch.setattr(jobs, "rebuild_uploads", note)
    await jobs._refresh_uploads(email=None)
    assert done == [USER_ID]


# ── what Ask may read ───────────────────────────────────────────────────────────


async def test_the_summary_answers_with_totals_dates_and_units(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        for days_ago in range(0, 60, 3):
            await _send(http, _typed(days_ago))
        await _send(http, _typed(1, metres=0, seconds=3600, kind="Weight Training"))
        await http.post("/uploads/finish", headers=ME)
        (workout,) = (await http.get("/gym/workouts", headers=ME)).json()["workouts"]
        await http.put(
            f"/gym/workouts/{workout['id']}",
            json={
                "date": workout["date"],
                "sets": [
                    {
                        "category": "BENCH_PRESS",
                        "exercise": "BARBELL_BENCH_PRESS",
                        "reps": 5,
                        "weight_kg": 62.5,
                    }
                ],
            },
            headers=ME,
        )
        said = (await http.get("/about", headers=ME)).json()
        nothing = (await http.get("/about", headers=OTHER)).json()
    text = {s["title"]: "\n".join(s["lines"]) for s in said["sections"]}
    assert "Stamina: " in text["Strength and Stamina, each out of 100"]
    assert "Running 20 times, 100.0 km, 8h 20m" in text["Activities, all time"]
    assert "5:00 per km" in text["Activities, all time"]
    assert text["Activities, by month"].startswith(f"{TODAY:%Y-%m}: ") or TODAY.day < 2
    assert "62.5 kg × 5" in text["Gym: best set of each exercise"]
    assert str(TODAY - timedelta(days=3)) in text["Latest activities"]
    # Someone with nothing gets only the two scores, saying so.
    assert [s["title"] for s in nothing["sections"]] == ["Strength and Stamina, each out of 100"]
    assert all("not enough data" in line for line in nothing["sections"][0]["lines"])
