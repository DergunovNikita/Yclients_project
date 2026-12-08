"""The queue's "current job" / "last job" rule lives in two places that cannot share code.

`get_active_job` / `get_latest_job` are synchronous (the worker's auto-enqueue gate) and
`async_get_status_payload` is asynchronous (`/sync/status`); they run on different sessions, so the rule is written
twice. These tests seed one data set into both and make sure the two copies keep choosing the same row.
"""

from datetime import datetime, timedelta

import pytest

from helpers import sqlite_session_with_system as _sqlite_session
from models import SyncJob, SyncJobEvent, SyncRun
from sync_jobs import SyncJobService

JOB_TABLES = [SyncJob.__table__, SyncJobEvent.__table__, SyncRun.__table__]

# (id, tenant, status). Interleaved on purpose: a tenant's running job has a higher id than its queued one, a tenant's
# newest job is finished while older ones are still queued, and one job belongs to no tenant (what the full-access
# sync path enqueues), so every ordering and scoping rule decides at least one answer.
JOBS = [
    (1, 1, 'success'),
    (2, 2, 'success'),
    (3, 1, 'queued'),
    (4, 1, 'running'),
    (5, 2, 'queued'),
    (6, 2, 'queued'),
    (7, 3, 'failed'),
    (8, 1, 'failed'),
    (9, 2, 'failed'),
    (10, 3, 'success'),
    (11, None, 'queued'),
]

# scope -> (id of the active job, id of the latest job); None as scope is the unscoped full-access view
EXPECTED = {
    None: (4, 11),  # a running job beats every queued one, even a queued one with a lower id
    1: (4, 8),
    2: (5, 9),  # oldest of two queued jobs; the latest one is already finished
    3: (None, 10),  # nothing is active, the status payload falls back to the last job
    4: (None, None),  # a tenant that never enqueued anything
}
SCOPES = list(EXPECTED)


def _seed():
    """Fresh rows each call: an ORM object cannot be attached to two sessions."""
    jobs = [
        SyncJob(
            id=job_id, mode='incremental', initiator='test', status=status, portal_account_id=tenant,
            company_ids=[], progress_pct=0, step_results=[],
            requested_at=datetime(2026, 5, 1, 10, 0) + timedelta(minutes=job_id),
        )
        for job_id, tenant, status in JOBS
    ]
    events = [
        SyncJobEvent(job_id=job_id, status='info', created_at=datetime(2026, 5, 1, 12, 0))
        for job_id, _, _ in JOBS
    ]
    return jobs + events


def _id_or_none(job):
    return job.id if job is not None else None


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', SCOPES)
async def test_status_payload_and_worker_gate_pick_the_same_job(async_session, scope):
    """The API's current/last job and the worker's gate must be the same row for every tenant.

    Catches one copy of the rule drifting (ordering by id the other way, dropping the running-before-queued
    preference, losing the tenant filter): the status widget would then show a job the worker does not treat as
    active, or the worker would skip/enqueue a tenant's sync on a different job than the one the page reports.
    """
    async_session.add_all(_seed())
    await async_session.commit()

    with _sqlite_session(JOB_TABLES) as sync_session:
        sync_session.add_all(_seed())
        sync_session.commit()
        service = SyncJobService()
        gate_active = _id_or_none(service.get_active_job(sync_session, portal_account_id=scope))
        gate_latest = _id_or_none(service.get_latest_job(sync_session, portal_account_id=scope))

    payload = await service.async_get_status_payload(async_session, portal_account_id=scope)
    api_active = (payload['current_job'] or {}).get('id')
    api_latest = (payload['last_job'] or {}).get('id')

    assert (api_active, api_latest) == (gate_active, gate_latest)
    # Agreement alone would pass if both copies were wrong the same way, so pin the documented rule as well.
    assert (gate_active, gate_latest) == EXPECTED[scope]


@pytest.mark.asyncio
@pytest.mark.parametrize('scope', SCOPES)
async def test_status_payload_counts_and_events_follow_the_scope_and_the_chosen_job(async_session, scope):
    """Queue counters are scoped like the job lookups, and the event tail belongs to the job the page shows.

    Catches a counter that drops the tenant filter (a tenant would see other tenants' queue depth) and an event
    list read from the wrong job: the current job's events, or the last job's when nothing is active.
    """
    async_session.add_all(_seed())
    await async_session.commit()

    payload = await SyncJobService().async_get_status_payload(async_session, portal_account_id=scope)

    in_scope = [status for _, tenant, status in JOBS if scope is None or tenant == scope]
    assert payload['queued_jobs'] == in_scope.count('queued')
    assert payload['running_jobs'] == in_scope.count('running')

    active_id, latest_id = EXPECTED[scope]
    shown_id = active_id if active_id is not None else latest_id
    assert [event['job_id'] for event in payload['events']] == ([shown_id] if shown_id is not None else [])
