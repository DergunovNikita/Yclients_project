import os
from pathlib import Path
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

import admin_attribution
import branches
import dashboard_filters
import dashboard_service
import reports_year_over_year
from conftest import assert_safe_test_database
from clock import utcnow
import sync_orchestrator
import sync_worker
from database import Database
from scripts.bootstrap_db import bootstrap_database
from sync_control import STAFF_SCHEDULE_SOURCE, SyncControlService
from sync_jobs import SyncJobService
from kpi_helpers import extra_service
from models import (
    AccountCatalog,
    Appointment,
    Client,
    Company,
    GoodCatalog,
    GoodCategoryCatalog,
    Group,
    ManualFactMetric,
    PlanBranchSetting,
    PlanStaffInput,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalRefreshToken,
    PortalUser,
    PortalUserBranch,
    ServiceCatalog,
    ServiceCategoryCatalog,
    Staff,
    StaffSchedule,
    SyncJob,
    SyncJobEvent,
    SyncRun,
    SyncSourceState,
    Transaction,
    YClientsCredential,
)


TEST_DATABASE_URL = os.getenv('TEST_DATABASE_URL')

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason='TEST_DATABASE_URL is not set')


@pytest.fixture
def pg_session_factory():
    database = _bind_database_to_test_url()
    engine = database.engine
    assert_safe_test_database(engine.url)
    with engine.begin() as conn:
        conn.execute(text('DROP SCHEMA IF EXISTS public CASCADE'))
        conn.execute(text('CREATE SCHEMA public'))
        conn.execute(text('DROP SCHEMA IF EXISTS system CASCADE'))
    # Same path migrate.py takes on an empty database: replaying the chain from 0001 is unsupported.
    bootstrap_database(database)
    session_local = sessionmaker(bind=engine)
    try:
        yield session_local
    finally:
        engine.dispose()


def test_bootstrap_stamps_the_database_it_built(pg_session_factory):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / 'alembic.ini'))
    cfg.set_main_option('script_location', str(root / 'alembic'))
    session = pg_session_factory()
    try:
        stamped = session.execute(text('SELECT version_num FROM alembic_version')).scalar_one()
    finally:
        session.close()
    assert stamped == ScriptDirectory.from_config(cfg).get_current_head()


def test_bootstrap_creates_typed_columns(pg_session_factory):
    session = pg_session_factory()
    try:
        result = session.execute(text("""
            SELECT data_type
            FROM information_schema.columns
            WHERE table_schema = 'system' AND table_name = 'sync_jobs' AND column_name = 'requested_at'
        """)).scalar_one()
        assert result == 'timestamp without time zone'

        result = session.execute(text("""
            SELECT data_type
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'appointments' AND column_name = 'date'
        """)).scalar_one()
        assert result == 'date'
    finally:
        session.close()


def test_bootstrap_enforces_one_plan_row_per_period_and_branch(pg_session_factory):
    session = pg_session_factory()
    try:
        session.add(Group(id=1, title='G1'))
        session.flush()
        session.add(Company(id=1, title='Salon', group_id=1))
        session.flush()
        session.add(Staff(id=1, name='Barber', position='Барбер', company_id=1))
        session.flush()
        period = {'period_start': date(2025, 1, 1), 'period_end': date(2025, 1, 31), 'company_id': 1}
        now = datetime(2025, 1, 1)
        session.add_all([
            PlanBranchSetting(**period, updated_at=now),
            PlanStaffInput(**period, staff_id=1, staff_category='barber', updated_at=now),
        ])
        session.commit()

        for duplicate in (
            PlanBranchSetting(**period, updated_at=now),
            PlanStaffInput(**period, staff_id=1, staff_category='barber', updated_at=now),
        ):
            session.add(duplicate)
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()
    finally:
        session.close()


def _test_database_url():
    """The one way to get the URL: it never reaches a DROP or an engine without the safety check."""
    url = make_url(TEST_DATABASE_URL)
    assert_safe_test_database(url)
    return url


def _bind_database_to_test_url() -> Database:
    url = _test_database_url()
    return Database(url.host, url.port or 5432, url.database, url.username, url.password or '')


def _create_full_schema(engine) -> None:
    """Fresh public+system schema via Base.metadata directly, not via Alembic.

    Alembic's baseline migration (0001) rebuilds public/system in two separate
    Base.metadata.create_all() calls filtered to a hardcoded table subset, against
    whatever models.py looks like *today* -- pre-existing and unrelated to this fix, but
    replaying the full migration chain against a genuinely empty database currently
    fails (a public table gets an FK to a system table migration 0001 doesn't yet
    create). Creating every table from the live models in one call sidesteps that: full
    metadata graph, correctly ordered by SQLAlchemy across all tables at once.
    """
    from models import Base

    assert_safe_test_database(engine.url)
    with engine.begin() as conn:
        conn.execute(text('DROP SCHEMA IF EXISTS public CASCADE'))
        conn.execute(text('CREATE SCHEMA public'))
        conn.execute(text('DROP SCHEMA IF EXISTS system CASCADE'))
        conn.execute(text('CREATE SCHEMA system'))
    Base.metadata.create_all(bind=engine)


def test_held_lock_is_really_held_inside_and_really_free_after_every_kind_of_exit():
    """The fakes in test_sync_control cannot tell a released lock from a lock that merely looks released: only
    another physical connection can. Inside the block it must be refused; after a normal exit and after an
    exception it must be granted."""
    database = _bind_database_to_test_url()
    control = SyncControlService()
    other = database.engine.connect().execution_options(isolation_level='AUTOCOMMIT')
    try:
        with control.held_lock(database.engine) as acquired:
            assert acquired is True
            assert control.acquire_lock(other) is False

        assert control.acquire_lock(other) is True, 'the lock stayed held after a normal exit'
        control.release_lock(other)

        with pytest.raises(RuntimeError, match='boom'):
            with control.held_lock(database.engine):
                raise RuntimeError('boom')

        assert control.acquire_lock(other) is True, 'the lock stayed held after the body raised'
        control.release_lock(other)
    finally:
        other.close()
        database.engine.dispose()


def test_held_lock_reports_false_while_another_connection_holds_the_lock():
    """The unit tests feed held_lock a canned answer; here PostgreSQL gives it: a lock held on another connection
    yields False, on a normal exit and when the body raises (nothing to release either way)."""
    database = _bind_database_to_test_url()
    control = SyncControlService()
    holder = database.engine.connect().execution_options(isolation_level='AUTOCOMMIT')
    try:
        assert control.acquire_lock(holder) is True

        with control.held_lock(database.engine) as acquired:
            assert acquired is False
        with pytest.raises(RuntimeError, match='boom'):
            with control.held_lock(database.engine) as acquired:
                assert acquired is False
                raise RuntimeError('boom')

        control.release_lock(holder)
    finally:
        holder.close()
        database.engine.dispose()


def test_run_sync_job_releases_its_lock_when_execute_sync_shares_the_pool(monkeypatch, tmp_path):
    """End-to-end guard for the same bug via the real orchestrator entry point: a queued
    job (job_id set) is the routine automatic-schedule path, where progress_callback
    fires on every pipeline step and commits control_db each time. Stub execute_sync to
    do real multi-statement work on the *shared* database it receives, call
    progress_callback repeatedly (as every real step does), and confirm run_sync_job
    still hands back a clean lock afterward.
    """
    schema_db = _bind_database_to_test_url()
    _create_full_schema(schema_db.engine)
    schema_db.engine.dispose()

    # Production keeps this Database alive: the worker builds one engine and reuses it for every
    # job, so its pooled connections are never closed. Hold a reference here too — without it
    # the Database is garbage-collected the moment run_sync_job returns, the connections close,
    # PostgreSQL drops the advisory lock with them, and this test passes even when the lock was
    # released on the wrong connection.
    held_databases = []

    def _held_database(*args, **kwargs):
        database = _bind_database_to_test_url()
        held_databases.append(database)
        return database

    monkeypatch.setattr(sync_orchestrator, 'init_database', _held_database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))

    def fake_execute_sync(*, progress_callback=None, database=None, **_kwargs):
        pipeline_db = database.get_db()
        try:
            for step in range(12):
                pipeline_db.execute(text('SELECT 1'))
                pipeline_db.execute(text('SELECT 1'))
                if progress_callback:
                    progress_callback({
                        'status': 'running',
                        'current_stage': f'step-{step}',
                        'progress_pct': step * 8,
                    })
                pipeline_db.commit()
        finally:
            pipeline_db.close()
        return {
            'success': True,
            'step_results': [{'name': 'fake', 'success': True}],
            'window_start': None,
            'window_end': None,
            'companies_count': 1,
        }

    monkeypatch.setattr(sync_orchestrator, 'execute_sync', fake_execute_sync)

    setup_db = _bind_database_to_test_url()
    setup_session = setup_db.get_db()
    try:
        job = SyncJobService().enqueue_job(setup_session, 'incremental', 'pytest')
        job_id = job.id
    finally:
        setup_session.close()
        setup_db.engine.dispose()

    result = sync_orchestrator.run_sync_job(
        mode='incremental',
        trigger_type='queued',
        initiator='pytest',
        job_id=job_id,
    )
    assert result['status'] == 'success'

    verify_db = _bind_database_to_test_url()
    verify_session = verify_db.get_db()
    control = SyncControlService()
    try:
        assert control.acquire_lock(verify_session) is True, (
            'run_sync_job left the advisory lock stuck on a connection its own '
            'release_lock() call never touched'
        )
        control.release_lock(verify_session)
    finally:
        verify_session.close()
        verify_db.engine.dispose()
        for database in held_databases:
            database.engine.dispose()


@pytest.mark.parametrize('failing_step', ['create_run', 'execute_sync'])
def test_run_sync_job_frees_its_lock_on_the_failure_paths_too(monkeypatch, tmp_path, failing_step):
    """The success path is guarded above; the failures are where a leaked lock would hurt: a run that dies before
    its bookkeeping row exists (create_run) and a sync that raises. Both must leave the lock free for the next
    run on a physical connection of its own, not just look released in a fake."""
    schema_db = _bind_database_to_test_url()
    _create_full_schema(schema_db.engine)
    schema_db.engine.dispose()

    held_databases = []  # kept alive like the worker's engine, see the test above for why

    def _held_database(*args, **kwargs):
        database = _bind_database_to_test_url()
        held_databases.append(database)
        return database

    def _raise(*_args, **_kwargs):
        raise RuntimeError(f'simulated {failing_step} failure')

    monkeypatch.setattr(sync_orchestrator, 'init_database', _held_database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    failing_owner = sync_orchestrator.SyncControlService if failing_step == 'create_run' else sync_orchestrator
    monkeypatch.setattr(failing_owner, failing_step, _raise)
    monkeypatch.setattr(sync_orchestrator.TelegramNotifier, 'send', lambda self, message: None)

    try:
        if failing_step == 'create_run':
            with pytest.raises(RuntimeError, match='simulated create_run failure'):
                sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')
        else:
            result = sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')
            assert result['status'] == 'failed'

        verify_db = _bind_database_to_test_url()
        verify_session = verify_db.get_db()
        control = SyncControlService()
        try:
            assert control.acquire_lock(verify_session) is True, (
                f'run_sync_job left the advisory lock held after {failing_step} failed'
            )
            control.release_lock(verify_session)
        finally:
            verify_session.close()
            verify_db.engine.dispose()
    finally:
        for database in held_databases:
            database.engine.dispose()


def test_worker_reaper_abandons_a_running_run_only_while_no_sync_holds_the_lock(pg_session_factory):
    """The reaper's fakes (test_sync_worker) hand it a canned answer; here the answer comes from the real lock: a
    'running' row of a live sync (lock held on another connection) must survive, an orphan (lock free) must not."""
    database = _bind_database_to_test_url()  # the fixture has just built the schema
    session = database.get_db()
    live_sync = database.engine.connect().execution_options(isolation_level='AUTOCOMMIT')
    control = SyncControlService()
    try:
        session.add(SyncRun(mode='full', trigger_type='queued', status='running', initiator='pytest',
                            started_at=utcnow()))
        session.commit()

        assert control.acquire_lock(live_sync) is True
        sync_worker.reap_orphans_if_no_sync_running(database, session, control, SyncJobService())
        session.expire_all()
        assert session.query(SyncRun).one().status == 'running', 'a live sync was declared dead'

        control.release_lock(live_sync)
        sync_worker.reap_orphans_if_no_sync_running(database, session, control, SyncJobService())
        session.expire_all()
        assert session.query(SyncRun).one().status == 'abandoned', 'an orphaned run was left running'
    finally:
        live_sync.close()
        session.close()
        database.engine.dispose()


def test_worker_processes_queued_job(pg_session_factory, monkeypatch):
    service = SyncJobService()
    session = pg_session_factory()
    try:
        # sync_jobs.run_id is a real foreign key: the faked run has to exist.
        run = SyncRun(trigger_type='pytest', mode='incremental', status='success', started_at=utcnow())
        session.add(run)
        session.commit()
        run_id = run.id
        job = service.enqueue_job(session, 'incremental', 'pytest')
    finally:
        session.close()

    class BoundDatabase:
        def __init__(self, session_factory):
            self._session_factory = session_factory

        def get_db(self):
            return self._session_factory()

    monkeypatch.setattr(sync_worker, 'init_database', lambda *args, **kwargs: BoundDatabase(pg_session_factory))
    monkeypatch.setattr(sync_worker, 'run_sync_job', lambda **kwargs: {'status': 'success', 'run_id': run_id})
    assert sync_worker.process_next_job() is True

    session = pg_session_factory()
    try:
        saved = session.get(SyncJob, job.id)
        assert saved.status == 'success'
        assert saved.run_id == run_id
        assert saved.finished_at is not None
    finally:
        session.close()


@pytest.mark.asyncio
async def test_postgres_administrator_attribution_uses_local_shifts_and_role_periods(
    pg_session_factory,
):
    async_url = _test_database_url().set(drivername='postgresql+asyncpg')
    engine = create_async_engine(async_url)
    try:
        async with AsyncSession(engine) as db:
            # One flush per row: without relationship() between these models the unit of work
            # does not order inserts by foreign key, and PostgreSQL enforces them.
            for row in [
                Group(id=1, title='G1'),
                PortalAccount(id=1, label='Tenant', created_at=datetime(2025, 1, 1)),
                Company(
                    id=1,
                    title='Salon',
                    group_id=1,
                    portal_account_id=1,
                    timezone='Europe/Moscow',
                    reporting_start_date=date(2025, 1, 1),
                ),
                Staff(id=1, name='Barber', position='Барбер', company_id=1),
                Staff(id=2, name='Role transition', position='Администратор', company_id=1),
                Client(
                    id=1,
                    name='Client',
                    company_id=1,
                    visits_count=1,
                    last_visit_date=date(2025, 1, 31),
                ),
                ServiceCatalog(company_id=1, service_id=10, title='Extra', updated_at=datetime(2025, 1, 1)),
                *extra_service(1, 10),
                PlanStaffInput(
                    period_start=date(2025, 1, 1),
                    period_end=date(2025, 1, 31),
                    company_id=1,
                    staff_id=2,
                    staff_category='administrator',
                    updated_at=datetime(2025, 1, 1),
                ),
                PlanStaffInput(
                    period_start=date(2025, 2, 1),
                    period_end=date(2025, 2, 28),
                    company_id=1,
                    staff_id=2,
                    staff_category='barber',
                    updated_at=datetime(2025, 2, 1),
                ),
                PlanStaffInput(
                    period_start=date(2025, 3, 1),
                    period_end=date(2025, 3, 31),
                    company_id=1,
                    staff_id=2,
                    staff_category='administrator',
                    updated_at=datetime(2025, 3, 1),
                ),
                StaffSchedule(
                    staff_id=2,
                    company_id=1,
                    date=date(2025, 1, 10),
                    slot_from=time(10),
                    slot_to=time(12),
                ),
                StaffSchedule(
                    staff_id=2,
                    company_id=1,
                    date=date(2025, 1, 10),
                    slot_from=time(10),
                    slot_to=time(12),
                ),
                StaffSchedule(
                    staff_id=2,
                    company_id=1,
                    date=date(2025, 3, 10),
                    slot_from=time(22),
                    slot_to=time(2),
                ),
                StaffSchedule(
                    staff_id=2,
                    company_id=1,
                    date=date(2025, 2, 1),
                    slot_from=time(0),
                    slot_to=time(3),
                ),
                SyncSourceState(
                    company_id=1,
                    source=STAFF_SCHEDULE_SOURCE,
                    period_start=date(2024, 12, 31),
                    period_end=date(2025, 12, 31),
                ),
            ]:
                db.add(row)
                await db.flush()
            for appointment_id, appointment_date, appointment_datetime, master_id, qty in (
                (1, date(2025, 1, 10), datetime(2025, 1, 10, 7, 30), 1, 2),
                (2, date(2025, 2, 10), datetime(2025, 2, 10, 7, 30), 2, 5),
                (3, date(2025, 3, 11), datetime(2025, 3, 10, 22, 30), 1, 7),
            ):
                db.add_all([
                    Appointment(
                        id=appointment_id,
                        company_id=1,
                        staff_id=master_id,
                        date=appointment_date,
                        datetime=appointment_datetime,
                        attendance=1,
                    ),
                    Transaction(
                        id=appointment_id,
                        appointment_id=appointment_id,
                        company_id=1,
                        service_id=10,
                        service_title='Extra',
                        amount=qty,
                    ),
                ])
            db.add_all([
                Appointment(
                    id=10,
                    company_id=1,
                    staff_id=1,
                    client_id=1,
                    date=date(2025, 1, 31),
                    datetime=datetime(2025, 1, 31, 12),
                    attendance=1,
                ),
                Appointment(
                    id=11,
                    company_id=1,
                    staff_id=1,
                    client_id=1,
                    date=date(2025, 2, 10),
                    datetime=datetime(2025, 2, 10, 10),
                    create_date=datetime(2025, 1, 31, 22, 30),
                    attendance=0,
                ),
            ])
            await db.commit()

            january = await dashboard_service.fetch_plan_fact(
                db,
                date(2025, 1, 1),
                date(2025, 1, 31),
                company_id=1,
                factual_at=datetime(2026, 1, 1),
            )
            plan_fact = await dashboard_service.fetch_plan_fact(
                db,
                date(2025, 1, 1),
                date(2025, 12, 31),
                company_id=1,
                factual_at=datetime(2026, 1, 1),
            )

            # January: the barber's visit with the extras (2) is credited to him; the other January visit has none.
            january_group = next(group for group in january['groups'] if group['staff_id'] == 2)
            january_cells = {cell['code']: cell for cell in january_group['metrics']}
            assert january_cells['extra_services_qty']['fact'] == 2.0
            staff_group = next(group for group in plan_fact['groups'] if group['staff_id'] == 2)
            cells = {cell['code']: cell for cell in staff_group['metrics']}
            assert cells['extra_services_qty']['fact'] == 14.0
            # 14 extras over four visits: two credited in January, his own in February, one in March.
            assert cells['extra_services_pct']['fact'] == pytest.approx(350.0)
            assert cells['opz_qty']['fact'] == 0.0
            # The visit is rebooked at 22:30 UTC on 31 January, which is already 1 February in Moscow.
            for window, expected in (
                ((date(2025, 1, 1), date(2025, 1, 31)), 0),
                ((date(2025, 2, 1), date(2025, 2, 28)), 1),
            ):
                summary = await dashboard_service.fetch_summary(
                    db, *window, company_id=1, factual_at=datetime(2026, 1, 1),
                )
                assert summary['visit_metrics']['opz_qty'] == expected, window

            db.add(Appointment(
                id=4,
                company_id=1,
                staff_id=1,
                date=date(2025, 4, 10),
                datetime=None,
                attendance=1,
            ))
            await db.commit()
            # The per-session caches in db.info assume a session is one request and facts do not change
            # under it; a new fact means a new request in production, so start from an empty cache.
            db.info.clear()
            summary = await dashboard_service.fetch_summary(
                db,
                date(2025, 1, 1),
                date(2025, 12, 31),
                company_id=1,
                staff_id=2,
                factual_at=datetime(2026, 1, 1),
            )
            assert summary['source_status'] == 'partial'
            assert summary['missing_sources'] == ['appointments_detail']

            saved_inputs = (
                await db.execute(
                    select(PlanStaffInput)
                    .where(PlanStaffInput.staff_id == 2)
                    .order_by(PlanStaffInput.period_start)
                )
            ).scalars().all()
            assert [row.staff_category for row in saved_inputs] == [
                'administrator',
                'barber',
                'administrator',
            ]
    finally:
        await engine.dispose()


def _tenant_with_user_and_credential(session):
    """One tenant whose user wrote an audit event and whose credential is referenced by a sync job and its event."""
    now = datetime(2026, 1, 1)
    session.add(PortalAccount(id=1, label='Tenant', created_at=now))
    session.flush()
    session.add_all([
        PortalUser(
            id=1, portal_account_id=1, email='owner@example.com', password_hash='x', role='owner', created_at=now
        ),
        YClientsCredential(
            id=1, portal_account_id=1, title='Cred', partner_token_encrypted='x', login_encrypted='x',
            password_encrypted='x', created_at=now, updated_at=now,
        ),
    ])
    session.flush()
    session.add_all([
        PortalAuditEvent(id=1, actor_user_id=1, portal_account_id=1, action='plan_settings.updated', created_at=now),
        PortalRefreshToken(id=1, user_id=1, token_hash='h' * 64, expires_at=now, created_at=now),
        SyncJob(id=1, mode='incremental', status='success', portal_account_id=1, credential_id=1, requested_at=now),
    ])
    session.flush()
    session.add(SyncJobEvent(id=1, job_id=1, portal_account_id=1, credential_id=1, status='success', created_at=now))
    session.commit()


def test_deleting_a_user_who_wrote_audit_events_keeps_the_events(pg_session_factory):
    session = pg_session_factory()
    try:
        _tenant_with_user_and_credential(session)

        session.execute(text('DELETE FROM system.portal_users WHERE id = 1'))
        session.commit()

        assert session.execute(select(PortalAuditEvent.actor_user_id)).scalar_one() is None
        assert session.execute(select(PortalRefreshToken.id)).first() is None
    finally:
        session.close()


def test_deleting_a_credential_referenced_by_sync_jobs_keeps_the_history(pg_session_factory):
    session = pg_session_factory()
    try:
        _tenant_with_user_and_credential(session)

        session.execute(text('DELETE FROM system.yclients_credentials WHERE id = 1'))
        session.commit()

        assert session.execute(select(SyncJob.credential_id)).scalar_one() is None
        assert session.execute(select(SyncJobEvent.credential_id)).scalar_one() is None
    finally:
        session.close()


@pytest.mark.asyncio
async def test_postgres_opz_split_counts_first_visits_per_branch(pg_session_factory):
    """The tuple IN and the grouped first-day join only run on PostgreSQL in production."""
    async_url = _test_database_url().set(drivername='postgresql+asyncpg')
    engine = create_async_engine(async_url)

    def visit(id, company_id, client_id, day, created=None, attendance=1):
        return Appointment(
            id=id, company_id=company_id, client_id=client_id, staff_id=company_id, date=day,
            datetime=datetime.combine(day, time(12)), attendance=attendance,
            create_date=created or datetime(2024, 1, 1, 9),
        )

    try:
        async with AsyncSession(engine) as db:
            for row in [
                Group(id=1, title='G1'),
                Company(id=1, title='Salon', group_id=1, timezone='UTC'),
                Company(id=2, title='Second salon', group_id=1, timezone='UTC'),
                Staff(id=1, name='Barber one', position='Барбер', company_id=1),
                Staff(id=2, name='Barber two', position='Барбер', company_id=2),
                # Branch 1: client 1 first comes on March 3 and is rebooked twice; client 2 is a repeat.
                visit(1, 1, 1, date(2025, 3, 3)),
                visit(2, 1, 1, date(2025, 3, 20), created=datetime(2025, 3, 3, 13)),
                visit(3, 1, 1, date(2025, 4, 10), created=datetime(2025, 3, 20, 13), attendance=0),
                visit(4, 1, 2, date(2025, 1, 10)),
                visit(5, 1, 2, date(2025, 3, 5)),
                # Branch 2 reuses client id 2: its first visit there, rebooked.
                visit(6, 2, 2, date(2025, 3, 12)),
                visit(7, 2, 2, date(2025, 4, 2), created=datetime(2025, 3, 12, 13), attendance=0),
            ]:
                db.add(row)
                await db.flush()
            await db.commit()

            metrics = (await dashboard_service.fetch_summary(
                db, date(2025, 3, 1), date(2025, 3, 31), allowed_company_ids=[1, 2],
            ))['visit_metrics']
            facts = await reports_year_over_year.fetch_year_over_year_facts(
                db, date(2025, 1, 1), date(2025, 12, 31), None, None, [1, 2],
            )
            second_branch = (await dashboard_service.fetch_summary(
                db, date(2025, 3, 1), date(2025, 3, 31), company_id=2, factual_at=datetime(2026, 1, 1),
            ))['visit_metrics']

            assert (metrics['first_visits'], metrics['repeat_visits']) == (2, 2)
            assert (metrics['opz_first_visit_qty'], metrics['opz_repeat_visit_qty']) == (2.0, 1.0)
            assert facts['monthly'][2025][3]['first_visits'] == 2
            assert (second_branch['first_visits'], second_branch['repeat_visits']) == (1, 0)
            assert (second_branch['opz_first_visit_qty'], second_branch['opz_repeat_visit_qty']) == (1.0, 0.0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_branch_order_puts_the_saved_order_first_and_unsaved_branches_by_opening_date(
    pg_session_factory,
):
    """NULLS LAST and the correlated sort_order subquery are PostgreSQL behaviour; the row lock is a no-op elsewhere."""
    async_url = _test_database_url().set(drivername='postgresql+asyncpg')
    engine = create_async_engine(async_url)
    try:
        async with AsyncSession(engine) as db:
            db.add_all([
                Group(id=1, title='G1'),
                PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
            ])
            await db.flush()
            db.add_all([
                Company(id=5, title='Echo', group_id=1, reporting_start_date=date(2025, 1, 1)),
                Company(id=3, title='Charlie', group_id=1, reporting_start_date=date(2024, 6, 1)),
                Company(id=9, title='Alpha', group_id=1, reporting_start_date=date(2024, 6, 1)),
                Company(id=7, title='Bravo', group_id=1),
                Company(id=2, title='Delta', group_id=1),
            ])
            await db.flush()
            db.add_all([PortalBranch(portal_account_id=1, company_id=company) for company in (5, 3, 9, 7, 2)])
            await db.commit()

            async def listed():
                rows = await branches.fetch_branches(db, [2, 3, 5, 7, 9], force_allowed=True)
                return [row['id'] for row in rows]

            # Opening date, no date last, id as the tiebreak (3 and 9 open the same day).
            assert await listed() == [3, 9, 5, 2, 7]

            await branches.save_branch_order(db, 1, [2, 5, 7, 9, 3])
            await db.commit()
            assert await listed() == [2, 5, 7, 9, 3]
            assert [row['id'] for row in await branches.fetch_tenant_branch_order(db, 1)] == [2, 5, 7, 9, 3]

            # A branch the owner never placed goes after every placed one, then by the default key.
            await db.execute(text('UPDATE system.portal_branches SET sort_order = NULL WHERE company_id IN (3, 5)'))
            await db.commit()
            assert await listed() == [2, 7, 9, 3, 5]

            with pytest.raises(ValueError):
                await branches.save_branch_order(db, 1, [2, 5, 7, 9])
            await db.rollback()

            await branches.save_branch_order(db, 1, [])
            await db.commit()
            assert await listed() == [3, 9, 5, 2, 7]
            sort_orders = (await db.execute(select(PortalBranch.sort_order))).scalars().all()
            assert sort_orders == [None] * 5
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_racing_links_give_a_row_and_a_branch_to_one_winner(pg_session_factory):
    """The claim is a guarded UPDATE and the account row is locked: SQLite has neither, only here is the race real."""
    import asyncio

    from portal_staff_link import StaffLinkConflict, link_staff

    async_url = _test_database_url().set(drivername='postgresql+asyncpg')
    engine = create_async_engine(async_url)

    def account(user_id, role='admin'):
        return PortalUser(
            id=user_id, portal_account_id=1, email=f'user{user_id}@example.com', password_hash='x', role=role,
            is_active=True, created_at=datetime(2026, 1, 1),
        )

    async def attempt(user_id, staff_id):
        async with AsyncSession(engine) as db:
            user = await db.get(PortalUser, user_id)
            try:
                await link_staff(
                    db, actor_user_id=1, user=user, staff_id=staff_id, user_branch_ids=[1], scope_branch_ids=[1]
                )
                await db.commit()
                return 'linked'
            except StaffLinkConflict:
                await db.rollback()
                return 'conflict'

    try:
        async with AsyncSession(engine) as db:
            db.add_all([Group(id=1, title='G1'), PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1))])
            await db.flush()
            db.add(Company(id=1, title='Salon', group_id=1))
            await db.flush()
            db.add_all([
                PortalBranch(portal_account_id=1, company_id=1),
                account(1, 'owner'), account(10), account(11),
                Staff(id=100, external_id=100, name='Anna', position='Администратор', company_id=1),
                Staff(id=101, external_id=101, name='Boris', position='Администратор', company_id=1),
                Staff(id=102, external_id=102, name='Vera', position='Администратор', company_id=1),
            ])
            await db.commit()

        # Two accounts, one row.
        first = await asyncio.gather(attempt(10, 100), attempt(11, 100))
        assert sorted(first) == ['conflict', 'linked']
        winner, loser = (10, 11) if first[0] == 'linked' else (11, 10)
        # One account, two rows of the same branch.
        second = await asyncio.gather(attempt(loser, 101), attempt(loser, 102))
        assert sorted(second) == ['conflict', 'linked']
        async with AsyncSession(engine) as db:
            rows = (
                await db.execute(select(Staff.id, Staff.portal_user_id).where(Staff.portal_user_id.is_not(None)))
            ).all()
        assert sorted((row.portal_user_id, row.id) for row in rows if row.portal_user_id == winner) == [(winner, 100)]
        assert len([row for row in rows if row.portal_user_id == loser]) == 1
    finally:
        await engine.dispose()


# ---------- code that only PostgreSQL runs ----------

LOCK_WAIT = "SET LOCAL lock_timeout = '300ms'"


def _pg_async_engine():
    return create_async_engine(_test_database_url().set(drivername='postgresql+asyncpg'))


async def _seed_rows(db, rows):
    # One flush per row: without relationship() between these models the unit of work does not order
    # inserts by foreign key, and PostgreSQL enforces them.
    for row in rows:
        db.add(row)
        await db.flush()


@pytest.mark.asyncio
async def test_postgres_new_portal_user_id_follows_the_highest_existing_id(pg_session_factory):
    """Accounts made from the CRM take `id = staff.id`; the sequence must not hand out an id they already hold."""
    from portal_account_provision import _ensure_portal_user_id_sequence

    def user(user_id, email):
        return PortalUser(
            id=user_id, portal_account_id=1, email=email, password_hash='x', role='barber', is_active=True,
            created_at=datetime(2026, 1, 1),
        )

    engine = _pg_async_engine()
    try:
        async with AsyncSession(engine) as db:
            await _seed_rows(db, [
                PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
                user(500, 'crm@example.com'),
                user(3, 'early@example.com'),
            ])
            await _ensure_portal_user_id_sequence(db)
            fresh = PortalUser(
                portal_account_id=1, email='made-by-hand@example.com', password_hash='x', role='barber',
                is_active=True, created_at=datetime(2026, 1, 1),
            )
            db.add(fresh)
            await db.flush()

            assert fresh.id > 500
    finally:
        await engine.dispose()


def test_postgres_two_workers_claim_different_jobs(pg_session_factory):
    """`SKIP LOCKED`: a worker meeting a row another worker holds moves on instead of waiting or doubling up."""
    service = SyncJobService()
    holder, worker, check = pg_session_factory(), pg_session_factory(), pg_session_factory()
    try:
        finished = service.enqueue_job(check, 'incremental', 'test')
        finished.status = 'success'
        check.commit()
        first = service.enqueue_job(check, 'incremental', 'test').id
        second = service.enqueue_job(check, 'incremental', 'test').id
        held = holder.execute(text(
            "SELECT id FROM system.sync_jobs WHERE status = 'queued' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1"
        )).scalar_one()
        assert held == first

        # Without SKIP LOCKED the claim would wait for the holder; fail fast instead of hanging the suite.
        worker.execute(text(LOCK_WAIT))
        claimed = service.claim_next_job(worker)

        assert claimed is not None and claimed.id == second and claimed.status == 'running'
        holder.rollback()
        check.expire_all()
        assert check.get(SyncJob, first).status == 'queued'
    finally:
        for session in (holder, worker, check):
            session.rollback()
            session.close()


async def _hold_advisory_lock(engine, namespace, key):
    holder = AsyncSession(engine)
    try:
        await holder.execute(text(f'SELECT pg_advisory_xact_lock({int(namespace)}, {int(key)})'))
    except BaseException:
        await holder.close()
        raise
    return holder


def _assert_lock_timeout(excinfo):
    # 55P03 is lock_not_available: the wait was what failed, not some other database error.
    assert excinfo.value.orig.sqlstate == '55P03'


@pytest.mark.asyncio
async def test_postgres_plan_save_waits_for_the_month_lock(pg_session_factory):
    """Two saves of one month must queue up; a lost or re-keyed lock would let them collide on the unique indexes."""
    from plan_settings import PLAN_SETTINGS_LOCK_NAMESPACE, save_plan_settings

    engine = _pg_async_engine()
    holder = None

    async def save(month):
        async with AsyncSession(engine) as db:
            await db.execute(text(LOCK_WAIT))
            try:
                await save_plan_settings(
                    db, month, [{'company_id': 1, 'group_pcts': {}}], [], actor_user_id=None, portal_account_id=None,
                )
            finally:
                await db.rollback()

    try:
        async with AsyncSession(engine) as db:
            await _seed_rows(db, [Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
            await db.commit()
        holder = await _hold_advisory_lock(engine, PLAN_SETTINGS_LOCK_NAMESPACE, 2025 * 12 + 1)

        with pytest.raises(DBAPIError) as waiting:
            await save('2025-01')
        _assert_lock_timeout(waiting)
        await save('2025-02')

        await holder.rollback()
        await save('2025-01')
    finally:
        if holder is not None:
            await holder.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_plan_save_asks_for_the_month_lock_before_reading_the_snapshot(pg_session_factory):
    """With the month lock and the settings table both held, the save must stall on the lock, not on the snapshot.

    A lock taken after the snapshot lets the second save plan on the month as it was before the first one wrote."""
    from plan_settings import PLAN_SETTINGS_LOCK_NAMESPACE, save_plan_settings

    engine = _pg_async_engine()
    holder = None
    try:
        async with AsyncSession(engine) as db:
            await _seed_rows(db, [Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)])
            await db.commit()
        holder = await _hold_advisory_lock(engine, PLAN_SETTINGS_LOCK_NAMESPACE, 2025 * 12 + 1)
        await holder.execute(text('LOCK TABLE plan_branch_settings IN ACCESS EXCLUSIVE MODE'))

        async with AsyncSession(engine) as db:
            await db.execute(text(LOCK_WAIT))
            with pytest.raises(DBAPIError) as waiting:
                try:
                    await save_plan_settings(
                        db, '2025-01', [{'company_id': 1, 'group_pcts': {}}], [],
                        actor_user_id=None, portal_account_id=None,
                    )
                finally:
                    await db.rollback()
        _assert_lock_timeout(waiting)
        assert 'pg_advisory_xact_lock' in waiting.value.statement
    finally:
        if holder is not None:
            await holder.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_kpi_group_writes_of_a_tenant_wait_for_the_tenant_lock(pg_session_factory):
    """Without it two first creates both pass the duplicate-title check: a tenant with no groups has no row to lock."""
    from kpi_group_admin import KPI_GROUPS_LOCK_NAMESPACE, create_group

    engine = _pg_async_engine()
    holder = None

    async def create(tenant_id, title):
        async with AsyncSession(engine) as db:
            await db.execute(text(LOCK_WAIT))
            try:
                await create_group(db, portal_account_id=tenant_id, actor_user_id=None, title=title)
            finally:
                await db.rollback()

    try:
        async with AsyncSession(engine) as db:
            await _seed_rows(db, [
                PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
                PortalAccount(id=2, label='Other tenant', created_at=datetime(2026, 1, 1)),
            ])
            await db.commit()
        holder = await _hold_advisory_lock(engine, KPI_GROUPS_LOCK_NAMESPACE, 1)

        with pytest.raises(DBAPIError) as waiting:
            await create(1, 'Wax')
        _assert_lock_timeout(waiting)
        await create(2, 'Wax')
    finally:
        if holder is not None:
            await holder.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_kpi_group_edits_wait_for_the_tenant_lock_too(pg_session_factory):
    """Renaming and archiving take the lock as creation does: a group cannot be archived between two checks."""
    from kpi_group_admin import KPI_GROUPS_LOCK_NAMESPACE, create_group, update_groups

    engine = _pg_async_engine()
    holder = None
    try:
        async with AsyncSession(engine) as db:
            await _seed_rows(db, [PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1))])
            await db.commit()
            group_id = (await create_group(db, portal_account_id=1, actor_user_id=None, title='Wax'))['id']
        holder = await _hold_advisory_lock(engine, KPI_GROUPS_LOCK_NAMESPACE, 1)

        async with AsyncSession(engine) as db:
            await db.execute(text(LOCK_WAIT))
            with pytest.raises(DBAPIError) as waiting:
                try:
                    await update_groups(
                        db, portal_account_id=1, actor_user_id=None, changes=[{'id': group_id, 'title': 'Waxing'}],
                    )
                finally:
                    await db.rollback()
        _assert_lock_timeout(waiting)
    finally:
        if holder is not None:
            await holder.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_service_staff_name_sql_matches_the_python_rule(pg_session_factory):
    """`_business_staff_id_condition` (SQL) and `models.is_service_staff_name` (Python) are one rule written twice.

    Known difference, deliberately not asserted: SQL `trim` strips only spaces while Python `strip()` strips any
    whitespace (tab, NBSP, newline). The upper-case spellings need a database ctype that folds Cyrillic: true for
    the `postgres:16` image and a UTF-8 local database; on a `C`-ctype database drop them from NAMES.
    """
    from models import is_service_staff_name

    names = [
        'Лист ожидания', '  Лист ожидания ', 'ЛИСТ ОЖИДАНИЯ', 'Администратор', 'администратор Admin A',
        'АДМИНИСТРАТОР Х', 'Администратор2', 'Barber A', 'Barber B', '',
    ]
    engine = _pg_async_engine()
    try:
        async with AsyncSession(engine) as db:
            rows = [Group(id=1, title='G'), Company(id=1, title='Salon', group_id=1)]
            for number, name in enumerate(names, start=1):
                rows += [
                    Staff(id=number, name=name, position='Барбер', company_id=1),
                    Appointment(id=number, company_id=1, staff_id=number, date=date(2025, 1, 10), attendance=1),
                ]
            await _seed_rows(db, rows)
            await db.commit()

            counted = set((await db.execute(
                select(Appointment.id).where(dashboard_filters.business_appointment_condition())
            )).scalars())

        expected = {number for number, name in enumerate(names, start=1) if not is_service_staff_name(name)}
        assert counted == expected
    finally:
        await engine.dispose()


def _visit(visit_id, company_id, moment_utc, *, day=None, seconds=3600, attendance=1, staff_id=None):
    """A visit as it is stored: `datetime` naive UTC, `date` the branch's own day."""
    return Appointment(
        id=visit_id, company_id=company_id, staff_id=staff_id, datetime=moment_utc, seance_length=seconds,
        date=day or moment_utc.date(), attendance=attendance,
    )


@pytest.mark.asyncio
async def test_postgres_peak_load_buckets_by_the_branch_local_weekday_and_hour(pg_session_factory):
    """The SQL time conversion and grouping run only on PostgreSQL; the oracle below is the same rule in Python."""
    import reports_operations
    from report_payload import ReportRequest

    zones = {1: 'Europe/Moscow', 2: 'Asia/Yekaterinburg'}
    # (company, UTC moment, booked seconds). The pairs around 21:00 / 19:00 UTC straddle the local midnight.
    placed = [
        (1, datetime(2025, 3, 9, 20, 30), 3600),   # Sunday 23:30 in Moscow
        (1, datetime(2025, 3, 9, 21, 30), 1800),   # Monday 00:30: the next weekday, hour 0
        (1, datetime(2025, 3, 10, 8, 0), 5400),
        (1, datetime(2025, 3, 10, 8, 20), 600),    # same cell as the one above
        (2, datetime(2025, 3, 9, 18, 59), 1200),   # Sunday 23:59 in Yekaterinburg
        (2, datetime(2025, 3, 9, 19, 0), 2400),    # Monday 00:00
    ]
    engine = _pg_async_engine()
    try:
        async with AsyncSession(engine) as db:
            rows = [
                Group(id=1, title='G'),
                *[Company(id=number, title=f'Branch {number}', group_id=1, timezone=zone)
                  for number, zone in zones.items()],
                Staff(id=1, name='Barber A', position='Барбер', company_id=1),
                Staff(id=2, name='Barber B', position='Барбер', company_id=2),
            ]
            for number, (company, moment, seconds) in enumerate(placed, start=1):
                local = moment.replace(tzinfo=UTC).astimezone(ZoneInfo(zones[company]))
                rows.append(_visit(number, company, moment, day=local.date(), seconds=seconds, staff_id=company))
            rows += [
                _visit(20, 1, None, day=date(2025, 3, 10), seconds=900, staff_id=1),   # no time: unplaced
                _visit(21, 1, datetime(2025, 3, 10, 9, 0), attendance=0, staff_id=1),  # did not happen
            ]
            await _seed_rows(db, rows)
            await db.commit()

            cells, unplaced = await reports_operations._local_visit_cells(ReportRequest(
                db=db, base={'cards': [], 'charts': [], 'tables': [], 'notes': []},
                start=date(2025, 3, 1), end=date(2025, 3, 31), company_id=None, staff_id=None, granularity='day',
                allowed_company_ids=[1, 2], factual_at=datetime(2025, 12, 31),
            ))

        expected: dict[tuple[int, int], list[int]] = {}
        for company, moment, seconds in placed:
            local = moment.replace(tzinfo=UTC).astimezone(ZoneInfo(zones[company]))
            cell = expected.setdefault((local.isoweekday(), local.hour), [0, 0])
            cell[0] += 1
            cell[1] += seconds
        assert dict(cells) == expected
        assert unplaced == [1, 900]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_schedule_condition_matches_the_python_mirror(pg_session_factory):
    """`_postgres_administrator_schedule_condition` and `_scheduled_staff_ids_by_appointment` are one rule twice."""
    zones = {1: 'Europe/Moscow', 2: 'Asia/Yekaterinburg'}
    administrators = {1: 2, 2: 5}
    shifts = [
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 3, 10), slot_from=time(10), slot_to=time(12)),
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 3, 11), slot_from=time(22), slot_to=time(2)),
        # Another administrator of the same branch, on the same day, at a different hour.
        StaffSchedule(staff_id=3, company_id=1, date=date(2025, 3, 10), slot_from=time(14), slot_to=time(16)),
        StaffSchedule(staff_id=5, company_id=2, date=date(2025, 3, 10), slot_from=time(22), slot_to=time(2)),
        # A shift row of the other branch's administrator filed under this branch: it must not reach its visits.
        StaffSchedule(staff_id=5, company_id=1, date=date(2025, 3, 10), slot_from=time(10), slot_to=time(12)),
        # Equal start and end: a full day, as the Python mirror reads it.
        StaffSchedule(staff_id=2, company_id=1, date=date(2025, 3, 13), slot_from=time(9), slot_to=time(9)),
    ]
    # Moscow is UTC+3, Yekaterinburg UTC+5. Edges: a shift starts inclusively and ends exclusively; the morning
    # after an overnight shift still belongs to the shift's own day; 21:30 UTC is already the next local day.
    visits_utc = {
        1: [
            datetime(2025, 3, 10, 6, 59), datetime(2025, 3, 10, 7, 0), datetime(2025, 3, 10, 8, 59),
            datetime(2025, 3, 10, 9, 0), datetime(2025, 3, 11, 18, 59), datetime(2025, 3, 11, 19, 0),
            datetime(2025, 3, 11, 21, 30), datetime(2025, 3, 11, 22, 59), datetime(2025, 3, 11, 23, 0),
            datetime(2025, 3, 12, 8, 0), datetime(2025, 3, 10, 12, 0), datetime(2025, 3, 13, 12, 0),
        ],
        2: [
            datetime(2025, 3, 10, 16, 59), datetime(2025, 3, 10, 17, 0), datetime(2025, 3, 11, 20, 30),
            datetime(2025, 3, 11, 21, 0), datetime(2025, 3, 11, 7, 0), datetime(2025, 3, 10, 6, 0),
            datetime(2025, 3, 10, 20, 0),
        ],
    }
    engine = _pg_async_engine()
    try:
        async with AsyncSession(engine) as db:
            rows = [
                Group(id=1, title='G'),
                *[Company(id=number, title=f'Branch {number}', group_id=1, timezone=zone)
                  for number, zone in zones.items()],
                *[Staff(id=staff, name=f'Admin {staff}', position='Администратор', company_id=1) for staff in (2, 3)],
                Staff(id=5, name='Admin 5', position='Администратор', company_id=2),
                *shifts,
            ]
            visit_id = 0
            for company, moments in visits_utc.items():
                for moment in moments:
                    visit_id += 1
                    rows.append(_visit(visit_id, company, moment))
            await _seed_rows(db, rows)
            await db.commit()

            for company, zone_name in zones.items():
                staff = administrators[company]
                via_sql = set((await db.execute(
                    select(Appointment.id).where(
                        Appointment.company_id == company,
                        admin_attribution._postgres_administrator_schedule_condition(staff, zone_name),
                    )
                )).scalars())
                visits = (await db.execute(
                    select(Appointment.id, Appointment.datetime).where(Appointment.company_id == company)
                )).all()
                shift_rows = (await db.execute(
                    select(StaffSchedule.staff_id, StaffSchedule.date, StaffSchedule.slot_from, StaffSchedule.slot_to)
                    .where(StaffSchedule.company_id == company, StaffSchedule.staff_id == staff)
                )).all()
                mirrored = admin_attribution._scheduled_staff_ids_by_appointment(
                    visits, shift_rows, ZoneInfo(zone_name), date(2025, 3, 1), date(2025, 3, 31)
                )
                via_python = {visit for visit, staff_ids in mirrored.items() if staff in staff_ids}

                assert via_sql == via_python, zone_name
                assert via_sql, 'the scenario must cover something, or the comparison proves nothing'
                assert len(via_sql) < len(visits), 'and leave something out'
    finally:
        await engine.dispose()


def _count(session, table):
    return session.execute(text(f'SELECT count(*) FROM {table}')).scalar_one()


def test_deleting_a_branch_takes_its_dependent_rows_with_it_as_in_production(pg_session_factory):
    """The foreign keys the metadata builds are the ON DELETE CASCADE ones production has; without them a delete test
    would raise where the real database cascades. (`staff.company_id` is not one of them: a branch with staff cannot
    be deleted, so the staff row here belongs to the branch that stays.)"""
    session = pg_session_factory()
    try:
        now = datetime(2025, 1, 1)
        period = {'period_start': date(2025, 1, 1), 'period_end': date(2025, 1, 31)}
        session.add_all([Group(id=1, title='G1'), PortalAccount(id=1, label='Tenant', created_at=now)])
        session.flush()
        session.add_all([Company(id=1, title='Gone', group_id=1), Company(id=2, title='Stays', group_id=1)])
        session.flush()
        session.add_all([
            Staff(id=1, name='Barber', position='Барбер', company_id=2),
            PortalBranch(portal_account_id=1, company_id=1),
            ServiceCatalog(company_id=1, service_id=1, title='Cut', updated_at=now),
            ServiceCategoryCatalog(company_id=1, category_id=1, title='Hair', updated_at=now),
            AccountCatalog(company_id=1, account_id=1, title='Cash', updated_at=now),
            GoodCategoryCatalog(company_id=1, category_id=1, title='Care', updated_at=now),
            GoodCatalog(company_id=1, good_id=1, title='Wax', updated_at=now),
        ])
        session.flush()
        for company_id in (1, 2):
            session.add_all([
                PlanBranchSetting(**period, company_id=company_id, updated_at=now),
                PlanStaffInput(**period, company_id=company_id, staff_id=1, staff_category='barber', updated_at=now),
                ManualFactMetric(
                    **period, company_id=company_id, staff_id=1, metric_code='reviews_qty', value=1, updated_at=now
                ),
            ])
        session.commit()

        session.execute(text('DELETE FROM companies WHERE id = 1'))
        session.commit()

        for table in ('plan_branch_settings', 'plan_staff_inputs', 'manual_fact_metrics'):
            assert _count(session, table) == 1, table
        for table in (
            'system.portal_branches', 'service_catalog', 'service_category_catalog', 'account_catalog',
            'good_category_catalog', 'good_catalog',
        ):
            assert _count(session, table) == 0, table
    finally:
        session.close()


def test_deleting_a_staff_member_takes_their_plan_inputs_and_manual_facts_with_it(pg_session_factory):
    session = pg_session_factory()
    try:
        now = datetime(2025, 1, 1)
        period = {'period_start': date(2025, 1, 1), 'period_end': date(2025, 1, 31), 'company_id': 1}
        session.add(Group(id=1, title='G1'))
        session.flush()
        session.add(Company(id=1, title='Salon', group_id=1))
        session.flush()
        session.add_all([
            Staff(id=1, name='Gone', position='Барбер', company_id=1),
            Staff(id=2, name='Stays', position='Барбер', company_id=1),
        ])
        session.flush()
        for staff_id in (1, 2):
            session.add_all([
                PlanStaffInput(**period, staff_id=staff_id, staff_category='barber', updated_at=now),
                ManualFactMetric(**period, staff_id=staff_id, metric_code='reviews_qty', value=1, updated_at=now),
            ])
        session.commit()

        session.execute(text('DELETE FROM staff WHERE id = 1'))
        session.commit()

        assert _count(session, 'plan_staff_inputs') == 1
        assert _count(session, 'manual_fact_metrics') == 1
    finally:
        session.close()


def test_deleting_a_tenant_takes_its_branch_links_with_it(pg_session_factory):
    session = pg_session_factory()
    try:
        now = datetime(2025, 1, 1)
        session.add_all([
            Group(id=1, title='G1'),
            PortalAccount(id=1, label='Gone', created_at=now),
            PortalAccount(id=2, label='Stays', created_at=now),
        ])
        session.flush()
        session.add_all([Company(id=1, title='A', group_id=1), Company(id=2, title='B', group_id=1)])
        session.flush()
        session.add_all([
            PortalBranch(portal_account_id=1, company_id=1),
            PortalBranch(portal_account_id=2, company_id=2),
        ])
        session.commit()

        session.execute(text('DELETE FROM system.portal_accounts WHERE id = 1'))
        session.commit()

        assert session.execute(text('SELECT portal_account_id FROM system.portal_branches')).scalars().all() == [2]
    finally:
        session.close()


def test_a_user_cannot_be_given_the_same_branch_twice(pg_session_factory):
    """`uq_portal_user_branch`, the unique constraint production carries on the user-branch link."""
    session = pg_session_factory()
    try:
        now = datetime(2025, 1, 1)
        session.add_all([Group(id=1, title='G1'), PortalAccount(id=1, label='Tenant', created_at=now)])
        session.flush()
        session.add(Company(id=1, title='A', group_id=1))
        session.flush()
        session.add(PortalUser(
            id=1, portal_account_id=1, email='owner@example.com', password_hash='x', role='owner',
            is_active=True, created_at=now,
        ))
        session.add(PortalUserBranch(user_id=1, company_id=1))
        session.commit()

        session.add(PortalUserBranch(user_id=1, company_id=1))
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
    finally:
        session.close()


async def _blocks_on_a_lock(engine, task) -> bool:
    """True once some backend of this database waits for a lock; False if `task` finished without ever waiting."""
    import asyncio

    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with engine.connect() as conn:
        for _ in range(500):
            if task.done():
                return False
            if await conn.scalar(query):
                return True
            await conn.rollback()  # pg_stat_activity is frozen for the length of a transaction
            await asyncio.sleep(0.01)
    raise AssertionError('the task neither finished nor waited for a lock')


@pytest.mark.asyncio
async def test_postgres_ending_all_sessions_waits_for_a_login_in_flight_and_deletes_its_session(pg_session_factory):
    """Without the user lock the DELETE cannot see the login's uncommitted session, which then stays alive."""
    import asyncio

    from httpx import ASGITransport, AsyncClient

    from api import app
    from auth_sessions import revoke_user_sessions
    from database import get_async_db
    from helpers import cached_password_hash

    engine = _pg_async_engine()
    before_commit, may_commit = asyncio.Event(), asyncio.Event()
    tasks = []

    async def held_db():
        async with AsyncSession(engine, expire_on_commit=False) as db:
            commit = db.commit

            async def commit_when_allowed():
                before_commit.set()
                await may_commit.wait()
                await commit()

            db.commit = commit_when_allowed
            yield db

    async def end_all_sessions():
        async with AsyncSession(engine) as db:
            await revoke_user_sessions(db, 1)
            await db.commit()

    app.dependency_overrides[get_async_db] = held_db
    try:
        async with AsyncSession(engine) as db:
            await _seed_rows(db, [
                PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
                PortalUser(
                    id=1, portal_account_id=1, email='owner@example.com', role='owner', is_active=True,
                    password_hash=cached_password_hash('Owner12345!'), email_verified_at=datetime(2026, 1, 1),
                    created_at=datetime(2026, 1, 1),
                ),
            ])
            await db.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            login = asyncio.create_task(
                client.post('/auth/login', json={'email': 'owner@example.com', 'password': 'Owner12345!'})
            )
            tasks.append(login)
            await asyncio.wait_for(before_commit.wait(), 10)
            revoke = asyncio.create_task(end_all_sessions())
            tasks.append(revoke)
            waited = await _blocks_on_a_lock(engine, revoke)
            may_commit.set()
            response = await login
            await revoke

        assert waited
        assert response.status_code == 200
        async with AsyncSession(engine) as db:
            assert (await db.execute(select(PortalRefreshToken.id))).all() == []
    finally:
        may_commit.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        app.dependency_overrides.pop(get_async_db, None)
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('first', ['delete', 'link'])
async def test_postgres_deleting_a_user_and_linking_staff_to_it_never_leaves_a_dead_link(pg_session_factory, first):
    """`staff.portal_user_id` has no foreign key: whichever side gets there second has to see what the first did."""
    import asyncio

    from portal_staff_link import StaffLinkNotFound, link_staff
    from portal_staff_sync import detach_portal_user_staff

    engine = _pg_async_engine()
    tasks = []

    def account(user_id, role):
        return PortalUser(
            id=user_id, portal_account_id=1, email=f'user{user_id}@example.com', password_hash='x', role=role,
            is_active=True, created_at=datetime(2026, 1, 1),
        )

    async def delete(db, user):
        await detach_portal_user_staff(db, user.id)
        await db.delete(user)
        await db.flush()

    async def link(db, user):
        await link_staff(db, actor_user_id=1, user=user, staff_id=100, user_branch_ids=[1], scope_branch_ids=[1])

    try:
        async with AsyncSession(engine) as db:
            await _seed_rows(db, [
                Group(id=1, title='G1'), PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
                Company(id=1, title='Salon', group_id=1), PortalBranch(portal_account_id=1, company_id=1),
                account(1, 'owner'), account(10, 'admin'),
                Staff(id=100, external_id=100, name='Anna', position='Администратор', company_id=1),
            ])
            await db.commit()

        ahead, behind = (delete, link) if first == 'delete' else (link, delete)
        async with AsyncSession(engine) as holder, AsyncSession(engine) as waiter:
            # Both requests have read the account before either of them writes.
            held_user = await holder.get(PortalUser, 10)
            waiting_user = await waiter.get(PortalUser, 10)
            await ahead(holder, held_user)

            async def second():
                await behind(waiter, waiting_user)
                await waiter.commit()

            task = asyncio.create_task(second())
            tasks.append(task)
            waited = await _blocks_on_a_lock(engine, task)
            await holder.commit()
            if first == 'delete':
                with pytest.raises(StaffLinkNotFound):
                    await task
            else:
                await task

        assert waited
        async with AsyncSession(engine) as db:
            assert await db.get(PortalUser, 10) is None
            assert await db.scalar(select(Staff.portal_user_id).where(Staff.id == 100)) is None
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()
