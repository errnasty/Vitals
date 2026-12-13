"""One-off database operations for the move into the shared Doppelgänger Postgres.

Two jobs, both idempotent and each in a single transaction:

* `adopt_schema` moves Vitals' tables (and Alembic's version table) out of `public`
  into this service's own schema. Used once, after Vitals' old database has been
  restored into the shared one, where `public` is not Vitals' to own.
* `rekey_user` moves one person's history from one `app_user.id` to another. A
  deployment that minted its own tokens identified you by an id it derived itself;
  once tokens come from Supabase, `sub` is your Supabase user id, and without this
  your Garmin history would belong to an account nobody signs in as.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from vitals.db.models import Base

VERSION_TABLE = "alembic_version"


@dataclass
class AdoptResult:
    moved: list[str] = field(default_factory=list)
    already_there: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def _owned_tables() -> list[str]:
    return [table.name for table in Base.metadata.sorted_tables] + [VERSION_TABLE]


async def _exists(conn: AsyncConnection, schema: str, table: str) -> bool:
    found = await conn.scalar(
        text("select 1 from pg_tables where schemaname = :schema and tablename = :table"),
        {"schema": schema, "table": table},
    )
    return bool(found)


async def adopt_schema(
    conn: AsyncConnection, schema: str, *, source: str = "public"
) -> AdoptResult:
    """Move every Vitals table from `source` into `schema`.

    ALTER TABLE … SET SCHEMA carries a table's indexes, constraints and owned
    sequences with it, and foreign keys keep pointing at the same tables wherever they
    live. A table already in `schema` is left alone, so re-running is a no-op. A table
    present in BOTH schemas is refused: that means something already wrote to the new
    location, and silently picking one copy could lose data.
    """
    result = AdoptResult()
    await conn.execute(text(f'create schema if not exists "{schema}"'))
    for table in _owned_tables():
        in_source = await _exists(conn, source, table)
        in_target = await _exists(conn, schema, table)
        if in_source and in_target:
            raise RuntimeError(
                f"{table} exists in both {source} and {schema}; resolve by hand before moving"
            )
        if in_target:
            result.already_there.append(table)
        elif in_source:
            await conn.execute(text(f'alter table "{source}"."{table}" set schema "{schema}"'))
            result.moved.append(table)
        else:
            result.missing.append(table)
    return result


@dataclass
class RekeyResult:
    from_id: uuid.UUID
    to_id: uuid.UUID
    rows: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.rows.values())


def _user_owned_tables() -> list[str]:
    """Tables whose `user_id` references app_user, in dependency order."""
    tables = []
    for table in Base.metadata.sorted_tables:
        column = table.columns.get("user_id")
        if column is None:
            continue
        if any(fk.column.table.name == "app_user" for fk in column.foreign_keys):
            tables.append(table.name)
    return tables


async def rekey_user(conn: AsyncConnection, *, from_id: uuid.UUID, to_id: uuid.UUID) -> RekeyResult:
    """Re-own every row of `from_id` by `to_id`, then retire the old `app_user` row.

    The new row takes over the old one's email, display name, timezone and flags. If
    `to_id` already exists it must own no data (it may exist because a first
    Supabase sign-in was refused for the email clash this command resolves); it is
    replaced rather than merged.
    """
    result = RekeyResult(from_id=from_id, to_id=to_id)
    if from_id == to_id:
        return result

    old = (
        (await conn.execute(text("select * from app_user where id = :id"), {"id": from_id}))
        .mappings()
        .one_or_none()
    )
    if old is None:
        raise LookupError(f"no app_user with id {from_id}")

    tables = _user_owned_tables()
    existing = (
        await conn.execute(text("select 1 from app_user where id = :id"), {"id": to_id})
    ).first()
    if existing is not None:
        for table in tables:
            owned = await conn.scalar(
                text(f'select count(*) from "{table}" where user_id = :id'), {"id": to_id}
            )
            if owned:
                raise RuntimeError(
                    f"{to_id} already owns {owned} row(s) in {table}; refusing to merge"
                )
        await conn.execute(text("delete from app_user where id = :id"), {"id": to_id})

    # The email is unique, so it moves in two steps: off the old row, onto the new.
    await conn.execute(text("update app_user set email = null where id = :id"), {"id": from_id})
    await conn.execute(
        text(
            "insert into app_user (id, email, display_name, timezone, is_active,"
            " created_at, updated_at, last_seen_at)"
            " values (:id, :email, :display_name, :timezone, :is_active,"
            " :created_at, now(), :last_seen_at)"
        ),
        {
            "id": to_id,
            "email": old["email"],
            "display_name": old["display_name"],
            "timezone": old["timezone"],
            "is_active": old["is_active"],
            "created_at": old["created_at"],
            "last_seen_at": old["last_seen_at"],
        },
    )
    for table in tables:
        moved = await conn.execute(
            text(f'update "{table}" set user_id = :to where user_id = :from'),
            {"to": to_id, "from": from_id},
        )
        result.rows[table] = moved.rowcount
    await conn.execute(text("delete from app_user where id = :id"), {"id": from_id})
    return result
