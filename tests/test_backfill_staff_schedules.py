from argparse import Namespace
from datetime import date

import pytest

from helpers import sqlite_session_with_system
from models import Appointment, Company
from scripts import backfill_staff_schedules
from sync_control import SyncControlService
from sync_pipeline import schedule_history_windows


class FakeQuery:
    def filter(self, *_args):
        return self

    def order_by(self, *_args):
        return self

    def all(self):
        return []


class FakeSession:
    def __init__(self):
        self.closed = False

    def query(self, *_args):
        return FakeQuery()

    def close(self):
        self.closed = True


class FakeConnection:
    """Stands in for the dedicated connection the advisory lock lives on."""

    def __init__(self):
        self.closed = False

    def execution_options(self, **_kwargs):
        return self

    def close(self):
        self.closed = True


class FakeEngine:
    def __init__(self):
        self.connections = []

    def connect(self):
        connection = FakeConnection()
        self.connections.append(connection)
        return connection


class FakeDatabase:
    def __init__(self, session):
        self.session = session
        self.engine = FakeEngine()

    def test_connection(self):
        return True

    def get_db(self):
        return self.session


class FakeControl(SyncControlService):
    """The real held_lock over a lock that is a recording: pg_try_advisory_lock does not exist on SQLite."""

    def __init__(self, acquired):
        self.acquired = acquired
        self.released = False
        self.acquired_on = None

    def acquire_lock(self, db):
        self.acquired_on = db
        return self.acquired

    def release_lock(self, db):
        self.released = True


def test_backfill_windows_run_newest_first_without_gaps():
    assert list(
        schedule_history_windows(
            date(2025, 1, 1),
            date(2025, 3, 10),
            31,
        )
    ) == [
        (date(2025, 2, 8), date(2025, 3, 10)),
        (date(2025, 1, 8), date(2025, 2, 7)),
        (date(2025, 1, 1), date(2025, 1, 7)),
    ]


def test_company_start_includes_previous_day_for_overnight_shift():
    company = type('CompanyStub', (), {'reporting_start_date': date(2025, 1, 1)})()

    assert backfill_staff_schedules._company_start(company, None, None) == date(2024, 12, 31)
    assert backfill_staff_schedules._company_start(
        company,
        None,
        date(2025, 2, 1),
    ) == date(2025, 1, 31)


class CompanyQuery(FakeQuery):
    def __init__(self, external_id):
        self.external_id = external_id

    def all(self):
        return [type('CompanyStub', (), {
            'id': 5, 'external_id': self.external_id, 'title': 'Salon', 'reporting_start_date': date(2025, 1, 30),
        })()]

    def group_by(self, *_args):
        return FakeQuery()


class CompanySession(FakeSession):
    def __init__(self, external_id=500):
        super().__init__()
        self.external_id = external_id

    def query(self, *_args):
        return CompanyQuery(self.external_id)


def _credential(credential_id=7):
    from yclients_credentials import YClientsCredentialValue

    return YClientsCredentialValue(
        id=credential_id, title='Stored', partner_token='p', login='l', password='x', company_ids=(),
        portal_account_id=1,
    )


def _namespace(**args):
    return Namespace(**{
        'start': None, 'end': date(2025, 1, 31), 'company_ids': None, 'chunk_days': 31, 'credential_id': None, **args,
    })


def _patch_main(monkeypatch, session, **args):
    database = FakeDatabase(session)
    control = FakeControl(acquired=True)
    monkeypatch.setattr(backfill_staff_schedules, 'parse_args', lambda: _namespace(**args))
    monkeypatch.setattr(backfill_staff_schedules, 'init_database', lambda *_args: database)
    monkeypatch.setattr(backfill_staff_schedules, 'SyncControlService', lambda: control)
    return control


def test_backfill_releases_the_lock_and_closes_everything_when_the_run_crashes(monkeypatch):
    """A crash mid-run (YClients down, a DB error) must not leave the sync lock held: every later sync would
    answer 'already_running' until someone restarted a pooled connection."""
    session = CompanySession()
    control = _patch_main(monkeypatch, session)

    def crash(*_args):
        raise RuntimeError('YClients is down')

    monkeypatch.setattr(backfill_staff_schedules, 'load_credentials_for_companies_sync', crash)

    with pytest.raises(RuntimeError, match='YClients is down'):
        backfill_staff_schedules.main()

    assert control.released is True
    assert control.acquired_on.closed is True
    assert session.closed is True


def _real_branches(session, *external_ids):
    for number, external_id in enumerate(external_ids, start=5):
        session.add(Company(
            id=number, title='Salon', group_id=1, external_id=external_id, reporting_start_date=date(2025, 1, 30),
        ))
    session.commit()


class _SyncSpy:
    """Replaces the network edge: remembers which credentials built an API and which branches were synced."""

    def __init__(self, monkeypatch, credentials):
        self.built = []
        self.synced = []
        monkeypatch.setattr(backfill_staff_schedules, 'load_active_credentials_sync', lambda _db: credentials)
        monkeypatch.setattr(
            backfill_staff_schedules, 'build_api_for_credential',
            lambda credential: self.built.append(credential.id) or object(),
        )
        monkeypatch.setattr(
            backfill_staff_schedules, 'sync_staff_schedules',
            lambda api, db, external_id, **kwargs: self.synced.append((external_id, kwargs['db_company_id'])) or True,
        )


def test_backfill_refuses_to_run_while_sync_lock_is_held(monkeypatch):
    """A branch exists, so a backfill that ignored the lock would go on and sync it instead of exiting 1."""
    with sqlite_session_with_system([Company.__table__, Appointment.__table__]) as session:
        _real_branches(session, 500)
        database = FakeDatabase(session)
        control = FakeControl(acquired=False)
        monkeypatch.setattr(backfill_staff_schedules, 'parse_args', lambda: _namespace(credential_id=7))
        monkeypatch.setattr(backfill_staff_schedules, 'init_database', lambda *_args: database)
        monkeypatch.setattr(backfill_staff_schedules, 'SyncControlService', lambda: control)
        spy = _SyncSpy(monkeypatch, [_credential(7)])

        assert backfill_staff_schedules.main() == 1

    assert spy.synced == []
    assert control.released is False
    assert database.engine.connections[0].closed is True


def test_backfill_refuses_a_credential_id_that_is_not_stored_and_active(monkeypatch):
    with sqlite_session_with_system([Company.__table__, Appointment.__table__]) as session:
        _real_branches(session, 500)
        control = _patch_main(monkeypatch, session, credential_id=99)
        spy = _SyncSpy(monkeypatch, [_credential(7)])

        assert backfill_staff_schedules.main() == 1

    assert spy.built == [] and spy.synced == []
    assert control.released is True


def test_backfill_uses_the_requested_stored_credential_for_every_branch(monkeypatch):
    with sqlite_session_with_system([Company.__table__, Appointment.__table__]) as session:
        _real_branches(session, 500, 600)
        _patch_main(monkeypatch, session, credential_id=7)
        spy = _SyncSpy(monkeypatch, [_credential(3), _credential(7)])

        def must_not_resolve_per_branch(*_args):
            raise AssertionError('a forced credential replaces the per-branch lookup')

        monkeypatch.setattr(
            backfill_staff_schedules, 'load_credentials_for_companies_sync', must_not_resolve_per_branch
        )

        assert backfill_staff_schedules.main() == 0

    assert spy.built == [7]
    assert {branch for branch in spy.synced} == {('500', 5), ('600', 6)}


def test_backfill_skips_a_branch_without_external_id_instead_of_borrowing_its_internal_id(monkeypatch):
    """The sync reads YClients by external_id only; the branch's own id names a different (or no) YClients branch."""
    with sqlite_session_with_system([Company.__table__, Appointment.__table__]) as session:
        _real_branches(session, None)
        _patch_main(monkeypatch, session, credential_id=7)
        spy = _SyncSpy(monkeypatch, [_credential(7)])

        assert backfill_staff_schedules.main() == 1

    assert spy.built == [] and spy.synced == []
