"""SQL that only PostgreSQL executes, checked by how it compiles (no database needed).

The SQLite test sessions never run these branches. The real execution check is in test_postgres_integration.py;
here we pin the parts whose loss would silently narrow or break the result.
"""
import re

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

import dashboard_filters
import dashboard_service
from models import Appointment, GoodCatalog


def _compile(statement, dialect):
    return str(statement.compile(dialect=dialect, compile_kwargs={'literal_binds': True}))


def _title_contains(marker):
    return select(GoodCatalog.good_id).where(dashboard_filters._TitleContains(GoodCatalog.title, marker))


def test_postgres_title_marker_keeps_the_like_floor_under_ilike():
    sql = _compile(_title_contains('воск'), postgresql.dialect())

    assert sql.count(' ILIKE ') == 1
    # Whether ILIKE folds Cyrillic depends on the database ctype, so the two LIKE spellings are the floor.
    assert len(re.findall(r'\bLIKE\b', sql.replace('ILIKE', ''))) == 2
    # The driver's paramstyle doubles the percent signs, hence the `%+`.
    assert all(re.search(rf"'%+{spelling}%+'", sql) for spelling in ('воск', 'Воск'))


def test_sqlite_title_marker_spells_out_every_case_without_ilike():
    sql = _compile(_title_contains('воск'), sqlite.dialect())

    assert 'ILIKE' not in sql
    assert len(re.findall(r'\bLIKE\b', sql)) == 3
    assert all(re.search(rf"'%+{spelling}%+'", sql) for spelling in ('воск', 'Воск', 'ВОСК'))


def test_postgres_schedule_condition_pins_the_day_and_converts_to_the_branch_zone():
    condition = dashboard_service._postgres_administrator_schedule_condition(7, 'Asia/Yekaterinburg')

    sql = _compile(select(Appointment.id).where(condition), postgresql.dialect())

    assert 'EXISTS' in sql
    assert 'staff_schedules' in sql
    assert 'Asia/Yekaterinburg' in sql and 'timezone' in sql.lower()
    # The shift's day is stated up front (an IN, not inside the OR) so the planner has a sargable date.
    assert re.search(r'staff_schedules\.date IN \(', sql)
    assert 'staff_schedules.staff_id = 7' in sql
