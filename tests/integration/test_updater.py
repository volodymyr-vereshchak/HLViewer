"""Updater plumbing: the DB-backed update_job lock (single row, id=1). The
/update_data/ endpoints are exercised with update_hostlibs mocked.
"""

import pytest_asyncio
import sqlalchemy as sa

from backend.db.engine import async_session_factory
from backend.db.models import UpdateJob
from backend.hl_engine import update_job_lock


@pytest_asyncio.fixture
async def update_job_row(clean_db):
    """The single update_job row (id=1). In production it is seeded by the
    Alembic migration; the test schema is built from metadata, so insert it."""
    async with async_session_factory() as session:
        session.add(UpdateJob(id=1, status="idle"))
        await session.commit()


async def _mark_stale():
    """Age the heartbeat past STALE_SECONDS."""
    async with async_session_factory() as session:
        await session.execute(
            sa.text(
                "UPDATE update_job SET updated_at = now() - make_interval("
                "secs => :age) WHERE id = 1"
            ),
            {"age": update_job_lock.STALE_SECONDS + 60},
        )
        await session.commit()


@pytest_asyncio.fixture
async def active_path(update_job_row):
    """An update by hand is refused without one (see test_update_reasons)."""
    from backend.db.models import GrmuBranch, Lumg, LumgDataPath

    async with async_session_factory() as session:
        branch = GrmuBranch(name="Філія")
        session.add(branch)
        await session.flush()
        lumg = Lumg(name="ЛУМГ", branch_id=branch.id)
        session.add(lumg)
        await session.flush()
        session.add(LumgDataPath(lumg_id=lumg.id, path="/data/lumg", active=True))
        await session.commit()


class TestUpdateJobLock:
    async def test_acquire_and_duplicate_guard(self, update_job_row):
        assert await update_job_lock.acquire() is not None
        # a second worker must NOT win while the job is running and fresh
        assert await update_job_lock.acquire() is None

    async def test_stale_job_can_be_taken_over(self, update_job_row):
        assert await update_job_lock.acquire() is not None
        await _mark_stale()
        assert await update_job_lock.acquire() is not None

    async def test_finalize_does_not_close_a_takeover(self, update_job_row):
        """The run that was replaced must not close the run that replaced it.

        A hung process whose lock was taken over used to write its own status
        over the new run — after which acquire() succeeds again and two hostlib
        updates go at once, which is what this lock exists to prevent. Status
        alone cannot tell the two apart: both of them are 'running'.
        """
        token_a = await update_job_lock.acquire()
        assert token_a is not None
        await _mark_stale()
        token_b = await update_job_lock.acquire()               # takes over
        assert token_b is not None and token_b != token_a

        # A wakes up and finishes, still holding its own token.
        await update_job_lock.finalize("done", None, {}, token_a)

        state = await update_job_lock.read()
        assert state["status"] == "running", "B's run was closed by A"
        assert await update_job_lock.acquire() is None, "the lock was released"

    async def test_heartbeat_of_a_replaced_run_does_not_hold_the_lock(
        self, update_job_row
    ):
        """A's heartbeat must not keep B's lock warm — or refresh a lock that
        is no longer A's, hiding B's own staleness."""
        token_a = await update_job_lock.acquire()
        await _mark_stale()
        token_b = await update_job_lock.acquire()
        await _mark_stale()

        await update_job_lock.heartbeat({"files": 1}, token_a)

        # Still stale from B's point of view, so B's lock can be taken over.
        assert await update_job_lock.acquire() is not None
        assert token_b is not None

    async def test_finalize_closes_its_own_run(self, update_job_row):
        token = await update_job_lock.acquire()
        assert token is not None
        await update_job_lock.finalize("done", None, {"files": 3}, token)

        state = await update_job_lock.read()
        assert state["status"] == "done"
        assert await update_job_lock.acquire() is not None

    async def test_read_stale_running_reports_error(self, update_job_row):
        await update_job_lock.acquire()
        await _mark_stale()
        state = await update_job_lock.read()
        assert state["status"] == "error"
        assert "перервано" in state["error"]

    async def test_read_without_row_defaults_to_idle(self, clean_db):
        state = await update_job_lock.read()
        assert state["status"] == "idle"

    async def test_run_job_success_persists_progress(self, update_job_row):
        await update_job_lock.acquire()

        async def work(session, progress):
            progress["7"] = {"status": "done", "counts": {"hourly": 3}}

        await update_job_lock.run_job(work)
        state = await update_job_lock.read()
        assert state["status"] == "done"
        assert state["error"] is None
        assert state["lumgs"] == {"7": {"status": "done", "counts": {"hourly": 3}}}

    async def test_run_job_failure_records_error(self, update_job_row):
        await update_job_lock.acquire()

        async def work(session, progress):
            raise RuntimeError("диск недоступний")

        await update_job_lock.run_job(work)
        state = await update_job_lock.read()
        assert state["status"] == "error"
        assert "диск недоступний" in state["error"]

    async def test_heartbeat_noop_when_not_running(self, update_job_row):
        # finished job must not be resurrected by a late heartbeat
        await update_job_lock.acquire()
        await update_job_lock.finalize("done", None, {})
        await update_job_lock.heartbeat({"9": {"status": "running"}})
        state = await update_job_lock.read()
        assert state["status"] == "done"
        assert state["lumgs"] == {}

    async def test_run_guarded_update_skips_when_busy(self, update_job_row):
        await update_job_lock.acquire()
        ran = []

        async def work(session, progress):
            ran.append(True)

        assert await update_job_lock.run_guarded_update(work) is False
        assert ran == []


class TestUpdateEndpoints:
    async def test_update_data_runs_mocked_job(
        self, admin_client, active_path, mocker
    ):
        called = mocker.AsyncMock()
        mocker.patch("backend.api.endpoints.root_ep.update_hostlibs", called)

        resp = await admin_client.post("/update_data/")
        assert resp.status_code == 202
        called.assert_awaited_once()

        # background task has completed by the time the transport returns
        status = (await admin_client.get("/update_data/status")).json()
        assert status["status"] == "done"

    async def test_update_data_429_when_running(self, admin_client, active_path):
        assert await update_job_lock.acquire() is not None
        resp = await admin_client.post("/update_data/")
        assert resp.status_code == 429

    async def test_reset_forces_idle(self, admin_client, update_job_row):
        await update_job_lock.acquire()
        resp = await admin_client.post("/update_data/reset")
        assert resp.status_code == 200
        assert resp.json()["status"] == "idle"
