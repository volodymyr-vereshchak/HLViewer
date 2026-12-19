"""
Enterprise Volumes API Endpoint

Provides endpoints for fetching enterprise volume data from DPD API,
aggregating by line_id and date, and CRUD management of enterprise records.
"""

import asyncio
import json
import logging
import pandas as pd
from datetime import date, datetime
from typing import Dict, List, Optional
from pydantic import BaseModel
from fastapi import APIRouter, Depends, Query, status, HTTPException, UploadFile, File
from backend.api.endpoints.auth_ep import LineScope, get_branch_filter, get_line_scope
from backend.api.endpoints.enterprise_virtual_ep import resolve_virtual_devices
from fastapi.responses import StreamingResponse

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.engine import get_session
from backend.db.dao.dpd_archive_dao import DpdArchiveDao
from backend.db.dao.enterprise_dao import EnterpriseDao
from backend.services import archive_cleanup, dpd_archive_refresh, poll_access
from backend.db.models.enterprise_model import (
    Enterprise,
    EnterpriseCreate,
    EnterpriseDeviceIn,
    EnterpriseDeviceRead,
    EnterpriseRead,
    EnterpriseUpdate,
)
from backend.services import device_history
from backend.db.models.enterprise_models import (
    ArchiveSchedule,
    EnterpriseVolumeResponse,
    EnterpriseVolumeError,
    EnterpriseMapping
)
from backend.services import enterprise_excel
from backend.services.enterprise_mappings import (
    get_assignments_for_device_db,
    get_assignments_for_device_id_db,
    get_assignments_for_enterprise_db,
    get_devices_for_lines_db,
    load_mappings,
)
from backend.services.dpd_client import MissingCredentials
from backend.services.enterprise_volume_service import (
    aggregate_volumes,
    fetch_dpd_volumes,
    parse_date_range,
    request_window,
)

logger = logging.getLogger(__name__)

# Strong refs to detached poll-cleanup tasks (bare create_task results may be
# garbage-collected before completion).
_poll_reapers: set = set()

# Same, for the detached archive refresh started by the manual trigger.
_detached_refreshes: set = set()


def _check_inactive_scope(virtual: bool, include_inactive: bool) -> None:
    """A deactivated point may be polled by name, never through a ring.

    Deactivation is what keeps a point out of daily/hourly totals, trends and
    the night report, and those all read through the virtual (ring-resolving)
    path. Silently ignoring the flag there would leave a caller believing it
    got the deactivated points it asked for; refusing says which door the
    manual poll uses.
    """
    if virtual and include_inactive:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "include_inactive не поєднується з virtual=true: деактивовані "
                "підприємства опитуються поточково і не входять у звіти"
            ),
        )


async def _reap_poll(task: "asyncio.Task", reported: bool = False) -> None:
    """Await a (usually cancelled) poll task until it fully unwinds, so its
    transaction rolls back and the branch advisory lock is released.

    Runs DETACHED from the stream generator: awaiting the task inside the
    dying generator's finally can itself be re-cancelled mid-rollback, leaving
    the lock on a leaked connection (prod incident 2026-07-11: one cancelled
    stream wedged its branch for ~50 minutes, queueing every later request).

    `reported` says the generator already awaited this task and logged what it
    raised. Without it the same failure was written down twice, traceback and
    all — 29 pairs in the journal of 21–28.09, which reads like twice as much
    trouble as there was."""
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        if reported:
            return
        logger.exception("Enterprise poll cleanup failed")


def _enterprise_visible(
    branch_id: Optional[int], branch_ids: Optional[List[int]]
) -> bool:
    """The rule the enterprise list applies: a point belongs to its own
    branch, and one without a branch is shown to unrestricted users only."""
    return branch_ids is None or branch_id in branch_ids


def _visible_assignments(devices: List[dict], scope: Optional[LineScope]) -> List[dict]:
    """Assignments found by point or by corrector, narrowed to permitted
    branches. A request by line is scoped by the line instead, so that its
    total stays the total of the whole line."""
    if scope is None:
        return devices
    return [d for d in devices if d["branch_id"] in scope.branch_ids]


class EnterpriseRouter:
    """Router for enterprise volume endpoints."""

    def __init__(self):
        self.router = APIRouter()
        self.router.add_api_route(
            path="/enterprise/volumes/",
            tags=["enterprise"],
            endpoint=self.get_enterprise_volumes,
            methods=["GET"],
            response_model=List[EnterpriseVolumeResponse],
            status_code=status.HTTP_200_OK,
            summary="Get enterprise volume data",
            description=(
                "Fetches volume data for enterprise calculators from DPD API, "
                "aggregated by line_id and date. Returns empty array if no "
                "mappings exist for specified lines."
            ),
            responses={
                200: {
                    "description": "Successfully retrieved enterprise volumes",
                    "model": List[EnterpriseVolumeResponse]
                },
                400: {
                    "description": "Invalid request parameters",
                    "model": EnterpriseVolumeError
                },
                500: {
                    "description": "Server error (e.g., mappings file not found)",
                    "model": EnterpriseVolumeError
                },
                503: {
                    "description": "DPD API unavailable",
                    "model": EnterpriseVolumeError
                }
            }
        )
        self.router.add_api_route(
            path="/enterprise/mappings/",
            tags=["enterprise"],
            endpoint=self.get_all_enterprises_excel,
            methods=["GET"],
            response_model=List[EnterpriseMapping],
            status_code=status.HTTP_200_OK,
            summary="Get all enterprise mappings (Excel source)",
            description=(
                "Returns list of all enterprises from Excel mappings with their device "
                "information and active status. Legacy endpoint."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/poll/stream",
            tags=["enterprise"],
            endpoint=self.stream_enterprise_poll,
            methods=["GET"],
            summary="Poll one enterprise from DPD into the archive",
            description=(
                "Fetching, not reading: both granularities for the whole range "
                "are polled from the DPD API and written to the archive, and "
                "what comes back is how many records landed — not a table. "
                "Viewing the archive is a separate screen and a separate "
                "request, because the two are separate questions: one is "
                "«піди візьми дані», the other «покажи, що є»."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/volumes/stream",
            tags=["enterprise"],
            endpoint=self.stream_enterprise_volumes,
            methods=["GET"],
            summary="Enterprise volumes with NDJSON progress stream",
            description=(
                "Same data as /enterprise/volumes/ (or /enterprise/volumes_virtual/ "
                "with virtual=true), but the response is an application/x-ndjson "
                "stream: one JSON event per line — status/progress/ping while the "
                "DPD poll runs, then a final result (or error) event."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/events/stream",
            tags=["enterprise"],
            endpoint=self.stream_enterprise_events,
            methods=["GET"],
            summary="Enterprise alarms/interventions with NDJSON progress stream",
            description=(
                "Alarms (kind=accidents) or interventions (kind=interventions) "
                "of the branch's enterprise devices, read live from DPD and "
                "aggregated per event type. Nothing is stored. The response is "
                "an application/x-ndjson stream: status/progress/ping events "
                "while the poll runs, then a final result (or error) event."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/cache/",
            tags=["enterprise"],
            endpoint=self.clear_dpd_archive,
            methods=["DELETE"],
            status_code=status.HTTP_200_OK,
            summary="Wipe every enterprise archive",
            description=(
                "Deletes both archive tables and the coverage registry — ALL "
                "of it, including the rows a modem polled over GSM, which is "
                "why the button for it sits with the enterprises and not with "
                "the DPD credentials. What DPD still has comes back only for "
                "the period somebody re-reads (the routine refresh reloads "
                "its window, nothing older); what a modem read does not come "
                "back at all, because the corrector keeps weeks, not years. "
                "Admin-only (the auth middleware requires the admin role for "
                "any DELETE)."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/archive/refresh",
            tags=["enterprise"],
            endpoint=self.trigger_archive_refresh,
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
            summary="Manually refresh the DPD archive now",
            description=(
                "Starts the same job the scheduler runs at DPD_REFRESH_TIMES: "
                "top every enterprise's archive up from where it ends. "
                "409 when a refresh is already running. Admin-only (POST)."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/archive/reread",
            tags=["enterprise"],
            endpoint=self.reread_archive,
            methods=["POST"],
            status_code=status.HTTP_202_ACCEPTED,
            summary="Re-read the DPD archive over a chosen period",
            description=(
                "The same work as the scheduled refresh, but over the period "
                "given and for every device regardless of what is stored. "
                "This is what closes a stretch DPD never delivered: a read of "
                "the archive never calls the API, and the routine run only "
                "asks for what follows the newest stored period. Long — every "
                "enterprise of every branch with credentials, daily and "
                "hourly, over the whole period. "
                "Admin-only; shares the refresh job, so the card shows its "
                "progress and a second run is refused while it runs."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/archive/refresh/status",
            tags=["enterprise"],
            endpoint=self.archive_refresh_status,
            methods=["GET"],
            summary="DPD archive refresh status",
        )
        self.router.add_api_route(
            path="/enterprise/{enterprise_id}/archive/preview",
            tags=["enterprise"],
            endpoint=self.preview_archive_purge,
            methods=["GET"],
            summary="How many archive rows a purge would remove",
            description=(
                "Counts, removes nothing. The range is clipped to each "
                "corrector's own window at this point, so a device that moved "
                "here later keeps the rows it made elsewhere."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/{enterprise_id}/archive",
            tags=["enterprise"],
            endpoint=self.purge_archive,
            methods=["DELETE"],
            summary="Remove this point's archive rows in a date range",
            description=(
                "Both granularities. Admin-only (the auth middleware requires "
                "the admin role for any DELETE). Deleting the newest rows "
                "makes the next refresh ask for them again; deleting a "
                "stretch in the middle leaves it gone until that period is "
                "re-read, because a refresh only follows the newest row."
            ),
        )
        self.router.add_api_route(
            path="/enterprise/archive/refresh/schedule",
            tags=["enterprise"],
            endpoint=self.set_archive_refresh_schedule,
            methods=["PUT"],
            status_code=status.HTTP_200_OK,
            summary="Set the local times the DPD archive refreshes at",
            description=(
                "Replaces the schedule with the given list of HH:MM times "
                "(any number of them); the scheduler picks it up on its next "
                "tick, no restart. An empty list restores the default from "
                "DPD_REFRESH_TIMES. Returns the schedule that now applies. "
                "Admin-only (PUT)."
            ),
        )


    async def preview_archive_purge(
        self,
        enterprise_id: int,
        from_date: Optional[str] = Query(
            None, description="Перший день (YYYY-MM-DD). Порожньо — від початку"),
        to_date: Optional[str] = Query(
            None, description="Останній день, включно. Порожньо — до кінця"),
        branch_ids: list[int] | None = Depends(get_branch_filter),
        session: AsyncSession = Depends(get_session),
    ) -> Dict:
        """What a purge of this range would take. Counts only."""
        if branch_ids is not None:
            ent = await EnterpriseDao(session=session).get_by_id(enterprise_id)
            if ent is None or not _enterprise_visible(ent.branch_id, branch_ids):
                raise HTTPException(status_code=404, detail="Підприємство не знайдено")
        since, until = self._purge_bounds(from_date, to_date)
        return await archive_cleanup.preview(session, enterprise_id, since, until)

    async def purge_archive(
        self,
        enterprise_id: int,
        from_date: Optional[str] = Query(
            None, description="Перший день (YYYY-MM-DD). Порожньо — від початку"),
        to_date: Optional[str] = Query(
            None, description="Останній день, включно. Порожньо — до кінця"),
        session: AsyncSession = Depends(get_session),
    ) -> Dict:
        """Remove this point's archive rows in that range.

        Deliberate and irreversible, which is why the screen that calls it
        shows the count first: the numbers come back from DPD only where DPD
        still has them.
        """
        since, until = self._purge_bounds(from_date, to_date)
        removed = await archive_cleanup.purge(session, enterprise_id, since, until)
        await session.commit()
        return removed

    @staticmethod
    def _purge_bounds(from_date: Optional[str], to_date: Optional[str]):
        """The two dates as gas-day bounds, either of which may be absent.

        Neither given means the whole archive of the point: the case where the
        readings were wrong end to end and there is nothing to keep. One given
        is open at the other end, which is how "everything before we noticed"
        and "everything since the swap" are said.
        """
        if from_date and to_date:
            return archive_cleanup.day_bounds(
                *(moment.date() for moment in parse_date_range(from_date, to_date))
            )
        if from_date:
            since, _ = archive_cleanup.day_bounds(
                *(moment.date() for moment in parse_date_range(from_date, from_date))
            )
            return since, None
        if to_date:
            _, until = archive_cleanup.day_bounds(
                *(moment.date() for moment in parse_date_range(to_date, to_date))
            )
            return None, until
        return None, None

    async def stream_enterprise_poll(
        self,
        enterprise_id: int = Query(..., description="Підприємство, яке опитуємо"),
        from_date: Optional[str] = Query(None, description="Start date (YYYY-MM-DD)"),
        to_date: Optional[str] = Query(None, description="End date (YYYY-MM-DD)"),
        session: AsyncSession = Depends(get_session),
        branch_ids: Optional[List[int]] = Depends(get_branch_filter),
    ) -> StreamingResponse:
        """Poll one enterprise from DPD and store what comes back.

        Both granularities, always. An operator who polled only the daily
        archive and looked at the hourly one an hour later would find a hole
        and no way to tell it from a corrector that had stopped reporting.

        Without dates the server picks them, which is the normal case: from
        where this point's archive ends to tomorrow, and from the start of 2024
        for a point that has nothing. The window is not a question for the
        operator — getting it wrong leaves holes — and it is decided here
        rather than in the browser because this is where the archive is.
        """
        from backend.db.models.enterprise_model import Enterprise
        from backend.services.enterprise_mappings import _query_assignments_db

        if not await poll_access.enterprise_permitted(session, enterprise_id, branch_ids):
            raise HTTPException(status_code=404, detail="Підприємство не знайдено")

        if from_date and to_date:
            date_from, date_to = parse_date_range(from_date, to_date)
        else:
            since, until = await archive_cleanup.poll_range(session, enterprise_id)
            date_from = datetime.combine(since, datetime.min.time())
            date_to = datetime.combine(until, datetime.min.time())
        devices = await _query_assignments_db(
            session,
            Enterprise.id == enterprise_id,
            range_from=date_from,
            range_to=date_to,
            # The poll screen is the one place a deactivated point may still be
            # read: somebody is looking at it precisely because it stopped.
            include_inactive=True,
        )
        not_on_dpd: list[str] = []
        if not devices:
            not_on_dpd = await self._models_not_on_dpd(session, enterprise_id, date_from, date_to)
        return StreamingResponse(
            self._poll_events(devices, date_from, date_to, not_on_dpd),
            media_type="application/x-ndjson",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    @staticmethod
    async def _models_not_on_dpd(session, enterprise_id, date_from, date_to) -> list[str]:
        """The models fitted at the point in the period that ДПД has no codes
        for — an Ізодром, read by modem only. Asking the Радміртех server
        about such a point finds nothing to poll, and «no correctors fitted»
        would be untrue: there is one, of a kind that server does not read."""
        from sqlalchemy import select
        from backend.db.models.device_catalog_model import CorectorType, Manufacturer
        from backend.db.models.enterprise_model import Enterprise
        from backend.services.enterprise_mappings import _query_assignments_db

        fitted = await _query_assignments_db(
            session, Enterprise.id == enterprise_id, range_from=date_from, range_to=date_to,
            include_inactive=True, addressable_only=False,
        )
        device_ids = {a["device_id"] for a in fitted if a["mfDev"] is None or a["typeDev"] is None}
        if not device_ids:
            return []
        from backend.db.models.enterprise_model import DpdDevice
        rows = (await session.execute(
            select(Manufacturer.short_name, CorectorType.model_name)
            .select_from(DpdDevice)
            .join(CorectorType, CorectorType.id == DpdDevice.corector_type_id)
            .join(Manufacturer, Manufacturer.id == CorectorType.manufacturer_id)
            .where(DpdDevice.id.in_(device_ids))
        )).all()
        return sorted({f"{maker} {model}".strip() for maker, model in rows}) or ["без кодів ДПД"]

    @staticmethod
    async def _poll_events(devices, date_from, date_to, not_on_dpd=()):
        """Progress for each granularity, then what was stored.

        Same NDJSON shape the volumes stream uses, so the browser reads both
        with one parser: `progress` while it runs, then one final event.
        """
        from backend.api.main import _sanitize_nan

        def dump(event) -> str:
            return json.dumps(
                _sanitize_nan(event), ensure_ascii=False,
                allow_nan=False, separators=(",", ":"),
            ) + chr(10)

        if not devices:
            if not_on_dpd:
                models = ", ".join(f"«{m}»" for m in not_on_dpd)
                message = (f"Тип приладу {models} через сервер Радміртех не опитується — "
                           "опитайте його через GSM-модем")
            else:
                message = "Немає встановлених корректорів за цей період"
            yield dump({"type": "error", "message": message})
            return

        stored: dict = {}
        for period_type in ("daily", "hourly"):
            queue: asyncio.Queue = asyncio.Queue()
            latest = {"progress": None, "dirty": False}

            fresh = {"inserted": 0, "updated": 0}

            def events_cb(event, _latest=latest, _queue=queue,
                          _period=period_type, _fresh=fresh):
                if event.get("type") == "progress":
                    _latest["progress"] = {**event, "period": _period}
                    _latest["dirty"] = True
                elif event.get("type") == "written":
                    # Several calls can write within one poll — a backfill per
                    # corrector that stood at this point — so they add up.
                    _fresh["inserted"] += event.get("inserted", 0)
                    _fresh["updated"] += event.get("updated", 0)
                else:
                    _queue.put_nowait({**event, "period": _period})

            task = asyncio.create_task(fetch_dpd_volumes(
                devices, date_from, date_to, period_type,
                events_cb=events_cb, live=True,
            ))
            while not task.done():
                await asyncio.sleep(0.1)
                while not queue.empty():
                    yield dump(queue.get_nowait())
                if latest["dirty"]:
                    latest["dirty"] = False
                    yield dump(latest["progress"])
            while not queue.empty():
                yield dump(queue.get_nowait())

            try:
                volumes = task.result()
            except Exception as error:              # noqa: BLE001
                logger.error("DPD poll failed for %s: %s", period_type, error)
                yield dump({
                    "type": "error", "period": period_type, "message": str(error),
                })
                return
            # New rows, not fetched ones. A poll of a month fetches a month
            # every time; what the operator is waiting to hear is how much of
            # it was not already here. Zero is a real answer worth printing —
            # it means the archive was already current, which is different
            # from a poll that failed.
            stored[period_type] = fresh["inserted"]
            yield dump({
                "type": "stored", "period": period_type,
                "records": fresh["inserted"],
                "rewritten": fresh["updated"],
                "fetched": len(volumes),
            })

        yield dump({"type": "done", "stored": stored})

    async def stream_enterprise_volumes(
        self,
        line_id: Optional[List[int]] = Query(default=None, description="Line IDs (physical, or mixed with virtual when virtual=true)"),
        from_date: str = Query(..., description="Start date (YYYY-MM-DD)"),
        to_date: str = Query(..., description="End date (YYYY-MM-DD)"),
        period_type: str = Query(
            default="daily",
            pattern="^(daily|hourly)$",
            description="Data granularity: 'daily' or 'hourly'"
        ),
        virtual: bool = Query(default=False, description="volumes_virtual semantics: resolve virtual lines, report missing volumes as 0"),
        include_devices: bool = Query(default=True, description="Set false to strip per-device breakdowns from the result (reports that only need line totals get a ~100x smaller payload)"),
        serNum: Optional[int] = Query(None, description="Optional: Filter by device serial number"),
        mfDev: Optional[int] = Query(None, description="Optional: Manufacturer code"),
        typeDev: Optional[int] = Query(None, description="Optional: Device type code"),
        chNum: Optional[int] = Query(None, description="Optional: Filter by device channel number"),
        deviceId: Optional[int] = Query(None, description=(
            "Optional: the corrector by its id here (dpd_device.id) — for one ДПД "
            "has no codes for, such as an Ізодром read by modem"
        )),
        enterprise_id: Optional[int] = Query(None, description=(
            "Optional: one point, its correctors as its history stands now. "
            "Takes precedence over every other way of naming devices"
        )),
        live: bool = Query(default=False, description=(
            "Re-poll the DPD API for the whole range first (fresh data); the "
            "archive serves as fallback when the API is unreachable"
        )),
        hours: Optional[List[int]] = Query(default=None, description=(
            "Hourly only: keep just these wall-clock hours (0-23). A report "
            "that reads nine hours of the day never fetches the other fifteen"
        )),
        include_inactive: bool = Query(default=False, description=(
            "Also resolve DEACTIVATED points. Only the manual poll screen asks "
            "for this; rejected together with virtual=true so deactivated "
            "points can never reach a report"
        )),
        scope: LineScope | None = Depends(get_line_scope),
        session: AsyncSession = Depends(get_session),
    ) -> StreamingResponse:
        logger.info(
            f"Streaming enterprise volumes for lines {line_id} "
            f"(virtual={virtual}, live={live}), period {from_date} to {to_date}, "
            f"granularity: {period_type}"
        )
        try:
            date_from, date_to = parse_date_range(from_date, to_date)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid date format: {e}. Use YYYY-MM-DD format."
            )
        if hours and any(h < 0 or h > 23 for h in hours):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="hours must be within 0-23",
            )
        _check_inactive_scope(virtual, include_inactive)

        # Devices are resolved before the stream starts so validation and DB
        # problems still surface as ordinary HTTP errors, not 200 + error event.
        # Assignments are narrowed by the SAME window the read uses, not by the
        # bare dates — an hourly request runs past midnight of the last day.
        win = request_window(date_from, date_to, period_type)
        line_remap = None
        none_volume_as_zero = False
        try:
            if virtual:
                if not line_id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="line_id is required with virtual=true"
                    )
                devices, line_remap = await resolve_virtual_devices(
                    line_id, session, *win, scope=scope,
                )
                none_volume_as_zero = True
            elif enterprise_id is not None:
                # The point itself: what is installed there is looked up here,
                # not taken from a list the browser may have kept since before
                # the history changed.
                devices = _visible_assignments(await get_assignments_for_enterprise_db(
                    enterprise_id, session, range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive,
                ), scope)
            elif line_id:
                # A read: correctors read by modem only (no ДПД codes) are
                # served too; a live poll skips them in fetch_dpd_volumes.
                devices = await get_devices_for_lines_db(
                    line_id if scope is None else scope.keep(line_id),
                    session, range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive, addressable_only=False,
                )
                if serNum is not None and chNum is not None:
                    devices = [d for d in devices if d["serNum"] == serNum and d["chNum"] == chNum]
            elif deviceId is not None:
                devices = _visible_assignments(await get_assignments_for_device_id_db(
                    deviceId, session, range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive,
                ), scope)
            elif None not in (serNum, mfDev, typeDev, chNum):
                devices = _visible_assignments(await get_assignments_for_device_db(
                    serNum, mfDev, typeDev, chNum, session,
                    range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive,
                ), scope)
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Provide enterprise_id, line_id, deviceId or serNum+mfDev+typeDev+chNum"
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error loading enterprise mappings from DB: {e}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

        return StreamingResponse(
            self._volume_events(
                devices, date_from, date_to, period_type,
                line_remap, none_volume_as_zero, include_devices, live, hours,
            ),
            media_type="application/x-ndjson",
            # nginx honors this per-response: events reach the browser as they
            # happen instead of being buffered — no nginx config change needed.
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    @staticmethod
    async def _volume_events(
        devices, date_from, date_to, period_type,
        line_remap, none_volume_as_zero, include_devices=True, live=False,
        hours=None,
    ):
        """NDJSON event generator around fetch_dpd_volumes.

        The poll pushes events through a non-blocking callback: progress goes
        into a single latest-value slot (only the newest counter matters, so a
        slow client merely skips intermediate values and can never slow the
        poll down), rare status events go into a queue. This generator drains
        both at <=10 events/s and pings on silent stretches (waiting for the
        branch advisory lock) so proxies don't drop the connection."""
        # Deferred import: backend.api.main imports this module at startup.
        from backend.api.main import _sanitize_nan

        def dump(event) -> str:
            return json.dumps(
                _sanitize_nan(event), ensure_ascii=False,
                allow_nan=False, separators=(",", ":"),
            ) + "\n"

        if not devices:
            yield dump({"type": "result", "data": []})
            return

        queue: asyncio.Queue = asyncio.Queue()
        latest = {"progress": None, "dirty": False}

        def events_cb(event):
            if event.get("type") == "progress":
                latest["progress"] = event
                latest["dirty"] = True
            else:
                queue.put_nowait(event)

        async def run():
            volumes = await fetch_dpd_volumes(
                devices, date_from, date_to, period_type,
                events_cb=events_cb, live=live, hours=hours,
            )
            return aggregate_volumes(
                volumes, devices, period_type,
                line_remap=line_remap,
                none_volume_as_zero=none_volume_as_zero,
                include_devices=include_devices,
            )

        task = asyncio.create_task(run())
        silent = 0.0
        #: Whether the failure below has already been written to the journal.
        reported = False
        try:
            while True:
                # Status events first (they are emitted before the progress
                # counter they precede logically), then the coalesced progress.
                try:
                    event = queue.get_nowait()
                except asyncio.QueueEmpty:
                    event = None
                if event is not None:
                    silent = 0.0
                    yield dump(event)
                    continue
                if latest["dirty"]:
                    latest["dirty"] = False
                    silent = 0.0
                    yield dump(latest["progress"])
                    continue
                if task.done():
                    break
                await asyncio.sleep(0.1)
                silent += 0.1
                if silent >= 15.0:
                    silent = 0.0
                    yield dump({"type": "ping"})
            # Flush whatever arrived between the last drain and task completion.
            while True:
                try:
                    yield dump(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            if latest["dirty"]:
                yield dump(latest["progress"])
            result = await task
            # Serialize with the pydantic core (jsonable_encoder walked ~118k
            # nested device objects in pure Python — minutes on prod) and off
            # the event loop, so a big result cannot stall the whole worker.
            yield await asyncio.to_thread(
                lambda: dump({
                    "type": "result",
                    "data": [r.model_dump(mode="json") for r in result],
                })
            )
        except asyncio.CancelledError:
            # Client went away; the poll is reaped in the finally below.
            logger.info("Enterprise volume stream cancelled by client")
            raise
        except MissingCredentials as e:
            # Not a fault of this request: a branch nobody has finished setting
            # up. One line, in band, without a traceback.
            logger.warning("%s", e)
            reported = True
            yield dump({"type": "error", "detail": str(e)})
        except Exception as e:
            # The response is already streaming with status 200, so failures
            # can only be reported in-band.
            logger.exception("Enterprise volume stream failed")
            reported = True
            yield dump({"type": "error", "detail": str(e)})
        finally:
            task.cancel()
            # Never await the unwind here: this generator may be dying under
            # cancellation and the await would be interrupted mid-rollback,
            # leaking the branch advisory lock. A detached reaper waits it out.
            reaper = asyncio.create_task(_reap_poll(task, reported))
            _poll_reapers.add(reaper)
            reaper.add_done_callback(_poll_reapers.discard)

    async def stream_enterprise_events(
        self,
        branch_id: int = Query(..., description="Branch whose enterprises to check (DPD credentials are per branch)"),
        from_date: str = Query(..., description="Start date (YYYY-MM-DD)"),
        to_date: str = Query(..., description="End date (YYYY-MM-DD)"),
        kind: str = Query(
            default="accidents",
            pattern="^(accidents|interventions)$",
            description="Which journal to read",
        ),
        branch_ids: list[int] | None = Depends(get_branch_filter),
        session: AsyncSession = Depends(get_session),
    ) -> StreamingResponse:
        if branch_ids is not None and branch_id not in branch_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Немає доступу до цієї філії",
            )
        try:
            date_from, date_to = parse_date_range(from_date, to_date)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid date format: {e}. Use YYYY-MM-DD format.",
            )
        logger.info(
            "Streaming enterprise %s for branch %s, %s to %s",
            kind, branch_id, from_date, to_date,
        )
        return StreamingResponse(
            self._event_events(branch_id, date_from, date_to, kind, session),
            media_type="application/x-ndjson",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    @staticmethod
    async def _event_events(branch_id, date_from, date_to, kind, session):
        """NDJSON generator around enterprise_events.collect.

        Same coalescing as the volume stream — progress keeps only its newest
        value so a slow reader can never hold the poll back — but without the
        advisory lock and reaper: this report writes nothing, so an abandoned
        run has nothing to roll back and cancelling the task is enough.
        """
        from backend.services import enterprise_events

        def dump(event) -> str:
            return json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"

        queue: asyncio.Queue = asyncio.Queue()
        latest = {"progress": None, "dirty": False}

        def events_cb(event):
            if event.get("type") == "progress":
                latest["progress"] = event
                latest["dirty"] = True
            else:
                queue.put_nowait(event)

        task = asyncio.create_task(enterprise_events.collect(
            branch_id, date_from, date_to, session,
            kind=kind, events_cb=events_cb,
        ))
        silent = 0.0
        try:
            while True:
                try:
                    event = queue.get_nowait()
                except asyncio.QueueEmpty:
                    event = None
                if event is not None:
                    silent = 0.0
                    yield dump(event)
                    continue
                if latest["dirty"]:
                    latest["dirty"] = False
                    silent = 0.0
                    yield dump(latest["progress"])
                    continue
                if task.done():
                    break
                await asyncio.sleep(0.1)
                silent += 0.1
                if silent >= 15.0:
                    silent = 0.0
                    yield dump({"type": "ping"})
            while True:
                try:
                    yield dump(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            if latest["dirty"]:
                yield dump(latest["progress"])
            result = await task
            yield dump({"type": "result", "data": result})
        except asyncio.CancelledError:
            logger.info("Enterprise events stream cancelled by client")
            raise
        except Exception as e:
            logger.exception("Enterprise events stream failed")
            yield dump({"type": "error", "detail": str(e)})
        finally:
            # No reaper here, unlike the volume stream: this report writes
            # nothing and takes no advisory lock, so an abandoned poll has
            # nothing to unwind and cancelling it is the whole cleanup.
            task.cancel()

    async def clear_dpd_archive(
        self,
        session: AsyncSession = Depends(get_session),
    ) -> dict:
        await DpdArchiveDao(session).clear_all()
        await session.commit()
        logger.warning("Enterprise archives wiped (daily, hourly, coverage) — "
                       "including anything polled over GSM")
        return {"cleared": True}

    async def trigger_archive_refresh(self) -> dict:
        if not await dpd_archive_refresh.acquire():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Оновлення архіву вже виконується",
            )
        # Lock is held; run detached (same lifecycle as the scheduler run).
        # Kept in a module set for the same reason _poll_reapers is: a bare
        # create_task result can be collected mid-flight, and a refresh that
        # dies that way leaves dpd_refresh_job 'running' until STALE_SECONDS
        # expires, blocking both the manual and the scheduled refresh for
        # half an hour.
        task = asyncio.create_task(dpd_archive_refresh.execute_locked())
        _detached_refreshes.add(task)
        task.add_done_callback(_detached_refreshes.discard)
        return {"started": True}

    async def reread_archive(
        self,
        from_date: date = Query(..., description="Перший день періоду (YYYY-MM-DD)"),
        to_date: date = Query(..., description="Останній день, включно"),
    ) -> dict:
        """Re-read the archive over a chosen period.

        Every device is polled from the start of the period rather than from
        its own install date: the archive belongs to the corrector, so
        everything it answers with is its own data and worth keeping, and
        which point reads which stretch of it is decided on the way out.
        """
        today = date.today()
        if from_date > to_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Початкова дата пізніша за кінцеву",
            )
        if from_date > today:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Період починається в майбутньому",
            )
        if not await dpd_archive_refresh.acquire():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Оновлення архіву вже виконується",
            )
        logger.info("DPD archive re-read requested for %s..%s",
                    from_date, min(to_date, today))
        # Detached, with the lock held — see trigger_archive_refresh.
        task = asyncio.create_task(
            dpd_archive_refresh.execute_locked(from_date, to_date)
        )
        _detached_refreshes.add(task)
        task.add_done_callback(_detached_refreshes.discard)
        return {"started": True, "from_date": from_date.isoformat(),
                "to_date": min(to_date, today).isoformat()}

    async def archive_refresh_status(self) -> dict:
        return await dpd_archive_refresh.read_status()

    async def set_archive_refresh_schedule(self, body: ArchiveSchedule) -> dict:
        times = await dpd_archive_refresh.write_refresh_times(body.times)
        logger.info(f"DPD refresh schedule set to {times}")
        return {"refresh_times": times}

    async def get_enterprise_volumes(
        self,
        line_id: Optional[List[int]] = Query(default=None, description="Line IDs to fetch volumes for (optional if serNum+chNum provided)"),
        from_date: str = Query(..., description="Start date (YYYY-MM-DD)"),
        to_date: str = Query(..., description="End date (YYYY-MM-DD)"),
        period_type: str = Query(
            default="daily",
            pattern="^(daily|hourly)$",
            description="Data granularity: 'daily' or 'hourly'"
        ),
        serNum: Optional[int] = Query(None, description="Optional: Filter by device serial number"),
        mfDev: Optional[int] = Query(None, description="Optional: Manufacturer code"),
        typeDev: Optional[int] = Query(None, description="Optional: Device type code"),
        chNum: Optional[int] = Query(None, description="Optional: Filter by device channel number"),
        deviceId: Optional[int] = Query(None, description=(
            "Optional: the corrector by its id here (dpd_device.id) — for one ДПД "
            "has no codes for, such as an Ізодром read by modem"
        )),
        enterprise_id: Optional[int] = Query(None, description=(
            "Optional: one point, its correctors as its history stands now. "
            "Takes precedence over every other way of naming devices"
        )),
        include_devices: bool = Query(default=True, description="Set false to strip per-device breakdowns (line totals only)"),
        live: bool = Query(default=False, description=(
            "Re-poll the DPD API for the whole range first (fresh data); the "
            "archive serves as fallback when the API is unreachable"
        )),
        include_inactive: bool = Query(default=False, description=(
            "Also resolve DEACTIVATED points — the manual poll screen's "
            "fallback transport; reports never pass it"
        )),
        scope: LineScope | None = Depends(get_line_scope),
        session: AsyncSession = Depends(get_session),
    ) -> List[EnterpriseVolumeResponse]:
        logger.info(
            f"Fetching enterprise volumes for lines {line_id}, "
            f"period {from_date} to {to_date}, granularity: {period_type}, "
            f"live={live}"
        )

        try:
            date_from, date_to = parse_date_range(from_date, to_date)
        except ValueError as e:
            logger.error(f"Invalid date parameters: {e}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid date format: {e}. Use YYYY-MM-DD format."
            )

        if enterprise_id is None and not line_id and deviceId is None and (
                serNum is None or chNum is None or mfDev is None or typeDev is None):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide enterprise_id, line_id, deviceId or serNum+mfDev+typeDev+chNum"
            )

        win = request_window(date_from, date_to, period_type)
        try:
            if enterprise_id is not None:
                devices = _visible_assignments(await get_assignments_for_enterprise_db(
                    enterprise_id, session, range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive,
                ), scope)
            elif line_id:
                # A read: correctors read by modem only (no ДПД codes) are
                # served too; a live poll skips them in fetch_dpd_volumes.
                devices = await get_devices_for_lines_db(
                    line_id if scope is None else scope.keep(line_id),
                    session, range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive, addressable_only=False,
                )
                if serNum is not None and chNum is not None:
                    devices = [d for d in devices if d["serNum"] == serNum and d["chNum"] == chNum]
            elif deviceId is not None:
                devices = _visible_assignments(await get_assignments_for_device_id_db(
                    deviceId, session, range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive,
                ), scope)
            else:
                # No line_id — lookup by full device identity. A corrector that
                # moved has one assignment per point it served, so the range
                # decides which of them answer.
                devices = _visible_assignments(await get_assignments_for_device_db(
                    serNum, mfDev, typeDev, chNum, session,
                    range_from=win[0], range_to=win[1],
                    include_inactive=include_inactive,
                ), scope)
                if not devices:
                    logger.warning(f"No enterprise found: serNum={serNum} mfDev={mfDev} typeDev={typeDev} chNum={chNum}")
                    return []
        except Exception as e:
            logger.error(f"Error loading enterprise mappings from DB: {e}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

        if not devices:
            logger.info(f"No enterprise mappings found for lines {line_id}")
            return []

        try:
            volumes_data = await fetch_dpd_volumes(
                devices, date_from, date_to, period_type, live=live
            )
        except LookupError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        except Exception as e:
            logger.error(f"DPD API error: {e}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"DPD API unavailable: {e}"
            )

        if not volumes_data:
            logger.warning("No volume data returned from DPD API")
            return []

        result = aggregate_volumes(
            volumes_data, devices, period_type, include_devices=include_devices
        )
        logger.info(
            f"Returning {len(result)} aggregated enterprise volume records "
            f"for {len(devices)} devices"
        )
        return result

    async def get_all_enterprises_excel(
        self, scope: LineScope | None = Depends(get_line_scope),
    ) -> List[EnterpriseMapping]:
        """Legacy endpoint: read from Excel."""
        logger.info("Fetching all enterprise mappings (Excel)")

        try:
            df = load_mappings()
        except FileNotFoundError as e:
            logger.error(f"Enterprise mappings file not found: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(e)
            )
        except Exception as e:
            logger.error(f"Error loading enterprise mappings: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error loading enterprise mappings: {e}"
            )

        if df is None or df.empty:
            logger.warning("No enterprise mappings available")
            return []

        result = []
        for _, row in df.iterrows():
            line_id_val = None if pd.isna(row["line_id"]) else int(row["line_id"])
            # The file knows no branches, only lines: a row without a line
            # cannot be placed and is left out for a restricted user.
            if scope is not None and not scope.permits_line(line_id_val):
                continue
            result.append(
                EnterpriseMapping(
                    line_id=line_id_val,
                    serNum=int(row["serNum"]),
                    mfDev=int(row["mfDev"]),
                    typeDev=int(row["typeDev"]),
                    chNum=int(row["chNum"]),
                    enterprise_name=str(row["enterprise_name"]),
                    active=bool(row["active"]),
                    enabled=bool(row["enabled"])
                )
            )

        result.sort(key=lambda x: (x.line_id is None, x.line_id or 0, x.enterprise_name))
        logger.info(f"Returning {len(result)} enterprise mappings")
        return result


# Create router instance (class-based routes)
enterprise_router = EnterpriseRouter().router

# ─── DB CRUD routes ───────────────────────────────────────────────────────────

_crud_router = APIRouter(tags=["enterprise"])


async def _save_gsm(session, enterprise_id: int, gsm) -> None:
    """Write the modem settings, refusing a number no modem can dial.

    The refusal belongs here rather than in the browser: a card saved with
    "050…" would look right on the screen and fail every night with "no
    dialtone", which reads exactly like a dead line.
    """
    from backend.db.dao.polling_dao import PollingDao
    from backend.services.poll_validation import (
        PollValidationError, validate_poll_cron, validate_user_code,
        validate_write_password,
    )

    dao = PollingDao(session)
    try:
        schedule = validate_poll_cron(gsm.poll_cron)
        await dao.set_gsm(enterprise_id, gsm.phone, gsm.auto_poll, schedule,
                          validate_user_code(gsm.password),
                          validate_write_password(gsm.write_password))
    except PollValidationError as error:
        raise HTTPException(status_code=422, detail=str(error))

    # After the card exists, and only if it does: clearing the number deletes
    # it, and assignments to a card that is gone would be rows pointing at
    # nothing. Postgres removes them with it.
    card = await dao.gsm_of_enterprise(enterprise_id)
    if card is not None:
        await dao.set_device_agents(card.id, gsm.agent_ids)


async def _read_enterprise(session, dao, ent) -> EnterpriseRead:
    from backend.db.dao.polling_dao import PollingDao
    from backend.db.models.enterprise_model import EnterpriseGsm

    card = await PollingDao(session).gsm_of_enterprise(ent.id)
    return EnterpriseRead(
        **ent.model_dump(),
        devices=[
            EnterpriseDeviceRead(**d) for d in await dao.get_history_resolved(ent.id)
        ],
        gsm=None if card is None else EnterpriseGsm(
            phone=card.phone,
            auto_poll=card.auto_poll,
            poll_cron=card.poll_cron,
            agent_ids=await PollingDao(session).device_agents(card.id),
            password=card.device_password,
            write_password=card.write_password,
        ),
    )


@_crud_router.get(
    "/enterprise-mappings/",
    response_model=List[EnterpriseRead],
    summary="List all enterprises (DB)",
)
async def list_enterprises(
    branch_ids: list[int] | None = Depends(get_branch_filter),
    session: AsyncSession = Depends(get_session),
):
    from sqlalchemy import asc
    from backend.db.models.enterprise_model import Enterprise

    stmt = select(Enterprise).order_by(
        asc(Enterprise.line_id.is_(None)),
        asc(Enterprise.line_id),
        asc(Enterprise.enterprise_name),
    )
    if branch_ids is not None:
        stmt = stmt.where(Enterprise.branch_id.in_(branch_ids))

    from backend.db.dao.polling_dao import PollingDao
    from backend.db.models.enterprise_model import EnterpriseGsm

    dao = EnterpriseDao(session=session)
    # One query for the whole fleet: the switch between ДПД and ЖСМ on the
    # poll screen is drawn from this, and asking per row would be a query per
    # enterprise down a list that runs to hundreds.
    modems = await PollingDao(session).gsm_by_enterprise()
    assigned = await PollingDao(session).assignments()

    enterprises = (await session.execute(stmt)).scalars().all()
    # Histories in one query too, for the same reason.
    histories = await dao.get_histories_resolved(
        None if branch_ids is None else [ent.id for ent in enterprises]
    )

    result = []
    for ent in enterprises:
        card = modems.get(ent.id)
        result.append(EnterpriseRead(
            **ent.model_dump(),
            devices=[
                EnterpriseDeviceRead(**d)
                for d in histories.get(ent.id, [])
            ],
            gsm=None if card is None else EnterpriseGsm(
                phone=card.phone,
                auto_poll=card.auto_poll,
                poll_cron=card.poll_cron,
                agent_ids=assigned.get(card.id, []),
                password=card.device_password,
                write_password=card.write_password,
            ),
        ))
    return result


async def _validate_history(
    dao: EnterpriseDao, enterprise_id: int, devices: List[EnterpriseDeviceIn]
) -> None:
    """Reject a history that cannot describe reality, with a message that says
    what to fix rather than a raw constraint violation."""
    try:
        device_history.validate_point(
            [{"installed_from": d.installed_from, "removed_at": d.removed_at}
             for d in devices]
        )
    except device_history.HistoryError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    clashes = await dao.clashing_points(enterprise_id, devices)
    if clashes:
        names = ", ".join(f"«{name}»" for _id, name in clashes)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Прилад у цей самий час рахується за іншою точкою обліку: "
                f"{names}. Вкажіть дату зняття, щоб періоди не перетиналися"
            ),
        )


def _check_single_line(data) -> None:
    if data.line_id is not None and data.dpd_line_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Вкажіть або фізичну лінію, або ДПД-лінію — не обидві",
        )


@_crud_router.post(
    "/enterprise-mappings/",
    response_model=EnterpriseRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create enterprise (DB)",
)
async def create_enterprise(data: EnterpriseCreate, session: AsyncSession = Depends(get_session)):
    _check_single_line(data)
    dao = EnterpriseDao(session=session)
    ent = Enterprise(**data.model_dump(exclude={"devices", "gsm"}))
    session.add(ent)
    await session.flush()
    await _validate_history(dao, ent.id, data.devices)
    await dao.replace_history(ent.id, data.devices)
    if data.gsm is not None:
        await _save_gsm(session, ent.id, data.gsm)
    await session.commit()
    return await _read_enterprise(session, dao, ent)


class PhoneFromDpd(BaseModel):
    """What ДПД says the modem number of this site is."""

    #: The number, ready for the card — or None when there is nothing usable.
    phone: Optional[str] = None
    #: Exactly what ДПД holds, so an operator can see why it was not taken.
    raw: Optional[str] = None
    #: A sentence for the screen: what was found, or what to do instead.
    message: str


@_crud_router.get(
    "/enterprise-mappings/{enterprise_id}/phone-from-dpd",
    response_model=PhoneFromDpd,
    summary="Look up the modem number ДПД keeps for this site's corrector",
)
async def phone_from_dpd(
    enterprise_id: int,
    branch_ids: list[int] | None = Depends(get_branch_filter),
    session: AsyncSession = Depends(get_session),
):
    """The modem number from ДПД's own card of the fitted corrector.

    ДПД keeps it as `cardNo`, filled in by whoever registered the meter. It is
    offered rather than written: the operator presses the button and sees the
    number go into the field, and nothing reaches the card until they save.

    `+380` and nothing after it is how ДПД stores a number nobody entered, and
    it is not a number anyone can dial — that comes back as a sentence saying
    so, not as a phone.

    The window is the last month: `devices/volumes` answers only for a period,
    and a corrector that has reported at all in a month is one worth dialling.
    """
    from datetime import date, timedelta

    from backend.services.dpd_client import DPDClient
    from backend.services.poll_validation import PollValidationError, normalise_phone

    dao = EnterpriseDao(session=session)
    ent = await dao.get_by_id(enterprise_id)
    if not ent or not _enterprise_visible(ent.branch_id, branch_ids):
        raise HTTPException(status_code=404, detail="Підприємство не знайдено")
    fitted = next(
        (d for d in reversed(await dao.get_history_resolved(enterprise_id))
         if not d.get("removed_at")),
        None,
    )
    if fitted is None:
        return PhoneFromDpd(message="На підприємстві немає встановленого коректора — "
                                    "шукати номер нема по чому")
    if ent.branch_id is None:
        return PhoneFromDpd(message="Підприємство без філії — невідомо, до якого ДПД звертатися")

    today = date.today()
    try:
        client = await DPDClient.for_branch(ent.branch_id, session)
    except ValueError:
        return PhoneFromDpd(message="Для філії цього підприємства не налаштовано доступ до ДПД")
    try:
        rows = await client.find_device(
            fitted["ser_num"], today - timedelta(days=31), today,
            manufacturers=[fitted["mf_dev"]] if fitted.get("mf_dev") else None,
        )
    except Exception as error:                   # noqa: BLE001 — told, not raised
        logger.warning("ДПД не відповів на пошук номера: %s", error)
        return PhoneFromDpd(message=f"ДПД не відповів: {error}")
    finally:
        await client.close()

    # The serial can repeat across makes and channels — take this corrector.
    match = next(
        (r for r in rows
         if str(r.get("serNum")) == str(fitted["ser_num"])
         and (not fitted.get("mf_dev") or r.get("mfDev") in (None, fitted["mf_dev"]))
         and r.get("chNum", 0) == (fitted.get("ch_num") or 0)),
        None,
    )
    if match is None:
        return PhoneFromDpd(
            message=f"ДПД не знає коректора №{fitted['ser_num']} за останній місяць"
        )

    raw = (match.get("cardNo") or "").strip()
    try:
        phone = normalise_phone(raw)
    except PollValidationError:
        phone = None
    if not phone:
        return PhoneFromDpd(
            raw=raw or None,
            message=(
                f"У ДПД номер модема не заповнений («{raw or 'порожньо'}») — "
                f"впишіть його вручну"
            ),
        )
    return PhoneFromDpd(phone=phone, raw=raw, message=f"Номер із ДПД: {phone}")


@_crud_router.patch(
    "/enterprise-mappings/{enterprise_id}",
    response_model=EnterpriseRead,
    summary="Update enterprise (DB)",
)
async def update_enterprise(
    enterprise_id: int, data: EnterpriseUpdate, session: AsyncSession = Depends(get_session)
):
    _check_single_line(data)
    dao = EnterpriseDao(session=session)
    ent = await dao.get_by_id(enterprise_id)
    if not ent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enterprise not found")

    for field, value in data.model_dump(
        exclude={"devices", "gsm"}, exclude_unset=True
    ).items():
        setattr(ent, field, value)
    # Absent `devices` leaves the history alone: a toggle of «Активний» must
    # not rewrite when correctors stood where.
    if data.devices is not None:
        await _validate_history(dao, enterprise_id, data.devices)
        await dao.replace_history(enterprise_id, data.devices)
    if data.gsm is not None:
        await _save_gsm(session, enterprise_id, data.gsm)
    await session.commit()
    await session.refresh(ent)
    return await _read_enterprise(session, dao, ent)


@_crud_router.delete(
    "/enterprise-mappings/{enterprise_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete enterprise (DB)",
)
async def delete_enterprise(enterprise_id: int, session: AsyncSession = Depends(get_session)):
    dao = EnterpriseDao(session=session)
    deleted = await dao.delete(enterprise_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enterprise not found")


# ─── Excel template & upload ─────────────────────────────────────────────────
# Workbook building/parsing lives in backend/services/enterprise_excel.py;
# these endpoints only translate between HTTP and the service.

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _xlsx_response(wb, filename: str) -> StreamingResponse:
    return StreamingResponse(
        enterprise_excel.workbook_bytes(wb),
        media_type=_XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@_crud_router.get(
    "/enterprise-mappings/template",
    summary="Download Excel template for enterprise import",
    response_class=StreamingResponse,
)
async def download_template(scope: LineScope | None = Depends(get_line_scope)):
    wb = await enterprise_excel.build_template_workbook(
        permits_line=None if scope is None else scope.permits_line)
    return _xlsx_response(wb, "enterprise_template.xlsx")


@_crud_router.get(
    "/enterprise-mappings/export",
    summary="Export current enterprises from DB to Excel",
    response_class=StreamingResponse,
)
async def export_enterprises(scope: LineScope | None = Depends(get_line_scope)):
    wb = await enterprise_excel.build_export_workbook(
        branch_ids=None if scope is None else sorted(scope.branch_ids),
        permits_line=None if scope is None else scope.permits_line)
    return _xlsx_response(wb, "enterprise_export.xlsx")


@_crud_router.post(
    "/enterprise-mappings/upload",
    summary="Import enterprises from Excel",
)
async def upload_enterprises(file: UploadFile = File(...), branch_id: Optional[int] = None):
    content = await file.read()
    try:
        records, errors = await enterprise_excel.parse_upload(content, branch_id)
    except enterprise_excel.ExcelParseError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not records:
        return {"imported": 0, "warnings": len(errors), "errors": errors}

    returned_ids, skipped = await enterprise_excel.upsert_enterprises(records)
    errors = errors + skipped
    logger.info(
        f"Upserted {len(returned_ids)} enterprise records from Excel ({len(errors)} warnings)"
    )
    return {
        "imported": len(returned_ids),
        "warnings": len(errors),
        "errors": errors,
    }


# Attach CRUD router to the main enterprise router so main.py needs no change
enterprise_router.include_router(_crud_router)

