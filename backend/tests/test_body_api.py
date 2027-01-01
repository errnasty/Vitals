"""The gym log, the stats, and the wall between two people's bodies."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, time, timedelta
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support import EMAIL, SECRET, USER_ID, hs256
from tests.test_trace import details, splits
from vitals.analytics import canonical as gold
from vitals.db.models import (
    GARMIN_TOKENS,
    Activity,
    ActivityZone,
    AppUser,
    Credential,
    DerivedDaily,
    ExerciseSet,
    GymSet,
    GymWorkout,
    MetricDaily,
    PersonalRecord,
    RawPayload,
    SourceConnection,
    UserGoal,
    VitalsScore,
)
from vitals.db.session import get_session
from vitals.gym.log import import_garmin
from vitals.normalize import canonical as silver
from vitals.sources.base import FAILED, SUCCESS, SyncOutcome

ClientFactory = Callable[..., httpx.AsyncClient]
OTHER_ID = uuid.UUID("99999999-2222-4333-8444-555555555555")
OTHER_EMAIL = "other@example.com"
SERVICE_KEY = "a-service-key-of-at-least-32-characters"
TODAY = datetime.now(UTC).date()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, pg_session: AsyncSession) -> ClientFactory:
    def factory(**env: str) -> httpx.AsyncClient:
        monkeypatch.setenv("VITALS_AUTH_JWT_SECRET", SECRET)
        monkeypatch.setenv("VITALS_ALLOWED_EMAILS", f"{EMAIL},{OTHER_EMAIL}")
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        from vitals.api.deps import get_verifier
        from vitals.api.main import create_app
        from vitals.config import get_settings

        get_settings.cache_clear()
        get_verifier.cache_clear()

        async def _session() -> AsyncIterator[AsyncSession]:
            yield pg_session

        app = create_app()
        app.dependency_overrides[get_session] = _session
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    return factory


ME = {"Authorization": f"Bearer {hs256()}"}
OTHER = {"Authorization": f"Bearer {hs256(sub=str(OTHER_ID), email=OTHER_EMAIL)}"}


@pytest.fixture
async def user(pg_session: AsyncSession) -> AppUser:
    pg_session.add_all([AppUser(id=USER_ID, email=EMAIL), AppUser(id=OTHER_ID, email=OTHER_EMAIL)])
    await pg_session.commit()
    row = await pg_session.get(AppUser, USER_ID)
    assert row is not None
    return row


def _bench(weight: float = 60, reps: int = 5) -> dict[str, Any]:
    return {
        "category": "BENCH_PRESS",
        "exercise": "BARBELL_BENCH_PRESS",
        "reps": reps,
        "weight_kg": weight,
    }


async def _session_on_watch(
    session: AsyncSession,
    *,
    key: str = "900",
    at: datetime | None = None,
    weights: tuple[float, ...] = (50, 55),
    user_id: uuid.UUID = USER_ID,
) -> None:
    session.add(
        Activity(
            user_id=user_id,
            source="garmin",
            external_id=key,
            name="Strength",
            activity_type="strength_training",
            started_at=at or datetime.now(UTC) - timedelta(minutes=50),
            duration_s=2700,
            moving_duration_s=3,
        )
    )
    session.add_all(
        ExerciseSet(
            user_id=user_id,
            source="garmin",
            activity_external_id=key,
            position=i,
            category="BENCH_PRESS",
            exercise="BARBELL_BENCH_PRESS",
            reps=5,
            weight_kg=weight,
        )
        for i, weight in enumerate(weights)
    )
    await session.commit()


async def _log(http: httpx.AsyncClient, headers: dict[str, str] = ME) -> list[dict[str, Any]]:
    response = await http.get("/gym/workouts", headers=headers)
    assert response.status_code == 200
    rows: list[dict[str, Any]] = response.json()["workouts"]
    return rows


# ── the log ─────────────────────────────────────────────────────────────────────


async def test_a_workout_can_be_logged_corrected_and_deleted(
    client: ClientFactory, user: AppUser
) -> None:
    async with client() as http:
        made = await http.post(
            "/gym/workouts", headers=ME, json={"date": TODAY.isoformat(), "sets": [_bench()] * 2}
        )
        assert made.status_code == 201, made.text
        assert made.json()["volume_kg"] == 600
        path = f"/gym/workouts/{made.json()['id']}"
        saved = await http.put(
            path, headers=ME, json={"date": TODAY.isoformat(), "sets": [_bench(70)]}
        )
        assert [s["weight_kg"] for s in saved.json()["sets"]] == [70]
        assert (await http.delete(path, headers=ME)).status_code == 204
        assert await _log(http) == []


async def test_nonsense_is_refused(client: ClientFactory, user: AppUser) -> None:
    async with client() as http:
        for body in (
            {"date": TODAY.isoformat(), "sets": []},
            {"date": (TODAY + timedelta(days=2)).isoformat(), "sets": [_bench()]},
            {"date": TODAY.isoformat(), "sets": [_bench(weight=-5)]},
            {"date": TODAY.isoformat(), "sets": [{"exercise": "<script>"}]},
        ):
            assert (await http.post("/gym/workouts", headers=ME, json=body)).status_code == 422


async def test_the_next_session_follows_the_log(client: ClientFactory, user: AppUser) -> None:
    async with client() as http:
        assert (await http.get("/gym/next", headers=ME)).json() is None
        row = {"category": "ROW", "exercise": "BARBELL_ROW", "reps": 8, "weight_kg": 40}
        for ago in (6, 2):
            day = (TODAY - timedelta(days=ago)).isoformat()
            made = await http.post(
                "/gym/workouts", headers=ME, json={"date": day, "sets": [_bench()] * 2 + [row]}
            )
        body = (await http.get("/gym/next", headers=ME)).json()
        assert (body["like"], body["turns"]) == (made.json()["id"], False)
        bench, rows = body["exercises"]
        assert (bench["label"], len(bench["sets"])) == ("Bench press", 2)
        assert bench["sets"][0]["weight_kg"] == 62.5
        assert "2.5 kg more" in bench["why"]
        assert rows["label"] == "Barbell row"
        # Someone else's log says nothing about it.
        assert (await http.get("/gym/next", headers=OTHER)).json() is None


async def test_sets_are_counted_by_the_part_they_train(
    client: ClientFactory, user: AppUser
) -> None:
    async def log(http: httpx.AsyncClient, ago: int, *sets: dict[str, object]) -> str:
        day = (TODAY - timedelta(days=ago)).isoformat()
        made = await http.post("/gym/workouts", headers=ME, json={"date": day, "sets": [*sets]})
        return str(made.json()["id"])

    extension = {"category": "CRUNCH", "exercise": "LEG_EXTENSIONS", "reps": 12, "weight_kg": 40}
    unnamed = {"category": "UNKNOWN", "exercise": None, "reps": 10}
    async with client() as http:
        assert (await http.get("/gym/trained", headers=ME)).json() is None
        await log(http, 14, _bench())
        body = (await http.get("/gym/trained", headers=ME)).json()
        # Two weeks ago to the day is just out, but it's still someone who trains.
        assert body["days"] == 14
        assert set(body["parts"].values()) == {0}

        await log(http, 13, _bench(), _bench(), extension, unnamed)
        gone = await log(http, 1, _bench())
        await http.delete(f"/gym/workouts/{gone}", headers=ME)
        body = (await http.get("/gym/trained", headers=ME)).json()
        assert body["parts"] == {
            "chest": 2, "shoulders": 0, "arms": 0, "core": 0, "back": 0, "legs": 1,
        }  # fmt: skip
        assert body["unknown"] == 1
        assert (await _log(http))[0]["sets"][0]["part"] == "chest"
        # Someone else's log says nothing about it.
        assert (await http.get("/gym/trained", headers=OTHER)).json() is None


async def test_a_session_deleted_from_the_watch_is_not_counted(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _session_on_watch(pg_session)
    await import_garmin(pg_session, user_id=USER_ID)
    async with client() as http:
        (draft,) = await _log(http)
        assert (await http.get("/gym/trained", headers=ME)).json()["parts"]["chest"] == 2
        await http.delete(f"/gym/workouts/{draft['id']}", headers=ME)
        assert (await http.get("/gym/trained", headers=ME)).json() is None
        # The recording is still there, and says where its entry went.
        (seen,) = (await http.get("/activities/log", headers=ME)).json()["activities"]
        recording = (await http.get(f"/activities/{seen['id']}", headers=ME)).json()
        assert (recording["workout_id"], recording["removed_workout_id"]) == (None, draft["id"])
        # Only its owner can put it back.
        path = f"/gym/workouts/{draft['id']}/restore"
        assert (await http.post(path, headers=OTHER)).status_code == 404
        assert await _log(http) == []
        assert (await http.post(path, headers=ME)).status_code == 204
        assert (await _log(http))[0] == draft
        recording = (await http.get(f"/activities/{seen['id']}", headers=ME)).json()
        assert (recording["workout_id"], recording["removed_workout_id"]) == (draft["id"], None)


async def test_the_watch_makes_a_draft_and_keeps_it_current(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _session_on_watch(pg_session)
    assert (await import_garmin(pg_session, user_id=USER_ID)).created == 1
    assert (await import_garmin(pg_session, user_id=USER_ID)).updated == 0

    row = await pg_session.scalar(select(ExerciseSet).where(ExerciseSet.position == 0))
    assert row is not None
    row.weight_kg = 52.5
    await pg_session.commit()
    assert (await import_garmin(pg_session, user_id=USER_ID)).updated == 1

    async with client() as http:
        (workout,) = await _log(http)
    assert (workout["reviewed"], workout["from_garmin"]) == (False, True)
    assert [s["weight_kg"] for s in workout["sets"]] == [52.5, 55]


async def test_corrections_survive_the_next_sync(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _session_on_watch(pg_session)
    await import_garmin(pg_session, user_id=USER_ID)
    async with client() as http:
        (draft,) = await _log(http)
        await http.put(
            f"/gym/workouts/{draft['id']}",
            headers=ME,
            json={"date": draft["date"], "sets": [_bench(62.5), _bench(55)]},
        )
        await import_garmin(pg_session, user_id=USER_ID)
        (after,) = await _log(http)
    assert [s["weight_kg"] for s in after["sets"]] == [62.5, 55]
    # The untouched set is still the watch's; the changed one is the person's.
    assert [s["source"] for s in after["sets"]] == ["manual", "garmin"]


async def test_a_late_recording_joins_the_workout_already_logged(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        await http.post(
            "/gym/workouts", headers=ME, json={"date": TODAY.isoformat(), "sets": [_bench(65)]}
        )
        workout = await pg_session.scalar(select(GymWorkout))
        assert workout is not None
        # Pinned to midday so the test does not depend on when it runs.
        workout.created_at = datetime.combine(TODAY, time(12), UTC)
        await pg_session.commit()
        await _session_on_watch(pg_session, at=datetime.combine(TODAY, time(11), UTC))
        result = await import_garmin(pg_session, user_id=USER_ID)
        assert (result.created, result.attached) == (0, 1)
        (merged,) = await _log(http)
    assert merged["from_garmin"] and merged["minutes"] == 45
    assert [s["weight_kg"] for s in merged["sets"]] == [65]


async def test_a_second_session_that_day_stays_separate(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        await http.post(
            "/gym/workouts", headers=ME, json={"date": TODAY.isoformat(), "sets": [_bench()]}
        )
        workout = await pg_session.scalar(select(GymWorkout))
        assert workout is not None
        workout.created_at = datetime.combine(TODAY, time(20), UTC)
        await pg_session.commit()
        await _session_on_watch(pg_session, at=datetime.combine(TODAY, time(7), UTC))
        assert (await import_garmin(pg_session, user_id=USER_ID)).created == 1
        assert len(await _log(http)) == 2


async def test_a_deleted_recording_does_not_come_back(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _session_on_watch(pg_session)
    await import_garmin(pg_session, user_id=USER_ID)
    async with client() as http:
        (draft,) = await _log(http)
        await http.delete(f"/gym/workouts/{draft['id']}", headers=ME)
        await import_garmin(pg_session, user_id=USER_ID)
        assert await _log(http) == []


async def test_the_picker_remembers_what_you_last_lifted(
    client: ClientFactory, user: AppUser
) -> None:
    async with client() as http:
        for ago, weight in ((7, 60), (0, 62.5)):
            day = (TODAY - timedelta(days=ago)).isoformat()
            await http.post(
                "/gym/workouts", headers=ME, json={"date": day, "sets": [_bench(weight)]}
            )
        rows = (await http.get("/gym/exercises", headers=ME)).json()
    assert (rows[0]["exercise"], rows[0]["last_weight_kg"]) == ("BARBELL_BENCH_PRESS", 62.5)
    assert len({r["exercise"] for r in rows}) == len(rows) > 40


# ── the stats ───────────────────────────────────────────────────────────────────


async def _train_six_weeks(session: AsyncSession, user_id: uuid.UUID = USER_ID) -> None:
    from vitals.db.models import GymSet

    for week in range(6):
        day = TODAY - timedelta(weeks=week)
        lifts = (("SQUAT", "BARBELL_BACK_SQUAT", 100), ("DEADLIFT", "BARBELL_DEADLIFT", 130))
        lifts += (("BENCH_PRESS", "BARBELL_BENCH_PRESS", 80),)
        session.add(
            GymWorkout(
                user_id=user_id,
                performed_on=day,
                reviewed=True,
                sets=[
                    GymSet(user_id=user_id, position=i, category=c, exercise=e, reps=5, weight_kg=w)
                    for i, (c, e, w) in enumerate(lifts)
                ],
            )
        )
        session.add(
            MetricDaily(
                user_id=user_id,
                source="garmin",
                metric=silver.VO2MAX_RUNNING,
                calendar_date=day,
                value=50,
                unit="ml/kg/min",
            )
        )
    for metric, value in ((gold.VO2MAX_TREND, 50), (gold.CTL, 60)):
        session.add(
            DerivedDaily(
                user_id=user_id,
                metric=metric,
                calendar_date=TODAY,
                value=value,
                unit="x",
                coverage=1,
                inputs=42,
            )
        )
    await session.commit()


async def test_stats_need_bodyweight_then_have_a_value(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _train_six_weeks(pg_session)
    async with client() as http:
        before = (await http.get("/stats", headers=ME)).json()
        assert before["strength"]["value"] is None
        assert before["strength"]["progress"] == "bodyweight"
        assert before["stamina"]["trusted"] and before["stamina"]["progress"] is None

        settings = await http.put("/body/settings", headers=ME, json={"bodyweight_kg": 75})
        assert settings.json()["bodyweight_source"] == "manual"
        after = (await http.get("/stats", headers=ME)).json()
        detail = (await http.get("/stats/strength", headers=ME)).json()
    assert after["strength"]["trusted"] and 40 < after["strength"]["value"] < 90
    assert detail["stat"] == after["strength"]
    assert "Weekly volume" in {p["label"] for p in detail["parts"]}
    assert detail["history"][-1]["value"] == after["strength"]["value"]


async def test_the_stats_can_be_read_as_they_stood_on_an_earlier_day(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _train_six_weeks(pg_session)
    async with client() as http:
        await http.put("/body/settings", headers=ME, json={"bodyweight_kg": 75})
        now = (await http.get("/stats", headers=ME)).json()
        same = (await http.get(f"/stats?date={TODAY}", headers=ME)).json()
        # Before any training there was nothing to go on.
        then = (await http.get(f"/stats?date={TODAY - timedelta(days=90)}", headers=ME)).json()
        ahead = await http.get(f"/stats?date={TODAY + timedelta(days=3)}", headers=ME)
    assert same == now
    assert then["as_of"] == str(TODAY - timedelta(days=90))
    assert then["strength"]["value"] is None and not then["stamina"]["trusted"]
    assert ahead.status_code == 422


async def test_a_race_goal_is_scored_against_the_prediction(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _train_six_weeks(pg_session)
    pg_session.add(
        MetricDaily(
            user_id=USER_ID,
            source="garmin",
            metric=silver.RACE_PREDICTION_10K,
            calendar_date=TODAY,
            value=3000,
            unit="s",
        )
    )
    await pg_session.commit()
    async with client() as http:
        half = await http.put("/body/settings", headers=ME, json={"race_distance": "10k"})
        assert half.status_code == 422
        await http.put(
            "/body/settings", headers=ME, json={"race_distance": "10k", "race_target_s": 2700}
        )
        detail = (await http.get("/stats/stamina", headers=ME)).json()
    race = next(p for p in detail["parts"] if p["label"] == "10 km")
    assert (race["display"], race["detail"]) == ("50:00", "predicted today · goal 45:00")


async def test_an_empty_account_has_no_stats_rather_than_zeros(
    client: ClientFactory, user: AppUser
) -> None:
    async with client() as http:
        body = (await http.get("/stats", headers=ME)).json()
        assert (await http.get("/stats/luck", headers=ME)).status_code == 422
    assert body["strength"]["value"] is None and body["stamina"]["value"] is None


# ── activities ──────────────────────────────────────────────────────────────────


async def test_activities_fall_on_the_day_where_you_are(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    """23:30 UTC is already tomorrow morning in Singapore."""
    day = TODAY - timedelta(days=3)
    pg_session.add(
        Activity(
            user_id=USER_ID,
            source="garmin",
            external_id="1",
            activity_type="running",
            started_at=datetime.combine(day, time(23, 30), UTC),
            duration_s=3000,
            moving_duration_s=2700,
            distance_m=8000,
        )
    )
    await pg_session.commit()
    async with client() as http:
        await http.put("/body/settings", headers=ME, json={"timezone": "Asia/Singapore"})
        there = (day + timedelta(days=1)).isoformat()
        (run,) = (await http.get(f"/activities?date={there}", headers=ME)).json()["activities"]
        empty = (await http.get(f"/activities?date={day}", headers=ME)).json()["activities"]
        long = await http.get("/activities?date=2020-01-01&until=2026-01-01", headers=ME)
        bad = await http.put("/body/settings", headers=ME, json={"timezone": "Mars/Base"})
    assert (run["seconds"], run["type"], run["distance"]) == (2700, "running", "8.0 km")
    assert empty == [] and long.status_code == 422 and bad.status_code == 422


async def test_the_activity_log_pages_through_every_type(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    kinds = ["running", "strength_training", "running", None, "running"]
    pg_session.add_all(
        Activity(
            user_id=USER_ID,
            source="garmin",
            external_id=str(i),
            activity_type=kind,
            started_at=now - timedelta(days=200 * i),
            duration_s=1800,
        )
        for i, kind in enumerate(kinds)
    )
    pg_session.add(
        Activity(user_id=OTHER_ID, source="garmin", external_id="x", activity_type="yoga")
    )
    await pg_session.commit()
    async with client() as http:
        first = (await http.get("/activities/log?limit=3", headers=ME)).json()
        at = first["activities"][-1]["started_at"]
        rest = (
            await http.get("/activities/log", params={"limit": 3, "before": at}, headers=ME)
        ).json()
        runs = (await http.get("/activities/log?type=running", headers=ME)).json()
        none = (await http.get("/activities/log", headers=OTHER)).json()
    assert [a["id"] for a in first["activities"]] == ["0", "1", "2"] and first["more"]
    assert [a["id"] for a in rest["activities"]] == ["3", "4"] and not rest["more"]
    assert [a["id"] for a in runs["activities"]] == ["0", "2", "4"]
    assert [(t["label"], t["count"]) for t in runs["types"]] == [
        ("Running", 3),
        ("Other", 1),
        ("Strength training", 1),
    ]
    assert none["activities"] == [] and none["types"] == []


async def test_the_log_says_how_much_a_gym_session_lifted(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _session_on_watch(pg_session)
    async with client() as http:
        await import_garmin(pg_session, user_id=USER_ID)
        rows = (await http.get("/activities/log", headers=ME)).json()["activities"]
        (gym,) = await _log(http)
        known = (await http.get("/gym/exercises", headers=ME)).json()
    # 50 and 55 kg, five times each.
    assert [a["volume_kg"] for a in rows] == [525] == [gym["volume_kg"]]
    pairs = {e["exercise"] for e in known if e["pair"]}
    assert "DUMBBELL_BENCH_PRESS" in pairs and "BARBELL_BENCH_PRESS" not in pairs


async def test_strength_time_is_the_session_not_the_gps(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _session_on_watch(pg_session, at=datetime.combine(TODAY, time(0, 5), UTC))
    async with client() as http:
        (lift,) = (await http.get(f"/activities?date={TODAY}", headers=ME)).json()["activities"]
    assert lift["seconds"] == 2700


# ── one activity in full ────────────────────────────────────────────────────────


def _run(key: str, *, days_ago: int, pace_s: float = 300, km: float = 8, hr: int = 148) -> Activity:
    return Activity(
        user_id=USER_ID,
        source="garmin",
        external_id=key,
        name="Morning run",
        activity_type="running",
        started_at=datetime.combine(TODAY - timedelta(days=days_ago), time(0, 5), UTC),
        duration_s=pace_s * km + 120,
        moving_duration_s=pace_s * km,
        distance_m=km * 1000,
        elevation_gain_m=42,
        avg_hr=hr,
        max_hr=171,
        calories=612,
        aerobic_training_effect=3.4,
    )


def _page(endpoint: str, payload: Any, key: str) -> RawPayload:
    return RawPayload(
        user_id=USER_ID,
        source="garmin",
        endpoint=endpoint,
        entity_key=key,
        payload=payload,
        payload_hash=endpoint,
    )


async def test_days_say_what_was_slept_and_trained(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    noon = datetime.combine(TODAY, time(12), UTC)
    pg_session.add_all(
        MetricDaily(
            user_id=USER_ID,
            source="garmin",
            metric="sleep_duration",
            calendar_date=TODAY - timedelta(days=ago),
            value=value,
            unit="s",
        )
        for ago, value in ((4, 25000), (2, 27000), (0, 28000))
    )
    for key, ago in (("1", 3), ("2", 3), ("3", 2)):
        await _session_on_watch(pg_session, key=key, at=noon - timedelta(days=ago))
    walk = await pg_session.scalar(select(Activity).where(Activity.external_id == "3"))
    assert walk is not None
    walk.activity_type = "walking"
    await pg_session.commit()
    async with client() as http:
        body = (await http.get("/days?days=30", headers=ME)).json()
        assert [(d["asleep_s"], d["trained_s"]) for d in body["days"]] == [
            (25000, 0),
            # The watch was off that night, and worn for two sessions.
            (None, 5400),
            # A walk isn't training.
            (27000, 0),
            # Nothing at all is known here. Today isn't over, so it isn't listed.
            (None, None),
        ]
        assert body["days"][0]["date"] == (TODAY - timedelta(days=4)).isoformat()
        assert (await http.get("/days", headers=OTHER)).json()["days"] == []


async def test_the_training_plan_covers_the_week_ahead(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    async with client() as http:
        empty = (await http.get("/training-plan", headers=ME)).json()
        assert (empty["name"], empty["workouts"]) == (None, [])

        def planned(ago: int, name: str, kind: str) -> dict[str, Any]:
            day = (TODAY - timedelta(days=ago)).isoformat()
            return {
                "scheduleDate": day,
                "workoutName": name,
                "workoutType": kind,
                "tpPlanName": "10K plan",
                "estimatedDurationInSecs": 2700,
            }

        week = [
            planned(1, "Yesterday", "running"),
            planned(0, "Lifting", "strength_training"),
            planned(0, "Base", "running"),
            planned(-2, "Tempo", "running"),
            planned(-9, "Far off", "running"),
        ]
        pg_session.add_all(
            [
                _page("planned_workouts", {"data": {"workoutScheduleSummariesScalar": week}}, "a"),
                # A later answer that was no answer changes nothing.
                RawPayload(
                    user_id=USER_ID,
                    source="garmin",
                    endpoint="planned_workouts",
                    payload={"data": None},
                    payload_hash="error",
                    last_seen_at=datetime.now(UTC) + timedelta(hours=1),
                ),
            ]
        )
        await _session_on_watch(pg_session, at=datetime.now(UTC))
        await pg_session.commit()

        body = (await http.get("/training-plan", headers=ME)).json()
        assert body["name"] == "10K plan"
        assert [(w["name"], w["duration"], w["activity_id"]) for w in body["workouts"]] == [
            # Recorded, though the plan hasn't heard yet.
            ("Lifting", "45m", "900"),
            ("Base", "45m", None),
            ("Tempo", "45m", None),
        ]
        assert (await http.get("/training-plan", headers=OTHER)).json()["workouts"] == []


async def test_one_run_opens_with_laps_traces_zones_and_what_is_usual(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    pg_session.add(_run("r", days_ago=0))
    pg_session.add_all(
        _run(f"p{n}", days_ago=n * 2, pace_s=pace) for n, pace in ((1, 320), (2, 310), (3, 330))
    )
    pg_session.add_all(
        ActivityZone(
            user_id=USER_ID,
            source="garmin",
            activity_external_id="r",
            zone=zone,
            seconds=seconds,
            low_bpm=low,
        )
        for zone, seconds, low in ((3, 1800, 142), (4, 600, 160))
    )
    pg_session.add(
        PersonalRecord(
            user_id=USER_ID,
            source="garmin",
            external_id="pr",
            type_id=3,
            label="Fastest 5 km",
            value=1471,
            unit="s",
            activity_external_id="r",
        )
    )
    pg_session.add_all(
        [
            _page("activity", {"summaryDTO": {"averageRunCadence": 171.6}}, "r"),
            _page("activity_splits", splits((1000, 310), (1000, 290), (400, 100)), "r"),
            _page("activity_details", details(minutes=40), "r"),
        ]
    )
    await pg_session.commit()

    async with client() as http:
        await http.put("/body/settings", headers=ME, json={"timezone": "Asia/Singapore"})
        run = (await http.get("/activities/r", headers=ME)).json()
        assert (await http.get("/activities/r", headers=OTHER)).status_code == 404
        assert (await http.get("/activities/nope", headers=ME)).status_code == 404

    # Five past midnight in UTC is five past eight in Singapore.
    assert (run["type_label"], run["time"]) == ("Running", "08:05")
    figures = {f["label"]: (f["value"], f["usual"]) for f in run["figures"]}
    assert figures["Distance"] == ("8.00 km", "8.00 km")
    assert figures["Pace"] == ("5:00 /km", "5:20 /km")
    assert figures["Cadence"] == ("172 steps/min", None)
    assert figures["Aerobic effect"] == ("3.4, improving", None)
    assert figures["Time with stops"] == ("42:00", None)
    assert run["usual_of"] == 3
    # The 400 m stub was run fastest, and is not anybody's best kilometre.
    assert [(lap["speed"], lap["fastest"]) for lap in run["laps"]] == [
        ("5:10 /km", False),
        ("4:50 /km", True),
        ("4:10 /km", False),
    ]
    assert [(z["name"], z["range"], z["percent"]) for z in run["zones"]] == [
        ("Aerobic", "142–159 bpm", 75),
        ("Threshold", "160 bpm and up", 25),
    ]
    assert run["records"] == [{"label": "Fastest 5 km", "value": "24:31", "usual": None}]
    assert [t["metric"] for t in run["traces"]] == ["heart_rate", "pace", "elevation"]
    assert run["traces"][0]["points"][-1]["where"].endswith(" km")
    assert run["route"].startswith("M")
    # Garmin was never connected here, so there is nobody to ask for the rest.
    assert run["pending"] is False


async def test_a_bare_summary_still_opens_and_says_more_is_coming(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    pg_session.add(_run("old", days_ago=900))
    await _connect(pg_session)
    async with client() as http:
        run = (await http.get("/activities/old", headers=ME)).json()
    assert run["pending"] is True and run["usual_of"] == 0
    assert run["laps"] == run["zones"] == run["traces"] == run["records"] == []
    assert run["route"] is None and run["workout_id"] is None


async def test_opening_an_old_activity_asks_garmin_once(
    client: ClientFactory,
    user: AppUser,
    pg_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []

    class Fake:
        async def activity(self, activity_id: str, day: Any, kind: str | None) -> SyncOutcome:
            asked.append(activity_id)
            pages = {
                "activity": {"activityId": 5},
                "activity_details": details(minutes=5),
                "activity_splits": splits((1000, 300), (1000, 300)),
                "activity_hr_zones": [{"zoneNumber": 2, "secsInZone": 60, "zoneLowBoundary": 120}],
            }
            for name, payload in pages.items():
                page = _page(name, payload, activity_id)
                page.calendar_date = day
                pg_session.add(page)
            await pg_session.commit()
            return SyncOutcome(status=SUCCESS, stored=4)

    monkeypatch.setattr("vitals.ingest.pipeline.build_garmin_source", lambda *a, **k: Fake())
    pg_session.add(_run("5", days_ago=400))
    await pg_session.commit()
    async with client() as http:
        path = "/activities/5/fetch"
        assert (await http.post(path, headers=ME)).json()["state"] == "not_connected"
        await _connect(pg_session)
        assert (await http.post(path, headers=OTHER)).status_code == 404
        assert (await http.post(path, headers=ME)).json()["state"] == "fetched"
        assert (await http.post(path, headers=ME)).json()["state"] == "nothing"
        run = (await http.get("/activities/5", headers=ME)).json()
    assert asked == ["5"]
    assert run["pending"] is False and len(run["laps"]) == 2 and run["zones"][0]["name"] == "Easy"
    assert run["name"] == "Morning run"


async def test_a_gym_session_is_measured_against_the_last_one(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    def sets(*pairs: tuple[float | None, int]) -> list[dict[str, Any]]:
        return [{**_bench(reps=reps), "weight_kg": weight} for weight, reps in pairs]

    plank = {"category": "PLANK", "exercise": "PLANK", "duration_s": 60}
    async with client() as http:

        async def log(ago: int, rows: list[dict[str, Any]]) -> str:
            day = (TODAY - timedelta(days=ago)).isoformat()
            made = await http.post("/gym/workouts", headers=ME, json={"date": day, "sets": rows})
            return str(made.json()["id"])

        await log(9, sets((70, 5)))
        before = await log(5, [*sets((60, 5), (60, 5)), plank])
        now = await log(1, [*sets((62.5, 5), (62.5, 4)), {**plank, "duration_s": 75}])
        first = (await http.get(f"/gym/workouts/{before}", headers=ME)).json()["exercises"]
        latest = (await http.get(f"/gym/workouts/{now}", headers=ME)).json()
        bench, hold = latest["exercises"]
        odd = await log(3, [{"category": "UNKNOWN", "exercise": None, "reps": 9}])
        unnamed = (await http.get(f"/gym/workouts/{odd}", headers=ME)).json()["muscles"]

    assert (bench["best"], bench["one_rep_max_kg"], bench["volume_kg"]) == (
        "62.5 kg × 5",
        72.9,
        562,
    )
    assert bench["last"]["workout_id"] == before and bench["last"]["best"] == "60 kg × 5"
    assert (bench["change"], bench["improved"], bench["record"]) == ("+2.5 kg", True, False)
    assert (hold["best"], hold["change"], hold["record"]) == ("75 sec", "+15 sec", True)
    # Each exercise's muscles, and the session's: one that is mainly worked isn't also helping.
    assert (bench["main"], hold["also"]) == (["chest"], ["obliques", "shoulders"])
    assert latest["muscles"] == {
        "main": ["chest", "abs"],
        "also": ["shoulders", "triceps", "obliques"],
        "unknown": 0,
    }
    assert unnamed == {"main": [], "also": [], "unknown": 1}
    # A first plank beats nothing, and lifting less than before is not an improvement.
    assert first[1]["last"] is None and not first[1]["record"]
    assert (first[0]["change"], first[0]["improved"]) == ("−10 kg", False)


async def test_a_recorded_session_says_how_long_the_rests_were(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    begun = datetime.combine(TODAY, time(0, 5), UTC)
    await _session_on_watch(pg_session, at=begun, weights=(50, 55, 55, 55))
    recorded = await pg_session.scalars(select(ExerciseSet).order_by(ExerciseSet.position))
    # Rests of 2 minutes and of half an hour, and a last set of something else.
    for row, minute in zip(recorded, (0, 2.5, 33, 35), strict=True):
        row.started_at = begun + timedelta(minutes=minute)
        row.duration_s = 30
        if row.position == 3:
            row.category = row.exercise = "PLANK"
    await pg_session.commit()
    await import_garmin(pg_session, user_id=USER_ID)

    async with client() as http:
        path = f"/gym/workouts/{(await _log(http))[0]['id']}"

        async def rests() -> list[int | None]:
            shown = (await http.get(path, headers=ME)).json()["exercises"]
            return [s["rest_s"] for e in shown for s in e["sets"]]

        assert await rests() == [120, None, None, None]
        # Corrected weights keep the times. With a set taken out, nobody knows whose they are.
        mine = {"date": TODAY.isoformat(), "sets": [*[_bench(reps=6)] * 3, _bench(reps=9)]}
        mine["sets"][3] = {"category": "PLANK", "exercise": "PLANK", "duration_s": 30}
        await http.put(path, headers=ME, json=mine)
        assert await rests() == [120, None, None, None]
        await http.put(path, headers=ME, json={**mine, "sets": mine["sets"][:3]})
        assert await rests() == [None, None, None]


async def test_a_recorded_session_and_its_activity_point_at_each_other(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _session_on_watch(pg_session, at=datetime.combine(TODAY, time(0, 5), UTC))
    await import_garmin(pg_session, user_id=USER_ID)
    async with client() as http:
        lift = (await http.get("/activities/900", headers=ME)).json()
        workout = (await http.get(f"/gym/workouts/{lift['workout_id']}", headers=ME)).json()
    assert workout["activity_id"] == "900"
    # A gym session covers no ground worth reporting.
    assert [f["label"] for f in lift["figures"]] == ["Time"] and lift["laps"] == []


# ── on demand ───────────────────────────────────────────────────────────────────


async def _connect(session: AsyncSession) -> None:
    session.add(SourceConnection(user_id=USER_ID, source="garmin", status="active"))
    session.add(Credential(user_id=USER_ID, name=GARMIN_TOKENS, ciphertext="x", fingerprint="x"))
    await session.commit()


async def test_on_demand_pull_runs_once_per_ten_minutes(
    client: ClientFactory,
    user: AppUser,
    pg_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    class Fake:
        async def today(self) -> SyncOutcome:
            asked.append(1)
            return SyncOutcome(status=SUCCESS)

    monkeypatch.setattr("vitals.ingest.pipeline.build_garmin_source", lambda *a, **k: Fake())
    async with client() as http:
        assert (await http.post("/sync/today", headers=ME)).json()["state"] == "not_connected"
        await _connect(pg_session)
        first = (await http.post("/sync/today", headers=ME)).json()
        second = (await http.post("/sync/today", headers=ME)).json()
    assert (first["state"], second["state"], len(asked)) == ("fetched", "recent", 1)
    assert first["sessions"] == 0 and second["next_check_at"] is not None


async def test_an_unreachable_garmin_still_answers(
    client: ClientFactory,
    user: AppUser,
    pg_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Fake:
        async def today(self) -> SyncOutcome:
            return SyncOutcome(status=FAILED, detail="token abc123 rejected")

    monkeypatch.setattr("vitals.ingest.pipeline.build_garmin_source", lambda *a, **k: Fake())
    await _connect(pg_session)
    async with client() as http:
        body = (await http.post("/sync/today", headers=ME)).json()
    assert body["state"] == "failed" and "abc123" not in body["detail"]


# ── one person cannot reach another ─────────────────────────────────────────────


async def test_nobody_reads_or_changes_someone_elses_body(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _train_six_weeks(pg_session)
    await _session_on_watch(pg_session, at=datetime.combine(TODAY, time(0, 5), UTC))
    pg_session.add(UserGoal(user_id=USER_ID, bodyweight_kg=75, bodyweight_on=TODAY))
    await pg_session.commit()

    async with client() as http:
        mine = await _log(http)
        assert len(mine) == 6
        assert await _log(http, OTHER) == []
        path = f"/gym/workouts/{mine[0]['id']}"
        body = {"date": TODAY.isoformat(), "sets": [_bench(1)]}
        opened = (await http.get(path, headers=ME)).json()
        assert {key: opened[key] for key in mine[0]} == mine[0]
        assert (await http.get(path, headers=OTHER)).status_code == 404
        assert (await http.put(path, headers=OTHER, json=body)).status_code == 404
        assert (await http.delete(path, headers=OTHER)).status_code == 404
        assert await _log(http) == mine

        week = (await http.get("/activities", headers=OTHER)).json()
        assert week["activities"] == []
        stats = (await http.get("/stats", headers=OTHER)).json()
        assert stats["strength"]["value"] is None and stats["stamina"]["value"] is None
        assert (await http.get("/body/settings", headers=OTHER)).json()["bodyweight_kg"] is None
        picker = (await http.get("/gym/exercises", headers=OTHER)).json()
        assert all(row["last_weight_kg"] is None for row in picker)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/stats"),
        ("GET", "/stats/strength"),
        ("GET", "/activities"),
        ("GET", "/activities/1"),
        ("POST", "/activities/1/fetch"),
        ("GET", "/body/settings"),
        ("PUT", "/body/settings"),
        ("GET", "/gym/workouts"),
        ("POST", "/gym/workouts"),
        ("GET", "/gym/exercises"),
        ("POST", "/sync/today"),
    ],
)
async def test_every_route_needs_a_token(client: ClientFactory, method: str, path: str) -> None:
    async with client() as http:
        assert (await http.request(method, path)).status_code == 401


async def test_the_night_job_needs_its_key(client: ClientFactory, user: AppUser) -> None:
    path = f"/internal/users/{USER_ID}/stats"
    async with client() as http:
        # Unset, the route does not exist, and a signed-in user cannot use it either.
        assert (await http.get(path, headers=ME)).status_code == 404
    async with client(VITALS_SERVICE_KEY=SERVICE_KEY) as http:
        assert (await http.get(path, headers=ME)).status_code == 401
        assert (await http.get(path, headers={"X-Service-Key": "wrong"})).status_code == 401
        key = {"X-Service-Key": SERVICE_KEY}
        assert (await http.get(path, headers=key)).status_code == 200
        nobody = f"/internal/users/{uuid.uuid4()}/activities"
        assert (await http.get(nobody, headers=key)).status_code == 404


async def test_whether_a_watch_still_syncs_needs_the_service_key(
    client: ClientFactory, user: AppUser
) -> None:
    path = f"/internal/users/{USER_ID}/garmin/status"
    keys = {
        "VITALS_SERVICE_KEY": SERVICE_KEY,
        "VITALS_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }
    async with client(**keys) as http:
        assert (await http.get(path, headers=ME)).status_code == 401
        found = await http.get(path, headers={"X-Service-Key": SERVICE_KEY})
        assert (found.status_code, found.json()["state"]) == (200, "disconnected")


async def test_the_app_asks_for_the_morning_and_for_anything_new(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    base, key = f"/internal/users/{USER_ID}", {"X-Service-Key": SERVICE_KEY}

    def score(owner: uuid.UUID, ago: int, value: float) -> VitalsScore:
        return VitalsScore(
            user_id=owner,
            calendar_date=TODAY - timedelta(days=ago),
            score=value,
            coverage=1,
            trusted=True,
        )

    pg_session.add_all([score(USER_ID, 1, 40), score(OTHER_ID, 0, 99)])
    await pg_session.commit()
    async with client(VITALS_SERVICE_KEY=SERVICE_KEY) as http:
        assert (await http.get(f"{base}/morning", headers=ME)).status_code == 401
        assert (await http.post(f"{base}/sync/today", headers=ME)).status_code == 401
        before = (await http.get(f"{base}/morning", headers=key)).json()
        assert before == {
            "date": TODAY.isoformat(),
            "readiness": None,
            "readiness_coming": True,
            "workouts": [],
            "planned": None,
        }
        pg_session.add(score(USER_ID, 0, 81.6))
        await pg_session.commit()
        after = (await http.get(f"{base}/morning", headers=key)).json()
        assert (after["readiness"], after["readiness_coming"]) == (82, False)
        looked = (await http.post(f"{base}/sync/today", headers=key)).json()
        assert looked["state"] == "not_connected"


async def test_deleting_my_account_takes_everything_of_mine_only(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    pg_session.add_all(
        [
            Credential(user_id=owner, name=GARMIN_TOKENS, ciphertext="x", fingerprint="x")
            for owner in (USER_ID, OTHER_ID)
        ]
        + [UserGoal(user_id=owner, bodyweight_kg=70) for owner in (USER_ID, OTHER_ID)]
    )
    await pg_session.commit()
    async with client() as http:
        body = {"date": TODAY.isoformat(), "sets": [_bench()]}
        for who in (ME, OTHER):
            assert (await http.post("/gym/workouts", headers=who, json=body)).status_code == 201
        assert (await http.delete("/auth/me")).status_code == 401
        assert (await http.delete("/auth/me", headers=ME)).status_code == 204
    for model in (AppUser, Credential, UserGoal, GymWorkout, GymSet):
        column = model.id if model is AppUser else model.user_id
        owners = set(await pg_session.scalars(select(column)))
        assert owners == {OTHER_ID}, model.__name__
