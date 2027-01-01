"""One activity in full, and the pull that completes it while someone looks at it."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import timedelta
from statistics import median
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, status
from pydantic import BaseModel
from sqlalchemy import select

from vitals import clock
from vitals.api.deps import CurrentUserDep, SessionDep
from vitals.api.routers.body import ActivityView, activity_view, fmt_clock, type_label
from vitals.db.models import (
    GARMIN_TOKENS,
    Activity,
    ActivityDetail,
    ActivityZone,
    Credential,
    GymWorkout,
    PersonalRecord,
    RawPayload,
)
from vitals.ingest.coverage import missing_details
from vitals.logging import get_logger
from vitals.normalize import trace as recording
from vitals.normalize.fit import route
from vitals.sources.files import PAGE as FILE_PAGE
from vitals.sources.files import SOURCE as FILE_SOURCE
from vitals.sources.garmin import SOURCE
from vitals.sources.garmin.endpoints import STRENGTH_TYPES

log = get_logger(__name__)
router = APIRouter(tags=["activity"])

ActivityId = Annotated[str, Path(max_length=64)]

# "Usual" is the middle of this many earlier activities of the same type.
USUAL_OF = 10
USUAL_NEEDS = 3
# Under this, a second half says little about the first.
STEADY_MIN_S = 30 * 60
STEADY_PCT = 5.0
# A pace this many times slower than the middle one is a stop, not running.
STOPPED = 2.0

ZONES = {1: "Warm-up", 2: "Easy", 3: "Aerobic", 4: "Threshold", 5: "Maximum"}
EFFECTS = ("none", "minor", "maintaining", "improving", "highly improving", "overreaching")


class Figure(BaseModel):
    label: str
    value: str
    # The same figure for a usual activity of this type, when there are enough of them.
    usual: str | None = None


class LapView(BaseModel):
    number: int
    distance: str | None
    time: str
    speed: str | None
    avg_hr: str | None
    fastest: bool


class ZoneView(BaseModel):
    zone: int
    name: str
    range: str | None
    time: str
    percent: int


class TracePoint(BaseModel):
    at: float
    where: str
    value: float
    text: str


class TraceView(BaseModel):
    # Pace is seconds per kilometre (or per 100 m), so less is faster.
    metric: Literal["heart_rate", "pace", "speed", "elevation", "power"]
    label: str
    points: list[TracePoint]


class ActivityResponse(ActivityView):
    type_label: str
    # When it began, on a clock where the person lives: "06:05".
    time: str
    # The gym log's entry for this session, if it has one.
    workout_id: str | None
    # That entry, when it was deleted from the log and can be put back.
    removed_workout_id: str | None
    figures: list[Figure]
    # How many activities `usual` stands for; zero when there are too few.
    usual_of: int
    records: list[Figure]
    laps: list[LapView]
    zones: list[ZoneView]
    traces: list[TraceView]
    # An SVG path in a 380 by 300 box, north up.
    route: str | None
    note: str | None
    # Garmin has not been asked for all of this activity yet.
    pending: bool
    # From a file they chose, which they may take back.
    uploaded: bool


class ActivityFetch(BaseModel):
    # nothing: there was no more to ask for.
    state: Literal["fetched", "nothing", "not_connected", "failed"]


# ── speed, the way each sport says it ───────────────────────────────────────────


def _on_foot(kind: str) -> bool:
    return any(word in kind for word in ("run", "walk", "hik", "ruck"))


def _pace_metres(kind: str) -> int | None:
    """What a pace is counted over; None for sports measured in km/h."""
    if _on_foot(kind):
        return 1000
    return 100 if "swim" in kind else None


def _speed(mps: float, kind: str) -> str:
    metres = _pace_metres(kind)
    if metres is None:
        return f"{mps * 3.6:.1f} km/h"
    return f"{fmt_clock(metres / mps)} /{'km' if metres == 1000 else '100 m'}"


def _km(metres: float) -> str:
    return f"{metres / 1000:.2f} km" if metres >= 1000 else f"{round(metres)} m"


# ── reads ───────────────────────────────────────────────────────────────────────


async def _mine(session: SessionDep, user: CurrentUserDep, activity_id: str) -> Activity:
    row: Activity | None = await session.scalar(
        select(Activity).where(
            Activity.user_id == user.id,
            Activity.external_id == activity_id,
            Activity.started_at.is_not(None),
        )
    )
    if row is None:
        # The same answer whether it is missing or someone else's.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such activity")
    return row


async def _payloads(session: SessionDep, user: CurrentUserDep, activity_id: str) -> dict[str, Any]:
    """The newest page of each kind Garmin gave for this activity."""
    rows = await session.execute(
        select(RawPayload.endpoint, RawPayload.payload)
        .where(
            RawPayload.user_id == user.id,
            RawPayload.source == SOURCE,
            RawPayload.entity_key == activity_id,
            RawPayload.endpoint.in_(("activity", "activity_details", "activity_splits")),
        )
        .order_by(RawPayload.last_seen_at)
    )
    return {endpoint: payload for endpoint, payload in rows.all()}


async def _file_page(session: SessionDep, row: Activity) -> dict[str, Any]:
    """What an uploaded file held, as it was reduced on arrival."""
    page: dict[str, Any] | None = await session.scalar(
        select(RawPayload.payload)
        .where(
            RawPayload.user_id == row.user_id,
            RawPayload.source == FILE_SOURCE,
            RawPayload.endpoint == FILE_PAGE,
            RawPayload.entity_key == row.external_id,
        )
        .order_by(RawPayload.last_seen_at.desc())
        .limit(1)
    )
    return page or {}


async def _connected(session: SessionDep, user: CurrentUserDep) -> bool:
    found = await session.scalar(
        select(Credential.id).where(Credential.user_id == user.id, Credential.name == GARMIN_TOKENS)
    )
    return found is not None


def _moving(row: Activity) -> float | None:
    return (row.moving_duration_s if row.distance_m else None) or row.duration_s


def _avg_speed(row: Activity) -> float | None:
    moving = _moving(row)
    return row.distance_m / moving if row.distance_m and moving else None


def _figures(
    row: Activity, before: list[Activity], turnover: tuple[float, str] | None
) -> list[Figure]:
    kind = row.activity_type or "other"
    paced = _pace_metres(kind) is not None
    lifting = kind in STRENGTH_TYPES
    figures: list[Figure] = []

    def add(
        label: str,
        read: Callable[[Activity], float | None],
        write: Callable[[float], str],
        *,
        compare: bool = False,
    ) -> None:
        value = read(row)
        if not value:
            return
        past = [v for a in before if (v := read(a))] if compare else []
        usual = write(median(past)) if len(past) >= USUAL_NEEDS else None
        figures.append(Figure(label=label, value=write(value), usual=usual))

    def bpm(value: float) -> str:
        return f"{round(value)} bpm"

    def watts(value: float) -> str:
        return f"{round(value)} W"

    def effect(value: float) -> str:
        return f"{value:.1f}, {EFFECTS[min(int(value), len(EFFECTS) - 1)]}"

    if not lifting:
        add("Distance", lambda a: a.distance_m, _km, compare=True)
    add("Time", _moving, fmt_clock, compare=True)
    if not lifting:
        name = "Pace" if paced else "Speed"
        add(name, _avg_speed, lambda v: _speed(v, kind), compare=True)
    add("Average heart rate", lambda a: a.avg_hr, bpm, compare=True)
    add("Highest heart rate", lambda a: a.max_hr, bpm)
    if not paced and not lifting:
        add("Top speed", lambda a: a.max_speed_mps, lambda v: _speed(v, kind))
    add("Climb", lambda a: a.elevation_gain_m, lambda v: f"{round(v)} m", compare=True)
    if turnover is not None:
        figures.append(Figure(label="Cadence", value=f"{round(turnover[0])} {turnover[1]}"))
    add("Average power", lambda a: a.avg_power, watts, compare=True)
    add("Calories", lambda a: a.calories, lambda v: f"{round(v):,} kcal")
    add("Aerobic effect", lambda a: a.aerobic_training_effect, effect)
    add("Anaerobic effect", lambda a: a.anaerobic_training_effect, effect)
    moving = _moving(row)
    if row.duration_s and moving and row.duration_s - moving > 60:
        figures.append(Figure(label="Time with stops", value=fmt_clock(row.duration_s)))
    return figures


def _laps(laps: list[recording.Lap], kind: str) -> list[LapView]:
    if len(laps) < 2:
        return []
    # The last lap is usually a stub, and a stub of a sprint is nobody's best kilometre.
    longest = max(lap.distance_m or 0 for lap in laps)
    whole = [
        lap.avg_speed_mps
        for lap in laps
        if lap.avg_speed_mps and (lap.distance_m or 0) >= 0.9 * longest
    ]
    best = max(whole) if len(whole) > 1 else None
    return [
        LapView(
            number=number,
            distance=_km(lap.distance_m) if lap.distance_m else None,
            time=fmt_clock(lap.duration_s),
            speed=_speed(lap.avg_speed_mps, kind) if lap.avg_speed_mps else None,
            avg_hr=f"{round(lap.avg_hr)} bpm" if lap.avg_hr else None,
            fastest=best is not None
            and lap.avg_speed_mps == best
            and (lap.distance_m or 0) >= 0.9 * longest,
        )
        for number, lap in enumerate(laps, start=1)
    ]


def _zones(rows: list[ActivityZone]) -> list[ZoneView]:
    total = sum(row.seconds for row in rows)
    if not total:
        return []
    lows = {row.zone: row.low_bpm for row in rows}

    def span(zone: int) -> str | None:
        low, above = lows.get(zone), lows.get(zone + 1)
        if low is None:
            return None
        return f"{round(low)}–{round(above) - 1} bpm" if above else f"{round(low)} bpm and up"

    return [
        ZoneView(
            zone=row.zone,
            name=ZONES.get(row.zone, f"Zone {row.zone}"),
            range=span(row.zone),
            time=fmt_clock(row.seconds),
            percent=round(100 * row.seconds / total),
        )
        for row in sorted(rows, key=lambda r: r.zone)
    ]


def _traces(samples: list[recording.Sample], kind: str) -> list[TraceView]:
    """Each channel against distance, or against time for a sport that covers none."""
    far = max((s.distance_m or 0 for s in samples), default=0)
    by_distance = far > 0 and kind not in STRENGTH_TYPES

    def place(sample: recording.Sample) -> tuple[float, str] | None:
        if by_distance:
            metres = sample.distance_m
            return None if metres is None else (round(metres / 1000, 3), _km(metres))
        seconds = sample.elapsed_s
        return None if seconds is None else (round(seconds / 60, 2), fmt_clock(seconds))

    def view(
        metric: Literal["heart_rate", "pace", "speed", "elevation", "power"],
        label: str,
        read: Callable[[recording.Sample], float | None],
        write: Callable[[float], str],
    ) -> Iterable[TraceView]:
        points = [
            TracePoint(at=spot[0], where=spot[1], value=round(value, 2), text=write(value))
            for sample in samples
            if (value := read(sample)) is not None and (spot := place(sample)) is not None
        ]
        if len(points) > 1:
            yield TraceView(metric=metric, label=label, points=points)

    metres = _pace_metres(kind)
    speeds = [s.speed_mps for s in samples if s.speed_mps]
    slowest = median(speeds) / STOPPED if speeds else 0.0

    def moving(sample: recording.Sample) -> float | None:
        fast = sample.speed_mps
        return fast if fast and fast >= slowest else None

    out = [
        *view("heart_rate", "Heart rate", lambda s: s.heart_rate, lambda v: f"{round(v)} bpm"),
    ]
    if by_distance and metres is not None:
        out += view(
            "pace",
            "Pace",
            lambda s: metres / fast if (fast := moving(s)) else None,
            lambda v: _speed(metres / v, kind),
        )
    elif by_distance:
        out += view(
            "speed",
            "Speed",
            lambda s: None if s.speed_mps is None else s.speed_mps * 3.6,
            lambda v: f"{v:.1f} km/h",
        )
    if by_distance and "swim" not in kind:
        out += view("elevation", "Elevation", lambda s: s.elevation_m, lambda v: f"{round(v)} m")
    out += view("power", "Power", lambda s: s.power_w, lambda v: f"{round(v)} W")
    return out


def _note(detail: ActivityDetail | None, row: Activity) -> str | None:
    """Whether the second half cost more than the first."""
    if detail is None or detail.decoupling_pct is None or not row.activity_type:
        return None
    if not _on_foot(row.activity_type) and "cycling" not in row.activity_type:
        return None
    if (_moving(row) or 0) < STEADY_MIN_S:
        return None
    change = detail.decoupling_pct
    if change >= STEADY_PCT:
        return f"You went {round(change)}% less far per heartbeat in the second half."
    if change <= -STEADY_PCT:
        return f"You went {round(-change)}% further per heartbeat in the second half."
    return "A steady effort: you went as far per heartbeat in the second half as in the first."


def _record(row: PersonalRecord) -> Figure | None:
    if not row.label:
        return None
    value = fmt_clock(row.value) if row.unit == "s" else _km(row.value)
    return Figure(label=row.label, value=value)


@router.get("/activities/{activity_id}", response_model=ActivityResponse)
async def read_one(
    activity_id: ActivityId, user: CurrentUserDep, session: SessionDep
) -> ActivityResponse:
    """Everything held about one activity. Reads only; `/fetch` completes it."""
    row = await _mine(session, user, activity_id)
    assert row.started_at is not None  # `_mine` leaves out the undated
    kind = row.activity_type or "other"
    uploaded = row.source == FILE_SOURCE
    before = list(
        await session.scalars(
            select(Activity)
            .where(
                Activity.user_id == user.id,
                Activity.activity_type == row.activity_type,
                Activity.started_at < row.started_at,
            )
            .order_by(Activity.started_at.desc())
            .limit(USUAL_OF)
        )
    )
    zones = await session.scalars(
        select(ActivityZone).where(
            ActivityZone.user_id == user.id, ActivityZone.activity_external_id == activity_id
        )
    )
    records = await session.scalars(
        select(PersonalRecord)
        .where(
            PersonalRecord.user_id == user.id,
            PersonalRecord.activity_external_id == activity_id,
        )
        .order_by(PersonalRecord.type_id)
    )
    detail: ActivityDetail | None = await session.scalar(
        select(ActivityDetail).where(
            ActivityDetail.user_id == user.id, ActivityDetail.activity_id == row.id
        )
    )
    logged = (
        await session.execute(
            select(GymWorkout.id, GymWorkout.hidden).where(
                GymWorkout.user_id == user.id,
                GymWorkout.activity_external_id == activity_id,
            )
        )
    ).first()

    missing = False
    if uploaded:
        page = await _file_page(session, row)
        laps = [recording.Lap(**lap) for lap in page.get("laps", ())]
        samples = [recording.Sample(**sample) for sample in page.get("samples", ())]
        turns = page.get("cadence")
        turnover = (turns, "steps/min" if _on_foot(kind) else "rpm") if turns else None
        path = None
    else:
        pages = await _payloads(session, user, activity_id)
        laps = recording.laps(pages.get("activity_splits"))
        samples = recording.trace(pages.get("activity_details"))
        _check_shapes(row, pages, laps, samples)
        path, _ = route(*recording.track(pages.get("activity_details")))
        turnover = recording.cadence(pages.get("activity"))
        missing = bool(
            await missing_details(
                session, user_id=user.id, activity_id=activity_id, kind=row.activity_type
            )
        ) and await _connected(session, user)
    figures = _figures(row, before, turnover)
    return ActivityResponse(
        **activity_view(row, user.timezone).model_dump(),
        type_label=type_label(kind),
        time=f"{row.started_at.astimezone(clock.zone(user.timezone)):%H:%M}",
        workout_id=str(logged.id) if logged and not logged.hidden else None,
        removed_workout_id=str(logged.id) if logged and logged.hidden else None,
        figures=figures,
        usual_of=len(before) if any(f.usual for f in figures) else 0,
        records=[figure for r in records if (figure := _record(r))],
        laps=_laps(laps, kind) if kind not in STRENGTH_TYPES else [],
        zones=_zones(list(zones)),
        traces=_traces(samples, kind),
        route=path or (detail.route_path if detail else None),
        note=_note(detail, row),
        pending=missing,
        uploaded=uploaded,
    )


def _check_shapes(
    row: Activity,
    pages: dict[str, Any],
    laps: list[recording.Lap],
    samples: list[recording.Sample],
) -> None:
    """Say so when Garmin's page holds something this does not know how to read.

    Key names and a yes or no, never a reading: the log is not a place for health data.
    """
    unread = [
        name
        for name, found in (("activity_splits", laps), ("activity_details", samples))
        if name in pages and not found
    ]
    if unread:
        shapes = {
            name: sorted(pages[name])[:20] if isinstance(pages[name], dict) else "list"
            for name in unread
        }
        log.warning("activity.unread_pages", type=row.activity_type, shapes=shapes)
    far = max((s.distance_m or 0 for s in samples), default=0)
    if far and row.distance_m and not 0.8 < far / row.distance_m < 1.25:
        log.warning("activity.distance_disagrees", type=row.activity_type)


@router.post("/activities/{activity_id}/fetch", response_model=ActivityFetch)
async def fetch(
    activity_id: ActivityId, user: CurrentUserDep, session: SessionDep
) -> ActivityFetch:
    """Ask Garmin for whatever is missing from one activity, and wait for it."""
    from vitals.gym import log as gym
    from vitals.ingest.pipeline import build_garmin_source
    from vitals.normalize import normalize

    row = await _mine(session, user, activity_id)
    assert row.started_at is not None
    if row.source != SOURCE:
        return ActivityFetch(state="nothing")
    user_id, timezone, kind = user.id, user.timezone, row.activity_type
    day = clock.day_of(row.started_at, "UTC")
    if not await missing_details(session, user_id=user_id, activity_id=activity_id, kind=kind):
        return ActivityFetch(state="nothing")
    if not await _connected(session, user):
        return ActivityFetch(state="not_connected")

    try:
        source = build_garmin_source(session, user_id=user_id, timezone=timezone)
        outcome = await source.activity(activity_id, day, kind)
        if outcome.stored:
            await normalize(
                session,
                user_id=user_id,
                source=SOURCE,
                # `activities` has the last word on a name, so it is read again too.
                endpoints=("activity", "activity_hr_zones", "activity_exercise_sets", "activities"),
                start=day - timedelta(days=1),
                end=day + timedelta(days=1),
            )
            if kind in STRENGTH_TYPES:
                await gym.import_garmin(session, user_id=user_id, since=day)
    except Exception as exc:  # noqa: BLE001 - what is already held still shows
        log.error("activity.fetch_failed", error=f"{type(exc).__name__}: {exc}")
        await session.rollback()
        return ActivityFetch(state="failed")
    return ActivityFetch(state="fetched" if outcome.ok else "failed")
