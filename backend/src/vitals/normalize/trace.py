"""One activity's laps, trace and track, read from bronze when somebody opens it.

There is no silver table for these. They are looked at one activity at a time, a year of
them would be hundreds of thousands of rows, and the payload is one indexed read away.

Everything here takes a payload and gives back plain numbers in SI units. A payload in a
shape this does not know gives back nothing, and the caller says so in the log.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, fields
from typing import Any

# Enough for a phone's width; each point is the mean of the readings it stands for.
TRACE_POINTS = 160


@dataclass(frozen=True, slots=True)
class Lap:
    distance_m: float | None
    duration_s: float
    avg_speed_mps: float | None
    avg_hr: float | None


@dataclass(frozen=True, slots=True)
class Sample:
    elapsed_s: float | None = None
    distance_m: float | None = None
    heart_rate: float | None = None
    speed_mps: float | None = None
    elevation_m: float | None = None
    power_w: float | None = None


# Garmin's name for each channel of `activity_details`.
CHANNELS = {
    "elapsed_s": ("sumElapsedDuration", "sumDuration"),
    "distance_m": ("sumDistance",),
    "heart_rate": ("directHeartRate",),
    "speed_mps": ("directSpeed",),
    "elevation_m": ("directElevation",),
    "power_w": ("directPower",),
}


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _dicts(payload: Any, key: str) -> list[dict[str, Any]]:
    items = payload.get(key) if isinstance(payload, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def laps(payload: Any) -> list[Lap]:
    """`activity_splits`: one lap per kilometre, or per press of the lap button."""
    found: list[Lap] = []
    for item in _dicts(payload, "lapDTOs"):
        duration = _num(item.get("duration"))
        if not duration:
            continue
        found.append(
            Lap(
                distance_m=_num(item.get("distance")) or None,
                duration_s=duration,
                avg_speed_mps=_num(item.get("averageSpeed")) or None,
                avg_hr=_num(item.get("averageHR")) or None,
            )
        )
    return found


def trace(payload: Any, *, points: int = TRACE_POINTS) -> list[Sample]:
    """`activity_details`: the recording, thinned to what a chart can show."""
    position = {
        descriptor.get("key"): index
        for descriptor in _dicts(payload, "metricDescriptors")
        if isinstance(index := descriptor.get("metricsIndex"), int)
    }
    where = {
        channel: next((position[name] for name in names if name in position), None)
        for channel, names in CHANNELS.items()
    }
    rows = [
        row["metrics"]
        for row in _dicts(payload, "activityDetailMetrics")
        if isinstance(row.get("metrics"), list)
    ]
    if not rows:
        return []

    def read(row: list[Any], channel: str) -> float | None:
        index = where[channel]
        return _num(row[index]) if index is not None and 0 <= index < len(row) else None

    channels = [field.name for field in fields(Sample)]
    return thin([Sample(**{c: read(row, c) for c in channels}) for row in rows], points=points)


def thin(readings: Sequence[Sample], *, points: int = TRACE_POINTS) -> list[Sample]:
    """At most `points` samples, each the mean of the readings it stands for."""
    channels = [field.name for field in fields(Sample)]
    size = max(1.0, len(readings) / points)
    samples: list[Sample] = []
    start = 0
    while start < len(readings):
        end = max(start + 1, round((len(samples) + 1) * size))
        bucket = readings[start:end]
        means: dict[str, float | None] = {}
        for channel in channels:
            values = [v for reading in bucket if (v := getattr(reading, channel)) is not None]
            means[channel] = sum(values) / len(values) if values else None
        samples.append(Sample(**means))
        start = end
    return samples


def track(payload: Any) -> tuple[list[float | None], list[float | None]]:
    """Latitudes and longitudes from `activity_details`, for `fit.route`."""
    line = payload.get("geoPolylineDTO") if isinstance(payload, dict) else None
    points = _dicts(line, "polyline")
    return [_num(p.get("lat")) for p in points], [_num(p.get("lon")) for p in points]


def cadence(payload: Any) -> tuple[float, str] | None:
    """Steps or turns a minute, from the `activity` page's summary."""
    summary = payload.get("summaryDTO") if isinstance(payload, dict) else None
    if not isinstance(summary, dict):
        return None
    for key, unit in (("averageRunCadence", "steps/min"), ("averageBikeCadence", "rpm")):
        value = _num(summary.get(key))
        if value:
            return value, unit
    return None
