"""The writes of an import, in an order the unique constraints allow.

Names, numbers and uids may be swapped between rows, so a row that holds a
value another row is about to take is first parked under a temporary one.

Nothing here commits; the caller does, or rolls a preview back.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime
from typing import Any, Callable, Iterable, Optional

from sqlalchemy import delete, exists, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.dao.config_transfer_dao import ConfigTransferDao
from backend.db.models.config_transfer_model import ConfigUidAlias
from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.db.models.dpd_cache_model import DpdDailyArchive, DpdHourlyArchive
from backend.db.models.dpd_line_model import (
    DpdLine, DpdLineDailyArchive, DpdLineDevice, DpdLineHourlyArchive,
)
from backend.db.models.enterprise_model import DpdDevice, Enterprise, EnterpriseDevice
from backend.db.models.gas_route_model import GasRouteMember
from backend.db.models.grmu_branch_model import (
    BranchConfigMapping, BranchDataPath, GrmuBranch, GrmuBranchDeviceMapping,
    GrmuBranchDpdCredential, VirtualLineMember,
)
from backend.db.models.lumg_model import LumgDataPath, LumgEisCode
from backend.db.models.polling_model import PollDevice
from backend.services import device_history
from backend.services.archive_cleanup import FIRST_EVER
from backend.services.config_transfer import removal
from backend.services.config_transfer.bundle import (
    CARD_SECRETS, CARD_SETTINGS, CARD_SWITCHES, MODELS, Bundle, Corrector, Item,
    as_int, corrector_cards, ident, mapping_date, scalars,
)
from backend.services.config_transfer.matching import Matcher
from backend.services.config_transfer.report import BranchImportReport, BundleError

SECRETS = {"password", *CARD_SECRETS}

#: How long an import may wait in all for the loaders that hold its rows.
LOCK_WAIT_SECONDS = 30


def _hour(stamp: datetime) -> str:
    """The screens keep whole hours."""
    return stamp.replace(minute=0, second=0, microsecond=0).isoformat()


#: What a history entry or a member is, apart from its id: the screens save a
#: point by writing all of its entries anew.
PART_KEYS: dict[str, Callable[[Any], tuple]] = {
    "enterprise_device": lambda r: (r.enterprise_id, r.device_id, _hour(r.installed_from)),
    "dpd_line_device": lambda r: (
        r.dpd_line_id, r.ser_num, r.ch_num, r.corector_type_id, _hour(r.installed_from)),
    "virtual_line_member": lambda r: (r.virtual_line_id, r.line_id, r.dpd_line_id),
    "gas_route_member": lambda r: (r.route_id, r.line_id),
}

#: The columns each table keeps unique inside its parent; the last of them is
#: the one parked.
UNIQUE = {
    "lumg": [("name",)],
    "gas_volume_calc": [("lumg_id", "address"), ("lumg_id", "name")],
    "gas_volume_line": [("gas_volume_calc_id", "line")],
    "dpd_line": [("name",)],
    "virtual_line": [("name",)],
    "gas_route": [("number",)],
    "enterprise": [],
}
NUMBERS = {"address", "line"}
#: Warnings of one sort that are shown one by one.
MANY = 30


def _plain(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value) if isinstance(value, uuid.UUID) else value


class Writer:
    def __init__(
        self, session: AsyncSession, report: BranchImportReport, aliases: dict,
        *, restore: bool = False, undo: bool = False, decisions: Optional[dict] = None,
        made_by_import: Optional[dict[str, set[int]]] = None,
        made_parts: Optional[dict[str, set[tuple]]] = None,
        known_clashes: Iterable[tuple] = (),
    ):
        self.session, self.report = session, report
        self.aliases = aliases                  # (kind, foreign uid) → local uid
        self.undo = undo
        self.exact = restore or undo            # histories and members as in the file
        self.decisions = decisions or {}
        self.made = made_by_import or {}
        self.made_parts = made_parts or {}      # {table: PART_KEYS of what it added}
        # Of the state that undo returns to: a part of it, not its doing.
        self.known_clashes = set(known_clashes)
        self._clashes_before: dict[tuple, tuple[str, str]] = {}
        self.row: dict[Item, Any] = {}
        self._added: list[tuple[str, Any]] = []
        self._before: dict[tuple, Any] = {}     # (id(row), column) → value parked
        self._alias_before: dict[tuple, Any] = {}
        self._names: dict[str, dict[int, str]] = defaultdict(dict)

    # ── Recording ─────────────────────────────────────────────────────────────

    def add(self, table: str, row, label: str, *, listed: bool = True) -> None:
        self.session.add(row)
        self._added.append((table, row))
        self.report.created[table] = self.report.created.get(table, 0) + 1
        if listed:
            self.report.created_rows.append({"entity": table, "label": label})

    def apply(self, table: str, row, values: dict, label: str, how: str = "key") -> bool:
        """Copy `values` onto `row` and record what actually changed: an
        unchanged file must report nothing."""
        fields = []
        for column, new in values.items():
            old = self._before.pop((id(row), column), getattr(row, column))
            if getattr(row, column) != new:
                setattr(row, column, new)
            if old == new:
                continue
            secret = column in SECRETS
            fields.append({
                "field": column, "secret": secret,
                "old": None if secret else self._shown(column, old),
                "new": None if secret else self._shown(column, new)})
        if fields:
            self.report.updated[table] = self.report.updated.get(table, 0) + 1
            self.report.changes.append({
                "entity": table, "id": row.id, "label": label, "matched_by": how,
                "fields": fields})
        return bool(fields)

    def _shown(self, column: str, value: Any) -> Any:
        return self._names[column].get(value, _plain(value))

    def alias(self, kind: str, uid: uuid.UUID, local_uid: Optional[uuid.UUID]) -> bool:
        """Remember a foreign uid (None: forget it). False when already known."""
        old = self.aliases.get((kind, uid))
        if old == local_uid:
            return False
        self._alias_before.setdefault((kind, uid), old)
        self.aliases[(kind, uid)] = local_uid
        return True

    async def _remove(self, table: str, model, rows: Iterable, label: Callable,
                      listed: bool = True) -> None:
        rows = list(rows)
        if not rows:
            return
        await self.session.execute(
            delete(model).where(model.id.in_([r.id for r in rows]))
            .execution_options(synchronize_session=False))
        self.report.removed[table] = self.report.removed.get(table, 0) + len(rows)
        if listed:
            self.report.removed_rows.extend(
                {"entity": table, "label": label(r)} for r in rows)

    def _was_made(self, table: str, row) -> bool:
        if row.id in self.made.get(table, ()):
            return True
        parts = self.made_parts.get(table)
        return bool(parts) and PART_KEYS[table](row) in parts

    # ── The whole bundle ──────────────────────────────────────────────────────

    async def write(
        self, bundle: Bundle, matcher: Matcher, branch: Optional[GrmuBranch],
        types: dict[int, int],
    ) -> GrmuBranch:
        self.bundle, self.matcher, self.local = bundle, matcher, matcher.local
        for kind, columns in (
            ("lumg", ["lumg_id"]), ("gas_volume_calc", ["gas_volume_calc_id"]),
            ("gas_volume_line", ["line_id"]), ("dpd_line", ["dpd_line_id"]),
            ("gas_route", ["route_id"]),
        ):
            for row_id, row in self.local.rows[kind].items():
                for column in columns:
                    self._names[column][row_id] = self.local.label(kind, row)
        self._names["type_id"] = {row_id: code for code, row_id in types.items()}
        await removal.take(self.session, self._rows_to_take(), LOCK_WAIT_SECONDS)

        branch = await self._branch(branch)
        self.branch_id = branch.id

        def lumg_id(item: Item) -> Optional[int]:
            return self.row[item.lumg].id if item.lumg else None

        await self._rows("lumg", lambda i: {"branch_id": branch.id})
        await self._lumg_paths()
        await self._eis_codes()
        await self._rows("gas_volume_calc", lambda i: {
            "lumg_id": self.row[i.parent].id,
            "type_id": types[int(i.raw["type_id"])] if i.raw.get("type_id") is not None
            else None})
        await self._rows("gas_volume_line", lambda i: {
            "gas_volume_calc_id": self.row[i.parent].id})
        await self._rows("dpd_line", lambda i: {
            "branch_id": branch.id, "lumg_id": lumg_id(i)})
        await self._dpd_history()
        await self._rows("virtual_line", lambda i: {
            "branch_id": branch.id, "lumg_id": lumg_id(i)})
        await self._ring_members()
        await self._rows("gas_route", lambda i: {"branch_id": branch.id})
        await self._route_members()
        await self._rows("enterprise", lambda i: {
            "branch_id": branch.id,
            "line_id": self.row[i.line].id
            if i.line and i.line.kind == "gas_volume_line" else None,
            "dpd_line_id": self.row[i.line].id
            if i.line and i.line.kind == "dpd_line" else None})
        await self._devices()
        await self._enterprise_history()
        await self._cards()
        await self._config_mappings()
        await self._device_mappings()
        await self.session.flush()
        if self.undo:
            await self._drop_made()
        await self._check_history()

        if self.report.created.get("branch_data_path") or self.report.created.get(
            "lumg_data_path"
        ):
            if not self.undo:
                self.report.warnings.append(
                    "Нові шляхи до даних заведено неактивними — цей сервер не бачить диск "
                    "філії. Якщо шлях мережевий і доступний, увімкніть його у «Шляхи до "
                    "даних».")
        if not self.undo:
            await self._announce_requests()
        return branch

    def _rows_to_take(self) -> dict[str, set[int]]:
        """What a loader's row can refer to and the import changes the key of,
        may remove, or may take the archive of out of sight. Any other change
        does not get in a loader's way."""
        out: dict[str, set[int]] = {}
        for kind in MODELS:
            uids = {i.uid for i in self.bundle.items[kind] if i.uid is not None}
            columns = {c for unique in UNIQUE[kind] for c in unique}
            rows = {r.id for r in self.matcher.unclaimed(kind)
                    if self._was_made(kind, r) or r.export_uid in uids}
            for item in self.bundle.items[kind]:
                row = self.matcher.row_of(item)
                if row is None:
                    continue
                values = dict(item.values)
                if item.parent is not None:
                    parent = self.matcher.row_of(item.parent)
                    column = "lumg_id" if kind == "gas_volume_calc" else "gas_volume_calc_id"
                    values[column] = parent.id if parent is not None else None
                if (item.uid is not None and row.export_uid != item.uid) or any(
                    getattr(row, c) != values[c] for c in columns
                ):
                    rows.add(row.id)
            out[kind] = rows

        devices = set(self.made.get("dpd_device", ()))
        for item in self.bundle.items["enterprise"]:
            row = self.matcher.row_of(item)
            stays = self.local.history.get(("enterprise", row.id), []) if row else []
            if {(s.ident, s.row.installed_from, s.row.removed_at) for s in stays} != {
                (d.ident, d.installed_from, d.removed_at) for d in item.devices
            }:
                devices |= {s.row.device_id for s in stays}
        for row in self.matcher.unclaimed("enterprise"):
            if self._was_made("enterprise", row):
                devices |= {s.row.device_id
                            for s in self.local.history.get(("enterprise", row.id), [])}
        out["dpd_device"] = devices
        return {table: ids for table, ids in out.items() if ids}

    # ── Філія ─────────────────────────────────────────────────────────────────

    async def _branch(self, branch: Optional[GrmuBranch]) -> GrmuBranch:
        data, uid = self.bundle.branch, self.bundle.uid
        values = {
            "name": data["name"], "short_name": data.get("short_name"),
            "region": data.get("region"), "active": bool(data.get("active", True))}
        if branch is None:
            branch = GrmuBranch(**values, export_uid=uid or uuid.uuid4())
            self.add("grmu_branch", branch, branch.name)
        else:
            self.apply("grmu_branch", branch, values, branch.name, self.report.matched_by)
            if uid is not None:
                branch.export_uid = uid
        await self.session.flush()
        await self._path("branch_data_path", BranchDataPath, "branch_id", branch.id,
                         data.get("data_path"), branch.name)
        await self._credential(data.get("dpd_credential"), branch)
        return branch

    async def _path(self, table, model, column, owner_id, payload, label) -> None:
        row = (await scalars(self.session, select(model).where(
            getattr(model, column) == owner_id)) or [None])[0]
        if not payload:
            if row is not None and self.undo and self._was_made(table, row):
                await self._remove(table, model, [row], lambda r: label)
            return
        # A path this server has never seen starts inactive: the file poller
        # walks active paths every two minutes, and the branch's disk is not
        # this server's. Whether it is reachable is a local decision, so an
        # existing row keeps its own switch; only undo puts that back too.
        active = {"active": bool(payload.get("active"))} if self.undo else {}
        if row is None:
            row = model(**{column: owner_id}, path=payload["path"],
                        active=active.get("active", False))
            self.add(table, row, label)
        elif row.active and row.path != payload["path"] and not self.undo:
            # The poller reads this folder now. Another one under the same
            # ЛУМГ would put a stranger's archive into its lines.
            self.report.conflict(
                f"path:{table}:{row.id}", table, label, "path_kept",
                f"Шлях до даних «{label}» тут увімкнено і він інший: тут «{row.path}», "
                f"у файлі «{payload['path']}». Місцевий залишено.",
                [], blocking=False, can_create=False)
        else:
            self.apply(table, row, {"path": payload["path"], **active}, label)

    async def _credential(self, payload: Optional[dict], branch: GrmuBranch) -> None:
        table, model = "grmu_branch_dpd_credential", GrmuBranchDpdCredential
        row = (await scalars(self.session, select(model).where(
            model.branch_id == branch.id)) or [None])[0]
        if not payload:
            if row is not None and self.undo and self._was_made(table, row):
                await self._remove(table, model, [row], lambda r: branch.name)
            return
        values = {
            "username": payload.get("username") or "",
            "api_base_url": payload.get("api_base_url"),
            "auth_url": payload.get("auth_url"),
            "timeout_sec": int(payload.get("timeout_sec") or 30)}
        password = payload.get("password")
        if password is not None:
            values["password"] = password
        if row is None:
            if password is None:
                self.report.warnings.append(
                    "Пароль ДПД у файлі відсутній — доступ створено з порожнім паролем, "
                    "введіть його у «Доступ ДПД».")
            self.add(table, model(branch_id=branch.id, **{"password": "", **values}),
                     branch.name)
            return
        if password is None:
            self.report.warnings.append(
                "Пароль ДПД у файлі відсутній — наявний пароль залишено без змін.")
        self.apply(table, row, values, branch.name)

    # ── Rows with a uid ───────────────────────────────────────────────────────

    async def _rows(self, kind: str, links: Callable[[Item], dict]) -> None:
        """Adopt uids, park, update, insert — each step flushed, because within
        one flush inserts go before updates."""
        model, items = MODELS[kind], self.bundle.items[kind]
        values = {item: {**item.values, **links(item)} for item in items}
        new_uid = await self._identities(kind, items)
        await self._park(kind, values)

        counts = self.report.matched.setdefault(kind, {}) if items else {}
        for item in items:
            found = self.matcher.match.get(item)
            if found is None:
                continue
            self.row[item] = found.row
            counts[found.how] = counts.get(found.how, 0) + 1
            self.apply(kind, found.row, values[item], item.label, found.how)
        await self.session.flush()
        for item in items:
            if item in self.row:
                continue
            row = model(**values[item], export_uid=new_uid[item])
            self.row[item] = row
            # A tree under a new parent is told by its counts.
            self.add(kind, row, item.label, listed=not (
                item.parent and self.matcher.row_of(item.parent) is None))
        await self.session.flush()

        column = {"lumg": "lumg_id", "gas_volume_calc": "gas_volume_calc_id",
                  "gas_volume_line": "line_id", "dpd_line": "dpd_line_id",
                  "gas_route": "route_id"}.get(kind)
        for item in items:
            if column:
                self._names[column].setdefault(self.row[item].id, item.label)

        for row in self.matcher.unclaimed(kind):
            if self._was_made(kind, row):
                continue                        # _drop_made decides
            self.report.leftover(kind, self._local_label(kind, row))

    def _local_label(self, kind: str, row) -> str:
        if kind == "gas_volume_line":
            return row.name or f"№{row.line}"
        return self.local.label(kind, row)

    async def _identities(self, kind: str, items: list[Item]) -> dict[Item, uuid.UUID]:
        """Give matched rows the uids of the file and return those of the rows
        to be created. A uid that a row of another branch holds stays there;
        the row here is remembered under it as an alias."""
        model, branch_rows = MODELS[kind], self.local.rows[kind]
        uids = [i.uid for i in items if i.uid is not None]
        holders = {uid: row_id for uid, row_id in await self.session.execute(
            select(model.export_uid, model.id).where(model.export_uid.in_(uids)))}
        out: dict[Item, uuid.UUID] = {}
        adopt: list[tuple[Any, uuid.UUID, uuid.UUID]] = []
        taken: list[Item] = []
        for item in items:
            found = self.matcher.match.get(item)
            row = found.row if found else None
            if item.uid is None:
                out[item] = uuid.uuid4()
                continue
            holder = holders.get(item.uid)
            if holder is not None and (row is None or holder != row.id):
                if holder not in branch_rows:
                    out[item] = row.export_uid if row is not None else uuid.uuid4()
                    if self.alias(kind, item.uid, out[item]):
                        taken.append(item)
                    continue
                branch_rows[holder].export_uid = uuid.uuid4()
            out[item] = item.uid
            if row is not None and row.export_uid != item.uid and found.how != "alias":
                adopt.append((row, item.uid, row.export_uid))
        await self.session.flush()

        wanted = set(uids)
        for row, uid, old in adopt:
            row.export_uid = uid
            if self.undo or old in wanted:
                continue
            # Files exported before this import know the row by its old uid.
            for key, local_uid in list(self.aliases.items()):
                if key[0] == kind and local_uid == old:
                    self.alias(*key, uid)
            self.alias(kind, old, uid)
        await self.session.flush()

        if taken:
            self.report.conflict(
                f"uid:{kind}", kind, ", ".join(i.label for i in taken[:3])
                + (" …" if len(taken) > 3 else ""), "uid_taken",
                f"Ідентифікатори з файлу вже мають рядки іншої філії цього сервера "
                f"({len(taken)}). Рядкам цієї філії залишено власні, відповідність "
                "запам'ятовано.", [], blocking=False, can_create=False)
        return out

    async def _park(self, kind: str, values: dict[Item, dict]) -> None:
        movable = [m.row for i, m in self.matcher.match.items() if i.kind == kind]
        movable += [r for r in self.matcher.unclaimed(kind) if self._was_made(kind, r)]
        for columns in UNIQUE[kind]:
            wanted = {tuple(v[c] for c in columns): self.matcher.row_of(i)
                      for i, v in values.items()}
            column = columns[-1]
            for row in movable:
                held = tuple(self._before.get((id(row), c), getattr(row, c)) for c in columns)
                if held in wanted and wanted[held] is not row:
                    self._before.setdefault((id(row), column), getattr(row, column))
                    setattr(row, column, -row.id if column in NUMBERS else f"~{row.id}")
        await self.session.flush()

    # ── ЛУМГ: шляхи, ЄІС-коди ─────────────────────────────────────────────────

    async def _lumg_paths(self) -> None:
        for item in self.bundle.items["lumg"]:
            await self._path("lumg_data_path", LumgDataPath, "lumg_id",
                             self.row[item].id, item.raw.get("data_path"), item.name)

    async def _eis_codes(self) -> None:
        # Unique across the WHOLE database: on a server holding several
        # branches two of them can genuinely claim one code. It is moved inside
        # this branch and left alone in another.
        table = "lumg_eis_code"
        rows = {r.eis_code: r for r in await scalars(self.session, select(LumgEisCode))}
        wanted: set[str] = set()
        for item in self.bundle.items["lumg"]:
            lumg_id = self.row[item].id
            for code in item.raw.get("eis_codes") or []:
                wanted.add(code)
                row = rows.get(code)
                if row is None:
                    rows[code] = LumgEisCode(lumg_id=lumg_id, eis_code=code)
                    self.add(table, rows[code], f"{item.name}: {code}",
                             listed=self.matcher.row_of(item) is not None)
                elif row.lumg_id == lumg_id:
                    continue
                elif row.lumg_id in self.local.rows["lumg"]:
                    self.apply(table, row, {"lumg_id": lumg_id}, code)
                else:
                    self.report.warnings.append(
                        f"ЄІС-код {code} вже закріплений за іншим ЛУМГ — пропущено.")
        extra = [r for r in rows.values()
                 if r.lumg_id in self.local.rows["lumg"] and r.eis_code not in wanted]
        made = [r for r in extra if self._was_made(table, r)]
        await self._remove(table, LumgEisCode, made, lambda r: r.eis_code)
        for row in extra:
            if not self._was_made(table, row):
                self.report.leftover(table, row.eis_code)

    # ── Історія коректорів ────────────────────────────────────────────────────

    async def _dpd_history(self) -> None:
        """The archive hangs on the line, so an entry can go without it."""
        table, extras = "dpd_line_device", []
        for item in self.bundle.items["dpd_line"]:
            line = self.row[item]
            here = {s.row.installed_from: s
                    for s in self.local.history.get(("dpd_line", line.id), [])}
            for dev in item.devices:
                values = {"ser_num": dev.ser_num, "ch_num": dev.ch_num,
                          "corector_type_id": dev.corector_type_id}
                stay = here.pop(dev.installed_from, None)
                label = f"{item.name}: {dev.label}"
                if stay is None:
                    self.add(table, DpdLineDevice(
                        dpd_line_id=line.id, installed_from=dev.installed_from, **values),
                        label, listed=self.matcher.row_of(item) is not None)
                else:
                    self.apply(table, stay.row, values, label)
            extras += [(stay.row, f"{item.name}: {stay.label} з {at:%d.%m.%Y %H:%M}")
                       for at, stay in here.items()]
        await self._extras(table, DpdLineDevice, extras,
                           "Архів цих ліній ДПД залишено: дані, прочитані зі знятих з "
                           "історії коректорів, замінить лише повне перезавантаження лінії.")

    def _leaves(self, table: str, row) -> bool:
        """Whether a history entry or a member the file does not have goes.
        Undo takes back what the import did: an entry made by hand since then
        is not its business."""
        return self._was_made(table, row) if self.undo else self.exact

    async def _extras(self, table: str, model, extras: list[tuple[Any, str]],
                      note: str = "", keep: Iterable[int] = ()) -> None:
        """History entries and members that the file does not have."""
        labels = {row.id: label for row, label in extras}
        gone = [r for r, _ in extras if r.id not in keep and self._leaves(table, r)]
        await self._remove(table, model, gone, lambda r: labels[r.id])
        if gone and note:
            self.report.warnings.append(note)
        gone = {r.id for r in gone}
        for row, label in extras:
            if row.id not in gone:
                self.report.leftover(table, label)

    async def _devices(self) -> None:
        """`dpd_device` is a pool shared by every branch: the same instrument
        moved between branches must keep one row and one archive."""
        # With the rows that are preferred for each, best first. A DPD line
        # keeps its correctors inline and needs no device.
        wanted: list[tuple[Corrector, list[set[int]]]] = []
        for item in self.bundle.items["enterprise"]:
            stays = self.local.history.get(("enterprise", self.row[item].id), [])
            for dev in item.devices:
                wanted.append((dev, [
                    {s.row.device_id for s in stays
                     if s.row.installed_from == dev.installed_from},
                    {s.row.device_id for s in stays}]))
        in_history: set[int] = set()
        wanted += [(t, [in_history]) for _, t in self.bundle.cards if isinstance(t, Corrector)]

        # One identity everywhere: the point was matched by `ident`, so its
        # device is looked for by `ident`. By the catalogue entry alone, a
        # device registered by its codes, or under a model sharing them, would
        # get a double, and the archive would stay with the first.
        known: dict[tuple, list[DpdDevice]] = defaultdict(list)
        by_id: dict[int, DpdDevice] = {}
        for row, model, maker in await self.session.execute(
            select(DpdDevice, CorectorType, Manufacturer)
            .outerjoin(CorectorType, CorectorType.id == DpdDevice.corector_type_id)
            .outerjoin(Manufacturer, Manufacturer.id == CorectorType.manufacturer_id)
            .where(DpdDevice.ser_num.in_({d.ser_num for d, _ in wanted}))
            .order_by(DpdDevice.id)
        ):
            mf, code = ((maker.mf_dev, model.type_dev) if model is not None
                        else (row.mf_dev, row.type_dev))
            known[ident(row.ser_num, row.ch_num, row.corector_type_id, mf, code)].append(row)
            by_id[row.id] = row
        ours = {s.row.device_id for (kind, _), stays in self.local.history.items()
                if kind == "enterprise" for s in stays}

        # The screen tells correctors by their model, so the file can have one
        # under two models sharing the codes: two rows there, each with its
        # history, archive and card, and they stay two.
        models_of: dict[tuple, dict[Optional[int], str]] = defaultdict(dict)
        for dev, _ in wanted:
            models_of[dev.ident].setdefault(dev.corector_type_id, dev.label)

        chosen: dict[Corrector, DpdDevice] = {}
        fresh: dict[tuple, DpdDevice] = {}
        taken: dict[int, tuple] = {}
        other_model: dict[int, str] = {}
        for dev, near in wanted:
            who = (dev.ident, dev.corector_type_id)
            rows = [r for r in known.get(dev.ident, [])
                    if r.corector_type_id == dev.corector_type_id or (
                        r.corector_type_id not in models_of[dev.ident]
                        and taken.get(r.id, who) == who)]
            for group in (*near, ours):
                rows = [r for r in rows if r.id in group] or rows
            rows = [r for r in rows if r.corector_type_id == dev.corector_type_id] or rows
            row = by_id.get(dev.device_id) if self.undo else None
            row = row or (rows[0] if rows else fresh.get(who))
            if row is None:
                coded = dev.corector_type_id is None
                row = fresh[who] = DpdDevice(
                    ser_num=dev.ser_num, ch_num=dev.ch_num,
                    corector_type_id=dev.corector_type_id,
                    mf_dev=dev.mf_dev if coded else None,
                    type_dev=dev.type_dev if coded else None)
                self.add("dpd_device", row, dev.label, listed=False)
            elif row.id is not None:
                taken[row.id] = who
                if row.corector_type_id != dev.corector_type_id:
                    other_model[row.id] = dev.label
            chosen[dev] = row
            in_history.add(row.id)
        await self.session.flush()
        self._device_of = {dev: row.id for dev, row in chosen.items()}
        for dev, row in chosen.items():
            self._names["device_id"].setdefault(row.id, dev.label)
        doubles = [" і ".join(sorted(labels.values()))
                   for labels in models_of.values() if len(labels) > 1]
        if doubles and not self.undo:
            self.report.warnings.append(
                "У файлі той самий для ДПД прилад записано під різними моделями з однаковими "
                f"кодами: {_few(doubles)}. Перенесено як є: окремими записами, кожен зі "
                "своєю історією та GSM-карткою.")
        if other_model and not self.undo:
            self.report.warnings.append(
                "Ці коректори тут записано під іншою моделлю з тими самими кодами (або лише "
                "за кодами) — прилад і його архів залишено, модель не змінено: "
                + _few(other_model.values()) + ".")
        for (kind, _), stays in self.local.history.items():
            for stay in stays:
                if kind == "enterprise":
                    self._names["device_id"].setdefault(stay.row.device_id, stay.label)

    async def _enterprise_history(self) -> None:
        """The archive hangs on the corrector and is shown through the window,
        so an entry goes only if nothing it showed disappears from view."""
        table, extras, spans = "enterprise_device", [], []
        self._clashes_before = await self._clashes()
        for item in self.bundle.items["enterprise"]:
            point = self.row[item]
            stays = self.local.history.get(("enterprise", point.id), [])
            before = removal.spans_of(s.row for s in stays)
            here = {s.row.installed_from: s for s in stays}
            touched = False
            for dev in item.devices:
                values = {"device_id": self._device_of[dev], "removed_at": dev.removed_at}
                stay = here.pop(dev.installed_from, None)
                label = f"{item.name}: {dev.label}"
                if stay is None:
                    touched = True
                    self.add(table, EnterpriseDevice(
                        enterprise_id=point.id, installed_from=dev.installed_from, **values),
                        label, listed=self.matcher.row_of(item) is not None)
                else:
                    touched |= self.apply(table, stay.row, values, label)
            extras += [(stay.row, f"{item.name}: {stay.label} з {at:%d.%m.%Y %H:%M}")
                       for at, stay in here.items()]
            if touched or here:
                spans += before
        await self.session.flush()

        leaving = {row.id for row, _ in extras if self._leaves(table, row)}
        gone = await removal.hidden(self.session, spans, leaving)
        # Restore keeps such an entry by itself. One that an undone import
        # added is asked about below, with everything else that would go out
        # of sight.
        kept = {s.link_id for s in gone if s.link_id in leaving and not self.undo}
        await self._extras(table, EnterpriseDevice, extras, keep=kept)
        if kept:
            self.report.warnings.append(
                f"Записів історії підприємств, яких немає у файлі: {len(kept)} залишено — "
                "без них архів їхніх коректорів ніде не показувався б.")
        points = {self.row[i].id: i for i in self.bundle.items["enterprise"]}
        others: dict[int, set[str]] = defaultdict(set)
        for span in gone:
            if span.link_id not in kept:
                others[span.enterprise_id].add(str(self._shown("device_id", span.device_id)))
        for point_id, names in others.items():
            key = f"archive_hidden:{point_id}"
            agreed = bool((self.decisions.get(key) or {}).get("confirm"))
            self.report.conflict(
                key, "enterprise", points[point_id].label, "archive_hidden",
                f"Підприємство «{points[point_id].label}»: після цієї зміни історії частина "
                f"архіву коректорів {_few(names)} не показуватиметься в жодній точці. Сам "
                "архів збережеться.", [], blocking=not agreed, can_create=False,
                can_confirm=True)

    async def _clashes(self) -> dict[tuple, tuple[str, str]]:
        """What the screen would refuse a history for, as the database stands:
        by what it is about, so that before and after can be compared. With
        what to do about it."""
        devices = set(self._device_of.values()) | {
            s.row.device_id for (kind, _), stays in self.local.history.items()
            if kind == "enterprise" for s in stays}
        points = select(EnterpriseDevice.enterprise_id).where(
            EnterpriseDevice.device_id.in_(devices))
        histories: dict[int, list] = defaultdict(list)
        points_named: dict[int, str] = {}
        names: dict[int, str] = {}              # with the branch, unless it is this one
        foreign: dict[int, str] = {}
        for link, name, branch_id, branch in await self.session.execute(
            select(EnterpriseDevice, Enterprise.enterprise_name, Enterprise.branch_id,
                   GrmuBranch.name)
            .join(Enterprise, Enterprise.id == EnterpriseDevice.enterprise_id)
            .outerjoin(GrmuBranch, GrmuBranch.id == Enterprise.branch_id)
            .where(EnterpriseDevice.enterprise_id.in_(points))
            .order_by(EnterpriseDevice.enterprise_id, EnterpriseDevice.installed_from)
        ):
            histories[link.enterprise_id].append(link)
            points_named[link.enterprise_id] = names[link.enterprise_id] = f"«{name}»"
            if branch_id != self.branch_id:
                foreign[link.enterprise_id] = branch or "без філії"
                names[link.enterprise_id] += f" (філія «{foreign[link.enterprise_id]}»)"
        in_file = {self.row[i].id for i in self.bundle.items["enterprise"]}

        def advice(device: int, a: int, b: int) -> str:
            """The one who took it later is right; the other has no removal."""
            starts = min(
                ((since_a, since_b)
                 for x, since_a, until_a in windows[a] if x.device_id == device
                 for y, since_b, until_b in windows[b] if y.device_id == device
                 if (until_b is None or since_a < until_b)
                 and (until_a is None or since_b < until_a)))
            old, at = (a, starts[1]) if starts[0] < starts[1] else (b, starts[0])
            if starts[0] == starts[1] and b in in_file:
                old = a                         # what is here can be put right here
            if old in foreign:
                where = f"у філії «{foreign[old]}» відкрийте точку {points_named[old]} і"
            elif old in in_file and not self.undo:
                where = f"на сервері, звідки взято файл, у точці {names[old]}"
            else:
                where = f"на цьому сервері у точці {names[old]}"
            if starts[0] == starts[1]:
                new = b if old == a else a
                there, again = "", ""
                if new in in_file and not self.undo:
                    there, again = "на сервері, звідки взято файл, ", ", і вивантажте файл знову"
                return (f"Дати встановлення однакові. Якщо коректор переставили до точки "
                        f"{names[new]}: {where} вкажіть дату його зняття, а {there}у точці "
                        f"{names[new]} — справжню дату встановлення, не раніше дати зняття"
                        f"{again}")
            return (f"Щоб продовжити, {where} вкажіть дату зняття цього коректора — не "
                    f"пізніше {at:%d.%m.%Y %H:%M}")

        out: dict[tuple, tuple[str, str]] = {}
        windows = {}
        for point_id, links in histories.items():
            try:
                device_history.validate_point(links)
            except device_history.HistoryError as exc:
                out[("point", point_id)] = (
                    f"Підприємство {names[point_id]}: {exc}", "Виправте його історію")
            windows[point_id] = device_history.resolve_windows(links)
        for device, a, b in device_history.find_device_clashes(
            windows, lambda link: link.device_id
        ):
            out[("device", device, *sorted((a, b)))] = (
                f"Коректор {self._shown('device_id', device)} у цей самий час рахується за "
                f"двома точками обліку: {names[a]} і {names[b]}", advice(device, a, b))
        return out

    def _clashes_in_file(self) -> set[tuple]:
        """The same, inside the file alone."""
        out: set[tuple] = set()
        windows = {}
        for item in self.bundle.items["enterprise"]:
            entries = [{"installed_from": d.installed_from, "removed_at": d.removed_at,
                        "device": self._device_of[d]} for d in item.devices]
            point = self.row[item].id
            try:
                device_history.validate_point(entries)
            except device_history.HistoryError:
                out.add(("point", point))
            windows[point] = device_history.resolve_windows(entries)
        out.update(("device", device, *sorted((a, b)))
                   for device, a, b in device_history.find_device_clashes(
                       windows, lambda entry: entry["device"]))
        return out

    async def _check_history(self) -> None:
        """A clash the file or this server already had is a fact to carry over
        and to tell about; one that the two make together is refused."""
        await self.session.flush()
        in_file = self._clashes_in_file()
        old, told = [], []
        for key, (message, advice) in (await self._clashes()).items():
            if key in self._clashes_before or key in self.known_clashes:
                old.append(message + " (було й до цієї зміни).")
            elif key in in_file:
                told.append(message + (
                    " (так було і в тому стані)." if self.undo else
                    " (так записано у файлі, перенесено без змін)."))
            else:
                self.report.errors.append(f"{message}. {advice}.")
        for messages in (old, told):
            self.report.warnings += messages[:MANY]
            if len(messages) > MANY:
                self.report.warnings.append(
                    f"Таких накладень ще {len(messages) - MANY}: історії коректорів варто "
                    "перевірити.")

    async def _announce_requests(self) -> None:
        """An import asks ДПД for nothing, but what it leaves behind makes the
        scheduler ask."""
        if (await self.session.execute(select(GrmuBranchDpdCredential.id).where(
                GrmuBranchDpdCredential.branch_id == self.branch_id))).first() is None:
            return
        here = select(EnterpriseDevice.device_id).join(
            Enterprise, Enterprise.id == EnterpriseDevice.enterprise_id
        ).where(Enterprise.branch_id == self.branch_id, Enterprise.active.is_(True))
        no_archive = (
            ~exists().where(DpdDailyArchive.device_id == DpdDevice.id)
            | ~exists().where(DpdHourlyArchive.device_id == DpdDevice.id))
        total, empty = (await self.session.execute(
            select(func.count(), func.count().filter(no_archive))
            .select_from(DpdDevice).where(DpdDevice.id.in_(here)))).one()
        lines_empty, asked = 0, None
        if total:
            asked = FIRST_EVER.isoformat()[:10] if empty else None
            self.report.warnings.append(
                "Після імпорту планувальник за своїм розкладом запитуватиме в ДПД добові й "
                f"годинні архіви коректорів активних точок: {total}. З них без збереженого "
                f"архіву: {empty} — їх буде запитано з {FIRST_EVER:%d.%m.%Y}, решту — від "
                "останньої збереженої доби.")
        # Of a line only the corrector standing there now is asked, and from
        # its installation when the line has no archive yet.
        current = select(
            DpdLineDevice.dpd_line_id, func.max(DpdLineDevice.installed_from).label("since")
        ).join(DpdLine, DpdLine.id == DpdLineDevice.dpd_line_id).where(
            DpdLine.branch_id == self.branch_id, DpdLine.active.is_(True),
            DpdLineDevice.installed_from <= datetime.now(),
        ).group_by(DpdLineDevice.dpd_line_id).subquery()
        no_archive = (
            ~exists().where(DpdLineDailyArchive.dpd_line_id == current.c.dpd_line_id)
            | ~exists().where(DpdLineHourlyArchive.dpd_line_id == current.c.dpd_line_id))
        lines, lines_empty, since = (await self.session.execute(select(
            func.count(), func.count().filter(no_archive),
            func.min(current.c.since).filter(no_archive)).select_from(current))).one()
        if total or lines:
            self.report.dpd_requests = {
                "correctors": total, "without_archive": empty, "since": asked,
                "lines": lines, "lines_without_archive": lines_empty,
                "lines_since": since.isoformat()[:10] if since else None}
        if lines:
            self.report.warnings.append(
                "Так само він запитуватиме в ДПД архіви коректорів, що стоять зараз на "
                f"активних лініях ДПД: {lines}. З них без збереженого архіву: {lines_empty}"
                + (f" — з дати встановлення, найраніша {since:%d.%m.%Y}" if since else "")
                + ", решту — від останнього збереженого запису.")

    # ── Кільця, маршрути ──────────────────────────────────────────────────────

    async def _ring_members(self) -> None:
        table, extras = "virtual_line_member", []
        for item in self.bundle.items["virtual_line"]:
            ring = self.row[item]
            here = dict(self.local.members.get(("virtual_line", ring.id), {}))
            for line, values in item.members:
                target = self.row[line].id
                row = here.pop((line.kind, target), None)
                label = f"{item.name}: {line.label}"
                if row is None:
                    is_dpd = line.kind == "dpd_line"
                    self.add(table, VirtualLineMember(
                        virtual_line_id=ring.id, line_id=None if is_dpd else target,
                        dpd_line_id=target if is_dpd else None, **values),
                        label, listed=self.matcher.row_of(item) is not None)
                else:
                    self.apply(table, row, values, label)
            extras += [(row, f"{item.name}: {self._member(key)}") for key, row in here.items()]
        await self._extras(table, VirtualLineMember, extras)
        self._not_exact(extras, "У кільці на цьому сервері є лінія, якої немає у файлі — її "
                        "залишено, склад кільця відрізняється від філії.")

    async def _route_members(self) -> None:
        table, extras = "gas_route_member", []
        # A line belongs to at most one route, so it is looked up by the line.
        by_line = {line: row for (kind, _), members in self.local.members.items()
                   if kind == "gas_route" for (_, line), row in members.items()}
        ours = {self.row[i].id: i for i in self.bundle.items["gas_route"]}
        wanted: set[int] = set()
        for item in self.bundle.items["gas_route"]:
            route = self.row[item]
            for line, values in item.members:
                target = self.row[line].id
                wanted.add(target)
                row = by_line.get(target)
                label = f"{item.name}: {line.label}"
                if row is None:
                    self.add(table, GasRouteMember(route_id=route.id, line_id=target, **values),
                             label, listed=self.matcher.row_of(item) is not None)
                    continue
                if row.route_id != route.id:
                    self.report.warnings.append(
                        f"Лінія {line.label} переведена до маршруту {item.name} — лінія "
                        "може належати лише одному маршруту.")
                self.apply(table, row, {"route_id": route.id, **values}, label)
        for line_id, row in by_line.items():
            if line_id not in wanted and row.route_id in ours:
                extras.append((row, f"{ours[row.route_id].name}: "
                                    f"{self._member(('gas_volume_line', line_id))}"))
        await self._extras(table, GasRouteMember, extras)
        self._not_exact(extras, "У маршруті на цьому сервері є лінія, якої немає у файлі — "
                        "її залишено.")

    def _member(self, key: tuple) -> str:
        kind, row_id = key
        column = "dpd_line_id" if kind == "dpd_line" else "line_id"
        return str(self._names[column].get(row_id, row_id))

    def _not_exact(self, extras: list, text: str) -> None:
        if extras and not self.exact:
            self.report.warnings.append(text)

    # ── GSM ───────────────────────────────────────────────────────────────────

    async def _cards(self) -> None:
        table = "poll_device"
        if "poll_devices" not in self.bundle.raw:
            return                              # a version 1 file says nothing of them
        points = [self.row[i].id for i in self.bundle.items["enterprise"]]
        points += [r.id for r in self.matcher.unclaimed("enterprise")]
        lines = [self.row[i].id for i in self.bundle.items["dpd_line"]]
        lines += [r.id for r in self.matcher.unclaimed("dpd_line")]
        wanted = [self._device_of[t] for _, t in self.bundle.cards if isinstance(t, Corrector)]
        here = {r.id: r for r in await scalars(self.session, select(PollDevice).where(
            PollDevice.enterprise_id.in_(points) | PollDevice.dpd_line_id.in_(lines)
            | PollDevice.dpd_device_id.in_(wanted)))}
        here.update({card.id: card for card, _ in await corrector_cards(self.session, points)})
        away = await self._elsewhere(
            {*wanted, *(r.dpd_device_id for r in here.values() if r.dpd_device_id)})
        here = {i: r for i, r in here.items() if r.dpd_device_id not in away}
        skipped = []
        by_target = {(r.enterprise_id, r.dpd_line_id, r.dpd_device_id): r
                     for r in here.values()}
        created, no_password = 0, 0
        done: dict[tuple, str] = {}
        merged = []
        for data, target in self.bundle.cards:
            if isinstance(target, Corrector):
                owner = {"dpd_device_id": self._device_of[target]}
                if self._device_of[target] in away:
                    skipped.append(target.label)
                    continue
            elif target.kind == "enterprise":
                owner = {"enterprise_id": self.row[target].id}
            else:
                owner = {"dpd_line_id": self.row[target].id}
            key = tuple(owner.get(c) for c in ("enterprise_id", "dpd_line_id", "dpd_device_id"))
            if key in done:
                # Two models of the file were declared one model of this server.
                merged.append(f"{target.label}, телефон {data.get('phone') or '—'} (лишилась "
                              f"картка {done[key]})")
                continue
            done[key] = target.label
            values = {c: data[c] for c in CARD_SETTINGS if c in data}
            secrets = {c: data[c] for c in CARD_SECRETS if data.get(c) is not None}
            row = by_target.get(key)
            if row is not None:
                # Whether this server polls the site is its own decision.
                if self.undo:
                    values.update({c: data[c] for c in CARD_SWITCHES})
                self.apply(table, row, {**values, **secrets}, target.label)
                here.pop(row.id)
                continue
            # A second server must not start calling meters on its own.
            auto = bool(data.get("auto_poll")) if self.undo else False
            self.add(table, PollDevice(
                **owner, **values, **secrets, enabled=bool(data.get("enabled", True)),
                auto_poll=auto), target.label)
            created += 1
            no_password += len(secrets) < len(CARD_SECRETS)
        if skipped:
            self.report.conflict(
                "card_elsewhere", "poll_device", _few(skipped), "card_elsewhere",
                "GSM-картки коректорів, які зараз не стоять у цій філії, не створено й не "
                f"змінено: {_few(skipped)}.", [], blocking=False, can_create=False)
        if merged:
            self.report.warnings.append(
                "Дві GSM-картки файлу припадають тут на один коректор, а картка в нього може "
                f"бути лише одна. Не перенесено: {_few(merged)}.")
        self._other_cards = list(here.values())
        for row in self._other_cards:
            if not self._was_made(table, row):
                self.report.leftover(table, self._card_label(row))
        if created and not self.undo:
            self.report.warnings.append(
                f"Нових GSM-карток: {created}. Автоматичне опитування в них вимкнено, щоб "
                "цей сервер не почав дзвонити на прилади; призначте агентів і ввімкніть "
                "його, коли буде потрібно.")
        if no_password:
            self.report.warnings.append(
                f"GSM-карток без паролів у файлі: {no_password} — їм залишено типовий пароль "
                "приладу, перевірте їх.")

    async def _elsewhere(self, devices: set[int]) -> set[int]:
        """Those that do not stand in this branch now. The pool of correctors
        is common to all branches, and a card goes with its corrector."""
        now, last = datetime.now(), {}
        for link, branch_id in await self.session.execute(
            select(EnterpriseDevice, Enterprise.branch_id)
            .join(Enterprise, Enterprise.id == EnterpriseDevice.enterprise_id)
            .where(EnterpriseDevice.device_id.in_(devices))
        ):
            at = (link.removed_at is None or link.removed_at > now, link.installed_from)
            best, branches = last.get(link.device_id, (at, set()))
            if at > best:
                best, branches = at, set()
            if at == best:
                branches.add(branch_id)
            last[link.device_id] = (best, branches)
        return {d for d in devices if d not in last or last[d][1] != {self.branch_id}}

    def _card_label(self, row: PollDevice) -> str:
        if row.enterprise_id is not None:
            point = self.local.rows["enterprise"].get(row.enterprise_id)
            return self.local.label("enterprise", point) if point else f"№{row.id}"
        if row.dpd_line_id is not None:
            return str(self._names["dpd_line_id"].get(row.dpd_line_id, f"№{row.id}"))
        return str(self._names["device_id"].get(row.dpd_device_id, f"№{row.id}"))

    # ── Назви з CFG, старий маппінг ───────────────────────────────────────────

    async def _config_mappings(self) -> None:
        table, model = "branch_config_mapping", BranchConfigMapping
        here = {r.gis_name: r for r in await scalars(
            self.session, select(model).where(model.branch_id == self.branch_id))}
        for name, lumg in self.bundle.config_mappings:
            values = {"lumg_id": self.row[lumg].id if lumg else None}
            row = here.pop(name, None)
            if row is None:
                self.add(table, model(branch_id=self.branch_id, gis_name=name, **values), name)
            else:
                self.apply(table, row, values, name)
        if "config_mappings" in self.bundle.raw:
            await self._leftovers(table, model, here.values(), lambda r: r.gis_name)

    async def _leftovers(self, table, model, rows, label) -> None:
        rows = list(rows)
        made = [r for r in rows if self._was_made(table, r)]
        await self._remove(table, model, made, label)
        for row in rows:
            if not self._was_made(table, row):
                self.report.leftover(table, label(row))

    async def _device_mappings(self) -> None:
        table, model = "grmu_branch_device_mapping", GrmuBranchDeviceMapping
        here = {(r.ser_num, r.mf_dev, r.type_dev, r.ch_num): r for r in await scalars(
            self.session, select(model).where(model.branch_id == self.branch_id))}
        for data, line in self.bundle.device_mappings:
            key = (int(data["ser_num"]), as_int(data.get("mf_dev")),
                   as_int(data.get("type_dev")), int(data.get("ch_num") or 0))
            values = {c: data.get(c) for c in (
                "grmu_branch_name", "counterpart", "sector", "status", "device_type",
                "manufacturer", "active")}
            values["line_id"] = self.row[line].id if line else None
            values["status_changed_at"] = mapping_date(data)
            row = here.pop(key, None)
            if row is None:
                self.add(table, model(
                    branch_id=self.branch_id, ser_num=key[0], mf_dev=key[1],
                    type_dev=key[2], ch_num=key[3], **values), f"№{key[0]}")
            else:
                self.apply(table, row, values, f"№{key[0]}")
        await self._leftovers(table, model, here.values(), lambda r: f"№{r.ser_num}")

    # ── Undo: what the import had created ─────────────────────────────────────

    async def _drop_made(self) -> None:
        """Remove the rows the undone imports created, as far as nothing but
        their own parts refers to them; the rest stay and are listed."""
        kept: dict[str, int] = {}

        cards = [r for r in getattr(self, "_other_cards", [])
                 if self._was_made("poll_device", r)]
        used = await removal.in_use(self.session, "poll_device", [r.id for r in cards])
        cards = await scalars(self.session, select(PollDevice).where(
            PollDevice.id.in_([r.id for r in cards])).order_by(PollDevice.id)
            .execution_options(populate_existing=True))
        idle = [r for r in cards if r.id not in used and not (
            r.last_attempt_at or r.polling_agent_id or r.manual_requested_at)]
        await self._drop("poll_device", PollDevice, cards, idle, self._card_label, kept)

        points = [r for r in self.matcher.unclaimed("enterprise")
                  if self._was_made("enterprise", r)]
        links = [s.row for r in points for s in self.local.history.get(("enterprise", r.id), [])]
        shown = {s.enterprise_id for s in await removal.hidden(
            self.session, removal.spans_of(links), {link.id for link in links})}
        for kind in ("enterprise", "virtual_line", "gas_route", "gas_volume_line",
                     "gas_volume_calc", "lumg", "dpd_line"):
            rows = [r for r in self.matcher.unclaimed(kind) if self._was_made(kind, r)]
            used = await removal.in_use(self.session, kind, [r.id for r in rows])
            if kind == "enterprise":
                used |= shown
            await self._drop(kind, MODELS[kind], rows, [r for r in rows if r.id not in used],
                             lambda r, k=kind: self._made_label(k, r), kept)

        made = list(self.made.get("dpd_device", ()))
        used = await removal.in_use(self.session, "dpd_device", made)
        rows = await scalars(self.session, select(DpdDevice).where(
            DpdDevice.id.in_([i for i in made if i not in used])))
        await self._remove("dpd_device", DpdDevice, rows, lambda r: f"№{r.ser_num}",
                           listed=False)

        if kept:
            self.report.warnings.append(
                "Частину створеного імпортом залишено: на ці рядки вже посилаються архіви "
                "або інші дані. Їх перелічено серед наявних лише тут.")
        if self.made.get("manufacturer") or self.made.get("corector_type"):
            self.report.warnings.append(
                "Записи довідника коректорів, створені імпортом, залишено: довідник спільний "
                "для всіх філій.")

    def _made_label(self, kind: str, row) -> str:
        column = UNIQUE[kind][-1][-1] if UNIQUE[kind] else None
        old = self._before.get((id(row), column))
        return str(old) if old is not None else self._local_label(kind, row)

    async def _drop(self, table, model, rows, free, label, kept) -> None:
        await self._remove(table, model, free, label)
        gone = {r.id for r in free}
        for row in rows:
            if row.id in gone:
                continue
            kept[table] = kept.get(table, 0) + 1
            for columns in UNIQUE.get(table, ()):
                old = self._before.get((id(row), columns[-1]))
                if old is None:
                    continue
                if columns[-1] in NUMBERS:
                    raise BundleError(
                        f"Не можна повернути попередній стан: номер {old} зайнятий рядком, "
                        "створеним імпортом, який уже має архів.")
                # Its name goes back to the row it had belonged to.
                size = 16 if columns[-1] == "number" else 255
                tail = f" #{row.id}"
                setattr(row, columns[-1], f"{old}"[:size - len(tail)] + tail)
            self.report.leftover(table, label(row))
        await self.session.flush()

    # ── What undo will need ───────────────────────────────────────────────────

    def revert_aliases(self, effects: list[dict]) -> None:
        """`effects` newest first. One changed since by another import stays."""
        for effect in effects:
            for kind, uid, old, new in effect.get("aliases") or []:
                key = (kind, uuid.UUID(uid))
                if self.aliases.get(key) == (uuid.UUID(new) if new else None):
                    self.alias(*key, uuid.UUID(old) if old else None)

    async def finish(self) -> dict:
        """Store the aliases; returns what this import created and remembered."""
        await self.session.flush()
        changed = {key: self.aliases.get(key) for key, old in self._alias_before.items()
                   if self.aliases.get(key) != old}
        await ConfigTransferDao(self.session).upsert_aliases(
            {key: value for key, value in changed.items() if value is not None})
        for (kind, uid), value in changed.items():
            if value is None:
                await self.session.execute(delete(ConfigUidAlias).where(
                    ConfigUidAlias.entity_type == kind, ConfigUidAlias.uid == uid))
        created: dict[str, list[int]] = defaultdict(list)
        for table, row in self._added:
            created[table].append(row.id)
        parts = {table: [PART_KEYS[table](row) for name, row in self._added if name == table]
                 for table in PART_KEYS}
        return {
            "created": dict(created),
            "parts": {table: keys for table, keys in parts.items() if keys},
            "aliases": [
                [kind, str(uid), _text(self._alias_before[(kind, uid)]), _text(value)]
                for (kind, uid), value in changed.items()],
            "clashes": [list(key) for key in self._clashes_before],
        }


def _few(names: Iterable[str], limit: int = 10) -> str:
    names = sorted(set(names))
    return ", ".join(names[:limit]) + (f" … (усього {len(names)})" if len(names) > limit else "")


def _text(uid: Optional[uuid.UUID]) -> Optional[str]:
    return str(uid) if uid is not None else None
