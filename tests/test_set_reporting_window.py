"""The reporting-window setter: its arguments and what it writes.

A mis-parsed argument silently removes history from every metric of the wrong branch,
so the guards matter more than the usual CLI plumbing.
"""
from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from dashboard_filters import factual_branch_date
from models import Base, Company

import scripts.set_reporting_window as set_reporting_window


def test_parses_dates_and_clear_keywords():
    parsed = set_reporting_window.parse_assignments(
        ['11=2022-05-01', '22=none', '33=CLEAR']
    )

    assert parsed == {11: date(2022, 5, 1), 22: None, 33: None}


def test_rejects_a_future_reporting_start():
    tomorrow = (factual_branch_date() + timedelta(days=1)).isoformat()

    with pytest.raises(SystemExit) as excinfo:
        set_reporting_window.parse_assignments([f'1={tomorrow}'])

    assert 'future' in str(excinfo.value)


def test_accepts_a_future_reporting_end():
    """A branch can be scheduled to leave; only a start in the future is a typo."""
    tomorrow = factual_branch_date() + timedelta(days=1)

    parsed = set_reporting_window.parse_assignments([f'1={tomorrow.isoformat()}'], 'end')

    assert parsed == {1: tomorrow}


@pytest.mark.parametrize('argument', ['11', '11:2022-05-01'])
def test_rejects_arguments_without_an_assignment(argument):
    with pytest.raises(SystemExit):
        set_reporting_window.parse_assignments([argument])


def test_rejects_a_non_integer_company_id():
    with pytest.raises(SystemExit) as excinfo:
        set_reporting_window.parse_assignments(['branch=2022-05-01'])

    assert 'integer' in str(excinfo.value)


def test_rejects_an_unparseable_date():
    with pytest.raises(SystemExit) as excinfo:
        set_reporting_window.parse_assignments(['1=01.05.2022'])

    assert 'ISO date' in str(excinfo.value)


def test_rejects_the_same_company_twice():
    """Silently taking the last value would apply a date the operator did not check."""
    with pytest.raises(SystemExit) as excinfo:
        set_reporting_window.parse_assignments(['1=2022-05-01', '1=2023-05-01'])

    assert 'more than once' in str(excinfo.value)


def test_a_start_dated_the_branch_today_is_accepted_between_midnight_and_three_moscow(freeze_now):
    """23:03 UTC is already the next day in Moscow: that day is today, not the future."""
    freeze_now(datetime(2030, 5, 17, 23, 3))

    parsed = set_reporting_window.parse_assignments(['1=2030-05-18'])

    assert parsed == {1: date(2030, 5, 18)}
    with pytest.raises(SystemExit):
        set_reporting_window.parse_assignments(['1=2030-05-19'])


# ---------- what `main` writes ----------

OPENED = date(2022, 5, 1)
LEFT = date(2026, 8, 31)


@pytest_asyncio.fixture
async def run(tmp_path, monkeypatch):
    """Run the real `main` on a database with two branches and a demo one; returns the exit code and every window."""
    url = f'sqlite+aiosqlite:///{tmp_path / "windows.db"}'
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all, tables=[Company.__table__])
    async with AsyncSession(engine) as db:
        window = {'group_id': 1, 'reporting_start_date': OPENED, 'reporting_end_date': LEFT}
        db.add_all([
            Company(id=1, title='Alpha', source_type='yclients', **window),
            Company(id=2, title='Beta', source_type='yclients', **window),
            Company(id=3, title='Demo', source_type='demo', **window),
        ])
        await db.commit()
    monkeypatch.setattr(set_reporting_window, 'create_async_engine', lambda _url: create_async_engine(url))

    async def run_main(*argv):
        monkeypatch.setattr('sys.argv', ['set_reporting_window', *argv])
        code = await set_reporting_window.main()
        async with AsyncSession(engine) as db:
            rows = await db.execute(select(Company.id, Company.reporting_start_date, Company.reporting_end_date))
            return code, {company_id: (start, end) for company_id, start, end in rows}

    yield run_main
    await engine.dispose()


UNCHANGED = {1: (OPENED, LEFT), 2: (OPENED, LEFT), 3: (OPENED, LEFT)}


@pytest.mark.asyncio
@pytest.mark.parametrize(('argv', 'window'), [
    (('--start', '1=2023-01-01'), (date(2023, 1, 1), LEFT)),
    (('--end', '1=2026-09-30'), (OPENED, date(2026, 9, 30))),
    (('--end', '1=none'), (OPENED, None)),
])
async def test_one_bound_is_written_and_the_other_and_every_other_branch_stay(run, argv, window):
    assert await run(*argv) == (0, {**UNCHANGED, 1: window})


@pytest.mark.asyncio
async def test_a_dry_run_writes_nothing(run, capsys):
    code, windows = await run('--start', '1=2023-01-01', '--dry-run')

    assert (code, windows) == (0, UNCHANGED)
    # The operator still sees what would change.
    assert '2023-01-01' in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize('argv', [
    ('--start', '3=2023-01-01'),
    ('--start', '1=2024-01-02', '--end', '1=2024-01-01'),
    ('--end', '1=2022-04-30'),  # earlier than the start already stored
    ('--start', '1=2026-09-01'),  # later than the end already stored
], ids=['demo branch', 'inverted', 'inverted against the stored start', 'inverted against the stored end'])
async def test_a_refused_window_is_reported_and_not_written(run, argv):
    assert await run(*argv) == (1, UNCHANGED)


@pytest.mark.asyncio
async def test_an_unknown_id_is_reported_and_the_known_ones_are_still_written(run):
    code, windows = await run('--start', '99=2023-01-01', '2=2023-01-01')

    assert code == 1
    assert windows == {**UNCHANGED, 2: (date(2023, 1, 1), LEFT)}
