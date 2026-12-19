"""tests/db_guard.py with stand-ins for the connections: no database is opened."""
from types import SimpleNamespace

import pytest

from tests import db_guard
from tests.db_guard import WrongDatabase

DB = "hostlib_test_db"


@pytest.fixture(autouse=True)
def own_refusal(monkeypatch):
    """A refusal provoked here must not stop the session."""
    monkeypatch.setattr(db_guard, "refusal", None)


class Driver:
    """What the `connect` event hands over."""

    def __init__(self, answer):
        self.answer, self.closed, self.rolled_back = answer, False, False

    def cursor(self):
        def execute(sql):
            assert sql == "SELECT current_database()"
            if isinstance(self.answer, Exception):
                raise self.answer

        return SimpleNamespace(
            execute=execute, fetchone=lambda: self.answer, close=lambda: None
        )

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class Async:
    """An AsyncConnection or AsyncSession, as far as `verify` is concerned."""

    def __init__(self, answer):
        self.answer = answer

    async def execute(self, sql):
        assert str(sql) == "SELECT current_database()"
        if isinstance(self.answer, Exception):
            raise self.answer
        return SimpleNamespace(scalar_one=lambda: self.answer)


BAD = ["hostlib_db_v2", "postgres", "", None, 5]


def test_names_of_test_databases_pass():
    assert db_guard.check_name(DB, DB) == DB
    assert db_guard.check_name("HOSTLIB_TEST_2") == "HOSTLIB_TEST_2"
    assert db_guard.refusal is None


@pytest.mark.parametrize("name", BAD)
def test_any_other_name_is_refused_and_remembered(name):
    with pytest.raises(WrongDatabase):
        db_guard.check_name(name)
    assert db_guard.refusal


def test_another_test_database_is_not_the_expected_one():
    with pytest.raises(WrongDatabase, match="expect 'hostlib_test_db'"):
        db_guard.check_name("latest_prices", DB)


@pytest.mark.parametrize("answer", [*BAD, OSError("gone"), "other_test_db"])
async def test_verify_refuses(answer):
    with pytest.raises(WrongDatabase):
        await db_guard.verify(Async(answer), DB)
    assert db_guard.refusal


async def test_verify_passes():
    assert await db_guard.verify(Async(DB), DB) == DB


@pytest.mark.parametrize(
    "answer", [("hostlib_db_v2",), (None,), (), None, OSError("gone"), ("other_test_db",)]
)
def test_a_wrong_new_connection_is_closed(answer):
    driver = Driver(answer)
    with pytest.raises(WrongDatabase):
        db_guard.check_new_connection(driver, DB)
    assert driver.closed and db_guard.refusal


def test_a_right_new_connection_is_left_open_and_clean():
    driver = Driver((DB,))
    db_guard.check_new_connection(driver, DB)
    assert driver.rolled_back and not driver.closed


@pytest.mark.parametrize("name, file", [
    ("backend.settings", "settings.py"),
    ("settings", "settings.py"),
    ("backend.db.engine", "db/engine.py"),
])
def test_an_application_loaded_too_early_is_refused(name, file):
    module = SimpleNamespace(__file__=str(db_guard.BACKEND / file))
    with pytest.raises(WrongDatabase, match="too early"):
        db_guard.check_not_loaded({name: module})


def test_unrelated_modules_are_not_the_application():
    db_guard.check_not_loaded({
        "settings": SimpleNamespace(__file__="/elsewhere/settings.py"),
        "builtin": SimpleNamespace(),
        "none": None,
    })


def test_the_files_watched_for_exist():
    assert all(p.is_file() for p in db_guard.IMPORT_TIME_MODULES)


def _engine(name):
    return SimpleNamespace(url=SimpleNamespace(database=name))


@pytest.mark.parametrize("settings, api, update", [
    ("hostlib_db_v2", DB, DB), (DB, "hostlib_db_v2", DB), (DB, DB, "hostlib_db_v2"), (None, DB, DB),
])
def test_settings_or_an_engine_naming_another_database_is_refused(settings, api, update):
    with pytest.raises(WrongDatabase):
        db_guard.check_application(settings, (_engine(api), _engine(update)), DB)


def test_a_matching_application_passes():
    db_guard.check_application(DB, (_engine(DB), _engine(DB)), DB)
