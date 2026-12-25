"""Provision a single shared, read-only demo tenant with synthetic data.

Idempotent: re-running never duplicates companies, branches or the demo user.
The demo tenant is a portal account (``is_demo=True``) whose branches are
synthetic companies marked ``source_type='demo'`` and owned by a single
passwordless demo user (``demo@portal.local``, ``is_demo=True``). Login happens
only via the passwordless demo endpoint, never with the stored password.

The activity itself comes from ``demo_activity.top_up_demo``, the same function the sync worker tops the demo up
with every day, so a re-run also brings the demo up to today.

Run: ``python -m scripts.seed_demo`` (or ``python scripts/seed_demo.py``).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow ``python scripts/seed_demo.py`` in addition to ``python -m scripts.seed_demo``.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select

import clock
from auth_hierarchy import TENANT_OWNER_ROLE
from auth_service import generate_bootstrap_password, hash_password, normalize_email
from config import DB_HOST, DB_NAME, DB_PASSWORD, DB_PORT, DB_USER
from database import init_database
from data_sources import DEMO_SOURCE_TYPE
from demo_activity import BRANCH_TITLES, WINDOW_DAYS, demo_roster, negative_keys, top_up_demo
from models import (
    Company,
    Group,
    PortalAccount,
    PortalBranch,
    PortalUser,
    Staff,
)

DEMO_EMAIL = 'demo@portal.local'
DEMO_ACCOUNT_LABEL = 'Demo'


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Provision the shared demo tenant')
    parser.add_argument('--companies', type=int, default=3, help='Demo branches to generate')
    parser.add_argument('--days', type=int, default=WINDOW_DAYS, help='Days of activity kept and generated')
    parser.add_argument('--staff-per-company', type=int, default=8)
    parser.add_argument('--appointments-per-day-min', type=int, default=10)
    parser.add_argument('--appointments-per-day-max', type=int, default=16)
    args = parser.parse_args()
    if args.companies < 1:
        parser.error('--companies must be >= 1')
    if args.staff_per_company < 1:
        parser.error('--staff-per-company must be >= 1')
    if args.days < 1:
        parser.error('--days must be >= 1')
    if args.appointments_per_day_max < args.appointments_per_day_min:
        parser.error('--appointments-per-day-max must be >= --appointments-per-day-min')
    return args


def _demo_company_ids(db, account_id: int) -> list[int]:
    rows = db.execute(
        select(Company.id)
        .where(
            Company.source_type == DEMO_SOURCE_TYPE,
            (Company.portal_account_id == account_id) | (Company.portal_account_id.is_(None)),
        )
        .order_by(Company.id.asc())
    ).all()
    return [row[0] for row in rows]


def generate_demo_companies(db, args: argparse.Namespace, account_id: int) -> list[int]:
    """Create the demo branches and their staff, named as the demo shows them. Returns the branch ids.

    Catalogs, clients and activity are not made here: ``top_up_demo`` adds the catalogs a branch lacks and generates
    the days. The caller commits the branches before any activity is generated, so a top-up that fails leaves them
    discoverable by the idempotency guard on retry instead of being created twice.
    """
    # A demo whose branches were removed leaves its group behind, and (account, external_id) is unique.
    group = db.scalar(select(Group).where(Group.portal_account_id == account_id, Group.external_id == 1))
    if group is None:
        group = Group(id=next(negative_keys(db, Group.id)), portal_account_id=account_id, external_id=1, title='Demo')
        db.add(group)
        db.flush()
    company_keys, staff_keys = negative_keys(db, Company.id), negative_keys(db, Staff.id)
    company_ids = []
    for number in range(args.companies):
        company = Company(
            id=next(company_keys),
            portal_account_id=account_id,
            external_id=number + 1,
            title=BRANCH_TITLES[number % len(BRANCH_TITLES)],
            timezone='Europe/Moscow',
            group_id=group.id,
            source_type=DEMO_SOURCE_TYPE,
        )
        db.add(company)
        db.flush()
        for index, (name, position_id, position) in enumerate(demo_roster(number, args.staff_per_company)):
            staff_id = next(staff_keys)
            db.add(Staff(
                id=staff_id,
                external_id=index + 1,
                source_type=DEMO_SOURCE_TYPE,
                name=name,
                position_id=position_id,
                position=position,
                specialization=position,
                # Administrators are credited by the YClients user who made the booking; any number of its own will do.
                user_id=900_000_000 - staff_id,
                bookable=True,
                company_id=company.id,
            ))
        company_ids.append(company.id)
    db.flush()
    return company_ids


def get_or_create_demo_account(db) -> PortalAccount:
    account = (
        db.execute(
            select(PortalAccount)
            .where(PortalAccount.is_demo.is_(True))
            .order_by(PortalAccount.id.asc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    if account is None:
        account = PortalAccount(label=DEMO_ACCOUNT_LABEL, is_demo=True, created_at=clock.utcnow())
        db.add(account)
        db.flush()
    else:
        account.label = account.label or DEMO_ACCOUNT_LABEL
        account.is_demo = True
    return account


def ensure_branches(db, account_id: int, company_ids: list[int]) -> None:
    """Link each demo company to the demo account (UNIQUE on company_id)."""
    companies = db.execute(select(Company).where(Company.id.in_(company_ids))).scalars().all()
    for company in companies:
        if company.source_type != DEMO_SOURCE_TYPE:
            raise RuntimeError(f'Company {company.id} is not a demo company')
        if company.portal_account_id not in (None, account_id):
            raise RuntimeError(f'Demo company {company.id} is linked to another tenant')
        company.portal_account_id = account_id

    branches = {
        row.company_id: row
        for row in db.execute(select(PortalBranch).where(PortalBranch.company_id.in_(company_ids))).scalars().all()
    }
    for company_id in company_ids:
        branch = branches.get(company_id)
        if branch is None:
            db.add(PortalBranch(portal_account_id=account_id, company_id=company_id))
        elif branch.portal_account_id != account_id:
            raise RuntimeError(f'Demo company {company_id} already belongs to another tenant')


def ensure_demo_user(db, account_id: int) -> PortalUser:
    email = normalize_email(DEMO_EMAIL)
    now = clock.utcnow()
    user = db.execute(select(PortalUser).where(PortalUser.email == email)).scalar_one_or_none()
    if user is None:
        user = PortalUser(
            email=email,
            password_hash=hash_password(generate_bootstrap_password()),
            full_name='Demo',
            role=TENANT_OWNER_ROLE,
            is_active=True,
            is_demo=True,
            portal_account_id=account_id,
            email_verified_at=now,
            onboarding_completed_at=now,
            created_at=now,
        )
        db.add(user)
    else:
        if not user.is_demo:
            raise RuntimeError(f'Cannot reuse non-demo portal user as demo owner: {email}')
        user.portal_account_id = account_id
        user.role = TENANT_OWNER_ROLE
        user.is_active = True
        user.is_demo = True
        user.email_verified_at = user.email_verified_at or now
        user.onboarding_completed_at = user.onboarding_completed_at or now
    return user


def main() -> int:
    args = parse_args()

    database = init_database(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD)
    if not database.test_connection():
        return 1

    db = database.get_db()
    try:
        account = get_or_create_demo_account(db)
        db.flush()

        company_ids = _demo_company_ids(db, account.id)
        if company_ids:
            print(f'Demo data already present ({len(company_ids)} branches) — reusing.')
        else:
            print(f'Generating demo data: companies={args.companies}, days={args.days}')
            company_ids = generate_demo_companies(db, args, account.id)

        ensure_branches(db, account.id, company_ids)
        user = ensure_demo_user(db, account.id)
        db.commit()
        top_up_demo(
            db, window_days=args.days, visits=(args.appointments_per_day_min, args.appointments_per_day_max)
        )
        print(f'Demo tenant ready: account_id={account.id}, user={user.email}, branches={len(company_ids)}')

        print('Demo tenant provisioned successfully')
        return 0
    finally:
        db.close()


if __name__ == '__main__':
    raise SystemExit(main())
