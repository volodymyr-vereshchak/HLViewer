"""Which branch a modem poll card belongs to, and who may touch it.

A user limited to certain branches may poll, cancel, watch and read journals
only for the sites of those branches. The callers turn a refusal into a 404;
`branch_ids=None` means "no restriction" and costs no query.

A card names exactly one target, and the branch comes from that target:

  * an enterprise or a DPD line: its own branch;
  * a corrector: the branch of the metering point whose installation window
    covers the moment asked about. Now, for polling. For a journal, the moment
    it was written: a corrector that moved to another branch takes its future
    calls with it, but not the account of a call made where it stood before.

A card with no branch, or with any branch outside the permitted ones, is
hidden from a restricted user.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.dpd_line_model import DpdLine
from backend.db.models.enterprise_model import Enterprise, EnterpriseDevice
from backend.db.models.polling_model import PollDevice
from backend.services import device_history
from backend.services.enterprise_mappings import _query_assignments_db


async def branches_of_cards(
    session: AsyncSession, cards: Sequence[PollDevice],
    at: Optional[datetime] = None,
) -> Dict[int, Set[Optional[int]]]:
    """Card id -> the branches it belongs to at `at` (now by default).

    Empty when the target stands nowhere; None inside the set is a target
    that has no branch.
    """
    at = at or datetime.now()
    enterprise_ids = {c.enterprise_id for c in cards if c.enterprise_id is not None}
    line_ids = {c.dpd_line_id for c in cards if c.dpd_line_id is not None}
    device_ids = {c.dpd_device_id for c in cards if c.dpd_device_id is not None}

    by_enterprise: Dict[int, Optional[int]] = {}
    if enterprise_ids:
        by_enterprise = dict((await session.execute(
            select(Enterprise.id, Enterprise.branch_id)
            .where(Enterprise.id.in_(enterprise_ids))
        )).all())

    by_line: Dict[int, Optional[int]] = {}
    if line_ids:
        by_line = dict((await session.execute(
            select(DpdLine.id, DpdLine.branch_id).where(DpdLine.id.in_(line_ids))
        )).all())

    by_device: Dict[int, Set[Optional[int]]] = {}
    if device_ids:
        # The whole history of every point these correctors served: a window
        # ends where the next corrector of the same point begins.
        points = select(EnterpriseDevice.enterprise_id).where(
            EnterpriseDevice.device_id.in_(device_ids))
        for entry in await _query_assignments_db(
            session, Enterprise.id.in_(points),
            include_inactive=True, addressable_only=False,
        ):
            if device_history.covers(entry["win_from"], entry["win_to"], at):
                by_device.setdefault(entry["device_id"], set()).add(entry["branch_id"])

    found: Dict[int, Set[Optional[int]]] = {}
    for card in cards:
        if card.enterprise_id is not None:
            found[card.id] = {by_enterprise.get(card.enterprise_id)}
        elif card.dpd_line_id is not None:
            found[card.id] = {by_line.get(card.dpd_line_id)}
        else:
            found[card.id] = by_device.get(card.dpd_device_id, set())
    return found


async def permitted_cards(
    session: AsyncSession, cards: Sequence[PollDevice],
    branch_ids: Optional[List[int]], at: Optional[datetime] = None,
) -> Set[int]:
    """Ids of the cards the user may see."""
    if branch_ids is None:
        return {card.id for card in cards}
    allowed = set(branch_ids)
    branches = await branches_of_cards(session, cards, at)
    return {card_id for card_id, of in branches.items() if of and of <= allowed}


async def journal_permitted(
    session: AsyncSession, card: PollDevice,
    branch_ids: Optional[List[int]], path: Path,
) -> bool:
    """May the user read this card's journal file? Judged at the moment the
    file was written; with no file, as things stand now."""
    if branch_ids is None:
        return True
    try:
        written = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        written = None
    return card.id in await permitted_cards(session, [card], branch_ids, written)


async def enterprise_permitted(
    session: AsyncSession, enterprise_id: int, branch_ids: Optional[List[int]],
) -> bool:
    if branch_ids is None:
        return True
    branch_id = (await session.execute(
        select(Enterprise.branch_id).where(Enterprise.id == enterprise_id)
    )).scalar_one_or_none()
    return branch_id is not None and branch_id in branch_ids
