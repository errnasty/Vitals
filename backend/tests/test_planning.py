"""What the training plan is made from, and sending one of its sessions to the watch."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_body_api import (  # noqa: F401 - fixtures
    ME,
    OTHER,
    SERVICE_KEY,
    TODAY,
    USER_ID,
    ClientFactory,
    _run,
    client,
    user,
)
from tests.test_garmin_source import FakeGarmin
from tests.test_garmin_source import _source as fake_source
from vitals.api.routers.watch import MARK, WatchExercise, WatchRequest, build
from vitals.db.models import AppUser, RawPayload
from vitals.gym.catalogue import CATALOGUE
from vitals.sources.garmin.client import GarminError

SQUAT = {"category": "SQUAT", "exercise": "BARBELL_BACK_SQUAT", "sets": 3, "rest_s": 120}
SESSION = {
    "date": TODAY.isoformat(),
    "name": "Legs",
    "minutes": 60,
    "exercises": [
        SQUAT | {"reps": 6, "weight_kg": 60},
        {"category": "SIT_UP", "exercise": "SIT_UP", "sets": 2, "seconds": 60, "rest_s": 45},
    ],
}


def test_every_exercise_offered_is_one_of_garmins() -> None:
    from garminconnect.exercises import EXERCISES

    theirs = {(e["category"], e["exercise"]) for e in EXERCISES}
    assert [e for e in CATALOGUE if (e.category, e.name) not in theirs] == []


def test_a_session_in_garmins_form() -> None:
    made = build(WatchRequest(**SESSION))
    assert (made["workoutName"], made["description"]) == ("Legs", MARK)
    assert made["sportType"]["sportTypeKey"] == "strength_training"
    squat, situp = made["workoutSegments"][0]["workoutSteps"]
    lift, rest = squat["workoutSteps"]
    assert (squat["numberOfIterations"], lift["exerciseName"]) == (3, "BARBELL_BACK_SQUAT")
    assert (lift["endCondition"]["conditionTypeKey"], lift["endConditionValue"]) == ("reps", 6)
    assert (lift["weightValue"], rest["endConditionValue"]) == (60, 120)
    held = situp["workoutSteps"][0]
    assert (held["endCondition"]["conditionTypeKey"], held["endConditionValue"]) == ("time", 60)
    orders = [squat["stepOrder"], lift["stepOrder"], rest["stepOrder"], situp["stepOrder"]]
    assert orders == [1, 2, 3, 4]


def test_a_run_is_one_step() -> None:
    made = build(WatchRequest(date=TODAY, name="Easy run", minutes=30, exercises=[]))
    assert made["sportType"]["sportTypeKey"] == "running"
    (step,) = made["workoutSegments"][0]["workoutSteps"]
    assert step["endConditionValue"] == 1800


@pytest.mark.parametrize("more", [{}, {"reps": 5, "seconds": 30}])
def test_an_exercise_is_counted_or_held(more: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        WatchExercise(**SQUAT, **more)


class Watch(FakeGarmin):
    """Garmin's workout library: some of it the app's, some of it not."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.held = {"1": "From my coach", "2": f"{MARK}"}

    async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((method, args))
        if method in self.errors:
            raise self.errors[method]
        if method == "upload_workout":
            self.held["3"] = args[0]["description"]
            return {"workoutId": 3}
        if method == "get_workout_by_id":
            return {"description": self.held[args[0]]} if args[0] in self.held else None
        if method == "delete_workout":
            del self.held[args[0]]
        return None


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch, pg_session: AsyncSession, user: AppUser):  # noqa: F811
    async def install(watch: Watch) -> Watch:
        source = await fake_source(pg_session, user, watch)
        monkeypatch.setattr("vitals.ingest.pipeline.build_garmin_source", lambda *a, **k: source)
        return watch

    return install


async def test_sending_replaces_only_what_the_app_made(
    client: ClientFactory,  # noqa: F811
    at: Any,
) -> None:
    async with client() as http:
        path = "/garmin/workouts"
        assert (await http.post(path, headers=ME, json=SESSION)).json() == {
            "state": "not_connected",
            "workout_id": None,
        }
        watch = await at(Watch())
        # Theirs is named as the one to replace, and still isn't touched.
        first = await http.post(path, headers=ME, json=SESSION | {"replaces": "1"})
        assert first.json() == {"state": "sent", "workout_id": "3"}
        assert ("schedule_workout", ("3", TODAY.isoformat())) in watch.calls
        assert set(watch.held) == {"1", "2", "3"}
        await http.post(path, headers=ME, json=SESSION | {"replaces": "2"})
        assert set(watch.held) == {"1", "3"}
        assert (await http.delete(f"{path}/1", headers=ME)).json()["state"] == "removed"
        assert set(watch.held) == {"1", "3"}
        await http.delete(f"{path}/3", headers=ME)
        assert set(watch.held) == {"1"}


async def test_one_that_cant_be_put_on_a_day_isnt_left_behind(
    client: ClientFactory,  # noqa: F811
    at: Any,
) -> None:
    watch = await at(Watch(errors={"schedule_workout": GarminError("teapot")}))
    async with client() as http:
        sent = await http.post("/garmin/workouts", headers=ME, json=SESSION | {"replaces": "2"})
    assert sent.json() == {"state": "failed", "workout_id": None}
    assert set(watch.held) == {"1", "2"}


async def test_a_day_that_cant_be_planned(client: ClientFactory, user: AppUser) -> None:  # noqa: F811
    async with client() as http:
        for days in (-1, 31):
            day = (TODAY + timedelta(days=days)).isoformat()
            answer = await http.post("/garmin/workouts", headers=ME, json=SESSION | {"date": day})
            assert answer.status_code == 422


async def test_everything_a_plan_is_made_from(
    client: ClientFactory,  # noqa: F811
    user: AppUser,  # noqa: F811
    pg_session: AsyncSession,
) -> None:
    monday = TODAY - timedelta(days=TODAY.weekday())

    def item(day: date, name: str, number: int) -> dict[str, Any]:
        return {
            "workoutId": number,
            "workoutName": name,
            "workoutType": "running",
            "scheduleDate": day.isoformat(),
            "estimatedDistanceInMeters": 8000,
        }

    pg_session.add(
        RawPayload(
            user_id=USER_ID,
            source="garmin",
            endpoint="planned_workouts",
            calendar_date=TODAY,
            payload_hash="x" * 64,
            payload={
                "data": {
                    "workoutScheduleSummariesScalar": [
                        item(TODAY, "Tempo", 7),
                        item(monday + timedelta(days=13), "Long run", 8),
                        item(monday + timedelta(days=14), "Too far off", 9),
                    ]
                }
            },
        )
    )
    pg_session.add(_run("r1", days_ago=0, km=8))
    await pg_session.commit()
    async with client(VITALS_SERVICE_KEY=SERVICE_KEY) as http:
        await http.post(
            "/gym/workouts",
            headers=ME,
            json={
                "date": TODAY.isoformat(),
                "name": "Legs",
                "minutes": 50,
                "sets": [
                    {
                        "category": "SQUAT",
                        "exercise": "BARBELL_BACK_SQUAT",
                        "reps": 6,
                        "weight_kg": 60,
                    }
                ]
                * 3
                + [{"category": "SIT_UP", "exercise": "SIT_UP", "reps": 20}],
            },
        )
        body = (await http.get("/planning", headers=ME)).json()
        theirs = (await http.get("/planning", headers=OTHER)).json()
        path = f"/internal/users/{USER_ID}/planning"
        assert (await http.get(path)).status_code == 401
        served = (await http.get(path, headers={"X-Service-Key": SERVICE_KEY})).json()
    assert served == body
    assert [(w["name"], w["workout_id"], w["distance"]) for w in body["garmin"]] == [
        ("Tempo", "7", "8.0 km"),
        ("Long run", "8", "8.0 km"),
    ]
    assert body["garmin"][0]["activity_id"] == "r1"
    assert sorted((d["kind"], d["parts"]) for d in body["done"]) == [("gym", ["legs"]), ("run", [])]
    squat = next(e for e in body["exercises"] if e["exercise"] == "BARBELL_BACK_SQUAT")
    assert (squat["last_reps"], squat["last_weight_kg"]) == (6, 60)
    assert "Gym: latest sessions" in [s["title"] for s in body["about"]]
    assert theirs["garmin"] == theirs["done"] == []
    known = body["load"]
    assert (known["longest_run_km"], known["run_km"]) == (8, [0, 0, 0, 0])
    assert (known["sets"]["legs"], known["sets"]["core"], known["usual_sets"]["legs"]) == (3, 1, 0)
    assert known["one_rep_max"] == {"BARBELL_BACK_SQUAT": 72}
    assert known["hrv"] is known["easy_share"] is None
    assert theirs["load"]["longest_run_km"] is None
