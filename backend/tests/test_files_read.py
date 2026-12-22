"""Files from strangers' watches: read when they can be, refused in words when not."""

from __future__ import annotations

import gzip
import math
from datetime import UTC, date, datetime, timedelta

import pytest

from tests.fit_fixture import build
from vitals.analytics import pace
from vitals.sources.files import read as reader
from vitals.sources.files.read import Unreadable, read
from vitals.sources.files.sports import settle, sport

START = datetime(2026, 11, 2, 22, 0, tzinfo=UTC)
# A step north each second at 3⅓ m/s, which is five minutes a kilometre.
STEP = (10 / 3) / 6_371_000 * 180 / math.pi


def gpx(seconds: int = 1800, *, kind: str | None = "running", heart: int | None = 150) -> bytes:
    extra = (
        f"<extensions><x:TrackPointExtension><x:hr>{heart}</x:hr><x:cad>85</x:cad>"
        "</x:TrackPointExtension></extensions>"
        if heart
        else ""
    )
    points = "".join(
        f'<trkpt lat="{1.3 + i * STEP:.8f}" lon="103.8"><ele>10</ele>'
        f"<time>{START + timedelta(seconds=i):%Y-%m-%dT%H:%M:%SZ}</time>{extra}</trkpt>"
        for i in range(seconds + 1)
    )
    said = f"<type>{kind}</type>" if kind else ""
    return (
        '<?xml version="1.0"?><gpx xmlns="http://www.topografix.com/GPX/1/1" xmlns:x="u:x">'
        f"<trk><name>Morning Run</name>{said}<trkseg>{points}</trkseg></trk></gpx>"
    ).encode()


TCX = f"""   <?xml version="1.0"?>
<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">
<Activities><Activity Sport="Biking"><Id>{START:%Y-%m-%dT%H:%M:%SZ}</Id>
{
    "".join(
        f'''<Lap StartTime="x"><TotalTimeSeconds>600</TotalTimeSeconds>
<DistanceMeters>5000</DistanceMeters><Calories>90</Calories>
<AverageHeartRateBpm><Value>{hr}</Value></AverageHeartRateBpm><Track><Trackpoint>
<Time>{START + timedelta(minutes=10 * n):%Y-%m-%dT%H:%M:%SZ}</Time>
<DistanceMeters>{5000 * n}</DistanceMeters><HeartRateBpm><Value>{hr}</Value></HeartRateBpm>
</Trackpoint><Trackpoint>
<Time>{START + timedelta(minutes=10 * n + 9):%Y-%m-%dT%H:%M:%SZ}</Time>
<DistanceMeters>{5000 * n + 4500}</DistanceMeters><HeartRateBpm><Value>{hr}</Value></HeartRateBpm>
</Trackpoint></Track></Lap>'''
        for n, hr in enumerate((130, 150))
    )
}
</Activity></Activities></TrainingCenterDatabase>""".encode()


def test_a_gpx_track_gives_distance_pace_and_kilometres() -> None:
    kind, _, run = read(gpx())
    assert (kind, run.kind, run.name) == ("gpx", "running", "Morning Run")
    assert run.started_at == START and run.duration_s == 1800
    assert run.distance_m == pytest.approx(6000, rel=0.001)
    assert run.moving_s == pytest.approx(1800, abs=2)
    assert (run.avg_hr, run.max_hr) == (150, 150)
    # The file counts one foot.
    assert run.cadence == 170
    assert [lap.duration_s for lap in run.laps[:5]] == pytest.approx([300] * 5, abs=1)
    samples = run.samples()
    assert len(samples) == 160 and samples[80].heart_rate == 150


def test_standing_still_is_not_moving() -> None:
    whole = gpx(600).decode()
    paused = whole.replace(
        "</trkseg>",
        f'<trkpt lat="{1.3 + 600 * STEP:.8f}" lon="103.8"><time>'
        f"{START + timedelta(seconds=1200):%Y-%m-%dT%H:%M:%SZ}</time></trkpt></trkseg>",
    )
    _, _, run = read(paused.encode())
    assert run.duration_s == 1200
    assert run.moving_s == pytest.approx(600, abs=12)


def test_a_phone_recording_without_a_heart_rate_or_a_sport_is_still_read() -> None:
    _, _, run = read(gpx(kind=None, heart=None))
    assert run.kind is None and run.avg_hr is None and run.cadence is None
    assert run.distance_m == pytest.approx(6000, rel=0.001)


def test_a_tcx_file_keeps_its_own_totals_and_laps() -> None:
    kind, _, ride = read(TCX)
    assert (kind, ride.kind) == ("tcx", "cycling")
    assert (ride.duration_s, ride.distance_m, ride.calories) == (1200, 10000, 180)
    assert [lap.avg_hr for lap in ride.laps] == [130, 150]


def test_a_compressed_fit_file_is_read_like_a_plain_one() -> None:
    points = [
        {"lat": 1.3 + i * STEP, "lon": 103.8, "alt": 20, "hr": 140, "cad": 80, "dist": i * 3,
         "speed": 3, "power": 0}
        for i in range(120)
    ]  # fmt: skip
    kind, blob, run = read(gzip.compress(build(points)))
    assert kind == "fit" and blob[8:12] == b".FIT"
    assert run.started_at == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
    assert run.duration_s == 119 and run.distance_m == 357 and run.avg_hr == 140
    assert run.avg_power is None


POINT = {"lat": 1, "lon": 1, "alt": 1, "hr": 9, "cad": 9, "dist": 1, "speed": 1, "power": 1}
TRUNCATED = build([POINT])[:90]


@pytest.mark.parametrize(
    "blob",
    [
        b"",
        b"hello",
        b"<html></html>",
        b"\x1f\x8bnot gzip",
        TRUNCATED,
        b'<!DOCTYPE gpx [<!ENTITY a "b">]><gpx>&a;</gpx>',
        '<!DOCTYPE gpx [<!ENTITY a "b">]><gpx>&a;</gpx>'.encode("utf-16"),
        b'<gpx><trk><trkseg><trkpt lat="1" lon="2"/><trkpt lat="1" lon="3"/></trkseg></trk></gpx>',
        gpx().replace(b"2026-", b"2091-"),
    ],
)
def test_what_is_not_a_recording_is_refused(blob: bytes) -> None:
    with pytest.raises(Unreadable):
        read(blob)


def test_a_small_file_cannot_unpack_into_a_huge_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reader, "MAX_BYTES", 1000)
    with pytest.raises(Unreadable, match="too big"):
        read(gzip.compress(b"0" * 1_000_000))


def test_every_source_ends_up_with_the_same_name_for_a_sport() -> None:
    assert [sport(n) for n in ("Run", "running", "Biking", "Weight Training", "TrailRun")] == [
        "running",
        "running",
        "cycling",
        "strength_training",
        "trail_running",
    ]
    assert sport("generic", None, "Kitesurf") == "kitesurf"
    assert sport("Other") is None


def test_strava_can_correct_a_sport_but_not_blur_it() -> None:
    assert settle("Hike", "running", None) == "hiking"
    assert settle("Run", "trail_running", None) == "trail_running"
    # A translated export says nothing this knows, so the file is believed.
    assert settle("Laufen", "running", None) == "running"
    assert settle(None, None, "running") == "running"


# ── fitness from speed ──────────────────────────────────────────────────────────


def _run(day: int, metres: float, seconds: float, hr: float | None = None) -> pace.Run:
    return pace.Run(date(2026, 1, 1) + timedelta(days=day), metres, seconds, hr)


def test_a_race_gives_the_published_vo2max() -> None:
    # Daniels' tables put 20:00 for 5 km at 49.8 and 50:00 for 10 km at 40.
    assert pace.by_pace(_run(0, 5000, 1200)) == pytest.approx(49.8, abs=0.2)
    assert pace.by_pace(_run(0, 10000, 3000)) == pytest.approx(40.0, abs=0.4)


def test_heart_rate_sees_through_an_easy_run() -> None:
    easy = _run(0, 8000, 2880, hr=135)
    by_pace, by_heart = pace.by_pace(easy), pace.by_heart(easy, 190)
    assert by_pace is not None and by_heart is not None and by_heart > by_pace + 5
    # Too gentle for the line between the two to hold.
    assert pace.by_heart(_run(0, 8000, 2880, hr=95), 190) is None


def test_an_estimate_stands_for_six_weeks_and_then_lapses() -> None:
    fast, slow = _run(0, 5000, 1200), _run(30, 5000, 1700)
    later = _run(60, 5000, 1700)
    found = pace.vo2max([later, slow, fast], None)
    assert found[fast.day] == found[slow.day]
    assert found[later.day] < found[fast.day] - 10


def test_what_is_not_a_run_says_nothing() -> None:
    assert pace.vo2max([_run(0, 800, 200), _run(1, 5000, 100)], 190) == {}
