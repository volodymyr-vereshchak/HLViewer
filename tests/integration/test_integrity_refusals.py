"""What the admin is told when the database refuses a create or an update.

An ordinary refusal is a 409 naming the row in the way, in words: never a 500,
and never the text of Postgres. A missing reference is not called a duplicate.
"""

import logging

import pytest
from sqlalchemy import delete, func, select

from backend.db.dao.custom_exceptions import DatabaseIntegrityError
from backend.db.dao.gas_volume_calc_dao import GasVolumeCalcDao
from backend.db.dao.line_dao import LineDao
from backend.db.engine import async_session_factory
from backend.db.models import GasVolumeCalc, GasVolumeCalcType, Line, Lumg
from backend.db.models.grmu_branch_model import GrmuBranch
from backend.services import integrity_messages as messages

UNIQUE_LINE = "Номер лінії в межах обчислювача має бути унікальним."


async def _add(row) -> int:
    async with async_session_factory() as session:
        session.add(row)
        await session.commit()
        return row.id


async def _row(model, item_id: int) -> dict:
    async with async_session_factory() as session:
        return dict((await session.execute(
            select(*model.__table__.columns).where(model.id == item_id)
        )).mappings().one())


def _refused(resp, detail: str) -> None:
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == detail


def _line(calc: int, number: int, name: str = "Нова") -> dict:
    return {"line": number, "name": name, "meter": False, "gas_volume_calc_id": calc}


@pytest.fixture
def backend_log():
    """What the application's own logger writes at WARNING and above."""
    records = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = records.append
    logger = logging.getLogger("backend")
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


class TestLine:
    async def test_create_names_the_line_in_the_way(self, admin_client, seed_topology):
        s = seed_topology
        _refused(
            await admin_client.post("/lines/", json=_line(s["calc"], 2)),
            f"На обчислювачі «a12» лінія № 2 вже існує: «l2» (id {s['line2']}). {UNIQUE_LINE}")
        async with async_session_factory() as session:
            assert await session.scalar(select(func.count()).select_from(Line)) == 2

    async def test_update_of_the_number_alone(self, admin_client, seed_topology, backend_log):
        """The calculator is not in the request: it comes from the row."""
        s = seed_topology
        before = await _row(Line, s["line1"])
        _refused(
            await admin_client.patch(
                f"/lines/{s['line1']}", json={"line": 2, "name": "62.3 Заліщики"}),
            f"На обчислювачі «a12» лінія № 2 вже існує: «l2» (id {s['line2']}). {UNIQUE_LINE}")
        assert await _row(Line, s["line1"]) == before
        assert backend_log == []

    async def test_update_of_the_calculator_alone(self, admin_client, seed_topology):
        """The number is not in the request: it comes from the row."""
        s = seed_topology
        calc = await _add(GasVolumeCalc(address=13, name="ГРС-2", c_time=7, lumg_id=s["lumg"]))
        other = await _add(Line(line=1, name="Обвід", meter=False, gas_volume_calc_id=calc))
        before = await _row(Line, s["line1"])
        _refused(
            await admin_client.patch(f"/lines/{s['line1']}", json={"gas_volume_calc_id": calc}),
            f"На обчислювачі «ГРС-2» лінія № 1 вже існує: «Обвід» (id {other}). {UNIQUE_LINE}")
        assert await _row(Line, s["line1"]) == before

    async def test_update_onto_a_free_number(self, admin_client, seed_topology):
        s = seed_topology
        resp = await admin_client.patch(f"/lines/{s['line1']}", json={"line": 3})
        assert resp.status_code == 202, resp.text
        row = await _row(Line, s["line1"])
        assert (row["line"], row["name"], row["gas_volume_calc_id"]) == (3, "l1", s["calc"])

    @pytest.mark.parametrize("update", [False, True], ids=["create", "update"])
    async def test_the_line_in_the_way_is_gone_by_then(
        self, admin_client, seed_topology, monkeypatch, update
    ):
        s = seed_topology
        method = "update_by_id" if update else "create_item"
        real = getattr(LineDao, method)

        async def refused_then_freed(self, *args):
            try:
                return await real(self, *args)
            except DatabaseIntegrityError:
                async with async_session_factory() as session:
                    await session.execute(delete(Line).where(Line.id == s["line2"]))
                    await session.commit()
                raise

        monkeypatch.setattr(LineDao, method, refused_then_freed)
        resp = (
            await admin_client.patch(f"/lines/{s['line1']}", json={"line": 2}) if update
            else await admin_client.post("/lines/", json=_line(s["calc"], 2)))
        _refused(resp, messages.TAKEN_A_MOMENT_AGO)

    async def test_missing_calculator_is_not_a_duplicate(self, admin_client, seed_topology):
        s = seed_topology
        _refused(await admin_client.post("/lines/", json=_line(9999, 1)),
                 messages.MISSING_REFERENCE)
        _refused(await admin_client.patch(
            f"/lines/{s['line1']}", json={"gas_volume_calc_id": 9999}),
            messages.MISSING_REFERENCE)

    async def test_emptied_field(self, admin_client, seed_topology):
        _refused(await admin_client.patch(
            f"/lines/{seed_topology['line1']}", json={"name": None}), messages.EMPTY_FIELD)

    async def test_missing_line_is_still_404(self, admin_client, seed_topology):
        assert (await admin_client.patch("/lines/9999", json={"line": 2})).status_code == 404


class TestLumg:
    async def test_name_taken_in_the_branch(self, admin_client, seed_topology):
        s = seed_topology
        text = (f"У філії «Тестова філія» ЛУМГ «TESTLUMG» вже існує (id {s['lumg']}). "
                "Назва ЛУМГ у межах філії має бути унікальною.")
        _refused(await admin_client.post(
            "/lumgs/", json={"name": "TESTLUMG", "branch_id": s["branch"]}), text)

        second = await _add(Lumg(name="Другий", branch_id=s["branch"]))
        _refused(await admin_client.patch(f"/lumgs/{second}", json={"name": "TESTLUMG"}), text)
        assert (await _row(Lumg, second))["name"] == "Другий"

    async def test_moved_into_a_branch_that_has_the_name(self, admin_client, seed_topology):
        branch = await _add(GrmuBranch(name="Друга філія"))
        moved = await _add(Lumg(name="TESTLUMG", branch_id=branch))
        resp = await admin_client.patch(
            f"/lumgs/{moved}", json={"branch_id": seed_topology["branch"]})
        assert resp.status_code == 409, resp.text
        assert "«Тестова філія»" in resp.json()["detail"]
        assert (await _row(Lumg, moved))["branch_id"] == branch

    async def test_missing_branch(self, admin_client, seed_topology):
        _refused(await admin_client.post("/lumgs/", json={"name": "X", "branch_id": 9999}),
                 messages.MISSING_REFERENCE)
        _refused(await admin_client.patch(
            f"/lumgs/{seed_topology['lumg']}", json={"branch_id": 9999}),
            messages.MISSING_REFERENCE)


class TestCalculator:
    async def test_address_and_name_taken_in_the_lumg(self, admin_client, seed_topology):
        s = seed_topology
        address = (f"У ЛУМГ «TESTLUMG» обчислювач з адресою 12 вже існує: «a12» "
                   f"(id {s['calc']}). Адреса обчислювача в межах ЛУМГ має бути унікальною.")
        name = (f"У ЛУМГ «TESTLUMG» обчислювач «a12» вже існує (id {s['calc']}, адреса 12). "
                "Назва обчислювача в межах ЛУМГ має бути унікальною.")
        body = {"name": "ГРС-2", "address": 13, "lumg_id": s["lumg"]}
        _refused(await admin_client.post("/gas-volume-calcs/", json={**body, "address": 12}), address)
        _refused(await admin_client.post("/gas-volume-calcs/", json={**body, "name": "a12"}), name)

        second = await _add(GasVolumeCalc(c_time=7, **body))
        before = await _row(GasVolumeCalc, second)
        path = f"/gas-volume-calcs/{second}"
        _refused(await admin_client.patch(path, json={"address": 12}), address)
        _refused(await admin_client.patch(path, json={"name": "a12"}), name)
        assert await _row(GasVolumeCalc, second) == before

    async def test_missing_type(self, admin_client, seed_topology):
        s = seed_topology
        _refused(await admin_client.post("/gas-volume-calcs/", json={
            "name": "X", "address": 13, "lumg_id": s["lumg"], "type_id": 9999}),
            messages.MISSING_REFERENCE)
        _refused(await admin_client.patch(
            f"/gas-volume-calcs/{s['calc']}", json={"type_id": 9999}),
            messages.MISSING_REFERENCE)


class TestTypes:
    async def test_calculator_type_code(self, admin_client):
        first = await _add(GasVolumeCalcType(type_id=4, type_name="Флоутек"))
        second = await _add(GasVolumeCalcType(type_id=5, type_name="Вега"))
        text = (f"Тип обчислювача з кодом 4 вже існує: «Флоутек» (id {first}). "
                "Код типу має бути унікальним.")
        _refused(await admin_client.post(
            "/gas-volume-calc-types/", json={"type_id": 4, "type_name": "X"}), text)
        _refused(await admin_client.patch(
            f"/gas-volume-calc-types/{second}", json={"type_id": 4}), text)
        assert (await _row(GasVolumeCalcType, second))["type_id"] == 5

    @pytest.mark.parametrize("kind", ["sys", "edit"])
    async def test_event_codes(self, admin_client, kind):
        def body(code, name="X"):
            return {f"{kind}_type_id": code, "gas_volume_calc_type_id": 4, f"{kind}_name": name}

        path, taken = f"/{kind}-types/", "Подія з таким кодом для цього типу обчислювача вже існує"
        first = (await admin_client.post(path, json=body(7))).json()["id"]
        await admin_client.post(path, json=body(8))
        _refused(await admin_client.post(path, json=body(8)), taken)
        _refused(await admin_client.patch(f"{path}{first}", json=body(8)), taken)
        _refused(await admin_client.patch(f"{path}{first}", json=body(7, None)),
                 messages.EMPTY_FIELD)


class TestDeviceCatalog:
    async def test_update_onto_taken_values(self, admin_client):
        path = "/device-catalog/manufacturers/"
        ids = [(await admin_client.post(path, json={
            "short_name": n, "full_name": f"{n} ТОВ", "mf_dev": code})).json()["id"]
            for n, code in (("А", 1), ("Б", 2))]
        for change, text in (
            ({"short_name": "А"}, "Виробник з такою скороченою назвою вже існує"),
            ({"full_name": "А ТОВ"}, "Виробник з такою повною назвою вже існує"),
            ({"mf_dev": 1}, "Виробник з таким кодом mf_dev вже існує"),
            ({"short_name": None}, messages.EMPTY_FIELD),
        ):
            _refused(await admin_client.patch(f"{path}{ids[1]}", json=change), text)

        models = "/device-catalog/corector-types/"
        made = [(await admin_client.post(models, json={
            "manufacturer_id": ids[0], "model_name": n})).json()["id"] for n in ("М1", "М2")]
        _refused(await admin_client.patch(f"{models}{made[1]}", json={"model_name": "М1"}),
                 "Модель з такою назвою вже існує для цього виробника")
        # Used to be called a duplicate.
        missing = {"manufacturer_id": 9999, "model_name": "М3"}
        _refused(await admin_client.post(models, json=missing), messages.MISSING_REFERENCE)
        _refused(await admin_client.patch(f"{models}{made[1]}", json=missing),
                 messages.MISSING_REFERENCE)


class TestLoader:
    """The hostlib side of the same DAO methods."""

    async def test_rename_onto_a_taken_name_still_stops_the_update(self, seed_topology):
        """No branch of the loader may take this for «already created»."""
        s = seed_topology
        await _add(GasVolumeCalc(address=13, name="ГРС-2", c_time=7, lumg_id=s["lumg"]))
        async with async_session_factory() as session:
            dao = GasVolumeCalcDao(session)
            with pytest.raises(DatabaseIntegrityError):
                await dao.update_if_exists(address=12, lumg_id=s["lumg"], name="ГРС-2")
            # Rolled back: the session goes on working.
            assert (await dao.get(address=12, lumg_id=s["lumg"])).name == "a12"

    async def test_created_by_another_worker_meanwhile(self, seed_topology, monkeypatch):
        """Both workers saw nothing; the second takes the row of the first."""
        s = seed_topology
        for dao_cls, key, row_id in (
            (LineDao, {"gas_volume_calc_id": s["calc"], "line": 2}, s["line2"]),
            (GasVolumeCalcDao, {"address": 12, "lumg_id": s["lumg"]}, s["calc"]),
        ):
            real, calls = dao_cls.get, []

            async def get(self, *args, **kwargs):
                calls.append(1)
                return None if len(calls) == 1 else await real(self, *args, **kwargs)

            # A name that does not clash, so the key alone is refused.
            monkeypatch.setattr(dao_cls, "get", get)
            async with async_session_factory() as session:
                found = await dao_cls(session).get_or_create(**key, name="інша")
            assert found.id == row_id and len(calls) == 2
