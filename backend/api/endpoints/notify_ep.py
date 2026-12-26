"""
Alarm notifications.

GET/PUT /notify/settings       — the signed-in user's own alarms and lines
GET     /notify/summary        — alarms by type and line
GET     /notify/cases          — cases of one alarm on one line
GET     /notify/state          — the phone's background check
GET     /notify/app, /notify/app/download
                               — the Android app itself, for any signed-in user
GET/POST /notify/alarms, GET/PATCH /notify/alarms/{id}
                               — the preset, admin only, reads included

An alarm of the preset is never deleted, that would take every user's choice of
it along: PATCH active=false hides it.

All of it is computed in services/notify_service.py. Nobody can ask for another
user's choice: the user comes from the session and from nowhere else.
"""
from typing import Annotated, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.endpoints.auth_ep import (
    get_allowed_line_ids, get_branch_filter, get_current_user, require_admin,
)
from backend.db.dao.custom_exceptions import DatabaseIntegrityError
from backend.db.dao.notify_dao import NotifyDao
from backend.db.engine import get_session
from backend.db.models.app_user_model import AppUser
from backend.db.models.notify_model import (
    END_CODE_OFFSET, NotifyAlarmCreate, NotifyAlarmRead, NotifyAlarmUpdate,
)
from backend.services import integrity_messages, notify_service
from backend.services.app_package import find_app, read_app
from backend.services.notify_service import (
    MAX_ID, CasesOut, Id, NotAllowed, Period, SettingsIn, SettingsOut, StateOut, StateSame,
    SummaryOut, Viewer, Whose,
)
from backend.settings import backend_settings

router = APIRouter(prefix="/notify", tags=["notify"], dependencies=[Depends(get_current_user)])


async def get_viewer(
    user: AppUser = Depends(get_current_user),
    branch_ids: Optional[list[int]] = Depends(get_branch_filter),
    line_ids: Optional[list[int]] = Depends(get_allowed_line_ids),
) -> Viewer:
    return Viewer(user.id, branch_ids, line_ids)


# ─── A user's own ─────────────────────────────────────────────────────────────


@router.get("/settings", response_model=SettingsOut)
async def get_settings(
    who: Viewer = Depends(get_viewer), session: AsyncSession = Depends(get_session),
):
    return await notify_service.read_settings(session, who)


@router.put("/settings", response_model=SettingsOut)
async def put_settings(
    data: SettingsIn,
    who: Viewer = Depends(get_viewer),
    session: AsyncSession = Depends(get_session),
):
    try:
        return await notify_service.save_settings(session, who, data)
    except NotAllowed as e:
        raise HTTPException(status_code=422, detail=str(e))
    except DatabaseIntegrityError as e:
        # An unrestricted user named an id that does not exist.
        raise HTTPException(status_code=422, detail=integrity_messages.message(e))


@router.get("/summary", response_model=SummaryOut)
async def get_summary(
    period: Period = "last",
    scope: Whose = "mine",
    who: Viewer = Depends(get_viewer),
    session: AsyncSession = Depends(get_session),
):
    return await notify_service.summary(session, who, period, scope)


@router.get("/cases", response_model=CasesOut)
async def get_cases(
    line_id: Annotated[int, Query(ge=1, le=MAX_ID)],
    alarm_id: Annotated[int, Query(ge=1, le=MAX_ID)],
    period: Period = "last",
    scope: Whose = "mine",
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    who: Viewer = Depends(get_viewer),
    session: AsyncSession = Depends(get_session),
):
    found = await notify_service.line_cases(
        session, who, line_id, alarm_id, period, scope, skip, limit)
    if found is None:
        # The same words for a line of another branch: its existence is not
        # this user's to know.
        raise HTTPException(status_code=404, detail="Лінію або аварію не знайдено")
    return found


@router.get("/state", response_model=Union[StateOut, StateSame])
async def get_state(
    since: Optional[str] = None,
    who: Viewer = Depends(get_viewer),
    session: AsyncSession = Depends(get_session),
):
    """`since` is the `next` of the previous answer; without it, or with one the
    server cannot read, the present state comes with nothing new in it. What
    the phone has to do with the answer: notify_service.StateOut."""
    return await notify_service.state(session, who, since)


# ─── The Android app ──────────────────────────────────────────────────────────
# Plain functions: they read files, so they run in a thread. Nothing the client
# sends has a part in which file that is.


class AppOut(BaseModel):
    version: str
    size: int
    sha256: str
    file_name: str


NO_APP = "Застосунок для Android не завантажено на сервер"


@router.get("/app", response_model=AppOut)
def get_app():
    found = find_app(backend_settings["APP_DIST_DIR"])
    if found is None:
        raise HTTPException(status_code=404, detail=NO_APP)
    return AppOut(**vars(found))


@router.get("/app/download", response_class=Response)
def download_app():
    found = read_app(backend_settings["APP_DIST_DIR"])
    if found is None:
        raise HTTPException(status_code=404, detail=NO_APP)
    name, content = found
    return Response(
        content,
        media_type="application/vnd.android.package-archive",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ─── The preset ───────────────────────────────────────────────────────────────

admin = APIRouter(prefix="/alarms", dependencies=[Depends(require_admin)])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
SortOrder = Annotated[int, Field(ge=0, le=2 ** 31 - 1)]
AlarmId = Annotated[int, Path(ge=1, le=MAX_ID)]
NOT_FOUND = "Аварію не знайдено"


class CodeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gas_volume_calc_type_id: Id
    start_code: Annotated[int, Field(ge=0, le=MAX_ID)]
    has_end: bool = True

    @model_validator(mode="after")
    def _end_exists(self):
        if self.has_end and self.start_code < END_CODE_OFFSET:
            raise ValueError(f"start_code of an alarm with an end is {END_CODE_OFFSET} or more")
        return self


Codes = Annotated[list[CodeIn], Field(max_length=5000)]


class AlarmCreateIn(NotifyAlarmCreate):
    name_uk: Name
    name_ru: Name
    sort_order: Optional[SortOrder] = None
    codes: Codes = []


class AlarmUpdateIn(NotifyAlarmUpdate):
    name_uk: Optional[Name] = None
    name_ru: Optional[Name] = None
    sort_order: Optional[SortOrder] = None
    codes: Optional[Codes] = None

    @model_validator(mode="after")
    def _no_nulls(self):
        # Left out means "as it was"; only a description can be emptied.
        for name in self.model_fields_set - {"description_uk", "description_ru"}:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


def _conflict(e: DatabaseIntegrityError) -> HTTPException:
    if e.__cause__ is None:                 # the DAO's own check, not a constraint
        detail = "Один і той самий код не може починати одну аварію і завершувати іншу"
    else:
        detail = integrity_messages.message(
            e, duplicate="Один із кодів уже належить аварії для цього типу обчислювача")
    return HTTPException(status_code=409, detail=detail)


@admin.get("", response_model=list[NotifyAlarmRead])
async def list_alarms(session: AsyncSession = Depends(get_session)):
    return await NotifyDao(session).list_alarms()


@admin.get("/{alarm_id}", response_model=NotifyAlarmRead)
async def get_alarm(alarm_id: AlarmId, session: AsyncSession = Depends(get_session)):
    alarm = await NotifyDao(session).get_alarm(alarm_id)
    if alarm is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return alarm


@admin.post("", response_model=NotifyAlarmRead, status_code=status.HTTP_201_CREATED)
async def create_alarm(data: AlarmCreateIn, session: AsyncSession = Depends(get_session)):
    try:
        return await NotifyDao(session).create_alarm(data)
    except DatabaseIntegrityError as e:
        raise _conflict(e)


@admin.patch("/{alarm_id}", response_model=NotifyAlarmRead)
async def update_alarm(
    alarm_id: AlarmId, data: AlarmUpdateIn, session: AsyncSession = Depends(get_session),
):
    try:
        alarm = await NotifyDao(session).update_alarm(alarm_id, data)
    except DatabaseIntegrityError as e:
        raise _conflict(e)
    if alarm is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return alarm


router.include_router(admin)
