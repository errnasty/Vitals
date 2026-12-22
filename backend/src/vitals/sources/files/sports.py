"""One name per sport, whatever the file calls it.

Garmin's type keys are the names the rest of the app knows, so every other spelling is
turned into one of those. A sport not listed keeps its own name, tidied.
"""

from __future__ import annotations

import re

_NAMES = {
    "running": "run running jog jogging streetrunning 9",
    "trail_running": "trailrun trailrunning trail",
    "treadmill_running": "treadmill treadmillrunning indoorrunning virtualrun",
    "track_running": "track trackrunning",
    "cycling": "ride cycling biking bike road 1",
    "mountain_biking": "mountainbikeride mountainbiking mountain",
    "gravel_cycling": "gravelride gravelcycling",
    "e_bike_fitness": "ebikeride emountainbikeride ebiking ebikefitness",
    "indoor_cycling": "indoorcycling spin spinning",
    "virtual_ride": "virtualride virtualactivity",
    "walking": "walk walking casualwalking speedwalking",
    "hiking": "hike hiking",
    "lap_swimming": "swim swimming lapswimming",
    "open_water_swimming": "openwater openwaterswimming",
    "strength_training": "weighttraining strengthtraining strength weights",
    "hiit": "highintensityintervaltraining hiit crossfit",
    "indoor_cardio": "workout training cardiotraining cardio fitnessequipment",
    "yoga": "yoga",
    "pilates": "pilates",
    "elliptical": "elliptical",
    "stair_climbing": "stairstepper stairclimbing",
    "rowing": "rowing row",
    "indoor_rowing": "indoorrowing virtualrow",
    "rock_climbing": "rockclimb rockclimbing climbing",
    "tennis": "tennis",
    "badminton": "badminton",
    "soccer": "soccer football",
    "basketball": "basketball",
}
_KEYS = {name: key for key, names in _NAMES.items() for name in names.split()}
# Words files use for "no idea".
_NOTHING = {"", "other", "generic", "all", "invalid", "default", "unknown"}


def known(name: object) -> str | None:
    """Garmin's key for this sport, or None for a word that isn't in the list."""
    return _KEYS.get(re.sub(r"[^a-z0-9]", "", str(name or "").lower()))


def sport(*names: object) -> str | None:
    """The first of several names that says what this was."""
    for name in names:
        plain = re.sub(r"[^a-z0-9]", "", str(name or "").lower())
        if plain in _NOTHING:
            continue
        if plain in _KEYS:
            return _KEYS[plain]
        slug = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")[:48]
        if re.search(r"[a-z]", slug):
            return slug
    return None


def settle(said: str | None, recorded: str | None, guess: str | None) -> str | None:
    """Which sport it was, from what Strava says, what the file says, and a fallback.

    Someone may have corrected Strava, so it goes first, unless the file says the same
    thing in more detail: a trail run is still a run.
    """
    told = known(said)
    if told and told not in (recorded or ""):
        return told
    return recorded or told or sport(said) or sport(guess)


def on_foot(kind: str | None) -> bool:
    return any(word in (kind or "") for word in ("run", "walk", "hik", "ruck"))
