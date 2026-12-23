"""What the Trends screen says about someone's months, and who it says it to."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support import USER_ID
from tests.test_body_api import ME, OTHER, TODAY, ClientFactory, client, user
from vitals.api import trends as t
from vitals.db.models import Activity, AppUser, GymSet, GymWorkout, MetricDaily
from vitals.normalize import canonical as silver

__all__ = ["client", "user"]

START = date(2026, 9, 1)
HEART = t.Measure("hr", "Heart", lambda v: f"{v:.0f} bpm", 1.5, -1, "")


def _line(*values: float, start: date = START) -> t.Series:
    return [(start + timedelta(days=i), v) for i, v in enumerate(values)]


def test_a_week_needs_three_readings_to_have_an_average() -> None:
    assert t.smooth(_line(50, 52)) == []
    assert t.smooth(_line(50, 52, 54)) == [(START + timedelta(days=2), 52.0)]
    # A reading from eight days ago has no say.
    late = [*_line(90), *_line(50, 50, 50, start=START + timedelta(days=8))]
    assert t.smooth(late)[-1][1] == 50


def test_a_change_says_how_far_which_way_and_whether_it_is_good() -> None:
    down = t.change(HEART, _line(*([56.0] * 15 + [52.0] * 15)), START, 30)
    assert down is not None
    assert (down.text, down.tone) == ("4 bpm lower than a month ago", "good")
    up = t.change(HEART, _line(*([52.0] * 15 + [56.0] * 15)), START, 30)
    assert up is not None and up.tone == "watch"


def test_a_wobble_is_not_news_and_a_few_days_are_not_a_trend() -> None:
    steady = t.change(HEART, _line(*([52.0] * 29 + [53.0])), START, 30)
    assert steady is not None
    assert (steady.text, steady.tone, steady.size) == ("About the same as a month ago", None, 0)
    assert t.change(HEART, _line(60, 50, 40), START, 30) is None


def test_a_line_that_starts_late_is_compared_with_its_own_start() -> None:
    late = _line(*([56.0] * 20 + [50.0]), start=START + timedelta(days=60))
    change = t.change(HEART, late, START, 90)
    assert change is not None and change.text == "6 bpm lower than on 31 October"


def test_the_usual_band_leaves_out_the_extremes() -> None:
    assert t.band(_line(*([50.0] * 10))) is None
    assert t.band(_line(30, *([50.0] * 30), *([54.0] * 30), 90)) == (50.0, 54.0)


def test_training_is_compared_over_whole_weeks() -> None:
    hour = 3600.0
    more = t.training([2 * hour] * 4 + [3 * hour] * 4 + [0])
    assert more is not None and more.tone == "good"
    assert more.text == "3h 0m a week over the last 4 full weeks, 1h 0m more than the 4 before"
    leap = t.training([2 * hour] * 7 + [5 * hour, 0])
    assert leap is not None and leap.tone == "watch" and "2.5 times your usual" in leap.text
    # Resting isn't scolded, and there's nothing to say about a first month.
    less = t.training([3 * hour] * 4 + [2 * hour] * 4 + [0])
    assert less is not None and less.tone is None
    assert t.training([hour] * 4) is None
    assert t.training([0.0] * 9) is None


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("trail_running", "run"),
        ("open_water_swimming", "swim"),
        ("virtual_ride", "ride"),
        ("mountain_biking", "ride"),
        ("hiking", "walk"),
        ("strength_training", "gym"),
        ("ultimate_disc", "other"),
        (None, "other"),
    ],
)
def test_every_sport_has_a_kind(name: str | None, kind: str) -> None:
    assert t.kind_of(name) == kind


async def _seed(session: AsyncSession) -> None:
    for back in range(60):
        day = TODAY - timedelta(days=back)
        for metric, value, unit in (
            (silver.RESTING_HR, 50 if back < 20 else 55, "bpm"),
            (silver.SLEEP_DURATION, 7.5 * 3600 if back % 2 else 6 * 3600, "s"),
        ):
            session.add(
                MetricDaily(
                    user_id=USER_ID,
                    metric=metric,
                    calendar_date=day,
                    source="garmin",
                    value=value,
                    unit=unit,
                )
            )
    for week in range(3):
        day = TODAY - timedelta(days=7 * week + 1)
        session.add(
            Activity(
                user_id=USER_ID,
                source="garmin",
                external_id=str(week),
                activity_type="running",
                started_at=datetime.combine(day, time(6), UTC),
                duration_s=3600,
                moving_duration_s=3600,
                distance_m=10_000,
            )
        )
        session.add(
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
                        reps=1,
                        weight_kg=70 - week * 5,
                        source="manual",
                    )
                ],
            )
        )
    await session.commit()


async def test_trends_say_what_changed(
    client: ClientFactory, user: AppUser, pg_session: AsyncSession
) -> None:
    await _seed(pg_session)
    async with client() as http:
        body = (await http.get("/trends?days=30", headers=ME)).json()
        theirs = (await http.get("/trends?days=30", headers=OTHER)).json()
    assert theirs == {"days": 30, "highlights": [], "training": None, "trends": []}

    held = {trend["key"]: trend for trend in body["trends"]}
    heart = held["resting_hr"]
    assert (heart["latest"], heart["said"], heart["tone"]) == (
        "50 bpm",
        "5 bpm lower than a month ago",
        "good",
    )
    assert heart["usual"] == [50, 55]
    assert held["sleep"]["about"] == "7 hours or more on 15 of 30 nights."
    assert held["sleep"]["level"] == 7
    lift = held["lift_barbell_bench_press"]
    assert (lift["label"], lift["latest"], lift["said"]) == (
        "Bench press",
        "70 kg",
        f"10 kg more than on {(TODAY - timedelta(days=15)).day} {TODAY - timedelta(days=15):%B}",
    )
    assert "Resting heart rate" in {h["label"] for h in body["highlights"]}

    training = body["training"]
    assert training["kinds"] == [{"kind": "run", "label": "Running"}]
    assert len(training["weeks"]) == 8
    ran = [week for week in training["weeks"] if week["kinds"][0]["hours"]]
    assert ran[-1]["detail"] == "Running 1h 0m (10.0 km)"


async def test_trends_refuse_an_absurd_window(client: ClientFactory) -> None:
    async with client() as http:
        assert (await http.get("/trends?days=9999", headers=ME)).status_code == 422
