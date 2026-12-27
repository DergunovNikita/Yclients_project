from collections import Counter
import types
from datetime import UTC, date, datetime, time, timedelta

import jwt
import pytest

from helpers import sqlite_session_with_system
from test_sync_log_summary import load_module as load_log_summary
from models import (
    AccountCatalog,
    Appointment,
    Client,
    Comment,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    Group,
    ServiceCatalog,
    ServiceCategoryCatalog,
    Staff,
    StaffPositionMonth,
    StaffSchedule,
    SyncState,
    SyncSourceState,
    Transaction,
    YClientsCredential,
    YClientsCredentialCompany,
)
import sync_pipeline
from sync_pipeline import (
    execute_sync,
    full_sync_start_date,
    purge_appointment_window,
    purge_full_refresh_window,
    run_sync_step,
    purge_source_window,
    sync_accounts,
    sync_financial_transactions,
    sync_comments,
    sync_clients,
    sync_good_categories,
    sync_goods,
    sync_goods_transactions,
    sync_records,
    sync_service_categories,
    sync_services,
    sync_staff,
)
from sync_control import (
    PERSONAL_ACCOUNT_SOURCE,
    STAFF_SCHEDULE_SOURCE,
    TRANSACTIONAL_STATE_KEY,
    historical_coverage_state_key,
    transactional_state_key,
)
from yclients_credentials import YClientsCredentialValue, new_credential

# Captured before any test stubs them, so the end-to-end coverage test can opt back in.
_REAL_COVERAGE_CHECK = sync_pipeline.has_complete_historical_source_coverage
_REAL_PURGE_FULL_REFRESH_WINDOW = sync_pipeline.purge_full_refresh_window


class FakeYClientsAPI:
    def __init__(self, staff):
        self._staff = staff

    def get_staff(self, company_id):
        return self._staff


class FakeServicesAPI:
    def __init__(self, services, services_by_category=None):
        self._services = services
        self._services_by_category = services_by_category or {}

    def get_services(self, company_id, category_id=None):
        if category_id is not None:
            return self._services_by_category.get(category_id, [])
        return self._services


class FakeGoodsTransactionsAPI:
    def __init__(self, txns):
        self._txns = txns

    def get_goods_transactions(self, company_id, start_date=None, end_date=None):
        return self._txns


class FakeFinancialTransactionsAPI:
    def __init__(self, txns):
        self._txns = txns

    def get_financial_transactions(self, company_id, start_date=None, end_date=None):
        return self._txns


class FakeClientsAPI:
    def __init__(self, clients):
        self._clients = clients

    def get_clients(self, company_id):
        return self._clients


class FakeRecordsAPI:
    def __init__(self, records):
        self._records = records

    def get_records(self, company_id, start_date=None, end_date=None):
        return self._records


class FakeCommentsAPI:
    def __init__(self, comments):
        self._comments = comments

    def get_comments(self, company_id, start_date=None, end_date=None):
        return self._comments


class FakeSchedulesAPI:
    def __init__(self, schedules):
        self._schedules = schedules

    def get_staff_schedule(self, company_id, start_date=None, end_date=None):
        return self._schedules


class FakeSyncDatabase:
    def __init__(self, db):
        self._db = db

    def test_connection(self):
        return True

    def get_db(self):
        return self._db


class FakeSyncAPI:
    def get_groups(self):
        return [{'id': 1, 'title': 'G1', 'companies': [{'id': 10, 'title': 'Salon'}]}]


SYNC_STEP_FUNCTIONS = (
    'sync_groups_and_companies',
    'sync_service_categories',
    'sync_services',
    'sync_staff',
    'sync_clients',
    'sync_accounts',
    'sync_good_categories',
    'sync_goods',
    'sync_records',
    'sync_financial_transactions',
    'sync_goods_transactions',
    'sync_comments',
    'sync_staff_schedules',
    'sync_staff_schedule_history',
)


def test_company_timezone_prefers_valid_source_and_defaults_to_moscow():
    assert sync_pipeline._company_timezone({'timezone': 'Europe/Rome'}, 'Europe/Moscow') == 'Europe/Rome'
    assert sync_pipeline._company_timezone({}, None) == 'Europe/Moscow'
    assert sync_pipeline._company_timezone({'timezone': 'invalid'}, 'Europe/Rome') == 'Europe/Rome'


def patch_execute_sync_credentials(monkeypatch, db, credentials, api_factory=lambda _credential: FakeSyncAPI()):
    """Everything that would reach the network or another process; the sync steps themselves stay real."""
    monkeypatch.setattr(sync_pipeline, 'init_database', lambda *_args, **_kwargs: FakeSyncDatabase(db))
    monkeypatch.setattr(sync_pipeline, 'load_active_credentials_sync', lambda *_args, **_kwargs: credentials)
    monkeypatch.setattr(sync_pipeline, '_undecryptable_credentials', lambda *_a, **_k: [])
    monkeypatch.setattr(sync_pipeline, 'build_api_for_credential', api_factory)
    monkeypatch.setattr(sync_pipeline, 'mark_credential_success_sync', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sync_pipeline, 'mark_credential_failure_sync', lambda *_args, **_kwargs: None)


def patch_execute_sync_dependencies(monkeypatch, db, credential, *, purge_result=True):
    patch_execute_sync_credentials(monkeypatch, db, [credential])
    monkeypatch.setattr(sync_pipeline, 'purge_full_refresh_window', lambda *_args, **_kwargs: purge_result)
    monkeypatch.setattr(
        sync_pipeline,
        'has_complete_historical_source_coverage',
        lambda *_args, **_kwargs: True,
    )
    for name in SYNC_STEP_FUNCTIONS:
        monkeypatch.setattr(sync_pipeline, name, lambda *_args, **_kwargs: True)


def test_full_sync_start_date_is_the_history_start_capped_at_the_end(monkeypatch):
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2000, 1, 1))
    assert full_sync_start_date(date(2026, 6, 28)) == date(2000, 1, 1)
    assert full_sync_start_date(date(1999, 1, 1)) == date(1999, 1, 1)


def test_full_window_starts_at_branch_reporting_start(monkeypatch):
    """A branch that reports from 2022 must not re-fetch the history it discards."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2000, 1, 1))
    with sqlite_session_with_system([Group.__table__, Company.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Trimmed', group_id=1, reporting_start_date=date(2022, 5, 1)))
        db.add(Company(id=2, title='Untrimmed', group_id=1))
        db.commit()

        assert sync_pipeline.resolve_company_sync_window(
            db, date(2026, 8, 6), 'full', 1
        ) == (date(2022, 5, 1), 'full')
        assert sync_pipeline.resolve_company_sync_window(
            db, date(2026, 8, 6), 'full', 2
        ) == (date(2000, 1, 1), 'full')


TRANSACTIONAL_WINDOW_TABLES = [
    Group.__table__,
    Company.__table__,
    Appointment.__table__,
    FinancialTransaction.__table__,
    GoodTransaction.__table__,
    Comment.__table__,
    SyncState.__table__,
    SyncSourceState.__table__,
]


def test_company_window_uses_scoped_checkpoint_not_a_stale_global_one(monkeypatch):
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2026, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_LOOKBACK_DAYS', 2)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        db.add(Appointment(id=1, company_id=1, date=date(2026, 6, 20)))
        db.add(SyncState(key=TRANSACTIONAL_STATE_KEY, value='2026-06-30'))
        db.add(SyncState(key=transactional_state_key(1), value='2026-06-20'))
        db.add(SyncState(key=historical_coverage_state_key(1), value='2026-06-20'))
        for source in sync_pipeline.FULL_REFRESH_COVERAGE_SOURCES:
            db.add(SyncSourceState(
                company_id=1,
                source=source,
                period_start=date(2026, 1, 1),
                period_end=date(2026, 6, 20),
            ))
        db.commit()

        assert sync_pipeline.resolve_company_sync_window(db, date(2026, 7, 1), 'incremental', 1) == (
            date(2026, 6, 18),
            'incremental',
        )


@pytest.mark.parametrize(
    ('mode', 'history_start', 'case'),
    [
        pytest.param(
            'incremental', date(2026, 1, 1),
            dict(appointment=date(2026, 6, 20), marker='2026-06-20', coverage=(date(2026, 1, 1), date(2026, 6, 20))),
            id='incremental: history certified but no checkpoint says how far the branch is synced',
        ),
        pytest.param(
            'refresh', date(2026, 1, 1),
            dict(appointment=date(2026, 6, 20), marker='2026-06-20', coverage=(date(2026, 1, 1), date(2026, 6, 20))),
            id='refresh: history certified but no checkpoint says how far the branch is synced',
        ),
        pytest.param(
            'incremental', date(2026, 1, 1),
            dict(appointment=date(2026, 6, 20), checkpoint='2026-06-20',
                 coverage=(date(2026, 1, 1), date(2026, 6, 20))),
            id='a checkpoint beside coverage rows is not a certificate without the marker',
        ),
        pytest.param(
            'incremental', date(2026, 1, 1),
            dict(global_checkpoint='2026-06-30'),
            id='a new branch ignores the retired global checkpoint',
        ),
        pytest.param(
            'incremental', date(2022, 1, 1),
            dict(appointment=date(2023, 2, 10), checkpoint='2026-06-30', marker='2026-06-30',
                 coverage=(date(2022, 1, 1), date(2026, 6, 30)), drop_last_source=True),
            id='a missing source interval invalidates the marker',
        ),
        pytest.param(
            'refresh', date(2022, 1, 1),
            dict(checkpoint='2026-06-30'),
            id='refresh without historical coverage escalates to full',
        ),
        pytest.param('refresh', date(2022, 1, 1), dict(), id='refresh of a branch with no checkpoint at all'),
    ],
)
def test_company_window_escalates_to_full_history_when_the_branch_is_not_certified(
    monkeypatch, mode, history_start, case
):
    """A trailing slice must not certify a branch whose history, checkpoint or marker is missing."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', history_start)
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_LOOKBACK_DAYS', 2)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        if 'appointment' in case:
            db.add(Appointment(id=1, company_id=1, date=case['appointment']))
        if 'global_checkpoint' in case:
            db.add(SyncState(key=TRANSACTIONAL_STATE_KEY, value=case['global_checkpoint']))
        if 'checkpoint' in case:
            db.add(SyncState(key=transactional_state_key(1), value=case['checkpoint']))
        if 'marker' in case:
            db.add(SyncState(key=historical_coverage_state_key(1), value=case['marker']))
        if 'coverage' in case:
            sources = sync_pipeline.FULL_REFRESH_COVERAGE_SOURCES
            for source in sources[:-1] if case.get('drop_last_source') else sources:
                db.add(SyncSourceState(
                    company_id=1, source=source, period_start=case['coverage'][0], period_end=case['coverage'][1],
                ))
        db.commit()

        assert sync_pipeline.resolve_company_sync_window(db, date(2026, 7, 1), mode, 1) == (history_start, 'full')


def test_limited_window_marker_cannot_certify_complete_history(monkeypatch):
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2000, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        db.add(Appointment(id=1, company_id=1, date=date(2023, 2, 10)))
        db.add(SyncState(key=transactional_state_key(1), value='2026-06-30'))
        db.add(SyncState(
            key=historical_coverage_state_key(1),
            value='2026-06-30',
        ))
        for source in sync_pipeline.FULL_REFRESH_COVERAGE_SOURCES:
            db.add(SyncSourceState(
                company_id=1,
                source=source,
                period_start=date(2026, 6, 1),
                period_end=date(2026, 6, 30),
            ))
        db.commit()

        assert sync_pipeline.has_valid_historical_coverage_marker(db, 1) is False
        assert sync_pipeline.resolve_company_sync_window(
            db,
            date(2026, 7, 1),
            'incremental',
            1,
        ) == (date(2000, 1, 1), 'full')


def _certified_company(db, reporting_start=None):
    """A branch already carrying full historical coverage, as refresh mode requires."""
    db.add(Group(id=1, title='G1'))
    db.add(Company(
        id=1,
        title='Salon',
        group_id=1,
        external_id=10,
        portal_account_id=7,
        reporting_start_date=reporting_start,
    ))
    db.add(SyncState(key=transactional_state_key(1), value='2026-06-30'))
    db.add(SyncState(key=historical_coverage_state_key(1), value='2026-06-30'))
    for source in sync_pipeline.FULL_REFRESH_COVERAGE_SOURCES:
        db.add(SyncSourceState(
            company_id=1,
            source=source,
            period_start=reporting_start or date(2022, 1, 1),
            period_end=date(2026, 6, 30),
        ))
    db.commit()


def test_refresh_mode_reloads_rolling_window_for_certified_branch(monkeypatch):
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)

        assert sync_pipeline.resolve_company_sync_window(
            db, date(2026, 7, 1), 'refresh', 1
        ) == (date(2026, 4, 2), 'refresh')


def test_refresh_purge_keeps_history_when_appointments_run_past_the_window():
    """Appointments cover the schedule horizon, so their purge must reach it too.

    Invalidating only up to end_date leaves the future tail and makes the window a
    middle slice, which keeps just the newer side and drops the branch's history —
    the branch would then re-sync from scratch after every nightly refresh.
    """
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(SyncSourceState(
            company_id=1,
            source=sync_pipeline.APPOINTMENTS_SOURCE,
            period_start=date(2022, 1, 1),
            period_end=date(2026, 11, 1),
        ))
        db.commit()

        assert purge_full_refresh_window(
            db, 1, '2026-06-04', '2026-09-02', '2026-11-01'
        ) is True

        state = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': sync_pipeline.APPOINTMENTS_SOURCE},
        )
        assert (state.period_start, state.period_end) == (date(2022, 1, 1), date(2026, 6, 3))

        sync_pipeline.mark_sync_source_coverage(
            db, 1, sync_pipeline.APPOINTMENTS_SOURCE, '2026-06-04', '2026-11-01'
        )
        assert (state.period_start, state.period_end) == (date(2022, 1, 1), date(2026, 11, 1))


def test_refresh_window_falls_back_to_full_when_incremental_is_disabled(monkeypatch):
    """SYNC_INCREMENTAL=false is the kill switch for windowed reads; refresh obeys it too."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', False)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)

        assert sync_pipeline.resolve_company_sync_window(
            db, date(2026, 7, 1), 'refresh', 1
        ) == (date(2022, 1, 1), 'full')
        assert sync_pipeline.resolve_sync_window(date(2026, 7, 1), 'refresh') == (date(2022, 1, 1), 'full')


@pytest.mark.parametrize('mode', ['incremental', 'refresh'])
def test_disabled_incremental_reads_from_the_branch_reporting_start(monkeypatch, mode):
    """The kill switch gives every windowed mode the same full-history floor, the branch's own start."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2000, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', False)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db, reporting_start=date(2024, 3, 1))

        assert sync_pipeline.resolve_company_sync_window(
            db, date(2026, 7, 1), mode, 1
        ) == (date(2024, 3, 1), 'full')


def test_refresh_recertifies_coverage_even_when_a_coverageless_step_fails(monkeypatch):
    """Comments own no coverage, so their failure must not cost a full history pass.

    The marker asserts only that the coverage rows span the branch's history; tying its
    restore to every step meant one transient nightly error escalated the next run from
    a 90-day window to the whole history.
    """
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)

        credential = YClientsCredentialValue(
            id=11,
            title='Tenant credential',
            partner_token='partner',
            login='login',
            password='password',
            company_ids=(1,),
            portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)
        monkeypatch.setattr(sync_pipeline, 'sync_comments', lambda *_args, **_kwargs: False)

        result = execute_sync(mode='refresh', end_date=date(2026, 7, 1), portal_account_id=7)

        assert result['success'] is False
        assert db.get(
            SyncState, historical_coverage_state_key(1)
        ).value == '2026-07-01'
        # The transactional checkpoint still waits for a clean run.
        assert db.get(SyncState, transactional_state_key(1)).value == '2026-06-30'


def test_execute_sync_reuses_caller_supplied_database(monkeypatch):
    """sync_orchestrator.run_sync_job passes its own Database in; execute_sync must reuse it
    rather than calling init_database() again, which would open a second engine/pool mid-run
    (and, in production, silently repoint the module-level singleton other code reads from).
    """
    with sqlite_session_with_system([Group.__table__, Company.__table__, SyncState.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        db.commit()

        credential = YClientsCredentialValue(
            id=11,
            title='Tenant credential',
            partner_token='partner',
            login='login',
            password='password',
            company_ids=(1,),
            portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)

        def _must_not_be_called(*_args, **_kwargs):
            raise AssertionError('execute_sync must not call init_database() when database is supplied')

        monkeypatch.setattr(sync_pipeline, 'init_database', _must_not_be_called)

        result = execute_sync(
            mode='incremental',
            end_date=date(2026, 6, 30),
            portal_account_id=7,
            database=FakeSyncDatabase(db),
        )

        assert result['success'] is True


class EmptyYClientsAPI:
    """A branch with nothing in it: every listing answers an empty list."""

    last_dated_fetch_complete = True

    def __init__(self, partner_token, login, password, **_kwargs):
        self.login = login

    def authenticate(self):
        if self.login == 'broken':
            raise ValueError('not json')
        return True

    def get_groups(self):
        return [{'id': 1, 'title': 'G1', 'companies': [{'id': 10, 'title': 'Salon'}, {'id': 11, 'title': 'Salon 2'}]}]

    def __getattr__(self, name):
        if name.startswith('get_'):
            return lambda *_args, **_kwargs: []
        raise AttributeError(name)


def test_one_credentials_auth_exception_does_not_stop_the_other_tenants(monkeypatch):
    """A tenant whose auth raises (e.g. a non-JSON reply) is recorded as a failed step and skipped."""
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-sync-key')
    monkeypatch.setattr('data_sources.YClientsAPI', EmptyYClientsAPI)
    tables = [
        Group.__table__, Company.__table__, Client.__table__, Staff.__table__, StaffPositionMonth.__table__,
        ServiceCatalog.__table__, ServiceCategoryCatalog.__table__, AccountCatalog.__table__,
        GoodCatalog.__table__, GoodCategoryCatalog.__table__, Appointment.__table__, Transaction.__table__,
        FinancialTransaction.__table__, GoodTransaction.__table__, Comment.__table__, StaffSchedule.__table__,
        SyncState.__table__, SyncSourceState.__table__, YClientsCredential.__table__,
        YClientsCredentialCompany.__table__,
    ]
    with sqlite_session_with_system(tables) as db:
        db.add(Group(id=1, title='G1'))
        db.add_all([
            Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7),
            Company(id=2, title='Salon 2', group_id=1, external_id=11, portal_account_id=7),
        ])
        broken = new_credential(7, 'Broken tenant', 'p', 'broken', 'x')
        healthy = new_credential(7, 'Healthy tenant', 'p', 'fine', 'x')
        db.add_all([broken, healthy])
        db.flush()
        db.add_all([
            YClientsCredentialCompany(credential_id=broken.id, company_id=1),
            YClientsCredentialCompany(credential_id=healthy.id, company_id=2),
        ])
        broken_id, healthy_id = broken.id, healthy.id
        db.commit()
        monkeypatch.setattr(sync_pipeline, 'init_database', lambda *_args, **_kwargs: FakeSyncDatabase(db))

        result = execute_sync(mode='incremental', end_date=date(2026, 6, 30), portal_account_id=7)

        broken, healthy = db.get(YClientsCredential, broken_id), db.get(YClientsCredential, healthy_id)

        failed = [step for step in result['step_results'] if step['key'] == 'credentials_auth']
        assert len(failed) == 1 and failed[0]['success'] is False
        assert (broken.needs_reauth, broken.last_error) == (True, 'ValueError')
        assert healthy.needs_reauth is False
        # The tenant after the broken one still synced its branch; the broken one's branch was skipped.
        assert result['companies_count'] == 1
        assert db.get(SyncState, transactional_state_key(2)).value == '2026-06-30'
        assert db.get(SyncState, transactional_state_key(1)) is None


_REAL_UNDECRYPTABLE_CREDENTIALS = sync_pipeline._undecryptable_credentials


def test_credential_that_will_not_decrypt_is_recorded_as_a_failed_step(monkeypatch):
    """The loader drops it silently; without a step the tenant looked as healthy as the others."""
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, SyncState.__table__, YClientsCredential.__table__]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        now = datetime(2026, 6, 1, 10, 0)
        db.add(YClientsCredential(
            id=1, portal_account_id=8, title='Broken tenant', partner_token_encrypted='x', login_encrypted='x',
            password_encrypted='x', is_active=True, needs_reauth=True, created_at=now, updated_at=now,
        ))
        db.add(YClientsCredential(
            id=2, portal_account_id=8, title='Switched off', partner_token_encrypted='x', login_encrypted='x',
            password_encrypted='x', is_active=False, needs_reauth=False, created_at=now, updated_at=now,
        ))
        db.commit()

        healthy = YClientsCredentialValue(
            id=11, title='Healthy tenant', partner_token='p', login='l', password='x',
            company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, healthy)
        monkeypatch.setattr(sync_pipeline, '_undecryptable_credentials', _REAL_UNDECRYPTABLE_CREDENTIALS)

        result = execute_sync(mode='incremental', end_date=date(2026, 6, 30))

        failed = [step for step in result['step_results'] if step['key'] == 'credentials_decrypt']
        assert [(step['name'], step['success']) for step in failed] == [
            ('Credentials decrypt [#8 · Broken tenant]', False),
        ]
        # One tenant's problem is a warning on the run, not a verdict on the other tenants.
        assert result['success'] is True


def test_run_with_only_undecryptable_credentials_reports_them_in_its_result(monkeypatch):
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, SyncState.__table__, YClientsCredential.__table__]
    ) as db:
        now = datetime(2026, 6, 1, 10, 0)
        db.add(YClientsCredential(
            id=1, portal_account_id=8, title='Broken tenant', partner_token_encrypted='x', login_encrypted='x',
            password_encrypted='x', is_active=True, needs_reauth=True, created_at=now, updated_at=now,
        ))
        db.commit()
        patch_execute_sync_dependencies(monkeypatch, db, None)
        monkeypatch.setattr(sync_pipeline, 'load_active_credentials_sync', lambda *_a, **_k: [])
        monkeypatch.setattr(sync_pipeline, '_undecryptable_credentials', _REAL_UNDECRYPTABLE_CREDENTIALS)

        result = execute_sync(mode='incremental', end_date=date(2026, 6, 30), portal_account_id=8)

        assert result['completed'] is True and result['success'] is False
        assert [step['key'] for step in result['step_results']] == ['credentials_decrypt']


def test_execute_sync_does_not_certify_incomplete_historical_coverage(monkeypatch):
    with sqlite_session_with_system([Group.__table__, Company.__table__, SyncState.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        db.commit()

        credential = YClientsCredentialValue(
            id=11,
            title='Tenant credential',
            partner_token='partner',
            login='login',
            password='password',
            company_ids=(1,),
            portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)
        monkeypatch.setattr(
            sync_pipeline,
            'has_complete_historical_source_coverage',
            lambda *_args, **_kwargs: False,
        )

        result = execute_sync(
            mode='full',
            end_date=date(2026, 6, 30),
            portal_account_id=7,
        )

        assert result['success'] is True
        assert db.get(SyncState, transactional_state_key(1)).value == '2026-06-30'
        assert db.get(
            SyncState,
            historical_coverage_state_key(1),
        ) is None


def test_execute_sync_takes_today_from_the_utc_clock_not_the_host(monkeypatch):
    """Late evening UTC is already tomorrow in Moscow: the sync day must follow clock.utcnow()."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'utcnow', lambda: datetime(2026, 6, 30, 21, 30))
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        db.commit()
        credential = YClientsCredentialValue(
            id=11, title='Tenant credential', partner_token='partner', login='login', password='password',
            company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)

        result = execute_sync(mode='full', portal_account_id=7)

        assert result['success'] is True
        assert db.get(SyncState, transactional_state_key(1)).value == '2026-06-30'


def test_execute_sync_full_refreshes_a_new_company_and_leaves_the_retired_global_checkpoint_alone(monkeypatch):
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        db.add(SyncState(key=TRANSACTIONAL_STATE_KEY, value='2026-06-28'))
        db.commit()

        credential = YClientsCredentialValue(
            id=11,
            title='Tenant credential',
            partner_token='partner',
            login='login',
            password='password',
            company_ids=(1,),
            portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)

        result = execute_sync(mode='incremental', end_date=date(2026, 6, 30), portal_account_id=7)

        assert result['success'] is True
        assert result['mode'] == 'full'
        assert result['window_start'] == '2022-01-01'
        assert db.get(SyncState, TRANSACTIONAL_STATE_KEY).value == '2026-06-28'
        assert db.get(SyncState, transactional_state_key(1)).value == '2026-06-30'
        assert db.get(
            SyncState, historical_coverage_state_key(1)
        ).value == '2026-06-30'


ALL_SYNC_TABLES = [
    Group.__table__, Company.__table__, Client.__table__, Staff.__table__, StaffPositionMonth.__table__,
    ServiceCatalog.__table__, ServiceCategoryCatalog.__table__, AccountCatalog.__table__,
    GoodCatalog.__table__, GoodCategoryCatalog.__table__, Appointment.__table__, Transaction.__table__,
    FinancialTransaction.__table__, GoodTransaction.__table__, Comment.__table__, StaffSchedule.__table__,
    SyncState.__table__, SyncSourceState.__table__,
]


class WindowAPI:
    """An API whose only non-empty answers are the visits and payments of the refreshed window."""

    last_dated_fetch_complete = True

    def __init__(self, records, financial):
        self._records = records
        self._financial = financial

    def get_groups(self):
        return FakeSyncAPI().get_groups()

    def get_records(self, *_args, **_kwargs):
        return self._records

    def get_financial_transactions(self, *_args, **_kwargs):
        return self._financial

    def __getattr__(self, name):
        if name.startswith('get_'):
            return lambda *_args, **_kwargs: []
        raise AttributeError(name)


def test_execute_sync_refresh_purges_and_reloads_the_rolling_window(monkeypatch):
    """Refresh must drop its window like full, or it silently becomes append-only.

    Append-only would keep rows YClients has since deleted and let a closed month
    drift upwards, which is the whole reason the mode exists.
    """
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_DAYS', 60)

    with sqlite_session_with_system(ALL_SYNC_TABLES) as db:
        _certified_company(db)
        db.add_all([
            # Outside the 90-day window (starts 2026-04-02): must survive.
            FinancialTransaction(id=98, external_id=98, source_type='yclients', company_id=1,
                                 date=datetime(2026, 3, 1, 12), amount=1.0),
            Appointment(id=76, external_id=76, source_type='yclients', company_id=1, date=date(2026, 3, 1)),
            # Inside it and no longer in YClients: must go.
            FinancialTransaction(id=99, external_id=99, source_type='yclients', company_id=1,
                                 date=datetime(2026, 5, 10, 12), amount=2700.0),
            Appointment(id=77, external_id=77, source_type='yclients', company_id=1, date=date(2026, 5, 10)),
        ])
        db.commit()
        api = WindowAPI(
            records=[{'id': 78, 'date': '2026-05-11', 'datetime': '2026-05-11T10:00:00+0300', 'services': []}],
            financial=[{'id': 100, 'date': '2026-05-11 10:00:00', 'amount': 1000.0}],
        )
        credential = YClientsCredentialValue(
            id=11, title='Tenant credential', partner_token='partner', login='login', password='password',
            company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_credentials(monkeypatch, db, [credential], lambda _credential: api)

        result = execute_sync(mode='refresh', end_date=date(2026, 7, 1), portal_account_id=7)

        assert result['success'] is True
        assert result['mode'] == 'refresh'
        assert result['window_start'] == '2026-04-02'
        assert {row.external_id for row in db.query(FinancialTransaction)} == {98, 100}
        assert {row.external_id for row in db.query(Appointment)} == {76, 78}

        # The purge narrowed the coverage of the window and the reload widened it back, to the
        # schedule horizon for visits, so the branch is still certified for its whole history.
        def coverage(source):
            state = db.get(SyncSourceState, {'company_id': 1, 'source': source})
            return state.period_start, state.period_end

        assert coverage(PERSONAL_ACCOUNT_SOURCE) == (date(2022, 1, 1), date(2026, 7, 1))
        assert coverage(sync_pipeline.APPOINTMENTS_SOURCE) == (date(2022, 1, 1), date(2026, 8, 30))
        assert db.get(SyncState, transactional_state_key(1)).value == '2026-07-01'
        assert db.get(
            SyncState, historical_coverage_state_key(1)
        ).value == '2026-07-01'


def test_execute_sync_skips_credentials_without_assigned_companies(monkeypatch):
    with sqlite_session_with_system([Group.__table__, Company.__table__]) as db:
        credential = YClientsCredentialValue(
            id=1,
            title='Orphan credential',
            partner_token='partner',
            login='login',
            password='password',
            company_ids=(),
            portal_account_id=1,
        )
        monkeypatch.setattr(sync_pipeline, 'init_database', lambda *_args, **_kwargs: FakeSyncDatabase(db))
        monkeypatch.setattr(sync_pipeline, 'load_active_credentials_sync', lambda *_args, **_kwargs: [credential])
        monkeypatch.setattr(sync_pipeline, '_undecryptable_credentials', lambda *_a, **_k: [])
        monkeypatch.setattr(sync_pipeline, 'build_api_for_credential', lambda _credential: FakeSyncAPI())
        monkeypatch.setattr(sync_pipeline, 'mark_credential_success_sync', lambda *_args, **_kwargs: None)
        monkeypatch.setattr(sync_pipeline, 'mark_credential_failure_sync', lambda *_args, **_kwargs: None)

        result = execute_sync(mode='incremental', end_date=date(2026, 6, 30))

        assert result['success'] is False
        assert result['companies_count'] == 0
        company = db.query(Company).filter(
            Company.portal_account_id == 1,
            Company.source_type == 'yclients',
            Company.external_id == 10,
        ).one_or_none()
        assert company is not None


def test_checkpoint_steps_fail_when_source_is_unavailable():
    assert sync_records(FakeRecordsAPI(None), None, '1', db_company_id=1) is False
    assert sync_financial_transactions(FakeFinancialTransactionsAPI(None), None, '1', db_company_id=1) is False
    assert sync_goods_transactions(FakeGoodsTransactionsAPI(None), None, '1', db_company_id=1) is False
    assert sync_comments(FakeCommentsAPI(None), None, '1', db_company_id=1) is False


def test_empty_appointment_and_goods_windows_persist_source_coverage():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Appointment.__table__,
            GoodTransaction.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()

        assert sync_records(
            FakeRecordsAPI([]),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is True
        assert sync_goods_transactions(
            FakeGoodsTransactionsAPI([]),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is True

        appointment_state = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': 'appointments_detail'},
        )
        goods_state = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': 'goods_transactions_detail'},
        )
        assert (appointment_state.period_start, appointment_state.period_end) == (
            date(2025, 1, 1),
            date(2025, 1, 31),
        )
        assert (goods_state.period_start, goods_state.period_end) == (
            date(2025, 1, 1),
            date(2025, 1, 31),
        )


def test_source_coverage_does_not_bridge_disjoint_sync_windows():
    with sqlite_session_with_system([Group.__table__, Company.__table__, SyncSourceState.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()

        sync_pipeline.mark_sync_source_coverage(
            db, 1, 'appointments_detail', '2024-01-01', '2024-01-31'
        )
        db.commit()
        sync_pipeline.mark_sync_source_coverage(
            db, 1, 'appointments_detail', '2025-01-01', '2025-01-31'
        )
        db.commit()

        state = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': 'appointments_detail'},
        )
        assert (state.period_start, state.period_end) == (
            date(2025, 1, 1),
            date(2025, 1, 31),
        )


def test_sync_clients_scopes_external_id_by_internal_company():
    with sqlite_session_with_system([Group.__table__, Company.__table__, Client.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add_all([
            Company(id=1, title='Salon 1', group_id=1),
            Company(id=2, title='Salon 2', group_id=1),
        ])
        db.commit()

        payload = [{
            'id': 42,
            'name': 'Shared external client',
            'phone': '+100',
            'visits_count': 1,
        }]
        assert sync_clients(FakeClientsAPI(payload), db, '1', db_company_id=1) is True
        assert sync_clients(FakeClientsAPI(payload), db, '2', db_company_id=2) is True

        rows = db.query(Client).order_by(Client.company_id).all()
        assert [(row.company_id, row.source_type, row.external_id) for row in rows] == [
            (1, 'yclients', 42),
            (2, 'yclients', 42),
        ]
        assert rows[0].id != rows[1].id


def test_sync_clients_survives_a_client_repeated_in_the_listing():
    with sqlite_session_with_system([Group.__table__, Company.__table__, Client.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon 1', group_id=1))
        db.commit()

        payload = [{'id': 42, 'name': 'First'}, {'id': 7, 'name': 'Other'}, {'id': 42, 'name': 'Second'}]
        assert sync_clients(FakeClientsAPI(payload), db, '1', db_company_id=1) is True

        rows = {row.external_id: row.name for row in db.query(Client).all()}
        assert rows == {42: 'Second', 7: 'Other'}


class FakeGroupsAPI:
    def __init__(self, groups):
        self._groups = groups

    def get_groups(self):
        return self._groups


def test_sync_groups_and_companies_creates_updates_and_keeps_titles():
    with sqlite_session_with_system([Group.__table__, Company.__table__]) as db:
        db.add(Group(id=10, title='Stored group', external_id=10, portal_account_id=7))
        db.add(Company(
            id=500, title='Stored salon', group_id=10, external_id=500, portal_account_id=7, source_type='yclients',
        ))
        db.commit()
        groups = [{'id': 10, 'title': 'Net', 'companies': [
            {'id': 500, 'title': 'Salon', 'timezone': 'Europe/Moscow'},
            {'id': 501, 'title': 'New salon'},
        ]}]

        assert sync_pipeline.sync_groups_and_companies(FakeGroupsAPI(groups), db, 7) is True

        assert [(g.id, g.external_id, g.portal_account_id, g.title) for g in db.query(Group)] == [(10, 10, 7, 'Net')]
        rows = {c.external_id: c for c in db.query(Company)}
        assert (rows[500].id, rows[500].portal_account_id, rows[500].title) == (500, 7, 'Salon')
        assert (rows[501].group_id, rows[501].source_type, rows[501].title) == (10, 'yclients', 'New salon')

        # A later answer that omits titles keeps what is stored, for groups and companies alike.
        untitled = [{'id': 10, 'companies': [{'id': 500}, {'id': 501, 'title': ''}]}]
        assert sync_pipeline.sync_groups_and_companies(FakeGroupsAPI(untitled), db, 7) is True
        assert [g.title for g in db.query(Group)] == ['Net']
        assert sorted(c.title for c in db.query(Company)) == ['New salon', 'Salon']
        assert db.query(Company).count() == 2


class FakeAppTokenGroupsAPI(FakeGroupsAPI):
    app_token = 'app-jwt'


def test_an_application_token_that_sees_no_networks_keeps_the_stored_branches_and_does_not_fail_the_step():
    """YClients answers an application token with an empty list of networks: treated as a failure it would mark
    every hourly run of a healthy tenant with a warning."""
    with sqlite_session_with_system([Group.__table__, Company.__table__]) as db:
        db.add(Group(id=10, title='Net', external_id=10, portal_account_id=7))
        db.add(Company(
            id=500, title='Salon', group_id=10, external_id=500, portal_account_id=7, source_type='yclients',
        ))
        db.commit()

        assert sync_pipeline.sync_groups_and_companies(FakeAppTokenGroupsAPI([]), db, 7) is True
        assert [(c.external_id, c.title, c.group_id) for c in db.query(Company)] == [(500, 'Salon', 10)]

        # A request that failed is still a failure, and so is an empty answer to the old login.
        assert sync_pipeline.sync_groups_and_companies(FakeAppTokenGroupsAPI(None), db, 7) is False
        assert sync_pipeline.sync_groups_and_companies(FakeGroupsAPI([]), db, 7) is False


def test_execute_sync_reports_only_the_tokens_in_their_last_month(monkeypatch):
    """The line is the owner's only early warning: it must leave the run with its result, and a token with a
    year ahead of it must not add noise to every hourly message."""
    with sqlite_session_with_system([Group.__table__, Company.__table__]) as db:
        def credential(credential_id, expires_at):
            token = jwt.encode({'exp': int(expires_at.replace(tzinfo=UTC).timestamp())}, 'k' * 32, algorithm='HS256')
            return YClientsCredentialValue(
                id=credential_id, title=f'Net {credential_id}', partner_token='', login='', password='',
                company_ids=(), portal_account_id=credential_id, app_token=token,
            )

        credentials = [credential(1, datetime(2027, 1, 20)), credential(2, datetime(2027, 12, 27))]
        monkeypatch.setattr('yclients_credentials.utcnow', lambda: datetime(2027, 1, 1))
        monkeypatch.setattr(sync_pipeline, 'init_database', lambda *_args, **_kwargs: FakeSyncDatabase(db))
        monkeypatch.setattr(sync_pipeline, 'load_active_credentials_sync', lambda *_args, **_kwargs: credentials)
        monkeypatch.setattr(sync_pipeline, '_undecryptable_credentials', lambda *_a, **_k: [])
        monkeypatch.setattr(sync_pipeline, 'build_api_for_credential', lambda _credential: FakeSyncAPI())
        monkeypatch.setattr(sync_pipeline, 'mark_credential_success_sync', lambda *_args, **_kwargs: None)
        monkeypatch.setattr(sync_pipeline, 'mark_credential_failure_sync', lambda *_args, **_kwargs: None)

        result = execute_sync(mode='incremental', end_date=date(2026, 6, 30))

        (notice,) = result['notices']
        assert 'Net 1' in notice and '20.01.2027' in notice


def test_sync_records_uses_internal_client_and_appointment_keys():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Client.__table__,
            Staff.__table__,
            Appointment.__table__,
            Transaction.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add_all([
            Company(id=1, title='Salon', group_id=1),
            Staff(id=100, external_id=7, source_type='yclients', name='Record staff', company_id=1),
        ])
        db.commit()

        records = [{
            'id': 500,
            'client': {'id': 42, 'name': 'Record client'},
            'staff_id': 7,
            'date': '2025-01-10',
            'datetime': '2025-01-10T10:00:00+0300',
            'services': [{'id': 10, 'title': 'Cut', 'cost': 1000.0}],
        }]

        assert sync_records(FakeRecordsAPI(records), db, '1', db_company_id=1) is True

        client = db.query(Client).filter(Client.company_id == 1, Client.external_id == 42).one()
        appointment = db.query(Appointment).filter(Appointment.company_id == 1, Appointment.external_id == 500).one()
        transaction = db.query(Transaction).one()

        assert appointment.client_id == client.id
        assert appointment.staff_id == 100
        assert appointment.id != appointment.external_id
        assert transaction.appointment_id == appointment.id


def test_sync_records_does_not_use_cross_tenant_staff_fallback():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Client.__table__,
            Staff.__table__,
            Appointment.__table__,
            Transaction.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add_all([
            Company(id=1, title='Salon', group_id=1),
            Company(id=2, title='Other salon', group_id=1),
            Staff(id=7, external_id=7, source_type='yclients', name='Other staff', company_id=2),
        ])
        db.commit()

        records = [{
            'id': 500,
            'client': {'id': 42, 'name': 'Record client'},
            'staff_id': 7,
            'date': '2025-01-10',
            'datetime': '2025-01-10T10:00:00+0300',
            'services': [{'id': 10, 'title': 'Cut', 'cost': 1000.0}],
        }]

        assert sync_records(FakeRecordsAPI(records), db, '1', db_company_id=1) is True

        appointment = db.query(Appointment).filter(Appointment.company_id == 1, Appointment.external_id == 500).one()
        assert appointment.staff_id is None


def test_sync_financial_transactions_coerces_blank_numeric_fields():
    """Historical YClients rows send '' for optional numeric fields.

    Postgres rejects '' for an integer column, which aborted the whole financial
    step of a full historical pass and left the branch with no financial rows at
    all after the full-refresh purge had already deleted them.
    """
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Client.__table__,
            Staff.__table__,
            FinancialTransaction.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()

        # Shape taken from a production row.
        api = FakeFinancialTransactionsAPI([{
            'id': 9001,
            'date': '2018-11-25 19:27:44',
            'amount': -43881,
            'document_id': '',
            'expense': {'id': '', 'title': ''},
            'account': {'id': 9002},
            'record_id': '',
            'visit_id': '',
            'sold_item_id': '',
        }])
        assert sync_financial_transactions(
            api, db, '1', start_date='2018-01-01', end_date='2018-12-31', db_company_id=1
        ) is True

        transaction = db.get(FinancialTransaction, 9001)
        for field in ('expense_id', 'document_id', 'record_id', 'visit_id', 'sold_item_id'):
            assert getattr(transaction, field) is None, field
        assert transaction.account_id == 9002
        state = db.get(SyncSourceState, {'company_id': 1, 'source': PERSONAL_ACCOUNT_SOURCE})
        assert (state.period_start, state.period_end) == (date(2018, 1, 1), date(2018, 12, 31))


def test_purge_appointment_window_cascades_to_transactions():
    """purge_appointment_window must delete the Transaction rows under each purged appointment.

    purge_source_window only ever clears the table it is pointed at; it has
    no notion of a dependent row in another table. Transaction is exactly that for
    Appointment, so the cascade is hand-written in purge_appointment_window and needs its
    own coverage — rows outside the window, and a counter sale with no appointment at all
    (see commit 6b5878d), must both survive untouched.
    """
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Appointment.__table__,
            Transaction.__table__,
            SyncState.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Company(id=2, title='Other salon', group_id=1))
        db.add_all([
            Appointment(id=1, company_id=1, date=date(2025, 1, 10), attendance=1),
            Appointment(id=2, company_id=1, date=date(2025, 1, 15), attendance=1),
            Appointment(id=3, company_id=1, date=date(2025, 2, 1), attendance=1),
            Appointment(id=5, company_id=2, date=date(2025, 1, 10), attendance=1),
        ])
        db.add_all([
            Transaction(id=1, appointment_id=1, company_id=1, service_title='Haircut', cost=100.0),
            Transaction(id=2, appointment_id=2, company_id=1, service_title='Color', cost=200.0),
            Transaction(id=3, appointment_id=3, company_id=1, service_title='Beard', cost=50.0),
            Transaction(id=4, appointment_id=None, company_id=1, service_title='Retail', cost=30.0),
            Transaction(id=5, appointment_id=5, company_id=2, service_title='Haircut', cost=100.0),
        ])
        db.commit()

        deleted_appointments, deleted_transactions = purge_appointment_window(
            db, 1, '2025-01-01', '2025-01-31',
        )
        db.commit()

        assert (deleted_appointments, deleted_transactions) == (2, 2)
        assert {row.id for row in db.query(Appointment).all()} == {3, 5}
        assert {row.id for row in db.query(Transaction).all()} == {3, 4, 5}


@pytest.mark.parametrize(
    ('fn_name', 'fake_api', 'model'),
    [
        ('sync_financial_transactions', FakeFinancialTransactionsAPI, FinancialTransaction),
        ('sync_goods_transactions', FakeGoodsTransactionsAPI, GoodTransaction),
        ('sync_comments', FakeCommentsAPI, Comment),
    ],
)
def test_incremental_pass_drops_rows_yclients_no_longer_returns(fn_name, fake_api, model):
    """A goods sale entered twice and deleted once stayed in the day's report until the night.

    The window's days are the branch's own (UTC+5, not the Moscow default): 04.06 19:30 UTC is
    already 05.06 there, and 30.06 19:30 UTC is 01.07, outside the window. The first day of the
    window is spared, and so are rows of another branch, without an id or from another source.
    """
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, timezone='Asia/Yekaterinburg'))
        db.add(Company(id=2, title='Other', group_id=1, external_id=20, timezone='Asia/Yekaterinburg'))
        db.add_all([
            model(id=101, company_id=1, external_id=1, date=datetime(2026, 6, 11, 7, 0)),
            model(id=102, company_id=1, external_id=2, date=datetime(2026, 6, 11, 8, 0)),
            model(id=103, company_id=1, external_id=3, date=datetime(2026, 6, 4, 10, 0)),
            model(id=104, company_id=1, external_id=4, date=datetime(2026, 6, 4, 19, 30)),
            model(id=105, company_id=1, external_id=5, date=datetime(2026, 6, 30, 19, 30)),
            model(id=106, company_id=2, external_id=6, date=datetime(2026, 6, 11, 7, 0)),
            model(id=107, company_id=1, external_id=None, date=datetime(2026, 6, 11, 7, 0)),
            model(id=108, company_id=1, external_id=8, source_type='portal', date=datetime(2026, 6, 11, 7, 0)),
        ])
        db.commit()

        assert getattr(sync_pipeline, fn_name)(
            fake_api([{'id': 1, 'date': '2026-06-11 12:00:00+05:00', 'amount': 1}]), db, '10',
            start_date='2026-06-04', end_date='2026-06-30', db_company_id=1,
        ) is True

        assert {row.id for row in db.query(model).all()} == {101, 103, 105, 106, 107, 108}


def test_incremental_pass_drops_vanished_appointments_with_their_services():
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES + [Transaction.__table__, Staff.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add_all([
            Appointment(id=1, company_id=1, external_id=71, date=date(2026, 6, 11), attendance=1),
            Appointment(id=2, company_id=1, external_id=72, date=date(2026, 6, 11), attendance=1),
            Appointment(id=3, company_id=1, external_id=73, date=date(2026, 6, 4), attendance=1),
            Appointment(id=4, company_id=1, external_id=74, date=date(2026, 7, 1), attendance=0),
        ])
        db.add_all([
            Transaction(id=1, appointment_id=2, company_id=1, service_title='Haircut', cost=100.0),
            Transaction(id=2, appointment_id=3, company_id=1, service_title='Beard', cost=50.0),
            Transaction(id=3, appointment_id=None, company_id=1, service_title='Retail', cost=30.0),
        ])
        db.commit()

        assert sync_records(
            FakeRecordsAPI([{'id': 71, 'date': '2026-06-11 10:00:00', 'attendance': 1, 'services': []}]),
            db, '10', start_date='2026-06-04', end_date='2026-06-30', db_company_id=1,
        ) is True

        assert {row.external_id for row in db.query(Appointment).all()} == {71, 73, 74}
        assert {row.id for row in db.query(Transaction).all()} == {2, 3}


def test_one_day_incremental_window_drops_nothing():
    """The only day is the window's first one, which is never reconciled."""
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(GoodTransaction(id=1, company_id=1, external_id=55, date=datetime(2026, 6, 10, 9, 0)))
        db.commit()

        assert sync_goods_transactions(
            FakeGoodsTransactionsAPI([{'id': 56, 'date': '2026-06-10 13:00:00+03:00'}]), db, '10',
            start_date='2026-06-10', end_date='2026-06-10', db_company_id=1,
        ) is True

        assert {row.external_id for row in db.query(GoodTransaction).all()} == {55, 56}


WINDOW_RELOADS = {
    # source: (step, fake API with the reload, model, name in sync_pipeline that runs after the old rows are deleted)
    'payments': (
        sync_financial_transactions,
        FakeFinancialTransactionsAPI([{'id': 501, 'date': '2025-01-11 12:00:00', 'amount': 200.0}]),
        FinancialTransaction,
        'mark_sync_source_coverage',
    ),
    'visits': (
        sync_records,
        FakeRecordsAPI([{'id': 501, 'date': '2025-01-11 12:00:00', 'attendance': 1, 'services': []}]),
        Appointment,
        'mark_sync_source_coverage',
    ),
    'goods': (
        sync_goods_transactions,
        FakeGoodsTransactionsAPI([{'id': 501, 'date': '2025-01-11 12:00:00'}]),
        GoodTransaction,
        'mark_sync_source_coverage',
    ),
    # Comments own no coverage row, so their reload is broken at the staff lookup.
    'comments': (
        sync_comments,
        FakeCommentsAPI([{'id': 501, 'date': '2025-01-11 12:00:00', 'text': 'New'}]),
        Comment,
        '_load_staff_map',
    ),
}


@pytest.mark.parametrize('source', WINDOW_RELOADS)
def test_failed_reload_rolls_back_its_own_purge(monkeypatch, source):
    """A source that cannot finish its reload keeps the rows it was about to replace.

    This is the regression that emptied every branch's financial history: the purge
    was committed on its own, then the reload aborted on an id past int4.
    """
    step, fake_api, model, late_call = WINDOW_RELOADS[source]

    def reload(db):
        return step(
            fake_api, db, '10', start_date='2025-01-01', end_date='2025-01-31', full_refresh=True, db_company_id=1
        )

    def external_ids(db):
        return [row.external_id for row in db.query(model).order_by(model.external_id)]

    with sqlite_session_with_system(
        TRANSACTIONAL_WINDOW_TABLES + [Client.__table__, Staff.__table__, Transaction.__table__]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        day = date(2025, 1, 10) if model is Appointment else datetime(2025, 1, 10, 12)
        db.add(model(id=500, external_id=500, company_id=1, date=day))
        db.flush()
        if model is Appointment:
            db.add(Transaction(id=1, appointment_id=500, company_id=1, service_title='Haircut', cost=100.0))
        db.commit()

        with monkeypatch.context() as broken:
            def explode(*_args, **_kwargs):
                raise RuntimeError('reload failed after the window was dropped')

            broken.setattr(sync_pipeline, late_call, explode)
            assert reload(db) is False

        assert external_ids(db) == [500]
        if model is Appointment:
            assert [row.appointment_id for row in db.query(Transaction)] == [500]

        # The same reload unbroken does replace the row: without this the test would also pass if nothing were purged.
        assert reload(db) is True
        assert external_ids(db) == [501]


def test_a_step_that_fails_inside_logs_where_it_failed(capsys):
    """A `KeyError` message is one word: the log has to lead to the line, and keep the ✗ the summary looks for."""
    with sqlite_session_with_system([Group.__table__, Company.__table__, GoodCatalog.__table__]) as db:
        class BrokenApi:
            def get_goods(self, company_id):
                return ['not a dict']

        assert sync_goods(BrokenApi(), db, '1', db_company_id=1) is False

    captured = capsys.readouterr()
    assert '✗' in captured.out
    assert 'Traceback' in captured.err and 'AttributeError' in captured.err


def test_sync_records_tolerates_a_record_repeated_across_pages():
    """A long paginated fetch can return the same record twice as upstream rows shift."""
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Client.__table__,
            Staff.__table__,
            Appointment.__table__,
            Transaction.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()

        duplicated = {'id': 108295673, 'date': '2019-05-18', 'attendance': 1, 'services': []}
        assert sync_records(
            FakeRecordsAPI([duplicated, dict(duplicated)]),
            db,
            '1',
            start_date='2019-01-01',
            end_date='2019-12-31',
            full_refresh=True,
            db_company_id=1,
        ) is True

        saved = db.query(Appointment).all()
        assert [row.external_id for row in saved] == [108295673]


def test_sync_comments_tolerates_a_comment_repeated_across_pages():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Staff.__table__,
            Comment.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()

        duplicated = {'id': 50317470, 'date': '2026-07-26 11:13:28', 'rating': 5}
        assert sync_comments(
            FakeCommentsAPI([duplicated, dict(duplicated)]),
            db,
            '1',
            start_date='2026-07-01',
            end_date='2026-07-31',
            full_refresh=True,
            db_company_id=1,
        ) is True

        saved = db.query(Comment).all()
        assert [row.external_id for row in saved] == [50317470]


def test_bigint_columns_are_bigint_on_postgres():
    """SQLite keeps INTEGER primary keys for rowid autoincrement; PostgreSQL must not."""
    from sqlalchemy.dialects import postgresql, sqlite

    pg = postgresql.dialect()
    assert 'BIGINT' in FinancialTransaction.__table__.c.id.type.compile(pg)
    assert 'BIGINT' in FinancialTransaction.__table__.c.document_id.type.compile(pg)
    assert 'BIGINT' in GoodTransaction.__table__.c.document_id.type.compile(pg)
    assert 'BIGINT' in Appointment.__table__.c.id.type.compile(pg)
    assert 'BIGINT' in Appointment.__table__.c.external_id.type.compile(pg)
    assert 'BIGINT' in Comment.__table__.c.record_id.type.compile(pg)
    assert 'BIGINT' in Transaction.__table__.c.appointment_id.type.compile(pg)

    lite = sqlite.dialect()
    assert Appointment.__table__.c.id.type.compile(lite) == 'INTEGER'


def test_full_refresh_purge_invalidates_coverage_but_deletes_no_fact_row_until_each_source_succeeds():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Appointment.__table__,
            Transaction.__table__,
            FinancialTransaction.__table__,
            GoodTransaction.__table__,
            Comment.__table__,
            StaffSchedule.__table__,
            SyncState.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add_all([
            Appointment(id=1, company_id=1, date=date(2025, 1, 10), attendance=1),
            FinancialTransaction(
                id=1,
                company_id=1,
                date=datetime(2025, 1, 10, 12),
                amount=100.0,
            ),
            GoodTransaction(id=1, company_id=1, date=datetime(2025, 1, 10, 12), cost=20),
            Comment(id=1, company_id=1, date=datetime(2025, 1, 10, 12), rating=5),
            SyncSourceState(
                company_id=1,
                source=sync_pipeline.APPOINTMENTS_SOURCE,
                period_start=date(2025, 1, 1),
                period_end=date(2025, 1, 31),
            ),
            SyncSourceState(
                company_id=1,
                source=PERSONAL_ACCOUNT_SOURCE,
                period_start=date(2025, 1, 1),
                period_end=date(2025, 1, 31),
            ),
            SyncSourceState(
                company_id=1,
                source=sync_pipeline.GOODS_TRANSACTIONS_SOURCE,
                period_start=date(2025, 1, 1),
                period_end=date(2025, 1, 31),
            ),
            SyncState(
                key=transactional_state_key(1),
                value='2025-01-31',
            ),
            SyncState(
                key=historical_coverage_state_key(1),
                value='2025-01-31',
            ),
        ])
        db.commit()

        assert purge_full_refresh_window(
            db,
            1,
            '2025-01-01',
            '2025-01-31',
            '2025-01-31',
        ) is True
        assert db.query(SyncSourceState).count() == 0
        assert db.get(
            SyncState, historical_coverage_state_key(1)
        ) is None
        assert db.query(Appointment).count() == 1
        assert db.query(FinancialTransaction).count() == 1
        assert db.query(GoodTransaction).count() == 1
        assert db.query(Comment).count() == 1

        assert sync_records(
            FakeRecordsAPI([]),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is True
        assert sync_financial_transactions(
            FakeFinancialTransactionsAPI(None),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is False

        appointment_state = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': sync_pipeline.APPOINTMENTS_SOURCE},
        )
        financial_state = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': PERSONAL_ACCOUNT_SOURCE},
        )
        assert (appointment_state.period_start, appointment_state.period_end) == (
            date(2025, 1, 1),
            date(2025, 1, 31),
        )
        assert financial_state is None
        assert sync_pipeline.resolve_company_sync_window(
            db,
            date(2025, 2, 1),
            'incremental',
            1,
        )[1] == 'full'


def test_sync_staff_schedules_uses_internal_staff_id_for_tenant_scoped_staff():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Staff.__table__,
            StaffSchedule.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Staff(id=100, external_id=7, source_type='yclients', name='Master', company_id=1))
        db.commit()

        api = FakeSchedulesAPI([
            {'staff_id': 7, 'date': '2025-01-10', 'slots': [{'from': '09:00', 'to': '10:00'}]},
        ])

        assert sync_pipeline.sync_staff_schedules(
            api,
            db,
            '1',
            start_date='2025-01-10',
            end_date='2025-01-10',
            db_company_id=1,
        ) is True

        schedule = db.query(StaffSchedule).one()
        assert schedule.staff_id == 100
        coverage = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': STAFF_SCHEDULE_SOURCE},
        )
        assert (coverage.period_start, coverage.period_end) == (
            date(2025, 1, 10),
            date(2025, 1, 10),
        )


def test_sync_staff_schedules_deduplicates_slots_and_keeps_past_days_on_empty_answer():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Staff.__table__,
            StaffSchedule.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Company(id=2, title='Other salon', group_id=1))
        db.add(Staff(id=100, external_id=7, source_type='yclients', name='Admin', company_id=1))
        db.add(Staff(id=200, external_id=8, source_type='yclients', name='Other admin', company_id=2))
        db.add(StaffSchedule(staff_id=200, date=date(2025, 1, 10), slot_from=time(9), slot_to=time(18), company_id=2))
        db.commit()

        duplicated = {
            'staff_id': 7,
            'date': '2025-01-10',
            'slots': [
                {'from': '09:00', 'to': '18:00'},
                {'from': '09:00', 'to': '18:00'},
            ],
        }
        assert sync_pipeline.sync_staff_schedules(
            FakeSchedulesAPI([duplicated, dict(duplicated)]),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is True
        # Replacing this branch's window leaves the other branch's shifts alone.
        assert sorted(row.company_id for row in db.query(StaffSchedule)) == [1, 2]

        assert sync_pipeline.sync_staff_schedules(
            FakeSchedulesAPI([]),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is True
        assert sorted(row.company_id for row in db.query(StaffSchedule)) == [1, 2]
        coverage = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': STAFF_SCHEDULE_SOURCE},
        )
        assert (coverage.period_start, coverage.period_end) == (
            date(2025, 1, 1),
            date(2025, 1, 31),
        )


def test_sync_staff_schedules_empty_answer_clears_only_days_from_branch_today():
    with sqlite_session_with_system([
            Group.__table__,
            Company.__table__,
            Staff.__table__,
            StaffSchedule.__table__,
            SyncSourceState.__table__,
        ]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Staff(id=100, external_id=7, source_type='yclients', name='Admin', company_id=1))
        db.commit()
        today = sync_pipeline._branch_today(db, 1)
        days = [today - timedelta(days=3), today, today + timedelta(days=2)]
        for day in days:
            db.add(StaffSchedule(staff_id=100, date=day, slot_from=time(9), slot_to=time(18), company_id=1))
        db.commit()

        assert sync_pipeline.sync_staff_schedules(
            FakeSchedulesAPI([]),
            db,
            '1',
            start_date=(today - timedelta(days=5)).isoformat(),
            end_date=(today + timedelta(days=5)).isoformat(),
            db_company_id=1,
        ) is True
        assert [row.date for row in db.query(StaffSchedule).order_by(StaffSchedule.date)] == days[:1]

        assert sync_pipeline.sync_staff_schedules(
            FakeSchedulesAPI([{'staff_id': 7, 'date': today.isoformat(), 'slots': []}]),
            db,
            '1',
            start_date=(today - timedelta(days=5)).isoformat(),
            end_date=(today + timedelta(days=5)).isoformat(),
            db_company_id=1,
        ) is True
        # A non-empty answer is an authoritative statement about the whole window.
        assert db.query(StaffSchedule).count() == 0


def test_sync_staff_schedules_preserves_data_when_source_is_unavailable():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Staff.__table__,
            StaffSchedule.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Staff(id=100, external_id=7, source_type='yclients', name='Admin', company_id=1))
        db.add(
            StaffSchedule(
                staff_id=100,
                date=date(2025, 1, 10),
                slot_from=time(9),
                slot_to=time(18),
                company_id=1,
            )
        )
        db.commit()

        assert sync_pipeline.sync_staff_schedules(
            FakeSchedulesAPI(None),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is False
        assert db.query(StaffSchedule).count() == 1
        assert db.query(SyncSourceState).count() == 0


class RecordingSchedulesAPI(FakeSyncAPI):
    """One shift on the first day of every window asked for; a window start in `unavailable` gets no answer."""

    def __init__(self, unavailable=()):
        self.windows = []
        self.unavailable = set(unavailable)

    def get_staff_schedule(self, company_id, start_date=None, end_date=None):
        self.windows.append((start_date, end_date))
        if start_date in self.unavailable:
            return None
        return [{'staff_id': 7, 'date': start_date, 'slots': [{'from': '10:00', 'to': '22:00'}]}]


SCHEDULE_HISTORY_TABLES = [
    Group.__table__,
    Company.__table__,
    Staff.__table__,
    Appointment.__table__,
    StaffSchedule.__table__,
    SyncState.__table__,
    SyncSourceState.__table__,
]


def _seed_schedule_history_branch(db, **company):
    db.add(Group(id=1, title='G1'))
    db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7, **company))
    db.add(Staff(id=100, external_id=7, source_type='yclients', name='Admin', company_id=1))
    db.commit()


def _first_pass_schedules(api, db):
    """What the regular step leaves on a branch's first pass: today (29.09.2026) and the days ahead."""
    assert sync_pipeline.sync_staff_schedules(
        api, db, '10', start_date='2026-09-29', end_date='2026-11-28', db_company_id=1,
    ) is True
    api.windows.clear()


def _schedule_coverage(db):
    state = db.get(SyncSourceState, {'company_id': 1, 'source': STAFF_SCHEDULE_SOURCE})
    return state.period_start, state.period_end


def test_a_new_branch_reads_its_past_shifts_once_and_the_next_pass_reads_nothing(monkeypatch):
    """Without the past shifts the administrator figures of the months before the connection stay incomplete."""
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_HISTORY_CHUNK_DAYS', 31)
    with sqlite_session_with_system(SCHEDULE_HISTORY_TABLES) as db:
        _seed_schedule_history_branch(db, reporting_start_date=date(2026, 6, 10))
        api = RecordingSchedulesAPI()
        _first_pass_schedules(api, db)

        assert sync_pipeline.sync_staff_schedule_history(api, db, '10', end_date='2026-09-29', db_company_id=1) is True

        # Newest first, so each window touches the stored interval and extends it; the dashboard asks for the day
        # before the first reportable one, so that day is read too.
        assert api.windows == [
            ('2026-08-29', '2026-09-28'),
            ('2026-07-29', '2026-08-28'),
            ('2026-06-28', '2026-07-28'),
            ('2026-06-09', '2026-06-27'),
        ]
        assert _schedule_coverage(db) == (date(2026, 6, 9), date(2026, 11, 28))
        assert sorted(row.date for row in db.query(StaffSchedule)) == [
            date(2026, 6, 9), date(2026, 6, 28), date(2026, 7, 29), date(2026, 8, 29), date(2026, 9, 29),
        ]

        api.windows.clear()
        assert sync_pipeline.sync_staff_schedule_history(api, db, '10', end_date='2026-10-06', db_company_id=1) is True
        assert api.windows == []


def test_a_history_pass_that_stopped_half_way_is_continued_by_the_next_one(monkeypatch):
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_HISTORY_CHUNK_DAYS', 31)
    with sqlite_session_with_system(SCHEDULE_HISTORY_TABLES) as db:
        _seed_schedule_history_branch(db, reporting_start_date=date(2026, 6, 10))
        api = RecordingSchedulesAPI(unavailable={'2026-07-29'})
        _first_pass_schedules(api, db)

        assert sync_pipeline.sync_staff_schedule_history(api, db, '10', end_date='2026-09-29', db_company_id=1) is False

        assert api.windows == [('2026-08-29', '2026-09-28'), ('2026-07-29', '2026-08-28')]
        # The months that were read are advertised, the unread ones are not: the dashboard still calls those incomplete.
        assert _schedule_coverage(db) == (date(2026, 8, 29), date(2026, 11, 28))

        api.unavailable.clear()
        api.windows.clear()
        assert sync_pipeline.sync_staff_schedule_history(api, db, '10', end_date='2026-10-06', db_company_id=1) is True
        assert api.windows[0] == ('2026-07-29', '2026-08-28')
        assert _schedule_coverage(db)[0] == date(2026, 6, 9)


def test_a_branch_without_a_reporting_start_reads_back_to_the_day_before_its_first_visit(monkeypatch):
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_HISTORY_CHUNK_DAYS', 31)
    with sqlite_session_with_system(SCHEDULE_HISTORY_TABLES) as db:
        _seed_schedule_history_branch(db)
        db.add(Appointment(id=1, company_id=1, date=date(2026, 9, 10)))
        db.add(Appointment(id=2, company_id=1, date=date(2026, 9, 20)))
        db.commit()
        api = RecordingSchedulesAPI()
        _first_pass_schedules(api, db)

        assert sync_pipeline.sync_staff_schedule_history(api, db, '10', end_date='2026-09-29', db_company_id=1) is True

        assert api.windows == [('2026-09-09', '2026-09-28')]
        assert _schedule_coverage(db)[0] == date(2026, 9, 9)


def test_the_first_pass_of_a_branch_loads_its_past_shifts_and_the_next_passes_do_not_ask_again(monkeypatch):
    real_steps = {
        name: getattr(sync_pipeline, name) for name in ('sync_staff_schedules', 'sync_staff_schedule_history')
    }
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_DAYS', 60)
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_HISTORY_CHUNK_DAYS', 31)
    with sqlite_session_with_system(SCHEDULE_HISTORY_TABLES) as db:
        _seed_schedule_history_branch(db, reporting_start_date=date(2026, 8, 20))
        credential = YClientsCredentialValue(
            id=11, title='Tenant credential', partner_token='partner', login='login', password='password',
            company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)
        for name, step in real_steps.items():
            monkeypatch.setattr(sync_pipeline, name, step)
        api = RecordingSchedulesAPI()
        monkeypatch.setattr(sync_pipeline, 'build_api_for_credential', lambda _credential: api)

        # A branch without a checkpoint goes through its whole history whatever mode was asked for.
        first = execute_sync(mode='incremental', end_date=date(2026, 9, 29), portal_account_id=7)

        assert all(item['success'] for item in first['step_results'])
        assert _schedule_coverage(db) == (date(2026, 8, 19), date(2026, 11, 28))
        assert api.windows == [('2026-09-29', '2026-11-28'), ('2026-08-29', '2026-09-28'), ('2026-08-19', '2026-08-28')]

        api.windows.clear()
        for mode in ('incremental', 'full'):
            execute_sync(mode=mode, end_date=date(2026, 9, 30), portal_account_id=7)
        # Today and the days ahead, as before: the past is read once per branch, not once per pass.
        assert api.windows == [('2026-09-30', '2026-11-29'), ('2026-09-30', '2026-11-29')]


class EveningUTCScheduleAPI(FakeSyncAPI):
    """YClients between 20:00 UTC and midnight UTC: the answer starts a day before start_date."""

    def get_staff_schedule(self, company_id, start_date=None, end_date=None):
        first_day = date.fromisoformat(start_date) - timedelta(days=1)
        return [
            {
                'staff_id': 7,
                'date': (first_day + timedelta(days=offset)).isoformat(),
                'slots': [{'from': '10:00', 'to': '22:00'}],
            }
            for offset in range(3)
        ]


def test_evening_utc_sync_ignores_the_day_yclients_adds_before_the_schedule_window(monkeypatch):
    """Rejecting that day failed the step on every branch once a day; storing it doubled the
    slots an earlier run had already written for it, because it lies outside the replaced window.
    """
    real_sync_staff_schedules = sync_pipeline.sync_staff_schedules
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_DAYS', 60)
    tables = [
        Group.__table__,
        Company.__table__,
        Staff.__table__,
        StaffSchedule.__table__,
        SyncState.__table__,
        SyncSourceState.__table__,
    ]
    with sqlite_session_with_system(tables) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
        db.add(Staff(id=100, external_id=7, source_type='yclients', name='Admin', company_id=1))
        db.add(StaffSchedule(staff_id=100, date=date(2026, 9, 28), slot_from=time(10), slot_to=time(22), company_id=1))
        db.add(StaffSchedule(staff_id=100, date=date(2026, 9, 29), slot_from=time(9), slot_to=time(21), company_id=1))
        db.commit()

        credential = YClientsCredentialValue(
            id=11,
            title='Tenant credential',
            partner_token='partner',
            login='login',
            password='password',
            company_ids=(1,),
            portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)
        monkeypatch.setattr(sync_pipeline, 'sync_staff_schedules', real_sync_staff_schedules)
        monkeypatch.setattr(sync_pipeline, 'build_api_for_credential', lambda _credential: EveningUTCScheduleAPI())

        # date.today() of the UTC sync container at 2026-09-29 20:00 UTC (23:00 in Moscow).
        result = execute_sync(mode='incremental', end_date=date(2026, 9, 29), portal_account_id=7)

        schedule_steps = [
            item for item in result['step_results'] if item['name'].startswith('Графики сотрудников')
        ]
        assert [item['success'] for item in schedule_steps] == [True]
        assert sorted((row.date, row.slot_from) for row in db.query(StaffSchedule)) == [
            (date(2026, 9, 28), time(10)),
            (date(2026, 9, 29), time(10)),
            (date(2026, 9, 30), time(10)),
        ]
        coverage = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': STAFF_SCHEDULE_SOURCE},
        )
        assert (coverage.period_start, coverage.period_end) == (date(2026, 9, 29), date(2026, 11, 28))


@pytest.mark.parametrize(
    'payload',
    [
        [{'staff_id': 999, 'date': '2025-01-10', 'slots': [{'from': '09:00', 'to': '18:00'}]}],
        [{'staff_id': 7, 'date': '2025-01-10', 'slots': [{'from': 'bad', 'to': '18:00'}]}],
        [{'staff_id': 7, 'date': '2024-12-30', 'slots': [{'from': '09:00', 'to': '18:00'}]}],
        [{'staff_id': 7, 'date': '2025-02-01', 'slots': [{'from': '09:00', 'to': '18:00'}]}],
    ],
)
def test_sync_staff_schedules_rejects_unusable_snapshot_before_replacement(payload):
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            Staff.__table__,
            StaffSchedule.__table__,
            SyncSourceState.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Staff(id=100, external_id=7, source_type='yclients', name='Admin', company_id=1))
        db.add(
            StaffSchedule(
                staff_id=100,
                date=date(2025, 1, 10),
                slot_from=time(10),
                slot_to=time(22),
                company_id=1,
            )
        )
        db.commit()

        assert sync_pipeline.sync_staff_schedules(
            FakeSchedulesAPI(payload),
            db,
            '1',
            start_date='2025-01-01',
            end_date='2025-01-31',
            db_company_id=1,
        ) is False

        schedule = db.query(StaffSchedule).one()
        assert (schedule.staff_id, schedule.slot_from, schedule.slot_to) == (
            100,
            time(10),
            time(22),
        )
        assert db.query(SyncSourceState).count() == 0


def test_sync_staff_marks_missing_staff_as_fired():
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, Staff.__table__, StaffPositionMonth.__table__]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Staff(id=1, external_id=1, source_type='yclients', name='Existing', company_id=1, fired=0))
        db.add(Staff(id=2, external_id=2, source_type='yclients', name='Stale', company_id=1, fired=0))
        # Portal-created row: absent from YClients by design, fired flag owned by the portal.
        db.add(Staff(id=900, name='Portal Manager', company_id=1, fired=0, portal_user_id=42, source_type='portal'))
        db.commit()

        api = FakeYClientsAPI([
            {
                'id': 1,
                'name': 'Existing',
                'email': 'Existing.Worker@Example.COM',
                'fired': 0,
                'position': {'title': 'Барбер'},
            },
        ])

        assert sync_staff(api, db, '1', db_company_id=1) is True

        active = db.get(Staff, 1)
        stale = db.get(Staff, 2)
        assert active.email == 'existing.worker@example.com'
        assert active.fired == 0
        assert stale.fired == 1
        assert db.get(Staff, 900).fired == 0


def test_sync_staff_fires_only_crm_rows_and_leaves_mirror_rows_that_share_their_users_id():
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, Staff.__table__, StaffPositionMonth.__table__]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add_all([
            Staff(id=1, external_id=1, source_type='yclients', name='Listed', company_id=1, fired=0),
            # CRM row of an employee who also has a portal account (staff.id == portal user id).
            Staff(id=5, external_id=5, source_type='yclients', name='Dismissed', company_id=1, fired=0,
                  portal_user_id=5),
            # Mirror row whose id happens to equal its user's id: marked 'portal', so the portal owns it.
            Staff(id=7, name='Portal Manager', position='manager', company_id=1, fired=0, portal_user_id=7,
                  source_type='portal'),
        ])
        db.commit()

        api = FakeYClientsAPI([{'id': 1, 'name': 'Listed', 'fired': 0}])

        assert sync_staff(api, db, '1', db_company_id=1) is True

        assert db.get(Staff, 1).fired == 0
        assert db.get(Staff, 5).fired == 1
        assert db.get(Staff, 7).fired == 0


def test_sync_staff_owns_the_fired_flag_of_a_row_linked_to_an_account_under_any_id():
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, Staff.__table__, StaffPositionMonth.__table__]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add_all([
            Staff(id=1, external_id=1, source_type='yclients', name='Listed', company_id=1, fired=0),
            # A row of YClients an admin linked to account 42: its id has nothing to do with the account's.
            Staff(id=2, external_id=2, source_type='yclients', name='Dismissed', company_id=1, fired=0,
                  portal_user_id=42),
            Staff(id=3, external_id=3, source_type='yclients', name='Kept', company_id=1, fired=0, portal_user_id=42),
            Staff(id=900, name='Mirror', position='admin', company_id=1, fired=0, portal_user_id=43,
                  source_type='portal'),
        ])
        db.commit()

        api = FakeYClientsAPI([
            {'id': 1, 'name': 'Listed', 'fired': 0},
            {'id': 3, 'name': 'Kept Renamed', 'fired': 0},
        ])

        assert sync_staff(api, db, '1', db_company_id=1) is True

        assert db.get(Staff, 2).fired == 1
        kept = db.get(Staff, 3)
        assert (kept.fired, kept.name, kept.portal_user_id) == (0, 'Kept Renamed', 42)
        assert db.get(Staff, 900).fired == 0


def test_sync_staff_does_not_adopt_a_portal_mirror_whose_id_equals_an_employees():
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, Staff.__table__, StaffPositionMonth.__table__]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(Staff(id=77, name='Mirror', position='admin', company_id=1, fired=0, portal_user_id=5,
                     source_type='portal'))
        db.commit()

        api = FakeYClientsAPI([{'id': 77, 'name': 'Employee', 'fired': 0}])
        assert sync_staff(api, db, '1', db_company_id=1) is True

        mirror = db.get(Staff, 77)
        assert (mirror.name, mirror.source_type, mirror.external_id, mirror.portal_user_id) == (
            'Mirror', 'portal', None, 5
        )
        employee = db.query(Staff).filter(Staff.external_id == 77).one()
        assert (employee.name, employee.source_type, employee.portal_user_id) == ('Employee', 'yclients', None)


def test_sync_staff_ignores_invalid_staff_email():
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, Staff.__table__, StaffPositionMonth.__table__]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()

        api = FakeYClientsAPI([
            {
                'id': 1,
                'name': 'Worker',
                'email': 'worker.1@portal.local',
                'fired': 0,
            },
        ])

        assert sync_staff(api, db, '1', db_company_id=1) is True
        assert db.get(Staff, 1).email is None


def test_sync_services_writes_shared_ids_to_branch_scoped_catalog():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            ServiceCatalog.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon 1', group_id=1))
        db.add(Company(id=2, title='Salon 2', group_id=1))
        db.commit()

        service_payload = [{
            'id': 10,
            'title': 'Воск',
            'price_min': 500.0,
            'duration': 900,
            'category': {'id': 100, 'title': 'Уход'},
        }]

        assert sync_services(FakeServicesAPI(service_payload), db, '1', db_company_id=1) is True
        assert sync_services(FakeServicesAPI(service_payload), db, '2', db_company_id=2) is True

        rows = (
            db.query(ServiceCatalog)
            .filter(ServiceCatalog.service_id == 10)
            .order_by(ServiceCatalog.company_id)
            .all()
        )
        assert [(row.company_id, row.service_id, row.title) for row in rows] == [
            (1, 10, 'Воск'),
            (2, 10, 'Воск'),
        ]


def test_sync_services_fills_category_from_category_filtered_services():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            ServiceCatalog.__table__,
            ServiceCategoryCatalog.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon 1', group_id=1))
        db.add(
            ServiceCategoryCatalog(
                company_id=1, category_id=100, title='Уход', updated_at=datetime(2025, 1, 1, 0, 0, 0)
            )
        )
        db.commit()

        api = FakeServicesAPI(
            [{'id': 10, 'title': 'Воск', 'price_min': 500.0, 'duration': 900}],
            services_by_category={100: [{'id': 10, 'title': 'Воск'}]},
        )
        assert sync_services(api, db, '1', db_company_id=1) is True

        row = db.get(ServiceCatalog, {'company_id': 1, 'service_id': 10})
        assert row.category_id == 100
        assert row.category_title == 'Уход'


def test_sync_services_preserves_catalog_when_snapshot_is_incomplete():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            ServiceCatalog.__table__,
            ServiceCategoryCatalog.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(ServiceCategoryCatalog(
            company_id=1,
            category_id=100,
            title='Care category',
            updated_at=datetime(2025, 1, 1),
        ))
        db.add(ServiceCatalog(
            company_id=1,
            service_id=10,
            title='Care',
            category_id=100,
            category_title='Care category',
            is_active=True,
            updated_at=datetime(2025, 1, 1),
        ))
        db.commit()

        assert sync_services(
            FakeServicesAPI(
                [{'id': 10, 'title': 'Care'}],
                services_by_category={100: None},
            ),
            db,
            '1',
            db_company_id=1,
        ) is False
        assert sync_services(FakeServicesAPI([{'title': 'Missing id'}]), db, '1', db_company_id=1) is False

        catalog = db.get(ServiceCatalog, {'company_id': 1, 'service_id': 10})
        assert catalog.is_active is True
        assert (catalog.category_id, catalog.category_title) == (100, 'Care category')


def test_sync_services_marks_only_current_yclients_catalog_rows_active():
    with sqlite_session_with_system(
        [
            Group.__table__,
            Company.__table__,
            ServiceCatalog.__table__,
        ]
    ) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon 1', group_id=1))
        db.add_all([
            ServiceCatalog(
                company_id=1,
                service_id=10,
                title='Old title',
                is_active=True,
                updated_at=datetime(2025, 1, 1),
            ),
            ServiceCatalog(
                company_id=1,
                service_id=20,
                title='Archived',
                is_active=True,
                updated_at=datetime(2025, 1, 1),
            ),
        ])
        db.commit()

        assert sync_services(
            FakeServicesAPI([{
                'id': 10,
                'title': 'Current title',
                'category': {'id': 1, 'title': 'Current'},
            }]),
            db,
            '1',
            db_company_id=1,
        ) is True

        current = db.get(ServiceCatalog, {'company_id': 1, 'service_id': 10})
        archived = db.get(ServiceCatalog, {'company_id': 1, 'service_id': 20})
        assert current.title == 'Current title'
        assert current.is_active is True
        assert archived.is_active is False

        assert sync_services(FakeServicesAPI(None), db, '1', db_company_id=1) is False
        db.refresh(current)
        assert current.is_active is True

        # An empty list looks like a failure; hiding the whole catalog on it would empty the Services tab.
        assert sync_services(FakeServicesAPI([]), db, '1', db_company_id=1) is False
        db.refresh(current)
        assert current.is_active is True


def test_refresh_window_uses_the_branch_reporting_start(monkeypatch):
    """A branch opened inside the window must not be asked for days it predates."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db, reporting_start=date(2026, 6, 1))

        assert sync_pipeline.resolve_company_sync_window(
            db, date(2026, 7, 1), 'refresh', 1
        ) == (date(2026, 6, 1), 'refresh')


def test_raising_checkpoint_step_fails_the_run_and_holds_the_checkpoint(monkeypatch):
    """A step that raises must not look any better than one that returns False."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)

        credential = YClientsCredentialValue(
            id=11, title='Tenant credential', partner_token='partner',
            login='login', password='password', company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)

        def raise_on_financial(*_args, **_kwargs):
            raise RuntimeError('Failed to fetch paginated YClients endpoint /transactions page 3')

        monkeypatch.setattr(sync_pipeline, 'sync_financial_transactions', raise_on_financial)

        result = execute_sync(mode='refresh', end_date=date(2026, 7, 1), portal_account_id=7)

        assert result['success'] is False
        step = next(
            item for item in result['step_results'] if item['key'] == 'Финансовые транзакции'
        )
        assert step['success'] is False
        # The window was never read, so the branch must not advance past it.
        assert db.get(SyncState, transactional_state_key(1)).value == '2026-06-30'


class PartialFetchAPI:
    """An API whose last dated window had to be paged, so it may be missing rows."""

    last_dated_fetch_complete = False

    def __init__(self, payload):
        self._payload = payload

    def get_financial_transactions(self, *_args, **_kwargs):
        return self._payload

    def get_goods_transactions(self, *_args, **_kwargs):
        return self._payload

    def get_comments(self, *_args, **_kwargs):
        return self._payload

    def get_records(self, *_args, **_kwargs):
        return self._payload


@pytest.mark.parametrize(
    ('fn_name', 'model', 'seed', 'payload'),
    [
        (
            'sync_financial_transactions',
            FinancialTransaction,
            dict(id=1, company_id=1, external_id=99, date=datetime(2026, 6, 10), amount=2700),
            [{'id': 100, 'date': '2026-06-11 10:00:00', 'amount': 1000}],
        ),
        (
            'sync_records',
            Appointment,
            dict(id=1, company_id=1, external_id=77, date=date(2026, 6, 10)),
            [{'id': 78, 'date': '2026-06-11 10:00:00', 'staff_id': 1, 'services': []}],
        ),
        (
            'sync_goods_transactions',
            GoodTransaction,
            dict(id=1, company_id=1, external_id=55, date=datetime(2026, 6, 10)),
            [{'id': 56, 'date': '2026-06-11 10:00:00'}],
        ),
        (
            'sync_comments',
            Comment,
            dict(id=1, company_id=1, external_id=66, date=datetime(2026, 6, 10)),
            [{'id': 67, 'date': '2026-06-11 10:00:00'}],
        ),
    ],
)
@pytest.mark.parametrize('full_refresh', [True, False])
def test_unreliably_read_window_is_not_purged_on_any_source(fn_name, model, seed, payload, full_refresh):
    """Every source that deletes its window must first ask whether the read was whole."""
    tables = TRANSACTIONAL_WINDOW_TABLES + [Transaction.__table__, Staff.__table__, Client.__table__]
    with sqlite_session_with_system(tables) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(model(**seed))
        db.commit()

        assert getattr(sync_pipeline, fn_name)(
            PartialFetchAPI(payload), db, '1',
            start_date='2026-06-04', end_date='2026-08-30',
            db_company_id=1, full_refresh=full_refresh,
        ) is True

        assert db.query(model).filter(model.external_id == seed['external_id']).count() == 1


def test_failed_coverage_step_leaves_the_branch_needing_a_full_pass(monkeypatch):
    """Real coverage bookkeeping: a narrowed window must not re-certify the history."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)

        credential = YClientsCredentialValue(
            id=11, title='Tenant credential', partner_token='partner',
            login='login', password='password', company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)
        # The real bookkeeping, not the stub: the purge narrows coverage for the window
        # and only a successful reload can widen it back.
        monkeypatch.setattr(
            sync_pipeline, 'has_complete_historical_source_coverage', _REAL_COVERAGE_CHECK
        )
        monkeypatch.setattr(
            sync_pipeline, 'purge_full_refresh_window', _REAL_PURGE_FULL_REFRESH_WINDOW
        )
        monkeypatch.setattr(sync_pipeline, 'sync_financial_transactions', lambda *_a, **_k: False)

        result = execute_sync(mode='refresh', end_date=date(2026, 7, 1), portal_account_id=7)

        assert result['success'] is False
        assert db.get(SyncState, historical_coverage_state_key(1)) is None
        assert sync_pipeline.resolve_company_sync_window(
            db, date(2026, 7, 2), 'refresh', 1
        ) == (date(2022, 1, 1), 'full')


@pytest.mark.parametrize(
    ('fn_name', 'fake_api', 'model', 'seed'),
    [
        ('sync_records', FakeRecordsAPI, Appointment,
         dict(id=1, company_id=1, external_id=77, date=date(2026, 6, 10))),
        ('sync_financial_transactions', FakeFinancialTransactionsAPI, FinancialTransaction,
         dict(id=1, company_id=1, external_id=99, date=datetime(2026, 6, 10), amount=2700)),
        ('sync_goods_transactions', FakeGoodsTransactionsAPI, GoodTransaction,
         dict(id=1, company_id=1, external_id=55, date=datetime(2026, 6, 10))),
        ('sync_comments', FakeCommentsAPI, Comment,
         dict(id=1, company_id=1, external_id=66, date=datetime(2026, 6, 10))),
    ],
)
@pytest.mark.parametrize('full_refresh', [True, False])
def test_empty_answer_never_deletes_in_any_mode(fn_name, fake_api, model, seed, full_refresh):
    """An empty list is one unverified response; deleting a history on it is unrecoverable."""
    tables = TRANSACTIONAL_WINDOW_TABLES + [Transaction.__table__]
    with sqlite_session_with_system(tables) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(model(**seed))
        db.commit()

        assert getattr(sync_pipeline, fn_name)(
            fake_api([]), db, '1',
            start_date='2000-01-01', end_date='2026-08-30',
            db_company_id=1, full_refresh=full_refresh,
        ) is True

        assert db.query(model).count() == 1


def test_empty_answer_still_records_the_window_as_read():
    """Otherwise the gap would be re-fetched on every run forever."""
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.commit()

        assert sync_financial_transactions(
            FakeFinancialTransactionsAPI([]), db, '1',
            start_date='2026-06-04', end_date='2026-06-30',
            db_company_id=1, full_refresh=True,
        ) is True

        state = db.get(
            SyncSourceState,
            {'company_id': 1, 'source': PERSONAL_ACCOUNT_SOURCE},
        )
        assert (state.period_start, state.period_end) == (date(2026, 6, 4), date(2026, 6, 30))


def test_purge_refuses_an_open_ended_window():
    """A missing bound would match the company's whole table."""
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(FinancialTransaction(
            id=1, company_id=1, external_id=99, date=datetime(2026, 6, 10), amount=2700
        ))
        db.commit()

        with pytest.raises(ValueError, match='both bounds'):
            purge_source_window(db, FinancialTransaction, 1, '2026-06-04', None)
        assert db.query(FinancialTransaction).count() == 1


def test_step_note_marks_only_the_step_whose_window_was_paged():
    """The flag lives on the shared client, so it must be reset per step."""
    results = []
    api = PartialFetchAPI([])

    def degraded_fetch(step_api, *_a, **_k):
        step_api.last_dated_fetch_complete = False
        return True

    run_sync_step(results, 'Комментарии', degraded_fetch, api)
    assert results[-1]['note'] is not None

    # The next step reads no dated window, so it must not inherit that verdict.
    run_sync_step(results, 'Графики сотрудников', lambda *_a, **_k: True, api)
    assert results[-1]['note'] is None

    # A step that never touches a dated endpoint carries no verdict at all.
    run_sync_step(results, 'Категории услуг', lambda *_a, **_k: True, object())
    assert results[-1]['note'] is None


def test_crashed_step_is_distinguishable_and_fails_the_run(monkeypatch):
    """A raise no longer aborts the run, so the run's status has to carry it instead."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)

        credential = YClientsCredentialValue(
            id=11, title='Tenant credential', partner_token='partner',
            login='login', password='password', company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)

        def crash(*_args, **_kwargs):
            raise RuntimeError('endpoint out of contract')

        # Клиенты is not a checkpoint step: declining is tolerated, crashing is not.
        monkeypatch.setattr(sync_pipeline, 'sync_clients', crash)

        result = execute_sync(mode='refresh', end_date=date(2026, 7, 1), portal_account_id=7)

        crashed = [item for item in result['step_results'] if item.get('error')]
        assert [item['key'] for item in crashed] == ['Клиенты']
        assert 'RuntimeError' in crashed[0]['error']
        assert result['success'] is False


def test_declined_non_checkpoint_step_still_leaves_the_run_successful(monkeypatch):
    """The tolerance for a soft decline is unchanged; only a raise is new."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)

        credential = YClientsCredentialValue(
            id=11, title='Tenant credential', partner_token='partner',
            login='login', password='password', company_ids=(1,), portal_account_id=7,
        )
        patch_execute_sync_dependencies(monkeypatch, db, credential)
        monkeypatch.setattr(sync_pipeline, 'sync_clients', lambda *_a, **_k: False)

        result = execute_sync(mode='refresh', end_date=date(2026, 7, 1), portal_account_id=7)

        assert result['success'] is True
        assert all(item.get('error') is None for item in result['step_results'])


def test_counter_sale_without_a_visit_is_stored_as_unlinked():
    """record_id 0 must not read as "there is a visit" — the sale would vanish from revenue."""
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.commit()

        assert sync_financial_transactions(
            FakeFinancialTransactionsAPI([
                {'id': 501, 'date': '2026-06-10 12:00:00', 'amount': 1700,
                 'sold_item_type': 'goods_transaction', 'record_id': 0, 'visit_id': 0},
                {'id': 502, 'date': '2026-06-10 13:00:00', 'amount': 2700,
                 'sold_item_type': 'service', 'record_id': 1932171630, 'visit_id': 7},
            ]),
            db, '1', start_date='2026-06-01', end_date='2026-06-30', db_company_id=1,
        ) is True

        stored = {int(r.external_id): r.record_id
                  for r in db.query(FinancialTransaction).all()}
        assert stored[501] is None
        assert stored[502] == 1932171630


def test_a_failing_progress_callback_does_not_replace_the_step_result_or_stop_later_steps(capsys):
    calls = []

    def flaky_callback(event):
        calls.append(event['message'])
        if len(calls) == 1:
            raise RuntimeError('db password=secret')

    results = []
    first = run_sync_step(results, 'first', lambda: True, progress_callback=flaky_callback)
    second = run_sync_step(results, 'second', lambda: False, progress_callback=flaky_callback)

    assert (first, second) == (True, False)
    assert [item['name'] for item in results] == ['first', 'second']
    assert calls == ['first', 'second']
    output = capsys.readouterr().out
    assert 'RuntimeError' in output and 'secret' not in output


# ---------- failure paths that must not leave half a result ----------

class _CatalogAPI:
    def get_accounts(self, company_id):
        return [{'id': 2, 'title': 'New till'}, {'id': 3, 'title': 'Fresh till'}]

    def get_good_categories(self, company_id):
        return [{'id': 2, 'title': 'New category'}, {'id': 3, 'title': 'Fresh category'}]

    def get_goods(self, company_id):
        return [{'good_id': 2, 'title': 'New good'}, {'good_id': 3, 'title': 'Fresh good'}]

    def get_service_categories(self, company_id):
        return [{'id': 2, 'title': 'New service category'}, {'id': 3, 'title': 'Fresh service category'}]


CATALOG_STEPS = [
    pytest.param(sync_accounts, AccountCatalog, AccountCatalog.account_id, id='accounts'),
    pytest.param(sync_good_categories, GoodCategoryCatalog, GoodCategoryCatalog.category_id, id='good_categories'),
    pytest.param(sync_goods, GoodCatalog, GoodCatalog.good_id, id='goods'),
    pytest.param(
        sync_service_categories, ServiceCategoryCatalog, ServiceCategoryCatalog.category_id, id='service_categories'
    ),
]


@pytest.mark.parametrize('step, model, key', CATALOG_STEPS)
def test_a_catalog_step_whose_commit_fails_rolls_back_and_reports_failure(monkeypatch, step, model, key):
    with sqlite_session_with_system([Group.__table__, Company.__table__, model.__table__]) as db:
        db.add(Group(id=1, title='G'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(model(company_id=1, **{key.key: 1}, title='Existing', updated_at=datetime(2026, 1, 1)))
        db.commit()

        def failing_commit():
            raise RuntimeError('database went away')

        monkeypatch.setattr(db, 'commit', failing_commit)

        assert step(_CatalogAPI(), db, '1', db_company_id=1) is False

        assert [getattr(row, key.key) for row in db.query(model)] == [1]


@pytest.mark.parametrize('step, model, key', CATALOG_STEPS)
def test_a_catalog_step_with_an_empty_answer_declines_and_leaves_the_catalog_alone(capsys, step, model, key):
    """An empty catalog answer is a refusal, not 'the branch has no rows': saved rows must survive it.

    Catches the shared catalog skeleton deleting or overwriting the stored catalog on an empty (or failed) reply.
    """
    class EmptyAPI:
        def __getattr__(self, name):
            return lambda *_args, **_kwargs: []

    with sqlite_session_with_system([Group.__table__, Company.__table__, model.__table__]) as db:
        db.add(Group(id=1, title='G'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(model(company_id=1, **{key.key: 1}, title='Existing', updated_at=datetime(2026, 1, 1)))
        db.commit()

        assert step(EmptyAPI(), db, '1', db_company_id=1) is False

        assert [row.title for row in db.query(model)] == ['Existing']
        assert 'Нет данных' in capsys.readouterr().out


@pytest.mark.parametrize('step, model, key', CATALOG_STEPS)
def test_a_catalog_step_whose_fetch_raises_lets_the_error_out_to_the_step_runner(step, model, key):
    """The fetch sits outside the step's own error handling: run_sync_step records the raise as a crashed step."""
    class FailingAPI:
        def __getattr__(self, name):
            def fail(*_args, **_kwargs):
                raise RuntimeError('endpoint out of contract')
            return fail

    with sqlite_session_with_system([Group.__table__, Company.__table__, model.__table__]) as db:
        db.add(Group(id=1, title='G'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()
        results = []

        assert run_sync_step(results, 'Catalog', step, FailingAPI(), db, '1', db_company_id=1) is False

        assert results[0]['error'] == 'RuntimeError: endpoint out of contract'


@pytest.mark.parametrize('step, model, key', CATALOG_STEPS)
def test_a_catalog_step_saves_new_rows_and_updates_the_existing_ones(step, model, key):
    """One skeleton serves all four catalogs: a new row is inserted and a stored row of the same branch is updated.

    Catches the key column, the branch scoping or the field mapping of one catalog drifting from the shared code.
    """
    with sqlite_session_with_system([Group.__table__, Company.__table__, model.__table__]) as db:
        db.add(Group(id=1, title='G'))
        db.add_all([Company(id=1, title='Salon', group_id=1), Company(id=2, title='Other', group_id=1)])
        db.add(model(company_id=1, **{key.key: 2}, title='Other branch', updated_at=datetime(2026, 1, 1)))
        db.add(model(company_id=2, **{key.key: 2}, title='Stale', updated_at=datetime(2026, 1, 1)))
        db.commit()

        assert step(_CatalogAPI(), db, '1', db_company_id=2) is True

        titles = {(row.company_id, getattr(row, key.key)): row.title for row in db.query(model)}
        assert titles[(2, 2)].startswith('New')
        assert titles[(2, 3)].startswith('Fresh')
        assert titles[(1, 2)] == 'Other branch'
        assert (1, 3) not in titles


@pytest.mark.parametrize('start, end', [(None, '2025-01-31'), ('2025-01-01', None), ('', '')])
def test_an_empty_answer_without_a_window_records_no_coverage(start, end):
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, GoodTransaction.__table__, SyncSourceState.__table__]
    ) as db:
        db.add(Group(id=1, title='G'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.commit()

        assert sync_goods_transactions(
            FakeGoodsTransactionsAPI([]), db, '1', start_date=start, end_date=end, db_company_id=1
        ) is True

        assert db.query(SyncSourceState).count() == 0


def test_an_empty_answer_whose_commit_fails_reports_failure_and_records_no_coverage(monkeypatch):
    with sqlite_session_with_system(
        [Group.__table__, Company.__table__, GoodTransaction.__table__, SyncSourceState.__table__]
    ) as db:
        db.add(Group(id=1, title='G'))
        db.add(Company(id=1, title='Salon', group_id=1))
        db.add(GoodTransaction(id=1, company_id=1, date=datetime(2025, 1, 5, 12), cost=10))
        db.commit()

        def failing_commit():
            raise RuntimeError('database went away')

        monkeypatch.setattr(db, 'commit', failing_commit)

        assert sync_goods_transactions(
            FakeGoodsTransactionsAPI([]), db, '1', start_date='2025-01-01', end_date='2025-01-31', db_company_id=1
        ) is False

        assert db.query(SyncSourceState).count() == 0
        assert db.query(GoodTransaction).count() == 1


# ---------- execute_sync: what one run does ----------

def _recording_steps(monkeypatch):
    """Stub every step and the full-refresh cleanup with a recorder of (name, extra arguments, keywords)."""
    calls = []

    def recorder(name, skipped):
        def stub(*args, **kwargs):
            calls.append((name, args[skipped:], kwargs))
            return True
        return stub

    for name in SYNC_STEP_FUNCTIONS:
        monkeypatch.setattr(sync_pipeline, name, recorder(name, 2))
    monkeypatch.setattr(sync_pipeline, 'purge_full_refresh_window', recorder('purge_full_refresh_window', 1))
    return calls


def _progress_recorder():
    events = []
    return events, events.append


def _tenant_credential(credential_id=11, portal_account_id=7, company_ids=(1,), title='Tenant credential'):
    return YClientsCredentialValue(
        id=credential_id, title=title, partner_token='partner', login='login', password='password',
        company_ids=company_ids, portal_account_id=portal_account_id,
    )


@pytest.mark.parametrize(
    ('mode', 'window_start'),
    [('incremental', '2026-06-28'), ('refresh', '2026-04-02'), ('full', '2022-01-01')],
)
def test_execute_sync_runs_every_step_of_a_branch_with_the_window_of_its_mode(
    monkeypatch, capsys, mode, window_start
):
    """Catches a step dropped, a window or `full_refresh` flag handed to the wrong step, and a checkpoint advanced
    when it must not be.
    """
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_LOOKBACK_DAYS', 2)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)
    monkeypatch.setattr(sync_pipeline, 'SCHEDULE_DAYS', 60)
    full_refresh = mode != 'incremental'

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)
        patch_execute_sync_dependencies(monkeypatch, db, _tenant_credential())
        calls = _recording_steps(monkeypatch)
        events, callback = _progress_recorder()

        result = execute_sync(mode=mode, end_date=date(2026, 7, 1), portal_account_id=7, progress_callback=callback)

        # The client list and the past shifts are read only by a pass that re-reads history.
        history_only = {'sync_clients', 'sync_staff_schedule_history'}
        expected_names = [name for name in SYNC_STEP_FUNCTIONS if full_refresh or name not in history_only]
        expected_names += ['purge_full_refresh_window'] if full_refresh else []
        assert sorted(Counter(name for name, _, _ in calls).items()) == sorted(Counter(expected_names).items())
        windowed_end = {
            'sync_records': '2026-08-30',
            'sync_financial_transactions': '2026-07-01',
            'sync_goods_transactions': '2026-07-01',
            'sync_comments': '2026-07-01',
        }
        for name, _, kwargs in calls:
            if name in windowed_end:
                assert (kwargs['start_date'], kwargs['end_date'], kwargs['full_refresh']) == (
                    window_start, windowed_end[name], full_refresh
                ), name
            if name == 'sync_staff_schedules':
                assert (kwargs['start_date'], kwargs['end_date']) == ('2026-07-01', '2026-08-30')
            if name == 'sync_staff_schedule_history':
                assert kwargs['end_date'] == '2026-07-01'
        assert all(item['success'] for item in result['step_results'])
        assert (result['completed'], result['success'], result['companies_count']) == (True, True, 1)
        assert (result['mode'], result['window_start'], result['window_end']) == (mode, window_start, '2026-07-01')
        assert events and all(event['status'] == 'success' for event in events)

        # The marker is only restored by a pass that reloaded the history; the checkpoint by every clean pass.
        assert db.get(SyncState, transactional_state_key(1)).value == '2026-07-01'
        assert db.get(SyncState, historical_coverage_state_key(1)).value == (
            '2026-07-01' if full_refresh else '2026-06-30'
        )

        # What sync-log-summary.py reads out of the log: every step once, nothing failed, run finished.
        summary = load_log_summary()._summarize_lines(capsys.readouterr().out.splitlines())
        assert [(step.status, step.label) for _, step in summary.steps] == [
            ('OK', item['name']) for item in result['step_results']
        ]
        assert summary.fail == 0 and summary.finished and len(summary.branches) == 1


def _two_branches(db):
    db.add(Group(id=1, title='G1'))
    db.add_all([
        Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7),
        Company(id=2, title='Salon 2', group_id=1, external_id=11, portal_account_id=7),
    ])
    db.commit()


@pytest.mark.parametrize(
    ('assigned', 'requested', 'synced'),
    [
        pytest.param((1, 2), (), [1, 2], id='nothing requested: every branch of the credential'),
        pytest.param((1, 2), (2, 3), [2], id='a request narrows to the branches it shares with the credential'),
        pytest.param((1, 2), (3,), [], id='a request the credential has no part in'),
        pytest.param((), (1,), [], id='a credential with no branches'),
        pytest.param((99,), (), [], id='a branch that does not exist'),
    ],
)
def test_execute_sync_syncs_the_branches_the_credential_owns_narrowed_by_the_request(
    monkeypatch, assigned, requested, synced
):
    """Which branches a run touches; a run that touches none is not a success."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _two_branches(db)
        patch_execute_sync_dependencies(monkeypatch, db, _tenant_credential(company_ids=assigned))
        calls = _recording_steps(monkeypatch)

        result = execute_sync(mode='full', end_date=date(2026, 7, 1), portal_account_id=7, company_ids=requested)

        assert [kwargs['db_company_id'] for name, _, kwargs in calls if name == 'sync_services'] == synced
        assert result['companies_count'] == len(synced)
        assert result['success'] is bool(synced)


def test_execute_sync_reports_the_modes_of_a_mixed_run_as_mixed(monkeypatch):
    """A certified branch refreshes while a new one needs its whole history; the run reports both, not one."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    monkeypatch.setattr(sync_pipeline, 'SYNC_REFRESH_DAYS', 90)
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)
        db.add(Company(id=2, title='Salon 2', group_id=1, external_id=11, portal_account_id=7))
        db.commit()
        patch_execute_sync_dependencies(monkeypatch, db, _tenant_credential(company_ids=(1, 2)))

        result = execute_sync(mode='refresh', end_date=date(2026, 7, 1), portal_account_id=7)

        assert (result['mode'], result['window_start'], result['companies_count']) == ('mixed', '2022-01-01', 2)


def test_a_failed_cleanup_skips_only_its_own_branch(monkeypatch):
    """The failed branch gets no steps and no checkpoint; the branch after it still syncs and advances."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))
    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _two_branches(db)
        patch_execute_sync_dependencies(monkeypatch, db, _tenant_credential(company_ids=(1, 2)))
        calls = _recording_steps(monkeypatch)
        monkeypatch.setattr(sync_pipeline, 'purge_full_refresh_window', lambda _db, company_id, *_a: company_id != 1)

        result = execute_sync(mode='full', end_date=date(2026, 7, 1), portal_account_id=7)

        assert {kwargs['db_company_id'] for name, _, kwargs in calls if name == 'sync_services'} == {2}
        assert result['success'] is False
        assert db.get(SyncState, transactional_state_key(1)) is None
        assert db.get(SyncState, transactional_state_key(2)).value == '2026-07-01'


def test_execute_sync_records_every_credential_problem_as_a_failed_step_and_an_event(monkeypatch):
    """Unreadable, rejected and crashing credentials: a failed step each, the healthy tenant still syncs."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_HISTORY_START_DATE', date(2022, 1, 1))

    def api_for(credential):
        if credential.id == 12:
            return None
        if credential.id == 14:
            raise ValueError('not json')
        return FakeSyncAPI()

    with sqlite_session_with_system(TRANSACTIONAL_WINDOW_TABLES) as db:
        _certified_company(db)
        credentials = [
            _tenant_credential(12, 8, title='Rejected'),
            _tenant_credential(14, 9, title='Crashing'),
            _tenant_credential(),
        ]
        patch_execute_sync_dependencies(monkeypatch, db, credentials[2])
        patch_execute_sync_credentials(monkeypatch, db, credentials, api_for)
        unreadable = types.SimpleNamespace(id=13, portal_account_id=6, title='Unreadable')
        monkeypatch.setattr(sync_pipeline, '_undecryptable_credentials', lambda *_a, **_k: [unreadable])
        calls = _recording_steps(monkeypatch)
        events, callback = _progress_recorder()

        result = execute_sync(mode='full', end_date=date(2026, 7, 1), progress_callback=callback)

        failed = [item for item in result['step_results'] if item['key'].startswith('credentials_')]
        assert sorted((item['key'], item['success']) for item in failed) == [
            ('credentials_auth', False), ('credentials_auth', False), ('credentials_decrypt', False),
        ]
        failed_events = [event for event in events if event['status'] == 'failed']
        assert len(failed_events) == 3
        assert {
            (event['portal_account_id'], event['credential_id'])
            for event in failed_events if event['stage_key'] == 'credentials_auth'
        } == {(8, 12), (9, 14)}
        assert [event['payload'] for event in failed_events if event['stage_key'] == 'credentials_decrypt'] == [
            {'credential_id': 13, 'portal_account_id': 6}
        ]
        crashing = [event for event in failed_events if event['credential_id'] == 14]
        assert [event['payload'] for event in crashing] == [{'error': 'ValueError'}]
        assert {kwargs['db_company_id'] for name, _, kwargs in calls if name == 'sync_services'} == {1}
        assert result['success'] is True


# ---------- the window a source clears before it reloads ----------

@pytest.mark.parametrize(
    ('fn_name', 'fake_api', 'model'),
    [
        ('sync_financial_transactions', FakeFinancialTransactionsAPI, FinancialTransaction),
        ('sync_goods_transactions', FakeGoodsTransactionsAPI, GoodTransaction),
        ('sync_comments', FakeCommentsAPI, Comment),
    ],
)
@pytest.mark.parametrize('full_refresh', [True, False])
def test_a_reload_clears_the_whole_window_in_a_full_refresh_and_only_vanished_rows_otherwise(
    fn_name, fake_api, model, full_refresh
):
    """Full refresh drops the window outright; an incremental pass spares its first day and rows it cannot match.

    Catches the two modes swapped or merged: an incremental pass that purges (deleting rows it did not re-read)
    and a full refresh that only drops vanished ids (keeping rows YClients has since removed and re-created).
    """
    tables = TRANSACTIONAL_WINDOW_TABLES + [Client.__table__, Staff.__table__]
    with sqlite_session_with_system(tables) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add_all([
            model(id=101, company_id=1, external_id=1, date=datetime(2026, 6, 11, 7, 0)),  # vanished upstream
            model(id=102, company_id=1, external_id=2, date=datetime(2026, 5, 10, 7, 0)),  # before the window
            model(id=103, company_id=1, external_id=5, date=datetime(2026, 6, 4, 10, 0)),  # the window's first day
            model(id=104, company_id=1, external_id=None, date=datetime(2026, 6, 11, 7, 0)),  # no id to match by
        ])
        db.commit()

        assert getattr(sync_pipeline, fn_name)(
            fake_api([{'id': 3, 'date': '2026-06-12 10:00:00', 'amount': 1}]), db, '10',
            start_date='2026-06-04', end_date='2026-06-30', db_company_id=1, full_refresh=full_refresh,
        ) is True

        stored = {row.external_id for row in db.query(model)}
        assert stored == ({2, 3} if full_refresh else {2, 3, 5, None})


# ---------- client cards that arrive with payments and visits ----------

def test_a_partial_client_card_updates_only_what_it_carries_and_keeps_the_stored_history():
    """Payments carry a trimmed client card: it must not zero the visit counters the clients step stored.

    Only name, phone and email follow such a card, and only when it carries them; a client it introduces starts
    with empty counters. Catches the update path copying the card's missing fields over the stored ones.
    """
    tables = [
        Group.__table__, Company.__table__, Client.__table__, Staff.__table__, FinancialTransaction.__table__,
        SyncSourceState.__table__,
    ]
    with sqlite_session_with_system(tables) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(Client(
            id=1, company_id=1, external_id=42, source_type='yclients', name='Old name', phone='+100',
            email='old@example.test', birth_date=date(1990, 1, 2), visits_count=7, last_visit_date=date(2026, 5, 1),
            discount=10,
        ))
        db.commit()
        payments = [
            {'id': 1, 'date': '2026-06-10 12:00:00', 'amount': 1,
             'client': {'id': 42, 'name': 'New name', 'phone': None, 'email': 'new@example.test'}},
            {'id': 2, 'date': '2026-06-10 13:00:00', 'amount': 1, 'client': {'id': 77, 'name': 'Newcomer'}},
        ]

        assert sync_financial_transactions(
            FakeFinancialTransactionsAPI(payments), db, '10',
            start_date='2026-06-01', end_date='2026-06-30', db_company_id=1,
        ) is True

        known = db.query(Client).filter(Client.external_id == 42).one()
        assert (known.name, known.phone, known.email) == ('New name', '+100', 'new@example.test')
        assert (known.birth_date, known.visits_count, known.last_visit_date, known.discount) == (
            date(1990, 1, 2), 7, date(2026, 5, 1), 10
        )
        newcomer = db.query(Client).filter(Client.external_id == 77).one()
        assert (newcomer.name, newcomer.visits_count, newcomer.last_visit_date, newcomer.discount) == (
            'Newcomer', 0, None, 0
        )
        linked = {row.external_id: row.client_id for row in db.query(FinancialTransaction)}
        assert linked == {1: known.id, 2: newcomer.id}


def test_the_clients_step_overwrites_every_field_a_partial_card_would_have_kept():
    """The full card is the source of truth for the counters: what it omits is cleared, unlike a partial one."""
    with sqlite_session_with_system([Group.__table__, Company.__table__, Client.__table__]) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(Client(
            id=1, company_id=1, external_id=42, source_type='yclients', name='Old name', phone='+100',
            visits_count=7, last_visit_date=date(2026, 5, 1), discount=10,
        ))
        db.commit()

        assert sync_clients(FakeClientsAPI([{'id': 42, 'name': 'New name'}]), db, '10', db_company_id=1) is True

        known = db.query(Client).one()
        assert (known.name, known.phone, known.visits_count, known.last_visit_date, known.discount) == (
            'New name', None, 0, None, 0
        )


@pytest.mark.parametrize(
    'step, api_class, model, payload',
    [
        pytest.param(
            sync_financial_transactions, FakeFinancialTransactionsAPI, FinancialTransaction,
            {'date': '2026-06-10 12:00:00', 'amount': 1}, id='payments',
        ),
        pytest.param(
            sync_goods_transactions, FakeGoodsTransactionsAPI, GoodTransaction,
            {'good': {'id': 5, 'title': 'Pomade'}, 'amount': -1, 'create_date': '2026-06-10T12:00:00+0300'},
            id='goods_sales',
        ),
    ],
)
def test_payments_and_goods_sales_are_attributed_to_the_master_their_row_names(step, api_class, model, payload):
    """The row's `master` is a YClients staff id and must resolve to the branch's own staff row; none stays empty."""
    tables = [
        Group.__table__, Company.__table__, Client.__table__, Staff.__table__, model.__table__,
        SyncSourceState.__table__,
    ]
    with sqlite_session_with_system(tables) as db:
        db.add(Group(id=1, title='G1'))
        db.add(Company(id=1, title='Salon', group_id=1, external_id=10))
        db.add(Staff(id=5, external_id=77, source_type='yclients', name='Master', company_id=1))
        db.commit()
        rows = [{'id': 1, **payload, 'master': {'id': 77}}, {'id': 2, **payload}]

        assert step(
            api_class(rows), db, '10', start_date='2026-06-01', end_date='2026-06-30', db_company_id=1,
        ) is True

        assert {row.external_id: row.master_id for row in db.query(model)} == {1: 5, 2: None}


# ---------- the client list is left to the runs that re-read history ----------

class _VisitorsAPI(FakeSyncAPI):
    """A visit, a payment and a goods sale, each made by its own client; counts downloads of the client list."""

    last_dated_fetch_complete = True

    def __init__(self, suffix=''):
        self.suffix = suffix
        self.client_list_reads = 0

    def _card(self, client_id):
        return {'id': client_id, 'name': f'Client {client_id}{self.suffix}', 'phone': f'+{client_id}{self.suffix}'}

    def get_clients(self, company_id):
        self.client_list_reads += 1
        return [self._card(1)]

    def get_records(self, company_id, start_date=None, end_date=None):
        return [{'id': 100, 'date': '2026-07-01 10:00:00', 'client': self._card(1)}]

    def get_financial_transactions(self, company_id, start_date=None, end_date=None):
        return [{'id': 200, 'date': '2026-07-01 10:00:00', 'amount': 1, 'client': self._card(2)}]

    def get_goods_transactions(self, company_id, start_date=None, end_date=None):
        return [{'id': 300, 'create_date': '2026-07-01T10:00:00+0300', 'amount': -1, 'client': self._card(3)}]


def _run_with_visitors(monkeypatch, db, api, mode):
    credential = YClientsCredentialValue(
        id=11, title='Tenant credential', partner_token='partner',
        login='login', password='password', company_ids=(1,), portal_account_id=7,
    )
    patch_execute_sync_dependencies(monkeypatch, db, credential)
    monkeypatch.setattr(sync_pipeline, 'build_api_for_credential', lambda _credential: api)
    for step in (sync_clients, sync_records, sync_financial_transactions, sync_goods_transactions):
        monkeypatch.setattr(sync_pipeline, step.__name__, step)
    return execute_sync(mode=mode, end_date=date(2026, 7, 1), portal_account_id=7)


_VISITOR_TABLES = TRANSACTIONAL_WINDOW_TABLES + [Transaction.__table__, Staff.__table__, Client.__table__]


@pytest.mark.parametrize('mode, certified, reads', [
    ('incremental', True, 0),
    ('refresh', True, 1),
    ('full', True, 1),
    ('incremental', False, 1),  # a new branch: escalated to full history
], ids=['hourly', 'nightly', 'weekly', 'new branch'])
def test_only_a_run_that_rereads_history_downloads_the_client_list(monkeypatch, mode, certified, reads):
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    with sqlite_session_with_system(_VISITOR_TABLES) as db:
        if certified:
            _certified_company(db)
        else:
            db.add(Group(id=1, title='G1'))
            db.add(Company(id=1, title='Salon', group_id=1, external_id=10, portal_account_id=7))
            db.commit()
        api = _VisitorsAPI()

        assert _run_with_visitors(monkeypatch, db, api, mode)['success'] is True

        assert api.client_list_reads == reads


def test_an_hourly_run_creates_and_renames_clients_from_visits_payments_and_sales(monkeypatch):
    """Without the client list, these cards are the only way a new client reaches the database before night."""
    monkeypatch.setattr(sync_pipeline, 'SYNC_INCREMENTAL', True)
    with sqlite_session_with_system(_VISITOR_TABLES) as db:
        _certified_company(db)

        for suffix in ('', '7'):
            assert _run_with_visitors(monkeypatch, db, _VisitorsAPI(suffix), 'incremental')['success'] is True

            clients = {c.external_id: c for c in db.query(Client)}
            assert {key: (c.name, c.phone) for key, c in clients.items()} == {
                n: (f'Client {n}{suffix}', f'+{n}{suffix}') for n in (1, 2, 3)
            }
            linked = [db.query(model).one().client_id for model in (Appointment, FinancialTransaction, GoodTransaction)]
            assert linked == [clients[n].id for n in (1, 2, 3)]
