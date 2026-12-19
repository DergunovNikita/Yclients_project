"""The dates that mark an open-ended KPI-group stretch must not be a date asyncpg turns into infinity."""

from datetime import date

from models import KPI_OPEN_END


def test_the_open_end_is_not_a_date_asyncpg_turns_into_infinity():
    # asyncpg stores date.max as `infinity`, the migration stores a literal: they would never compare equal, so the
    # stretch in force now would not be found and an edit would open a second one beside it (seen on a production copy).
    assert KPI_OPEN_END not in (date.max, date.min)

