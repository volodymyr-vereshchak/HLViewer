"""Alarm notifications: the preset, the users' choices and the preset's events.

Pairing starts with ends is not done here: like the desktop report, it is
calculation over rows, and `get_events` returns everything it needs.

Two clocks. `sys_archive.period` is the plant's wall clock (Europe/Kyiv);
`sys_archive.created_at` is written by the database's NOW() in the database's
own time zone. Neither may be computed from the other or from Python's clock:
a "since" for `created_after` comes only from `get_check_moment`.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import (
    ARRAY, BigInteger, and_, any_, delete, false, func, literal, or_,
    select, text, true, union_all,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from backend.db.dao.basic_dao import BasicDao
from backend.db.dao.custom_exceptions import DatabaseIntegrityError
from backend.db.models.gas_volume_calc_model import GasVolumeCalc
from backend.db.models.gas_volume_calc_type_model import GasVolumeCalcType
from backend.db.models.grmu_branch_model import GrmuBranch
from backend.db.models.hourly_archive_model import HourlyArchive
from backend.db.models.line_model import Line
from backend.db.models.lumg_model import Lumg
from backend.db.models.notify_model import (
    END_CODE_OFFSET,
    NotifyAlarm,
    NotifyAlarmCode,
    NotifyAlarmCodeIn,
    NotifyAlarmCodeRead,
    NotifyAlarmCreate,
    NotifyAlarmRead,
    NotifyAlarmUpdate,
    NotifyScope,
    NotifySettingsRead,
    NotifyUserAlarm,
    NotifyUserScope,
    NotifyUserSettings,
)
from backend.db.models.sys_archive_model import SysArchive
from backend.db.models.sys_type_model import SysType

# One import writes a line's hours and its events in transactions of their own,
# stamped apart by at most this.
ONE_IMPORT = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class NotifyEvent:
    """One start or end of a preset alarm.

    A start and its end agree on (line_id, start_code). `start_name` is there
    for an end whose start lies before the window.
    """

    line_id: int
    alarm_id: int
    period: datetime            # plant wall clock
    created_at: datetime        # database clock
    sys_type_id: int            # the code as archived
    start_code: int
    is_start: bool
    has_end: bool               # False: the device never closes this alarm
    name: str
    start_name: str


@dataclass(frozen=True, slots=True)
class NotifyLine:
    """A line with the names above it."""

    line_id: int
    line_name: str
    calc_id: int
    calc_name: str
    lumg_id: int
    lumg_name: str
    branch_id: int
    branch_name: str


@dataclass(frozen=True, slots=True)
class NotifyLastData:
    """The newest record of a line and what came with it."""

    line_id: int
    last_period: datetime       # plant wall clock
    created_at: datetime        # database clock
    first_period: datetime      # the oldest record of the same import
    hourly: bool                # False: the line has no hours, these are events


def _event_name(sys_name: Optional[str], alarm_name: str, code: int) -> str:
    """The dictionary's name, or the alarm's where it has none: 208 is dP above
    its limit on three types and is named on one of them."""
    return sys_name if sys_name is not None else f"{alarm_name} (код {code})"


def _among(column, ids: Iterable[int]):
    """`column = ANY(array)`: one bind parameter however many ids. An IN list
    stops at asyncpg's 32767, and an unrestricted user has every line."""
    return column == any_(literal(sorted(set(ids)), ARRAY(BigInteger)))


class NotifyDao(BasicDao):
    def __init__(self, session: AsyncSession):
        super().__init__(session=session)
        self.model = NotifyAlarm

    async def _commit(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as e:
            await self.session.rollback()
            raise DatabaseIntegrityError(str(e.orig)) from e

    # ── the preset ──────────────────────────────────────────────────────────

    async def list_alarms(self, active_only: bool = False) -> list[NotifyAlarmRead]:
        """The preset in its order, each alarm with its codes."""
        stmt = select(NotifyAlarm).order_by(NotifyAlarm.sort_order, NotifyAlarm.id)
        if active_only:
            stmt = stmt.where(NotifyAlarm.active.is_(True))
        return await self._with_codes((await self.session.execute(stmt)).scalars().all())

    async def get_alarm(self, alarm_id: int) -> Optional[NotifyAlarmRead]:
        alarm = await self.session.get(NotifyAlarm, alarm_id)
        return (await self._with_codes([alarm]))[0] if alarm else None

    async def _with_codes(self, alarms) -> list[NotifyAlarmRead]:
        codes: dict[int, list[NotifyAlarmCodeRead]] = defaultdict(list)
        for code in (await self.session.execute(
            select(NotifyAlarmCode)
            .where(_among(NotifyAlarmCode.alarm_id, [a.id for a in alarms]))
            .order_by(NotifyAlarmCode.gas_volume_calc_type_id, NotifyAlarmCode.start_code)
        )).scalars():
            codes[code.alarm_id].append(NotifyAlarmCodeRead(**code.model_dump(
                include={"gas_volume_calc_type_id", "start_code", "end_code"})))
        return [
            NotifyAlarmRead(**a.model_dump(exclude={"created_at", "updated_at"}),
                            codes=codes[a.id])
            for a in alarms
        ]

    async def create_alarm(self, data: NotifyAlarmCreate) -> NotifyAlarmRead:
        """Raises DatabaseIntegrityError if a code already belongs to an alarm."""
        fields = data.model_dump(exclude={"codes"})
        if fields["sort_order"] is None:
            fields["sort_order"] = (await self.session.execute(
                select(func.coalesce(func.max(NotifyAlarm.sort_order), 0) + 1)
            )).scalar_one()
        alarm = NotifyAlarm(**fields)
        try:
            self.session.add(alarm)
            await self.session.flush()
            await self._put_codes(alarm.id, data.codes)
        except IntegrityError as e:
            await self.session.rollback()
            raise DatabaseIntegrityError(str(e.orig)) from e
        await self._commit()
        return await self.get_alarm(alarm.id)

    async def update_alarm(
        self, alarm_id: int, data: NotifyAlarmUpdate
    ) -> Optional[NotifyAlarmRead]:
        """Changes the fields that were sent; None if there is no such alarm.
        `codes`, when sent, replaces the whole list. Raises
        DatabaseIntegrityError if a code belongs to another alarm."""
        # Locked, so that two admins saving at once replace the codes in turn.
        alarm = await self.session.get(NotifyAlarm, alarm_id, with_for_update=True)
        if alarm is None:
            return None
        try:
            for key, value in data.model_dump(exclude_unset=True, exclude={"codes"}).items():
                setattr(alarm, key, value)
            if data.codes is not None:
                await self.session.execute(
                    delete(NotifyAlarmCode).where(NotifyAlarmCode.alarm_id == alarm_id))
                await self._put_codes(alarm_id, data.codes)
        except IntegrityError as e:
            await self.session.rollback()
            raise DatabaseIntegrityError(str(e.orig)) from e
        await self._commit()
        return await self.get_alarm(alarm_id)

    async def _put_codes(self, alarm_id: int, codes: list[NotifyAlarmCodeIn]) -> None:
        if not codes:
            return
        self.session.add_all([
            NotifyAlarmCode(
                alarm_id=alarm_id,
                gas_volume_calc_type_id=c.gas_volume_calc_type_id,
                start_code=c.start_code,
                end_code=c.start_code - END_CODE_OFFSET if c.has_end else None,
            )
            for c in codes
        ])
        await self.session.flush()
        # A code that starts one alarm and ends another would make every such
        # event both at once.
        start, end = aliased(NotifyAlarmCode), aliased(NotifyAlarmCode)
        clash = (await self.session.execute(
            select(start.gas_volume_calc_type_id, start.start_code)
            .join(end, and_(
                end.gas_volume_calc_type_id == start.gas_volume_calc_type_id,
                end.end_code == start.start_code,
            ))
            .limit(1)
        )).first()
        if clash:
            await self.session.rollback()
            raise DatabaseIntegrityError(
                f"Code {clash.start_code} of calculator type "
                f"{clash.gas_volume_calc_type_id} is both a start and an end"
            )

    async def delete_alarm(self, alarm_id: int) -> bool:
        """Deletes the alarm with its codes AND every user's choice of it. To
        only hide it, set `active` to False."""
        result = await self.session.execute(
            delete(NotifyAlarm).where(NotifyAlarm.id == alarm_id))
        await self._commit()
        return result.rowcount > 0

    # ── a user's choice ─────────────────────────────────────────────────────

    async def get_settings(self, user_id: int) -> NotifySettingsRead:
        """What the user follows. Without a saved choice: the default alarms
        and no lines."""
        saved = (await self.session.execute(
            select(NotifyUserSettings).where(NotifyUserSettings.user_id == user_id)
        )).scalar_one_or_none()
        alarms_configured = bool(saved and saved.alarms_configured)

        followed = (
            select(NotifyUserAlarm.alarm_id).where(NotifyUserAlarm.user_id == user_id)
        )
        alarm_ids = (await self.session.execute(
            select(NotifyAlarm.id)
            .where(
                NotifyAlarm.active.is_(True),
                NotifyAlarm.id.in_(followed) if alarms_configured
                else NotifyAlarm.default_on.is_(True),
            )
            .order_by(NotifyAlarm.sort_order, NotifyAlarm.id)
        )).scalars().all()

        scope = NotifyScope()
        for row in (await self.session.execute(
            select(NotifyUserScope.branch_id, NotifyUserScope.lumg_id, NotifyUserScope.line_id)
            .where(NotifyUserScope.user_id == user_id)
            .order_by(NotifyUserScope.id)
        )):
            if row.branch_id is not None:
                scope.branch_ids.append(row.branch_id)
            elif row.lumg_id is not None:
                scope.lumg_ids.append(row.lumg_id)
            else:
                scope.line_ids.append(row.line_id)

        return NotifySettingsRead(
            alarms_configured=alarms_configured,
            scope_configured=bool(saved and saved.scope_configured),
            alarm_ids=list(alarm_ids),
            scope=scope,
        )

    async def replace_settings(
        self,
        user_id: int,
        alarm_ids: Optional[list[int]] = None,
        scope: Optional[NotifyScope] = None,
    ) -> NotifySettingsRead:
        """Replaces the alarms, the lines or both, in one transaction.

        None leaves that half as it was, never-configured included; an empty
        list or scope is a choice of nothing. A chosen alarm the admin has
        switched off is not on the user's screen, so its absence from
        `alarm_ids` does not drop it.

        Raises DatabaseIntegrityError for an id that does not exist. Whether
        the user may see the branches and lines is the caller's to check;
        `resolve_line_ids` never returns more than is allowed anyway."""
        touched = {}
        if alarm_ids is not None:
            touched["alarms_configured"] = True
        if scope is not None:
            touched["scope_configured"] = True
        if not touched:
            return await self.get_settings(user_id)
        try:
            # First, because it locks the user's row: two phones saving at once
            # go one after the other and the later choice stands whole.
            await self.session.execute(
                insert(NotifyUserSettings).values(user_id=user_id, **touched)
                .on_conflict_do_update(
                    index_elements=["user_id"], set_={**touched, "updated_at": func.now()})
            )
            if alarm_ids is not None:
                switched_off = select(NotifyAlarm.id).where(NotifyAlarm.active.is_(False))
                await self.session.execute(
                    delete(NotifyUserAlarm).where(
                        NotifyUserAlarm.user_id == user_id,
                        ~_among(NotifyUserAlarm.alarm_id, alarm_ids),
                        NotifyUserAlarm.alarm_id.not_in(switched_off),
                    ).execution_options(synchronize_session=False)
                )
                if alarm_ids:
                    await self.session.execute(
                        insert(NotifyUserAlarm)
                        .values([{"user_id": user_id, "alarm_id": a}
                                 for a in sorted(set(alarm_ids))])
                        .on_conflict_do_nothing(constraint="uq_notify_user_alarm")
                    )
            if scope is not None:
                await self.session.execute(
                    delete(NotifyUserScope).where(NotifyUserScope.user_id == user_id)
                    .execution_options(synchronize_session=False))
                self.session.add_all([
                    NotifyUserScope(user_id=user_id, **{column: target})
                    for column, targets in (
                        ("branch_id", scope.branch_ids),
                        ("lumg_id", scope.lumg_ids),
                        ("line_id", scope.line_ids),
                    )
                    for target in dict.fromkeys(targets)
                ])
                await self.session.flush()
        except IntegrityError as e:
            await self.session.rollback()
            raise DatabaseIntegrityError(str(e.orig)) from e
        await self._commit()
        return await self.get_settings(user_id)

    async def resolve_line_ids(
        self, user_id: int, allowed_line_ids: Optional[list[int]]
    ) -> list[int]:
        """The user's lines as of now, sorted. `allowed_line_ids` is what they
        may see (get_allowed_line_ids): None = everything, [] = nothing."""
        if allowed_line_ids is not None and not allowed_line_ids:
            return []
        mine = NotifyUserScope.user_id == user_id
        stmt = (
            select(Line.id)
            .join(GasVolumeCalc, Line.gas_volume_calc_id == GasVolumeCalc.id)
            .join(Lumg, GasVolumeCalc.lumg_id == Lumg.id)
            .where(or_(
                Line.id.in_(select(NotifyUserScope.line_id)
                            .where(mine, NotifyUserScope.line_id.is_not(None))),
                Lumg.id.in_(select(NotifyUserScope.lumg_id)
                            .where(mine, NotifyUserScope.lumg_id.is_not(None))),
                Lumg.branch_id.in_(select(NotifyUserScope.branch_id)
                                   .where(mine, NotifyUserScope.branch_id.is_not(None))),
            ))
            .order_by(Line.id)
        )
        if allowed_line_ids is not None:
            stmt = stmt.where(_among(Line.id, allowed_line_ids))
        return list((await self.session.execute(stmt)).scalars())

    # ── events ──────────────────────────────────────────────────────────────

    async def get_check_moment(self) -> datetime:
        """The "since" for the caller's NEXT check, on the clock of
        `sys_archive.created_at`. Read it BEFORE the events of this check.

        An event may be returned by two checks, but none is ever lost. A row is
        stamped when its transaction begins and seen only once that commits, so
        the moment steps back to the oldest import still open. Only imports:
        archives are written through `update_session_factory` alone, whose
        connections are named hlviewer_update (backend/db/engine.py). Anything
        else, a ДПД poll or a forgotten pgAdmin, may stay open for hours and
        would make the same alarms new on every check.

        The clock is read before the list of transactions, not after: an import
        that begins in between is in neither. The second taken off covers one
        that has its time but is not in the list yet."""
        # The list is remembered until the transaction ends; ask for a new one.
        await self.session.execute(text("SELECT pg_stat_clear_snapshot()"))
        return (await self.session.execute(text(
            "SELECT (LEAST(statement_timestamp(), MIN(xact_start))"
            "        - interval '1 second')::timestamp "
            "FROM pg_stat_activity "
            "WHERE datname = current_database() AND application_name = 'hlviewer_update' "
            "  AND pid <> pg_backend_pid()"
        ))).scalar_one()

    async def get_events(
        self,
        line_ids: Optional[list[int]],
        alarm_ids: Optional[list[int]],
        from_period: datetime,
        to_period: datetime,
        created_after: Optional[datetime] = None,
        *,
        or_period_after: Optional[datetime] = None,
    ) -> list[NotifyEvent]:
        """Starts and ends of the preset's alarms with from <= period <= to,
        ordered by line, then as they happened.

        For both id lists None = all and [] = nothing. Alarms that are switched
        off are never returned. `created_after` keeps the rows imported later
        than a moment from `get_check_moment`; the window still applies, so a
        backfill of old archives brings nothing. An alarm that is still going
        on needs its whole window, without `created_after`.

        `or_period_after` adds to `created_after` the rows of the window that
        happened later than this, whenever they were imported. A device whose
        clock runs ahead delivers events from beyond `to_period`; they are new
        at the check whose window first reaches them, so pass the previous
        check's `to_period`. Alone it means nothing and raises ValueError."""
        if or_period_after is not None and created_after is None:
            raise ValueError("or_period_after needs created_after")
        if (line_ids is not None and not line_ids) or (
            alarm_ids is not None and not alarm_ids
        ):
            return []
        code = NotifyAlarmCode

        def side(column, is_start):
            stmt = select(
                code.gas_volume_calc_type_id.label("type_id"),
                column.label("sys_type_id"),
                code.start_code,
                code.end_code.is_not(None).label("has_end"),
                code.alarm_id,
                NotifyAlarm.name_uk.label("alarm_name"),
                (true() if is_start else false()).label("is_start"),
            ).join(NotifyAlarm, NotifyAlarm.id == code.alarm_id).where(
                NotifyAlarm.active.is_(True), column.is_not(None))
            return stmt if alarm_ids is None else stmt.where(_among(code.alarm_id, alarm_ids))

        codes = union_all(side(code.start_code, True), side(code.end_code, False)).subquery("codes")
        # The rows of the window are taken first, by line and time or by time
        # alone, and only then matched with the codes. Left to itself the
        # planner may walk the archive index once per code of the preset, 1500
        # times: such a plan took 2.4 s on five million rows, this one 0.06 s.
        window = select(
            SysArchive.id, SysArchive.line_id, SysArchive.period,
            SysArchive.created_at, SysArchive.sys_type_id,
        ).where(SysArchive.period >= from_period, SysArchive.period <= to_period)
        if line_ids is not None:
            window = window.where(_among(SysArchive.line_id, line_ids))
        if created_after is not None:
            # As a subquery the value is hidden from the planner. Its statistics
            # end before the last import, so it would expect one new row, and
            # with the 1600 that came after an outage compare each to every code.
            new = SysArchive.created_at > select(literal(created_after)).scalar_subquery()
            if or_period_after is not None:
                new = or_(new, SysArchive.period > or_period_after)
            window = window.where(new)
        window = window.cte("event_window").prefix_with("MATERIALIZED")

        name, start_name = aliased(SysType), aliased(SysType)
        stmt = (
            select(
                window.c.line_id, codes.c.alarm_id, window.c.period,
                window.c.created_at, window.c.sys_type_id, codes.c.start_code,
                codes.c.is_start, codes.c.has_end, codes.c.alarm_name,
                name.sys_name, start_name.sys_name.label("start_name"),
            )
            .join(Line, window.c.line_id == Line.id)
            .join(GasVolumeCalc, Line.gas_volume_calc_id == GasVolumeCalc.id)
            .join(GasVolumeCalcType, GasVolumeCalc.type_id == GasVolumeCalcType.id)
            .join(codes, and_(
                codes.c.type_id == GasVolumeCalcType.type_id,
                codes.c.sys_type_id == window.c.sys_type_id,
            ))
            .outerjoin(name, and_(
                name.gas_volume_calc_type_id == codes.c.type_id,
                name.sys_type_id == codes.c.sys_type_id,
            ))
            .outerjoin(start_name, and_(
                start_name.gas_volume_calc_type_id == codes.c.type_id,
                start_name.sys_type_id == codes.c.start_code,
            ))
            .order_by(window.c.line_id, window.c.period, window.c.id)
        )
        return [
            NotifyEvent(
                line_id=r.line_id, alarm_id=r.alarm_id, period=r.period,
                created_at=r.created_at, sys_type_id=r.sys_type_id,
                start_code=r.start_code, is_start=r.is_start, has_end=r.has_end,
                name=_event_name(r.sys_name, r.alarm_name, r.sys_type_id),
                start_name=_event_name(r.start_name, r.alarm_name, r.start_code),
            )
            for r in await self.session.execute(stmt)
        ]

    async def get_last_data(
        self,
        line_ids: Optional[list[int]],
        until: datetime,
        look_back: timedelta = timedelta(days=3),
    ) -> dict[int, NotifyLastData]:
        """Each line's newest record with period <= until, by line id. None =
        every line, [] = none. A line without any data is absent.

        Hours decide. Events, of any code, are asked only for a line that has no
        hour at all up to `until`, however old its hours are.

        `first_period` is the oldest record whose `created_at` lies within
        ONE_IMPORT of the newest record's. It is looked for no further than
        `look_back` before that record: a first import brings years."""
        if line_ids is not None and not line_ids:
            return {}
        out: dict[int, NotifyLastData] = {}
        rest = line_ids
        for model in (HourlyArchive, SysArchive):
            # Line by line: one step into the (line_id, period) index for each,
            # and a line without data costs no more than one with them.
            last = (
                select(model.period, model.created_at)
                .where(model.line_id == Line.id, model.period <= until)
                .order_by(model.period.desc(), model.created_at.desc())
                .limit(1).correlate(Line).lateral("last")
            )
            first = (
                select(func.min(model.period).label("period"))
                .where(
                    model.line_id == Line.id,
                    model.period <= last.c.period,
                    model.period > last.c.period - look_back,
                    model.created_at.between(
                        last.c.created_at - ONE_IMPORT, last.c.created_at + ONE_IMPORT),
                )
                .correlate(Line, last).lateral("first")
            )
            stmt = (
                select(Line.id, last.c.period, last.c.created_at,
                       first.c.period.label("first_period"))
                .select_from(Line).outerjoin(last, true()).outerjoin(first, true())
            )
            if rest is not None:
                stmt = stmt.where(_among(Line.id, rest))
            rest = []
            for r in await self.session.execute(stmt):
                if r.period is None:
                    rest.append(r.id)
                else:
                    out[r.id] = NotifyLastData(
                        line_id=r.id, last_period=r.period, created_at=r.created_at,
                        first_period=r.first_period, hourly=model is HourlyArchive)
            if not rest:
                break
        return out

    async def get_line_names(self, line_ids: Optional[list[int]]) -> dict[int, NotifyLine]:
        """The lines with the names of their calculator, ЛУМГ and branch, by
        line id. None = every line, [] = none."""
        if line_ids is not None and not line_ids:
            return {}
        stmt = (
            select(
                Line.id.label("line_id"), Line.name.label("line_name"),
                GasVolumeCalc.id.label("calc_id"), GasVolumeCalc.name.label("calc_name"),
                Lumg.id.label("lumg_id"), Lumg.name.label("lumg_name"),
                GrmuBranch.id.label("branch_id"), GrmuBranch.name.label("branch_name"),
            )
            .join(GasVolumeCalc, Line.gas_volume_calc_id == GasVolumeCalc.id)
            .join(Lumg, GasVolumeCalc.lumg_id == Lumg.id)
            .join(GrmuBranch, Lumg.branch_id == GrmuBranch.id)
        )
        if line_ids is not None:
            stmt = stmt.where(_among(Line.id, line_ids))
        return {
            r.line_id: NotifyLine(**r._mapping) for r in await self.session.execute(stmt)
        }
