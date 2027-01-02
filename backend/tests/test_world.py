"""The figures behind the world rank."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_body_api import (  # noqa: F401  (client and user are fixtures)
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
from vitals.analytics import canonical as gold
from vitals.api.routers.world import active_minutes, best_lifts, best_others, most_pull_ups
from vitals.db.models import (
    AppUser,
    DerivedDaily,
    GymSet,
    GymWorkout,
    MetricDaily,
    PersonalRecord,
    UserGoal,
)
from vitals.normalize import canonical as silver
from vitals.normalize.resolver import Point
from vitals.stats.compute import Lift

NOW = date(2026, 12, 1)


def lift(name: str | None, reps: int, kg: float | None, ago: int = 1, of: str = "SQUAT") -> Lift:
    return Lift(NOW - timedelta(days=ago), of, name, reps, kg)


def point(ago: int, value: float) -> Point:
    return Point(NOW - timedelta(days=ago), value, "min", "garmin")


def test_the_lifts_competitions_hold() -> None:
    held = best_lifts(
        [
            lift("BARBELL_BACK_SQUAT", 5, 90),
            lift("BARBELL_BACK_SQUAT", 1, 100),
            lift("LEG_PRESS", 5, 250),
            lift("BARBELL_BACK_SQUAT", 1, 140, ago=200),
            # Too many repetitions to say what a single would be.
            lift("BARBELL_BACK_SQUAT", 20, 90),
            lift("TRAP_BAR_DEADLIFT", 1, 200, of="DEADLIFT"),
            lift(None, 1, 130, of="DEADLIFT"),
            lift("DUMBBELL_BENCH_PRESS", 5, 40, of="BENCH_PRESS"),
        ],
        80,
        NOW,
    )
    assert [(h.key, h.weight_kg, h.ratio) for h in held] == [
        ("squat", 105, 105 / 80),
        # Both dumbbells.
        ("bench", 80 * (1 + 5 / 30), 80 * (1 + 5 / 30) / 80),
        ("deadlift", 130, 130 / 80),
    ]


def test_a_bench_lighter_than_a_bar_is_a_dumbbell_in_each_hand() -> None:
    def bench(name: str | None, kg: float) -> float:
        return best_lifts([lift(name, 1, kg, of="BENCH_PRESS")], 80, NOW)[0].weight_kg

    assert [bench(None, 12), bench(None, 20)] == [24, 20]
    assert bench("BARBELL_BENCH_PRESS", 12) == 12


def test_presses_and_pulls_are_told_apart() -> None:
    held = best_others(
        [
            lift("LAT_PULLDOWN", 1, 50, of="PULL_UP"),
            lift("SEATED_CABLE_ROW", 1, 60, of="ROW"),
            lift("BARBELL_ROW", 1, 90, ago=200, of="ROW"),
            lift("DUMBBELL_SHOULDER_PRESS", 1, 18, of="SHOULDER_PRESS"),
            lift("DUMBBELL_LATERAL_RAISE", 1, 30, of="LATERAL_RAISE"),
        ],
        80,
        NOW,
    )
    assert [(h.key, h.label, h.weight_kg) for h in held] == [
        ("press", "Dumbbell shoulder press", 36),
        ("pull", "Seated cable row", 60),
    ]
    # A pull-up lifts the person.
    assert best_others([lift("PULL_UP", 1, None, of="PULL_UP")], 80, NOW)[0].ratio == 1


def test_pull_ups_are_the_most_in_one_set() -> None:
    done = [lift("PULL_UP", 8, None, of="PULL_UP"), lift("LAT_PULLDOWN", 12, 50, of="PULL_UP")]
    best = most_pull_ups(done, NOW)
    assert best and best.reps == 8
    assert most_pull_ups([], NOW) is None


def test_active_minutes_need_two_weeks_of_wear() -> None:
    walks, runs = [point(n, 20) for n in range(14)], [point(n, 10) for n in range(0, 14, 2)]
    assert active_minutes(walks, runs) == 175
    assert active_minutes(walks[:13], []) is None


async def test_what_the_world_is_told(
    client: ClientFactory,  # noqa: F811
    user: AppUser,  # noqa: F811
    pg_session: AsyncSession,
) -> None:
    async with client() as http:
        empty = (await http.get("/world", headers=ME)).json()
        assert empty == {
            "today": TODAY.isoformat(),
            "vo2max": None,
            "resting_hr": None,
            "active_minutes": None,
            "five_km": None,
            "longest_run_m": None,
            "lifts": [],
            "other_lifts": [],
            "needs_weight": False,
            "pull_ups": None,
            "lifts_as_of": None,
            "gym_days": None,
            "weekly_volume": None,
            "training_load": None,
        }

        pg_session.add_all(
            MetricDaily(
                user_id=USER_ID,
                source="garmin",
                metric=metric,
                calendar_date=TODAY - timedelta(days=n),
                value=value,
                unit=unit,
            )
            for n in range(20)
            for metric, value, unit in (
                (silver.RESTING_HR, 50 + n % 2, "bpm"),
                (silver.INTENSITY_MINUTES_MODERATE, 20, "min"),
                (silver.RACE_PREDICTION_5K, 1400 + n, "s"),
            )
        )
        workout = GymWorkout(id=uuid.uuid4(), user_id=USER_ID, performed_on=TODAY, name="Legs")
        pg_session.add(workout)
        await pg_session.flush()
        pg_session.add(
            GymSet(
                workout_id=workout.id,
                user_id=USER_ID,
                position=0,
                category="SQUAT",
                exercise="BARBELL_BACK_SQUAT",
                reps=1,
                weight_kg=100,
            )
        )
        await pg_session.commit()
        said = (await http.get("/world", headers=ME)).json()
        assert (said["resting_hr"], said["active_minutes"]) == (50.5, 140)
        # Nobody's five kilometres yet, so the watch's guess stands in.
        assert (said["five_km"]["seconds"], said["five_km"]["source"]) == (1400, "prediction")
        assert (said["lifts"], said["needs_weight"], said["gym_days"]) == ([], True, 0.25)

        pg_session.add(UserGoal(user_id=USER_ID, bodyweight_kg=80, bodyweight_on=TODAY))
        pg_session.add_all([_run("short", days_ago=2, km=3), _run("long", days_ago=3, km=10)])
        at = datetime.combine(TODAY - timedelta(days=9), time(12), UTC)
        for key, value, when in (("new", 1450, at), ("old", 1000, at - timedelta(days=500))):
            pg_session.add(
                PersonalRecord(
                    user_id=USER_ID,
                    source="garmin",
                    external_id=key,
                    type_id=3,
                    value=value,
                    achieved_at=when,
                )
            )
        await pg_session.commit()
        said = (await http.get("/world", headers=ME)).json()
        assert (said["five_km"]["seconds"], said["five_km"]["source"]) == (1450, "run")
        assert said["longest_run_m"] == 10_000
        assert [(x["key"], x["ratio"]) for x in said["lifts"]] == [("squat", 1.25)]

        # One set of 100 kg in four weeks, by someone of 80 kg.
        assert (said["weekly_volume"], said["training_load"]) == (0.3, None)

        # An earlier day knows nothing of what came after it, and the weeks end today.
        path = f"/world?date={TODAY - timedelta(days=5)}"
        before = (await http.get(path, headers=ME)).json()
        assert before["today"] == (TODAY - timedelta(days=5)).isoformat()
        assert (before["lifts"], before["gym_days"], before["longest_run_m"]) == ([], None, None)
        later = await http.get(f"/world?date={TODAY + timedelta(days=3)}", headers=ME)
        assert later.status_code == 422
        weeks = (await http.get("/world/weeks", headers=ME)).json()["weeks"]
        assert [w["today"] for w in weeks] == [
            (TODAY - timedelta(weeks=ago)).isoformat() for ago in range(11, -1, -1)
        ]
        assert weeks[-1] == said

        # Someone else's figures are their own.
        assert (await http.get("/world", headers=OTHER)).json() == empty
        assert (await http.get("/world")).status_code == 401


async def test_training_load_is_this_weeks(
    client: ClientFactory,  # noqa: F811
    user: AppUser,  # noqa: F811
    pg_session: AsyncSession,
) -> None:
    pg_session.add(
        DerivedDaily(
            user_id=USER_ID,
            metric=gold.CTL,
            calendar_date=TODAY - timedelta(days=5),
            value=41.26,
            unit="load",
            coverage=1,
            inputs=42,
        )
    )
    await pg_session.commit()
    async with client(VITALS_SERVICE_KEY=SERVICE_KEY) as http:
        assert (await http.get("/world", headers=ME)).json()["training_load"] == 41.3
        ahead = (await http.get(f"/world?date={TODAY - timedelta(days=6)}", headers=ME)).json()
        assert ahead["training_load"] is None
        # The nightly job asks for the same, with its own key and nobody signed in.
        path, key = f"/internal/users/{USER_ID}/world", {"X-Service-Key": SERVICE_KEY}
        assert (await http.get(path, headers=key)).json()["training_load"] == 41.3
        assert (await http.get(path, headers=ME)).status_code == 401


async def test_a_long_break_keeps_the_last_lifts(
    client: ClientFactory,  # noqa: F811
    user: AppUser,  # noqa: F811
    pg_session: AsyncSession,
) -> None:
    async def train(ago: int, category: str, exercise: str, kg: float, owner: uuid.UUID) -> None:
        workout = GymWorkout(
            id=uuid.uuid4(),
            user_id=owner,
            performed_on=TODAY - timedelta(days=ago),
            name="Gym",
        )
        pg_session.add(workout)
        await pg_session.flush()
        pg_session.add(
            GymSet(
                workout_id=workout.id,
                user_id=owner,
                position=0,
                category=category,
                exercise=exercise,
                reps=1,
                weight_kg=kg,
            )
        )

    pg_session.add(UserGoal(user_id=USER_ID, bodyweight_kg=80, bodyweight_on=TODAY))
    last = TODAY - timedelta(days=120)
    await train(120, "BENCH_PRESS", "BARBELL_BENCH_PRESS", 80, USER_ID)
    await train(125, "SQUAT", "BARBELL_BACK_SQUAT", 100, USER_ID)
    # Too long before the last one to have counted then.
    await train(300, "SQUAT", "BARBELL_BACK_SQUAT", 200, USER_ID)
    # Back in the gym, but with nothing that is compared.
    await train(2, "SQUAT", "LEG_PRESS", 150, USER_ID)
    await pg_session.commit()
    async with client() as http:
        said = (await http.get("/world", headers=ME)).json()
        assert said["lifts_as_of"] == last.isoformat()
        assert [(x["key"], x["ratio"]) for x in said["lifts"]] == [("squat", 1.25), ("bench", 1)]
        # As it was then, or the break itself would lower it.
        assert said["gym_days"] == 0.5
        assert (await http.get("/world", headers=OTHER)).json()["lifts_as_of"] is None

        # One lift brings it up to date.
        await train(0, "BENCH_PRESS", "BARBELL_BENCH_PRESS", 60, USER_ID)
        await pg_session.commit()
        said = (await http.get("/world", headers=ME)).json()
        assert said["lifts_as_of"] is None
        assert [(x["key"], x["ratio"]) for x in said["lifts"]] == [("bench", 0.75)]
