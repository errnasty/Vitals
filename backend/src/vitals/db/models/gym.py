"""What someone lifted, and what they are aiming at. Entered or corrected by a person.

Unlike silver, none of this can be rebuilt. `exercise_set` is the watch's opinion of a
session; `gym_set` is the owner's record of it, seeded from that opinion and then theirs.
A recompute may never touch these tables, and an export has to carry them.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from vitals.db.base import Base

FROM_GARMIN = "garmin"
FROM_PERSON = "manual"


class GymWorkout(Base):
    __tablename__ = "gym_workout"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    # The day it belongs to, in the owner's timezone.
    performed_on: Mapped[date] = mapped_column(Date, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # The Garmin activity this is, once known. A workout logged by hand gains one when
    # the watch catches up.
    activity_external_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Saved by a person. From that moment Garmin may no longer change the sets.
    reviewed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # Deleted from the log. The row stays, or the next sync would bring it back.
    hidden: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    sets: Mapped[list[GymSet]] = relationship(
        order_by="GymSet.position", cascade="all, delete-orphan", lazy="selectin"
    )

    __table_args__ = (
        UniqueConstraint("user_id", "activity_external_id", name="uq_gym_workout_activity"),
        Index("ix_gym_workout_user_day", "user_id", "performed_on"),
    )


class GymSet(Base):
    __tablename__ = "gym_set"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workout_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("gym_workout.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    exercise: Mapped[str | None] = mapped_column(String(96), nullable=True)
    reps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    weight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default=FROM_PERSON)

    __table_args__ = (
        UniqueConstraint("workout_id", "position", name="uq_gym_set_position"),
        Index("ix_gym_set_user", "user_id"),
    )


class UserGoal(Base):
    """One row per person: the race they are training for, and what they weigh."""

    __tablename__ = "user_goal"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True
    )
    # '5k', '10k', 'half' or 'marathon': the four distances Garmin predicts.
    race_distance: Mapped[str | None] = mapped_column(String(16), nullable=True)
    race_target_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    race_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Typed in by people without a scale that reports to Garmin.
    bodyweight_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    bodyweight_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
