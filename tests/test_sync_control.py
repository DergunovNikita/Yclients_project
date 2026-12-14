from datetime import datetime, timedelta

import pytest

from clock import utcnow
import sync_worker
from models import SyncJob, SyncJobEvent, SyncRun, SyncState, YClientsCredential
from sync_control import UNSCOPED_SUCCESS_STATE_KEY, SyncControlService
from sync_jobs import SyncJobService
from helpers import FakeConnection, FakeDatabase, FakeEngine, FakeSession
from helpers import sqlite_session_with_system as _sqlite_session


def test_status_payload_includes_last_successful_sync_at():
    with _sqlite_session([SyncState.__table__, SyncRun.__table__]) as session:
        service = SyncControlService()

        service.set_state(session, 'last_successful_sync_at', datetime(2026, 5, 29, 10, 3, 59))
        payload = service.get_status_payload(session)

        assert payload['last_successful_sync_at'] == '2026-05-29T10:03:59'


def _retention_session():
    """One session for both retention sweeps.

    Shared deliberately: each sweep owns its own tables (runs,
    jobs+job_events) and neither is the other's cascade, so the assertions that matter
    most are the ones proving a sweep left the other's tables alone. That needs all three
    present in the same session.
    """
    return _sqlite_session([
        SyncRun.__table__,
        SyncJob.__table__,
        SyncJobEvent.__table__,
        SyncState.__table__,
    ])


def _run(run_id, status, started_at, finished_at=None):
    return SyncRun(
        id=run_id,
        mode='incremental',
        trigger_type='manual',
        status=status,
        initiator='pytest',
        started_at=started_at,
        finished_at=finished_at,
    )


def test_purge_old_runs_deletes_old_finished_runs():
    with _retention_session() as session:
        old = datetime(2026, 1, 1)
        recent = datetime(2026, 5, 25)
        session.add(_run(1, 'success', old, old))
        session.add(_run(2, 'success', recent, recent))
        session.commit()

        deleted = SyncControlService().purge_old_runs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 1
        assert session.get(SyncRun, 1) is None
        assert session.get(SyncRun, 2) is not None


def test_purge_old_runs_removes_log_files_of_purged_runs_only_inside_the_log_dir(tmp_path, monkeypatch):
    import sync_control

    log_dir = tmp_path / 'logs'
    log_dir.mkdir()
    outside = tmp_path / 'sync_elsewhere.log'
    files = {name: log_dir / name for name in ('sync_old.log', 'sync_recent.log', 'sync_latest.log', 'notes.txt')}
    for path in (*files.values(), outside):
        path.write_text('x')
    monkeypatch.setattr(sync_control, 'SYNC_LOG_DIR', str(log_dir))

    with _retention_session() as session:
        old, recent = datetime(2026, 1, 1), datetime(2026, 5, 25)
        runs = [
            _run(1, 'success', old, old), _run(2, 'success', old, old), _run(3, 'success', old, old),
            _run(4, 'success', old, old), _run(5, 'success', recent, recent),
        ]
        log_paths = (files['sync_old.log'], outside, files['notes.txt'], None, files['sync_latest.log'])
        for run, path in zip(runs, log_paths):
            run.log_path = str(path) if path else None
        session.add_all(runs)
        session.add(_run(6, 'success', recent, recent))
        runs[-1].log_path = str(files['sync_recent.log'])
        session.commit()

        assert SyncControlService().purge_old_runs(session, retention_days=30, now=datetime(2026, 6, 1)) == 4

    assert not files['sync_old.log'].exists()
    assert outside.exists(), 'a path outside SYNC_LOG_DIR must never be touched'
    assert files['notes.txt'].exists(), 'only sync_*.log files are removed'
    assert files['sync_latest.log'].exists() and files['sync_recent.log'].exists()


def test_purge_old_runs_survives_log_files_that_cannot_be_removed(tmp_path, monkeypatch):
    import sync_control

    monkeypatch.setattr(sync_control, 'SYNC_LOG_DIR', str(tmp_path))
    (tmp_path / 'sync_dir.log').mkdir()  # unlink() fails on a directory

    with _retention_session() as session:
        old = datetime(2026, 1, 1)
        stale = _run(1, 'success', old, old)
        stale.log_path = str(tmp_path / 'sync_dir.log')
        gone = _run(2, 'success', old, old)
        gone.log_path = str(tmp_path / 'sync_missing.log')
        session.add_all([stale, gone, _run(3, 'success', datetime(2026, 5, 25))])
        session.commit()

        assert SyncControlService().purge_old_runs(session, retention_days=30, now=datetime(2026, 6, 1)) == 2


def test_purge_old_runs_never_deletes_a_running_run_regardless_of_age():
    with _retention_session() as session:
        # A newer finished run makes id=1 clearly not "the latest run", isolating the
        # running-status guard from the separate always-keep-the-latest-run safety net below.
        session.add(_run(1, 'running', datetime(2020, 1, 1)))
        session.add(_run(2, 'success', datetime(2026, 5, 25), datetime(2026, 5, 25)))
        session.commit()

        deleted = SyncControlService().purge_old_runs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 0
        running = session.get(SyncRun, 1)
        assert running is not None
        assert running.status == 'running'


def test_purge_old_runs_keeps_the_single_latest_run_even_if_stale():
    """If sync has been broken longer than the window, get_status_payload() must still be
    able to report a last_run instead of suddenly seeing none at all."""
    with _retention_session() as session:
        session.add(_run(1, 'failed', datetime(2026, 1, 1), datetime(2026, 1, 1)))
        session.commit()

        deleted = SyncControlService().purge_old_runs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 0
        assert session.get(SyncRun, 1) is not None


def test_purge_old_runs_disabled_when_retention_days_not_positive():
    with _retention_session() as session:
        session.add(_run(1, 'success', datetime(2020, 1, 1), datetime(2020, 1, 1)))
        session.commit()

        assert SyncControlService().purge_old_runs(session, retention_days=0) == 0
        assert session.get(SyncRun, 1) is not None


def test_purge_old_runs_nulls_the_dangling_sync_job_reference():
    """SyncJobService.finish_job stamps job.run_id once and nothing ever clears it, so every
    auto-enqueued run (the routine incremental/refresh/full cadence, see docs/sync-and-infra.md) keeps a
    sync_jobs row pointing at it forever. sync_jobs.run_id has no ON DELETE, so without nulling
    it first, retention would either violate that FK (real PostgreSQL) or leave a dangling id.
    The job row itself -- status, timings, step_results -- must survive untouched.
    """
    with _retention_session() as session:
        old = datetime(2026, 1, 1)
        session.add(_run(1, 'success', old, old))
        session.add(_run(2, 'success', datetime(2026, 5, 25), datetime(2026, 5, 25)))
        session.add(SyncJob(
            mode='incremental', initiator='auto-worker', status='success',
            company_ids=[], progress_pct=100, current_stage='success', step_results=[],
            requested_at=old, finished_at=old, run_id=1,
        ))
        session.commit()

        deleted = SyncControlService().purge_old_runs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 1
        assert session.get(SyncRun, 1) is None
        job = session.query(SyncJob).one()
        assert job.run_id is None
        assert job.status == 'success'
        assert job.current_stage == 'success'


def test_purge_old_runs_if_due_throttles_to_once_per_interval():
    with _retention_session() as session:
        session.add(_run(1, 'success', datetime(2026, 1, 1), datetime(2026, 1, 1)))
        # started_at sits strictly between the first and third call's cutoffs (30 days back
        # from `now` and from `now + 25h`): not yet stale at call 1, but stale by call 3 --
        # isolating the throttle itself (call 2 must skip even though this has aged into
        # eligibility) from the retention window advancing with `now` (call 3 must still catch
        # it). Ids stay in chronological order, as create_run() always assigns them in reality.
        session.add(_run(2, 'success', datetime(2026, 5, 2, 20, 0), datetime(2026, 5, 2, 20, 0)))
        session.add(_run(3, 'success', datetime(2026, 5, 25), datetime(2026, 5, 25)))
        session.commit()

        service = SyncControlService()
        now = datetime(2026, 6, 1, 8, 0, 0)

        first = service.purge_old_runs_if_due(session, retention_days=30, interval_hours=24, now=now)
        assert first == 1
        assert session.get(SyncRun, 1) is None
        assert session.get(SyncRun, 2) is not None

        skipped = service.purge_old_runs_if_due(
            session, retention_days=30, interval_hours=24, now=now + timedelta(hours=1),
        )
        assert skipped is None
        assert session.get(SyncRun, 2) is not None  # already stale now, but the throttle must skip it

        ran_again = service.purge_old_runs_if_due(
            session, retention_days=30, interval_hours=24, now=now + timedelta(hours=25),
        )
        assert ran_again == 1
        assert session.get(SyncRun, 2) is None
        assert session.get(SyncRun, 3) is not None


def _auto_sync_session():
    return _sqlite_session([
        YClientsCredential.__table__,
        SyncJob.__table__,
        SyncRun.__table__,
        SyncState.__table__,
    ])


def _credential(portal_account_id: int) -> YClientsCredential:
    now = datetime(2026, 5, 1, 10, 0, 0)
    return YClientsCredential(
        portal_account_id=portal_account_id,
        title=f'Tenant {portal_account_id}',
        partner_token_encrypted='token',
        login_encrypted='login',
        password_encrypted='password',
        is_active=True,
        needs_reauth=False,
        created_at=now,
        updated_at=now,
    )


def test_auto_sync_enqueues_due_tenant(monkeypatch):
    now = datetime(2026, 5, 1, 12, 0, 0)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_ENABLED', True)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES', 240)

    with _auto_sync_session() as session:
        session.add(_credential(7))
        session.commit()

        result = sync_worker.enqueue_auto_sync_jobs_if_due(session, now)
        jobs = session.query(SyncJob).all()

        assert result['enqueued'] == 1
        assert len(jobs) == 1
        assert jobs[0].portal_account_id == 7
        assert jobs[0].initiator == sync_worker.AUTO_SYNC_INITIATOR


@pytest.mark.asyncio
async def test_async_enqueue_job_persists_normalized_queued_defaults(async_session):
    job = await SyncJobService().async_enqueue_job(
        async_session,
        ' Full ',
        'dashboard',
        portal_account_id=7,
        credential_id=11,
        company_ids=[2, 2, 3],
    )

    saved = await async_session.get(SyncJob, job.id)

    assert saved is not None
    assert saved.id == job.id
    assert saved.mode == 'full'
    assert saved.initiator == 'dashboard'
    assert saved.status == 'queued'
    assert saved.portal_account_id == 7
    assert saved.credential_id == 11
    assert saved.company_ids == [2, 3]
    assert saved.progress_pct == 0
    assert saved.current_stage == 'queued'
    assert saved.step_results == []
    assert saved.requested_at is not None


def test_auto_sync_retries_tenant_needing_reauth(monkeypatch):
    now = datetime(2026, 5, 1, 12, 0, 0)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_ENABLED', True)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES', 240)

    with _auto_sync_session() as session:
        credential = _credential(7)
        credential.needs_reauth = True
        session.add(credential)
        session.commit()

        result = sync_worker.enqueue_auto_sync_jobs_if_due(session, now)
        jobs = session.query(SyncJob).all()

        assert result['enqueued'] == 1
        assert len(jobs) == 1
        assert jobs[0].portal_account_id == 7


def test_reap_stale_jobs_fails_orphaned_running_and_keeps_fresh():
    now = datetime(2026, 5, 1, 12, 0, 0)

    with _auto_sync_session() as session:
        stale = SyncJob(
            mode='incremental', initiator='auto-worker', status='running',
            portal_account_id=7, company_ids=[], progress_pct=50,
            current_stage='Сотрудники', step_results=[],
            requested_at=now - timedelta(hours=30), started_at=now - timedelta(hours=30),
        )
        fresh = SyncJob(
            mode='incremental', initiator='auto-worker', status='running',
            portal_account_id=8, company_ids=[], progress_pct=10,
            current_stage='Клиенты', step_results=[],
            requested_at=now - timedelta(minutes=3), started_at=now - timedelta(minutes=3),
        )
        session.add_all([stale, fresh])
        session.commit()

        reaped = SyncJobService().reap_stale_jobs(session, max_running_minutes=120, now=now)

        session.refresh(stale)
        session.refresh(fresh)
        assert reaped == 1
        assert stale.status == 'failed'
        assert stale.finished_at is not None
        assert 'stale' in (stale.error_message or '').lower()
        assert fresh.status == 'running'


def test_auto_sync_skips_recent_or_active_jobs(monkeypatch):
    now = datetime(2026, 5, 1, 12, 0, 0)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_ENABLED', True)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES', 240)

    with _auto_sync_session() as session:
        session.add_all([_credential(7), _credential(8)])
        session.add(SyncJob(
            mode='incremental',
            initiator='pytest',
            status='success',
            portal_account_id=7,
            company_ids=[],
            progress_pct=100,
            current_stage='success',
            step_results=[],
            requested_at=now - timedelta(hours=1),
            finished_at=now - timedelta(hours=1),
        ))
        session.add(SyncJob(
            mode='incremental',
            initiator='pytest',
            status='queued',
            portal_account_id=8,
            company_ids=[],
            progress_pct=0,
            current_stage='queued',
            step_results=[],
            requested_at=now - timedelta(hours=5),
        ))
        session.commit()

        result = sync_worker.enqueue_auto_sync_jobs_if_due(session, now)

        assert result['enqueued'] == 0
        assert result['skipped'] == 2
        assert session.query(SyncJob).count() == 2


def test_auto_sync_skips_after_recent_global_sync(monkeypatch):
    now = datetime(2026, 5, 1, 12, 0, 0)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_ENABLED', True)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES', 240)

    with _auto_sync_session() as session:
        session.add(_credential(7))
        SyncControlService().set_state(session, UNSCOPED_SUCCESS_STATE_KEY, now - timedelta(minutes=30))

        result = sync_worker.enqueue_auto_sync_jobs_if_due(session, now)

        assert result == {
            'status': 'ok',
            'enqueued': 0,
            'skipped': 1,
            'reason': 'recent_global_sync',
        }
        assert session.query(SyncJob).count() == 0


def test_only_an_unscoped_success_arms_the_auto_sync_gate(monkeypatch):
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_ENABLED', True)
    monkeypatch.setattr(sync_worker, 'SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES', 240)
    control = SyncControlService()
    gate_keys = ['last_successful_sync_at', UNSCOPED_SUCCESS_STATE_KEY]

    with _sqlite_session([
        YClientsCredential.__table__, SyncJob.__table__, SyncRun.__table__, SyncState.__table__,
    ]) as session:
        session.add(_credential(7))
        scoped_run = control.create_run(session, 'incremental', 'queued', 'tenant', 'a.log')
        control.finish_run(session, scoped_run, 'success', 'ok', scoped=True)
        state = control.get_state_values(session, gate_keys)
        assert state['last_successful_sync_at'] is not None
        assert state[UNSCOPED_SUCCESS_STATE_KEY] is None
        assert sync_worker.enqueue_auto_sync_jobs_if_due(session)['enqueued'] == 1

        failed_run = control.create_run(session, 'incremental', 'cli', 'cli', 'b.log')
        control.finish_run(session, failed_run, 'failed', 'boom')
        assert control.get_state_values(session, gate_keys)[UNSCOPED_SUCCESS_STATE_KEY] is None

        unscoped_run = control.create_run(session, 'incremental', 'cli', 'cli', 'c.log')
        control.finish_run(session, unscoped_run, 'success', 'ok')
        assert control.get_state_values(session, gate_keys)[UNSCOPED_SUCCESS_STATE_KEY] is not None
        assert sync_worker.enqueue_auto_sync_jobs_if_due(session)['reason'] == 'recent_global_sync'


def test_run_sync_job_locks_on_a_connection_no_pooled_session_can_take(monkeypatch, tmp_path):
    """The advisory lock must live on its own connection, not on the bookkeeping Session.

    pg_advisory_lock belongs to a physical connection, not to a transaction, and an ORM
    Session returns its connection to the pool on every commit(). `run_sync_job` commits
    repeatedly (create_run, set_state, every progress_callback) while the pipeline session
    works on the same pool, so a lock taken on that Session gets released on whichever
    connection it happens to hold at the end: pg_advisory_unlock() answers false, the lock
    stays on an abandoned pooled connection that the worker's long-lived engine keeps
    open, and every later run reports 'already_running' until the process dies.

    Reproduced against real PostgreSQL. This test needs no database: it pins the structural
    invariant that the acquire and the release target one dedicated connection, which is
    what makes the reproduction impossible. tests/test_postgres_integration.py proves the
    behaviour itself against a real PostgreSQL (CI starts one for it).
    """
    import sync_orchestrator

    sessions = []
    lock_calls = {}

    class FakeSession:
        def __init__(self):
            self.committed = 0

        def commit(self):
            self.committed += 1

        def close(self):
            pass

    class FakeEngine:
        def __init__(self):
            self.connections = []

        def connect(self):
            conn = FakeConnection()
            self.connections.append(conn)
            return conn

    class FakeDatabase:
        def __init__(self):
            self.engine = FakeEngine()

        def get_db(self):
            session = FakeSession()
            sessions.append(session)
            return session

    database = FakeDatabase()
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock',
                        lambda self, db: lock_calls.setdefault('acquire', db) and True or True)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'release_lock',
                        lambda self, db: lock_calls.__setitem__('release', db))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'cleanup_stale_runs',
                        lambda self, db: None)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'create_run',
                        lambda self, db, *a, **k: SyncRun(id=1, started_at=utcnow()))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'set_state', lambda *a, **k: None)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'finish_run', lambda *a, **k: None)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'get_status_payload',
                        lambda self, db: {})
    monkeypatch.setattr(sync_orchestrator, 'execute_sync', lambda **kwargs: {
        'success': True, 'step_results': [], 'window_start': None,
        'window_end': None, 'companies_count': 0,
    })
    monkeypatch.setattr(sync_orchestrator.TelegramNotifier, 'send', lambda self, message: None)
    monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))

    sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert 'acquire' in lock_calls and 'release' in lock_calls
    assert lock_calls['acquire'] is lock_calls['release'], (
        'the lock was acquired and released on different objects'
    )
    assert lock_calls['acquire'] not in sessions, (
        'the lock lives on a pooled ORM Session: a commit hands that connection back to the '
        'pool and the unlock lands on a different connection'
    )
    assert isinstance(lock_calls['acquire'], FakeConnection)
    assert lock_calls['acquire'].closed, 'the dedicated lock connection was never closed'


@pytest.mark.parametrize(
    ('limits', 'expected_scoped'),
    [({}, False), ({'portal_account_id': 3}, True), ({'credential_id': 5}, True), ({'company_ids': [9]}, True)],
)
def test_run_sync_job_reports_whether_the_run_was_scoped(monkeypatch, tmp_path, limits, expected_scoped):
    """Only an unscoped success may arm the auto-enqueue gate; a tenant-scoped one must not."""
    import sync_orchestrator

    with _sqlite_session([SyncRun.__table__, SyncState.__table__]) as session:
        class Database:
            engine = FakeEngine()

            def get_db(self):
                return session

        control_cls = sync_orchestrator.SyncControlService
        monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
        monkeypatch.setattr(control_cls, 'acquire_lock', lambda self, db: True)
        monkeypatch.setattr(control_cls, 'release_lock', lambda self, db: None)
        monkeypatch.setattr(sync_orchestrator.SyncJobService, 'record_event', lambda *a, **k: None)
        monkeypatch.setattr(sync_orchestrator.SyncJobService, 'update_progress', lambda *a, **k: None)
        monkeypatch.setattr(sync_orchestrator, 'execute_sync', lambda **kwargs: {'success': True, 'step_results': []})
        sent = []
        monkeypatch.setattr(sync_orchestrator.TelegramNotifier, 'send', lambda self, message: sent.append(message))
        monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))

        result = sync_orchestrator.run_sync_job(
            mode='incremental', trigger_type='manual', initiator='pytest', database=Database(), **limits,
        )

        state = control_cls().get_state_values(session, ['last_successful_sync_at', UNSCOPED_SUCCESS_STATE_KEY])
        assert result['status'] == 'success'
        # The message is built after control_db is closed, from what was read while the session was alive; read off
        # the expired run it would raise, be swallowed as best-effort, and the owner would never hear of the run.
        assert len(sent) == 1
        assert state['last_successful_sync_at'] is not None
        assert (state[UNSCOPED_SUCCESS_STATE_KEY] is not None) is (not expected_scoped)


def test_run_sync_job_releases_lock_when_create_run_raises(monkeypatch, tmp_path):
    """cleanup_stale_runs()/create_run() run after the lock is acquired but, before this
    fix, before the try/finally that releases it. A DB error there (constraint violation,
    dropped connection) used to leave lock_conn open and the advisory lock held on it
    forever, exactly the 'every later run reports already_running' failure mode the
    dedicated connection was introduced to fix -- just reached through a different trigger.
    """
    import sync_orchestrator

    lock_calls = {}

    class FakeSession:
        def commit(self):
            pass

        def close(self):
            pass

    class FakeDatabase:
        def __init__(self):
            self.engine = FakeEngine()

        def get_db(self):
            return FakeSession()

    database = FakeDatabase()
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock',
                        lambda self, db: lock_calls.setdefault('acquire', db) and True or True)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'release_lock',
                        lambda self, db: lock_calls.__setitem__('release', db))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'cleanup_stale_runs',
                        lambda self, db: None)

    def _raise_create_run(self, db, *a, **k):
        raise RuntimeError('simulated DB error creating the run row')

    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'create_run', _raise_create_run)
    monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))

    with pytest.raises(RuntimeError):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert 'release' in lock_calls, 'create_run raised and the lock was never released'
    assert lock_calls['acquire'].closed, 'create_run raised and the lock connection was never closed'


def test_run_sync_job_releases_lock_when_build_log_path_raises(monkeypatch, tmp_path):
    """build_log_path() used to run as a bare statement between the acquire and the
    try/except that owns lock cleanup. Its mkdir(parents=True, exist_ok=True) raises on a
    permissions problem, a read-only mount or a full disk -- with the lock already held at
    that point, the exception used to escape with lock_conn (and control_db) still open,
    leaking the advisory lock forever: every later sync would report 'already_running'.
    """
    import sync_orchestrator

    lock_calls = {}

    class FakeDatabase:
        def __init__(self):
            self.engine = FakeEngine()
            self.control_db = FakeSession()

        def get_db(self):
            return self.control_db

    database = FakeDatabase()
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock',
                        lambda self, db: lock_calls.setdefault('acquire', db) and True or True)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'release_lock',
                        lambda self, db: lock_calls.__setitem__('release', db))

    def _raise_build_log_path(*_a, **_k):
        raise OSError("[Errno 30] Read-only file system: '/var/log/sync'")

    monkeypatch.setattr(sync_orchestrator, 'build_log_path', _raise_build_log_path)

    with pytest.raises(OSError):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert 'release' in lock_calls, 'build_log_path() raised and the lock was never released'
    assert lock_calls['acquire'].closed, 'build_log_path() raised and the lock connection was never closed'
    assert database.control_db.closed, 'build_log_path() raised and control_db was never closed'


def test_run_sync_job_closes_connections_when_already_running_status_lookup_raises(monkeypatch, tmp_path):
    """The already_running early return used to call get_status_payload(control_db) before
    closing anything. That helper issues three queries; if any of them raised, neither
    lock_conn nor control_db was closed. acquire_lock() returned False here, so no advisory
    lock is at stake, but both pooled connections leaked -- and since the worker keeps its
    engine alive for the whole process, a long-running worker leaks one connection per
    failed attempt until the pool is exhausted.
    """
    import sync_orchestrator

    database = FakeDatabase()
    original_connect = database.engine.connect

    def _tracking_connect():
        conn = original_connect()
        database.lock_conn = conn
        return conn

    monkeypatch.setattr(database.engine, 'connect', _tracking_connect)
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock', lambda self, db: False)

    def _raise_get_status_payload(self, db):
        raise RuntimeError('simulated DB error reading sync status')

    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'get_status_payload', _raise_get_status_payload)

    with pytest.raises(RuntimeError):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert database.lock_conn is not None and database.lock_conn.closed, (
        'get_status_payload() raised and lock_conn was never closed'
    )
    assert database.control_db.closed, 'get_status_payload() raised and control_db was never closed'


def test_run_sync_job_closes_connections_when_acquire_lock_itself_raises(monkeypatch, tmp_path):
    """acquire_lock() can raise on its own (dropped connection, statement timeout) before it
    ever tells us whether the lock was taken. lock_conn and control_db were already checked
    out of the pool at that point and must still be closed.
    """
    import sync_orchestrator

    database = FakeDatabase()
    original_connect = database.engine.connect

    def _tracking_connect():
        conn = original_connect()
        database.lock_conn = conn
        return conn

    monkeypatch.setattr(database.engine, 'connect', _tracking_connect)
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))

    def _raise_acquire_lock(self, db):
        raise RuntimeError('simulated connection drop during pg_try_advisory_lock')

    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock', _raise_acquire_lock)

    with pytest.raises(RuntimeError):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert database.lock_conn is not None and database.lock_conn.closed, (
        'acquire_lock() raised and lock_conn was never closed'
    )
    assert database.control_db.closed, 'acquire_lock() raised and control_db was never closed'


def test_run_sync_job_closes_connections_when_release_lock_raises_after_create_run_failure(monkeypatch, tmp_path):
    """release_lock() itself can raise (lock_conn going stale is exactly the failure mode
    it exists to guard against). The release sits in held_lock's finally, so a failing
    release() must not skip lock_conn.close() -- a leaked lock_conn is the failure mode the
    dedicated-connection fix targets -- nor control_db.close().
    """
    import sync_orchestrator

    database = FakeDatabase()
    original_connect = database.engine.connect

    def _tracking_connect():
        conn = original_connect()
        database.lock_conn = conn
        return conn

    monkeypatch.setattr(database.engine, 'connect', _tracking_connect)
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock', lambda self, db: True)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'cleanup_stale_runs', lambda self, db: None)

    def _raise_create_run(self, db, *a, **k):
        raise RuntimeError('simulated DB error creating the run row')

    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'create_run', _raise_create_run)
    monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))

    def _raise_release_lock(self, db):
        raise RuntimeError('simulated connection drop during pg_advisory_unlock')

    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'release_lock', _raise_release_lock)

    with pytest.raises(RuntimeError, match='pg_advisory_unlock'):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert database.lock_conn is not None and database.lock_conn.closed, (
        'release_lock() raised during create_run cleanup and lock_conn was never closed'
    )
    assert database.control_db.closed, (
        'release_lock() raised during create_run cleanup and control_db was never closed'
    )


def test_run_sync_job_closes_connections_when_release_lock_raises_at_normal_finish(monkeypatch, tmp_path):
    """Same as above, at the far more common site: the end of every sync, success or failure.
    lock_conn sits idle -- unused -- for the run's
    whole duration, which for `full` mode is hours (see docs/sync-and-infra.md), so a network
    middlebox dropping an idle connection before release_lock() runs is a realistic way
    to hit this, not just a contrived one.
    """
    import sync_orchestrator

    database = FakeDatabase()
    original_connect = database.engine.connect

    def _tracking_connect():
        conn = original_connect()
        database.lock_conn = conn
        return conn

    monkeypatch.setattr(database.engine, 'connect', _tracking_connect)
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock', lambda self, db: True)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'cleanup_stale_runs', lambda self, db: None)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'create_run',
                        lambda self, db, *a, **k: SyncRun(id=1, started_at=utcnow()))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'set_state', lambda *a, **k: None)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'finish_run', lambda *a, **k: None)
    monkeypatch.setattr(sync_orchestrator, 'execute_sync', lambda **kwargs: {
        'success': True, 'step_results': [], 'window_start': None,
        'window_end': None, 'companies_count': 0,
    })
    monkeypatch.setattr(sync_orchestrator.TelegramNotifier, 'send', lambda self, message: None)
    monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))

    def _raise_release_lock(self, db):
        raise RuntimeError('simulated connection drop during pg_advisory_unlock')

    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'release_lock', _raise_release_lock)

    with pytest.raises(RuntimeError, match='pg_advisory_unlock'):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert database.lock_conn is not None and database.lock_conn.closed, (
        'release_lock() raised at normal finish and lock_conn was never closed'
    )
    assert database.control_db.closed, 'release_lock() raised at normal finish and control_db was never closed'


def test_run_sync_job_releases_lock_even_when_notification_building_raises(monkeypatch, tmp_path):
    """The lock must come back regardless of what happens while building/sending the
    Telegram notification, and a notification failure must not turn a completed sync into
    an unhandled exception for the caller.

    Before the fix, the final `finally` built the message and sent it *before* releasing
    the lock, using `run.started_at` -- and the ORM Session expires every object it holds on
    each commit() (this function commits dozens of times via progress_callback), so that
    attribute needed a fresh SELECT by the time `finally` ran. If control_db's transaction
    was left aborted by an earlier failure (e.g. finish_run's own multi-statement commit
    sequence failing partway through), that SELECT raised too -- directly inside `finally`,
    before the release/close block, leaking the lock exactly like the windows already
    closed elsewhere in this function. This test does not reproduce that exact poisoned-session
    trigger; it pins the observable behaviour that must hold regardless of *why* notification
    building fails: build_sync_message raising for any reason must not prevent the release, and
    must not escape run_sync_job.
    """
    import sync_orchestrator

    database = FakeDatabase()
    original_connect = database.engine.connect

    def _tracking_connect():
        conn = original_connect()
        database.lock_conn = conn
        return conn

    monkeypatch.setattr(database.engine, 'connect', _tracking_connect)
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock', lambda self, db: True)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'cleanup_stale_runs', lambda self, db: None)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'create_run',
                        lambda self, db, *a, **k: SyncRun(id=1, started_at=utcnow()))
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'set_state', lambda *a, **k: None)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'finish_run', lambda *a, **k: None)
    monkeypatch.setattr(sync_orchestrator, 'execute_sync', lambda **kwargs: {
        'success': True, 'step_results': [], 'window_start': None,
        'window_end': None, 'companies_count': 0,
    })
    monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))

    release_calls = []
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'release_lock',
                        lambda self, db: release_calls.append(db))

    def _raise_build_sync_message(**_kwargs):
        raise RuntimeError('simulated: run.started_at lazy-load on a poisoned session')

    monkeypatch.setattr(sync_orchestrator, 'build_sync_message', _raise_build_sync_message)

    def _fail_if_called(self, message):
        raise AssertionError('notifier.send() must not run when build_sync_message() already raised')

    monkeypatch.setattr(sync_orchestrator.TelegramNotifier, 'send', _fail_if_called)

    # Must return normally -- a notification-building failure is not a sync failure, and
    # must not replace the already-computed, correct `result` with an unhandled exception.
    result = sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert result['status'] == 'success'
    assert release_calls, 'build_sync_message() raised and the lock was never released'
    assert database.lock_conn is not None and database.lock_conn.closed, (
        'build_sync_message() raised and lock_conn was never closed'
    )
    assert database.control_db.closed, 'build_sync_message() raised and control_db was never closed'


def _stub_locked_run(monkeypatch, tmp_path, *, execute_sync=None, finish_run=None, release_lock=None,
                     acquired=True, create_run=None):
    """run_sync_job with everything except the lock lifecycle stubbed; returns (database, events).

    `events` lists, in order, the lock calls ('acquire', 'release') and the notification ('notify', with the state
    of the lock connection at that moment); `built` collects the arguments the message was built from.
    """
    import sync_orchestrator

    database = FakeDatabase()
    events = []
    built = []
    real_connect = database.engine.connect

    def tracking_connect():
        database.lock_conn = real_connect()
        return database.lock_conn

    def notify(_self, _message):
        events.append(('notify', {'lock_conn_closed': database.lock_conn.closed}))

    def default_execute_sync(**_kwargs):
        return {'success': True, 'step_results': [], 'window_start': None, 'window_end': None, 'companies_count': 0}

    def default_release(_self, _db):
        events.append('release')

    control_cls = sync_orchestrator.SyncControlService
    monkeypatch.setattr(database.engine, 'connect', tracking_connect)
    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))
    monkeypatch.setattr(control_cls, 'acquire_lock', lambda self, db: events.append('acquire') or acquired)
    monkeypatch.setattr(control_cls, 'release_lock', release_lock or default_release)
    monkeypatch.setattr(control_cls, 'cleanup_stale_runs', lambda self, db: None)
    monkeypatch.setattr(control_cls, 'create_run',
                        create_run or (lambda self, db, *a, **k: SyncRun(id=1, started_at=utcnow())))
    monkeypatch.setattr(control_cls, 'finish_run', finish_run or (lambda self, *a, **k: None))
    monkeypatch.setattr(control_cls, 'get_status_payload', lambda self, db: {'running': True})
    monkeypatch.setattr(sync_orchestrator, 'execute_sync', execute_sync or default_execute_sync)
    monkeypatch.setattr(sync_orchestrator.TelegramNotifier, 'send', notify)
    monkeypatch.setattr(sync_orchestrator, 'build_sync_message', lambda **kwargs: built.append(kwargs) or 'message')
    return database, events, built


def _raise(message):
    def raiser(*_args, **_kwargs):
        raise RuntimeError(message)

    return raiser


@pytest.mark.parametrize('sync_raises', [False, True], ids=['sync_succeeds', 'sync_raises'])
def test_run_sync_job_releases_the_lock_before_it_notifies(monkeypatch, tmp_path, sync_raises):
    """Nothing that can hang or raise (Telegram, message building) may stand between the end of the run and the
    release: a slow notification would otherwise keep every other sync 'already_running' while it waits."""
    import sync_orchestrator

    database, events, built = _stub_locked_run(
        monkeypatch, tmp_path, execute_sync=_raise('sync broke') if sync_raises else None,
    )

    result = sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert result['status'] == ('failed' if sync_raises else 'success')
    assert events == ['acquire', 'release', ('notify', {'lock_conn_closed': True})]
    assert database.control_db.closed
    # The message says what really happened to the run, not a fixed outcome.
    (message,) = built
    assert message['status'] == result['status']
    assert message['error_message'] == ('sync broke' if sync_raises else None)
    assert (message['mode'], message['trigger_type'], message['warning_count']) == ('incremental', 'manual', 0)
    assert message['log_path'] == result['log_path']


def test_run_sync_job_with_broken_bookkeeping_still_releases_closes_and_alerts(monkeypatch, tmp_path):
    """The sync fails and then finish_run fails too (control_db poisoned): the lock is still released, both
    connections still go back, the exception reaches the caller, and the owner is still told the run failed."""
    import sync_orchestrator

    database, events, built = _stub_locked_run(
        monkeypatch, tmp_path, execute_sync=_raise('sync broke'), finish_run=_raise('control_db is poisoned'),
    )

    with pytest.raises(RuntimeError, match='control_db is poisoned'):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert events == ['acquire', 'release', ('notify', {'lock_conn_closed': True})]
    assert database.control_db.closed
    (message,) = built
    assert message['status'] == 'failed'
    assert message['error_message'] == 'sync broke'


def test_run_sync_job_still_alerts_about_a_finished_run_when_the_release_fails(monkeypatch, tmp_path):
    """The run finished and only the unlock failed: the exception reaches the caller (it is the loud part), and the
    owner is still told how the run itself ended instead of hearing nothing."""
    import sync_orchestrator

    database, events, built = _stub_locked_run(monkeypatch, tmp_path, release_lock=_raise('unlock failed'))

    with pytest.raises(RuntimeError, match='unlock failed'):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert events == ['acquire', ('notify', {'lock_conn_closed': True})]
    assert [message['status'] for message in built] == ['success']
    assert database.control_db.closed


def test_run_sync_job_when_the_lock_is_held_elsewhere_releases_nothing_and_closes_both(monkeypatch, tmp_path):
    """Unlocking a lock this process never took would do nothing useful (and log a false warning); the run
    reports 'already_running' with the status payload and gives both connections back."""
    import sync_orchestrator

    database, events, built = _stub_locked_run(monkeypatch, tmp_path, acquired=False)

    result = sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert result == {'started': False, 'status': 'already_running', 'detail': {'running': True}}
    assert events == ['acquire']
    assert built == []
    assert database.lock_conn.closed
    assert database.control_db.closed


def test_run_sync_job_keeps_the_original_error_when_the_release_fails_too(monkeypatch, tmp_path):
    """create_run fails, then the release fails on a stale connection: the caller sees the release error, and the
    error that started it all stays on its chain instead of vanishing."""
    import sync_orchestrator

    database, _events, _built = _stub_locked_run(
        monkeypatch, tmp_path, create_run=_raise('create_run failed'), release_lock=_raise('unlock failed'),
    )

    with pytest.raises(RuntimeError, match='unlock failed') as raised:
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert str(raised.value.__context__) == 'create_run failed'
    assert database.lock_conn.closed
    assert database.control_db.closed


def test_run_sync_job_does_not_notify_about_a_run_that_never_started(monkeypatch, tmp_path):
    """create_run failed: there is no run to report, so no message goes out (the exception is the report)."""
    import sync_orchestrator

    database, events, built = _stub_locked_run(monkeypatch, tmp_path, create_run=_raise('create_run failed'))

    with pytest.raises(RuntimeError, match='create_run failed'):
        sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert events == ['acquire', 'release']
    assert built == []
    assert database.lock_conn.closed
    assert database.control_db.closed


class _RecordingEngine(FakeEngine):
    """Hands out FakeConnections and remembers them."""

    def __init__(self):
        self.connections = []

    def connect(self):
        self.connections.append(super().connect())
        return self.connections[-1]


def _lock_service(calls, *, acquired=True, acquire_error=None, release_error=None):
    service = SyncControlService()

    def acquire(db):
        calls.append(('acquire', db))
        if acquire_error:
            raise acquire_error
        return acquired

    def release(db):
        assert not db.closed, 'the lock was released on a connection that was already closed'
        calls.append(('release', db))
        if release_error:
            raise release_error

    service.acquire_lock = acquire
    service.release_lock = release
    return service


def test_held_lock_holds_the_lock_on_its_own_connection_for_the_body_only():
    calls, engine = [], _RecordingEngine()
    service = _lock_service(calls)

    with service.held_lock(engine) as acquired:
        assert acquired is True
        assert [name for name, _ in calls] == ['acquire']
        assert not engine.connections[0].closed

    (conn,) = engine.connections
    assert calls == [('acquire', conn), ('release', conn)]
    assert conn.closed
    assert conn.options.get('isolation_level') == 'AUTOCOMMIT', (
        'the lock connection must not sit in an open transaction for the whole run'
    )


def test_held_lock_releases_and_closes_when_the_body_raises():
    calls, engine = [], _RecordingEngine()
    service = _lock_service(calls)

    with pytest.raises(RuntimeError, match='boom'):
        with service.held_lock(engine):
            raise RuntimeError('boom')

    assert [name for name, _ in calls] == ['acquire', 'release']
    assert engine.connections[0].closed


def test_held_lock_takes_nothing_it_does_not_hold():
    """A lock held elsewhere is not ours to unlock, whether the body ends normally or raises."""
    calls, engine = [], _RecordingEngine()
    service = _lock_service(calls, acquired=False)

    with service.held_lock(engine) as acquired:
        assert acquired is False
    with pytest.raises(RuntimeError, match='boom'):
        with service.held_lock(engine):
            raise RuntimeError('boom')

    assert [name for name, _ in calls] == ['acquire', 'acquire']
    assert all(conn.closed for conn in engine.connections) and len(engine.connections) == 2


def test_held_lock_closes_its_connection_when_acquiring_raises():
    calls, engine = [], _RecordingEngine()
    service = _lock_service(calls, acquire_error=RuntimeError('connection dropped'))

    with pytest.raises(RuntimeError, match='connection dropped'):
        with service.held_lock(engine):
            pytest.fail('the body must not run when the lock could not even be asked for')

    assert [name for name, _ in calls] == ['acquire']
    assert engine.connections[0].closed


def test_held_lock_closes_its_connection_when_the_release_raises():
    calls, engine = [], _RecordingEngine()
    service = _lock_service(calls, release_error=RuntimeError('unlock failed'))

    with pytest.raises(RuntimeError, match='unlock failed'):
        with service.held_lock(engine):
            pass

    assert engine.connections[0].closed


def test_held_lock_keeps_the_body_error_on_the_chain_when_the_release_raises_too():
    calls, engine = [], _RecordingEngine()
    service = _lock_service(calls, release_error=RuntimeError('unlock failed'))

    with pytest.raises(RuntimeError, match='unlock failed') as raised:
        with service.held_lock(engine):
            raise RuntimeError('body failed')

    assert str(raised.value.__context__) == 'body failed'
    assert engine.connections[0].closed


def _job(job_id, status, activity_at, *, portal_account_id=1, requested_at=None):
    """A job whose last activity is `activity_at`, requested then too unless said otherwise."""
    return SyncJob(
        id=job_id,
        mode='incremental',
        initiator='auto-worker',
        status=status,
        portal_account_id=portal_account_id,
        company_ids=[],
        progress_pct=100 if status == 'success' else 0,
        current_stage=status,
        step_results=[],
        requested_at=requested_at or activity_at,
        started_at=activity_at,
        finished_at=activity_at if status not in ('queued', 'running') else None,
    )


def _event(job_id, created_at):
    return SyncJobEvent(job_id=job_id, stage_key='clients', status='info', created_at=created_at)


def test_purge_old_jobs_deletes_old_finished_jobs_and_their_events():
    """sync_job_events is the high-cardinality half (one row per stage, per company within a
    stage) and has no pruning of its own, so it has to go with the job that owns it."""
    with _retention_session() as session:
        old = datetime(2026, 1, 1)
        recent = datetime(2026, 5, 25)
        session.add(_job(1, 'success', old))
        session.add(_job(2, 'success', recent))
        session.add_all([_event(1, old), _event(1, old), _event(2, recent)])
        session.commit()

        deleted = SyncJobService().purge_old_jobs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 1
        assert session.get(SyncJob, 1) is None
        assert session.query(SyncJobEvent).filter(SyncJobEvent.job_id == 1).count() == 0
        assert session.get(SyncJob, 2) is not None
        assert session.query(SyncJobEvent).filter(SyncJobEvent.job_id == 2).count() == 1


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_purge_old_jobs_never_deletes_an_active_job_regardless_of_age(status):
    """A queued job is what claim_next_job picks up next and a running one is a live sync;
    both are the queue's current state, not history. A newer job makes id=1 clearly not the
    tenant's latest, isolating this guard from the keep-the-latest safety net below."""
    with _retention_session() as session:
        session.add(_job(1, status, datetime(2020, 1, 1)))
        session.add(_job(2, 'success', datetime(2026, 5, 25)))
        session.commit()

        deleted = SyncJobService().purge_old_jobs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 0
        active = session.get(SyncJob, 1)
        assert active is not None
        assert active.status == status


def test_purge_old_jobs_keeps_the_latest_job_of_every_tenant_even_if_stale():
    """get_latest_job() is scoped by portal_account_id, so 'last_job' has to survive per
    tenant, not just globally: the tenant whose sync broke months ago is exactly the one whose
    last job the status payload needs to show. The unscoped (NULL account) job -- what the
    full-access sync path enqueues -- is its own group for the same reason.
    """
    with _retention_session() as session:
        old = datetime(2026, 1, 1)
        older = datetime(2025, 12, 1)
        session.add(_job(1, 'success', older, portal_account_id=1))
        session.add(_job(2, 'failed', old, portal_account_id=1))
        session.add(_job(3, 'failed', old, portal_account_id=2))
        session.add(_job(4, 'success', old, portal_account_id=None))
        session.commit()

        service = SyncJobService()
        deleted = service.purge_old_jobs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 1
        assert session.get(SyncJob, 1) is None
        assert service.get_latest_job(session, portal_account_id=1).id == 2
        assert service.get_latest_job(session, portal_account_id=2).id == 3
        assert service.get_latest_job(session).id == 4


def test_purge_old_jobs_dates_a_job_by_its_last_activity_not_its_request():
    """A full sync requested long ago but finished last week is recent history. Age reads
    finished_at first, the same fallback chain sync_worker._job_activity_at uses."""
    with _retention_session() as session:
        session.add(_job(1, 'success', datetime(2026, 5, 25), requested_at=datetime(2026, 1, 1)))
        session.add(_job(2, 'success', datetime(2026, 5, 26)))
        session.commit()

        deleted = SyncJobService().purge_old_jobs(session, retention_days=30, now=datetime(2026, 6, 1))

        assert deleted == 0
        assert session.get(SyncJob, 1) is not None


def test_purge_old_jobs_disabled_when_retention_days_not_positive():
    with _retention_session() as session:
        session.add(_job(1, 'success', datetime(2020, 1, 1)))
        session.add(_job(2, 'success', datetime(2020, 1, 2)))
        session.commit()

        assert SyncJobService().purge_old_jobs(session, retention_days=0) == 0
        assert session.get(SyncJob, 1) is not None


def test_purge_old_jobs_if_due_throttles_to_once_per_interval():
    with _retention_session() as session:
        session.add(_job(1, 'success', datetime(2026, 1, 1)))
        # Activity sits strictly between the first and third call's cutoffs (30 days back from
        # `now` and from `now + 25h`): not yet stale at call 1, but stale by call 3 --
        # isolating the throttle itself (call 2 must skip even though this has aged into
        # eligibility) from the retention window advancing with `now` (call 3 must catch it).
        session.add(_job(2, 'success', datetime(2026, 5, 2, 20, 0)))
        # Newest of the tenant, so it is kept by the per-tenant rule, not by the window.
        session.add(_job(3, 'success', datetime(2026, 5, 25)))
        session.commit()

        service = SyncJobService()
        now = datetime(2026, 6, 1, 8, 0, 0)

        first = service.purge_old_jobs_if_due(session, retention_days=30, interval_hours=24, now=now)
        assert first == 1
        assert session.get(SyncJob, 1) is None
        assert session.get(SyncJob, 2) is not None

        skipped = service.purge_old_jobs_if_due(
            session, retention_days=30, interval_hours=24, now=now + timedelta(hours=1),
        )
        assert skipped is None
        assert session.get(SyncJob, 2) is not None  # already stale now, but the throttle must skip it

        ran_again = service.purge_old_jobs_if_due(
            session, retention_days=30, interval_hours=24, now=now + timedelta(hours=25),
        )
        assert ran_again == 1
        assert session.get(SyncJob, 2) is None
        assert session.get(SyncJob, 3) is not None


def test_the_run_and_job_retention_sweeps_do_not_share_a_throttle():
    """Each sweep records its own attempt: a shared state key would let one silence the other for a whole interval."""
    with _retention_session() as session:
        now = datetime(2026, 6, 1, 8, 0, 0)

        assert SyncControlService().purge_old_runs_if_due(session, retention_days=30, interval_hours=24, now=now) == 0
        assert SyncJobService().purge_old_jobs_if_due(session, retention_days=30, interval_hours=24, now=now) == 0


def test_cleanup_stale_runs_abandons_only_running_rows_and_counts_them():
    with _sqlite_session([SyncRun.__table__]) as session:
        session.add_all(
            [
                SyncRun(
                    mode='full', trigger_type='manual', status='running', initiator='x', started_at=datetime(2026, 1, 1)
                ),
                SyncRun(
                    mode='full', trigger_type='manual', status='success', initiator='x', started_at=datetime(2026, 1, 2)
                ),
            ]
        )
        session.commit()

        abandoned = SyncControlService().cleanup_stale_runs(session)

        assert abandoned == 1
        statuses = sorted(run.status for run in session.query(SyncRun).all())
        assert statuses == ['abandoned', 'success']


def test_has_running_job_sees_only_running_status():
    with _auto_sync_session() as session:
        jobs = SyncJobService()
        assert jobs.has_running_job(session) is False
        session.add(SyncJob(
            mode='full', initiator='x', status='queued', portal_account_id=7, company_ids=[], progress_pct=0,
            current_stage='queued', step_results=[], requested_at=datetime(2026, 1, 1),
        ))
        session.commit()
        assert jobs.has_running_job(session) is False
        session.query(SyncJob).update({'status': 'running'})
        session.commit()
        assert jobs.has_running_job(session) is True


def test_get_sync_status_reuses_one_engine(monkeypatch):
    import sync_orchestrator

    built = []

    class FakeSession:
        def close(self):
            pass

    class FakeDatabase:
        def get_db(self):
            return FakeSession()

    def fake_init(*_args, **_kwargs):
        built.append(1)
        return FakeDatabase()

    monkeypatch.setattr(sync_orchestrator, '_status_database', None)
    monkeypatch.setattr(sync_orchestrator, 'init_database', fake_init)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'get_status_payload', lambda self, db: {'running': False})

    assert sync_orchestrator.get_sync_status() == {'running': False}
    assert sync_orchestrator.get_sync_status() == {'running': False}
    assert len(built) == 1


def test_run_sync_job_uses_the_database_it_is_given(monkeypatch):
    """With a supplied engine run_sync_job must not build another one."""
    import sync_orchestrator

    class Conn:
        closed = False

        def execution_options(self, **_kwargs):
            return self

        def close(self):
            self.closed = True

    class Engine:
        def connect(self):
            return Conn()

    class Session:
        closed = False

        def close(self):
            self.closed = True

    class Database:
        engine = Engine()

        def get_db(self):
            return Session()

    def must_not_build(*_args, **_kwargs):
        raise AssertionError('run_sync_job built its own engine')

    monkeypatch.setattr(sync_orchestrator, 'init_database', must_not_build)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'acquire_lock', lambda self, db: False)
    monkeypatch.setattr(sync_orchestrator.SyncControlService, 'get_status_payload', lambda self, db: {})

    result = sync_orchestrator.run_sync_job('incremental', 'queued', database=Database())

    assert result['status'] == 'already_running'


def test_a_failed_progress_write_rolls_back_the_control_session_and_the_run_goes_on(monkeypatch, tmp_path):
    import sync_orchestrator
    from sync_pipeline import run_sync_step

    class RollbackSession(FakeSession):
        rollbacks = 0

        def rollback(self):
            self.rollbacks += 1

    database = FakeDatabase()
    database.control_db = RollbackSession()
    recorded = []

    def record_event(self, db, job_id, **kwargs):
        if kwargs['message'] == 'first':
            raise RuntimeError('connection lost')
        recorded.append(kwargs['message'])

    monkeypatch.setattr(sync_orchestrator, 'init_database', lambda *a, **k: database)
    monkeypatch.setattr(sync_orchestrator, 'SYNC_LOG_DIR', str(tmp_path))
    monkeypatch.setattr(sync_orchestrator, 'build_log_path', lambda *a, **k: str(tmp_path / 'x.log'))
    control_cls = sync_orchestrator.SyncControlService
    monkeypatch.setattr(control_cls, 'acquire_lock', lambda self, db: True)
    monkeypatch.setattr(control_cls, 'release_lock', lambda self, db: None)
    monkeypatch.setattr(control_cls, 'cleanup_stale_runs', lambda self, db: None)
    monkeypatch.setattr(control_cls, 'create_run', lambda self, db, *a, **k: SyncRun(id=1, started_at=utcnow()))
    monkeypatch.setattr(control_cls, 'finish_run', lambda self, *a, **k: None)
    monkeypatch.setattr(sync_orchestrator.SyncJobService, 'record_event', record_event)
    monkeypatch.setattr(sync_orchestrator.SyncJobService, 'update_progress', lambda *a, **k: None)
    monkeypatch.setattr(sync_orchestrator.TelegramNotifier, 'send', lambda self, message: None)
    ran = []

    def fake_execute_sync(progress_callback, **_kwargs):
        results = []
        for name in ('first', 'second'):
            step = lambda name=name: ran.append(name) or True  # noqa: E731
            run_sync_step(results, name, step, progress_callback=progress_callback)
        return {'success': True, 'step_results': results}

    monkeypatch.setattr(sync_orchestrator, 'execute_sync', fake_execute_sync)

    result = sync_orchestrator.run_sync_job(mode='incremental', trigger_type='manual', initiator='pytest')

    assert result['status'] == 'success'
    assert ran == ['first', 'second']
    assert database.control_db.rollbacks == 1
    assert 'second' in recorded


# ---------- job queue state: the outcomes the status widget reads ----------

JOB_TABLES = [SyncJob.__table__, SyncJobEvent.__table__, SyncRun.__table__, SyncState.__table__]


def _running_job(session, **overrides) -> SyncJob:
    job = SyncJob(
        mode='incremental', initiator='worker', status='running', company_ids=[], progress_pct=40,
        current_stage='Клиенты', step_results=[], requested_at=datetime(2026, 5, 1, 10, 0),
        started_at=datetime(2026, 5, 1, 10, 1), **overrides,
    )
    session.add(job)
    session.commit()
    return job


def _as_stored(session, model, row_id):
    """What another connection would read: whatever was not committed is gone."""
    session.rollback()
    session.expire_all()
    return session.get(model, row_id)


def test_finishing_a_successful_job_completes_it_with_the_step_results():
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session, error_message='left from an earlier attempt')
        steps = [{'step': 'clients', 'ok': True}]

        SyncJobService().finish_job(
            session, job, {'status': 'success', 'run_id': 5, 'sync_result': {'step_results': steps}}
        )

        stored = _as_stored(session, SyncJob, job.id)
        assert stored.status == 'success'
        assert stored.current_stage == 'success'
        assert stored.progress_pct == 100
        assert stored.finished_at is not None
        assert stored.error_message is None
        assert stored.step_results == steps
        assert stored.run_id == 5


@pytest.mark.parametrize(
    'result, expected_error',
    [
        ({'status': 'failed', 'error': 'boom', 'detail': 'ignored'}, 'boom'),
        ({'status': 'failed', 'detail': 'the detail'}, 'the detail'),
        ({'status': 'failed'}, 'failed'),
    ],
)
def test_finishing_a_failed_job_keeps_its_progress_and_reports_the_error(result, expected_error):
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session)
        steps = [{'step': 'clients', 'ok': False}]

        SyncJobService().finish_job(session, job, {**result, 'run_id': 6, 'sync_result': {'step_results': steps}})

        stored = _as_stored(session, SyncJob, job.id)
        assert stored.status == 'failed'
        assert stored.current_stage == 'failed'
        assert stored.progress_pct == 40
        assert stored.finished_at is not None
        assert stored.error_message == expected_error
        assert stored.step_results == steps
        assert stored.run_id == 6


def test_a_result_without_a_status_finishes_the_job_as_failed_not_successful():
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session)

        SyncJobService().finish_job(session, job, {})

        stored = _as_stored(session, SyncJob, job.id)
        assert stored.status == 'failed'
        assert stored.progress_pct == 40


def test_releasing_a_job_puts_it_back_in_the_queue_as_if_never_started():
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session, run_id=5, error_message='stale')
        job.finished_at = datetime(2026, 5, 1, 11, 0)
        session.commit()

        SyncJobService().release_job_to_queue(session, job)

        stored = _as_stored(session, SyncJob, job.id)
        assert stored.status == 'queued'
        assert stored.current_stage == 'queued'
        assert stored.started_at is None and stored.finished_at is None
        assert stored.run_id is None and stored.error_message is None
        assert stored.progress_pct == 0


def test_a_recorded_event_is_stored_whole_and_serializes_unchanged():
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session)
        service = SyncJobService()

        event = service.record_event(
            session, job.id, portal_account_id=7, credential_id=8, company_id=9, stage_key='clients', status='ok',
            elapsed_seconds=1.5, message='done', payload={'rows': 3},
        )

        stored = _as_stored(session, SyncJobEvent, event.id)
        serialized = service.serialize_event(stored)
        assert serialized['job_id'] == job.id
        assert (serialized['portal_account_id'], serialized['credential_id'], serialized['company_id']) == (7, 8, 9)
        assert (serialized['stage_key'], serialized['status']) == ('clients', 'ok')
        assert serialized['elapsed_seconds'] == 1.5
        assert (serialized['message'], serialized['payload']) == ('done', {'rows': 3})
        assert serialized['created_at'] is not None


def test_an_event_without_a_payload_is_stored_and_serialized_with_an_empty_one():
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session)
        service = SyncJobService()

        event = service.record_event(session, job.id)

        assert _as_stored(session, SyncJobEvent, event.id).payload == {}
        assert service.serialize_event(SyncJobEvent(job_id=job.id, payload=None))['payload'] == {}


def test_an_event_for_no_job_is_not_written():
    with _sqlite_session(JOB_TABLES) as session:
        assert SyncJobService().record_event(session, None, message='orphan') is None

        assert session.query(SyncJobEvent).count() == 0


@pytest.mark.parametrize('given, stored', [(150, 100), (-5, 0), (37, 37), (0, 0)])
def test_progress_is_clamped_to_a_percentage(given, stored):
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session)

        SyncJobService().update_progress(session, job.id, progress_pct=given)

        assert _as_stored(session, SyncJob, job.id).progress_pct == stored


def test_progress_fields_are_written_independently():
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session)
        service = SyncJobService()

        service.update_progress(session, job.id, current_stage='Записи')
        service.update_progress(session, job.id, step_results=[{'step': 'clients'}])

        stored = _as_stored(session, SyncJob, job.id)
        assert stored.current_stage == 'Записи'
        assert stored.step_results == [{'step': 'clients'}]
        assert stored.progress_pct == 40


@pytest.mark.parametrize('job_id', [None, 999])
def test_progress_for_no_job_or_an_unknown_job_leaves_the_queue_alone(job_id):
    with _sqlite_session(JOB_TABLES) as session:
        job = _running_job(session)

        SyncJobService().update_progress(session, job_id, progress_pct=10, current_stage='elsewhere')

        stored = _as_stored(session, SyncJob, job.id)
        assert (stored.progress_pct, stored.current_stage) == (40, 'Клиенты')
