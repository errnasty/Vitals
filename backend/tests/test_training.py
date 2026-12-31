"""The Garmin training plan: read defensively, merged, and ticked off by what was done."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from vitals.sources.garmin.plan import plan_incremental
from vitals.training import Planned, _keys, merge, read

MONDAY = date(2026, 12, 21)


def item(day: str, name: str | None = "Base", kind: str = "running", **more: Any) -> dict[str, Any]:
    """One entry the way Garmin's gateway gives it."""
    return {
        "workoutUuid": "0c3f",
        "workoutId": 1,
        "scheduledWorkoutId": 2,
        "workoutName": name,
        "workoutType": kind,
        "scheduleDate": day,
        "tpPlanName": None,
        "isRestDay": False,
        "race": False,
        "estimatedDurationInSecs": 2700,
        "estimatedDistanceInMeters": 0.0,
        "associatedActivityId": None,
    } | more


def calendar(*items: Any) -> dict[str, Any]:
    return {"data": {"workoutScheduleSummariesScalar": list(items)}}


def coach(*items: Any) -> dict[str, Any]:
    plan = {"trainingPlanId": 9, "planName": "10K plan", "workoutScheduleSummaries": list(items)}
    return {"data": {"trainingPlanScalar": {"trainingPlanWorkoutScheduleDTOS": [plan]}}}


def test_both_places_are_read_alike() -> None:
    (one,) = read("planned_workouts", calendar(item("2026-12-23"))) or []
    assert one == Planned(date(2026, 12, 23), "Base", "running", 2700, None, workout_id="1")
    run, rest = (
        read(
            "coach_week",
            coach(
                item("2026-12-22", associatedActivityId=77),
                item("2026-12-23", None, "", isRestDay=True, estimatedDurationInSecs=None),
            ),
        )
        or []
    )
    assert (run.activity_id, run.plan) == ("77", "10K plan")
    assert (rest.rest, rest.name, rest.kind) == (True, None, None)


@pytest.mark.parametrize("payload", [None, [], {}, {"data": None}, {"errors": [{}]}, "no"])
def test_an_error_is_not_an_empty_plan(payload: Any) -> None:
    assert read("planned_workouts", payload) is None
    assert read("coach_week", payload) is None


def test_odd_entries_are_left_out() -> None:
    odd = [None, 5, item("soon"), item("2026-12-23", None), {"workoutName": "No day"}]
    assert read("planned_workouts", calendar(*odd)) == []
    assert read("planned_workouts", {"data": {"workoutScheduleSummariesScalar": None}}) == []
    # Nobody on a coach plan.
    assert read("coach_week", {"data": {"trainingPlanScalar": None}}) == []


def test_what_could_not_be_read_is_named_without_its_values() -> None:
    names = str(_keys({"data": {"other": [{"secretName": "Easy", "count": 4}]}}))
    assert "secretName" in names
    assert "Easy" not in names


def test_a_workout_in_both_places_counts_once() -> None:
    planned = merge(
        [
            read("planned_workouts", calendar(item("2026-12-23"), item("2026-12-22", "Tempo")))
            or [],
            read(
                "coach_week",
                coach(
                    item("2026-12-23", associatedActivityId=5),
                    item("2026-12-23", None, "", isRestDay=True),
                    item("2026-12-24", None, "", isRestDay=True),
                ),
            )
            or [],
        ]
    )
    assert [(p.day.day, p.name, p.activity_id, p.plan) for p in planned] == [
        (22, "Tempo", None, None),
        (23, "Base", "5", "10K plan"),
        (24, None, None, "10K plan"),
    ]


def test_the_same_question_is_asked_all_week() -> None:
    def asked(day: date) -> list[Any]:
        calls = plan_incremental(today=day, days=7)
        return [c.args for c in calls if c.method == "query_garmin_graphql"]

    first = asked(MONDAY)
    assert len(first) == 2
    assert 'startDate:"2026-12-21", endDate:"2027-01-17"' in first[0][0]["query"]
    assert first == asked(date(2026, 12, 27)) != asked(date(2026, 12, 28))
