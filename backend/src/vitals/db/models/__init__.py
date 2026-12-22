"""SQLAlchemy models.

Every model imported here so Alembic's autogenerate sees the full metadata.
"""

from vitals.db.base import Base
from vitals.db.models.activity import Activity
from vitals.db.models.activity_detail import ActivityDetail
from vitals.db.models.app_user import AppUser
from vitals.db.models.brief import SOURCE_MODEL, SOURCE_PYTHON, DailyBrief
from vitals.db.models.context import DayContext, DayNote
from vitals.db.models.credential import (
    GARMIN_LOGIN_ATTEMPTS,
    GARMIN_PASSWORD,
    GARMIN_PENDING_LOGIN,
    GARMIN_TOKENS,
    Credential,
)
from vitals.db.models.derived import DerivedDaily
from vitals.db.models.experiment import (
    ABANDONED,
    ANSWERED,
    INCONCLUSIVE,
    PROPOSED,
    RUNNING,
    Experiment,
)
from vitals.db.models.gym import GymSet, GymWorkout, UserGoal
from vitals.db.models.insight import Insight
from vitals.db.models.metric import MetricDaily, MetricSample
from vitals.db.models.raw_file import RawFile
from vitals.db.models.raw_payload import RawPayload
from vitals.db.models.response_profile import ResponseTrait
from vitals.db.models.score import ScoreContribution, ScorePillar, VitalsScore
from vitals.db.models.sleep import SleepSession
from vitals.db.models.source_connection import SourceConnection
from vitals.db.models.sync_run import SyncRun
from vitals.db.models.training import (
    ActivityZone,
    ExerciseSet,
    FetchMark,
    OneRepMax,
    PersonalRecord,
)

__all__ = [
    "ABANDONED",
    "ANSWERED",
    "GARMIN_LOGIN_ATTEMPTS",
    "GARMIN_PASSWORD",
    "GARMIN_PENDING_LOGIN",
    "GARMIN_TOKENS",
    "INCONCLUSIVE",
    "PROPOSED",
    "RUNNING",
    "SOURCE_MODEL",
    "SOURCE_PYTHON",
    "Activity",
    "ActivityDetail",
    "ActivityZone",
    "AppUser",
    "Base",
    "Credential",
    "DailyBrief",
    "DayContext",
    "DayNote",
    "DerivedDaily",
    "ExerciseSet",
    "Experiment",
    "FetchMark",
    "GymSet",
    "GymWorkout",
    "Insight",
    "MetricDaily",
    "MetricSample",
    "OneRepMax",
    "PersonalRecord",
    "RawFile",
    "RawPayload",
    "ResponseTrait",
    "ScoreContribution",
    "ScorePillar",
    "SleepSession",
    "SourceConnection",
    "SyncRun",
    "UserGoal",
    "VitalsScore",
]
