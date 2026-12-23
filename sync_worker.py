import argparse
import time
from datetime import datetime, timedelta

from clock import utcnow
from config import (
    DB_HOST,
    DB_NAME,
    DB_PASSWORD,
    DB_PORT,
    DB_USER,
    SYNC_AUTO_ENQUEUE_ENABLED,
    SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES,
    SYNC_STALE_JOB_MINUTES,
    SYNC_WORKER_POLL_INTERVAL,
)
from database import Database, init_database
from demo_activity import top_up_demo_if_due
from models import SyncJob, YClientsCredential
from sync_control import UNSCOPED_SUCCESS_STATE_KEY, SyncControlService
from sync_jobs import SyncJobService
from sync_orchestrator import run_sync_job
from sync_parsing import parse_datetime


AUTO_SYNC_INITIATOR = 'auto-worker'


def parse_args():
    parser = argparse.ArgumentParser(description='YClients BI sync worker')
    parser.add_argument('--once', action='store_true', help='Обработать максимум одну задачу и завершиться')
    return parser.parse_args()


def _job_activity_at(job: SyncJob) -> datetime | None:
    return job.finished_at or job.started_at or job.requested_at


def enqueue_auto_sync_jobs_if_due(db, now: datetime | None = None) -> dict:
    if not SYNC_AUTO_ENQUEUE_ENABLED:
        return {'status': 'disabled', 'enqueued': 0, 'skipped': 0}
    if SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES <= 0:
        return {'status': 'disabled', 'enqueued': 0, 'skipped': 0}

    now = now or utcnow()
    due_before = now - timedelta(minutes=SYNC_AUTO_ENQUEUE_INTERVAL_MINUTES)
    control = SyncControlService()
    if control.get_running_run(db) is not None:
        return {'status': 'ok', 'enqueued': 0, 'skipped': 1, 'reason': 'sync_running'}
    # Only an unscoped run arms this gate: CLI/systemd runs create no job row, so the per-tenant cooldown below
    # cannot see them, while a tenant-scoped run is already visible there and says nothing about other tenants.
    last_unscoped_sync_at = parse_datetime(
        control.get_state_values(db, [UNSCOPED_SUCCESS_STATE_KEY]).get(UNSCOPED_SUCCESS_STATE_KEY)
    )
    if last_unscoped_sync_at is not None and last_unscoped_sync_at > due_before:
        return {'status': 'ok', 'enqueued': 0, 'skipped': 1, 'reason': 'recent_global_sync'}

    jobs = SyncJobService()
    # needs_reauth is not filtered: a credential that failed auth once (expired token, transient outage) must be
    # retried or the tenant drops out of auto-sync forever; the cooldown below throttles retries, a success clears it.
    portal_account_ids = [
        int(portal_account_id)
        for (portal_account_id,) in (
            db.query(YClientsCredential.portal_account_id)
            .filter(YClientsCredential.is_active.is_(True))
            .distinct()
            .all()
        )
        if portal_account_id is not None
    ]

    enqueued = 0
    skipped = 0
    for portal_account_id in portal_account_ids:
        active = jobs.get_active_job(db, portal_account_id=portal_account_id)
        if active is not None:
            skipped += 1
            continue

        latest = jobs.get_latest_job(db, portal_account_id=portal_account_id)
        latest_activity_at = _job_activity_at(latest) if latest is not None else None
        if latest_activity_at is not None and latest_activity_at > due_before:
            skipped += 1
            continue

        jobs.enqueue_job(
            db,
            'incremental',
            AUTO_SYNC_INITIATOR,
            portal_account_id=portal_account_id,
        )
        enqueued += 1

    if enqueued:
        print(f'✓ Auto sync enqueued {enqueued} tenant job(s)')
    return {'status': 'ok', 'enqueued': enqueued, 'skipped': skipped}


def reap_orphans_if_no_sync_running(database: Database, db, control: SyncControlService, jobs: SyncJobService) -> None:
    """Close 'running' runs and jobs whose process died, but only while no sync holds the lock.

    A killed worker leaves its sync_runs row 'running' (which stops auto-enqueue for good) and its job
    'running'. A live sync, including a multi-hour `full`, holds the advisory lock, so the lock being
    free is what proves the rows are orphaned. The probe is skipped when there is nothing to close, so
    an idle tick never contends with a CLI/systemd sync starting up.
    """
    if control.get_running_run(db) is None and not jobs.has_running_job(db):
        return
    with control.held_lock(database.engine) as no_sync_running:
        if not no_sync_running:
            return
        abandoned = control.cleanup_stale_runs(db)
        if abandoned:
            print(f'✓ Abandoned {abandoned} orphaned running sync run(s)')
        reaped = jobs.reap_stale_jobs(db, max_running_minutes=SYNC_STALE_JOB_MINUTES)
        if reaped:
            print(f'✓ Reaped {reaped} stale running job(s)')


def process_next_job(database: Database | None = None) -> bool:
    """Claim and run one queued sync job.

    Args:
        database: reused across poll ticks by main()'s loop, so a long-lived engine isn't
            rebuilt every SYNC_WORKER_POLL_INTERVAL. Falls back to a fresh one so this stays
            directly callable (tests, one-off invocations) without a caller-managed instance.
    """
    if database is None:
        database = init_database(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD)
    db = database.get_db()
    jobs = SyncJobService()
    job = None
    try:
        # Claiming only to hand the job back would flip it queued <-> running every poll tick for as long as another
        # sync holds the lock. run_sync_job's lock stays the authority; this is a cheap pre-check (a stale
        # 'running' row only delays the claim until the idle branch's reaper closes it).
        if SyncControlService().get_running_run(db) is not None:
            return False
        job = jobs.claim_next_job(db)
        if job is None:
            return False

        claimed = {
            'mode': job.mode,
            'initiator': job.initiator or 'worker',
            'job_id': job.id,
            'portal_account_id': job.portal_account_id,
            'credential_id': job.credential_id,
            'company_ids': job.company_ids or None,
        }
        # claim_next_job's refresh left a transaction open; it must not sit idle for the whole run.
        db.commit()
        result = run_sync_job(trigger_type='queued', database=database, **claimed)
        if result.get('status') == 'already_running':
            jobs.release_job_to_queue(db, job)
            return False

        jobs.finish_job(db, job, result)
        return True
    except Exception as exc:
        if job is not None:
            jobs.finish_job(db, job, {'status': 'failed', 'error': str(exc)})
        raise
    finally:
        db.close()


def main():
    args = parse_args()
    # One engine for the whole process: a new one per poll tick (never disposed) left a standing tail of idle
    # backends in the connection budget shared with the API, because discarded engines wait on the cycle collector.
    # Reuse is safe since Database's pool_pre_ping/pool_recycle keep the engine healthy across idle and DB restarts.
    database = init_database(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD)
    while True:
        processed = process_next_job(database)
        if not processed and not args.once:
            db = database.get_db()
            try:
                jobs = SyncJobService()
                control = SyncControlService()
                reap_orphans_if_no_sync_running(database, db, control, jobs)
                auto_result = enqueue_auto_sync_jobs_if_due(db)
                processed = auto_result.get('enqueued', 0) > 0
                # Retention runs last (a failure must never delay enqueue) and must not escape this handler: main() has
                # no except, so a raise would kill the worker. Only these bookkeeping deletes may fail silently;
                # reap/enqueue above stay fatal. They run in the idle branch only, so a permanently backlogged worker
                # never prunes (looks like 'never ran'). The daily demo top-up is best-effort in the same way.
                for sweep in (
                    control.purge_old_runs_if_due,
                    jobs.purge_old_jobs_if_due,
                    control.purge_old_report_usage_if_due,
                    top_up_demo_if_due,
                ):
                    try:
                        sweep(db)
                    except Exception as exc:
                        print(f'⚠ Idle sweep {sweep.__name__} failed: {exc}')
                        try:
                            db.rollback()
                        except Exception as rollback_exc:
                            # A dead connection is the likeliest cause of the failed DELETE and makes rollback() raise
                            # too; unguarded it would kill the worker and turn the degradation into a restart loop.
                            print(f'⚠ Rollback after {sweep.__name__} failed: {rollback_exc}')
            finally:
                db.close()
        if args.once:
            return 0 if processed else 1
        if not processed:
            time.sleep(SYNC_WORKER_POLL_INTERVAL)


if __name__ == '__main__':
    raise SystemExit(main())
