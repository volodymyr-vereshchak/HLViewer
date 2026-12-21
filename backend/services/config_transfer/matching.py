"""Which local row each item of the file IS.

Everything happens inside the target branch. Certain knowledge goes first: the
id (a snapshot only), the administrator's decision, the uid, the alias. What is
left is recognised by the keys of its kind, and only then does anything count
as new. Two candidates, or keys that point at different rows, are a conflict
for the administrator: a guess would either duplicate a row or hang another
one's archive on it.

Reads only.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.db.models.dpd_line_model import DpdLine, DpdLineDevice
from backend.db.models.enterprise_model import DpdDevice, Enterprise, EnterpriseDevice
from backend.db.models.gas_route_model import GasRoute, GasRouteMember
from backend.db.models.gas_volume_calc_model import GasVolumeCalc
from backend.db.models.grmu_branch_model import VirtualLine, VirtualLineMember
from backend.db.models.line_model import Line
from backend.db.models.lumg_model import Lumg, LumgEisCode
from backend.services.config_transfer.bundle import (
    KINDS, NAME_FIELD, Bundle, Item, ident, scalars,
)
from backend.services.config_transfer.catalog import plain
from backend.services.config_transfer.report import BranchImportReport

#: How much of the smaller ЛУМГ has to be found in the other one to call them
#: the same, and from how much on the likeness has to be asked about.
SAME_LUMG, SIMILAR_LUMG = 0.5, 0.25
#: A branch recognised by uid with less than this of its contents in common is
#: a database copied for another branch.
SAME_BRANCH, ENOUGH_ROWS = 0.1, 3
#: How many renames one warning lists.
MANY_NAMES = 50

WHAT = {
    "lumg": "ЛУМГ", "gas_volume_calc": "Обчислювач", "gas_volume_line": "Лінія",
    "dpd_line": "Лінія ДПД", "virtual_line": "Кільце", "gas_route": "Маршрут",
    "enterprise": "Підприємство",
}


@dataclass
class Stay:
    """One entry of a local corrector history."""

    row: object
    ident: tuple
    label: str
    current: bool


class Local:
    """The branch as it is in this database, before anything is written."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[int, object]] = {k: {} for k in KINDS}
        self.eis: dict[int, set[str]] = defaultdict(set)          # ЛУМГ id →
        self.history: dict[tuple, list[Stay]] = defaultdict(list)  # (kind, id) →
        self.members: dict[tuple, dict[tuple, object]] = defaultdict(dict)

    @classmethod
    async def load(cls, session: AsyncSession, branch_id: Optional[int]) -> "Local":
        self = cls()
        if branch_id is None:
            return self

        async def take(kind, stmt) -> list[int]:
            self.rows[kind] = {row.id: row for row in await scalars(session, stmt)}
            return list(self.rows[kind])

        lumgs = await take("lumg", select(Lumg).where(Lumg.branch_id == branch_id))
        calcs = await take("gas_volume_calc", select(GasVolumeCalc).where(
            GasVolumeCalc.lumg_id.in_(lumgs)))
        await take("gas_volume_line", select(Line).where(Line.gas_volume_calc_id.in_(calcs)))
        dpd = await take("dpd_line", select(DpdLine).where(DpdLine.branch_id == branch_id))
        rings = await take(
            "virtual_line", select(VirtualLine).where(VirtualLine.branch_id == branch_id))
        routes = await take(
            "gas_route", select(GasRoute).where(GasRoute.branch_id == branch_id))
        points = await take(
            "enterprise", select(Enterprise).where(Enterprise.branch_id == branch_id))

        for row in await scalars(
            session, select(LumgEisCode).where(LumgEisCode.lumg_id.in_(lumgs))
        ):
            self.eis[row.lumg_id].add(row.eis_code)

        for dev, model, maker in await session.execute(
            select(DpdLineDevice, CorectorType, Manufacturer)
            .join(CorectorType, CorectorType.id == DpdLineDevice.corector_type_id)
            .join(Manufacturer, Manufacturer.id == CorectorType.manufacturer_id)
            .where(DpdLineDevice.dpd_line_id.in_(dpd))
            .order_by(DpdLineDevice.installed_from)
        ):
            self.history[("dpd_line", dev.dpd_line_id)].append(Stay(
                dev, ident(dev.ser_num, dev.ch_num, model.id, maker.mf_dev, model.type_dev),
                f"№{dev.ser_num} {model.model_name} кан.{dev.ch_num}", True))
        for key, stays in self.history.items():
            for stay in stays[:-1]:           # a DPD line has one at a time
                stay.current = False

        for link, dev, model, maker in await session.execute(
            select(EnterpriseDevice, DpdDevice, CorectorType, Manufacturer)
            .join(DpdDevice, DpdDevice.id == EnterpriseDevice.device_id)
            .outerjoin(CorectorType, CorectorType.id == DpdDevice.corector_type_id)
            .outerjoin(Manufacturer, Manufacturer.id == CorectorType.manufacturer_id)
            .where(EnterpriseDevice.enterprise_id.in_(points))
            .order_by(EnterpriseDevice.installed_from)
        ):
            mf, code = ((maker.mf_dev, model.type_dev) if model is not None
                        else (dev.mf_dev, dev.type_dev))
            name = model.model_name if model is not None else f"mf_dev={mf} type_dev={code}"
            self.history[("enterprise", link.enterprise_id)].append(Stay(
                link, ident(dev.ser_num, dev.ch_num, dev.corector_type_id, mf, code),
                f"№{dev.ser_num} {name} кан.{dev.ch_num}", link.removed_at is None))

        for m in await scalars(session, select(VirtualLineMember).where(
            VirtualLineMember.virtual_line_id.in_(rings))
        ):
            line = (("dpd_line", m.dpd_line_id) if m.line_id is None
                    else ("gas_volume_line", m.line_id))
            self.members[("virtual_line", m.virtual_line_id)][line] = m
        for m in await scalars(
            session, select(GasRouteMember).where(GasRouteMember.route_id.in_(routes))
        ):
            self.members[("gas_route", m.route_id)][("gas_volume_line", m.line_id)] = m
        return self

    def label(self, kind: str, row) -> str:
        """Named the way the file's items are, so the two can be compared."""
        if kind == "gas_volume_calc":
            lumg = self.rows["lumg"].get(row.lumg_id)
            return f"{lumg.name if lumg else '—'} / {row.address}"
        if kind == "gas_volume_line":
            calc = self.rows["gas_volume_calc"].get(row.gas_volume_calc_id)
            where = self.label("gas_volume_calc", calc) if calc else "—"
            return f"{row.name or row.line} ({where} / {row.line})"
        if kind == "enterprise":
            stays = self.history.get((kind, row.id)) or []
            return f"{row.enterprise_name} ({stays[-1].label if stays else 'без коректорів'})"
        return getattr(row, NAME_FIELD.get(kind, "name"))


@dataclass
class Match:
    row: object
    how: str
    #: The evidence leaves no doubt, so a different name is simply a rename.
    strong: bool = True


class Matcher:
    def __init__(
        self, bundle: Bundle, local: Local, aliases: dict, report: BranchImportReport,
        *, decisions: Optional[dict] = None, lumg_map: Optional[dict] = None,
        undo: bool = False, made_by_import: Optional[dict[str, set[int]]] = None,
    ):
        self.bundle, self.local, self.aliases, self.report = bundle, local, aliases, report
        self.decisions, self.lumg_map = decisions or {}, lumg_map or {}
        self.undo = undo
        # Rows that the imports being undone created: not what a snapshot means
        # by any of its rows, unless an id or a uid says so.
        self.made = made_by_import or {}
        self.match: dict[Item, Match] = {}
        self.owner: dict[tuple, Item] = {}      # (kind, row id) → item
        self.new: set[Item] = set()             # decided: create
        self.open: set[Item] = set()            # in conflict, or under one that is

    def run(self) -> None:
        self._lumgs()
        self._calcs()
        self._lines()
        self._dpd_lines()
        self._groups("virtual_line")
        self._groups("gas_route")
        self._enterprises()

    # ── What the writer asks ──────────────────────────────────────────────────

    def row_of(self, item: Optional[Item]):
        found = self.match.get(item)
        return found.row if found else None

    def unclaimed(self, kind: str) -> list:
        return [r for i, r in self.local.rows[kind].items() if (kind, i) not in self.owner]

    def looks_like_another_branch(self, enough: int = ENOUGH_ROWS) -> bool:
        items = rows = same = 0
        for kind in ("lumg", "gas_volume_line", "dpd_line", "enterprise"):
            items += len(self.bundle.items[kind])
            rows += len(self.local.rows[kind])
            # One in conflict resembles something here, so it is not foreign.
            same += sum(i in self.match or i in self.open for i in self.bundle.items[kind])
        smaller = min(items, rows)
        return smaller >= enough and same < smaller * SAME_BRANCH

    # ── Shared steps ──────────────────────────────────────────────────────────

    def _claim(self, item: Item, row, how: str, strong: bool = True) -> None:
        self.match[item] = Match(row, how, strong)
        self.owner[(item.kind, row.id)] = item

    def _free(self, kind: str, rows: Optional[Iterable] = None) -> list:
        """Rows no item has taken, without those an undone import created."""
        made = self.made.get(kind, ())
        return [r for r in (self.local.rows[kind].values() if rows is None else rows)
                if (kind, r.id) not in self.owner and r.id not in made]

    def _todo(self, kind: str) -> list[Item]:
        return [i for i in self.bundle.items[kind]
                if i not in self.match and i not in self.new and i not in self.open]

    def _conflict(self, item: Item, reason: str, message: str,
                  rows: Iterable[tuple[object, str]], *, can_create: bool = True) -> None:
        if item in self.open:
            return
        self.open.add(item)
        kind = item.kind
        seen = {row.id: (row, how) for row, how in reversed(list(rows))}
        self.report.conflict(
            item.key, kind, item.label, reason, f"{WHAT[kind]} «{item.label}»: {message}",
            [{"id": row.id, "label": self.local.label(kind, row), "matched_by": how,
              "details": self._details(kind, row)}
             for row, how in reversed(list(seen.values()))],
            can_create=can_create)

    def _details(self, kind: str, row) -> str:
        if kind in ("dpd_line", "enterprise"):
            return ", ".join(s.label for s in self.local.history.get((kind, row.id), []))
        if kind == "lumg":
            calcs = [c.address for c in self.local.rows["gas_volume_calc"].values()
                     if c.lumg_id == row.id]
            return "адреси: " + (", ".join(map(str, sorted(calcs))) or "немає")
        return ""

    def _certain(self, kind: str) -> None:
        rows = self.local.rows[kind]
        items = [i for i in self.bundle.items[kind] if i not in self.open]
        by_uid = {r.export_uid: r for r in rows.values()}

        for item in items:
            choice = self.decisions.get(item.key) or {}
            wanted, how = choice.get("use"), "decision"
            if self.undo and wanted is None and item.local_id in rows:
                wanted, how = item.local_id, "id"
            if wanted is None and kind == "lumg" and item.name in self.lumg_map:
                wanted, how = int(self.lumg_map[item.name]), "map"
            if wanted is None:
                if choice.get("create"):
                    self.new.add(item)
                continue
            row = rows.get(wanted)
            if row is None:
                self.report.errors.append(
                    f"{WHAT[kind]}, обраний для «{item.name}», не належить цій філії.")
                self.open.add(item)
            elif (kind, row.id) in self.owner:
                self.report.errors.append(
                    f"{WHAT[kind]} «{self.local.label(kind, row)}» зіставлено одразу з "
                    f"«{self.owner[(kind, row.id)].label}» і «{item.label}».")
                self.open.add(item)
            else:
                self._claim(item, row, how)

        for how in ("uid", "alias"):
            for item in items:
                if item.uid is None or item in self.match or item in self.new \
                        or item in self.open:
                    continue
                uid = item.uid if how == "uid" else self.aliases.get((kind, item.uid))
                row = by_uid.get(uid)
                if row is None:
                    continue
                if (kind, row.id) in self.owner:
                    # Its own row was given to another item by a decision.
                    self._conflict(
                        item, "taken", "його рядок уже віддано іншому запису файлу — "
                        "вкажіть, який тут його.",
                        [(r, "name") for r in self._free(kind)
                         if self._name(kind, r) == item.name])
                else:
                    self._claim(item, row, how)

    @staticmethod
    def _name(kind: str, row) -> str:
        return getattr(row, NAME_FIELD.get(kind, "name"))

    def _held(self, kind: str, what: str, of_item: Callable, of_row: Callable) -> None:
        """A key the schema keeps unique, wanted by an item of the file while a
        row that is none of the file's holds it."""
        holders = {of_row(r): r for r in self._free(kind)}
        for item in self.bundle.items[kind]:
            if item in self.open:
                continue
            holder = holders.get(of_item(item))
            if holder is None:
                continue
            found = self.match.get(item)
            if item in self.new or (found and found.how in ("decision", "map")):
                self.report.errors.append(
                    f"{WHAT[kind]} «{item.label}»: {what} вже має інший рядок тут — "
                    f"«{self.local.label(kind, holder)}». Спершу перейменуйте його, або "
                    "оберіть саме його.")
                self.open.add(item)
                continue
            rows = [(found.row, found.how)] if found else []
            self._conflict(
                item, "contradiction", f"{what} вже має інший рядок тут. Який із них цей?",
                [*rows, (holder, "key")], can_create=False)

    # ── ЛУМГ ──────────────────────────────────────────────────────────────────

    def _lumgs(self) -> None:
        kind = "lumg"
        self._certain(kind)
        rows = self.local.rows[kind]
        calcs: dict[int, dict[str, int]] = defaultdict(dict)
        for calc in self.local.rows["gas_volume_calc"].values():
            calcs[calc.lumg_id][calc.address] = calc.name
        theirs: dict[Item, dict[int, str]] = defaultdict(dict)
        for calc in self.bundle.items["gas_volume_calc"]:
            theirs[calc.parent][calc.values["address"]] = calc.name

        def likeness(item: Item, row) -> float:
            """Shared ЄІС codes and calculators, against the smaller of the two.
            An address alone says little: every ЛУМГ has a calculator no. 1."""
            here, there = calcs[row.id], theirs[item]
            codes = self.local.eis.get(row.id, set())
            wanted = set(item.raw.get("eis_codes") or [])
            size = min(3 * len(codes) + 3 * len(here), 3 * len(wanted) + 3 * len(there))
            if not size:
                return 0.0
            shared = set(here) & set(there)
            return (3 * len(codes & wanted) + sum(
                3 if here[a] == there[a] else 1 for a in shared)) / size

        by_name = {r.name: r for r in self._free(kind)}
        for item in self._todo(kind):
            row = by_name.get(item.name)
            if row is None:
                continue
            alike = [r for r in self._free(kind)
                     if r is not row and likeness(item, r) >= SAME_LUMG]
            if alike and calcs[row.id] and likeness(item, row) < SIMILAR_LUMG:
                self._conflict(
                    item, "contradiction", "за назвою це один ЛУМГ, а за обчислювачами "
                    "та ЄІС-кодами — інший.",
                    [(row, "name"), *((r, "content") for r in alike)], can_create=False)
            else:
                self._claim(item, row, "name")

        scores = {(i, r.id): likeness(i, r) for i in self._todo(kind) for r in self._free(kind)}
        for item in self._todo(kind):
            mine = sorted(((s, rid) for (i, rid), s in scores.items()
                           if i is item and s >= SIMILAR_LUMG), reverse=True)
            if not mine:
                continue
            best, row_id = mine[0]
            rivals = [i for (i, rid), s in scores.items()
                      if rid == row_id and i is not item and s >= SIMILAR_LUMG]
            if best >= SAME_LUMG and len(mine) == 1 and not rivals:
                self._claim(item, rows[row_id], "content")
            else:
                self._conflict(
                    item, "ambiguous", "такої назви тут немає, але обчислювачі та "
                    "ЄІС-коди схожі. Це перейменований ЛУМГ?",
                    [(rows[rid], "content") for _, rid in mine])
        self._held(kind, "цю назву", lambda i: i.name, lambda r: r.name)

        self.report.new_lumgs = [i.name for i in self._todo(kind)] + [
            i.name for i in self.bundle.items[kind] if i in self.new]
        self.report.unmatched_lumgs = [
            {"id": r.id, "name": r.name} for r in self._free(kind)]
        if self.report.new_lumgs and self.report.unmatched_lumgs:
            self.report.warnings.append(
                "У файлі є ЛУМГ, яких тут немає: "
                + ", ".join(f"«{n}»" for n in self.report.new_lumgs)
                + ". Їх буде створено разом з усіма обчислювачами й лініями. Якщо це "
                "перейменування — зіставте їх із наявними ("
                + ", ".join(f"«{u['name']}»" for u in self.report.unmatched_lumgs)
                + "), інакше дерево подвоїться.")

    # ── Обчислювачі, лінії ────────────────────────────────────────────────────

    def _under_open(self, kind: str) -> None:
        """The rows under an undecided parent cannot be told yet."""
        self.open.update(i for i in self.bundle.items[kind] if i.parent in self.open)

    def _parent_id(self, item: Item):
        """The local parent; a parent to be created has no children here."""
        row = self.row_of(item.parent)
        return row.id if row is not None else item.parent

    def _calcs(self) -> None:
        kind = "gas_volume_calc"
        self._under_open(kind)
        self._certain(kind)
        by_address = {(r.lumg_id, r.address): r for r in self._free(kind)}
        for item in self._todo(kind):
            row = by_address.get((self._parent_id(item), item.values["address"]))
            if row is not None:
                self._claim(item, row, "key")
        # The address first: it decides which hostlib file the row is read from.
        self._held(kind, "цю адресу",
                   lambda i: (self._parent_id(i), i.values["address"]),
                   lambda r: (r.lumg_id, r.address))
        self._held(kind, "цю назву в тому самому ЛУМГ",
                   lambda i: (self._parent_id(i), i.name), lambda r: (r.lumg_id, r.name))

    def _lines(self) -> None:
        kind = "gas_volume_line"
        self._under_open(kind)
        self._certain(kind)
        by_number = {(r.gas_volume_calc_id, r.line): r for r in self._free(kind)}
        for item in self._todo(kind):
            row = by_number.get((self._parent_id(item), item.values["line"]))
            if row is not None:
                self._claim(item, row, "key")
                self._maybe_another_line(item, row)
        self._held(kind, "цей номер",
                   lambda i: (self._parent_id(i), i.values["line"]),
                   lambda r: (r.gas_volume_calc_id, r.line))
        # Not unique, but a new line beside an old one of the same name is more
        # likely a changed number than two lines.
        for item in self._todo(kind):
            same = [r for r in self._free(kind) if item.name and r.name == item.name
                    and r.gas_volume_calc_id == self._parent_id(item)]
            if same:
                self._conflict(
                    item, "ambiguous", "такого номера тут немає, але є лінія з цією самою "
                    "назвою. Це вона зі зміненим номером?", [(r, "name") for r in same])

    def _maybe_another_line(self, item: Item, row) -> None:
        """The number is what the hostlib file is read by, so it decides. But
        under another name and measured another way it may be another pipe."""
        units = [c for c in ("meter", "pressure_unit", "dp_unit")
                 if getattr(row, c) != item.values[c]]
        if units and plain(row.name) != plain(item.name):
            self.report.conflict(
                f"differs:{item.key}", item.kind, item.label, "line_differs",
                f"Лінію «{self.local.label(item.kind, row)}» зіставлено з «{item.label}» за "
                "номером, але відрізняються і назва, і спосіб обліку або одиниці. "
                "Перевірте, що це та сама лінія: її архів залишиться за нею.",
                [], blocking=False, can_create=False)

    # ── За історією коректорів: лінії ДПД, підприємства ───────────────────────

    def _by_correctors(self, kind: str) -> None:
        history = self.local.history

        def stage(of_item, of_row, how: str, strong: bool, final: bool) -> None:
            rows = self._free(kind)
            index: dict = defaultdict(list)
            for row in rows:
                for token in of_row(history.get((kind, row.id), [])):
                    index[token].append(row)
            found: dict[Item, list] = {}
            wanted: dict[int, list[Item]] = defaultdict(list)
            for item in self._todo(kind):
                near = {r.id: r for t in of_item(item) for r in index.get(t, ())}
                if len(near) > 1:
                    named = [r for r in near.values() if self._name(kind, r) == item.name]
                    near = {r.id: r for r in named} if len(named) == 1 else near
                if near:
                    found[item] = list(near.values())
                    for row_id in near:
                        wanted[row_id].append(item)
            for item, near in found.items():
                rivals = wanted[near[0].id]
                if len(near) == 1 and len(rivals) > 1:
                    named = [i for i in rivals if i.name == self._name(kind, near[0])]
                    if len(named) == 1:
                        if named[0] is item:
                            rivals = named
                        else:
                            continue        # the row is the other one's
                if len(near) == 1 and len(rivals) == 1:
                    self._claim(item, near[0], how, strong)
                elif final:
                    self._conflict(
                        item, "ambiguous", "за коректорами підходить кілька рядків, або "
                        "один рядок підходить кільком записам файлу.",
                        [(r, how) for r in near])

        stage(lambda i: [tuple(sorted(((d.ident, d.installed_from) for d in i.devices),
                                      key=repr))] if i.devices else [],
              lambda h: [tuple(sorted(((s.ident, s.row.installed_from) for s in h),
                                      key=repr))] if h else [],
              "history", True, False)
        stage(lambda i: self._current(i),
              lambda h: {s.ident for s in h if s.current}, "corrector", False, True)
        stage(lambda i: {d.ident for d in i.devices},
              lambda h: {s.ident for s in h}, "history", False, True)

    @staticmethod
    def _current(item: Item) -> set[tuple]:
        if item.kind == "dpd_line":
            last = sorted(item.devices, key=lambda d: d.installed_from)[-1:]
            return {d.ident for d in last}
        return {d.ident for d in item.devices if d.removed_at is None}

    def _doubts(self, kind: str) -> None:
        """A corrector may have moved to another point, or the point may have
        been renamed: when the names speak against the correctors, ask."""
        rows: dict[str, list] = defaultdict(list)
        for row in self.local.rows[kind].values():
            if row.id not in self.made.get(kind, ()):
                rows[self._name(kind, row)].append(row)
        items: dict[str, list[Item]] = defaultdict(list)
        for item in self.bundle.items[kind]:
            items[item.name].append(item)

        def settled(item: Optional[Item]) -> bool:
            return item is not None and item in self.match and self.match[item].strong

        # Files from there have been loaded here before, so the two sides call
        # the same rows by the same uids.
        acquainted = any(m.how in ("uid", "alias") for m in self.match.values())

        def moved(item: Item, found: Match) -> bool:
            """The corrector came here from the old point, whose archive must
            not change its owner, rather than stayed under a new name. A renamed
            point would have kept its uid; a corrector removed here that the
            file has as standing was removed on purpose; and none of the shared
            correctors was installed on the same date (nearly all have the
            default one)."""
            if acquainted and item.uid is not None:
                return True
            if kind == "enterprise":
                removed = {(s.ident, s.row.installed_from)
                           for s in self.local.history.get((kind, found.row.id), [])
                           if s.row.removed_at is not None}
                if any((d.ident, d.installed_from) in removed and d.removed_at is None
                       for d in item.devices):
                    return True
            here = {(s.ident, s.row.installed_from)
                    for s in self.local.history.get((kind, found.row.id), [])}
            return not found.strong and not any(
                (d.ident, d.installed_from) in here for d in item.devices)

        renamed = []
        for item in list(self.bundle.items[kind]):
            found = self.match.get(item)
            if self.undo or found is None or item in self.open \
                    or found.how not in ("corrector", "history") \
                    or self._name(kind, found.row) == item.name:
                continue
            other = [r for r in rows[item.name]
                     if (kind, r.id) not in self.owner
                     or not (found.strong or settled(self.owner[(kind, r.id)]))]
            claim = [] if found.strong else [
                i for i in items[self._name(kind, found.row)] if not settled(i)]
            if other or claim or moved(item, found):
                self._conflict(
                    item, "contradiction", "за коректорами це один рядок, а за назвою — "
                    "інший: або точку перейменовано, або коректор переставлено.",
                    [(found.row, found.how), *((r, "name") for r in other)])
            else:
                renamed.append(f"«{self._name(kind, found.row)}» → «{item.name}»")
            for rival in claim:
                if rival not in self.match:
                    self._conflict(
                        rival, "contradiction", "рядок із цією назвою за коректором "
                        f"підходить запису «{item.label}».", [(found.row, "name")])
        if renamed:
            again = "справжню дату встановлення коректора і вивантажте файл знову"
            if kind == "dpd_line":              # its history has no removal dates
                what, steps = "Лінії ДПД", (
                    f"1) на сервері, звідки взято файл, вкажіть у новій лінії {again}; "
                    "2) зробіть перегляд і оберіть «Створити новий»")
            else:
                what, steps = "Точки обліку", (
                    "1) вкажіть тут у старій точці дату зняття коректора; "
                    f"2) на сервері, звідки взято файл, вкажіть у новій точці {again}; "
                    "3) зробіть перегляд і оберіть «Створити новий»")
            self.report.warnings.append(
                f"{what}, знайдені тут лише за коректорами, отримають назву з файлу: "
                + ", ".join(renamed[:MANY_NAMES])
                + (f" … (усього {len(renamed)}, решта — у списку змін)"
                   if len(renamed) > MANY_NAMES else "")
                + ". Перевірте цей список. Якщо коректор насправді переставили, архів зі "
                f"старого місця перейшов би до нового. Тоді не застосовуйте файл, а: {steps}.")

    def _dpd_lines(self) -> None:
        kind = "dpd_line"
        self._certain(kind)
        self._by_correctors(kind)
        by_name = {r.name: r for r in self._free(kind)}
        for item in self._todo(kind):
            if item.name in by_name:
                self._claim(item, by_name[item.name], "name")
        self._doubts(kind)
        self._held(kind, "цю назву", lambda i: i.name, lambda r: r.name)

    def _enterprises(self) -> None:
        kind = "enterprise"
        self._certain(kind)

        def key_of(name, idents) -> tuple:
            return (name, tuple(sorted(idents, key=repr)))

        rows: dict[tuple, list] = defaultdict(list)
        for row in self._free(kind):
            rows[key_of(row.enterprise_name,
                        (s.ident for s in self.local.history.get((kind, row.id), [])))
                 ].append(row)
        items: dict[tuple, list[Item]] = defaultdict(list)
        for item in self._todo(kind):
            items[key_of(item.name, (d.ident for d in item.devices))].append(item)
        for key, same in items.items():
            here = rows.get(key, [])
            if len(same) == len(here) == 1:
                self._claim(same[0], here[0], "key")
            elif here:
                for item in same:
                    self._conflict(item, "ambiguous", "кілька рядків мають цю назву і ті "
                                   "самі коректори.", [(r, "key") for r in here])

        self._by_correctors(kind)

        in_file: dict[str, int] = defaultdict(int)
        for item in self.bundle.items[kind]:
            in_file[item.name] += 1
        named: dict[str, list] = defaultdict(list)
        for row in self.local.rows[kind].values():
            named[row.enterprise_name].append(row)
        for item in self._todo(kind):
            here = named[item.name]
            if in_file[item.name] == 1 and len(here) == 1 and self._free(kind, here):
                self._claim(item, here[0], "name", strong=False)
        self._doubts(kind)
        free: dict[str, list] = defaultdict(list)
        for row in self._free(kind):
            free[row.enterprise_name].append(row)
        for item in self._todo(kind):
            if free[item.name]:
                self._conflict(
                    item, "ambiguous", "його коректорів тут немає, але є точки з цією "
                    "самою назвою. Це одна з них чи нова?",
                    [(r, "name") for r in free[item.name]])

    # ── Кільця, маршрути ──────────────────────────────────────────────────────

    def _groups(self, kind: str) -> None:
        self._certain(kind)

        def lines_of(item: Item) -> Optional[frozenset]:
            """The item's members as local rows; None when some are new here."""
            rows = [(line.kind, self.row_of(line)) for line, _ in item.members]
            if not rows or any(row is None for _, row in rows):
                return None
            return frozenset((k, row.id) for k, row in rows)

        def members(row) -> frozenset:
            return frozenset(self.local.members.get((kind, row.id), ()))

        by_name = {self._name(kind, r): r for r in self._free(kind)}
        for item in self._todo(kind):
            row = by_name.get(item.name)
            if row is None:
                continue
            mine = lines_of(item)
            twins = [r for r in self._free(kind) if r is not row and mine
                     and members(r) == mine]
            if twins and members(row) != mine:
                self._conflict(
                    item, "contradiction", "за назвою це один рядок, а такий самий склад "
                    "має інший.", [(row, "name"), *((r, "members") for r in twins)],
                    can_create=False)
            else:
                self._claim(item, row, "name")
        for item in self._todo(kind):
            mine = lines_of(item)
            twins = [r for r in self._free(kind) if mine and members(r) == mine]
            rivals = [i for i in self._todo(kind) if mine and lines_of(i) == mine]
            if len(twins) == 1 and len(rivals) == 1:
                self._claim(item, twins[0], "members")
            elif twins:
                self._conflict(item, "ambiguous", "такий самий склад має кілька рядків.",
                               [(r, "members") for r in twins])
        self._held(kind, "цю назву" if kind == "virtual_line" else "цей номер",
                   lambda i: i.name, lambda r: self._name(kind, r))
