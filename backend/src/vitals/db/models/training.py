"""Strength sets, heart-rate zones, records — and what has been asked for.

`ExerciseSet`, `ActivityZone`, `PersonalRecord` and `OneRepMax` are silver: projections
of bronze payloads, rebuilt at any time by `vitals normalize`.

`FetchMark` is not. Bronze only holds answers that contained something, so a day Garmin
had nothing for and a day nobody ever asked about look identical there. A mark records
the question: this endpoint, this day (or this activity), and what came back.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from vitals.db.base import Base

MARK_DATA = "data"
MARK_EMPTY = "empty"
MARK_ERROR = "error"


def _id() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)


def _owner() -> Mapped[uuid.UUID]:
    return mapped_column(
        Uuid(as_uuid=True), ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )


def _payload() -> Mapped[uuid.UUID | None]:
    return mapped_column(
        Uuid(as_uuid=True), ForeignKey("raw_payload.id", ondelete="SET NULL"), nullable=True
    )


class FetchMark(Base):
    __tablename__ = "fetch_mark"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(64), nullable=False)
    # Exactly one of these is set: a day for daily data, an id for activity detail.
    calendar_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    entity_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # Consecutive failures. A day Garmin keeps refusing is given up on, not hammered.
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "source",
            "endpoint",
            "calendar_date",
            "entity_key",
            name="uq_fetch_mark_question",
            postgresql_nulls_not_distinct=True,
        ),
    )


class ExerciseSet(Base):
    """One set of one exercise, as the watch recorded it."""

    __tablename__ = "exercise_set"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    activity_external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    # Garmin's own vocabulary: category 'BENCH_PRESS', name 'BARBELL_BENCH_PRESS'.
    # Both are null when the watch could not tell what the movement was.
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exercise: Mapped[str | None] = mapped_column(String(96), nullable=True)
    reps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw_payload_id: Mapped[uuid.UUID | None] = _payload()

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "source",
            "activity_external_id",
            "position",
            name="uq_exercise_set_position",
        ),
    )


class ActivityZone(Base):
    """Time spent in one heart-rate zone during one activity."""

    __tablename__ = "activity_zone"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    activity_external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    zone: Mapped[int] = mapped_column(Integer, nullable=False)
    seconds: Mapped[float] = mapped_column(Float, nullable=False)
    low_bpm: Mapped[float | None] = mapped_column(Float, nullable=True)
    raw_payload_id: Mapped[uuid.UUID | None] = _payload()

    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "activity_external_id", "zone", name="uq_activity_zone"
        ),
    )


class PersonalRecord(Base):
    __tablename__ = "personal_record"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    type_id: Mapped[int] = mapped_column(Integer, nullable=False)
    # Null for a record type this app has no name for; the number is still kept.
    label: Mapped[str | None] = mapped_column(String(96), nullable=True)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(16), nullable=True)
    activity_type: Mapped[str | None] = mapped_column(String(48), nullable=True)
    activity_external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    achieved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw_payload_id: Mapped[uuid.UUID | None] = _payload()

    __table_args__ = (
        UniqueConstraint("user_id", "source", "external_id", name="uq_personal_record_external"),
    )


class OneRepMax(Base):
    """An estimated one-rep maximum for one exercise on one day."""

    __tablename__ = "one_rep_max"

    id: Mapped[uuid.UUID] = _id()
    user_id: Mapped[uuid.UUID] = _owner()
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    exercise: Mapped[str] = mapped_column(String(96), nullable=False)
    calendar_date: Mapped[date] = mapped_column(Date, nullable=False)
    value_kg: Mapped[float] = mapped_column(Float, nullable=False)
    raw_payload_id: Mapped[uuid.UUID | None] = _payload()

    __table_args__ = (
        UniqueConstraint(
            "user_id", "source", "exercise", "calendar_date", name="uq_one_rep_max_day"
        ),
        Index("ix_one_rep_max_user_date", "user_id", "calendar_date"),
    )
