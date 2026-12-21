"""Migration c1d5e9a3f7b2 on a database that already has rows in every table.

Walked by alembic itself in a database of its own, like the roundtrip test.
"""
import re

import asyncpg
import pytest

from backend.db.models import CONFIG_UID_ENTITY_TYPES
from tests import db_guard
from tests.integration import test_migration_roundtrip as roundtrip
from tests.integration.test_config_transfer_identity import RAW_INSERTS, raw_insert

DB_NAME = "hostlib_config_uid_migration_test"
BEFORE, AFTER = "a9d2f6c4e8b1", "c1d5e9a3f7b2"


async def _recreate(create: bool) -> None:
    name = db_guard.check_name(DB_NAME)
    conn = await roundtrip._admin_connection()
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        if create:
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


@pytest.fixture
async def database():
    await _recreate(create=True)
    yield DB_NAME
    await _recreate(create=False)


async def _connect():
    import os
    return await asyncpg.connect(
        user=os.environ["POSTGRES_USER"], password=os.environ["POSTGRES_PASSWORD"],
        host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]), database=DB_NAME)


async def _snapshot(without_uid: bool) -> dict:
    """Every row of the seven tables, as JSON text by id."""
    strip = " - 'export_uid'" if without_uid else ""
    conn = await _connect()
    try:
        return {table: dict(await conn.fetch(
            f"SELECT id, (to_jsonb(t){strip})::text FROM {table} t")) for table in RAW_INSERTS}
    finally:
        await conn.close()


async def _uids() -> dict:
    conn = await _connect()
    try:
        return {table: dict(await conn.fetch(
            f"SELECT id, export_uid FROM {table}")) for table in RAW_INSERTS}
    finally:
        await conn.close()


async def _seed() -> None:
    conn = await _connect()
    try:
        ids = {"branch": await conn.fetchval(
            "INSERT INTO grmu_branch (name, active, created_at, updated_at) "
            "VALUES ('b', true, now(), now()) RETURNING id")}
        for table in RAW_INSERTS:
            sql = re.sub(r":(\w+)", lambda m: str(ids[m[1]]), raw_insert(table))
            first = await conn.fetchval(sql + " RETURNING id")
            ids[{"gas_volume_calc": "calc"}.get(table, table)] = first
    finally:
        await conn.close()


async def test_filled_database_up_down_up(database):
    roundtrip._alembic(database, "upgrade", BEFORE)
    await _seed()
    rows = await _snapshot(without_uid=False)
    assert all(len(r) == 2 for r in rows.values())

    roundtrip._alembic(database, "upgrade", AFTER)
    uids = await _uids()
    every = [uid for table in uids.values() for uid in table.values()]
    assert None not in every and len(set(every)) == len(every) == 14
    assert await _uids() == uids
    assert await _snapshot(without_uid=True) == rows, "the migration changed other columns"

    conn = await _connect()
    try:
        definition = await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_config_uid_alias_entity_type'")
    finally:
        await conn.close()
    # `alembic check` does not compare CHECK constraints.
    assert set(re.findall(r"'(\w+)'", definition)) == set(CONFIG_UID_ENTITY_TYPES)

    roundtrip._alembic(database, "downgrade", BEFORE)
    assert await _snapshot(without_uid=False) == rows
    roundtrip._alembic(database, "upgrade", "head")
    again = await _uids()
    assert {t: set(r) for t, r in again.items()} == {t: set(r) for t, r in uids.items()}
    roundtrip._alembic(database, "check")
