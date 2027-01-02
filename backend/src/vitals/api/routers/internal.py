"""What the app may do when nobody is signed in: ask how someone is, and deliver.

Everywhere else the user comes from their own token. At two in the morning there is no
token, so the app's scheduled job presents a shared key and names the account. A phone
sending Apple Health has none either: the app checks that person's own key first, then
passes it on here. The messages it sends to phones need a few answers too, and a look at
whether the watch has anything new. Nothing else can be read or written this way, and
none of it exists until `VITALS_SERVICE_KEY` is set.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select

from vitals import clock
from vitals.api.deps import SessionDep, SettingsDep
from vitals.api.routers.apple import AppleRequest, AppleResponse, take
from vitals.api.routers.body import (
    ActivitiesResponse,
    StatsResponse,
    activities_between,
    activity_range,
    stats_for,
)
from vitals.api.routers.garmin import StatusResponse, connection_status
from vitals.api.routers.gym import TodaySync, sync_today
from vitals.api.routers.planning import PlanningResponse, planning
from vitals.api.routers.training import PlannedView, training_plan
from vitals.api.routers.world import WorldResponse, world_on
from vitals.auth.policy import MIN_SERVICE_KEY, is_service_key
from vitals.db.models import AppUser, VitalsScore


def _check_key(
    settings: SettingsDep, key: Annotated[str | None, Header(alias="X-Service-Key")] = None
) -> None:
    expected = settings.service_key
    if not expected or len(expected) < MIN_SERVICE_KEY:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not is_service_key(settings, key):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad service key")


router = APIRouter(
    prefix="/internal/users/{user_id}", tags=["internal"], dependencies=[Depends(_check_key)]
)


async def _account(user_id: uuid.UUID, session: SessionDep) -> AppUser:
    user = await session.get(AppUser, user_id)
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such account")
    return user


AccountDep = Annotated[AppUser, Depends(_account)]


@router.get("/stats", response_model=StatsResponse)
async def stats(user: AccountDep, session: SessionDep) -> StatsResponse:
    return await stats_for(session, user)


@router.get("/world", response_model=WorldResponse)
async def world(user: AccountDep, session: SessionDep) -> WorldResponse:
    """What the app works Strength and Stamina out from, for the number it keeps each night."""
    return await world_on(session, user, clock.today(user.timezone))


@router.get("/garmin/status", response_model=StatusResponse)
async def garmin_status(user: AccountDep, session: SessionDep) -> StatusResponse:
    """For the app's owner, who is only told that something stopped working."""
    return await connection_status(user, session)


@router.get("/activities", response_model=ActivitiesResponse)
async def activities(
    user: AccountDep,
    session: SessionDep,
    day: Annotated[date | None, Query(alias="date")] = None,
    until: Annotated[date | None, Query()] = None,
) -> ActivitiesResponse:
    return await activities_between(session, user, *activity_range(day, until, user.timezone))


@router.post("/apple-health", response_model=AppleResponse)
async def apple_health(body: AppleRequest, user: AccountDep, session: SessionDep) -> AppleResponse:
    return await take(session, user, body)


# A score this recent says the watch is still being worn, so today's is on its way.
STILL_WORN = timedelta(days=3)


class MorningResponse(BaseModel):
    date: date
    # Today's, once there is enough behind it.
    readiness: int | None
    # Today's isn't there yet, but there was one in the last few days.
    readiness_coming: bool
    # What the plan still asks for today: all of it, and the first of them for the
    # web app that came before there could be two.
    workouts: list[PlannedView]
    planned: PlannedView | None


@router.get("/morning", response_model=MorningResponse)
async def morning(user: AccountDep, session: SessionDep) -> MorningResponse:
    today = clock.today(user.timezone)
    last = await session.scalar(
        select(VitalsScore)
        .where(VitalsScore.user_id == user.id, VitalsScore.calendar_date <= today)
        .order_by(VitalsScore.calendar_date.desc())
        .limit(1)
    )
    is_todays = last is not None and last.calendar_date == today
    plan = await training_plan(user, session)
    left = [w for w in plan.workouts if w.date == today and not w.rest and w.activity_id is None]
    return MorningResponse(
        date=today,
        readiness=round(last.score) if last is not None and is_todays and last.trusted else None,
        readiness_coming=last is not None
        and not is_todays
        and last.calendar_date >= today - STILL_WORN,
        workouts=left,
        planned=left[0] if left else None,
    )


@router.get("/planning", response_model=PlanningResponse)
async def for_the_plan(user: AccountDep, session: SessionDep) -> PlanningResponse:
    return await planning(user, session)


@router.post("/sync/today", response_model=TodaySync)
async def look_for_new(user: AccountDep, session: SessionDep) -> TodaySync:
    """The same light look at Garmin as the button in the app, and as seldom."""
    return await sync_today(user, session)
