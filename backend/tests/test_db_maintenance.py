"""The one-off moves into the shared Doppelgänger Postgres: schema adoption and re-keying."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from vitals.config import get_settings
from vitals.db.maintenance import _owned_tables, _user_owned_tables, adopt_schema, rekey_user
from vitals.db.models import AppUser, SyncRun


def test_settings_default_schema_and_search_path():
    settings = get_settings()
    assert settings.db_schema == "vitals"
    assert settings.db_search_path == "vitals,public"


def test_schema_name_must_be_an_identifier():
    from vitals.config import Settings

    with pytest.raises(ValueError):
        Settings(db_schema='vitals"; drop table x; --')


def test_connect_args_only_for_asyncpg():
    from vitals.config import Settings
    from vitals.db.session import connect_args

    pg = Settings(database_url="postgresql://u:p@h/db")
    assert connect_args(pg) == {"server_settings": {"search_path": "vitals,public"}}
    assert connect_args(Settings(database_url="sqlite+aiosqlite://")) == {}


def test_user_owned_tables_cover_every_user_fk():
    tables = _user_owned_tables()
    assert "app_user" not in tables
    assert {"sync_run", "raw_payload", "activity", "source_connection"} <= set(tables)
    assert "alembic_version" in _owned_tables()


async def test_tables_live_in_the_vitals_schema(pg_session):
    found = await pg_session.scalar(
        text("select schemaname from pg_tables where tablename = 'app_user'")
    )
    assert found == "vitals"


async def test_adopt_schema_moves_tables_once(pg_engine):
    async with pg_engine.begin() as conn:
        await conn.execute(text("create schema if not exists legacy_src"))
        await conn.execute(text("create schema if not exists adopt_target"))
        await conn.execute(
            text("create table legacy_src.alembic_version (version_num varchar(32) primary key)")
        )
        await conn.execute(text("insert into legacy_src.alembic_version values ('0009')"))
        await conn.execute(text("create table legacy_src.app_user (id uuid primary key)"))
        await conn.execute(text("create table adopt_target.sync_run (id uuid primary key)"))
    try:
        async with pg_engine.begin() as conn:
            result = await adopt_schema(conn, "adopt_target", source="legacy_src")
        assert sorted(result.moved) == ["alembic_version", "app_user"]
        assert result.already_there == ["sync_run"]
        async with pg_engine.begin() as conn:
            version = await conn.scalar(
                text("select version_num from adopt_target.alembic_version")
            )
            again = await adopt_schema(conn, "adopt_target", source="legacy_src")
        assert version == "0009"
        assert again.moved == []

        async with pg_engine.begin() as conn:
            await conn.execute(text("create table legacy_src.app_user (id uuid primary key)"))
        with pytest.raises(RuntimeError, match="exists in both"):
            async with pg_engine.begin() as conn:
                await adopt_schema(conn, "adopt_target", source="legacy_src")
    finally:
        async with pg_engine.begin() as conn:
            await conn.execute(text("drop schema legacy_src cascade"))
            await conn.execute(text("drop schema adopt_target cascade"))


async def test_rekey_moves_history_and_identity(pg_session, pg_engine):
    old_id, new_id = uuid.uuid4(), uuid.uuid4()
    pg_session.add(
        AppUser(
            id=old_id,
            email="me@example.com",
            display_name="Me",
            timezone="Asia/Singapore",
            share_notes_with_ai=True,
        )
    )
    await pg_session.commit()
    pg_session.add_all(
        [
            SyncRun(user_id=old_id, source="garmin", status="success", requests_made=1)
            for _ in range(3)
        ]
    )
    await pg_session.commit()

    async with pg_engine.begin() as conn:
        result = await rekey_user(conn, from_id=old_id, to_id=new_id)
    assert result.rows["sync_run"] == 3

    pg_session.expire_all()
    assert await pg_session.get(AppUser, old_id) is None
    moved = await pg_session.get(AppUser, new_id)
    assert moved is not None
    assert (moved.email, moved.display_name, moved.timezone) == (
        "me@example.com",
        "Me",
        "Asia/Singapore",
    )
    # A setting, not just identity: every column travels with the account.
    assert moved.share_notes_with_ai is True
    owned = await pg_session.scalar(
        text("select count(*) from sync_run where user_id = :id"), {"id": new_id}
    )
    assert owned == 3


async def test_rekey_replaces_an_empty_target_but_refuses_to_merge(pg_session, pg_engine):
    old_id, empty_id, busy_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pg_session.add_all(
        [AppUser(id=old_id, email="a@example.com"), AppUser(id=empty_id), AppUser(id=busy_id)]
    )
    await pg_session.commit()
    pg_session.add(SyncRun(user_id=busy_id, source="garmin", status="success", requests_made=0))
    await pg_session.commit()

    with pytest.raises(RuntimeError, match="refusing to merge"):
        async with pg_engine.begin() as conn:
            await rekey_user(conn, from_id=old_id, to_id=busy_id)

    async with pg_engine.begin() as conn:
        await rekey_user(conn, from_id=old_id, to_id=empty_id)
    pg_session.expire_all()
    assert (await pg_session.get(AppUser, empty_id)).email == "a@example.com"


async def test_rekey_same_id_is_a_no_op(pg_engine):
    same = uuid.uuid4()
    async with pg_engine.begin() as conn:
        result = await rekey_user(conn, from_id=same, to_id=same)
    assert result.total == 0
