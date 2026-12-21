"""Corrector manufacturers and models: which local entry each one of the file is.

The catalogue is shared by every branch on the server, so nothing here changes
an existing entry, its uid included: an entry known elsewhere under another uid
is remembered as an alias. What this server lacks is created from the file.
A created entry survives a restart: preload_device_catalog.py only adds and
renames entries that are in its own JSON.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.services.config_transfer.bundle import (
    Bundle, Corrector, as_int, as_uid, digest, ident, scalars,
)
from backend.services.config_transfer.report import BranchImportReport

# Letters that look the same: the Дніпро export spells «Універсал-МТ» with a
# Latin T. Only the look is levelled; «-2-3-4» and «-2-3-4-Т» stay different.
_LOOKALIKES = str.maketrans("abcehikmoptxy", "авсенікмортху")


def plain(name: Optional[str]) -> str:
    return "".join((name or "").casefold().translate(_LOOKALIKES).split())


@dataclass(eq=False)
class _Maker:
    uid: Optional[uuid.UUID]
    short_name: Optional[str]
    full_name: Optional[str]
    mf_dev: Optional[int]
    local_id: Optional[int] = None
    row: Optional[Manufacturer] = None
    settled: bool = False

    @property
    def label(self) -> str:
        return self.short_name or f"mf_dev={self.mf_dev}"

    @property
    def key(self) -> str:
        return f"manufacturer:{self.uid or digest((self.short_name, self.mf_dev))}"


@dataclass(eq=False)
class _Model:
    uid: Optional[uuid.UUID]
    model_name: str
    type_dev: Optional[int]
    protocol_id: Optional[int]
    maker: _Maker
    local_id: Optional[int] = None
    # False: known only from a device, while the file has its own catalogue.
    listed: bool = True
    row: Optional[CorectorType] = None
    problem: Optional[str] = None

    @property
    def key(self) -> str:
        return "corector_type:" + str(
            self.uid or digest((self.maker.mf_dev, self.model_name, self.type_dev)))


class Catalog:
    """`resolve` fills `corector_type_id` and `ident` of every corrector of the
    bundle. Entries are created on the way; the caller rolls back a refusal."""

    def __init__(self, session: AsyncSession, bundle: Bundle,
                 report: BranchImportReport, writer, decisions: dict):
        self.session, self.bundle, self.report = session, bundle, report
        self.writer, self.decisions = writer, decisions

    async def resolve(self) -> None:
        self.makers = await scalars(self.session, select(Manufacturer))
        self.models = await scalars(self.session, select(CorectorType))
        listed = self._listed()
        used: dict[tuple, _Model] = {}
        for dev in self.bundle.correctors():
            if dev.model_name is None:
                continue
            key = (dev.model_uid, dev.mf_dev, dev.type_dev, dev.model_name)
            if key not in used:
                used[key] = self._entry_of(dev, listed)
        # Two models of one file are two on its server, whatever codes they
        # share, so a row that one of them is cannot be the other. The exact
        # matches go first, to take what is theirs.
        self.owned: set[int] = set()
        self.owned_makers: dict[int, _Maker] = {}
        self.maker_names = {m.short_name: m for m in (x.maker for x in used.values())
                            if m.uid is not None}
        models = {id(m): m for m in used.values()}.values()
        for model in sorted(models, key=lambda m: not self._exact(m)):
            await self._settle(model)
            if model.row is not None and model.uid is not None:
                self.owned.add(model.row.id)

        makers = {m.id: m for m in self.makers}
        wrong: set[str] = set()
        for owner, devices, needed in self._owners():
            for dev in devices:
                problem = self._place(dev, used, makers, needed)
                if problem:
                    wrong.add(f"{owner}, {dev.label}: {problem}")
        self.report.errors.extend(sorted(wrong))

    def _exact(self, model: _Model) -> bool:
        if self.decisions.get(model.key) or self._known(
            "corector_type", model.uid, model.local_id, self.models, model.key
        )[0] is not None:
            return True
        return any((c.model_name, c.type_dev) == (model.model_name, model.type_dev)
                   for c in self.models)

    def _owners(self):
        for item in self.bundle.items["dpd_line"]:
            yield f"Лінія ДПД «{item.name}»", item.devices, True
        for item in self.bundle.items["enterprise"]:
            yield f"Підприємство «{item.name}»", item.devices, False
        for _, target in self.bundle.cards:
            if isinstance(target, Corrector):
                yield "GSM-картка", [target], False

    def _place(self, dev: Corrector, used: dict, makers: dict, needed: bool) -> Optional[str]:
        if dev.model_name is None:
            if needed:
                return "коректор без моделі — для лінії ДПД модель обов'язкова"
            dev.ident = ident(dev.ser_num, dev.ch_num, None, dev.mf_dev, dev.type_dev)
            return None
        model = used[(dev.model_uid, dev.mf_dev, dev.type_dev, dev.model_name)]
        if model.row is None:
            return model.problem          # None: a conflict, reported as such
        dev.corector_type_id = model.row.id
        dev.ident = ident(
            dev.ser_num, dev.ch_num, model.row.id,
            makers[model.row.manufacturer_id].mf_dev, model.row.type_dev)
        return None

    # ── The file's side ───────────────────────────────────────────────────────

    def _listed(self) -> dict:
        out: dict = {}
        for m in self.bundle.raw.get("catalog") or []:
            maker = _Maker(as_uid(m.get("uid")), m["short_name"], m["full_name"],
                           as_int(m.get("mf_dev")), m.get("id"))
            for c in m.get("models") or []:
                model = _Model(
                    as_uid(c.get("uid")), c["model_name"], as_int(c.get("type_dev")),
                    as_int(c.get("protocol_id")), maker, c.get("id"))
                out[("uid", model.uid)] = model
                out[("name", maker.mf_dev, model.model_name)] = model
        return out

    def _entry_of(self, dev: Corrector, listed: dict) -> _Model:
        if dev.model_uid is not None and ("uid", dev.model_uid) in listed:
            return listed[("uid", dev.model_uid)]
        if dev.model_uid is None and ("name", dev.mf_dev, dev.model_name) in listed:
            return listed[("name", dev.mf_dev, dev.model_name)]
        return _Model(dev.model_uid, dev.model_name, dev.type_dev, None,
                      _Maker(None, None, None, dev.mf_dev), dev.model_id,
                      listed="catalog" not in self.bundle.raw)

    # ── Matching ──────────────────────────────────────────────────────────────

    def _known(self, kind: str, uid, local_id, rows: list, key: str):
        """(row, how): by the snapshot's id, a decision, the uid, the alias."""
        by_id = {r.id: r for r in rows}
        if self.writer.undo and local_id in by_id:
            return by_id[local_id], "id"
        choice = self.decisions.get(key) or {}
        if choice.get("use") is not None:
            row = by_id.get(choice["use"])
            if row is None:
                self.report.errors.append(
                    f"Обраного запису довідника (id={choice['use']}) не існує.")
            return row, "decision"
        if uid is None:
            return None, ""
        by_uid = {r.export_uid: r for r in rows}
        if uid in by_uid:
            return by_uid[uid], "uid"
        return by_uid.get(self.writer.aliases.get((kind, uid))), "alias"

    def _creating(self, key: str) -> bool:
        return bool((self.decisions.get(key) or {}).get("create"))

    def _remember(self, kind: str, uid, row) -> None:
        if uid is not None and row.export_uid != uid:
            self.writer.alias(kind, uid, row.export_uid)

    def _matched(self, kind: str, how: str) -> None:
        counts = self.report.matched.setdefault(kind, {})
        counts[how] = counts.get(how, 0) + 1

    def _of_another(self, maker: _Maker, row: Manufacturer) -> bool:
        if (row.short_name, row.full_name) == (maker.short_name, maker.full_name):
            return False
        return self.owned_makers.get(row.id, maker) is not maker or (
            self.maker_names.get(row.short_name, maker) is not maker)

    def _codes_differ(self, name: str, here, there) -> None:
        self.report.warnings.append(
            f"Довідник коректорів, «{name}»: код тут {here}, у файлі {there} — "
            "залишено місцевий.")

    async def _settle_maker(self, maker: _Maker) -> None:
        if maker.settled:
            return
        maker.settled = True
        await self._find_maker(maker)
        if maker.row is not None and maker.uid is not None:
            self.owned_makers.setdefault(maker.row.id, maker)

    async def _find_maker(self, maker: _Maker) -> None:
        row, _how = self._known(
            "manufacturer", maker.uid, maker.local_id, self.makers, maker.key)
        if row is not None:
            maker.row = row
            self._remember("manufacturer", maker.uid, row)
            return
        coded = next((m for m in self.makers
                      if maker.mf_dev is not None and m.mf_dev == maker.mf_dev), None)
        names = {plain(n) for n in (maker.short_name, maker.full_name) if n}
        if not names:                       # a version 1 file: the code is all it has
            maker.row = coded
            return
        # The same for manufacturers: a likeness in the name does not make two
        # of the file's own one.
        named = [m for m in self.makers if names & {plain(m.short_name), plain(m.full_name)}
                 and (maker.uid is None or not self._of_another(maker, m))]
        if coded is not None and named == [coded]:
            maker.row = coded
        elif coded is None and len(named) == 1 and (
            maker.mf_dev is None or named[0].mf_dev is None
        ):
            maker.row = named[0]
            if maker.mf_dev != named[0].mf_dev:
                self._codes_differ(named[0].short_name, named[0].mf_dev, maker.mf_dev)
        elif coded is None and (not named or self._creating(maker.key)):
            if any(m.short_name == maker.short_name or m.full_name == maker.full_name
                   for m in named):
                self.report.errors.append(
                    f"Виробник «{maker.label}» тут уже є — другого з такою самою назвою "
                    "створити не можна.")
                return
            maker.row = Manufacturer(
                short_name=maker.short_name, full_name=maker.full_name,
                mf_dev=maker.mf_dev, export_uid=maker.uid or uuid.uuid4())
            self.writer.add("manufacturer", maker.row, maker.label)
            await self.session.flush()
            self.makers.append(maker.row)
            return
        else:
            rows = [m for m in [coded, *named] if m is not None]
            self.report.conflict(
                maker.key, "manufacturer", maker.label, "catalog",
                f"Виробник «{maker.label}» (код {maker.mf_dev}): у довіднику цього "
                "сервера під тим самим кодом інша назва або під тією самою назвою "
                "інший код. Це той самий виробник?",
                [{"id": m.id, "label": m.short_name,
                  "matched_by": "codes" if m is coded else "name",
                  "details": f"{m.full_name}, код {m.mf_dev}"}
                 for m in {id(m): m for m in rows}.values()],
                can_create=coded is None and not any(
                    m.short_name == maker.short_name or m.full_name == maker.full_name
                    for m in named))
            return
        self._remember("manufacturer", maker.uid, maker.row)

    async def _settle(self, model: _Model) -> None:
        row, how = self._known(
            "corector_type", model.uid, model.local_id, self.models, model.key)
        if row is not None:
            model.row = row
            self._remember("corector_type", model.uid, row)
            self._matched("corector_type", how)
            return

        maker = model.maker
        await self._settle_maker(maker)
        if maker.row is not None:
            rows = [c for c in self.models if c.manufacturer_id == maker.row.id]
        elif maker.short_name:
            return                          # the manufacturer itself is a conflict
        else:
            # A version 1 file names no manufacturer. Without a code the model
            # is looked for among all those ДПД does not know.
            uncoded = {m.id for m in self.makers if m.mf_dev is None}
            rows = ([c for c in self.models if c.manufacturer_id in uncoded]
                    if maker.mf_dev is None else [])

        if model.uid is not None:
            rows = [c for c in rows
                    if c.id not in self.owned or c.model_name == model.model_name]
        literal = [c for c in rows if c.model_name == model.model_name]
        named = literal or [c for c in rows if plain(c.model_name) == plain(model.model_name)]
        agree = [c for c in named if c.type_dev == model.type_dev
                 or c.type_dev is None or model.type_dev is None]
        coded = [c for c in rows if model.type_dev is not None and c.type_dev == model.type_dev]
        if len(agree) == 1 and not self._creating(model.key):
            model.row = agree[0]
            if agree[0].type_dev != model.type_dev:
                self._codes_differ(agree[0].model_name, agree[0].type_dev, model.type_dev)
            self._remember("corector_type", model.uid, agree[0])
            self._matched("corector_type", "name")
            return

        if not model.listed or (maker.row is None and not named):
            # Not in the file's own catalogue either, or a version 1 file with
            # a manufacturer unknown here: there is nothing to create it from.
            whose = (f"виробника з кодом mf_dev={maker.mf_dev}" if maker.mf_dev is not None
                     else "виробника без коду ДПД")
            model.problem = (f"моделі «{model.model_name}» {whose} немає в довіднику "
                             "коректорів цього сервера")
        elif (named or coded) and not self._creating(model.key):
            self.report.conflict(
                model.key, "corector_type", model.model_name, "catalog",
                f"Модель коректора «{model.model_name}» (код {model.type_dev}): у "
                "довіднику цього сервера під тим самим кодом інша назва або під тією "
                "самою назвою інший код. Це та сама модель?",
                [{"id": c.id, "label": c.model_name,
                  "matched_by": "name" if c in named else "codes",
                  "details": f"код {c.type_dev}"}
                 for c in {c.id: c for c in [*named, *coded]}.values()],
                can_create=maker.row is not None and not literal)
        elif literal or maker.row is None:
            self.report.errors.append(
                f"Модель «{model.model_name}» у цього виробника вже є — другу з такою "
                "самою назвою створити не можна.")
        else:
            model.row = CorectorType(
                manufacturer_id=maker.row.id, model_name=model.model_name,
                type_dev=model.type_dev, protocol_id=model.protocol_id,
                export_uid=model.uid or uuid.uuid4())
            self.writer.add(
                "corector_type", model.row, f"{maker.row.short_name} {model.model_name}")
            await self.session.flush()
            self.models.append(model.row)
