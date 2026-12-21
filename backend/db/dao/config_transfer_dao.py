"""Uid aliases and snapshots of a branch's configuration.

Nothing here commits: the import these belong to owns the transaction, and its
aliases and snapshot must stand or fall with it.
"""
from typing import Iterable, Mapping, Optional
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.config_transfer_model import (
    BranchConfigSnapshot,
    BranchConfigSnapshotInfo,
    ConfigUidAlias,
)

# Four bind parameters a row, and asyncpg takes at most 32767 in one statement.
ALIASES_PER_INSERT = 5000


class ConfigTransferDao:
    def __init__(self, session: AsyncSession):
        self.session = session

    # ── aliases ─────────────────────────────────────────────────────────────

    async def aliases(self, entity_types: Iterable[str]) -> dict[tuple[str, UUID], UUID]:
        """(entity type, foreign uid) → local uid. The local row may be gone by
        now; such an entry is to be ignored."""
        rows = await self.session.execute(
            select(ConfigUidAlias.entity_type, ConfigUidAlias.uid, ConfigUidAlias.local_uid)
            .where(ConfigUidAlias.entity_type.in_(list(entity_types)))
        )
        return {(kind, uid): local_uid for kind, uid, local_uid in rows}

    async def upsert_aliases(self, aliases: Mapping[tuple[str, UUID], UUID]) -> None:
        """Remember each (entity type, foreign uid) → local uid; one already
        known is pointed at the new local row."""
        # Sorted, so that two imports at once lock the rows in the same order.
        rows = [
            {"entity_type": kind, "uid": uid, "local_uid": local_uid}
            for (kind, uid), local_uid in sorted(aliases.items())
        ]
        for i in range(0, len(rows), ALIASES_PER_INSERT):
            stmt = insert(ConfigUidAlias).values(rows[i:i + ALIASES_PER_INSERT])
            await self.session.execute(stmt.on_conflict_do_update(
                constraint="uq_config_uid_alias_type_uid",
                set_={"local_uid": stmt.excluded.local_uid},
            ))

    # ── snapshots ───────────────────────────────────────────────────────────

    async def add_snapshot(
        self,
        branch_id: int,
        bundle: dict,
        bundle_version: int,
        created_by: str,
        reason: str,
    ) -> int:
        """Store a snapshot and return its id."""
        snapshot = BranchConfigSnapshot(
            branch_id=branch_id, bundle=bundle, bundle_version=bundle_version,
            created_by=created_by, reason=reason,
        )
        self.session.add(snapshot)
        try:
            await self.session.flush()
        except StatementError as e:
            # The message would quote the parameters, passwords included.
            e.hide_parameters = True
            raise
        return snapshot.id

    async def snapshots(self, branch_id: int) -> list[BranchConfigSnapshotInfo]:
        """The branch's snapshots, newest first, without the bundles."""
        # By id, not created_at: local time runs through one hour twice a year.
        rows = await self.session.execute(
            select(*(getattr(BranchConfigSnapshot, name)
                     for name in BranchConfigSnapshotInfo.model_fields))
            .where(BranchConfigSnapshot.branch_id == branch_id)
            .order_by(BranchConfigSnapshot.id.desc())
        )
        return [BranchConfigSnapshotInfo(**row) for row in rows.mappings()]

    async def snapshot(self, snapshot_id: int) -> Optional[BranchConfigSnapshot]:
        """One snapshot, bundle included."""
        return await self.session.get(BranchConfigSnapshot, snapshot_id)

    async def prune_snapshots(self, branch_id: int, keep: int) -> int:
        """Delete all but the newest `keep` of the branch; returns how many."""
        if keep < 0:
            raise ValueError(f"keep must not be negative, got {keep}")
        old = (
            select(BranchConfigSnapshot.id)
            .where(BranchConfigSnapshot.branch_id == branch_id)
            .order_by(BranchConfigSnapshot.id.desc())
            .offset(keep)
        )
        result = await self.session.execute(
            delete(BranchConfigSnapshot)
            .where(BranchConfigSnapshot.id.in_(old))
            .execution_options(synchronize_session=False)
        )
        return result.rowcount
