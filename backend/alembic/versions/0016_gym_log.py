"""the gym log, goals, and when Garmin was last asked on demand

`gym_workout`, `gym_set` and `user_goal` hold what people typed. They cannot be rebuilt
from bronze, so dropping them loses data.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-22 14:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _time(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "gym_workout",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("performed_on", sa.Date(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=True),
        sa.Column("activity_external_id", sa.String(length=64), nullable=True),
        sa.Column("reviewed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("hidden", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        _time("created_at"),
        _time("updated_at"),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "activity_external_id", name="uq_gym_workout_activity"),
    )
    op.create_index("ix_gym_workout_user_day", "gym_workout", ["user_id", "performed_on"])
    op.create_table(
        "gym_set",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workout_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=True),
        sa.Column("exercise", sa.String(length=96), nullable=True),
        sa.Column("reps", sa.Integer(), nullable=True),
        sa.Column("weight_kg", sa.Float(), nullable=True),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(["workout_id"], ["gym_workout.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workout_id", "position", name="uq_gym_set_position"),
    )
    op.create_index("ix_gym_set_user", "gym_set", ["user_id"])
    op.create_table(
        "user_goal",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("race_distance", sa.String(length=16), nullable=True),
        sa.Column("race_target_s", sa.Integer(), nullable=True),
        sa.Column("race_date", sa.Date(), nullable=True),
        sa.Column("bodyweight_kg", sa.Float(), nullable=True),
        sa.Column("bodyweight_on", sa.Date(), nullable=True),
        _time("updated_at"),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.add_column(
        "source_connection", sa.Column("on_demand_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("source_connection", "on_demand_at")
    op.drop_table("user_goal")
    op.drop_table("gym_set")
    op.drop_table("gym_workout")
