"""strength sets, zones, records, one-rep maxes, and what has been asked for

`exercise_set`, `activity_zone`, `personal_record` and `one_rep_max` are silver and can be
dropped and rebuilt. `fetch_mark` remembers which questions Garmin answered with nothing,
which is what lets a coverage report tell an empty day from a forgotten one.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-22 10:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _base() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
    ]


def _keys(*, payload: bool = True) -> list[sa.schema.SchemaItem]:
    keys: list[sa.schema.SchemaItem] = [
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    ]
    if payload:
        keys.append(
            sa.ForeignKeyConstraint(["raw_payload_id"], ["raw_payload.id"], ondelete="SET NULL")
        )
    return keys


def upgrade() -> None:
    op.create_table(
        "fetch_mark",
        *_base(),
        sa.Column("endpoint", sa.String(length=64), nullable=False),
        sa.Column("calendar_date", sa.Date(), nullable=True),
        sa.Column("entity_key", sa.String(length=64), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("failures", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        *_keys(payload=False),
        sa.UniqueConstraint(
            "user_id",
            "source",
            "endpoint",
            "calendar_date",
            "entity_key",
            name="uq_fetch_mark_question",
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_table(
        "exercise_set",
        *_base(),
        sa.Column("activity_external_id", sa.String(length=64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=True),
        sa.Column("exercise", sa.String(length=96), nullable=True),
        sa.Column("reps", sa.Integer(), nullable=True),
        sa.Column("weight_kg", sa.Float(), nullable=True),
        sa.Column("duration_s", sa.Float(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("raw_payload_id", sa.Uuid(), nullable=True),
        *_keys(),
        sa.UniqueConstraint(
            "user_id",
            "source",
            "activity_external_id",
            "position",
            name="uq_exercise_set_position",
        ),
    )
    op.create_table(
        "activity_zone",
        *_base(),
        sa.Column("activity_external_id", sa.String(length=64), nullable=False),
        sa.Column("zone", sa.Integer(), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("low_bpm", sa.Float(), nullable=True),
        sa.Column("raw_payload_id", sa.Uuid(), nullable=True),
        *_keys(),
        sa.UniqueConstraint(
            "user_id", "source", "activity_external_id", "zone", name="uq_activity_zone"
        ),
    )
    op.create_table(
        "personal_record",
        *_base(),
        sa.Column("external_id", sa.String(length=64), nullable=False),
        sa.Column("type_id", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(length=96), nullable=True),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("unit", sa.String(length=16), nullable=True),
        sa.Column("activity_type", sa.String(length=48), nullable=True),
        sa.Column("activity_external_id", sa.String(length=64), nullable=True),
        sa.Column("achieved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("raw_payload_id", sa.Uuid(), nullable=True),
        *_keys(),
        sa.UniqueConstraint("user_id", "source", "external_id", name="uq_personal_record_external"),
    )
    op.create_table(
        "one_rep_max",
        *_base(),
        sa.Column("exercise", sa.String(length=96), nullable=False),
        sa.Column("calendar_date", sa.Date(), nullable=False),
        sa.Column("value_kg", sa.Float(), nullable=False),
        sa.Column("raw_payload_id", sa.Uuid(), nullable=True),
        *_keys(),
        sa.UniqueConstraint(
            "user_id", "source", "exercise", "calendar_date", name="uq_one_rep_max_day"
        ),
    )
    op.create_index("ix_one_rep_max_user_date", "one_rep_max", ["user_id", "calendar_date"])


def downgrade() -> None:
    for table in ("one_rep_max", "personal_record", "activity_zone", "exercise_set", "fetch_mark"):
        op.drop_table(table)
