"""The one check between the tests and a database that is not theirs.

The suite drops a schema and truncates every table. Trusting the name in the
environment is not enough: an application module imported before
tests/conftest.py has already built its engines from `.env`, and the working
database was wiped that way. So the connection itself is asked.

A Postgres connection never changes its database, so one that answered right
when it was opened stays right. `install()` asks every connection SQLAlchemy
opens in this process, and the destructive steps ask theirs again.

Everything here fails closed: no readable answer means no.

Run as a script it is `alembic` with the same check on alembic's own
connection: `python tests/db_guard.py <database> upgrade head`.
"""
import sys
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.engine import Engine

BACKEND = Path(__file__).resolve().parents[1] / "backend"
# Both read the environment once, when they are imported.
IMPORT_TIME_MODULES = (BACKEND / "settings.py", BACKEND / "db" / "engine.py")
ASK = "SELECT current_database()"
EXIT_CODE = 3

# The first refusal. Application code may swallow the exception that carried
# it; tests/conftest.py stops the session by this.
refusal: str | None = None


class WrongDatabase(RuntimeError):
    pass


def refuse(reason: str):
    global refusal
    message = f"Refusing to touch the database: {reason}"
    refusal = refusal or message
    raise WrongDatabase(message)


def check_name(name, expected: str | None = None) -> str:
    """The name of a database the tests may destroy, or WrongDatabase."""
    if not isinstance(name, str) or not name:
        refuse(f"its name could not be read (got {name!r}).")
    if "test" not in name.lower():
        refuse(f"'{name}' does not contain 'test', so it is not a test database.")
    if expected is not None and name != expected:
        refuse(f"connected to '{name}', while the tests expect '{expected}'.")
    return name


async def verify(conn, expected: str) -> str:
    """Asks an AsyncConnection or AsyncSession; call it right before the
    destructive statement, on the same object."""
    try:
        name = (await conn.execute(text(ASK))).scalar_one()
    except WrongDatabase:
        raise
    except Exception as e:
        refuse(f"its name could not be read ({type(e).__name__}: {e}).")
    return check_name(name, expected)


def check_new_connection(dbapi_conn, expected: str) -> None:
    """Asks a driver connection, and closes it if the answer is wrong."""
    try:
        try:
            cursor = dbapi_conn.cursor()
            cursor.execute(ASK)
            row = cursor.fetchone()
            cursor.close()
            dbapi_conn.rollback()
            name = row[0]
        except Exception as e:
            refuse(f"its name could not be read ({type(e).__name__}: {e}).")
        check_name(name, expected)
    except WrongDatabase:
        try:
            dbapi_conn.close()
        except Exception:
            pass
        raise


def install(expected: str) -> None:
    """Every connection of every engine, those already built included."""

    @event.listens_for(Engine, "connect")
    def _ask(dbapi_conn, _record):
        check_new_connection(dbapi_conn, expected)


def check_not_loaded(modules=None) -> None:
    """The application must not have read the environment before the tests set it.
    Matched by file: backend/ on sys.path makes `settings` of `backend.settings`."""
    for name, module in list((sys.modules if modules is None else modules).items()):
        file = getattr(module, "__file__", None)
        if file and Path(file).resolve() in IMPORT_TIME_MODULES:
            refuse(
                f"'{name}' was imported before tests/conftest.py chose the test "
                "database, so it may point at the working one. A pytest plugin "
                "(-p, PYTEST_PLUGINS) or an import loaded the application too "
                "early; import it inside the hooks or fixtures instead."
            )


def check_application(settings_name, engines, expected: str) -> None:
    """What the application was configured with, before anything connects."""
    for source, name in [
        ("backend.settings", settings_name),
        *((f"engine {i}", e.url.database) for i, e in enumerate(engines, 1)),
    ]:
        if name != expected:
            refuse(
                f"{source} names '{name}', while the tests expect '{expected}'. "
                "A plugin or an import loaded the application too early, or "
                "changed its settings."
            )


if __name__ == "__main__":
    from alembic.config import main

    install(check_name(sys.argv[1]))
    main(argv=sys.argv[2:], prog="alembic")
