"""What the app may do when nobody is signed in: two questions, and one delivery.

Everywhere else the user comes from their own token. At two in the morning there is no
token, so the app's scheduled job presents a shared key and names the account. A phone
sending Apple Health has none either: the app checks that person's own key first, then
passes it on here. Nothing else can be read or written this way, and none of it exists
until `VITALS_SERVICE_KEY` is set.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from vitals.api.deps import SessionDep, SettingsDep
from vitals.api.routers.apple import AppleRequest, AppleResponse, take
from vitals.api.routers.body import (
    ActivitiesResponse,
    StatsResponse,
    activities_between,
    activity_range,
    stats_for,
)
from vitals.auth.policy import MIN_SERVICE_KEY, is_service_key
from vitals.db.models import AppUser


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
