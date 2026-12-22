"""Garmin's per-activity pages, turned into laps and a trace."""

from __future__ import annotations

from typing import Any

import pytest

from vitals.normalize import trace


def splits(*laps: tuple[float, float]) -> dict[str, Any]:
    """`activity_splits`, from (metres, seconds) pairs."""
    return {
        "activityId": 1,
        "lapDTOs": [
            {
                "lapIndex": n,
                "distance": metres,
                "duration": seconds,
                "averageSpeed": metres / seconds,
                "averageHR": 140 + n,
            }
            for n, (metres, seconds) in enumerate(laps, start=1)
        ],
        "eventDTOs": [],
    }


def details(*, minutes: int, mps: float = 3.0) -> dict[str, Any]:
    """`activity_details` for a steady run north-east, one reading a second."""
    keys = [
        "directSpeed",
        "directHeartRate",
        "sumElapsedDuration",
        "directElevation",
        "sumDistance",
    ]
    return {
        "activityId": 1,
        "metricDescriptors": [{"metricsIndex": i, "key": key} for i, key in enumerate(keys)],
        "activityDetailMetrics": [
            {"metrics": [mps, 120 + second / 60, float(second), 10.0, second * mps]}
            for second in range(minutes * 60)
        ],
        "geoPolylineDTO": {
            "polyline": [{"lat": 1.30 + n / 1000, "lon": 103.9 + n / 1000} for n in range(20)]
        },
    }


def test_a_long_recording_is_thinned_without_losing_its_ends() -> None:
    samples = trace.trace(details(minutes=60), points=100)
    assert len(samples) == 100
    assert samples[0].distance_m == pytest.approx(3 * 17.5)
    assert samples[-1].elapsed_s == pytest.approx(3600 - 18.5)
    assert all(s.speed_mps == 3.0 for s in samples)
    assert samples[0].power_w is None


def test_a_short_one_is_kept_whole_and_gaps_stay_gaps() -> None:
    page = details(minutes=1)
    page["activityDetailMetrics"][3]["metrics"][1] = None
    samples = trace.trace(page)
    assert len(samples) == 60
    assert samples[3].heart_rate is None and samples[3].distance_m == 9


def test_laps_without_a_time_are_left_out() -> None:
    page = splits((1000, 300), (1000, 280))
    page["lapDTOs"].append({"distance": 5})
    assert [lap.duration_s for lap in trace.laps(page)] == [300, 280]


@pytest.mark.parametrize("page", [None, [], {}, {"lapDTOs": None}, {"activityDetailMetrics": [1]}])
def test_a_page_in_another_shape_gives_nothing(page: Any) -> None:
    assert trace.laps(page) == [] and trace.trace(page) == []
    assert trace.track(page) == ([], []) and trace.cadence(page) is None


def test_cadence_is_named_for_the_sport() -> None:
    assert trace.cadence({"summaryDTO": {"averageRunCadence": 171.6}}) == (171.6, "steps/min")
    assert trace.cadence({"summaryDTO": {"averageBikeCadence": 84}}) == (84, "rpm")
