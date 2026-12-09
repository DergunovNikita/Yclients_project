import threading
import traceback

from clock import utcnow
from config import (
    DB_HOST,
    DB_NAME,
    DB_PASSWORD,
    DB_PORT,
    DB_USER,
    SYNC_LOG_DIR,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
)
from database import Database, init_database
from sync_control import SyncControlService
from sync_jobs import SyncJobService
from sync_logging import build_log_path, stream_run_output
from sync_notifier import TelegramNotifier, build_sync_message
from sync_pipeline import execute_sync


def run_sync_job(
    mode: str,
    trigger_type: str,
    initiator: str = 'system',
    *,
    job_id: int | None = None,
    portal_account_id: int | None = None,
    credential_id: int | None = None,
    company_ids: list[int] | None = None,
    database: Database | None = None,
) -> dict:
    """Run one sync under the global advisory lock.

    Args:
        database: long-lived engine to reuse (the worker passes its own); without one a fresh
            engine is built for this call.
    """
    normalized_mode = (mode or 'incremental').strip().lower()
    normalized_trigger = (trigger_type or 'manual').strip().lower()
    if database is None:
        database = init_database(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD)
    control_db = database.get_db()
    # Session-level lock, so it needs a connection of its own: the ORM session returns its connection to the pool on
    # every commit(), the unlock landed elsewhere and the lock stayed held ('already_running' on every later run).
    lock_conn = database.engine.connect().execution_options(isolation_level='AUTOCOMMIT')
    control = SyncControlService()
    jobs = SyncJobService()
    notifier = TelegramNotifier(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)

    try:
        lock_acquired = control.acquire_lock(lock_conn)
    except Exception:
        # acquire_lock() can raise before reporting the outcome; both checked-out connections must go back to the pool.
        lock_conn.close()
        control_db.close()
        raise

    if not lock_acquired:
        try:
            status = control.get_status_payload(control_db)
        finally:
            # Both connections go back even if get_status_payload() raises: the worker's long-lived engine would
            # otherwise leak one connection per failed attempt.
            lock_conn.close()
            control_db.close()
        return {
            'started': False,
            'status': 'already_running',
            'detail': status,
        }

    try:
        log_path = build_log_path(SYNC_LOG_DIR, normalized_mode, normalized_trigger)
        control.cleanup_stale_runs(control_db)
        run = control.create_run(control_db, normalized_mode, normalized_trigger, initiator, log_path)
        # A plain value, not read off `run` later: commit() expires session objects, and a fresh SELECT must not
        # stand between the lock and its release.
        run_started_at = run.started_at
    except Exception:
        # Release for failures before the try/finally below (log dir permissions, DB errors in create_run): else the
        # lock stays held. close() must run even if release_lock() raises on a stale connection.
        try:
            control.release_lock(lock_conn)
        finally:
            lock_conn.close()
            control_db.close()
        raise

    result = {
        'started': True,
        'status': 'running',
        'run_id': run.id,
        'log_path': log_path,
    }
    scoped = bool(portal_account_id or credential_id or company_ids)
    step_results = []
    warning_count = 0
    finished_status = 'failed'
    finished_message = 'Sync interrupted'

    def progress_callback(event: dict) -> None:
        try:
            _record_progress(event)
        except Exception:
            # A failed commit leaves control_db's transaction aborted; without this every later write would fail too.
            control_db.rollback()
            raise

    def _record_progress(event: dict) -> None:
        stage_key = event.get('stage_key') or event.get('key') or event.get('current_stage')
        status = event.get('status') or 'info'
        jobs.record_event(
            control_db,
            job_id,
            portal_account_id=event.get('portal_account_id', portal_account_id),
            credential_id=event.get('credential_id', credential_id),
            company_id=event.get('company_id'),
            stage_key=stage_key,
            status=status,
            elapsed_seconds=event.get('elapsed_seconds'),
            message=event.get('message'),
            payload=event.get('payload') or {},
        )
        jobs.update_progress(
            control_db,
            job_id,
            progress_pct=event.get('progress_pct'),
            current_stage=stage_key,
            step_results=event.get('step_results'),
        )

    try:
        with stream_run_output(log_path):
            started_at = utcnow().isoformat()
            print(f'▶ Sync run started at {started_at}')
            progress_callback({
                'status': 'running',
                'current_stage': 'started',
                'progress_pct': 1,
                'message': 'Sync started',
            })
            sync_result = execute_sync(
                mode=normalized_mode,
                portal_account_id=portal_account_id,
                credential_id=credential_id,
                company_ids=company_ids,
                progress_callback=progress_callback,
                database=database,
            )
            step_results = list(sync_result.get('step_results', []))

            warning_count = sum(1 for item in step_results if not item.get('success'))
            finished_status = 'success' if sync_result.get('success') else 'failed'
            finished_message = (
                f"Sync completed with window {sync_result.get('window_start')}..{sync_result.get('window_end')}; "
                f"warnings={warning_count}; companies={sync_result.get('companies_count', 0)}"
            )
            result.update({
                'status': finished_status,
                'run_id': run.id,
                'log_path': log_path,
                'sync_result': sync_result,
            })
            progress_callback({
                'status': finished_status,
                'current_stage': finished_status,
                'progress_pct': 100 if finished_status == 'success' else 99,
                'message': finished_message,
                'step_results': step_results,
            })
        control.finish_run(control_db, run, finished_status, finished_message, scoped=scoped)
    except Exception as exc:
        with stream_run_output(log_path):
            print(traceback.format_exc())
        finished_status = 'failed'
        finished_message = str(exc)
        control.finish_run(control_db, run, finished_status, finished_message, scoped=scoped)
        result.update({
            'status': finished_status,
            'error': str(exc),
            'run_id': run.id,
            'log_path': log_path,
        })
        progress_callback({
            'status': finished_status,
            'current_stage': 'failed',
            'progress_pct': 99,
            'message': str(exc),
            'step_results': step_results,
        })
    finally:
        finished_at = utcnow()
        # Release the lock before any notification work: nothing that can raise may stand between the run's end and
        # the release (build_sync_message() once read run.started_at off an expired session; it now gets a value).
        try:
            control.release_lock(lock_conn)
        finally:
            lock_conn.close()
            control_db.close()
        try:
            message = build_sync_message(
                mode=normalized_mode,
                trigger_type=normalized_trigger,
                status=finished_status,
                started_at=run_started_at,
                finished_at=finished_at,
                log_path=log_path,
                warning_count=warning_count,
                error_message=None if finished_status == 'success' else finished_message,
            )
            notifier.send(message)
        except Exception:
            # Best-effort: the lock is released and `result` holds the true outcome, so a notification failure
            # must not turn a successful sync into an exception for the caller.
            with stream_run_output(log_path):
                print(traceback.format_exc())

    return result


_status_database: Database | None = None
_status_database_lock = threading.Lock()


def _get_status_database() -> Database:
    """One engine for all status lookups: they arrive on every dashboard load, from worker threads."""
    global _status_database
    with _status_database_lock:
        if _status_database is None:
            _status_database = init_database(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD)
        return _status_database


def get_sync_status() -> dict:
    db = _get_status_database().get_db()
    try:
        return SyncControlService().get_status_payload(db)
    finally:
        db.close()
