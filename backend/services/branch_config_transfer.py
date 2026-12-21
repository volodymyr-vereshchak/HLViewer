"""Carrying one branch's configuration between installations, and back.

Each branch runs its own HLViewer and configures it by hand: ЛУМГ, calculators,
lines and their flags, rings, routes, DPD lines, enterprises with their
corrector histories, the modem cards. For a real branch that is thousands of
rows. This module dumps them to a JSON bundle, merges a bundle into a database,
and undoes such a merge. Archives, users, poll results and agents never travel.

Four rules shape it (the parts are in services/config_transfer/):

1. **No local ids travel.** A row is identified by its `export_uid`. Uids are
   minted per server, so the first transfer matches by natural keys and adopts
   the uids of the file; from then on a rename is only a rename.

2. **No guessing.** What could be two rows, or is one row by its name and
   another by its correctors, is a conflict for the administrator. The decision
   is remembered with the uid.

3. **Import never destroys.** Rows that only exist here are listed. `restore`
   also makes histories and members exactly as in the file, but not where that
   would take an archive out of sight (config_transfer/removal.py).

4. **Every import can be undone.** The branch is snapshotted first, in the same
   transaction.

Nothing here commits. The caller owns the transaction, which is also how the
dry run works: the import writes for real, reports exactly what happened, and
the endpoint rolls back.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from backend.db.dao.config_transfer_dao import ConfigTransferDao
from backend.db.models.config_transfer_model import CONFIG_UID_ENTITY_TYPES
from backend.db.models.gas_volume_calc_type_model import GasVolumeCalcType
from backend.db.models.grmu_branch_model import GrmuBranch
from backend.services.config_transfer import bundle as bundles
from backend.services.config_transfer.bundle import (
    BUNDLE_VERSION, BranchNotFound, Bundle, export_branch, scalars,
)
from backend.services.config_transfer.catalog import Catalog
from backend.services.config_transfer.matching import Local, Matcher
from backend.services.config_transfer.removal import RowsBusy
from backend.services.config_transfer.report import (
    BranchImportReport, BundleError, MalformedBundle,
)
from backend.services.config_transfer.writing import Writer

__all__ = [
    "BranchImportReport", "BranchNotFound", "ImportBusy", "MalformedBundle",
    "PreviewOutdated", "RowsBusy", "SnapshotNotFound", "MODES", "apply_snapshot",
    "export_branch", "import_branch",
]

MODES = ("update", "restore")
KEEP_SNAPSHOTS = 10
#: Key of the advisory lock that lets one import run at a time, previews
#: included: a preview writes for real until it is rolled back.
_IMPORT_LOCK = 7140232
#: For one wait in the middle of the writes. The rows a loader may hold are
#: taken before them (config_transfer/removal.py: take), so what is left is a
#: screen saving a row.
_ROW_LOCK_TIMEOUT = "5s"


class ImportBusy(RuntimeError):
    """Another import is running."""


class PreviewOutdated(RuntimeError):
    """The apply would not do what its preview showed."""


class SnapshotNotFound(LookupError):
    """No such snapshot of this branch."""


async def _lock(session: AsyncSession) -> None:
    taken = (await session.execute(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _IMPORT_LOCK})).scalar()
    if not taken:
        raise ImportBusy
    await session.execute(text(f"SET LOCAL lock_timeout = '{_ROW_LOCK_TIMEOUT}'"))


#: What of the report the fingerprint covers. Not the warnings: the announced
#: ДПД requests change whenever an archive grows.
_OUTCOME = ("created", "updated", "removed", "changes", "created_rows", "removed_rows",
            "local_only", "conflicts")


def _ordered(value: Any) -> Any:
    """The database gives rows in no particular order."""
    if isinstance(value, dict):
        return {k: _ordered(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((_ordered(v) for v in value),
                      key=lambda v: json.dumps(v, sort_keys=True, default=str))
    return value


def _seal(
    report: BranchImportReport, source: Any, choices: dict, state: Optional[dict],
    expected: Optional[str],
) -> None:
    """Put the fingerprint of the file, the choices, the state and the outcome
    into the report. An apply that expects another one is refused, before the
    caller commits."""
    if report.ok:
        state = {k: v for k, v in (state or {}).items() if k != "exported_at"}
        outcome = {name: _ordered(getattr(report, name)) for name in _OUTCOME}
        report.fingerprint = hashlib.sha256(json.dumps(
            [source, choices, state, outcome], sort_keys=True, default=str,
        ).encode("utf-8")).hexdigest()
    if expected and not report.dry_run and report.fingerprint != expected:
        raise PreviewOutdated


# ─── Import ───────────────────────────────────────────────────────────────────


async def import_branch(
    session: AsyncSession,
    bundle: Any,
    dry_run: bool = True,
    *,
    target_branch_id: Optional[int] = None,
    create_new: bool = False,
    lumg_map: Optional[dict[str, int]] = None,
    mode: str = "update",
    decisions: Optional[dict[str, dict]] = None,
    user: str = "",
    fingerprint: Optional[str] = None,
) -> BranchImportReport:
    """Merge a bundle into this database.

    Writes through `session` but never commits: the caller commits when the
    report is `ok` and rolls back otherwise, or after a dry run. That is what
    makes the preview exact.

    `target_branch_id` / `create_new` / `lumg_map` / `decisions` are the
    administrator's answers to what the file cannot know: which rows here this
    configuration IS. `decisions` maps the key of a conflict to {"use": id},
    {"create": true} or {"confirm": true}.

    `fingerprint` is the one of the preview the administrator looked at. When
    given, an apply that would do anything else raises PreviewOutdated.
    """
    await _lock(session)
    report = BranchImportReport(dry_run=dry_run, mode=mode)
    decisions = dict(decisions or {})
    choices = {"target": target_branch_id, "new": create_new, "mode": mode,
               "lumg_map": lumg_map or {}, "decisions": decisions}
    before = None
    try:
        parsed = bundles.read(bundle, report.errors)
        report.branch_name = parsed.branch["name"]
        report.notes = bundle.get("notes") or {}

        choice = decisions.get(_branch_key(parsed)) or {}
        if "use" in choice or "create" in choice:      # the later answer
            target_branch_id, create_new = choice.get("use"), bool(choice.get("create"))
        target, namesake = await _resolve_target(
            session, parsed, target_branch_id, create_new, report)
        report.branch_id = target.id if target is not None else None

        if target is not None:
            before = await export_branch(session, target.id, snapshot=True)
        aliases = await ConfigTransferDao(session).aliases(CONFIG_UID_ENTITY_TYPES)
        writer = Writer(session, report, aliases, restore=mode == "restore",
                        decisions=decisions)
        matcher, types = await _match(
            session, parsed, target, writer, report, decisions, lumg_map)
        if namesake is not None:
            await _part_from(session, parsed, namesake, writer, report)
        if matcher is not None and report.ok:
            branch = await writer.write(parsed, matcher, target, types)
            report.branch_id = branch.id
            effects = await writer.finish()
        if not report.ok:
            report.clear_writes()
        elif before is None:
            report.warnings.append(
                "Філію створено цим імпортом: попереднього стану, до якого можна "
                "повернутися, немає.")
        else:
            await _snapshot(
                session, report, before, effects, user,
                f"Перед імпортом файлу «{report.branch_name}» від "
                f"{bundle.get('exported_at') or '—'} "
                f"({'відновлення' if mode == 'restore' else 'оновлення'})")
    except MalformedBundle:
        raise
    except BundleError as exc:
        report.errors.append(str(exc))
        report.clear_writes()
    _seal(report, bundle, choices, before, fingerprint)
    return report


def _branch_key(parsed: Bundle) -> str:
    return f"grmu_branch:{parsed.uid or bundles.digest(parsed.branch['name'])}"


async def _match(
    session: AsyncSession, parsed: Bundle, target: Optional[GrmuBranch],
    writer: Writer, report: BranchImportReport, decisions: dict,
    lumg_map: Optional[dict] = None,
) -> tuple[Optional[Matcher], dict[int, int]]:
    """Everything that can be refused is refused here, before a write to the
    branch. Catalogue entries are created on the way, because the correctors
    are compared by them. No matcher: refused already."""
    types = {t.type_id: t.id for t in await scalars(session, select(GasVolumeCalcType))}
    for calc in parsed.items["gas_volume_calc"]:
        code = calc.raw.get("type_id")
        if code is not None and bundles.as_int(code) not in types:
            report.errors.append(
                f"Обчислювач «{calc.name}» (ЛУМГ «{calc.parent.name}»): типу з кодом "
                f"{code} немає в довіднику цього сервера. Додайте тип із цим кодом у вкладці "
                "«Типи обчислювачів» або перенесіть FLOWTYPE.json і завантажте його у вкладці "
                "«Типи подій» кнопкою «Завантажити з JSON».")
    await Catalog(session, parsed, report, writer, decisions).resolve()
    if not report.ok:
        return None, types

    matcher = Matcher(
        parsed, await Local.load(session, target.id if target else None),
        writer.aliases, report, decisions=decisions, lumg_map=lumg_map,
        undo=writer.undo, made_by_import=writer.made)
    matcher.run()
    key = _branch_key(parsed)
    if report.matched_by in ("uid", "chosen") and not (
        (decisions.get(key) or {}).get("use") == target.id
    ) and matcher.looks_like_another_branch(
        # A choice by hand is checked against whatever the branch has.
        **({"enough": 1} if report.matched_by == "chosen" else {})
    ):
        # The rest would be a list of everything in it; one question is enough.
        report.conflicts.clear()
        report.conflict(
            key, "grmu_branch", report.branch_name, "branch_mismatch",
            (f"Ідентифікатор філії з файлу має «{target.name}», але майже нічого в ній не "
             "збігається з файлом. Схоже, цю базу скопійовано для іншої філії."
             if report.matched_by == "uid" else
             f"Обрано філію «{target.name}», але майже нічого в ній не збігається з файлом.")
            + " Це справді та сама філія?",
            [{"id": target.id, "label": target.name, "matched_by": "uid", "details": ""}])
    return matcher, types


async def _part_from(
    session: AsyncSession, parsed: Bundle, namesake: GrmuBranch,
    writer: Writer, report: BranchImportReport,
) -> None:
    """A new branch was asked for while another one holds its uid. Right for a
    database copied for another branch, wrong for the branch itself."""
    probe = Matcher(parsed, await Local.load(session, namesake.id), writer.aliases,
                    BranchImportReport())
    if report.ok:
        probe.run()
        if probe.looks_like_another_branch():
            namesake.export_uid = uuid.uuid4()
            await session.flush()
            report.warnings.append(
                f"Філія «{namesake.name}» мала ідентифікатор філії з файлу — їй видано "
                "новий.")
            return
    report.errors.append(
        f"Цей файл вже переносився у філію «{namesake.name}» — створення другої "
        "копії дало б дві філії з одним ідентифікатором перенесення.")


async def _resolve_target(
    session: AsyncSession, parsed: Bundle, target_branch_id: Optional[int],
    create_new: bool, report: BranchImportReport,
) -> tuple[Optional[GrmuBranch], Optional[GrmuBranch]]:
    """Which branch row this bundle lands on (None = a new one), and, when a new
    one was asked for, the branch that already holds its uid.

    An explicit choice wins over anything the file says about itself; the
    automatic path stays for the ordinary repeat transfer.
    """
    name, uid = parsed.branch["name"], parsed.uid
    by_uid = None
    if uid is not None:
        by_uid = (await session.execute(
            select(GrmuBranch).where(GrmuBranch.export_uid == uid))).scalars().first()
    by_name = (await session.execute(
        select(GrmuBranch).where(GrmuBranch.name == name))).scalars().first()

    if target_branch_id is not None and create_new:
        report.errors.append("Обрано і наявну філію, і створення нової — оберіть щось одне.")
        return None, None

    if target_branch_id is not None:
        report.matched_by = "chosen"
        chosen = await session.get(GrmuBranch, target_branch_id)
        if chosen is None:
            report.errors.append(f"Обраної філії (id={target_branch_id}) не існує.")
            return None, None
        # Two branches sharing one transfer id would make every later import
        # ambiguous.
        if by_uid is not None and by_uid.id != chosen.id:
            report.errors.append(
                f"Цей файл вже переносився у філію «{by_uid.name}». Оберіть її або "
                "створіть нову.")
        if by_name is not None and by_name.id != chosen.id:
            report.errors.append(
                f"Назву «{name}» вже носить філія «{by_name.name}» (id={by_name.id}) — "
                "обрану філію не можна на неї перейменувати.")
        if chosen.name != name:
            report.warnings.append(f"Філію «{chosen.name}» буде перейменовано на «{name}».")
        return chosen, None

    if create_new:
        report.matched_by = "new"
        if by_name is not None:
            report.errors.append(
                f"Філія з назвою «{name}» вже існує — оберіть її або перейменуйте.")
        return None, by_uid

    if by_uid is not None:
        report.matched_by = "uid"
        if by_name is not None and by_name.id != by_uid.id:
            report.errors.append(
                f"Назву «{name}» вже носить інша філія (id={by_name.id}), "
                f"а цей файл належить філії «{by_uid.name}». Перейменуйте одну з них.")
        if by_uid.name != name:
            report.warnings.append(f"Філію «{by_uid.name}» буде перейменовано на «{name}».")
        return by_uid, None

    if by_name is not None:
        report.matched_by = "name"
        report.warnings.append(
            f"Філію знайдено за назвою «{by_name.name}» — її дані буде оновлено, "
            "а ідентифікатор перенесення взято з файлу. Якщо це не та філія, "
            "оберіть іншу зі списку.")
        return by_name, None

    report.matched_by = "new"
    return None, None


# ─── Undo ─────────────────────────────────────────────────────────────────────


async def _snapshot(
    session: AsyncSession, report: BranchImportReport, before: dict, effects: dict,
    user: str, reason: str,
) -> None:
    """Keep the state the import started from, with what the import created:
    undo has to tell those rows from the ones entered by hand since."""
    dao = ConfigTransferDao(session)
    snapshot_id = await dao.add_snapshot(
        report.branch_id, {**before, "effects": effects}, BUNDLE_VERSION, user, reason)
    await dao.prune_snapshots(report.branch_id, KEEP_SNAPSHOTS)
    if not report.dry_run:
        report.snapshot_id = snapshot_id


async def apply_snapshot(
    session: AsyncSession,
    branch_id: int,
    snapshot_id: int,
    dry_run: bool = True,
    *,
    decisions: Optional[dict[str, dict]] = None,
    user: str = "",
    fingerprint: Optional[str] = None,
) -> BranchImportReport:
    """Put the branch back as the snapshot has it: names, flags, paths,
    passwords, uids, histories and members.

    Rows the imports since then created are removed when nothing but their own
    parts refers to them, and listed otherwise; rows entered by hand stay.
    Undoable like any import.
    """
    await _lock(session)
    dao = ConfigTransferDao(session)
    snapshot = await dao.snapshot(snapshot_id)
    if snapshot is None or snapshot.branch_id != branch_id:
        raise SnapshotNotFound(f"snapshot {snapshot_id} of branch {branch_id}")
    branch = await session.get(GrmuBranch, branch_id)
    report = BranchImportReport(
        dry_run=dry_run, mode="undo", matched_by="snapshot", branch_id=branch_id,
        branch_name=snapshot.bundle["branch"]["name"])

    made: dict[str, set[int]] = defaultdict(set)
    parts: dict[str, set[tuple]] = defaultdict(set)
    effects = []
    for info in await dao.snapshots(branch_id):          # newest first
        if info.id < snapshot_id:
            continue
        later = (await dao.snapshot(info.id)).bundle.get("effects") or {}
        effects.append(later)
        for table, ids in (later.get("created") or {}).items():
            made[table].update(ids)
        for table, keys in (later.get("parts") or {}).items():
            parts[table].update(map(tuple, keys))
    before = None
    try:
        parsed = bundles.read(snapshot.bundle, report.errors)
        before = await export_branch(session, branch_id, snapshot=True)
        aliases = await dao.aliases(CONFIG_UID_ENTITY_TYPES)
        writer = Writer(session, report, aliases, undo=True, decisions=decisions,
                        made_by_import=made, made_parts=parts, known_clashes=[
                            tuple(key) for key in effects[-1].get("clashes") or []])
        matcher, types = await _match(
            session, parsed, branch, writer, report, decisions or {})
        if matcher is not None and report.ok:
            writer.revert_aliases(effects)
            await writer.write(parsed, matcher, branch, types)
            done = await writer.finish()
        if not report.ok:
            report.clear_writes()
        else:
            await _snapshot(
                session, report, before, done, user,
                f"Перед поверненням до стану від {snapshot.created_at:%d.%m.%Y %H:%M}")
    except BundleError as exc:
        report.errors.append(str(exc))
        report.clear_writes()
    _seal(report, snapshot_id, {"decisions": decisions or {}}, before, fingerprint)
    return report
