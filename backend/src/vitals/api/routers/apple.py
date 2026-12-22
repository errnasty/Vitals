"""Apple Health, from an export someone uploads or from an app on their phone."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter
from pydantic import AwareDatetime, BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.db.models import AppUser
from vitals.sources.files import store as uploads
from vitals.sources.files.read import Unreadable
from vitals.sources.files.rebuild import rebuild
from vitals.sources.healthkit import store

router = APIRouter(prefix="/apple-health", tags=["apple health"])

DAY_S = 86_400
Seconds = Annotated[int, Field(ge=0, le=DAY_S)]


class Day(BaseModel):
    """One day's figures. Whatever the phone didn't measure is left out."""

    date: date
    resting_hr: float | None = Field(default=None, ge=20, le=200)
    hrv_ms: float | None = Field(default=None, gt=0, le=400)
    steps: float | None = Field(default=None, ge=0, le=200_000)
    weight_kg: float | None = Field(default=None, ge=20, le=400)
    body_fat_pct: float | None = Field(default=None, ge=1, le=75)
    vo2max: float | None = Field(default=None, ge=10, le=100)


class NightRequest(BaseModel):
    # The morning it ended.
    date: date
    started_at: AwareDatetime
    ended_at: AwareDatetime
    asleep_s: Annotated[int, Field(gt=0, le=DAY_S)]
    deep_s: Seconds | None = None
    rem_s: Seconds | None = None
    light_s: Seconds | None = None
    awake_s: Seconds | None = None

    @model_validator(mode="after")
    def _forwards(self) -> NightRequest:
        if not 0 < (self.ended_at - self.started_at).total_seconds() <= DAY_S:
            raise ValueError("a night ends after it starts, within a day")
        return self


class Workout(BaseModel):
    started_at: AwareDatetime
    seconds: float = Field(gt=0, le=7 * DAY_S)
    type: str | None = Field(default=None, max_length=64)
    metres: float | None = Field(default=None, ge=0, le=5_000_000)
    avg_hr: float | None = Field(default=None, ge=20, le=250)
    max_hr: float | None = Field(default=None, ge=20, le=250)
    calories: float | None = Field(default=None, ge=0, le=20_000)


class AppleRequest(BaseModel):
    days: list[Day] = Field(default_factory=list, max_length=500)
    nights: list[NightRequest] = Field(default_factory=list, max_length=500)
    workouts: list[Workout] = Field(default_factory=list, max_length=200)
    # Off for every part of a big export but the last, so the sums are done once.
    finish: bool = True


class AppleResponse(BaseModel):
    days: int
    nights: int
    # Workouts that weren't here yet, from the phone or from a watch.
    workouts: int
    changed: bool


async def take(session: AsyncSession, user: AppUser, body: AppleRequest) -> AppleResponse:
    """Store one delivery and, unless more is coming, bring the figures up to date."""
    user_id = user.id
    changed = await store.save(
        session,
        user_id=user_id,
        readings=[
            store.Reading(day.date, metric, value)
            for day in body.days
            for name, metric in store.METRICS.items()
            if (value := getattr(day, name)) is not None
        ],
        nights=[
            store.AppleNight(
                day=night.date,
                started_at=night.started_at,
                ended_at=night.ended_at,
                asleep_s=night.asleep_s,
                deep_s=night.deep_s,
                rem_s=night.rem_s,
                light_s=night.light_s,
                awake_s=night.awake_s,
            )
            for night in body.nights
        ],
    )
    added = 0
    for workout in body.workouts:
        try:
            _, new = await uploads.add(
                session,
                user_id=user_id,
                upload=uploads.Upload(
                    kind=workout.type,
                    started_at=workout.started_at,
                    seconds=workout.seconds,
                    metres=workout.metres,
                    avg_hr=workout.avg_hr,
                    max_hr=workout.max_hr,
                    calories=workout.calories,
                ),
            )
        except Unreadable:
            # One with an impossible date. The rest of the delivery is still good.
            continue
        added += new
    if body.finish and (added or await store.waiting(session, user_id=user_id)):
        await rebuild(session, user_id=user_id)
    return AppleResponse(
        days=len(body.days),
        nights=len(body.nights),
        workouts=added,
        changed=changed is not None or added > 0,
    )


@router.post("", response_model=AppleResponse)
async def send(body: AppleRequest, user: CurrentUserDep, session: SessionDep) -> AppleResponse:
    return await take(session, user, body)
