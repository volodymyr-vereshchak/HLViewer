"""The bundle itself: building it from a branch and reading one back.

No local ids travel. Every reference carries the uid of its row and, beside it,
the natural key, so that the file stays readable and a version 1 file, which
has no uids, is read by the same code. A snapshot is the same document with
the local ids added: it is only ever applied to the database it was taken from.
"""
from __future__ import annotations

import hashlib
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.db.models.dpd_line_model import DpdLine, DpdLineDevice
from backend.db.models.enterprise_model import DpdDevice, Enterprise, EnterpriseDevice
from backend.db.models.gas_route_model import GasRoute, GasRouteMember
from backend.db.models.gas_volume_calc_model import GasVolumeCalc
from backend.db.models.gas_volume_calc_type_model import GasVolumeCalcType
from backend.db.models.grmu_branch_model import (
    BranchConfigMapping, BranchDataPath, GrmuBranch, GrmuBranchDeviceMapping,
    GrmuBranchDpdCredential, VirtualLine, VirtualLineMember,
)
from backend.db.models.line_model import Line
from backend.db.models.lumg_model import Lumg, LumgDataPath, LumgEisCode
from backend.db.models.polling_model import PollDevice
from backend.services.config_transfer import schema
from backend.services.config_transfer.report import BundleError, MalformedBundle
from backend.services.pressure_units import PRESSURE_UNIT_DEFAULT

BUNDLE_FORMAT = "hlviewer-branch-config"
BUNDLE_VERSION = 2
READABLE_VERSIONS = (1, 2)

#: In the order they refer to one another.
KINDS = (
    "lumg", "gas_volume_calc", "gas_volume_line", "dpd_line",
    "virtual_line", "gas_route", "enterprise",
)
MODELS = {
    "lumg": Lumg, "gas_volume_calc": GasVolumeCalc, "gas_volume_line": Line,
    "dpd_line": DpdLine, "virtual_line": VirtualLine, "gas_route": GasRoute,
    "enterprise": Enterprise,
}

#: What of a poll card is configuration. The protocol is the Ask2 driver
#: number, the same on every server.
CARD_SWITCHES = ("enabled", "auto_poll")
CARD_SECRETS = ("device_password", "write_password")
CARD_SETTINGS = (
    "poll_cron", "channel", "is_modem", "phone", "init_str", "dial_prefix",
    "tcp_host", "tcp_port", "protocol_id", "device_address",
    "answer_timeout_sec", "pause_between_ms", "repeat_count", "preamble_count",
    "priority", "note", "modem_connect_timeout_sec", "modem_repeat_call_count",
    "modem_pause_after_connect_ms", "is_adapter", "adapter_line",
    "adapter_speed", "adapter_level_in", "adapter_level_out",
    "adapter_is_frequency", "adapter_is_radio",
)
#: The rest is the state of the last call and the target. A new column belongs
#: in one of these lists; a test compares them with the model.
CARD_LEFT_OUT = (
    "id", "created_at", "updated_at", "dpd_device_id", "dpd_line_id",
    "enterprise_id", "detected_protocol", "detected_model", "last_poll_at",
    "last_attempt_at", "last_status", "last_error_code", "last_error_text",
    "last_agent_id", "last_rows", "progress_done", "progress_total",
    "progress_phase", "cancel_requested_at", "last_duration_ms",
    "last_connect_ms", "manual_requested_at", "manual_requested_by",
    "polling_agent_id", "polling_since",
)


_DOCUMENT = schema.document(CARD_SWITCHES + CARD_SECRETS + CARD_SETTINGS)


class BranchNotFound(LookupError):
    """No branch with that id."""


async def scalars(session: AsyncSession, stmt) -> list:
    return list((await session.execute(stmt)).scalars().all())


def iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def as_int(value) -> Optional[int]:
    return None if value is None else int(value)


def as_uid(value) -> Optional[uuid.UUID]:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError as exc:
        raise BundleError(f"Некоректний ідентифікатор «{value}»") from exc


def _date(value: Optional[str], what: str, required: bool = False) -> Optional[datetime]:
    if value is None:
        if required:
            raise BundleError(f"{what}: не вказано дату встановлення")
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise BundleError(f"{what}: некоректна дата «{value}»") from exc


# ─── Export ───────────────────────────────────────────────────────────────────


def _path(row) -> Optional[dict]:
    return None if row is None else {"path": row.path, "active": row.active}


async def export_branch(
    session: AsyncSession,
    branch_id: int,
    include_secrets: bool = True,
    *,
    snapshot: bool = False,
) -> dict:
    """Build the bundle for one branch. Reads only.

    `snapshot` adds the local ids, by which undo finds the rows again whatever
    has happened to their names and uids.
    """
    branch = await session.get(GrmuBranch, branch_id)
    if branch is None:
        raise BranchNotFound(f"branch {branch_id}")

    def own(row, **payload) -> dict:
        head = {"id": row.id} if snapshot else {}
        return {**head, "uid": str(row.export_uid), **payload}

    makers = {m.id: m for m in await scalars(session, select(Manufacturer))}
    models = {c.id: c for c in await scalars(session, select(CorectorType))}
    type_code = {t.id: t.type_id for t in await scalars(session, select(GasVolumeCalcType))}
    used_models: set[int] = set()

    def corrector(ser_num, ch_num, model_id, mf_dev=None, type_dev=None) -> dict:
        """By catalogue entry; one the catalogue never matched, by its codes."""
        model = models.get(model_id)
        if model is None:
            return {"ser_num": ser_num, "ch_num": ch_num, "mf_dev": mf_dev,
                    "model_name": None, "type_dev": type_dev}
        used_models.add(model.id)
        out = {
            "ser_num": ser_num, "ch_num": ch_num,
            "mf_dev": makers[model.manufacturer_id].mf_dev,
            "model_name": model.model_name, "type_dev": model.type_dev,
            "model_uid": str(model.export_uid),
        }
        if snapshot:
            out["model_id"] = model.id
        return out

    # ── ЛУМГ → обчислювачі → лінії ────────────────────────────────────────────
    lumgs = await scalars(
        session, select(Lumg).where(Lumg.branch_id == branch_id).order_by(Lumg.name))
    lumg_by_id = {row.id: row for row in lumgs}
    lumg_ids = list(lumg_by_id)
    lumg_paths = {p.lumg_id: p for p in await scalars(
        session, select(LumgDataPath).where(LumgDataPath.lumg_id.in_(lumg_ids)))}
    eis_codes: dict[int, list[str]] = defaultdict(list)
    for row in await scalars(
        session, select(LumgEisCode).where(LumgEisCode.lumg_id.in_(lumg_ids))
        .order_by(LumgEisCode.eis_code)
    ):
        eis_codes[row.lumg_id].append(row.eis_code)
    calcs = await scalars(
        session, select(GasVolumeCalc).where(GasVolumeCalc.lumg_id.in_(lumg_ids))
        .order_by(GasVolumeCalc.lumg_id, GasVolumeCalc.address))
    calc_by_id = {c.id: c for c in calcs}
    lines = await scalars(
        session, select(Line).where(Line.gas_volume_calc_id.in_(list(calc_by_id)))
        .order_by(Line.gas_volume_calc_id, Line.line))

    # Physical and DPD lines get separate maps rather than one keyed by id: a
    # schema built from the models (the tests) has a sequence per table.
    phys_ref: dict[int, dict] = {}
    lines_by_calc: dict[int, list[dict]] = defaultdict(list)
    for ln in lines:
        calc = calc_by_id[ln.gas_volume_calc_id]
        phys_ref[ln.id] = {
            "kind": "physical", "uid": str(ln.export_uid),
            "lumg": lumg_by_id[calc.lumg_id].name, "address": calc.address, "line": ln.line,
        }
        lines_by_calc[calc.id].append(own(
            ln, line=ln.line, name=ln.name, meter=ln.meter,
            include_in_report=ln.include_in_report,
            include_in_trends=ln.include_in_trends,
            is_high_pressure=ln.is_high_pressure,
            pressure_unit=ln.pressure_unit, dp_unit=ln.dp_unit,
        ))
    calcs_by_lumg: dict[int, list[dict]] = defaultdict(list)
    for calc in calcs:
        calcs_by_lumg[calc.lumg_id].append(own(
            calc, address=calc.address, name=calc.name, c_time=calc.c_time,
            type_id=type_code.get(calc.type_id), lines=lines_by_calc[calc.id],
        ))

    def lumg_ref(lumg_id: Optional[int]) -> dict:
        row = lumg_by_id.get(lumg_id)
        return {"lumg": row.name if row else None,
                "lumg_uid": str(row.export_uid) if row else None}

    # ── Лінії ДПД ─────────────────────────────────────────────────────────────
    dpd_lines = await scalars(
        session, select(DpdLine).where(DpdLine.branch_id == branch_id).order_by(DpdLine.name))
    dpd_ref = {d.id: {"kind": "dpd", "uid": str(d.export_uid), "name": d.name}
               for d in dpd_lines}
    dpd_ids = list(dpd_ref)
    dpd_devices: dict[int, list[dict]] = defaultdict(list)
    for dev in await scalars(
        session, select(DpdLineDevice).where(DpdLineDevice.dpd_line_id.in_(dpd_ids))
        .order_by(DpdLineDevice.dpd_line_id, DpdLineDevice.installed_from)
    ):
        dpd_devices[dev.dpd_line_id].append({
            **corrector(dev.ser_num, dev.ch_num, dev.corector_type_id),
            "installed_from": iso(dev.installed_from),
        })

    # ── Кільця і маршрути ─────────────────────────────────────────────────────
    rings = await scalars(
        session, select(VirtualLine).where(VirtualLine.branch_id == branch_id)
        .order_by(VirtualLine.name))
    ring_members: dict[int, list[dict]] = defaultdict(list)
    for m in await scalars(
        session, select(VirtualLineMember)
        .where(VirtualLineMember.virtual_line_id.in_([r.id for r in rings]))
        .order_by(VirtualLineMember.virtual_line_id, VirtualLineMember.sort_order,
                  VirtualLineMember.id)
    ):
        ref = phys_ref.get(m.line_id) if m.line_id is not None else dpd_ref.get(m.dpd_line_id)
        if ref is not None:
            ring_members[m.virtual_line_id].append({"ref": ref, "sort_order": m.sort_order})

    routes = await scalars(
        session, select(GasRoute).where(GasRoute.branch_id == branch_id)
        .order_by(GasRoute.number))
    route_members: dict[int, list[dict]] = defaultdict(list)
    for m in await scalars(
        session, select(GasRouteMember)
        .where(GasRouteMember.route_id.in_([r.id for r in routes]))
        .order_by(GasRouteMember.route_id, GasRouteMember.sort_order, GasRouteMember.id)
    ):
        ref = phys_ref.get(m.line_id)
        if ref is not None:
            route_members[m.route_id].append({
                "ref": ref, "is_reference": m.is_reference, "sort_order": m.sort_order})

    # ── Підприємства ──────────────────────────────────────────────────────────
    # The uid breaks ties between equal names the same way on every server.
    enterprises = await scalars(
        session, select(Enterprise).where(Enterprise.branch_id == branch_id)
        .order_by(Enterprise.enterprise_name, Enterprise.export_uid))
    ent_ids = [e.id for e in enterprises]
    ent_devices: dict[int, list[dict]] = defaultdict(list)
    for link, dev in (await session.execute(
        select(EnterpriseDevice, DpdDevice)
        .join(DpdDevice, EnterpriseDevice.device_id == DpdDevice.id)
        .where(EnterpriseDevice.enterprise_id.in_(ent_ids))
        .order_by(EnterpriseDevice.enterprise_id, EnterpriseDevice.installed_from)
    )).all():
        payload = corrector(
            dev.ser_num, dev.ch_num, dev.corector_type_id, dev.mf_dev, dev.type_dev)
        if snapshot:
            payload["device_id"] = dev.id
        ent_devices[link.enterprise_id].append({
            **payload, "installed_from": iso(link.installed_from),
            "removed_at": iso(link.removed_at)})

    ent_ref = {
        e.id: {
            "kind": "enterprise", "uid": str(e.export_uid), "name": e.enterprise_name,
            "devices": [{k: d[k] for k in ("ser_num", "ch_num", "mf_dev", "type_dev")}
                        for d in ent_devices[e.id]],
        } for e in enterprises
    }

    # ── GSM-картки ────────────────────────────────────────────────────────────
    cards = []
    for card in await scalars(
        session, select(PollDevice).where(
            PollDevice.enterprise_id.in_(ent_ids) | PollDevice.dpd_line_id.in_(dpd_ids))
    ):
        target = ent_ref.get(card.enterprise_id) or dpd_ref[card.dpd_line_id]
        cards.append((card, target))
    for card, dev in await corrector_cards(session, ent_ids):
        payload = corrector(
            dev.ser_num, dev.ch_num, dev.corector_type_id, dev.mf_dev, dev.type_dev)
        if snapshot:
            payload["device_id"] = dev.id
        cards.append((card, {"kind": "dpd_device", **payload}))
    cards.sort(key=lambda pair: (
        pair[1]["kind"], pair[1].get("name") or "", pair[1].get("uid") or "",
        pair[1].get("ser_num") or 0, pair[1].get("ch_num") or 0))
    fields = CARD_SWITCHES + CARD_SETTINGS + (CARD_SECRETS if include_secrets else ())
    cards_payload = [
        {"target": target, **{name: getattr(card, name) for name in fields}}
        for card, target in cards
    ]

    mappings = await scalars(
        session, select(GrmuBranchDeviceMapping)
        .where(GrmuBranchDeviceMapping.branch_id == branch_id)
        .order_by(GrmuBranchDeviceMapping.ser_num, GrmuBranchDeviceMapping.mf_dev,
                  GrmuBranchDeviceMapping.type_dev, GrmuBranchDeviceMapping.ch_num))
    cfg_names = await scalars(
        session, select(BranchConfigMapping).where(BranchConfigMapping.branch_id == branch_id)
        .order_by(BranchConfigMapping.gis_name))
    data_path = (await scalars(
        session, select(BranchDataPath).where(BranchDataPath.branch_id == branch_id)
    ) or [None])[0]
    cred = (await scalars(
        session, select(GrmuBranchDpdCredential)
        .where(GrmuBranchDpdCredential.branch_id == branch_id)) or [None])[0]
    credential = None
    if cred is not None:
        credential = {"username": cred.username, "api_base_url": cred.api_base_url,
                      "auth_url": cred.auth_url, "timeout_sec": cred.timeout_sec}
        if include_secrets:
            credential["password"] = cred.password

    used_makers = {models[i].manufacturer_id for i in used_models}

    def local_id(row) -> dict:
        return {"id": row.id} if snapshot else {}

    catalog = [
        {**local_id(m), "uid": str(m.export_uid),
         "short_name": m.short_name, "full_name": m.full_name, "mf_dev": m.mf_dev,
         "models": [
             {**local_id(c), "uid": str(c.export_uid), "model_name": c.model_name,
              "type_dev": c.type_dev, "protocol_id": c.protocol_id}
             for c in sorted((models[i] for i in used_models), key=lambda c: c.model_name)
             if c.manufacturer_id == m.id]}
        for m in sorted((makers[i] for i in used_makers), key=lambda m: m.short_name)
    ]

    return {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "includes_secrets": bool(include_secrets and (cred is not None or cards)),
        "branch": {
            "uid": str(branch.export_uid), "name": branch.name,
            "short_name": branch.short_name, "region": branch.region,
            "active": branch.active, "data_path": _path(data_path),
            "dpd_credential": credential,
        },
        "catalog": catalog,
        "lumgs": [own(row, name=row.name, data_path=_path(lumg_paths.get(row.id)),
                      eis_codes=eis_codes.get(row.id, []),
                      calcs=calcs_by_lumg.get(row.id, [])) for row in lumgs],
        "dpd_lines": [own(
            d, name=d.name, **lumg_ref(d.lumg_id), description=d.description,
            active=d.active, include_in_trends=d.include_in_trends,
            include_in_report=d.include_in_report, pressure_unit=d.pressure_unit,
            devices=dpd_devices.get(d.id, [])) for d in dpd_lines],
        "virtual_lines": [own(
            r, name=r.name, **lumg_ref(r.lumg_id), description=r.description,
            active=r.active, include_in_trends=r.include_in_trends,
            members=ring_members.get(r.id, [])) for r in rings],
        "gas_routes": [own(
            r, number=r.number, name=r.name, description=r.description,
            active=r.active, members=route_members.get(r.id, [])) for r in routes],
        "enterprises": [own(
            e, name=e.enterprise_name, active=e.active, enabled=e.enabled,
            ref=(phys_ref.get(e.line_id) if e.line_id is not None
                 else dpd_ref.get(e.dpd_line_id)),
            devices=ent_devices.get(e.id, [])) for e in enterprises],
        "poll_devices": cards_payload,
        "config_mappings": [{"gis_name": m.gis_name, **lumg_ref(m.lumg_id)}
                            for m in cfg_names],
        "device_mappings": [{
            "ser_num": m.ser_num, "mf_dev": m.mf_dev, "type_dev": m.type_dev,
            "ch_num": m.ch_num, "ref": phys_ref.get(m.line_id),
            "grmu_branch_name": m.grmu_branch_name, "counterpart": m.counterpart,
            "sector": m.sector, "status": m.status,
            "status_changed_at": iso(m.status_changed_at),
            "device_type": m.device_type, "manufacturer": m.manufacturer,
            "active": m.active} for m in mappings],
    }


async def corrector_cards(
    session: AsyncSession, enterprise_ids: Iterable[int]
) -> list[tuple[PollDevice, DpdDevice]]:
    """Cards that name a corrector, where its last stay is at one of these
    points. `dpd_device` has no branch of its own."""
    last = (
        select(EnterpriseDevice.device_id,
               func.max(EnterpriseDevice.installed_from).label("since"))
        .group_by(EnterpriseDevice.device_id).subquery()
    )
    here = (
        select(EnterpriseDevice.device_id)
        .join(last, (last.c.device_id == EnterpriseDevice.device_id)
              & (last.c.since == EnterpriseDevice.installed_from))
        .where(EnterpriseDevice.enterprise_id.in_(list(enterprise_ids)))
    )
    rows = await session.execute(
        select(PollDevice, DpdDevice)
        .join(DpdDevice, DpdDevice.id == PollDevice.dpd_device_id)
        .where(DpdDevice.id.in_(here)))
    return [(card, dev) for card, dev in rows]


# ─── Reading ──────────────────────────────────────────────────────────────────


@dataclass(eq=False)
class Corrector:
    """One corrector of a history (or of a poll card) as the file has it."""

    ser_num: int
    ch_num: int
    mf_dev: Optional[int]
    type_dev: Optional[int]
    model_name: Optional[str]
    model_uid: Optional[uuid.UUID]
    installed_from: Optional[datetime] = None
    removed_at: Optional[datetime] = None
    # Only in a snapshot.
    model_id: Optional[int] = None
    device_id: Optional[int] = None
    # Filled in once the catalogue is resolved.
    corector_type_id: Optional[int] = None
    ident: tuple = ()

    @property
    def label(self) -> str:
        model = self.model_name or f"mf_dev={self.mf_dev} type_dev={self.type_dev}"
        return f"№{self.ser_num} {model} кан.{self.ch_num}"

    @property
    def codes(self) -> tuple:
        return (self.ser_num, self.ch_num, self.mf_dev, self.type_dev)


def ident(ser_num: int, ch_num: int, model_id, mf_dev, type_dev) -> tuple:
    """A corrector the way ДПД addresses it, which holds whether or not the
    model resolves and across models sharing a code; one ДПД has no codes for,
    by its catalogue entry. Serial and channel alone are not enough: №2978 in
    the Дніпро export is two instruments of different types."""
    if mf_dev is not None and type_dev is not None:
        return (int(ser_num), int(ch_num or 0), "codes", int(mf_dev), int(type_dev))
    return (int(ser_num), int(ch_num or 0), "model", model_id, None)


NAME_FIELD = {"enterprise": "enterprise_name", "gas_route": "number"}


def digest(value) -> str:
    return hashlib.sha1(repr(value).encode("utf-8")).hexdigest()[:16]


@dataclass(eq=False)
class Item:
    """One row of the file."""

    kind: str
    ref: tuple                      # its natural key, unique inside the file
    uid: Optional[uuid.UUID]
    label: str
    values: dict                    # own columns, without foreign keys
    raw: dict
    local_id: Optional[int] = None  # only in a snapshot
    parent: Optional["Item"] = None   # ЛУМГ of a calc, calc of a line
    lumg: Optional["Item"] = None     # of a DPD line or a ring
    line: Optional["Item"] = None     # of an enterprise
    devices: list[Corrector] = field(default_factory=list)
    members: list[tuple["Item", dict]] = field(default_factory=list)

    @property
    def key(self) -> str:
        """What a decision is addressed to: the same on every reading of the
        same file."""
        return f"{self.kind}:{self.uid or digest(self.ref)}"

    @property
    def name(self) -> str:
        return self.values.get(NAME_FIELD.get(self.kind, "name")) or ""


@dataclass
class Bundle:
    version: int
    uid: Optional[uuid.UUID]
    branch: dict
    raw: dict
    items: dict[str, list[Item]] = field(default_factory=lambda: {k: [] for k in KINDS})
    cards: list[tuple[dict, Any]] = field(default_factory=list)  # (raw, Item | Corrector)
    config_mappings: list[tuple[str, Optional[Item]]] = field(default_factory=list)
    device_mappings: list[tuple[dict, Optional[Item]]] = field(default_factory=list)
    by_ref: dict = field(default_factory=dict)
    by_uid: dict = field(default_factory=dict)

    def add(self, item: Item) -> None:
        self.items[item.kind].append(item)
        self.by_ref.setdefault(item.ref, item)
        if item.uid is not None:
            self.by_uid.setdefault((item.kind, item.uid), item)

    def find(self, kind: str, uid: Optional[uuid.UUID], ref: tuple) -> Optional[Item]:
        if uid is not None and (kind, uid) in self.by_uid:
            return self.by_uid[(kind, uid)]
        return self.by_ref.get(ref)

    def correctors(self) -> Iterable[Corrector]:
        for kind in ("dpd_line", "enterprise"):
            for item in self.items[kind]:
                yield from item.devices
        for _, target in self.cards:
            if isinstance(target, Corrector):
                yield target


def check_envelope(bundle: Any) -> None:
    if not isinstance(bundle, dict):
        raise BundleError("Файл не є об'єктом JSON")
    if bundle.get("format") != BUNDLE_FORMAT:
        raise BundleError(
            "Це не файл конфігурації філії HLViewer "
            f"(очікується format={BUNDLE_FORMAT!r})")
    if bundle.get("version") not in READABLE_VERSIONS:
        raise BundleError(
            f"Версія формату {bundle.get('version')!r} не підтримується — "
            f"очікується {' або '.join(map(str, READABLE_VERSIONS))}")
    if not isinstance(bundle.get("branch"), dict):
        raise BundleError("У файлі немає секції «branch»")
    if bundle["branch"].get("name") is None:
        raise BundleError("У файлі не вказана назва філії")


def read(raw: Any, errors: list[str]) -> Bundle:
    """The file as typed items. What can be said about it without looking at
    the database is added to `errors`."""
    check_envelope(raw)
    try:
        schema.check_text(raw)
        _DOCUMENT(raw, "")
        out = _read(raw, errors)
    except BundleError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError,
            RecursionError) as exc:
        raise MalformedBundle(f"Файл пошкоджений: {exc.__class__.__name__}") from exc
    rows = [*out.items.values(), out.cards, out.config_mappings, out.device_mappings]
    if max(map(len, rows)) > schema.MAX_ROWS or sum(
        1 for _ in out.correctors()
    ) > schema.MAX_CORRECTORS:
        raise MalformedBundle(
            f"У файлі забагато рядків: більше ніж {schema.MAX_ROWS} одного виду")
    return out


def _corrector(dev: dict, where: str, dated: bool = True) -> Corrector:
    return Corrector(
        ser_num=int(dev["ser_num"]), ch_num=int(dev.get("ch_num") or 0),
        mf_dev=as_int(dev.get("mf_dev")), type_dev=as_int(dev.get("type_dev")),
        model_name=dev.get("model_name"), model_uid=as_uid(dev.get("model_uid")),
        installed_from=_date(dev.get("installed_from"), where, required=dated),
        removed_at=_date(dev.get("removed_at"), where),
        model_id=dev.get("model_id"), device_id=dev.get("device_id"),
    )


def devices_label(devices: Iterable[Corrector]) -> str:
    return ", ".join(
        f"№{d.ser_num}" + (f" канал {d.ch_num}" if d.ch_num else "") for d in devices
    ) or "без коректорів"


def enterprise_label(name: str, devices: list) -> str:
    """With the last corrector: a name alone may stand for several points."""
    return f"{name} ({devices_label(devices[-1:])})"


def _ref_label(ref: Optional[dict]) -> str:
    if not ref:
        return "—"
    if ref.get("kind") == "dpd":
        return f"ДПД «{ref.get('name')}»"
    return f"{ref.get('lumg')} / адреса {ref.get('address')} / лінія {ref.get('line')}"


def _enterprise_ref(name: str, codes: Iterable[tuple]) -> tuple:
    return ("enterprise", name, tuple(sorted(codes, key=repr)))


def _read(raw: dict, err: list[str]) -> Bundle:
    out = Bundle(version=raw["version"], uid=as_uid(raw["branch"].get("uid")),
                 branch=raw["branch"], raw=raw)

    def add(kind, ref, label, values, data, **links) -> Item:
        item = Item(kind=kind, ref=ref, uid=as_uid(data.get("uid")), label=label,
                    values=values, raw=data, local_id=data.get("id"), **links)
        out.add(item)
        return item

    def line_of(ref: Optional[dict]) -> Optional[Item]:
        if not ref:
            return None
        uid = as_uid(ref.get("uid"))
        if ref.get("kind") == "dpd":
            return out.find("dpd_line", uid, ("dpd", ref.get("name")))
        if ref.get("kind") == "physical":
            return out.find("gas_volume_line", uid, (
                "physical", ref.get("lumg"), as_int(ref.get("address")),
                as_int(ref.get("line"))))
        raise BundleError(f"невідомий тип посилання на лінію: {ref.get('kind')!r}")

    def lumg_of(data: dict, who: str) -> Optional[Item]:
        if data.get("lumg") is None:
            return None
        found = out.find("lumg", as_uid(data.get("lumg_uid")), ("lumg", data["lumg"]))
        if found is None:
            err.append(f"{who} посилається на невідомий ЛУМГ «{data['lumg']}»")
        return found

    # ── ЛУМГ → обчислювачі → лінії ────────────────────────────────────────────
    seen: set[tuple] = set()
    for data in raw.get("lumgs") or []:
        name = data.get("name")
        if name is None:
            err.append("У файлі є ЛУМГ без назви")
            continue
        if ("lumg", name) in seen:
            err.append(f"ЛУМГ «{name}» зустрічається у файлі двічі")
        seen.add(("lumg", name))
        lumg = add("lumg", ("lumg", name), name, {"name": name}, data)
        for calc_data in data.get("calcs") or []:
            address = as_int(calc_data.get("address"))
            if address is None:
                err.append(f"ЛУМГ «{name}»: обчислювач без адреси")
                continue
            if ("calc", name, address) in seen:
                err.append(f"ЛУМГ «{name}»: адреса {address} зустрічається двічі")
            seen.add(("calc", name, address))
            calc = add(
                "gas_volume_calc", ("calc", name, address), f"{name} / {address}",
                {"address": address, "name": calc_data.get("name") or "",
                 "c_time": int(calc_data.get("c_time") or 7)}, calc_data, parent=lumg)
            if ("calc name", name, calc.name) in seen:
                err.append(f"ЛУМГ «{name}»: обчислювач «{calc.name}» зустрічається двічі")
            seen.add(("calc name", name, calc.name))
            for ln in calc_data.get("lines") or []:
                number = as_int(ln.get("line"))
                if number is None:
                    err.append(f"ЛУМГ «{name}», адреса {address}: лінія без номера")
                    continue
                ref = ("physical", name, address, number)
                if ref in seen:
                    err.append(f"ЛУМГ «{name}», адреса {address}: лінія {number} двічі")
                seen.add(ref)
                add("gas_volume_line", ref,
                    f"{ln.get('name') or number} ({name} / {address} / {number})", {
                        "line": number, "name": ln.get("name") or "",
                        "meter": bool(ln.get("meter", False)),
                        "include_in_report": bool(ln.get("include_in_report", False)),
                        "include_in_trends": bool(ln.get("include_in_trends", False)),
                        "is_high_pressure": bool(ln.get("is_high_pressure", False)),
                        "pressure_unit": ln.get("pressure_unit") or "кгс/см²",
                        "dp_unit": ln.get("dp_unit") or "кгс/м²",
                    }, ln, parent=calc)

    # ── Лінії ДПД ─────────────────────────────────────────────────────────────
    for data in raw.get("dpd_lines") or []:
        name = data.get("name")
        if name is None:
            err.append("У файлі є лінія ДПД без назви")
            continue
        if ("dpd", name) in seen:
            err.append(f"Лінія ДПД «{name}» зустрічається у файлі двічі")
        seen.add(("dpd", name))
        where = f"Лінія ДПД «{name}»"
        item = add("dpd_line", ("dpd", name), name, {
            "name": name, "description": data.get("description"),
            "active": bool(data.get("active", True)),
            "include_in_trends": bool(data.get("include_in_trends", False)),
            "include_in_report": bool(data.get("include_in_report", False)),
            # Bundles written before the line had a unit carry none.
            "pressure_unit": data.get("pressure_unit") or PRESSURE_UNIT_DEFAULT,
        }, data, lumg=lumg_of(data, where))
        item.devices = [_corrector(d, where) for d in data.get("devices") or []]

    # ── Кільця і маршрути ─────────────────────────────────────────────────────
    for data in raw.get("virtual_lines") or []:
        name = data.get("name")
        if name is None:
            err.append("У файлі є кільце без назви")
            continue
        if ("ring", name) in seen:
            err.append(f"Кільце «{name}» зустрічається у файлі двічі")
        seen.add(("ring", name))
        item = add("virtual_line", ("ring", name), name, {
            "name": name, "description": data.get("description"),
            "active": bool(data.get("active", True)),
            "include_in_trends": bool(data.get("include_in_trends", False)),
        }, data, lumg=lumg_of(data, f"Кільце «{name}»"))
        for member in data.get("members") or []:
            line = line_of(member.get("ref"))
            if line is None:
                err.append(f"Кільце «{name}»: у файлі немає лінії "
                           f"{_ref_label(member.get('ref'))}")
                continue
            item.members.append((line, {"sort_order": int(member.get("sort_order") or 0)}))

    in_route: set[int] = set()
    for data in raw.get("gas_routes") or []:
        number = data.get("number")
        if not number:
            err.append("У файлі є маршрут без номера")
            continue
        if ("route", number) in seen:
            err.append(f"Маршрут {number} зустрічається у файлі двічі")
        seen.add(("route", number))
        item = add("gas_route", ("route", number), number, {
            "number": number, "name": data.get("name"),
            "description": data.get("description"),
            "active": bool(data.get("active", True))}, data)
        for member in data.get("members") or []:
            ref = member.get("ref")
            line = line_of(ref)
            if not ref or ref.get("kind") != "physical":
                err.append(f"Маршрут {number}: {_ref_label(ref)} — маршрут складається "
                           "лише з фізичних ліній")
            elif line is None:
                err.append(f"Маршрут {number}: у файлі немає лінії {_ref_label(ref)}")
            elif id(line) in in_route:
                err.append(f"Маршрут {number}: лінія {_ref_label(ref)} у файлі вже є в "
                           "маршруті — вона може належати лише одному")
            else:
                in_route.add(id(line))
                item.members.append((line, {
                    "is_reference": bool(member.get("is_reference", False)),
                    "sort_order": int(member.get("sort_order") or 0)}))

    # ── Підприємства ──────────────────────────────────────────────────────────
    # A metering point is its name together with its correctors: the same name
    # for several points is ordinary, and a Дніпро export carries 107 such
    # names. Two entries equal in both are two points still, told apart by
    # their uids or, in a version 1 file, by their order.
    for data in raw.get("enterprises") or []:
        name = data.get("name")
        if name is None:
            err.append("У файлі є підприємство без назви")
            continue
        where = f"Підприємство «{name}»"
        devices = [_corrector(d, where) for d in data.get("devices") or []]
        ref = _enterprise_ref(name, (d.codes for d in devices))
        uid = as_uid(data.get("uid"))
        if uid is not None and ("enterprise", uid) in out.by_uid and ref in out.by_ref:
            err.append(
                f"{where} з тими самими коректорами ({devices_label(devices)}) "
                "зустрічається у файлі двічі — неможливо сказати, який рядок оновлювати")
        same = 1
        while uid is None and ref in out.by_ref:
            same += 1
            ref = (*_enterprise_ref(name, (d.codes for d in devices)), same)
        line = line_of(data.get("ref"))
        if data.get("ref") and line is None:
            err.append(f"{where}: у файлі немає лінії {_ref_label(data['ref'])}")
        item = add("enterprise", ref, enterprise_label(name, devices), {
            "enterprise_name": name, "active": bool(data.get("active", True)),
            "enabled": bool(data.get("enabled", True))}, data, line=line)
        item.devices = devices

    uids: set[tuple] = set()
    for kind in KINDS:
        for item in out.items[kind]:
            if item.uid is None:
                continue
            if (kind, item.uid) in uids:
                err.append(f"«{item.label}»: ідентифікатор перенесення зустрічається "
                           "у файлі двічі")
            uids.add((kind, item.uid))
    for kind in ("dpd_line", "enterprise"):
        for item in out.items[kind]:
            dates = [d.installed_from for d in item.devices]
            if len(set(dates)) != len(dates):
                err.append(f"«{item.label}»: два коректори з однаковою датою встановлення")

    # ── GSM-картки, назви з CFG, старий маппінг ───────────────────────────────
    # Two cards for one corrector are left to the writer: it keeps one and says so.
    targets: set = set()
    for data in raw.get("poll_devices") or []:
        ref = data["target"]
        if ref["kind"] == "dpd_device":
            target = _corrector(ref, "GSM-картка", dated=False)
        else:
            if ref["kind"] == "enterprise":
                target = out.find("enterprise", as_uid(ref.get("uid")), _enterprise_ref(
                    ref.get("name"), [_corrector(d, "GSM-картка", dated=False).codes
                                      for d in ref.get("devices") or []]))
            else:
                target = line_of(ref)
            if target is None or target.kind not in ("enterprise", "dpd_line"):
                err.append(f"GSM-картка: у файлі немає об'єкта «{ref.get('name')}»")
                continue
            if target in targets:
                err.append(f"GSM-картка для «{target.label}» зустрічається у файлі двічі")
            targets.add(target)
        out.cards.append((data, target))
    for data in raw.get("config_mappings") or []:
        name = data["gis_name"]
        if ("cfg", name) in seen:
            err.append(f"Назва з CFG «{name}» зустрічається у файлі двічі")
        seen.add(("cfg", name))
        out.config_mappings.append((name, lumg_of(data, f"Назва з CFG «{name}»")))
    for data in raw.get("device_mappings") or []:
        key = ("mapping", data["ser_num"], data["mf_dev"], data["type_dev"],
               data.get("ch_num") or 0)
        if key in seen:
            err.append(f"Маппінг приладу №{data['ser_num']} зустрічається у файлі двічі")
        seen.add(key)
        out.device_mappings.append((data, line_of(data.get("ref"))))
    return out


def mapping_date(data: dict) -> Optional[datetime]:
    return _date(data.get("status_changed_at"), "Маппінг приладів")
