"""Backfill historical YClients staff schedules used by administrator KPIs.

The sync does this itself on a branch's first pass (`sync_pipeline.sync_staff_schedule_history`); this script is for
what that pass cannot do: a range of your choice, a branch no longer assigned to a credential, a reload of days
already covered.

By default, every real branch is loaded from its reporting start date. If that
date is not configured, the first stored appointment is used instead.

Run: ``python -m scripts.backfill_staff_schedules``
Limit the range: ``python -m scripts.backfill_staff_schedules --start 2026-01-01 --end 2026-08-31``
Limit branches: ``python -m scripts.backfill_staff_schedules --company-id 123 --company-id 456``
Force one stored credential for every branch: ``python -m scripts.backfill_staff_schedules --credential-id 7``
Without it each branch uses the credential assigned to it in the portal.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta

from sqlalchemy import func

from config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER
from dashboard_filters import factual_branch_date
from data_sources import DEMO_SOURCE_TYPE
from database import init_database
from models import Appointment, Company
from sync_control import SyncControlService
from sync_pipeline import (
    SCHEDULE_HISTORY_CHUNK_DAYS,
    build_api_for_credential,
    schedule_history_start,
    schedule_history_windows,
    sync_staff_schedules,
)
from yclients_credentials import (
    YClientsCredentialValue,
    load_active_credentials_sync,
    load_credentials_for_companies_sync,
)


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f'Expected YYYY-MM-DD, got {value!r}') from exc


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Backfill historical staff schedules from YClients')
    parser.add_argument('--start', type=_parse_date, help='Override the start date for every branch')
    parser.add_argument('--end', type=_parse_date, default=factual_branch_date(), help='End date (default: today)')
    parser.add_argument('--company-id', action='append', type=int, dest='company_ids', help='Internal branch id')
    parser.add_argument(
        '--credential-id', type=int,
        help='Use this stored credential (system.yclients_credentials.id) for every branch, '
             'e.g. for a branch no longer assigned to one',
    )
    parser.add_argument(
        '--chunk-days', type=int, default=SCHEDULE_HISTORY_CHUNK_DAYS,
        help=f'Days per YClients request (default: {SCHEDULE_HISTORY_CHUNK_DAYS})',
    )
    args = parser.parse_args()
    if args.chunk_days < 1 or args.chunk_days > 366:
        parser.error('--chunk-days must be between 1 and 366')
    if args.start and args.start > args.end:
        parser.error('--start must not be after --end')
    return args


def _stored_credential(db, credential_id: int) -> YClientsCredentialValue | None:
    return next((item for item in load_active_credentials_sync(db) if item.id == credential_id), None)


def _company_start(company: Company, first_appointment: date | None, override: date | None) -> date:
    if override is not None:
        return override - timedelta(days=1)
    return schedule_history_start(company, first_appointment, factual_branch_date())


def main() -> int:
    args = parse_args()
    database = init_database(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD)
    if not database.test_connection():
        return 1

    db = database.get_db()
    control = SyncControlService()
    try:
        with control.held_lock(database.engine) as lock_acquired:
            if not lock_acquired:
                print('Another synchronization is already running; backfill was not started.')
                return 1

            query = db.query(Company).filter(Company.source_type != DEMO_SOURCE_TYPE)
            if args.company_ids:
                query = query.filter(Company.id.in_(sorted(set(args.company_ids))))
            companies = query.order_by(Company.id.asc()).all()
            if not companies:
                print('No matching real branches found.')
                return 1

            company_ids = [int(company.id) for company in companies]
            forced = None
            if args.credential_id is not None:
                forced = _stored_credential(db, args.credential_id)
                if forced is None:
                    print(f'Credential {args.credential_id} is not an active, decryptable stored credential.')
                    return 1
            credential_by_company = {} if forced else load_credentials_for_companies_sync(db, company_ids)
            first_appointments = dict(
                db.query(Appointment.company_id, func.min(Appointment.date))
                .filter(Appointment.company_id.in_(company_ids))
                .group_by(Appointment.company_id)
                .all()
            )

            api_by_credential: dict[tuple[int | None, str, str], object] = {}
            failed = 0
            completed = 0
            for company in companies:
                if company.external_id is None:
                    print(f'[{company.id}] skipped: no YClients external_id')
                    failed += 1
                    continue

                credential = forced or credential_by_company.get(int(company.id))
                if credential is None:
                    print(f'[{company.id}] skipped: no active YClients credentials')
                    failed += 1
                    continue

                cache_key = (credential.id, credential.partner_token, credential.login)
                if cache_key not in api_by_credential:
                    api = build_api_for_credential(credential)
                    if api is None:
                        print(f'[{company.id}] skipped: YClients authentication failed')
                        failed += 1
                        continue
                    api_by_credential[cache_key] = api
                api = api_by_credential[cache_key]

                start = _company_start(company, first_appointments.get(int(company.id)), args.start)
                if start > args.end:
                    print(f'[{company.id}] skipped: start {start} is after end {args.end}')
                    continue

                external_id = int(company.external_id)
                label = (company.title or '').strip() or str(company.id)
                print(f'\n[{company.id}] {label}: {start} .. {args.end}')
                company_ok = True
                for window_start, window_end in schedule_history_windows(start, args.end, args.chunk_days):
                    print(f'  window {window_start} .. {window_end}')
                    if not sync_staff_schedules(
                        api,
                        db,
                        str(external_id),
                        start_date=window_start.isoformat(),
                        end_date=window_end.isoformat(),
                        db_company_id=int(company.id),
                    ):
                        company_ok = False
                        break
                if company_ok:
                    completed += 1
                else:
                    failed += 1

            print(f'\nDone. Completed branches: {completed}; failed: {failed}.')
            return 1 if failed else 0
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
