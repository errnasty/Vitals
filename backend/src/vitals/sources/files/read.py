"""Turning an uploaded file into one activity.

Three formats, one result. A FIT file carries the device's own totals and laps; a TCX
file carries laps; a GPX file is only a line of points with times, so everything else is
worked out from those.

The bytes come from a person's phone and are not trusted: the size is capped before
anything is unpacked, and a document that declares its own entities is refused.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from vitals.normalize import fit
from vitals.normalize.fit import Streams
from vitals.normalize.trace import Lap, Sample, thin
from vitals.sources.files.sports import on_foot, sport

MAX_BYTES = 25 * 1024 * 1024
EARTH_M = 6_371_000.0
# Slower than this is standing still while the GPS wanders.
MOVING_MPS = 0.5
# Speed between two fixes a second apart is mostly GPS error, so it is read across a few.
SPEED_WINDOW_S = 10
LONGEST = timedelta(days=7)


class Unreadable(ValueError):
    """Said to the person who chose the file."""


@dataclass(slots=True)
class Recording:
    """One activity, in SI units."""

    kind: str | None
    started_at: datetime
    duration_s: float
    name: str | None = None
    moving_s: float | None = None
    distance_m: float | None = None
    ascent_m: float | None = None
    descent_m: float | None = None
    max_speed_mps: float | None = None
    calories: float | None = None
    avg_hr: float | None = None
    max_hr: float | None = None
    avg_power: float | None = None
    max_power: float | None = None
    # Steps a minute on foot, turns a minute on a bike.
    cadence: float | None = None
    streams: Streams = field(default_factory=Streams)
    laps: list[Lap] = field(default_factory=list)

    def samples(self) -> list[Sample]:
        """The recording, thinned to what a chart can show."""
        s = self.streams
        return thin(
            [
                Sample(
                    elapsed_s=(stamp - self.started_at).total_seconds(),
                    distance_m=s.distance[i],
                    heart_rate=s.heart_rate[i],
                    speed_mps=s.speed[i],
                    elevation_m=s.altitude[i],
                    power_w=s.power[i],
                )
                for i, stamp in enumerate(s.timestamps)
            ]
        )


def read(blob: bytes) -> tuple[str, bytes, Recording]:
    """The file's format, its unpacked bytes, and the activity in it."""
    blob = _unpack(blob)
    if blob[8:12] == b".FIT":
        kind, recording = "fit", _fit(blob)
    else:
        root = _xml(blob)
        name = _local(root)
        if name == "gpx":
            kind, recording = "gpx", _gpx(root)
        elif name == "TrainingCenterDatabase":
            kind, recording = "tcx", _tcx(root)
        else:
            raise Unreadable("This isn't a FIT, GPX or TCX file.")
    check(recording)
    return kind, blob, recording


def check(recording: Recording) -> None:
    """Refuse what no activity can be."""
    if recording.started_at.tzinfo is None:
        recording.started_at = recording.started_at.replace(tzinfo=UTC)
    if not datetime(1990, 1, 1, tzinfo=UTC) < recording.started_at < _tomorrow():
        raise Unreadable("The date in this file can't be right.")
    if not 0 < recording.duration_s <= LONGEST.total_seconds():
        raise Unreadable("This file doesn't say how long the activity took.")


def _tomorrow() -> datetime:
    return datetime.now(UTC) + timedelta(days=1)


def _unpack(blob: bytes) -> bytes:
    if blob[:2] == b"\x1f\x8b":
        try:
            unpacker = zlib.decompressobj(wbits=31)
            blob = unpacker.decompress(blob, MAX_BYTES + 1)
        except zlib.error as exc:
            raise Unreadable("This file is damaged.") from exc
    if len(blob) > MAX_BYTES:
        raise Unreadable("This file is too big. The limit is 25 MB.")
    return blob


# ── FIT ─────────────────────────────────────────────────────────────────────────


def _fit(blob: bytes) -> Recording:
    streams, sessions, laps = Streams(), [], []
    try:
        for frame in fit.messages(blob):
            if frame.name == "record":
                fit.add_record(streams, frame)
            elif frame.name == "session":
                sessions.append(frame)
            elif frame.name == "lap":
                laps.append(frame)
    except fit.UnreadableFit as exc:
        raise Unreadable("This FIT file is damaged.") from exc

    # One file can hold several sports back to back, a triathlon for one.
    first = sessions[0] if sessions else None

    def word(name: str) -> Any:
        return first.get_value(name) if first is not None and first.has_field(name) else None

    kind = sport(word("sub_sport"), word("sport")) if len(sessions) < 2 else "multi_sport"
    begun = word("start_time")
    if not isinstance(begun, datetime):
        begun = streams.timestamps[0] if streams.timestamps else None
    if begun is None:
        raise Unreadable("This FIT file has no activity in it.")

    def total(*names: str) -> float | None:
        found = [v for s in sessions if (v := fit.value(s, *names)) is not None]
        return sum(found) if found else None

    def most(*names: str) -> float | None:
        return max((v for s in sessions if (v := fit.value(s, *names)) is not None), default=None)

    worked = _from_streams(kind, begun, streams)
    return Recording(
        kind=kind,
        started_at=begun,
        duration_s=total("total_timer_time", "total_elapsed_time") or worked.duration_s,
        moving_s=total("total_moving_time") or worked.moving_s,
        distance_m=total("total_distance") or worked.distance_m,
        ascent_m=total("total_ascent") or worked.ascent_m,
        descent_m=total("total_descent") or worked.descent_m,
        max_speed_mps=most("enhanced_max_speed", "max_speed") or worked.max_speed_mps,
        calories=total("total_calories"),
        avg_hr=most("avg_heart_rate") if len(sessions) == 1 else worked.avg_hr,
        max_hr=most("max_heart_rate") or worked.max_hr,
        avg_power=most("avg_power") if len(sessions) == 1 else worked.avg_power,
        max_power=most("max_power") or worked.max_power,
        cadence=worked.cadence,
        streams=streams,
        laps=[lap for frame in laps if (lap := _fit_lap(frame))] if len(laps) > 1 else worked.laps,
    )


def _fit_lap(frame: Any) -> Lap | None:
    seconds = fit.value(frame, "total_timer_time", "total_elapsed_time")
    if not seconds:
        return None
    metres = fit.value(frame, "total_distance") or None
    return Lap(metres, seconds, metres / seconds if metres else None, _hr(frame))


def _hr(frame: Any) -> float | None:
    return fit.value(frame, "avg_heart_rate") or None


# ── GPX and TCX ─────────────────────────────────────────────────────────────────


def _xml(blob: bytes) -> ET.Element:
    # Strava's TCX files begin with spaces, which XML does not allow.
    blob = blob.lstrip()
    # A document that defines its own entities can unfold into gigabytes. No recording
    # does. The zero byte is UTF-16, which would hide one from this check.
    if b"\0" in blob or b"<!DOCTYPE" in blob or b"<!ENTITY" in blob:
        raise Unreadable("This isn't a FIT, GPX or TCX file.")
    try:
        return ET.fromstring(blob)
    except ET.ParseError as exc:
        raise Unreadable("This isn't a FIT, GPX or TCX file.") from exc


def _local(element: ET.Element) -> str:
    return element.tag.rpartition("}")[2]


def _child(element: ET.Element, path: str) -> str | None:
    """Text at a path of local names, whatever namespace each is in."""
    found = element.find("/".join(f"{{*}}{part}" for part in path.split("/")))
    return found.text.strip() if found is not None and found.text else None


def _number(text: str | None) -> float | None:
    try:
        value = float(text) if text else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) else None


def _time(text: str | None) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
    if stamp is None:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _gpx(root: ET.Element) -> Recording:
    streams = Streams()
    for point in root.iterfind(".//{*}trkpt"):
        stamp = _time(_child(point, "time"))
        if stamp is None:
            continue
        extra = {_local(e): e.text for e in point.iterfind("{*}extensions//*")}
        streams.timestamps.append(stamp)
        streams.latitude.append(_number(point.get("lat")))
        streams.longitude.append(_number(point.get("lon")))
        streams.altitude.append(_number(_child(point, "ele")))
        streams.heart_rate.append(_number(extra.get("hr")) or None)
        streams.cadence.append(_number(extra.get("cad")))
        streams.power.append(_number(extra.get("power") or extra.get("PowerInWatts")))
        streams.distance.append(None)
        streams.speed.append(None)
    if len(streams) < 2:
        raise Unreadable("This GPX file has no times in it, so it may be a planned route.")
    track = root.find("{*}trk")
    kind = sport(_child(track, "type")) if track is not None else None
    found = _from_streams(kind, streams.timestamps[0], streams)
    found.name = _child(track, "name") if track is not None else None
    return found


def _tcx(root: ET.Element) -> Recording:
    activity = root.find(".//{*}Activity")
    if activity is None:
        raise Unreadable("This TCX file has no activity in it.")
    streams = Streams()
    laps: list[Lap] = []
    calories = seconds = metres = 0.0
    for lap in activity.iterfind("{*}Lap"):
        took = _number(_child(lap, "TotalTimeSeconds")) or 0.0
        far = _number(_child(lap, "DistanceMeters")) or 0.0
        seconds, metres = seconds + took, metres + far
        calories += _number(_child(lap, "Calories")) or 0.0
        if took:
            heart = _number(_child(lap, "AverageHeartRateBpm/Value")) or None
            laps.append(Lap(far or None, took, far / took if far else None, heart))
        for point in lap.iterfind("{*}Track/{*}Trackpoint"):
            stamp = _time(_child(point, "Time"))
            if stamp is None:
                continue
            extra = {_local(e): e.text for e in point.iterfind("{*}Extensions//*")}
            streams.timestamps.append(stamp)
            streams.latitude.append(_number(_child(point, "Position/LatitudeDegrees")))
            streams.longitude.append(_number(_child(point, "Position/LongitudeDegrees")))
            streams.altitude.append(_number(_child(point, "AltitudeMeters")))
            streams.distance.append(_number(_child(point, "DistanceMeters")))
            streams.heart_rate.append(_number(_child(point, "HeartRateBpm/Value")) or None)
            streams.cadence.append(_number(_child(point, "Cadence") or extra.get("RunCadence")))
            streams.speed.append(_number(extra.get("Speed")))
            streams.power.append(_number(extra.get("Watts")))

    begun = streams.timestamps[0] if streams.timestamps else _time(_child(activity, "Id"))
    if begun is None:
        raise Unreadable("This TCX file has no times in it.")
    found = _from_streams(sport(activity.get("Sport")), begun, streams)
    found.name = _child(activity, "Notes")
    found.duration_s = seconds or found.duration_s
    found.distance_m = metres or found.distance_m
    found.calories = calories or None
    if len(laps) > 1:
        found.laps = laps
    return found


# ── what the points themselves say ──────────────────────────────────────────────


def _present(values: Sequence[float | None]) -> list[float]:
    return [v for v in values if v is not None]


def _from_streams(kind: str | None, begun: datetime, streams: Streams) -> Recording:
    _fill_distance(streams)
    _fill_speed(streams)
    up, down = fit.climb(streams.altitude)
    heart, power = _present(streams.heart_rate), _present(streams.power)
    turning = [v for v in _present(streams.cadence) if v > 0]
    cadence = sum(turning) / len(turning) if turning else None
    if cadence and on_foot(kind) and cadence < 120:
        # Watches count one foot.
        cadence *= 2
    covered = _present(streams.distance)
    stamps = streams.timestamps
    return Recording(
        kind=kind,
        started_at=begun,
        duration_s=(stamps[-1] - begun).total_seconds() if stamps else 0.0,
        moving_s=_moving(streams),
        distance_m=max(covered) if covered and max(covered) > 0 else None,
        ascent_m=up,
        descent_m=down,
        max_speed_mps=max(_present(streams.speed), default=None),
        avg_hr=sum(heart) / len(heart) if heart else None,
        max_hr=max(heart, default=None),
        avg_power=sum(power) / len(power) if any(power) else None,
        max_power=max(power) if any(power) else None,
        cadence=cadence,
        streams=streams,
        laps=_splits(kind, streams),
    )


def _apart(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Metres between two points, along the ground."""
    a, b = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((b - a) / 2) ** 2
        + math.cos(a) * math.cos(b) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_M * math.asin(math.sqrt(min(1.0, h)))


def _fill_distance(streams: Streams) -> None:
    if _present(streams.distance):
        return
    total = 0.0
    last: tuple[float, float] | None = None
    for i, (lat, lon) in enumerate(zip(streams.latitude, streams.longitude, strict=True)):
        if lat is None or lon is None:
            continue
        if last is not None:
            total += _apart(*last, lat, lon)
        last = (lat, lon)
        streams.distance[i] = total


def _fill_speed(streams: Streams) -> None:
    if _present(streams.speed):
        return
    behind = 0
    for i, stamp in enumerate(streams.timestamps):
        while (stamp - streams.timestamps[behind]).total_seconds() > SPEED_WINDOW_S:
            behind += 1
        # After a pause the window holds one point; the step across the gap still counts.
        j = behind if behind < i else max(0, i - 1)
        here, there = streams.distance[i], streams.distance[j]
        took = (stamp - streams.timestamps[j]).total_seconds()
        if here is not None and there is not None and took > 0:
            streams.speed[i] = max(0.0, here - there) / took


def _moving(streams: Streams) -> float | None:
    """Seconds spent going somewhere."""
    if not _present(streams.distance):
        return None
    total = 0.0
    stamps, distance = streams.timestamps, streams.distance
    for i in range(1, len(stamps)):
        here, there = distance[i], distance[i - 1]
        took = (stamps[i] - stamps[i - 1]).total_seconds()
        speed = streams.speed[i]
        if here is None or there is None or took <= 0:
            continue
        # Between close points the smoothed speed is the better judge of the two.
        going = speed if speed is not None and took <= SPEED_WINDOW_S else (here - there) / took
        if going >= MOVING_MPS:
            total += took
    return total or None


def _splits(kind: str | None, streams: Streams) -> list[Lap]:
    """A lap a kilometre on foot, or five on a bike, for a file with none of its own."""
    if on_foot(kind):
        every = 1000.0
    elif kind and ("cycling" in kind or "bik" in kind or "ride" in kind):
        every = 5000.0
    else:
        return []
    laps: list[Lap] = []
    began, from_m = 0, 0.0
    distance, stamps = streams.distance, streams.timestamps
    for i, here in enumerate(distance):
        last = i == len(distance) - 1
        if here is None or (here - from_m < every and not last):
            continue
        took = (stamps[i] - stamps[began]).total_seconds()
        far = here - from_m
        if took > 0 and far > 50:
            heart = _present(streams.heart_rate[began : i + 1])
            laps.append(Lap(far, took, far / took, sum(heart) / len(heart) if heart else None))
        began, from_m = i, here
    return laps
