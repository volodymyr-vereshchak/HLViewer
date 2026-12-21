"""The report of an import: what it did, or, for a preview, would do."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


class BundleError(ValueError):
    """The uploaded file is not a branch bundle we can read."""


class MalformedBundle(BundleError):
    """It is one, but a value in it cannot be what it stands for."""


@dataclass
class BranchImportReport:
    """`errors` and blocking `conflicts` are the gate: with either, nothing is
    applied. The counts are per table; the lists beside them name the rows.
    """

    branch_name: str = ""
    # "chosen" — the administrator picked the target; the rest is what the file
    # itself matched: by transfer id, by name, or nothing (a new branch).
    matched_by: str = "new"  # "chosen" | "uid" | "name" | "new" | "snapshot"
    # The branch the bundle lands on, so the screen can preselect it. None = new.
    branch_id: Optional[int] = None
    dry_run: bool = True
    mode: str = "update"  # "update" | "restore" | "undo"
    created: dict[str, int] = field(default_factory=dict)
    updated: dict[str, int] = field(default_factory=dict)
    removed: dict[str, int] = field(default_factory=dict)
    # {table: {how: rows}} — by what the rows of the file were recognised.
    matched: dict[str, dict[str, int]] = field(default_factory=dict)
    # [{entity, id, label, matched_by, fields: [{field, old, new, secret}]}]
    changes: list[dict] = field(default_factory=list)
    # [{entity, label}]; the children of a created row are only counted.
    created_rows: list[dict] = field(default_factory=list)
    removed_rows: list[dict] = field(default_factory=list)
    local_only: dict[str, list[str]] = field(default_factory=dict)
    # [{key, entity, label, reason, message, blocking, can_create, can_confirm,
    #   candidates}]
    conflicts: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # ЛУМГ from the file with no counterpart here, and ЛУМГ here with none in
    # the file: shown side by side because one may be the other renamed.
    new_lumgs: list[str] = field(default_factory=list)
    unmatched_lumgs: list[dict] = field(default_factory=list)
    # The snapshot to return to. None for a preview and for a created branch.
    snapshot_id: Optional[int] = None
    # Of the file, the choices, the state they were compared with and the
    # outcome; sent back with the apply. None: there is nothing to apply.
    fingerprint: Optional[str] = None
    # What ДПД will be asked for once this is applied: {correctors,
    # without_archive, since, lines, lines_without_archive, lines_since}, dates
    # as ISO or None. None: nothing will be.
    dpd_requests: Optional[dict[str, Any]] = None
    # Settings the file carries for information only.
    notes: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors and not any(c["blocking"] for c in self.conflicts)

    def leftover(self, table: str, name: str) -> None:
        self.local_only.setdefault(table, []).append(name)

    def conflict(
        self, key: str, entity: str, label: str, reason: str, message: str,
        candidates: list[dict], *, can_create: bool = True, blocking: bool = True,
        can_confirm: bool = False,
    ) -> None:
        self.conflicts.append({
            "key": key, "entity": entity, "label": label, "reason": reason,
            "message": message, "blocking": blocking, "can_create": can_create,
            "can_confirm": can_confirm, "candidates": candidates,
        })

    def clear_writes(self) -> None:
        """A refused import did nothing, so it must not claim anything."""
        for name in ("created", "updated", "removed", "local_only"):
            setattr(self, name, {})
        for name in ("changes", "created_rows", "removed_rows"):
            setattr(self, name, [])
        self.dpd_requests = None
