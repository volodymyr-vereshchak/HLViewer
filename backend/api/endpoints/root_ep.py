import sqlalchemy as sa
from fastapi import APIRouter, Depends, BackgroundTasks, status, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.endpoints.auth_ep import get_current_user
from backend.db.engine import get_session
from backend.db.preload_db.preload_db import preload_db
from backend.hl_engine.main import update_hostlibs, update_direct
from backend.hl_engine import update_job_lock
from backend.services import hostlib_update
from utils.logger import logger_setup


class DirectUpdateBody(BaseModel):
    lumg_id: int
    path: str


class RootRouter:
    """Hostlib-update endpoints.

    The update job state lives in the single-row `update_job` table (not in
    process memory) so that all uvicorn workers share one consistent view —
    status polls, the duplicate-update guard, and per-LUMG progress all agree
    regardless of which worker handles a given request.
    """

    def __init__(self):
        self.router = APIRouter(dependencies=[Depends(get_current_user)])
        self.logger = logger_setup("backend")
        self.router.add_api_route(
            path="/update_data/",
            endpoint=self.update_data,
            tags=["root"],
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
        )
        self.router.add_api_route(
            path="/update_data/status",
            endpoint=self.update_status,
            tags=["root"],
            methods=["GET"],
            status_code=status.HTTP_200_OK,
        )
        self.router.add_api_route(
            path="/update_data/reset",
            endpoint=self.reset_update_status,
            tags=["root"],
            methods=["POST"],
            status_code=status.HTTP_200_OK,
        )
        self.router.add_api_route(
            path="/update_data/direct",
            endpoint=self.update_data_direct,
            tags=["root"],
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
        )
        self.router.add_api_route(
            path="/update_data/{lumg_id}",
            endpoint=self.update_data_for_lumg,
            tags=["root"],
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
        )
        self.router.add_api_route(
            path="/preload_data/",
            endpoint=preload_db,
            tags=["root"],
            methods=["POST"],
            status_code=status.HTTP_201_CREATED,
        )

    # ── Shared job-state helpers (DB-backed) ──────────────────────────────────
    # The actual implementation lives in `backend.hl_engine.update_job_lock` so
    # that the standalone scheduler/poller process shares the exact same lock,
    # heartbeat and progress logic. These are thin delegators kept for the
    # endpoints below.

    async def _acquire(self, lumg_id: int | None = None) -> str | None:
        """The run token, or None when another update already holds the lock.
        Falsy on failure, so `if not await self._acquire()` still reads right."""
        return await update_job_lock.acquire(lumg_id)

    async def _read(self) -> dict:
        return await update_job_lock.read()

    async def _run_job(self, work, token: str | None = None) -> None:
        await update_job_lock.run_job(work, token)

    @staticmethod
    async def _check(check) -> None:
        """Before the lock: what cannot run is not started."""
        try:
            await check
        except hostlib_update.UpdateRefused as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)

    # ── Endpoints ─────────────────────────────────────────────────────────────

    async def update_data(self, background_tasks: BackgroundTasks):
        await self._check(hostlib_update.check_update())
        token = await self._acquire()
        if not token:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Оновлення вже виконується. Зачекайте завершення.",
            )

        async def work(session, progress):
            await update_hostlibs(session=session, progress=progress)

        background_tasks.add_task(self._run_job, work, token)
        return await self._read()

    async def update_data_for_lumg(self, lumg_id: int, background_tasks: BackgroundTasks):
        await self._check(hostlib_update.check_update(lumg_id))
        token = await self._acquire(lumg_id=lumg_id)
        if not token:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Оновлення вже виконується. Зачекайте завершення.",
            )

        async def work(session, progress):
            await update_hostlibs(session=session, lumg_id=lumg_id, progress=progress)

        background_tasks.add_task(self._run_job, work, token)
        return await self._read()

    async def update_data_direct(self, body: DirectUpdateBody, background_tasks: BackgroundTasks):
        await self._check(hostlib_update.check_direct(body.lumg_id, body.path))
        token = await self._acquire(lumg_id=body.lumg_id)
        if not token:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Оновлення вже виконується. Зачекайте завершення.",
            )

        async def work(session, progress):
            await update_direct(path=body.path, lumg_id=body.lumg_id, session=session, progress=progress)

        background_tasks.add_task(self._run_job, work, token)
        return await self._read()

    async def update_status(self):
        return await self._read()

    async def reset_update_status(self, session: AsyncSession = Depends(get_session)):
        """Force the job back to idle — instant manual recovery if it ever hangs."""
        await session.execute(
            sa.text(
                """
                UPDATE update_job
                SET status = 'idle',
                    error = 'Скинуто адміністратором',
                    finished_at = now(),
                    updated_at = now()
                WHERE id = 1
                """
            )
        )
        await session.commit()
        return await self._read()


root_router = RootRouter().router
