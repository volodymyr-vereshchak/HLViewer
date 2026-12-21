"""The shape of a bundle: every value is checked before anything uses it.

The limits are read from the models, so a value that passes fits its column
and the database has nothing left to refuse it for. A message names the place
in the file and never the value: it may be a password.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Callable, Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, Numeric

from backend.db.models.device_catalog_model import CorectorType, Manufacturer
from backend.db.models.dpd_line_model import DpdLine
from backend.db.models.enterprise_model import DpdDevice, Enterprise
from backend.db.models.gas_route_model import GasRoute, GasRouteMember
from backend.db.models.gas_volume_calc_model import GasVolumeCalc
from backend.db.models.grmu_branch_model import (
    BranchConfigMapping, BranchDataPath, GrmuBranch, GrmuBranchDeviceMapping,
    GrmuBranchDpdCredential, VirtualLine,
)
from backend.db.models.line_model import Line
from backend.db.models.lumg_model import Lumg, LumgDataPath, LumgEisCode
from backend.db.models.polling_model import PollDevice
from backend.services.config_transfer.report import MalformedBundle

MAX_DEPTH = 30
#: Rows of one kind, and correctors in all. The largest branch has under a
#: thousand; one statement takes 32767 parameters.
MAX_ROWS, MAX_CORRECTORS = 8000, 20000

Rule = Callable[[Any, str], None]


def _fail(where: str, expected: str) -> None:
    raise MalformedBundle(f"Файл пошкоджений: {where} — очікується {expected}")


def _or_none(rule: Rule, null: bool) -> Rule:
    def check(value, where) -> None:
        if value is not None or not null:
            rule(value, where)
    return check


def text(limit: Optional[int] = None, null: bool = True) -> Rule:
    def check(value, where) -> None:
        if not isinstance(value, str):
            _fail(where, "текст")
        if limit is not None and len(value) > limit:
            _fail(where, f"текст до {limit} символів")
    return _or_none(check, null)


def integer(bits: int = 32, null: bool = True) -> Rule:
    def check(value, where) -> None:
        if not isinstance(value, int) or isinstance(value, bool):
            _fail(where, "ціле число")
        if not -(2 ** (bits - 1)) <= value < 2 ** (bits - 1):
            _fail(where, "менше число")
    return _or_none(check, null)


def flag(null: bool = True) -> Rule:
    def check(value, where) -> None:
        if not isinstance(value, bool):
            _fail(where, "true або false")
    return _or_none(check, null)


def moment(null: bool = True) -> Rule:
    def check(value, where) -> None:
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            parsed = None
        if parsed is None or parsed.tzinfo is not None:
            _fail(where, "дата без часового поясу")
    return _or_none(check, null)


def uid(value, where) -> None:
    if value is None:
        return
    try:
        uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        _fail(where, "ідентифікатор UUID")


def one_of(*allowed: str) -> Rule:
    def check(value, where) -> None:
        if value not in allowed:
            _fail(where, " або ".join(allowed))
    return check


def many(rule: Rule) -> Rule:
    def check(value, where) -> None:
        if value is None:
            return
        if not isinstance(value, list):
            _fail(where, "список")
        for i, entry in enumerate(value):
            rule(entry, f"{where}[{i}]")
    return check


def record(fields: dict[str, Rule], required: tuple[str, ...] = (), null: bool = False) -> Rule:
    def check(value, where) -> None:
        if not isinstance(value, dict):
            _fail(where, "об'єкт")
        for name in required:
            if value.get(name) is None:
                _fail(f"{where}.{name}" if where else name, "значення")
        for name, rule in fields.items():
            if name in value:
                rule(value[name], f"{where}.{name}" if where else name)
    return _or_none(check, null)


def columns(model, *names: str, strict: bool = False) -> dict[str, Rule]:
    """Rules of these columns. An empty value is the reader's business, who
    has a default for it, unless `strict`."""
    out = {}
    for name in names:
        column = model.__table__.columns[name]
        null = column.nullable or not strict
        kind = column.type
        if isinstance(kind, Boolean):
            out[name] = flag(null)
        elif isinstance(kind, Integer):
            out[name] = integer(64 if isinstance(kind, BigInteger) else 32, null)
        elif isinstance(kind, DateTime):
            out[name] = moment(null)
        elif isinstance(kind, Numeric):
            raise TypeError(f"no rule for {column}")
        else:
            out[name] = text(getattr(kind, "length", None), null)
    return out


def document(card_columns: tuple[str, ...]) -> Rule:
    """`card_columns`: what of a poll card travels."""
    def path(model) -> Rule:
        return record(columns(model, "path", "active"), required=("path",), null=True)

    codes = columns(DpdDevice, "ser_num", "ch_num", "mf_dev", "type_dev")
    corrector = {**codes, **columns(CorectorType, "model_name"), "model_uid": uid}
    history = record({**corrector, "installed_from": moment(), "removed_at": moment()},
                     required=("ser_num", "installed_from"))
    lumg_ref = {"lumg": text(), "lumg_uid": uid}
    line_ref = {"kind": one_of("physical", "dpd"), "uid": uid, "lumg": text(),
                "address": integer(), "line": integer(), "name": text()}

    def ref(null: bool) -> Rule:
        return record(line_ref, required=("kind",), null=null)

    return record({
        "exported_at": text(40), "notes": record({}, null=True),
        "includes_secrets": flag(),
        "branch": record({
            **columns(GrmuBranch, "name", "short_name", "region", "active"), "uid": uid,
            "data_path": path(BranchDataPath),
            "dpd_credential": record(columns(
                GrmuBranchDpdCredential, "username", "password", "api_base_url", "auth_url",
                "timeout_sec"), null=True),
        }),
        "catalog": many(record({
            **columns(Manufacturer, "short_name", "full_name", "mf_dev"), "uid": uid,
            "models": many(record({
                **columns(CorectorType, "model_name", "type_dev", "protocol_id"), "uid": uid,
            }, required=("model_name",))),
        }, required=("short_name", "full_name"))),
        "lumgs": many(record({
            **columns(Lumg, "name"), "uid": uid, "data_path": path(LumgDataPath),
            "eis_codes": many(columns(LumgEisCode, "eis_code", strict=True)["eis_code"]),
            "calcs": many(record({
                **columns(GasVolumeCalc, "address", "name", "c_time"), "uid": uid,
                "type_id": integer(),
                "lines": many(record({**columns(
                    Line, "line", "name", "meter", "include_in_report", "include_in_trends",
                    "is_high_pressure", "pressure_unit", "dp_unit"), "uid": uid})),
            })),
        })),
        "dpd_lines": many(record({
            **columns(DpdLine, "name", "description", "active", "include_in_trends",
                      "include_in_report", "pressure_unit"),
            "uid": uid, **lumg_ref, "devices": many(history)})),
        "virtual_lines": many(record({
            **columns(VirtualLine, "name", "description", "active", "include_in_trends"),
            "uid": uid, **lumg_ref,
            "members": many(record({"ref": ref(False), "sort_order": integer()},
                                   required=("ref",)))})),
        "gas_routes": many(record({
            **columns(GasRoute, "number", "name", "description", "active"), "uid": uid,
            "members": many(record({
                "ref": ref(False), **columns(GasRouteMember, "is_reference", "sort_order"),
            }, required=("ref",)))})),
        "enterprises": many(record({
            "name": columns(Enterprise, "enterprise_name")["enterprise_name"],
            **columns(Enterprise, "active", "enabled"), "uid": uid, "ref": ref(True),
            "devices": many(history)})),
        "poll_devices": many(record({
            "target": record({
                "kind": one_of("enterprise", "dpd", "dpd_device"), "uid": uid, "name": text(),
                **corrector, "devices": many(record(codes, required=("ser_num",))),
            }, required=("kind",)),
            **columns(PollDevice, *card_columns, strict=True),
        }, required=("target",))),
        "config_mappings": many(record({
            **columns(BranchConfigMapping, "gis_name"), **lumg_ref}, required=("gis_name",))),
        "device_mappings": many(record({
            **columns(GrmuBranchDeviceMapping, "ser_num", "mf_dev", "type_dev", "ch_num",
                      "grmu_branch_name", "counterpart", "sector", "status",
                      "status_changed_at", "device_type", "manufacturer", "active"),
            "ref": ref(True)}, required=("ser_num", "mf_dev", "type_dev"))),
    })


def check_text(raw: Any) -> None:
    """Whatever is not read is still repeated in the report, so the whole
    document has to be storable and printable. Without recursion: the depth is
    one of the things to check."""
    todo = [(raw, 0)]
    while todo:
        value, depth = todo.pop()
        if depth > MAX_DEPTH:
            raise MalformedBundle("Файл пошкоджений: завелика вкладеність")
        if isinstance(value, dict):
            todo += [(v, depth + 1) for pair in value.items() for v in pair]
        elif isinstance(value, list):
            todo += [(v, depth + 1) for v in value]
        elif isinstance(value, str) and (
            "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value)
        ):
            raise MalformedBundle("Файл пошкоджений: недопустимі символи в тексті")
