"""
Excel workflows for enterprise (промисловість) mappings.

Builds the import template and the DB export workbook, and parses an uploaded
workbook back into enterprise records. Moved out of enterprise_ep.py so the
router only handles HTTP concerns; the column layout, catalog lookups and
row-level validation all live here.
"""

import io
import logging
import re
from collections import defaultdict
from datetime import date, datetime
from typing import Callable, Optional

import openpyxl
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill, Protection
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from sqlmodel import select

from backend.db.dao.device_catalog_dao import CorectorTypeDao, ManufacturerDao
from backend.db.dao.enterprise_dao import EnterpriseDao
from backend.db.dao.line_dao import LineDao
from backend.db.engine import async_session_factory
from backend.db.models.enterprise_model import (
    Enterprise, EnterpriseDevice, EPOCH_INSTALLED_FROM,
)
from backend.settings import backend_settings

logger = logging.getLogger(__name__)

# The two install columns are APPENDED, not slotted in next to the device
# columns where they belong: the parser reads by position, so inserting them
# mid-row would make every workbook exported before this change import its
# «Так» into the date column. Old files simply leave them empty.
COLUMNS = ["Підприємство", "Серійний номер", "Виробник", "Модель коректора",
           "Канал (0-based)", "Активний", "Увімкнений", "ID лінії (авто)",
           "Лінія (вибір зі списку)", "Дата встановлення", "Година"]
COL_WIDTHS = [40, 18, 16, 24, 16, 12, 14, 14, 60, 20, 12]

# Column indices (1-based) that carry meaning outside the plain read loop.
_COL_LINE_ID = 8
_COL_LINE_LABEL = 9
_COL_INSTALLED = 10
_COL_HOUR = 11

_HDR_FILL = "2E7D32"
_HINT_FILL = "1B5E20"
_HINT_COLOR = "A5D6A7"
_REF_HDR_FILL = "1565C0"


class ExcelParseError(ValueError):
    """The uploaded file could not be opened as a workbook."""


def _write_header(ws, hints: list[str]) -> None:
    hdr_fill = PatternFill("solid", fgColor=_HDR_FILL)
    hint_fill = PatternFill("solid", fgColor=_HINT_FILL)
    hdr_font = Font(bold=True, color="FFFFFF")
    hint_font = Font(italic=True, color=_HINT_COLOR)

    for col_idx, (col_name, width) in enumerate(zip(COLUMNS, COL_WIDTHS), start=1):
        cell = ws.cell(row=1, column=col_idx, value=col_name)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center")
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    for col_idx, hint in enumerate(hints, start=1):
        cell = ws.cell(row=2, column=col_idx, value=hint)
        cell.font = hint_font
        cell.fill = hint_fill

    ws.freeze_panes = "A3"


async def _lines_with_context(session):
    """Lines for the reference sheet: (line_id, line_name, calc_name, lumg_name).

    Line names are NOT globally unique (a line is unique only within its
    calculator), so the reference carries the ID plus calculator + LUMG context
    to disambiguate. The data sheet then references the line by ID.

    DPD lines are appended after the physical ones with 'ДПД' in place of the
    calculator — their ids share the line id space (shared_line_id_seq), so
    the same ID column/dropdown covers both kinds."""
    from sqlalchemy import func
    from backend.db.models.line_model import Line
    from backend.db.models.gas_volume_calc_model import GasVolumeCalc
    from backend.db.models.lumg_model import Lumg
    from backend.db.models.dpd_line_model import DpdLine

    stmt = (
        select(Line.id, Line.name, GasVolumeCalc.name, Lumg.name)
        .join(GasVolumeCalc, Line.gas_volume_calc_id == GasVolumeCalc.id)
        .join(Lumg, GasVolumeCalc.lumg_id == Lumg.id)
        .order_by(Lumg.name, GasVolumeCalc.name, Line.name)
    )
    physical = (await session.execute(stmt)).all()

    dpd_stmt = (
        select(DpdLine.id, DpdLine.name, func.coalesce(Lumg.name, ""))
        .outerjoin(Lumg, DpdLine.lumg_id == Lumg.id)
        .order_by(Lumg.name, DpdLine.name)
    )
    dpd = [
        (lid, lname, "ДПД", lumgname)
        for lid, lname, lumgname in (await session.execute(dpd_stmt)).all()
    ]
    return list(physical) + dpd


async def _dpd_line_ids(session) -> set:
    from backend.db.models.dpd_line_model import DpdLine
    return set((await session.execute(select(DpdLine.id))).scalars())


def _line_label(lid, lname, cname, lumgname) -> str:
    """Unique, human-readable dropdown label for a line. The trailing [ID N]
    both guarantees uniqueness and lets the import recover the id when the
    workbook was produced without Excel recalculating the ID formula."""
    return f"{lname} — {cname} / {lumgname} [ID {lid}]"


async def _catalog_for_workbook():
    """Manufacturers, corrector types and line context shared by the template
    and export builders (reference sheet + dropdowns)."""
    async with async_session_factory() as session:
        manufacturers = await ManufacturerDao(session).get_all()
        corector_types = await CorectorTypeDao(session).get_all()
        lines_ctx = await _lines_with_context(session)  # (id, name, calc, lumg)
    return manufacturers, corector_types, lines_ctx


def _build_reference_sheet(wb, manufacturers, corector_types, lines_ctx):
    """The 'Довідник' sheet: manufacturer/model pairs (A:B), lines with
    context (D:G) and the unique-manufacturer list (I) that feeds the
    data-sheet dropdown."""
    ref = wb.create_sheet("Довідник")
    ref_hdr_fill = PatternFill("solid", fgColor=_REF_HDR_FILL)
    ref_hdr_font = Font(bold=True, color="FFFFFF")

    # Manufacturers + models
    ref.cell(row=1, column=1, value="Виробник (скорочено)").font = ref_hdr_font
    ref.cell(row=1, column=1).fill = ref_hdr_fill
    ref.cell(row=1, column=2, value="Модель коректора").font = ref_hdr_font
    ref.cell(row=1, column=2).fill = ref_hdr_fill
    ref.column_dimensions["A"].width = 20
    ref.column_dimensions["B"].width = 28

    mfr_map = {m.id: m.short_name for m in manufacturers}
    row = 2
    for ct in corector_types:
        ref.cell(row=row, column=1, value=mfr_map.get(ct.manufacturer_id, ""))
        ref.cell(row=row, column=2, value=ct.model_name)
        row += 1

    # Lines — ID + назва + обчислювач + ЛУМГ (look up the ID by name here, then
    # put the ID into the 'ID лінії' column on the data sheet).
    line_ref_cols = [("ID лінії", 10), ("Назва лінії", 32), ("Обчислювач", 28), ("ЛУМГ", 24)]
    for j, (title, width) in enumerate(line_ref_cols, start=4):  # columns D, E, F, G
        c = ref.cell(row=1, column=j, value=title)
        c.font = ref_hdr_font
        c.fill = ref_hdr_fill
        ref.column_dimensions[get_column_letter(j)].width = width
    for i, (lid, lname, cname, lumgname) in enumerate(lines_ctx, start=2):
        ref.cell(row=i, column=4, value=lid)
        ref.cell(row=i, column=5, value=lname)
        ref.cell(row=i, column=6, value=cname)
        ref.cell(row=i, column=7, value=lumgname)

    # Unique manufacturers — source range for the 'Виробник' dropdown
    # (column A repeats the manufacturer per model, so it can't be used).
    c = ref.cell(row=1, column=9, value="Виробники (унікальні)")
    c.font = ref_hdr_font
    c.fill = ref_hdr_fill
    ref.column_dimensions["I"].width = 22
    unique_mfrs = sorted({m.short_name for m in manufacturers})
    for i, name in enumerate(unique_mfrs, start=2):
        ref.cell(row=i, column=9, value=name)

    # Composite line labels — source range for the data-sheet line dropdown.
    # Line names are NOT globally unique (only within their calculator), so
    # the pickable label carries calculator/LUMG context and the ID; the
    # data sheet derives 'ID лінії' from the picked label by formula.
    c = ref.cell(row=1, column=10, value="Лінія (для вибору)")
    c.font = ref_hdr_font
    c.fill = ref_hdr_fill
    ref.column_dimensions["J"].width = 60
    for i, (lid, lname, cname, lumgname) in enumerate(lines_ctx, start=2):
        ref.cell(row=i, column=10, value=_line_label(lid, lname, cname, lumgname))

    return len(unique_mfrs), len(corector_types), len(lines_ctx)


# Data rows the dropdown validations cover on the data sheet.
_DV_MAX_ROW = 3000


def _add_dropdown_validations(ws, n_mfrs: int, n_models: int, n_lines: int):
    """Strict list dropdowns on the data sheet: Виробник (C), Модель (D),
    Активний/Увімкнений (F/G, Так/Ні) and Лінія (I — composite labels).
    errorStyle="stop" rejects anything not in the list, so the import can't
    receive free-text garbage in these columns. A dependent
    manufacturer→model dropdown (INDIRECT over named ranges) is deliberately
    NOT used — Cyrillic/spaced names break defined-name syntax; the import
    validates the pair instead."""

    def dv(formula: str) -> DataValidation:
        d = DataValidation(
            type="list", formula1=formula, allow_blank=True,
            showErrorMessage=True, errorStyle="stop",
            errorTitle="Невірне значення",
            error="Оберіть значення зі списку (аркуш 'Довідник')",
        )
        ws.add_data_validation(d)
        return d

    if n_mfrs:
        dv(f"'Довідник'!$I$2:$I${1 + n_mfrs}").add(f"C3:C{_DV_MAX_ROW}")
    if n_models:
        dv(f"'Довідник'!$B$2:$B${1 + n_models}").add(f"D3:D{_DV_MAX_ROW}")
    if n_lines:
        dv(f"'Довідник'!$J$2:$J${1 + n_lines}").add(f"I3:I{_DV_MAX_ROW}")
    dv('"Так,Ні"').add(f"F3:F{_DV_MAX_ROW}")
    dv('"Так,Ні"').add(f"G3:G{_DV_MAX_ROW}")
    # The hour is its own column rather than a time inside the date cell:
    # Excel hands datetimes back as a datetime here and a string there, while
    # a plain 0–23 list is unambiguous however the sheet was filled in.
    dv('"' + ",".join(str(h) for h in range(24)) + '"').add(f"K3:K{_DV_MAX_ROW}")


def _add_line_id_formulas_and_protection(ws, n_lines: int):
    """'ID лінії' (H) is derived, not typed: each data row carries an
    INDEX/MATCH over the reference sheet resolving the picked line label (I)
    to its id. The sheet is protected with ONLY the entry columns unlocked,
    so the id column physically cannot be edited (user request: the id must
    not be selectable — pick the line by name, the id follows)."""
    unlocked = Protection(locked=False)
    entry_cols = [c for c in range(1, len(COLUMNS) + 1) if c != _COL_LINE_ID]
    for row in range(3, _DV_MAX_ROW + 1):
        if n_lines:
            ws.cell(row=row, column=_COL_LINE_ID).value = (
                f"=IFERROR(INDEX('Довідник'!$D$2:$D${1 + n_lines},"
                f"MATCH(I{row},'Довідник'!$J$2:$J${1 + n_lines},0)),\"\")"
            )
        for col in entry_cols:  # everything except the derived line id
            ws.cell(row=row, column=col).protection = unlocked
    ws.protection.sheet = True


async def build_template_workbook(
    permits_line: Optional[Callable[[int], bool]] = None,
) -> openpyxl.Workbook:
    """Empty import template: data sheet with hints + reference sheet with the
    device catalog and all lines (ID + calculator + LUMG context). Manufacturer,
    model, line-ID and Так/Ні columns are restricted by strict dropdowns.
    `permits_line` narrows the lines to those a restricted user may see."""
    manufacturers, corector_types, lines_ctx = await _catalog_for_workbook()
    if permits_line is not None:
        lines_ctx = [row for row in lines_ctx if permits_line(row[0])]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Дані"

    mfr_names = " / ".join(m.short_name for m in manufacturers) or "РадмирТех / ГРЕМПІС / Тандем / Укргазтех"
    _write_header(ws, [
        "Назва точки обліку",
        "Напр.: 123456 (без дефісів)",
        mfr_names,
        "Модель (напр. ВЕГА-1.01) — див. аркуш 'Довідник'",
        "0, 1, 2, …",
        "Так / Ні",
        "Так / Ні",
        "Заповнюється автоматично за вибраною лінією",
        "Оберіть лінію зі списку (або залиште порожньо)",
        "Порожньо = від початку (весь архів на цьому приладі)",
        "Порожньо = початок комерційної доби",
    ])

    # example row (the line id is filled by the shared formula below)
    ex_mfr = manufacturers[0].short_name if manufacturers else "РадмирТех"
    ex_model = corector_types[0].model_name if corector_types else "ВЕГА-1.01"
    ex_label = _line_label(*lines_ctx[0]) if lines_ctx else ""
    for col_idx, val in zip(
        (1, 2, 3, 4, 5, 6, 7, 9),
        ("ТОВ Завод №1", 123456, ex_mfr, ex_model, 0, "Так", "Так", ex_label),
    ):
        ws.cell(row=3, column=col_idx, value=val)

    n_mfrs, n_models, n_lines = _build_reference_sheet(
        wb, manufacturers, corector_types, lines_ctx
    )
    _add_dropdown_validations(ws, n_mfrs, n_models, n_lines)
    _add_line_id_formulas_and_protection(ws, n_lines)

    return wb


async def build_export_workbook(
    branch_ids: Optional[list[int]] = None,
    permits_line: Optional[Callable[[int], bool]] = None,
) -> openpyxl.Workbook:
    """Export the current enterprise table; device codes resolved through the
    corrector-type catalog when linked, legacy columns otherwise. Carries the
    same reference sheet and strict dropdowns as the template — exports are
    routinely edited and re-imported.

    One row per POINT, carrying the corrector in force now. A point whose
    history holds several correctors is marked in the hint column, so it is
    visible that the file is not the whole story — replacements are entered in
    the admin panel, and re-importing this file leaves them alone.

    `branch_ids` (None = all) and `permits_line` narrow the points and the
    reference lines to what a restricted user may see."""
    async with async_session_factory() as session:
        dao = EnterpriseDao(session)
        enterprises = (
            await dao.get_all() if branch_ids is None
            else await dao.get_by_branch_ids(branch_ids)
        )
        histories = {e.id: await dao.get_history_resolved(e.id) for e in enterprises}
        manufacturers = await ManufacturerDao(session).get_all()
        corector_types = await CorectorTypeDao(session).get_all()
        lines_ctx = await _lines_with_context(session)
    if permits_line is not None:
        lines_ctx = [row for row in lines_ctx if permits_line(row[0])]

    mfr_by_mfdev = {m.mf_dev: m.short_name for m in manufacturers}
    mfr_id_by_mfdev = {m.mf_dev: m.id for m in manufacturers}
    mfr_by_id = {m.id: m for m in manufacturers}
    ct_by_id = {ct.id: ct for ct in corector_types}
    ct_model: dict[tuple, str] = {}
    for ct in corector_types:
        key = (ct.manufacturer_id, ct.type_dev)
        if key not in ct_model:
            ct_model[key] = ct.model_name
    label_by_id = {lid: _line_label(lid, lname, cname, lumgname)
                   for lid, lname, cname, lumgname in lines_ctx}

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Дані"

    _write_header(ws, [
        "Назва точки обліку", "Серійний номер", "Скорочена назва",
        "Модель з довідника", "0, 1, 2…", "Так / Ні", "Так / Ні",
        "ID лінії (ключ для імпорту)", "Назва лінії (довідково)",
        "Порожньо = від початку", "Година встановлення",
    ])

    row_idx = 2
    for ent in enterprises:
        row_idx += 1
        history = histories.get(ent.id) or []
        # The corrector in force now is the last entry of the history.
        current = history[-1] if history else None
        # Prefer the corrector-type catalog (source of truth); fall back to the
        # legacy mf_dev/type_dev codes for devices that aren't linked yet.
        ct_id = current["corector_type_id"] if current else None
        if ct_id is not None and ct_id in ct_by_id:
            ct = ct_by_id[ct_id]
            model_name = ct.model_name
            mfr = mfr_by_id.get(ct.manufacturer_id)
            mfr_short = mfr.short_name if mfr else ""
        elif current is not None:
            mf_dev = current["mf_dev"]
            mfr_short = mfr_by_mfdev.get(mf_dev, str(mf_dev) if mf_dev is not None else "")
            mfr_id = mfr_id_by_mfdev.get(mf_dev)
            model_name = ct_model.get((mfr_id, current["type_dev"]), "") if mfr_id else ""
        else:
            mfr_short, model_name = "", ""
        eff_line_id = ent.line_id if ent.line_id is not None else ent.dpd_line_id
        line_label = label_by_id.get(eff_line_id, "") if eff_line_id else ""
        ws.cell(row=row_idx, column=1, value=ent.enterprise_name)
        ws.cell(row=row_idx, column=2, value=current["ser_num"] if current else None)
        ws.cell(row=row_idx, column=3, value=mfr_short)
        ws.cell(row=row_idx, column=4, value=model_name)
        ws.cell(row=row_idx, column=5, value=current["ch_num"] if current else None)
        ws.cell(row=row_idx, column=6, value="Так" if ent.active else "Ні")
        ws.cell(row=row_idx, column=7, value="Так" if ent.enabled else "Ні")
        # The line id is written by the shared formula pass; the label drives it.
        ws.cell(row=row_idx, column=_COL_LINE_LABEL, value=line_label)
        if current is not None and current["installed_from"] > EPOCH_INSTALLED_FROM:
            # A point that has always had this corrector exports a blank date —
            # which is exactly what re-importing it should mean.
            ws.cell(row=row_idx, column=_COL_INSTALLED,
                    value=current["installed_from"].strftime("%d.%m.%Y"))
            ws.cell(row=row_idx, column=_COL_HOUR,
                    value=current["installed_from"].hour)
        if len(history) > 1:
            cell = ws.cell(row=row_idx, column=1)
            cell.comment = Comment(
                f"Історія з {len(history)} приладів — тут показано лише "
                f"поточний. Заміни редагуються в адмінці; повторний імпорт "
                f"цього файлу історію не змінює.",
                "HLViewer",
            )

    n_mfrs, n_models, n_lines = _build_reference_sheet(
        wb, manufacturers, corector_types, lines_ctx
    )
    _add_dropdown_validations(ws, n_mfrs, n_models, n_lines)
    _add_line_id_formulas_and_protection(ws, n_lines)

    return wb


def workbook_bytes(wb: openpyxl.Workbook) -> io.BytesIO:
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _same_name(a: str, b: str) -> bool:
    """Do two rows name the same metering point?

    Case and surrounding spaces are typing noise — a workbook edited by hand
    picks them up constantly, and refusing an import over «ГРС-1 » would be
    read as a bug.
    """
    return (a or "").strip().casefold() == (b or "").strip().casefold()


def _parse_bool(val, default=True) -> bool:
    if val is None:
        return default
    return str(val).strip().lower() not in ("ні", "нет", "no", "false", "0", "н")


_DATE_FORMATS = ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d.%m.%y")


def _parse_installed_from(date_cell, hour_cell):
    """(installed_from, error) for the install columns.

    An empty date means "since forever": the point's whole archive belongs to
    this corrector, which is exactly how every row behaved before the history
    existed — that is what keeps older workbooks importing unchanged.

    An empty hour means the start of the commercial day, NOT midnight. With
    00:00 the hourly records from midnight to CONTRACT_HOUR of that date —
    which belong to the PREVIOUS commercial day, and so to whatever stood
    there before — would be handed to the new corrector.
    """
    if date_cell is None or not str(date_cell).strip():
        return EPOCH_INSTALLED_FROM, None

    if isinstance(date_cell, datetime):
        parsed = date_cell
    elif isinstance(date_cell, date):
        parsed = datetime.combine(date_cell, datetime.min.time())
    else:
        raw = str(date_cell).strip().split(" ")[0]
        parsed = None
        for fmt in _DATE_FORMATS:
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        if parsed is None:
            return None, f"некоректна дата встановлення '{date_cell}'"

    if hour_cell is not None and str(hour_cell).strip():
        try:
            hour = int(float(str(hour_cell).strip()))
        except (TypeError, ValueError):
            return None, f"некоректна година встановлення '{hour_cell}'"
        if not 0 <= hour <= 23:
            return None, f"година встановлення поза межами 0–23: '{hour_cell}'"
    elif parsed.hour or parsed.minute:
        # The date cell carried a time of its own and no hour was given.
        hour = parsed.hour
    else:
        hour = backend_settings.get("CONTRACT_HOUR", 7)

    # Hour precision: DPD's hourly records land on the hour, so a replacement
    # cannot be lined up any finer.
    return parsed.replace(hour=hour, minute=0, second=0, microsecond=0), None


async def parse_upload(content: bytes, branch_id: Optional[int]) -> tuple[list[dict], list[str]]:
    """Parse an uploaded workbook into enterprise records.

    Returns (records, row_errors). Raises ExcelParseError when the file is not
    a readable workbook. Rows with unknown manufacturer/model are skipped with
    an error; an unknown line id/name only nulls the line link."""
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
        ws = wb.active
    except Exception as e:
        raise ExcelParseError(f"Не вдалося відкрити файл: {e}")

    # Pre-load lookup tables from DB
    async with async_session_factory() as session:
        manufacturers = await ManufacturerDao(session).get_all()
        corector_types = await CorectorTypeDao(session).get_all()
        all_lines = await LineDao(session).get_all()
        dpd_ids = await _dpd_line_ids(session)
        dpd_lines_ctx = [
            row for row in await _lines_with_context(session) if row[0] in dpd_ids
        ]

    mfr_by_short: dict[str, object] = {m.short_name.strip(): m for m in manufacturers}
    ct_by_mfr_model: dict[tuple, object] = {
        (ct.manufacturer_id, ct.model_name.strip()): ct for ct in corector_types
    }
    line_ids_set: set = {ln.id for ln in all_lines} | dpd_ids
    # name → [line_id, …]; a name maps to >1 id when calculators reuse line names
    line_ids_by_name: dict[str, list] = defaultdict(list)
    for ln in all_lines:
        line_ids_by_name[ln.name.strip().lower()].append(ln.id)
    for lid, lname, _cname, _lumgname in dpd_lines_ctx:
        line_ids_by_name[lname.strip().lower()].append(lid)

    records: list[dict] = []
    errors: list[str] = []

    for row_idx, row in enumerate(ws.iter_rows(min_row=3, values_only=True), start=3):
        if not row or not any(row):
            continue

        row_padded = (list(row) + [None] * len(COLUMNS))[:len(COLUMNS)]
        (enterprise_name, ser_num, mfr_str, model_str, ch_num,
         active_str, enabled_str, line_key, _line_name_info,
         installed_cell, hour_cell) = row_padded

        if not enterprise_name:
            errors.append(f"Рядок {row_idx}: порожня назва — пропущено")
            continue

        # ser_num
        try:
            ser_num_int = int(str(ser_num).replace("-", "").lstrip("0") or "0")
        except (ValueError, TypeError):
            errors.append(f"Рядок {row_idx}: некоректний серійний номер '{ser_num}'")
            continue

        # manufacturer → mf_dev
        mfr_clean = str(mfr_str).strip() if mfr_str else ""
        mfr = mfr_by_short.get(mfr_clean)
        if not mfr:
            errors.append(
                f"Рядок {row_idx}: невідомий виробник '{mfr_clean}'. "
                f"Допустимі: {', '.join(mfr_by_short)}"
            )
            continue

        # model → type_dev
        model_clean = str(model_str).strip() if model_str else ""
        ct = ct_by_mfr_model.get((mfr.id, model_clean))
        if not ct:
            errors.append(
                f"Рядок {row_idx}: модель '{model_clean}' не знайдена для виробника '{mfr_clean}'"
            )
            continue

        # ch_num
        try:
            ch_num_int = int(ch_num)
        except (ValueError, TypeError):
            errors.append(f"Рядок {row_idx}: некоректний канал '{ch_num}'")
            continue

        # line (optional): column "ID лінії". Primary = numeric line ID; fall back
        # to a name match for older files — but reject ambiguous names (a name that
        # belongs to several lines across calculators), telling the user to use the ID.
        # When the id cell is empty (the ID formula was never recalculated by
        # Excel), recover the id from the picked label's trailing "[ID N]".
        if (line_key is None or not str(line_key).strip()) and _line_name_info:
            m = re.search(r"\[ID (\d+)\]\s*$", str(_line_name_info))
            if m:
                line_key = m.group(1)
        line_id = None
        if line_key is not None and str(line_key).strip():
            key = str(line_key).strip()
            if key.replace(".", "", 1).isdigit():            # numeric → line ID
                lid = int(float(key))
                if lid in line_ids_set:
                    line_id = lid
                else:
                    errors.append(f"Рядок {row_idx}: ID лінії {lid} не існує — line_id=null")
            else:                                            # text → name lookup
                ids = line_ids_by_name.get(key.lower(), [])
                if len(ids) == 1:
                    line_id = ids[0]
                elif len(ids) > 1:
                    errors.append(
                        f"Рядок {row_idx}: назва лінії '{key}' неоднозначна "
                        f"({len(ids)} збігів) — вкажіть ID лінії з аркуша 'Довідник'"
                    )
                else:
                    errors.append(f"Рядок {row_idx}: лінія '{key}' не знайдена — line_id=null")

        installed_from, install_error = _parse_installed_from(
            installed_cell, hour_cell
        )
        if install_error:
            errors.append(f"Рядок {row_idx}: {install_error}")
            continue

        # The resolved id may be a physical or a DPD line (shared id space) —
        # route it into the matching column; the other one stays NULL.
        is_dpd = line_id in dpd_ids
        records.append({
            "row": row_idx,
            "enterprise_name": str(enterprise_name).strip(),
            "branch_id": branch_id,
            "ser_num": ser_num_int,
            # Device identity now lives in the corrector-type catalog; store the FK
            # (the resolved CorectorType) instead of the raw mf_dev/type_dev codes.
            "corector_type_id": ct.id,
            "ch_num": ch_num_int,
            "installed_from": installed_from,
            "active": _parse_bool(active_str),
            "enabled": _parse_bool(enabled_str),
            "line_id": None if is_dpd else line_id,
            "dpd_line_id": line_id if is_dpd else None,
        })

    return records, errors


async def upsert_enterprises(records: list[dict]) -> tuple[list[int], list[str]]:
    """Write parsed rows into points and their device history.

    The point is found BY ITS DEVICE, through the history — the same key the
    old ON CONFLICT (uq_enterprise_device_ct) used, only now one indirection
    deeper. So "export, edit, import back" keeps working, and a file is still
    matched without needing an id column nobody has when starting from zero.

    A row never rewrites history it does not describe:
      - device known → the point's fields and THAT entry's install moment are
        updated, other entries are left alone, so a replacement entered in the
        admin panel survives a re-import of an older file. A blank install
        date is the exception: it cannot erase a date already recorded;
      - device already claimed by an earlier row of the SAME file → skipped:
        one corrector cannot stand on two points, and the second row would
        rename the point the first one just updated;
      - device known but the row names a different point → it goes through as
        a rename, with a warning naming the old point: from a single row a
        deliberate rename and a mistyped serial are the same data;
      - device unknown but the branch already has a point with this name → the
        row is skipped with an explanation. Silently creating a second point
        would split the same consumer's archive in two;
      - nothing matches → a new point with a single history entry.

    Returns (affected ids, warnings).
    """
    from sqlalchemy import func

    ids: list[int] = []
    warnings: list[str] = []
    # device id → the row that took it, for the "two rows, one corrector" check.
    claimed_by: dict[int, dict] = {}

    async with async_session_factory() as session:
        dao = EnterpriseDao(session)
        for rec in records:
            row_no = rec.get("row")
            device = await dao.find_device(
                rec["ser_num"], rec["corector_type_id"], rec["ch_num"]
            )
            entry = None
            if device is not None:
                entry = (await session.execute(
                    select(EnterpriseDevice)
                    .where(EnterpriseDevice.device_id == device.id)
                    .order_by(EnterpriseDevice.installed_from.desc())
                    .limit(1)
                )).scalars().first()

            fields = {k: rec[k] for k in (
                "enterprise_name", "branch_id", "line_id", "dpd_line_id",
                "active", "enabled",
            )}

            # One corrector cannot stand on two points at once, so the second
            # row to claim it is a mistake — and the destructive one. A whole
            # export re-imported with a serial mistyped into another row would
            # otherwise update the right point first and then rename it to the
            # other row's name, leaving the first consumer gone from the table
            # with the import reporting success.
            if device is not None and device.id in claimed_by:
                first = claimed_by[device.id]
                warnings.append(
                    f"Рядок {row_no}: прилад №{rec['ser_num']} вже вказаний у "
                    f"рядку {first['row']} («{first['name']}»). Той самий "
                    f"прилад не може стояти на двох точках — рядок пропущено"
                )
                continue

            if entry is not None:
                ent = await dao.get_by_id(entry.enterprise_id)
                # Renaming a point by editing the name cell is a supported
                # edit, and a serial typed into a brand-new row is a mistake —
                # from one row the two are the same data. It goes through, and
                # says so: the old name is the only trace the operator has
                # that a point they did not mean to touch has just changed.
                if not _same_name(ent.enterprise_name, rec["enterprise_name"]):
                    warnings.append(
                        f"Рядок {row_no}: прилад №{rec['ser_num']} стояв на "
                        f"точці «{ent.enterprise_name}» — її перейменовано на "
                        f"«{rec['enterprise_name']}». Якщо це не те, чого ви "
                        f"хотіли, перевірте серійний номер"
                    )
                for key, value in fields.items():
                    setattr(ent, key, value)
                # A blank date means "since forever", which is right for a
                # point that never had a replacement and destructive for one
                # that did: it drags this corrector's window back over its
                # predecessor's. An export of a point installed in March
                # carries that date, so a blank cell here means the date was
                # cleared — never that it was unknown.
                if (rec["installed_from"] == EPOCH_INSTALLED_FROM
                        and entry.installed_from > EPOCH_INSTALLED_FROM):
                    warnings.append(
                        f"Рядок {row_no}: порожня дата встановлення не стирає "
                        f"наявну ({entry.installed_from:%d.%m.%Y %H:%M}) — "
                        f"дату залишено без змін"
                    )
                else:
                    entry.installed_from = rec["installed_from"]
                claimed_by[device.id] = {"row": row_no, "name": ent.enterprise_name}
                ids.append(ent.id)
                continue

            # No such device anywhere. If the branch already knows a point by
            # this name, the row is describing a corrector swap — and a swap
            # needs a date and a decision about the old device, which only the
            # admin panel can express.
            name = rec["enterprise_name"]
            existing = (await session.execute(
                select(Enterprise)
                .where(func.lower(Enterprise.enterprise_name) == name.lower())
                .where(Enterprise.branch_id == rec["branch_id"])
            )).scalars().first()
            if existing is not None:
                warnings.append(
                    f"Рядок {row_no}: прилад №{rec['ser_num']} не збігається з "
                    f"жодним приладом точки «{name}» — додайте заміну з датою "
                    f"в адмінці. Рядок пропущено"
                )
                continue

            ent = Enterprise(**fields)
            session.add(ent)
            await session.flush()
            device = await dao.get_or_create_device(
                rec["ser_num"], rec["corector_type_id"], rec["ch_num"]
            )
            session.add(EnterpriseDevice(
                enterprise_id=ent.id,
                device_id=device.id,
                installed_from=rec["installed_from"],
            ))
            await session.flush()
            claimed_by[device.id] = {"row": row_no, "name": ent.enterprise_name}
            ids.append(ent.id)

        await session.commit()
    return ids, warnings
