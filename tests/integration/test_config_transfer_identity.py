"""Identity of configuration rows (export_uid), uid aliases and snapshots."""
import json
import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, StatementError

from backend.api.main import app
from backend.db.dao.basic_dao import BasicDao
from backend.db.dao.config_transfer_dao import ALIASES_PER_INSERT, ConfigTransferDao
from backend.db.engine import async_session_factory
from backend.db.models import (
    BranchConfigSnapshot,
    CONFIG_UID_ENTITY_TYPES,
    ConfigUidAlias,
    DpdLine,
    Enterprise,
    GasRoute,
    GasVolumeCalc,
    GrmuBranch,
    Line,
    Lumg,
    VirtualLine,
)
from backend.db.models.line_model import LINE_CONSTRAINT
from tests.integration.test_hl_engine_ingest import _ingest_hourly, _pack_hours

MODELS = (Lumg, GasVolumeCalc, Line, DpdLine, VirtualLine, GasRoute, Enterprise)

# Two rows per table in one statement, so a default evaluated once would show.
RAW_INSERTS = {
    "lumg": ("branch_id, name", "(:branch, 'r1'), (:branch, 'r2')"),
    "gas_volume_calc": (
        "lumg_id, address, name, c_time", "(:lumg, 91, 'r1', 7), (:lumg, 92, 'r2', 7)"),
    "gas_volume_line": (
        "gas_volume_calc_id, line, meter, name, include_in_report, include_in_trends, "
        "is_high_pressure, pressure_unit, dp_unit",
        "(:calc, 8, false, 'r1', false, false, false, 'МПа', 'кПа'), "
        "(:calc, 9, false, 'r2', false, false, false, 'МПа', 'кПа')"),
    "dpd_line": (
        "branch_id, name, active, include_in_trends, include_in_report, pressure_unit",
        "(:branch, 'r1', true, false, false, 'МПа'), (:branch, 'r2', true, false, false, 'МПа')"),
    "virtual_line": (
        "branch_id, name, active, include_in_trends",
        "(:branch, 'r1', true, false), (:branch, 'r2', true, false)"),
    "gas_route": (
        "branch_id, number, active", "(:branch, 'r1', true), (:branch, 'r2', true)"),
    "enterprise": (
        "branch_id, enterprise_name, active, enabled",
        "(:branch, 'r1', true, true), (:branch, 'r2', true, true)"),
}
WITHOUT_TIMESTAMPS = {"enterprise"}


def raw_insert(table: str) -> str:
    columns, rows = RAW_INSERTS[table]
    if table not in WITHOUT_TIMESTAMPS:
        columns += ", created_at, updated_at"
        rows = rows.replace("), (", ", now(), now()), (")[:-1] + ", now(), now())"
    return f"INSERT INTO {table} ({columns}) VALUES {rows}"


async def _uids(table: str) -> dict[int, uuid.UUID]:
    async with async_session_factory() as session:
        return dict((await session.execute(
            text(f"SELECT id, export_uid FROM {table}"))).all())


def _assert_distinct(uids: dict, count: int) -> None:
    assert len(uids) == count
    assert None not in uids.values()
    assert len(set(uids.values())) == count


# ── every way a row is inserted ──────────────────────────────────────────────

async def test_orm_insert_gives_a_uid(seed_topology):
    branch = seed_topology["branch"]
    async with async_session_factory() as session:
        for n in (1, 2):
            session.add_all([
                DpdLine(branch_id=branch, name=f"d{n}"),
                VirtualLine(branch_id=branch, name=f"v{n}"),
                GasRoute(branch_id=branch, number=f"{n}"),
                Enterprise(branch_id=branch, enterprise_name=f"e{n}"),
                Lumg(branch_id=branch, name=f"l{n}"),
                GasVolumeCalc(lumg_id=seed_topology["lumg"], address=50 + n, name=f"c{n}", c_time=7),
            ])
        await session.commit()
    for model, count in zip(MODELS, (3, 3, 2, 2, 2, 2, 2)):
        _assert_distinct(await _uids(model.__tablename__), count)


@pytest.mark.parametrize("table", list(RAW_INSERTS))
async def test_raw_sql_insert_gives_a_uid(seed_topology, table):
    before = await _uids(table)
    async with async_session_factory() as session:
        await session.execute(
            text(raw_insert(table)),
            {k: seed_topology[k] for k in ("branch", "lumg", "calc")
             if f":{k}" in RAW_INSERTS[table][1]},
        )
        await session.commit()
    after = await _uids(table)
    _assert_distinct(after, len(before) + 2)
    assert before.items() <= after.items()


def _line(calc: int, number: int, name: str) -> dict:
    return dict(gas_volume_calc_id=calc, line=number, meter=False, name=name,
                include_in_report=False, include_in_trends=False, is_high_pressure=False,
                pressure_unit="МПа", dp_unit="кПа")


@pytest.mark.parametrize("method", [
    "bulk_upsert", "bulk_upsert_via_copy", "bulk_upsert_with_update"])
async def test_bulk_paths_give_a_uid_and_keep_the_old_one(seed_topology, method):
    """Lines 1 and 2 exist already and are in the batch too."""
    before = await _uids("gas_volume_line")
    async with async_session_factory() as session:
        dao = BasicDao(session)
        dao.model = Line
        await getattr(dao, method)(
            [_line(seed_topology["calc"], n, f"new {n}") for n in (1, 2, 3, 4)],
            LINE_CONSTRAINT,
        )
    after = await _uids("gas_volume_line")
    _assert_distinct(after, 4)
    assert before.items() <= after.items()


async def test_hostlib_import_gives_a_uid_and_keeps_it(seed_topology, tmp_path):
    """The import creates calculators and lines it meets for the first time."""
    for address in ("034", "035"):
        (tmp_path / f"S{address}R1R.24C").write_bytes(_pack_hours(day=25, hours=range(2)))
    await _ingest_hourly(str(tmp_path), seed_topology["lumg"])
    calcs, lines = await _uids("gas_volume_calc"), await _uids("gas_volume_line")
    _assert_distinct(calcs, 3)
    _assert_distinct(lines, 4)

    await _ingest_hourly(str(tmp_path), seed_topology["lumg"])
    assert await _uids("gas_volume_calc") == calcs
    assert await _uids("gas_volume_line") == lines


# ── the uid stays inside ─────────────────────────────────────────────────────

def test_no_api_schema_mentions_the_uid():
    assert "export_uid" not in json.dumps(app.openapi())


async def test_api_neither_returns_nor_accepts_the_uid(admin_client, seed_topology):
    branch, mine = seed_topology["branch"], str(uuid.uuid4())
    created = {
        "/lumgs/": {"name": "api", "branch_id": branch},
        "/gas-volume-calcs/": {"name": "api", "address": 77, "lumg_id": seed_topology["lumg"]},
        "/lines/": {"name": "api", "line": 7, "meter": False,
                   "gas_volume_calc_id": seed_topology["calc"]},
        "/dpd_lines/": {"name": "api", "branch_id": branch},
        "/virtual_lines/": {"name": "api", "branch_id": branch,
                            "physical_line_ids": [seed_topology["line1"]]},
        "/gas_routes/": {"number": "api", "branch_id": branch, "members": [
            {"line_id": seed_topology["line1"], "is_reference": True},
            {"line_id": seed_topology["line2"]}]},
        "/enterprise-mappings/": {"enterprise_name": "api", "branch_id": branch},
    }
    for path, body in created.items():
        posted = await admin_client.post(path, json={**body, "export_uid": mine})
        assert posted.status_code in (200, 201), (path, posted.text)
        listed = await admin_client.get(path)
        assert listed.status_code == 200, (path, listed.text)
        assert "api" in listed.text, path
        assert "export_uid" not in posted.text + listed.text, path
    for model in MODELS:
        assert uuid.UUID(mine) not in (await _uids(model.__tablename__)).values()


# ── aliases ──────────────────────────────────────────────────────────────────

async def test_aliases_are_loaded_by_type_and_repointed():
    foreign, other, first, second = (uuid.uuid4() for _ in range(4))
    async with async_session_factory() as session:
        dao = ConfigTransferDao(session)
        assert await dao.aliases(["manufacturer"]) == {}
        await dao.upsert_aliases({})
        # One uid under two types is two aliases.
        await dao.upsert_aliases({
            ("manufacturer", foreign): first,
            ("corector_type", foreign): first,
            ("lumg", other): first,
        })
        await dao.upsert_aliases({("manufacturer", foreign): second})
        assert await dao.aliases(["manufacturer", "lumg"]) == {
            ("manufacturer", foreign): second, ("lumg", other): first}
        assert await dao.aliases([]) == {}
        await session.rollback()
    async with async_session_factory() as session:  # nothing was committed
        assert await ConfigTransferDao(session).aliases(CONFIG_UID_ENTITY_TYPES) == {}


async def test_more_aliases_than_one_statement_takes():
    many = {("enterprise", uuid.uuid4()): uuid.uuid4() for _ in range(ALIASES_PER_INSERT * 2 + 1)}
    async with async_session_factory() as session:
        dao = ConfigTransferDao(session)
        await dao.upsert_aliases(many)
        assert await dao.aliases(["enterprise"]) == many


async def test_alias_accepts_the_known_types_only():
    async with async_session_factory() as session:
        dao = ConfigTransferDao(session)
        await dao.upsert_aliases({(k, uuid.uuid4()): uuid.uuid4() for k in CONFIG_UID_ENTITY_TYPES})
        assert (await session.execute(
            select(func.count()).select_from(ConfigUidAlias))).scalar_one() == 9
        with pytest.raises(IntegrityError, match="ck_config_uid_alias_entity_type"):
            await dao.upsert_aliases({("grmu_branch", uuid.uuid4()): uuid.uuid4()})


# ── snapshots ────────────────────────────────────────────────────────────────

SECRET = "пароль-123"
BUNDLE = {"branch": {"name": "Філія"}, "dpd": {"password": SECRET}}


async def _add(dao, branch, reason="import"):
    return await dao.add_snapshot(
        branch, bundle=BUNDLE, bundle_version=3, created_by="admin", reason=reason)


async def test_snapshot_is_stored_listed_and_read(seed_two_branches):
    one, two = seed_two_branches["branch1"], seed_two_branches["branch2"]
    async with async_session_factory() as session:
        dao = ConfigTransferDao(session)
        first, second, foreign = await _add(dao, one, "a"), await _add(dao, one, "b"), await _add(dao, two)
        await session.commit()
    async with async_session_factory() as session:
        dao = ConfigTransferDao(session)
        listed = await dao.snapshots(one)
        assert [(s.id, s.reason) for s in listed] == [(second, "b"), (first, "a")]
        assert listed[0].created_by == "admin" and listed[0].bundle_version == 3
        assert "bundle" not in listed[0].model_dump()
        whole = await dao.snapshot(foreign)
        assert whole.bundle == BUNDLE and whole.branch_id == two
        assert SECRET not in repr(whole) + str(whole)
        assert await dao.snapshot(10**9) is None


async def test_only_the_newest_snapshots_are_kept(seed_two_branches):
    one, two = seed_two_branches["branch1"], seed_two_branches["branch2"]
    async with async_session_factory() as session:
        dao = ConfigTransferDao(session)
        ids = [await _add(dao, one) for _ in range(5)]
        foreign = await _add(dao, two)
        assert await dao.prune_snapshots(one, keep=2) == 3
        assert [s.id for s in await dao.snapshots(one)] == [ids[4], ids[3]]
        assert await dao.prune_snapshots(one, keep=2) == 0
        assert [s.id for s in await dao.snapshots(two)] == [foreign]
        with pytest.raises(ValueError):
            await dao.prune_snapshots(one, keep=-1)
        assert await dao.prune_snapshots(one, keep=0) == 2


async def test_snapshots_go_with_their_branch(seed_two_branches):
    async with async_session_factory() as session:
        dao = ConfigTransferDao(session)
        await _add(dao, seed_two_branches["branch1"])
        kept = await _add(dao, seed_two_branches["branch2"])
        await session.commit()
        await session.delete(await session.get(GrmuBranch, seed_two_branches["branch1"]))
        await session.commit()
        assert (await session.execute(select(BranchConfigSnapshot.id))).scalars().all() == [kept]


@pytest.mark.parametrize("branch, bundle", [
    (10**9, BUNDLE),                        # refused by the database
    (1, {**BUNDLE, "broken": object()}),    # refused before it gets there
])
async def test_a_failed_snapshot_does_not_quote_the_passwords(clean_db, branch, bundle):
    async with async_session_factory() as session:
        with pytest.raises(StatementError) as caught:
            await ConfigTransferDao(session).add_snapshot(
                branch, bundle=bundle, bundle_version=3, created_by="admin", reason="import")
    message = str(caught.value)
    assert SECRET not in message and SECRET.encode("unicode_escape").decode() not in message
