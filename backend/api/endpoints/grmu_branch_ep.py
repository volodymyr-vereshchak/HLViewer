"""
GrmuBranch (Філіал ГРМУ) API Endpoints

Provides CRUD for branches and read access to per-branch device mappings.
"""

import asyncio
import json
import math
import logging
import re
from dataclasses import asdict
from datetime import datetime
from typing import List, Literal, Optional
from urllib.parse import quote

from fastapi import (
    APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile, status,
)
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.dao.config_transfer_dao import ConfigTransferDao
from backend.db.engine import get_session
from backend.db.models.grmu_branch_model import (
    GrmuBranch,
    GrmuBranchCreate,
    GrmuBranchList,
    GrmuBranchUpdate,
    GrmuBranchDeviceMappingList,
    BranchDataPath,
    BranchDataPathRead,
    BranchDataPathUpsert,
    BranchConfigMapping,
    BranchConfigMappingRead,
    BranchConfigMappingUpsert,
    GrmuBranchDpdCredential,
    GrmuBranchDpdCredentialUpdate,
)
from backend.api.endpoints.auth_ep import get_branch_filter, require_admin
from backend.db.models.app_user_model import AppUser, AppUserBranchAccess
from backend.db.models.config_transfer_model import BranchConfigSnapshotInfo
from backend.db.models.lumg_model import Lumg
from backend.hl_engine.config_reader import ConfigReader, NameRefused
from backend.utils.path_utils import resolve_stored_path
from backend.services import branch_config_transfer
from backend.services.grmu_branch_mappings import get_all_mappings

_update_lock = asyncio.Lock()

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/grmu_branch", tags=["grmu_branch"])


# ─── Branch CRUD ──────────────────────────────────────────────────────────────


@router.get("/", response_model=List[GrmuBranchList], summary="List all branches")
async def list_branches(
    active_only: bool = Query(default=False),
    branch_ids: list[int] | None = Depends(get_branch_filter),
    session: AsyncSession = Depends(get_session),
):
    stmt = select(GrmuBranch)
    if active_only:
        stmt = stmt.where(GrmuBranch.active == True)  # noqa: E712
    if branch_ids is not None:
        stmt = stmt.where(GrmuBranch.id.in_(branch_ids))
    stmt = stmt.order_by(GrmuBranch.name)
    result = await session.execute(stmt)
    branches = result.scalars().all()
    return branches


@router.get(
    "/{branch_id}",
    response_model=GrmuBranchList,
    summary="Get a single branch by ID",
)
async def get_branch(
    branch_id: int,
    branch_ids: list[int] | None = Depends(get_branch_filter),
    session: AsyncSession = Depends(get_session),
):
    branch = await session.get(GrmuBranch, branch_id)
    if not branch or (branch_ids is not None and branch_id not in branch_ids):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found")
    return branch


@router.post(
    "/",
    response_model=GrmuBranchList,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new branch",
)
async def create_branch(data: GrmuBranchCreate, session: AsyncSession = Depends(get_session)):
    branch = GrmuBranch.model_validate(data)
    session.add(branch)
    await session.commit()
    await session.refresh(branch)
    return branch


#: How many users a refusal names before it only gives the total.
_NAMED_USERS = 5
#: Key of the advisory lock that lets one branch deletion run at a time.
_BRANCH_DELETE_LOCK = 7140231


async def _lock_for_delete(session: AsyncSession, branch_id: int) -> None:
    """Hold the access lists still until the deletion commits or rolls back.

    Deletions queue up behind one lock: two at once, each taking one of a
    user's two branches, would each see the other branch still there. The
    access rows go before the branch, the order a save in the user form takes
    them in, so the two cannot deadlock; locking the branch then keeps it from
    being given to anybody new."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": _BRANCH_DELETE_LOCK}
    )
    await session.execute(
        select(AppUserBranchAccess.id)
        .where(AppUserBranchAccess.branch_id == branch_id)
        .order_by(AppUserBranchAccess.id)
        .with_for_update()
    )
    await session.execute(
        select(GrmuBranch.id).where(GrmuBranch.id == branch_id).with_for_update()
    )


async def _users_with_only(session: AsyncSession, branch_id: int) -> List[AppUser]:
    """Accounts whose access list is this branch and nothing else.

    Deactivated ones count, since they can be switched on again, and so do
    admins: the list does not bind them now, but it will once the role is
    changed."""
    other = select(AppUserBranchAccess.user_id).where(
        AppUserBranchAccess.branch_id != branch_id
    )
    stmt = (
        select(AppUser)
        .join(AppUserBranchAccess, AppUserBranchAccess.user_id == AppUser.id)
        .where(AppUserBranchAccess.branch_id == branch_id, AppUser.id.not_in(other))
        .order_by(AppUser.username)
    )
    return list((await session.execute(stmt)).scalars().all())


def _only_branch_message(branch_name: str, users: List[AppUser]) -> str:
    names = ", ".join(
        f"{u.username} ({u.display_name})"
        if u.display_name and u.display_name != u.username else u.username
        for u in users[:_NAMED_USERS]
    )
    if len(users) > _NAMED_USERS:
        names += f" та інші (усього {len(users)})"
    return (
        f"Не можна видалити філію «{branch_name}»: це єдина дозволена філія "
        f"для користувачів: {names}. Без неї вони отримали б доступ до всіх "
        f"філій. Спершу змініть їм доступ у розділі «Користувачі»."
    )


@router.delete(
    "/{branch_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a branch",
)
async def delete_branch(branch_id: int, session: AsyncSession = Depends(get_session)):
    await _lock_for_delete(session, branch_id)
    branch = await session.get(GrmuBranch, branch_id)
    if not branch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found")
    # The access rows go with the branch, and an empty list means "no
    # restriction": a user left without any would see every branch.
    users = await _users_with_only(session, branch_id)
    if users:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_only_branch_message(branch.name, users),
        )
    await session.execute(text("DELETE FROM grmu_branch WHERE id = :id"), {"id": branch_id})
    await session.commit()


@router.patch(
    "/{branch_id}",
    response_model=GrmuBranchList,
    summary="Update a branch",
)
async def update_branch(branch_id: int, data: GrmuBranchUpdate, session: AsyncSession = Depends(get_session)):
    branch = await session.get(GrmuBranch, branch_id)
    if not branch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found")
    update_data = data.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(branch, key, value)
    session.add(branch)
    await session.commit()
    await session.refresh(branch)
    return branch


# ─── Device Mappings ──────────────────────────────────────────────────────────


@router.get(
    "/{branch_id}/device-mappings",
    response_model=List[GrmuBranchDeviceMappingList],
    summary="Get device mappings for a branch (replaces Excel)",
)
async def get_device_mappings(
    branch_id: int,
    branch_ids: list[int] | None = Depends(get_branch_filter),
    session: AsyncSession = Depends(get_session),
):
    if branch_ids is not None and branch_id not in branch_ids:
        return []
    rows = await get_all_mappings(session, branch_id=branch_id)
    return rows


@router.get(
    "/device-mappings/all",
    response_model=List[GrmuBranchDeviceMappingList],
    summary="Get all device mappings across all branches",
)
async def get_all_device_mappings(
    branch_id: Optional[int] = Query(default=None, description="Optional branch filter"),
    branch_ids: list[int] | None = Depends(get_branch_filter),
    session: AsyncSession = Depends(get_session),
):
    rows = await get_all_mappings(session, branch_id=branch_id)
    if branch_ids is not None:
        rows = [row for row in rows if row.branch_id in branch_ids]
    return rows


# ─── Branch Data Path ─────────────────────────────────────────────────────────


@router.get(
    "/{branch_id}/data-path",
    response_model=BranchDataPathRead,
    summary="Get data path for a branch",
)
async def get_branch_data_path(branch_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(BranchDataPath).where(BranchDataPath.branch_id == branch_id)
    )
    dp = result.scalars().first()
    if not dp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Data path not found")
    return dp


@router.put(
    "/{branch_id}/data-path",
    response_model=BranchDataPathRead,
    summary="Create or update data path for a branch",
)
async def upsert_branch_data_path(branch_id: int, body: BranchDataPathUpsert, session: AsyncSession = Depends(get_session)):
    branch = await session.get(GrmuBranch, branch_id)
    if not branch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found")
    result = await session.execute(
        select(BranchDataPath).where(BranchDataPath.branch_id == branch_id)
    )
    dp = result.scalars().first()
    if dp:
        dp.path = body.path
        dp.active = body.active
    else:
        dp = BranchDataPath(branch_id=branch_id, path=body.path, active=body.active)
        session.add(dp)
    await session.commit()
    await session.refresh(dp)
    return dp


@router.delete(
    "/{branch_id}/data-path",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete data path for a branch",
)
async def delete_branch_data_path(branch_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(BranchDataPath).where(BranchDataPath.branch_id == branch_id)
    )
    dp = result.scalars().first()
    if not dp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Data path not found")
    await session.delete(dp)
    await session.commit()


# ─── Config Preview & Mapping ──────────────────────────────────────────────────


@router.get(
    "/{branch_id}/config-preview",
    summary="Read CFG file and return list of GIS (LUMGs) with flows",
)
async def preview_branch_config(branch_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(BranchDataPath).where(BranchDataPath.branch_id == branch_id)
    )
    dp = result.scalars().first()
    if not dp:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Config path not set for this branch")
    try:
        gis_list = ConfigReader(file=resolve_stored_path(dp.path)).read()
        # Return preview: gis_name + flow count + total line count (no sensitive data)
        return [
            {
                "gis_name": gis["gis_name"],
                "flow_count": len(gis["flows"]),
                "line_count": sum(len(f["lines"]) for f in gis["flows"]),
            }
            for gis in gis_list
        ]
    except FileNotFoundError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"File not found: {dp.path}")
    except Exception as e:
        logger.error(f"Error reading config for branch {branch_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get(
    "/{branch_id}/config-mappings",
    response_model=List[BranchConfigMappingRead],
    summary="Get saved GIS→LUMG mappings for a branch",
)
async def get_config_mappings(branch_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(BranchConfigMapping).where(BranchConfigMapping.branch_id == branch_id)
    )
    return result.scalars().all()


@router.put(
    "/{branch_id}/config-mappings",
    response_model=List[BranchConfigMappingRead],
    summary="Save GIS→LUMG mappings for a branch (replaces existing)",
)
async def upsert_config_mappings(branch_id: int, mappings: List[BranchConfigMappingUpsert], session: AsyncSession = Depends(get_session)):
    # Delete existing mappings for this branch
    existing = await session.execute(
        select(BranchConfigMapping).where(BranchConfigMapping.branch_id == branch_id)
    )
    for row in existing.scalars().all():
        await session.delete(row)
    # Execute the DELETEs before the INSERTs — otherwise SQLAlchemy's unit
    # of work flushes inserts first and re-saving an existing gis_name hits
    # uq_branch_config_mapping.
    await session.flush()

    # Insert new mappings
    new_rows = []
    for m in mappings:
        row = BranchConfigMapping(branch_id=branch_id, gis_name=m.gis_name, lumg_id=m.lumg_id)
        session.add(row)
        new_rows.append(row)

    await session.commit()
    for row in new_rows:
        await session.refresh(row)
    return new_rows


# ─── Branch Update ─────────────────────────────────────────────────────────────


@router.post(
    "/{branch_id}/update-names",
    summary="Update line names from ASK.CFG for a branch",
)
async def update_branch_names(branch_id: int, session: AsyncSession = Depends(get_session)):
    if _update_lock.locked():
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Update is already in progress. Please try again later.",
        )
    async with _update_lock:
        result = await session.execute(
            select(BranchDataPath).where(BranchDataPath.branch_id == branch_id)
        )
        dp = result.scalars().first()
        if not dp or not dp.active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No active config path for this branch",
            )
        # Load saved mappings
        mappings_result = await session.execute(
            select(BranchConfigMapping).where(BranchConfigMapping.branch_id == branch_id)
        )
        mappings = mappings_result.scalars().all()

        if not mappings:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No GIS→LUMG mappings saved for this branch. Configure mappings first.",
            )

        mapping_dict = {m.gis_name: m.lumg_id for m in mappings if m.lumg_id is not None}
        if not mapping_dict:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="All mappings have no LUMG assigned. Set LUMGs in the mapping config.",
            )

        try:
            await ConfigReader(file=resolve_stored_path(dp.path)).update_db_with_mapping(mapping_dict)
            return {"message": f"Names updated for branch {branch_id}", "last_updated": datetime.now().isoformat()}
        except FileNotFoundError as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
        except NameRefused as e:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"{e} Назви, що йшли у файлі раніше, вже оновлено, решту — ні.")
        except Exception as e:
            logger.error(f"Error updating names for branch {branch_id}: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


# ─── DPD Credentials (per branch) ────────────────────────────────────────────


@router.get(
    "/{branch_id}/dpd-credential",
    summary="Get DPD credentials for a branch (username only, no password)",
)
async def get_dpd_credential(branch_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(GrmuBranchDpdCredential).where(GrmuBranchDpdCredential.branch_id == branch_id)
    )
    cred = result.scalars().first()
    if not cred:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DPD credentials not found")
    return {"id": cred.id, "branch_id": cred.branch_id, "username": cred.username,
            "api_base_url": cred.api_base_url, "auth_url": cred.auth_url, "timeout_sec": cred.timeout_sec}


@router.put(
    "/{branch_id}/dpd-credential",
    summary="Create or update DPD credentials for a branch",
)
async def upsert_dpd_credential(branch_id: int, body: GrmuBranchDpdCredentialUpdate, session: AsyncSession = Depends(get_session)):
    branch = await session.get(GrmuBranch, branch_id)
    if not branch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found")
    result = await session.execute(
        select(GrmuBranchDpdCredential).where(GrmuBranchDpdCredential.branch_id == branch_id)
    )
    cred = result.scalars().first()
    update_data = body.model_dump(exclude_unset=True)
    if cred:
        for key, value in update_data.items():
            setattr(cred, key, value)
    else:
        required = {"username", "password"}
        missing = required - update_data.keys()
        if missing:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Missing required fields: {', '.join(sorted(missing))}",
            )
        cred = GrmuBranchDpdCredential(branch_id=branch_id, **update_data)
        session.add(cred)
    await session.commit()
    await session.refresh(cred)
    return {"id": cred.id, "branch_id": cred.branch_id, "username": cred.username,
            "api_base_url": cred.api_base_url, "auth_url": cred.auth_url, "timeout_sec": cred.timeout_sec}


@router.delete(
    "/{branch_id}/dpd-credential",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete DPD credentials for a branch",
)
async def delete_dpd_credential(branch_id: int, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(GrmuBranchDpdCredential).where(GrmuBranchDpdCredential.branch_id == branch_id)
    )
    cred = result.scalars().first()
    if not cred:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DPD credentials not found")
    await session.delete(cred)
    await session.commit()


# ─── Config transfer (філія → центральний сервер) ─────────────────────────────


@router.get(
    "/{branch_id}/config-export",
    summary="Download this branch's configuration as a JSON bundle",
    response_class=Response,
)
async def export_branch_config(
    branch_id: int,
    include_secrets: bool = Query(
        default=True,
        description="Put the DPD and device passwords into the file, in clear text",
    ),
    admin: AppUser = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    """The file carries passwords, so this GET must stay admin-only.

    `auth_guard` only demands admin for write methods and for paths listed in
    `_ADMIN_PATH_MARKERS`; "config-export" is in that list, and `require_admin`
    here is the second lock on the same door.
    """
    try:
        bundle = await branch_config_transfer.export_branch(
            session, branch_id, include_secrets=include_secrets
        )
    except branch_config_transfer.BranchNotFound:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Branch not found")

    # indent=2 + ensure_ascii=False: the file is meant to be read and diffed by
    # a person, and Cyrillic escaped to \uXXXX makes that impossible.
    body = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    stamp = datetime.now().strftime("%Y-%m-%d_%H_%M")
    label = bundle["branch"].get("short_name") or bundle["branch"]["name"]
    pretty = f"branch_{label}_{stamp}.json".replace(" ", "_")
    # HTTP headers are latin-1; the Ukrainian name goes in the RFC 5987 form and
    # an ASCII name stays as the fallback for anything that ignores it.
    disposition = (
        f'attachment; filename="branch_{branch_id}_{stamp}.json"; '
        f"filename*=UTF-8''{quote(pretty)}"
    )
    # In one piece: a StreamingResponse over BytesIO sends it line by line.
    return Response(
        body.encode("utf-8"),
        media_type="application/json",
        headers={"Content-Disposition": disposition},
    )


#: How deep the JSON of a transfer may nest. An export is 7 levels deep
#: (branch → lumgs → calcs → lines), the form fields 2.
MAX_JSON_DEPTH = 64
# A string with its escapes, so that a bracket or an escaped quote inside it
# is passed over. The "unrolled" form: runs of plain characters are taken at
# once, and nothing can be matched two ways, so there is no backtracking.
# The closing quote is optional: required, an unterminated string failed the
# match and the search started again at every escaped quote inside it —
# quadratic, an hour for a megabyte. Unterminated, it now takes the rest of
# the text, which hides only brackets the parser never gets to: it fails on
# that same string first.
_JSON_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?', re.DOTALL)
_JSON_BRACKET = re.compile(r"[\[\]{}]")


def _check_nesting(raw: str) -> None:
    """ValueError when [ and { outside strings nest deeper than
    MAX_JSON_DEPTH. Done on the text, before parsing and without recursion:
    whether json.loads gives up on depth by itself depends on the
    interpreter — 3.12 on Linux parses 5000 levels."""
    depth = 0
    for match in _JSON_BRACKET.finditer(_JSON_STRING.sub("", raw)):
        if match.group() in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("надто глибока вкладеність")
        else:
            depth -= 1


def _strict_json(raw: str):
    """json.loads that knows only what JSON has: no NaN and no infinity, which
    could be neither stored nor sent back, and no nesting deeper than
    MAX_JSON_DEPTH. ValueError, or RecursionError as a second guard."""
    _check_nesting(raw)

    def finite(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"недопустиме число {value[:20]}")
        return number

    return json.loads(raw, parse_float=finite, parse_constant=finite)


def _json_form(raw: Optional[str], what: str) -> Optional[dict]:
    """A form field that holds a JSON object."""
    if not raw:
        return None
    try:
        value = _strict_json(raw)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail=f"Некоректне {what}: {exc}")
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail=f"Некоректне {what}: очікується об'єкт")
    return value


def _checked_decisions(decisions: Optional[dict]) -> Optional[dict]:
    """{conflict key: {"use": id}, {"create": true} or {"confirm": true}}."""
    for key, value in (decisions or {}).items():
        use = value.get("use") if isinstance(value, dict) else None
        answers = [value.get(k) is True for k in ("create", "confirm")] if isinstance(
            value, dict) else []
        answers.append(isinstance(use, int) and not isinstance(use, bool))
        if sum(answers) != 1:
            raise HTTPException(
                status_code=400,
                detail=f"Некоректне рішення для «{key}»: очікується use, create або confirm")
    return decisions


#: How long a transfer may work, its waits included. nginx gives up at 120 s,
#: and then nobody would learn the outcome.
_TRANSFER_LIMIT_SECONDS = 75


class TransferRefused(HTTPException):
    """An answer the screen tells from others by `code`, not by its words."""

    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(status_code=status_code, detail=detail)
        self.code = code


def _database_busy() -> TransferRefused:
    return TransferRefused(
        status.HTTP_409_CONFLICT, "db_busy",
        "Базу зараз зайнято завантаженням архівів, нічого не змінено. "
        "Спробуйте за хвилину.")


def _transfer_refusal(exc: Exception, committing: bool) -> HTTPException:
    """What to answer when the database, or the way to it, failed."""
    cause = getattr(exc, "orig", None)
    cause = getattr(cause, "__cause__", None) or cause or exc
    state = getattr(cause, "sqlstate", None) or ""
    # Neither the message nor the traceback: both quote the values of the row,
    # device passwords included.
    logger.error(
        "Branch config transfer failed%s: %s, sqlstate %s, constraint %s",
        " in commit" if committing else "", type(cause).__name__, state or None,
        getattr(cause, "constraint_name", None),
    )
    if state in ("40P01", "55P03"):          # a deadlock, or the wait was too long
        return _database_busy()
    # An answer of the server itself is a definite no. The classes 08 and 57,
    # or no answer at all, mean that the connection is gone.
    refused = bool(state) and state[:2] not in ("08", "57")
    if committing and not refused:
        return TransferRefused(
            status.HTTP_503_SERVICE_UNAVAILABLE, "result_unknown",
            "Зв'язок із базою втрачено під час збереження, результат невідомий. "
            "Перевірте список збережених станів філії: якщо там з'явився новий, зміни "
            "збережено. Для нової філії — чи є вона у списку філій.")
    if not refused and (
        state or isinstance(cause, OSError) or getattr(exc, "connection_invalidated", False)
    ):
        return TransferRefused(
            status.HTTP_503_SERVICE_UNAVAILABLE, "connection_lost",
            "Зв'язок із базою втрачено, нічого не змінено.")
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"База відхилила імпорт: {type(exc).__name__}",
    )


async def _run_transfer(session: AsyncSession, dry_run: bool, work):
    """The report, or a refusal with a `code` beside its `detail`."""
    try:
        return await _transfer(session, dry_run, work)
    except TransferRefused as exc:
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code})


async def _transfer(session: AsyncSession, dry_run: bool, work) -> dict:
    """Await an import and keep it, or roll a preview or a refusal back."""
    async def roll_back() -> None:
        try:
            await session.rollback()
        except (SQLAlchemyError, OSError):
            pass                            # no connection, so nothing to undo

    limit = asyncio.timeout(_TRANSFER_LIMIT_SECONDS)
    try:
        async with limit:
            report = await work
    except branch_config_transfer.ImportBusy:
        await roll_back()
        raise TransferRefused(
            status.HTTP_409_CONFLICT, "import_running",
            "Інший імпорт конфігурації ще виконується. Спробуйте за хвилину.")
    except branch_config_transfer.RowsBusy:
        await roll_back()
        raise _database_busy()
    except branch_config_transfer.PreviewOutdated:
        await roll_back()
        raise TransferRefused(
            status.HTTP_409_CONFLICT, "preview_outdated",
            "Після перегляду дані на сервері змінилися, тому цей запит нічого не змінив. "
            "Якщо ви вже надсилали ці зміни, вони могли зберегтися: перевірте збережені стани "
            "філії (для нової філії — список філій). Якщо їх там немає, зробіть перегляд ще раз.")
    except branch_config_transfer.MalformedBundle as exc:
        await roll_back()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (SQLAlchemyError, OSError) as exc:       # TimeoutError is an OSError
        await roll_back()
        if limit.expired():
            logger.error("Branch config transfer stopped after %s s", _TRANSFER_LIMIT_SECONDS)
            raise TransferRefused(
                status.HTTP_409_CONFLICT, "db_busy",
                "Обробка тривала надто довго, тому її зупинено, нічого не змінено. Спробуйте "
                "ще раз за кілька хвилин, коли сервер буде менш завантажений.") from None
        raise _transfer_refusal(exc, committing=False) from None
    applied = report.ok and not dry_run
    if applied:
        try:
            await session.commit()
        except (SQLAlchemyError, OSError) as exc:
            await roll_back()
            raise _transfer_refusal(exc, committing=True) from None
    else:
        await roll_back()
    return {**asdict(report), "applied": applied}


@router.post(
    "/config-import",
    summary="Merge a branch configuration bundle into this installation",
)
async def import_branch_config(
    file: UploadFile = File(...),
    dry_run: bool = Query(
        default=True, description="Report what would change without keeping it"
    ),
    mode: Literal["update", "restore"] = Query(
        default="update",
        description="restore also makes histories and members exactly as in the file",
    ),
    target_branch_id: Optional[int] = Query(
        default=None, description="Branch the bundle updates; omit to match by the file"
    ),
    create_new: bool = Query(
        default=False, description="Always create a new branch instead of matching"
    ),
    lumg_map: Optional[str] = Form(
        default=None,
        description='JSON {"ЛУМГ у файлі": <id наявного ЛУМГ>} — renames, not duplicates',
    ),
    decisions: Optional[str] = Form(
        default=None,
        description='JSON {"<conflict key>": {"use": <id>}, {"create": true} or '
                    '{"confirm": true}}',
    ),
    fingerprint: Optional[str] = Form(
        default=None,
        description="From the preview: refuse with 409 if the outcome would differ now",
    ),
    admin: AppUser = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    """Merge a bundle, or preview the merge.

    The preview is the real import rolled back — that is what makes its counts
    exact and lets a constraint the file would violate surface before anyone
    presses «Застосувати» rather than after.

    `target_branch_id` / `create_new` / `lumg_map` / `decisions` carry what the
    file cannot decide for itself: which rows here this configuration IS.
    """
    content = await file.read()
    try:
        # In a thread: tens of megabytes keep the check and the parser busy for
        # seconds, and the event loop serves every other request of this worker.
        bundle = await asyncio.to_thread(lambda: _strict_json(content.decode("utf-8")))
    except (ValueError, RecursionError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Файл не читається як JSON: {exc}",
        )
    try:
        mapping = {
            name: int(lumg_id)
            for name, lumg_id in (_json_form(lumg_map, "зіставлення ЛУМГ") or {}).items()}
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="Некоректне зіставлення ЛУМГ: очікуються id")
    chosen = _checked_decisions(_json_form(decisions, "рішення щодо конфліктів"))
    return await _run_transfer(session, dry_run, branch_config_transfer.import_branch(
        session, bundle, dry_run=dry_run, mode=mode,
        target_branch_id=target_branch_id, create_new=create_new,
        lumg_map=mapping, decisions=chosen, user=admin.username, fingerprint=fingerprint,
    ))


@router.get(
    "/{branch_id}/config-snapshots",
    response_model=List[BranchConfigSnapshotInfo],
    summary="States of the branch's configuration that can be returned to",
)
async def list_config_snapshots(
    branch_id: int,
    admin: AppUser = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    """Newest first, one taken before every import."""
    return await ConfigTransferDao(session).snapshots(branch_id)


@router.post(
    "/{branch_id}/config-snapshots/{snapshot_id}/apply",
    summary="Return the branch's configuration to a snapshot, or preview that",
)
async def apply_config_snapshot(
    branch_id: int,
    snapshot_id: int,
    dry_run: bool = Query(
        default=True, description="Report what would change without keeping it"
    ),
    decisions: Optional[dict] = Body(default=None, embed=True),
    fingerprint: Optional[str] = Body(default=None, embed=True),
    admin: AppUser = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
):
    """The same report as an import gives. Undoable itself: the present state
    is snapshotted first."""
    try:
        return await _run_transfer(session, dry_run, branch_config_transfer.apply_snapshot(
            session, branch_id, snapshot_id, dry_run=dry_run,
            decisions=_checked_decisions(decisions), user=admin.username,
            fingerprint=fingerprint,
        ))
    except branch_config_transfer.SnapshotNotFound:
        raise HTTPException(status_code=404, detail="Збережений стан не знайдено")


grmu_branch_router = router
