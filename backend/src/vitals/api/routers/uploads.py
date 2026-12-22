"""Activities from files, for people whose watch or phone app isn't Garmin's."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, status
from pydantic import AwareDatetime, BaseModel, Field

from vitals import clock
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.body import StatsResponse, stats_for
from vitals.sources.files import store
from vitals.sources.files.read import MAX_BYTES, Unreadable
from vitals.sources.files.rebuild import rebuild

router = APIRouter(prefix="/uploads", tags=["uploads"])

MOST_BASE64 = 4 * (MAX_BYTES // 3 + 1)


class UploadRequest(BaseModel):
    """A file, or for an activity that never had one, what was typed in by hand."""

    file: str | None = Field(default=None, max_length=MOST_BASE64, description="base64")
    name: str | None = Field(default=None, max_length=1000)
    type: str | None = Field(default=None, max_length=64)
    guess: str | None = Field(default=None, max_length=64)
    started_at: AwareDatetime | None = None
    seconds: float | None = Field(default=None, gt=0, le=7 * 86400)
    metres: float | None = Field(default=None, ge=0, le=5_000_000)
    avg_hr: float | None = Field(default=None, ge=20, le=250)
    max_hr: float | None = Field(default=None, ge=20, le=250)
    calories: float | None = Field(default=None, ge=0, le=20_000)


class UploadResponse(BaseModel):
    # held: this outing was already here, from an earlier upload or from a watch.
    state: Literal["added", "held"]
    id: str
    date: date


class HeldResponse(BaseModel):
    # When each activity held began, in whole seconds since 1970.
    starts: list[int]


class FinishResponse(BaseModel):
    activities: int
    stats: StatsResponse


@router.get("", response_model=HeldResponse)
async def held(user: CurrentUserDep, session: SessionDep) -> HeldResponse:
    """What is here already, so a second Strava export sends only what is new in it."""
    return HeldResponse(starts=await store.starts(session, user_id=user.id))


@router.post("", response_model=UploadResponse)
async def upload(body: UploadRequest, user: CurrentUserDep, session: SessionDep) -> UploadResponse:
    """Add one activity. Figures that depend on the rest wait for `/uploads/finish`."""
    timezone = user.timezone
    try:
        row, new = await store.add(
            session,
            user_id=user.id,
            upload=store.Upload(
                file=body.file,
                name=body.name,
                kind=body.type,
                guess=body.guess,
                started_at=body.started_at,
                seconds=body.seconds,
                metres=body.metres,
                avg_hr=body.avg_hr,
                max_hr=body.max_hr,
                calories=body.calories,
            ),
        )
    except Unreadable as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    assert row.started_at is not None  # an upload without a start is unreadable
    return UploadResponse(
        state="added" if new else "held",
        id=row.external_id,
        date=clock.day_of(row.started_at, timezone),
    )


@router.post("/finish", response_model=FinishResponse)
async def finish(user: CurrentUserDep, session: SessionDep) -> FinishResponse:
    """Work out fitness, Stamina and the gym log from everything uploaded."""
    await rebuild(session, user_id=user.id)
    await session.refresh(user)
    return FinishResponse(
        activities=await store.held(session, user_id=user.id),
        stats=await stats_for(session, user),
    )


@router.delete("/{activity_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove(
    activity_id: Annotated[str, Path(max_length=64)], user: CurrentUserDep, session: SessionDep
) -> None:
    """Take back an uploaded activity. One from a watch is Garmin's to delete."""
    row = await store.find(session, user_id=user.id, activity_id=activity_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such upload")
    await store.remove(session, row)
    await rebuild(session, user_id=user.id)
