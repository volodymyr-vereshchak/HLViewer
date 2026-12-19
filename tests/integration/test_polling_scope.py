"""Branch scoping of polling: a restricted user polls, cancels, watches and
reads journals only for the sites of the permitted branches.

`scoped_viewer_client` is limited to branch 1; `viewer_client` has no branch
entries, which means no restriction. Nothing here dials or asks DPD: an agent
is only a row in the database, and the DPD fetch is replaced.
"""

import json
import os
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from backend.db.engine import async_session_factory
from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.db.models.dpd_cache_model import DpdDailyArchive, DpdHourlyArchive
from backend.db.models.dpd_line_model import DpdLine
from backend.db.models.enterprise_model import (
    DpdDevice, Enterprise, EnterpriseDevice,
)
from backend.db.models.polling_model import PollAgent, PollAgentDevice, PollDevice
from backend.services import poll_journal
from backend.settings import backend_settings

NO_CARD = "Картку опитування не знайдено"
NO_ENTERPRISE = "Підприємство не знайдено"
MOVED = datetime(2024, 6, 1, 7)

OWN = ("enterprise1", "line1", "corrector1", "moved_here")
#: Another branch, a corrector that left for another branch, and the three
#: ways a card can have no branch.
HIDDEN = ("enterprise2", "line2", "corrector2", "moved_away",
          "enterprise_none", "corrector_none", "corrector_removed", "corrector_unused")


@pytest_asyncio.fixture
async def fleet(seed_two_branches, tmp_path, monkeypatch) -> dict:
    """One card of every kind in each branch and without one, all taken by an
    agent that is on the line. `cards`: name -> card id."""
    monkeypatch.setitem(backend_settings, "POLL_LOG_DIR", str(tmp_path))
    async with async_session_factory() as session:
        maker = Manufacturer(short_name="Радміртех", full_name="Радміртех", mf_dev=1)
        session.add(maker)
        await session.flush()
        model = CorectorType(manufacturer_id=maker.id, model_name="ВЕГА-1.01", type_dev=5)
        agent = PollAgent(name="АРМ", key_hash="x", last_seen_at=datetime.now())
        session.add(model)
        session.add(agent)
        await session.flush()

        serials = iter(range(9001, 9100))

        async def point(name, branch_id, *, card=True) -> int:
            row = Enterprise(enterprise_name=name, branch_id=branch_id)
            session.add(row)
            await session.flush()
            # Something is always fitted, so a poll has a corrector to read.
            await fit(row.id, await corrector())
            if card:
                await add_card(f"enterprise{name}", enterprise_id=row.id)
            return row.id

        async def corrector() -> int:
            row = DpdDevice(ser_num=next(serials), ch_num=0, corector_type_id=model.id)
            session.add(row)
            await session.flush()
            return row.id

        async def fit(point_id, device_id, since=datetime(2020, 1, 1), until=None):
            session.add(EnterpriseDevice(enterprise_id=point_id, device_id=device_id,
                                         installed_from=since, removed_at=until))
            await session.flush()

        cards = {}

        async def add_card(name, **target):
            row = PollDevice(phone="+380501234567", **target)
            session.add(row)
            await session.flush()
            session.add(PollAgentDevice(agent_id=agent.id, poll_device_id=row.id))
            cards[name] = row.id

        async def corrector_card(name, *stays):
            device_id = await corrector()
            for point_id, since, until in stays:
                await fit(point_id, device_id, since, until)
            await add_card(name, dpd_device_id=device_id)

        branches = {"1": seed_two_branches["branch1"], "2": seed_two_branches["branch2"],
                    "_none": None}
        enterprises, sites = {}, {}
        for name, branch_id in branches.items():
            enterprises[name] = await point(name, branch_id)
            # A second point, for the cards that name a corrector.
            sites[name] = await point(f"site{name}", branch_id, card=False)
            await corrector_card(f"corrector{name}",
                                 (sites[name], datetime(2021, 1, 1), None))
        for n in ("1", "2"):
            line = DpdLine(name=f"ДПД {n}", branch_id=branches[n])
            session.add(line)
            await session.flush()
            await add_card(f"line{n}", dpd_line_id=line.id)
        # Removed on the same day at the old point, fitted at the new one.
        for name, old, new in (("moved_away", "1", "2"), ("moved_here", "2", "1")):
            old_site = await point(f"old {name}", branches[old], card=False)
            new_site = await point(f"new {name}", branches[new], card=False)
            await corrector_card(name, (old_site, datetime(2022, 1, 1), MOVED),
                                 (new_site, MOVED, None))
        await corrector_card("corrector_removed",
                             (sites["1"], datetime(2020, 6, 1), datetime(2020, 9, 1)))
        await corrector_card("corrector_unused")
        await session.commit()
        return {"cards": cards, "enterprises": enterprises, "dir": tmp_path}


async def _card(card_id: int) -> PollDevice:
    async with async_session_factory() as session:
        return await session.get(PollDevice, card_id)


async def _set(card_id: int, **values) -> None:
    async with async_session_factory() as session:
        card = await session.get(PollDevice, card_id)
        for key, value in values.items():
            setattr(card, key, value)
        await session.commit()


async def _by_enterprise(enterprise_id: int) -> PollDevice:
    async with async_session_factory() as session:
        return (await session.execute(
            select(PollDevice).where(PollDevice.enterprise_id == enterprise_id)
        )).scalars().one()


def _refused(resp, detail):
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == detail


async def _write_journal(fleet, card_id, written: datetime | None = None):
    card = await _card(card_id)
    path = poll_journal.journal_path(fleet["dir"], card.enterprise_id, card.id)
    poll_journal.start(path, "Сеанс")
    if written is not None:
        for target in (path, poll_journal.debug_path(path)):
            os.utime(target, (written.timestamp(), written.timestamp()))


@pytest.fixture(params=["admin", "viewer"])
def full(request):
    """Picks which of the two unrestricted clients a test uses."""
    return request.param


@pytest_asyncio.fixture
async def full_client(full, admin_client, viewer_client):
    return admin_client if full == "admin" else viewer_client


class TestDevices:
    async def test_unrestricted_list(self, full_client, fleet):
        listed = (await full_client.get("/polling/devices")).json()
        assert {c["id"] for c in listed} == set(fleet["cards"].values())

    async def test_restricted_list(self, scoped_viewer_client, fleet):
        resp = await scoped_viewer_client.get("/polling/devices")
        assert resp.status_code == 200
        assert {c["id"] for c in resp.json()} == {fleet["cards"][n] for n in OWN}

    async def test_unrestricted_poll_and_cancel(self, full_client, fleet):
        for card_id in fleet["cards"].values():
            resp = await full_client.post(f"/polling/devices/{card_id}/poll")
            assert resp.status_code == 202, resp.text
            assert (await _card(card_id)).manual_requested_at is not None
            resp = await full_client.post(f"/polling/devices/{card_id}/poll?cancel=true")
            assert resp.status_code == 202, resp.text
            assert (await _card(card_id)).manual_requested_at is None

    @pytest.mark.parametrize("name", OWN)
    async def test_restricted_own(self, scoped_viewer_client, fleet, name):
        card_id = fleet["cards"][name]
        resp = await scoped_viewer_client.post(f"/polling/devices/{card_id}/poll")
        assert resp.status_code == 202, resp.text
        assert (await _card(card_id)).manual_requested_at is not None
        resp = await scoped_viewer_client.post(f"/polling/devices/{card_id}/poll?cancel=true")
        assert resp.status_code == 202, resp.text
        assert (await _card(card_id)).manual_requested_at is None

    @pytest.mark.parametrize("name", HIDDEN)
    async def test_restricted_hidden(self, scoped_viewer_client, fleet, name):
        card_id = fleet["cards"][name]
        _refused(await scoped_viewer_client.post(f"/polling/devices/{card_id}/poll"), NO_CARD)
        card = await _card(card_id)
        assert card.manual_requested_at is None and card.manual_requested_by is None

        pending = datetime(2026, 1, 1, 12)
        await _set(card_id, manual_requested_at=pending)
        _refused(await scoped_viewer_client.post(
            f"/polling/devices/{card_id}/poll?cancel=true"), NO_CARD)
        card = await _card(card_id)
        assert card.manual_requested_at == pending and card.cancel_requested_at is None


@pytest.mark.parametrize("log", ["last", "debug"])
class TestJournals:
    async def _read(self, client, fleet, name, log):
        return await client.get(f"/polling/devices/{fleet['cards'][name]}/log/{log}")

    async def test_unrestricted(self, full_client, fleet, log):
        for name, card_id in fleet["cards"].items():
            await _write_journal(fleet, card_id)
            resp = await self._read(full_client, fleet, name, log)
            assert resp.status_code == 200 and "Сеанс" in resp.json()["text"], name

    async def test_restricted(self, scoped_viewer_client, fleet, log):
        for name, card_id in fleet["cards"].items():
            # No journal yet: the card is judged by where it stands now.
            resp = await self._read(scoped_viewer_client, fleet, name, log)
            assert resp.status_code == (200 if name in OWN else 404), name
            await _write_journal(fleet, card_id)
            resp = await self._read(scoped_viewer_client, fleet, name, log)
            if name in OWN:
                assert "Сеанс" in resp.json()["text"], name
            else:
                _refused(resp, NO_CARD)

    async def test_a_moved_corrector_leaves_its_old_journal_behind(
        self, scoped_viewer_client, admin_client, fleet, log
    ):
        before, after = datetime(2024, 5, 31, 12), datetime(2024, 6, 2, 12)
        for name, written, status in (
            ("moved_away", before, 200), ("moved_away", after, 404),
            ("moved_here", before, 404), ("moved_here", after, 200),
        ):
            await _write_journal(fleet, fleet["cards"][name], written)
            resp = await self._read(scoped_viewer_client, fleet, name, log)
            assert resp.status_code == status, (name, written)
            assert (await self._read(admin_client, fleet, name, log)).status_code == 200


class TestEnterprises:
    async def test_unrestricted(self, full_client, fleet):
        for enterprise_id in fleet["enterprises"].values():
            path = f"/polling/enterprises/{enterprise_id}/poll"
            assert (await full_client.get(path)).json()["status"] == "idle"
            assert (await full_client.post(path)).status_code == 202
            assert (await full_client.get(path)).json()["status"] == "waiting"
            resp = await full_client.post(f"{path}/cancel")
            assert resp.status_code == 200 and resp.json()["outcome"] == "queued"
            assert (await _by_enterprise(enterprise_id)).manual_requested_at is None

    async def test_restricted_own(self, scoped_viewer_client, fleet):
        path = f"/polling/enterprises/{fleet['enterprises']['1']}/poll"
        assert (await scoped_viewer_client.post(path)).status_code == 202
        assert (await scoped_viewer_client.get(path)).json()["status"] == "waiting"
        resp = await scoped_viewer_client.post(f"{path}/cancel")
        assert resp.status_code == 200 and resp.json()["outcome"] == "queued"

    @pytest.mark.parametrize("name", ["2", "_none"])
    async def test_restricted_hidden(self, scoped_viewer_client, fleet, name):
        enterprise_id = fleet["enterprises"][name]
        path = f"/polling/enterprises/{enterprise_id}/poll"
        _refused(await scoped_viewer_client.get(path), NO_ENTERPRISE)
        _refused(await scoped_viewer_client.post(path), NO_ENTERPRISE)
        card = await _by_enterprise(enterprise_id)
        assert card.manual_requested_at is None

        # Queued, then already on the line: neither is stopped.
        pending = datetime(2026, 1, 1, 12)
        await _set(card.id, manual_requested_at=pending)
        _refused(await scoped_viewer_client.post(f"{path}/cancel"), NO_ENTERPRISE)
        async with async_session_factory() as session:
            agent_id = (await session.execute(select(PollAgent.id))).scalar_one()
        await _set(card.id, polling_agent_id=agent_id)
        _refused(await scoped_viewer_client.post(f"{path}/cancel"), NO_ENTERPRISE)
        card = await _card(card.id)
        assert card.manual_requested_at == pending and card.cancel_requested_at is None

    async def test_restricted_unknown_enterprise(self, scoped_viewer_client, fleet):
        path = "/polling/enterprises/999999/poll"
        _refused(await scoped_viewer_client.get(path), NO_ENTERPRISE)
        _refused(await scoped_viewer_client.post(path), NO_ENTERPRISE)
        _refused(await scoped_viewer_client.post(f"{path}/cancel"), NO_ENTERPRISE)


class TestDpdStream:
    @pytest_asyncio.fixture
    async def dpd(self, mocker):
        """Stands in for DPD and, like the real fetch, writes what it read."""
        async def fetch(devices, date_from, date_to, period_type, events_cb, live):
            async with async_session_factory() as session:
                for device in devices:
                    session.add(
                        DpdDailyArchive(device_id=device["device_id"], day=date_from.date())
                        if period_type == "daily" else
                        DpdHourlyArchive(device_id=device["device_id"], stamp=date_from))
                await session.commit()
            events_cb({"type": "written", "inserted": len(devices), "updated": 0})
            return []

        return mocker.patch("backend.api.endpoints.enterprise_ep.fetch_dpd_volumes",
                            side_effect=fetch)

    @staticmethod
    async def _rows() -> int:
        async with async_session_factory() as session:
            return sum([(await session.execute(
                select(func.count()).select_from(table))).scalar_one()
                for table in (DpdDailyArchive, DpdHourlyArchive)])

    @staticmethod
    async def _poll(client, enterprise_id, **dates):
        return await client.get("/enterprise/poll/stream",
                                params={"enterprise_id": enterprise_id, **dates})

    async def _polled(self, client, enterprise_id, dpd):
        before = await self._rows()
        resp = await self._poll(client, enterprise_id,
                                from_date="2024-12-25", to_date="2024-12-25")
        assert resp.status_code == 200, resp.text
        assert json.loads(resp.text.splitlines()[-1]) == {
            "type": "done", "stored": {"daily": 1, "hourly": 1}}
        assert await self._rows() == before + 2

    async def test_unrestricted(self, full_client, fleet, dpd):
        for enterprise_id in fleet["enterprises"].values():
            await self._polled(full_client, enterprise_id, dpd)

    async def test_restricted_own(self, scoped_viewer_client, fleet, dpd):
        await self._polled(scoped_viewer_client, fleet["enterprises"]["1"], dpd)

    async def test_restricted_hidden(self, scoped_viewer_client, fleet, dpd):
        for enterprise_id in (fleet["enterprises"]["2"], fleet["enterprises"]["_none"], 999999):
            for dates in ({}, {"from_date": "2024-12-25", "to_date": "2024-12-25"}):
                _refused(await self._poll(scoped_viewer_client, enterprise_id, **dates),
                         NO_ENTERPRISE)
        dpd.assert_not_called()
        assert await self._rows() == 0
