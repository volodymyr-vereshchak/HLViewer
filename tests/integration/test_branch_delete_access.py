"""Deleting a branch must not widen anybody's access: an empty access list
means "every branch", so a branch that is somebody's only one stays."""

import asyncio

import pytest
from sqlalchemy import select, text

from backend.db.dao.app_user_dao import AppUserDao
from backend.db.engine import async_session_factory
from backend.db.models.app_user_model import AppUser, AppUserBranchAccess
from backend.db.models.grmu_branch_model import GrmuBranch


async def _user(username: str, *branches: int, **fields) -> int:
    async with async_session_factory() as session:
        user = AppUser(**{"username": username, "role": "viewer", "active": True, **fields})
        session.add(user)
        await session.flush()
        for branch_id in branches:
            session.add(AppUserBranchAccess(user_id=user.id, branch_id=branch_id))
        await session.commit()
        return user.id


async def _access(user_id: int) -> list[int]:
    async with async_session_factory() as session:
        return sorted(await AppUserDao(session).branch_ids(user_id))


async def _exists(branch_id: int) -> bool:
    async with async_session_factory() as session:
        return await session.get(GrmuBranch, branch_id) is not None


async def _wait_blocked(*tasks: asyncio.Task) -> None:
    """Return once as many backends as there are tasks wait for a lock."""
    for _ in range(500):
        assert not any(t.done() for t in tasks), "a deletion did not wait"
        async with async_session_factory() as session:
            waiting = await session.scalar(text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"))
        if waiting >= len(tasks):
            return
        await asyncio.sleep(0.02)
    pytest.fail("the deletions never waited for a lock")


class TestRefusal:
    async def test_names_the_user_and_changes_nothing(self, admin_client, seed_two_branches):
        b1 = seed_two_branches["branch1"]
        user = await _user("ivan", b1, display_name="Іван Петренко")
        resp = await admin_client.delete(f"/grmu_branch/{b1}")
        assert resp.status_code == 409
        assert resp.json()["detail"] == (
            "Не можна видалити філію «Філія 1»: це єдина дозволена філія для "
            "користувачів: ivan (Іван Петренко). Без неї вони отримали б доступ "
            "до всіх філій. Спершу змініть їм доступ у розділі «Користувачі»."
        )
        assert await _exists(b1)
        assert await _access(user) == [b1]

    @pytest.mark.parametrize("fields", [{"active": False}, {"role": "admin"}])
    async def test_inactive_and_admin_accounts_count(
        self, admin_client, seed_two_branches, fields
    ):
        b1 = seed_two_branches["branch1"]
        await _user("petro", b1, **fields)
        resp = await admin_client.delete(f"/grmu_branch/{b1}")
        assert resp.status_code == 409
        assert "користувачів: petro." in resp.json()["detail"]

    async def test_many_users_are_summed_up(self, admin_client, seed_two_branches):
        b1, b2 = seed_two_branches["branch1"], seed_two_branches["branch2"]
        for n in range(7):
            # A display name repeating the login is not said twice.
            await _user(f"user{n}", b1, display_name=f"user{n}")
        await _user("user_both", b1, b2)
        detail = (await admin_client.delete(f"/grmu_branch/{b1}")).json()["detail"]
        assert "користувачів: user0, user1, user2, user3, user4 та інші (усього 7)." in detail


class TestAllowed:
    async def test_unused_branch(self, admin_client, seed_two_branches):
        b1, b2 = seed_two_branches["branch1"], seed_two_branches["branch2"]
        other = await _user("olha", b2)
        free = await _user("free")
        assert (await admin_client.delete(f"/grmu_branch/{b1}")).status_code == 204
        assert not await _exists(b1)
        assert await _access(other) == [b2]
        assert await _access(free) == []

    async def test_missing_branch(self, admin_client):
        assert (await admin_client.delete("/grmu_branch/9999")).status_code == 404

    async def test_after_the_access_is_changed(self, admin_client, seed_two_branches):
        b1, b2 = seed_two_branches["branch1"], seed_two_branches["branch2"]
        user = await _user("ivan", b1)
        assert (await admin_client.delete(f"/grmu_branch/{b1}")).status_code == 409
        resp = await admin_client.patch(f"/auth/users/{user}", json={"branch_ids": [b2]})
        assert resp.status_code == 200
        assert (await admin_client.delete(f"/grmu_branch/{b1}")).status_code == 204

    async def test_one_of_several_and_the_open_session(
        self, admin_client, scoped_viewer_client, seed_users, seed_two_branches
    ):
        """The viewer's token names branch 1 alone; branch 2 was added to the
        list afterwards. With branch 1 gone the token must read nothing."""
        b1, b2 = seed_two_branches["branch1"], seed_two_branches["branch2"]
        async with async_session_factory() as session:
            session.add(AppUserBranchAccess(user_id=seed_users["viewer"], branch_id=b2))
            await session.commit()
        assert (await admin_client.delete(f"/grmu_branch/{b1}")).status_code == 204
        assert await _access(seed_users["viewer"]) == [b2]
        for path in ("/lines/", "/grmu_branch/", "/lumgs/", "/virtual_lines/visible"):
            resp = await scoped_viewer_client.get(path)
            assert (resp.status_code, resp.json()) == (200, []), path


class TestConcurrentChange:
    async def test_two_deletions_do_not_empty_a_list(self, admin_client, seed_two_branches):
        b1, b2 = seed_two_branches["branch1"], seed_two_branches["branch2"]
        user = await _user("ivan", b1, b2)
        async with async_session_factory() as hold:
            # Keeps both requests in flight until both have started.
            await hold.execute(select(GrmuBranch.id).with_for_update())
            tasks = [asyncio.create_task(admin_client.delete(f"/grmu_branch/{b}"))
                     for b in (b1, b2)]
            await _wait_blocked(*tasks)
            await hold.rollback()
        codes = sorted(r.status_code for r in await asyncio.gather(*tasks))
        assert codes == [204, 409]
        assert len(await _access(user)) == 1

    @pytest.mark.parametrize("before", [(), ("branch1", "branch2")])
    async def test_waits_for_an_access_change_in_progress(
        self, admin_client, seed_two_branches, before
    ):
        """The change leaves the user with branch 1 only and has not committed
        yet when the deletion arrives."""
        b1 = seed_two_branches["branch1"]
        user = await _user("ivan", *(seed_two_branches[b] for b in before))
        async with async_session_factory() as change:
            # Old rows are deleted here; the new one is inserted by the commit.
            # That order deadlocks if the deletion locks the branch first.
            await AppUserDao(change).set_branch_access(user, [b1])
            if not before:
                await change.flush()
            deletion = asyncio.create_task(admin_client.delete(f"/grmu_branch/{b1}"))
            await _wait_blocked(deletion)
            await change.commit()
        assert (await deletion).status_code == 409
        assert await _access(user) == [b1]
