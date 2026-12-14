"""The dates that mark an open-ended KPI-group stretch must mean the same in the migration, the models and asyncpg."""

from datetime import date

from helpers import load_migration
from models import KPI_HISTORY_START, KPI_OPEN_END


def test_the_open_end_is_not_a_date_asyncpg_turns_into_infinity():
    # asyncpg stores date.max as `infinity`, the migration stores a literal: they would never compare equal, so the
    # stretch in force now would not be found and an edit would open a second one beside it (seen on a production copy).
    assert KPI_OPEN_END not in (date.max, date.min)


def test_the_migration_seeds_the_same_dates_the_models_default_to():
    migration = load_migration('0066_kpi_group_history.py', 'migration_0066')

    assert migration.OPEN_END == KPI_OPEN_END.isoformat()
    assert migration.HISTORY_START == KPI_HISTORY_START.isoformat()
