"""Sending a planned session to the watch, by way of Garmin's calendar.

The one place Vitals writes to someone's Garmin account, and only when they tap for it.
Every workout sent carries a mark in its description. Nothing without that mark is ever
taken away, so Garmin's own plan and whatever they made themselves stay as they are.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, status
from garminconnect.workout import (
    ExecutableStep,
    RepeatGroup,
    RunningWorkout,
    StrengthWorkout,
    WorkoutSegment,
    create_interval_step,
    create_strength_set,
    create_strength_timed_set,
)
from pydantic import BaseModel, Field, model_validator

from vitals import clock
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.activity import _connected
from vitals.logging import get_logger
from vitals.sources.garmin.client import GarminClient, GarminError

log = get_logger(__name__)
router = APIRouter(tags=["watch"])

MARK = "Made in Doppelgänger."
# Garmin holds a workout to this many steps, and three make up an exercise.
MOST_EXERCISES = 15
FURTHEST = timedelta(days=30)

NAME = r"^[A-Z0-9_]+$"


class WatchExercise(BaseModel):
    category: str = Field(max_length=64, pattern=NAME)
    exercise: str = Field(max_length=96, pattern=NAME)
    sets: int = Field(ge=1, le=12)
    reps: int | None = Field(default=None, ge=1, le=200)
    seconds: int | None = Field(default=None, ge=5, le=3600)
    weight_kg: float | None = Field(default=None, gt=0, le=500)
    rest_s: int = Field(ge=10, le=600)

    @model_validator(mode="after")
    def _counted_or_held(self) -> WatchExercise:
        if (self.reps is None) == (self.seconds is None):
            raise ValueError("an exercise has either reps or a time")
        return self


class WatchRequest(BaseModel):
    date: date
    name: str = Field(min_length=1, max_length=80)
    minutes: int = Field(ge=5, le=600)
    # A run has none.
    exercises: list[WatchExercise] = Field(max_length=MOST_EXERCISES)
    # What was sent for this session before, which this takes the place of.
    replaces: str | None = Field(default=None, pattern=r"^\d{1,20}$")


class WatchResponse(BaseModel):
    state: Literal["sent", "removed", "not_connected", "failed"]
    workout_id: str | None = None


def build(body: WatchRequest) -> dict[str, Any]:
    """The session in Garmin's own form."""
    if not body.exercises:
        sport = {"sportTypeId": 1, "sportTypeKey": "running"}
        return RunningWorkout(
            workoutName=body.name,
            description=MARK,
            estimatedDurationInSecs=body.minutes * 60,
            workoutSegments=[
                WorkoutSegment(
                    segmentOrder=1,
                    sportType=sport,
                    workoutSteps=[create_interval_step(body.minutes * 60.0, 1)],
                )
            ],
        ).to_dict()
    steps: list[ExecutableStep | RepeatGroup] = []
    for n, e in enumerate(body.exercises):
        order = n * 3 + 1
        if e.reps:
            steps.append(
                create_strength_set(
                    e.category, order, e.sets, e.reps, e.rest_s, e.exercise, e.weight_kg
                )
            )
        elif e.seconds:
            steps.append(
                create_strength_timed_set(
                    e.category, order, e.sets, e.seconds, e.rest_s, e.exercise, e.weight_kg
                )
            )
    return StrengthWorkout(
        workoutName=body.name,
        description=MARK,
        estimatedDurationInSecs=body.minutes * 60,
        workoutSegments=[
            WorkoutSegment(
                segmentOrder=1,
                sportType={"sportTypeId": 5, "sportTypeKey": "strength_training"},
                workoutSteps=steps,
            )
        ],
    ).to_dict()


async def take_away(client: GarminClient, workout_id: str) -> None:
    """Deletes a workout this app sent. Anything else is left alone, whoever asks."""
    held = await client.call("get_workout_by_id", workout_id)
    if isinstance(held, dict) and MARK in str(held.get("description") or ""):
        await client.call("delete_workout", workout_id)


@router.post("/garmin/workouts", response_model=WatchResponse)
async def send(body: WatchRequest, user: CurrentUserDep, session: SessionDep) -> WatchResponse:
    today = clock.today(user.timezone)
    if not today <= body.date <= today + FURTHEST:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "that day can't be planned")
    sent: list[str] = []

    async def do(client: GarminClient) -> None:
        made = await client.call("upload_workout", build(body))
        number = made.get("workoutId") if isinstance(made, dict) else None
        if not number:
            raise GarminError("Garmin gave the workout no number")
        try:
            await client.call("schedule_workout", str(number), body.date.isoformat())
        except GarminError:
            # Without a day it would only sit in their library.
            await client.call("delete_workout", str(number))
            raise
        sent.append(str(number))
        # Last, so that a failure above leaves the one they have.
        if body.replaces and body.replaces != sent[0]:
            await take_away(client, body.replaces)

    state = await _at_garmin(session, user, do)
    # Sent is sent, even when the old one couldn't be taken away after it.
    if sent:
        return WatchResponse(state="sent", workout_id=sent[0])
    return WatchResponse(state=state or "failed")


@router.delete("/garmin/workouts/{workout_id}", response_model=WatchResponse)
async def remove(
    workout_id: Annotated[str, Path(pattern=r"^\d{1,20}$")],
    user: CurrentUserDep,
    session: SessionDep,
) -> WatchResponse:
    state = await _at_garmin(session, user, lambda client: take_away(client, workout_id))
    return WatchResponse(state=state or "removed")


async def _at_garmin(
    session: SessionDep, user: CurrentUserDep, do: Callable[[GarminClient], Awaitable[None]]
) -> Literal["not_connected", "failed"] | None:
    """What kept it from being done, or None."""
    from vitals.ingest.pipeline import build_garmin_source

    user_id, timezone = user.id, user.timezone
    if not await _connected(session, user):
        return "not_connected"
    try:
        source = build_garmin_source(session, user_id=user_id, timezone=timezone)
        outcome = await source.on_watch(do)
    except Exception as exc:  # noqa: BLE001 - said on the button they tapped
        log.error("watch.failed", error=f"{type(exc).__name__}: {exc}")
        await session.rollback()
        return "failed"
    return None if outcome.ok else "failed"
