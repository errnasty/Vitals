from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_body_api import (  # noqa: F401  (client and user are fixtures)
    ME,
    TODAY,
    USER_ID,
    ClientFactory,
    _run,
    client,
    user,
)
from vitals.api.routers.race import PredictionView, judge
from vitals.db.models import AppUser, GymSet, GymWorkout, MetricDaily
from vitals.normalize import canonical as silver

NOW = date(2026, 12, 1)


def at(seconds: int, days_ago: int) -> PredictionView:
    return PredictionView(seconds=seconds, date=NOW - timedelta(days=days_ago))


@pytest.mark.parametrize(
    ("now", "earlier", "days_left", "said"),
    [
        (at(2700, 0), None, None, "there"),
        # Two seconds a day faster: 60 seconds in 30 days, 40 in 20.
        (at(2760, 0), at(2820, 30), 30, "on_pace"),
        (at(2760, 0), at(2820, 30), 20, "behind"),
        # Slower than before doesn't count as progress.
        (at(2760, 0), at(2700, 30), 300, "behind"),
        (at(2760, 0), None, 30, None),
        (at(2760, 0), at(2820, 30), None, None),
        (at(2600, 0), None, -1, None),
        (None, None, 30, None),
    ],
)
def test_pace(
    now: PredictionView | None, earlier: PredictionView | None, days_left: int | None, said: str
) -> None:
    assert judge(2700, now, earlier, days_left) == said


async def test_the_race_ahead(
    client: ClientFactory,  # noqa: F811
    user: AppUser,  # noqa: F811
    pg_session: AsyncSession,
) -> None:
    async with client() as http:
        assert (await http.get("/race", headers=ME)).json() is None
        for days_ago, value in ((40, 2900), (0, 2800)):
            pg_session.add(
                MetricDaily(
                    user_id=USER_ID,
                    source="garmin",
                    metric=silver.RACE_PREDICTION_10K,
                    calendar_date=TODAY - timedelta(days=days_ago),
                    value=value,
                    unit="s",
                )
            )
        monday = TODAY.weekday()
        pg_session.add_all(_run(f"w{n}", days_ago=monday + 7 * n + 3, km=10) for n in range(4))
        pg_session.add(_run("now", days_ago=0, km=6))
        await pg_session.commit()
        race_day = (TODAY + timedelta(days=60)).isoformat()
        await http.put(
            "/body/settings",
            headers=ME,
            json={"race_distance": "10k", "race_target_s": 2700, "race_date": race_day},
        )
        body = (await http.get("/race", headers=ME)).json()
    assert (body["label"], body["days_left"], body["pace"]) == ("10 km", 60, "on_pace")
    assert (body["predicted"]["seconds"], body["earlier"]["seconds"]) == (2800, 2900)
    assert body["week"] == {
        "start": (TODAY - timedelta(days=monday)).isoformat(),
        "done_m": 6000,
        "target_m": 10000,
        "source": "usual",
    }


async def test_a_year_adds_up(
    client: ClientFactory,  # noqa: F811
    user: AppUser,  # noqa: F811
    pg_session: AsyncSession,
) -> None:
    year = TODAY.year - 1
    from_then = (TODAY - date(year, 6, 1)).days
    pg_session.add_all([_run("a", days_ago=from_then, km=8), _run("b", days_ago=from_then, km=21)])
    # The year after it isn't counted.
    pg_session.add(_run("c", days_ago=(TODAY - date(year + 1, 1, 2)).days, km=42))
    for day, weight in ((date(year, 1, 5), 60), (date(year, 11, 5), 72.5)):
        pg_session.add(
            GymWorkout(
                user_id=USER_ID,
                performed_on=day,
                reviewed=True,
                sets=[
                    GymSet(
                        user_id=USER_ID,
                        position=0,
                        category="BENCH_PRESS",
                        exercise="BARBELL_BENCH_PRESS",
                        reps=6,
                        weight_kg=weight,
                    ),
                    # One of a pair, so 200 kg between them.
                    GymSet(
                        user_id=USER_ID,
                        position=1,
                        category="SHOULDER_PRESS",
                        exercise="DUMBBELL_SHOULDER_PRESS",
                        reps=10,
                        weight_kg=10,
                    ),
                ],
            )
        )
    await pg_session.commit()
    async with client() as http:
        body = (await http.get(f"/year?year={year}", headers=ME)).json()
        empty = (await http.get("/year?year=2001", headers=ME)).json()
    assert (body["activities"], body["active_days"], body["gym_sessions"]) == (2, 1, 2)
    assert body["kinds"][0]["distance_m"] == 29000
    assert body["longest_run"]["distance"] == "21.0 km"
    assert body["lifted_kg"] == 795 + 400
    lift = body["lifts"][0]
    assert (lift["weight_kg"], lift["date"], lift["gained_kg"]) == (72.5, f"{year}-11-05", 12.5)
    assert (empty["activities"], empty["longest_run"], empty["lifts"]) == (0, None, [])
