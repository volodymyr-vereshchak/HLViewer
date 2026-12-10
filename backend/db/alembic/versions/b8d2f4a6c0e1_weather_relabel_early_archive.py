"""weather: relabel early archive rows as forecast so they are re-fetched

The Open-Meteo archive returns preliminary ECMWF IFS values for the last few
days before ERA5 catches up. Browser downloads stored those as
source='archive', and WeatherDao.missing() treated them as final, so they
froze. The DAO now counts an archive day as closed only when it was written
at least ARCHIVE_LAG_DAYS after the day; this migration fixes the rows
already stored: every archive row written less than 7 days after its day is
relabeled 'forecast', which makes it missing again and lets the next archive
download overwrite it.

Every archive day from 01.11.2026 through 10.12.2026 is relabeled
unconditionally, whatever its updated_at: rows stored before e7a9c3d1f4b2
carry that migration's run time (08.11.2026) as updated_at, so their real
write time is unknown, and the whole period since 01.11 is re-fetched from
the archive to be sure no preliminary values remain.

Empty archive markers (every value column NULL) are left alone: they record
that the archive has nothing for a day, and relabeling them would only cost
one more request. A relabeled row with values whose day the archive then
answers empty (older than ARCHIVE_FINAL_DAYS) is finalized back to
'archive' with its values kept (WeatherDao._upsert, marker path), so it
does not stay missing forever.

updated_at is not touched — the re-fetched archive sets it.

Note on revision ids: e7a9c3d1f4b2 (mentioned above; the migration that set
updated_at on existing rows) and e7a3c9f1b5d2 (down_revision below) are two
DIFFERENT revisions with similar ids. Neither is a typo of the other.

Revision ID: b8d2f4a6c0e1
Revises: e7a3c9f1b5d2
Create Date: 2026-12-10
"""
import logging

from alembic import op

revision = "b8d2f4a6c0e1"
down_revision = "e7a3c9f1b5d2"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

# Written out rather than imported from weather_dao (DAILY_VALUES /
# HOURLY_VALUES): a migration must not change when the application code does.
#: (table, day expression, value columns)
TABLES = (
    ("weather_daily", "day",
     ("t_mean", "t_min", "t_max", "precipitation", "wind_max", "radiation",
      "humidity", "weather_code")),
    ("weather_hourly", "stamp::date",
     ("temperature", "humidity", "wind_speed", "radiation", "precipitation",
      "cloud_cover", "weather_code")),
)

# Mirrors WeatherDao.ARCHIVE_LAG_DAYS at the time of writing.
ARCHIVE_LAG_DAYS = 7
# Days relabeled regardless of updated_at (inclusive): the user chose to
# re-fetch everything since 01.11.2026 up to the date of this migration.
REFETCH_FROM = "2026-11-01"
REFETCH_TO = "2026-12-10"


def relabel_statement(table: str, day: str, columns) -> str:
    has_values = " OR ".join(f"{c} IS NOT NULL" for c in columns)
    return (
        f"UPDATE {table} SET source = 'forecast' "
        f"WHERE source = 'archive' "
        f"AND ({has_values}) "
        f"AND (updated_at::date - {day} < {ARCHIVE_LAG_DAYS} "
        f"OR {day} BETWEEN DATE '{REFETCH_FROM}' AND DATE '{REFETCH_TO}')"
    )


def upgrade() -> None:
    conn = op.get_bind()
    for table, day, columns in TABLES:
        n = conn.exec_driver_sql(relabel_statement(table, day, columns)).rowcount
        logger.info("%s: %s early archive rows relabeled as forecast", table, n)


def downgrade() -> None:
    # No-op: the original labels cannot be restored exactly, and a 'forecast'
    # label is harmless — those days are simply re-fetched from the archive.
    pass
