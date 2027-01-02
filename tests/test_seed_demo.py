from argparse import Namespace
from datetime import date, datetime, timedelta
from statistics import median
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from auth_scope import AccessContext
from client_statuses import REGULAR_MIN_VISITS as CLIENT_REGULAR_FROM
from clock import utcnow
from conftest import ASYNC_SESSION_TABLES
import dashboard_reports
import dashboard_service
import demo_activity
import payment_methods
from role_capabilities import ALL_CAPABILITY_CODES
import scripts.seed_demo as seed_demo
from helpers import sqlite_session_with_system as shared_sqlite_session_with_system
from models import (
    KPI_HISTORY_START,
    AccountCatalog,
    Appointment,
    Client,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    Group,
    KpiGroup,
    KpiGroupPeriod,
    KpiGroupService,
    ManualFactMetric,
    ManualPaymentAmount,
    ManualPaymentDailyAmount,
    PortalAccount,
    PortalBranch,
    PortalUser,
    ServiceCatalog,
    Staff,
    StaffSchedule,
    SyncSourceState,
    SyncState,
    Transaction,
)
from sync_pipeline import sync_services


SEED_TABLES = [*ASYNC_SESSION_TABLES, SyncState.__table__]


class FakeServicesAPI:
    def __init__(self, services):
        self._services = services

    def get_services(self, company_id, category_id=None):
        return self._services


def sqlite_session_with_system():
    return shared_sqlite_session_with_system(SEED_TABLES)


def demo_args(**overrides):
    values = {
        'companies': 1,
        'days': 1,
        'staff_per_company': 1,
        'appointments_per_day_min': 1,
        'appointments_per_day_max': 1,
    }
    values.update(overrides)
    return Namespace(**values)


def busy_fortnight():
    """A demo with enough visits that some of them are paid, whichever days it covers.

    A visit is a no-show about one time in eleven (`demo_activity._generate_day`), so the smallest demo, one visit on
    one day, leaves nothing paid behind on such a day: the tests that read paid rows from it were red on 30 and
    31 December 2026.
    """
    return demo_args(days=14, appointments_per_day_min=4, appointments_per_day_max=4)


class _BoundDatabase:
    def __init__(self, db):
        self._db = db

    def test_connection(self):
        return True

    def get_db(self):
        return self._db


def provision_demo(db, args=None):
    """Run the real `seed_demo.main()` against `db`; it closes the session, so the rows are read back."""
    with (
        patch.object(seed_demo, 'init_database', lambda *_args: _BoundDatabase(db)),
        patch.object(seed_demo, 'parse_args', lambda: args or demo_args()),
    ):
        assert seed_demo.main() == 0
    account = db.execute(select(PortalAccount).where(PortalAccount.is_demo.is_(True))).scalar_one()
    user = db.execute(select(PortalUser).where(PortalUser.email == seed_demo.DEMO_EMAIL)).scalar_one()
    return account, user, seed_demo._demo_company_ids(db, account.id)


def seed_real_tenant_with_overlapping_external_ids(db):
    real_account = PortalAccount(id=1, label='Real tenant', is_demo=False, created_at=utcnow())
    group = Group(id=1, portal_account_id=1, external_id=1, title='Real group')
    company = Company(
        id=1,
        portal_account_id=1,
        external_id=1,
        source_type='yclients',
        title='Real branch',
        group_id=1,
    )
    client = Client(
        id=1,
        external_id=1,
        source_type='yclients',
        name='Real client',
        company_id=1,
    )
    staff = Staff(
        id=1,
        external_id=1,
        source_type='yclients',
        name='Real staff',
        company_id=1,
    )
    appointment = Appointment(
        id=1,
        external_id=1,
        source_type='yclients',
        company_id=1,
        staff_id=1,
        client_id=1,
        date=date.today(),
    )
    db.add_all([real_account, group, company, client, staff, appointment])
    db.commit()


def test_seed_demo_creates_embedded_tenant_without_touching_real_data(freeze_now):
    # The clock stands still, so the day of the run plays no part in what the demo draws.
    freeze_now(datetime(2026, 12, 23, 18))
    with sqlite_session_with_system() as db:
        seed_real_tenant_with_overlapping_external_ids(db)

        account, user, company_ids = provision_demo(db, busy_fortnight())

        assert account.is_demo is True
        assert user.email == seed_demo.DEMO_EMAIL
        assert user.is_demo is True
        assert user.portal_account_id == account.id
        assert user.onboarding_completed_at is not None
        assert len(company_ids) == 1

        real_company = db.get(Company, 1)
        assert real_company.portal_account_id == 1
        assert real_company.source_type == 'yclients'

        demo_company = db.get(Company, company_ids[0])
        assert demo_company.portal_account_id == account.id
        assert demo_company.source_type == seed_demo.DEMO_SOURCE_TYPE
        assert demo_company.external_id == 1
        assert (
            db.scalar(select(func.count(ServiceCatalog.service_id)).where(ServiceCatalog.company_id == demo_company.id))
            > 0
        )

        branch = db.execute(select(PortalBranch).where(PortalBranch.company_id == demo_company.id)).scalar_one()
        assert branch.portal_account_id == account.id

        # The demo numbers its clients itself, so no demo card has to carry the real card's number.
        assert [(row.id, row.name) for row in db.scalars(select(Client).where(Client.company_id == 1))] == [
            (1, 'Real client'),
        ]
        assert set(db.scalars(select(Client.source_type).where(Client.company_id == demo_company.id))) == {
            seed_demo.DEMO_SOURCE_TYPE,
        }

        staff = db.execute(select(Staff).where(Staff.external_id == 1).order_by(Staff.company_id)).scalars().all()
        assert {(row.company_id, row.source_type) for row in staff} == {
            (1, 'yclients'),
            (demo_company.id, seed_demo.DEMO_SOURCE_TYPE),
        }

        appointments = (
            db.execute(select(Appointment).where(Appointment.external_id == 1).order_by(Appointment.company_id))
            .scalars()
            .all()
        )
        assert {(row.company_id, row.source_type) for row in appointments} == {
            (1, 'yclients'),
            (demo_company.id, seed_demo.DEMO_SOURCE_TYPE),
        }

        paid_service_rows = (
            db.execute(
                select(FinancialTransaction, Appointment, ServiceCatalog)
                .join(
                    Appointment,
                    (FinancialTransaction.company_id == Appointment.company_id)
                    & (FinancialTransaction.record_id == Appointment.external_id),
                )
                .join(
                    ServiceCatalog,
                    (ServiceCatalog.company_id == FinancialTransaction.company_id)
                    & (ServiceCatalog.service_id == FinancialTransaction.sold_item_id),
                )
                .where(
                    FinancialTransaction.company_id == demo_company.id,
                    FinancialTransaction.sold_item_type == 'service',
                    FinancialTransaction.amount > 0,
                )
            )
            .all()
        )
        assert paid_service_rows


def test_seed_demo_goods_transactions_carry_a_date():
    """Goods reports filter on date; undated sales render every goods report empty."""
    with sqlite_session_with_system() as db:
        _, _, company_ids = provision_demo(db, busy_fortnight())

        rows = db.execute(
            select(GoodTransaction).where(GoodTransaction.company_id.in_(company_ids))
        ).scalars().all()
        assert rows, 'demo seeding produced no goods transactions'
        assert all(row.date is not None for row in rows)


def test_seed_demo_goods_sales_count_as_sold_cosmetics():
    """Readers sum the negated stock movement, so a positive seeded amount shows the demo selling a negative count."""
    with sqlite_session_with_system() as db:
        _, _, company_ids = provision_demo(db, busy_fortnight())

        sold = db.scalar(
            select(func.sum(-GoodTransaction.amount)).where(GoodTransaction.company_id.in_(company_ids))
        )

        assert sold > 0


def test_seed_demo_is_idempotent_for_account_user_branches_and_data():
    with sqlite_session_with_system() as db:
        first_account, first_user, first_company_ids = provision_demo(db)
        counts_before = {
            'accounts': db.scalar(select(func.count(PortalAccount.id))),
            'users': db.scalar(select(func.count(PortalUser.id))),
            'branches': db.scalar(select(func.count(PortalBranch.id))),
            'companies': db.scalar(select(func.count(Company.id))),
            'clients': db.scalar(select(func.count(Client.id))),
            'appointments': db.scalar(select(func.count(Appointment.id))),
        }

        second_account, second_user, second_company_ids = provision_demo(db)
        counts_after = {
            'accounts': db.scalar(select(func.count(PortalAccount.id))),
            'users': db.scalar(select(func.count(PortalUser.id))),
            'branches': db.scalar(select(func.count(PortalBranch.id))),
            'companies': db.scalar(select(func.count(Company.id))),
            'clients': db.scalar(select(func.count(Client.id))),
            'appointments': db.scalar(select(func.count(Appointment.id))),
        }

        assert second_account.id == first_account.id
        assert second_user.id == first_user.id
        assert second_company_ids == first_company_ids
        assert counts_after == counts_before


def test_seed_demo_child_primary_keys_do_not_scale_from_large_company_ids(freeze_now):
    # The clock stands still, so the day of the run plays no part in what the demo draws.
    freeze_now(datetime(2026, 12, 23, 18))
    with sqlite_session_with_system() as db:
        db.add(PortalAccount(id=1, label='Real tenant', is_demo=False, created_at=utcnow()))
        db.add(Group(id=1, portal_account_id=1, external_id=1, title='Real group'))
        db.add(
            Company(
                id=30_000,
                portal_account_id=1,
                external_id=1,
                source_type='yclients',
                title='Large real branch',
                group_id=1,
            )
        )
        db.commit()

        _account, _user, company_ids = provision_demo(db, busy_fortnight())

        demo_company_id = company_ids[0]
        assert demo_company_id < 0
        # Real ids are positive: a demo row with a positive key could collide with one a later sync brings.
        for model, column in (
            (Client, Client.id),
            (Staff, Staff.id),
            (GoodCatalog, GoodCatalog.good_id),
            (Appointment, Appointment.id),
            (Transaction, Transaction.id),
            (StaffSchedule, StaffSchedule.id),
            (ServiceCatalog, ServiceCatalog.service_id),
        ):
            highest = db.scalar(select(func.max(column)).where(model.company_id == demo_company_id))
            assert highest is not None and highest < 0, model.__name__


def test_seed_demo_catalog_ids_do_not_collide_with_later_real_sync_ids():
    with sqlite_session_with_system() as db:
        _account, _user, company_ids = provision_demo(db)
        demo_company_id = company_ids[0]
        demo_services_before = {
            service.service_id: service.title
            for service in db.execute(
                select(ServiceCatalog).where(ServiceCatalog.company_id == demo_company_id)
            ).scalars()
        }

        assert demo_services_before
        assert max(demo_services_before) < 0

        db.add(PortalAccount(id=100, label='Real tenant', is_demo=False, created_at=utcnow()))
        db.add(Group(id=100, portal_account_id=100, external_id=100, title='Real group'))
        db.add(
            Company(
                id=100,
                portal_account_id=100,
                external_id=1,
                source_type='yclients',
                title='Real branch',
                group_id=100,
            )
        )
        db.commit()

        api = FakeServicesAPI([{'id': 1, 'title': 'Real Cut', 'price_min': 10.0}])
        assert sync_services(api, db, '100', db_company_id=100) is True

        real_service = db.get(ServiceCatalog, {'company_id': 100, 'service_id': 1})
        assert real_service is not None
        assert real_service.title == 'Real Cut'

        demo_services_after = {
            service.service_id: service.title
            for service in db.execute(
                select(ServiceCatalog).where(ServiceCatalog.company_id == demo_company_id)
            ).scalars()
        }
        assert demo_services_after == demo_services_before


def test_the_demo_user_is_an_owner_of_the_demo_tenant_whether_created_or_reused():
    """The demo login must keep the tenant-owner role on both paths, or the demo shows another role's view.

    Catches the owner role constant of `ensure_demo_user` pointing at another role, for a new user and for a demo user
    left over from an earlier run with a different role.
    """
    with sqlite_session_with_system() as db:
        account = seed_demo.get_or_create_demo_account(db)
        db.flush()

        created = seed_demo.ensure_demo_user(db, account.id)
        db.flush()
        assert (created.role, created.is_demo, created.portal_account_id) == ('owner', True, account.id)

        created.role = 'barber'
        reused = seed_demo.ensure_demo_user(db, account.id)
        db.flush()
        assert reused.id == created.id
        assert (reused.role, reused.is_demo, reused.portal_account_id) == ('owner', True, account.id)


def test_seed_demo_refuses_to_reuse_non_demo_user_email():
    with sqlite_session_with_system() as db:
        db.add(PortalAccount(id=1, label='Real tenant', is_demo=False, created_at=utcnow()))
        db.add(
            PortalUser(
                id=1,
                email=seed_demo.DEMO_EMAIL,
                password_hash='hash',
                role='barber',
                is_active=True,
                is_demo=False,
                portal_account_id=1,
                created_at=utcnow(),
            )
        )
        db.commit()

        account = seed_demo.get_or_create_demo_account(db)
        db.flush()

        try:
            seed_demo.ensure_demo_user(db, account.id)
        except RuntimeError as error:
            assert 'Cannot reuse non-demo portal user' in str(error)
        else:
            raise AssertionError('expected seed_demo to reject a non-demo user email collision')

        real_user = db.get(PortalUser, 1)
        assert real_user.is_demo is False
        assert real_user.portal_account_id == 1
        assert real_user.role == 'barber'


TODAY = date(2026, 12, 23)


def demo_dataset(db, today=TODAY, *, staff=6, window_days=70):
    """A demo tenant with activity up to `today`, generated by the function under test."""
    account = seed_demo.get_or_create_demo_account(db)
    db.flush()
    ids = seed_demo.generate_demo_companies(db, demo_args(staff_per_company=staff), account.id)
    seed_demo.ensure_branches(db, account.id, ids)
    db.commit()
    demo_activity.top_up_demo(db, today, window_days=window_days, visits=(4, 6))
    return account, ids


def real_old_demo(db, *, staff=6):
    """A demo that fell behind: services but no accounts, goods or good categories, memberships without a group beside
    the tenant's existing groups, and activity that stopped months ago."""
    account = seed_demo.get_or_create_demo_account(db)
    db.flush()
    ids = seed_demo.generate_demo_companies(db, demo_args(staff_per_company=staff), account.id)
    seed_demo.ensure_branches(db, account.id, ids)
    for company_id in ids:
        demo_activity._complete_catalog(db, company_id)
    for model in (AccountCatalog, GoodCatalog, GoodCategoryCatalog):
        db.query(model).delete()
    for order, code in enumerate(('wax_qty', 'camouflage_qty', 'face_care_qty', 'head_care_qty'), start=1):
        db.add(KpiGroup(
            portal_account_id=account.id, code=code, title=code, sort_order=order, created_at=utcnow(),
            updated_at=utcnow(),
            periods=[KpiGroupPeriod(valid_from=KPI_HISTORY_START, counts_as_extra=True, is_active=True)],
        ))
    db.add_all(
        KpiGroupService(company_id=service.company_id, service_id=service.service_id, updated_at=utcnow())
        for service in db.scalars(select(ServiceCatalog))
    )
    (company_id,) = ids
    barber = db.scalar(select(Staff.id).where(Staff.company_id == company_id))
    old = TODAY - timedelta(days=200)
    db.add_all([
        Appointment(id=-1, external_id=1, source_type='demo', company_id=company_id, staff_id=barber, date=old,
                    attendance=1),
        StaffSchedule(id=-1, company_id=company_id, staff_id=barber, date=old),
        GoodTransaction(id=-1, external_id=1, source_type='demo', company_id=company_id, type_id=1, date=None),
    ])
    db.commit()
    return account.id, company_id


@pytest.mark.parametrize('staff', [1, 2, 3, 4, 8])
def test_a_new_demo_branch_of_any_size_can_be_generated_and_has_administrators_when_it_can(staff):
    """Catches a new demo the top-up refuses (no barber) or one whose administrator screens stay empty for good."""
    with sqlite_session_with_system() as db:
        _, (company_id,) = demo_dataset(db, staff=staff, window_days=3)

        positions = [row.position for row in db.scalars(select(Staff).where(Staff.company_id == company_id))]
        administrators = positions.count(demo_activity.ADMIN_POSITION[1])
        assert len(positions) == staff
        assert administrators < staff
        assert (administrators > 0) == (staff >= 2)
        assert visit_days(db, company_id) == days_from(TODAY - timedelta(days=2), TODAY)
        # A booking made at the desk carries the administrator's YClients user: the rebooking is credited by it.
        desk_users = set(db.scalars(select(Staff.user_id).where(
            Staff.company_id == company_id, Staff.position == demo_activity.ADMIN_POSITION[1]
        )))
        booked_by = set(db.scalars(select(Appointment.created_user_id).where(Appointment.company_id == company_id)))
        assert all(desk_users) and len(desk_users) == administrators
        assert booked_by - {0} <= desk_users


def test_a_demo_account_that_kept_its_group_is_seeded_again():
    """The group of removed branches stays behind; a second group of the same account is refused by the schema."""
    with sqlite_session_with_system() as db:
        account = seed_demo.get_or_create_demo_account(db)
        db.flush()
        db.add(Group(id=-7, portal_account_id=account.id, external_id=1, title='Left behind'))
        db.commit()

        _account, _user, company_ids = provision_demo(db)

        assert len(company_ids) == 1
        assert db.get(Company, company_ids[0]).group_id == -7


def test_a_new_demo_opens_with_a_client_base_instead_of_the_same_few_people_every_day():
    """Catches a fresh branch whose first weeks are a handful of clients coming daily: frequency and churn lie."""
    with sqlite_session_with_system() as db:
        _, (company_id,) = demo_dataset(db, window_days=7)

        visits = list(db.scalars(select(Appointment.client_id).where(
            Appointment.company_id == company_id, Appointment.attendance != 0
        )))
        assert len(set(visits)) > 0.8 * len(visits)

        # The base is the opening of a branch, not a daily delivery: later, a client appears only with a visit.
        known = set(db.scalars(select(Client.id).where(Client.company_id == company_id)))
        tomorrow = TODAY + timedelta(days=1)
        demo_activity.top_up_demo(db, tomorrow, window_days=7, visits=(4, 6))
        came = set(db.scalars(select(Appointment.client_id).where(
            Appointment.company_id == company_id, Appointment.date >= tomorrow
        )))
        assert set(db.scalars(select(Client.id).where(Client.company_id == company_id))) - known <= came


def attended(db, company_id):
    """Day and client card of every completed visit of the branch, oldest first."""
    return db.execute(
        select(Appointment.date, Appointment.client_id)
        .where(Appointment.company_id == company_id, Appointment.attendance == 1)
        .order_by(Appointment.date, Appointment.id)
    ).all()


def test_a_new_demo_opens_with_the_regulars_of_the_years_before_it():
    """Catches a branch that opens with nobody: months of newcomers only, and no regular for the client reports."""
    with sqlite_session_with_system() as db:
        _, (company_id,) = demo_dataset(db, window_days=7)

        visits = [client_id for _, client_id in attended(db, company_id)]
        came_before = set(db.scalars(select(Client.id).where(
            Client.company_id == company_id, Client.visits_count >= CLIENT_REGULAR_FROM
        )))
        assert sum(client_id in came_before for client_id in visits) > len(visits) / 2


def test_a_demo_client_comes_back_in_weeks_and_not_everybody_does():
    """Catches clients drawn from a small pool: everybody back within days, and a haircut cycle of less than a week."""
    with sqlite_session_with_system() as db:
        _, (company_id,) = demo_dataset(db, window_days=200)

        days = {}
        for day, client_id in attended(db, company_id):
            days.setdefault(client_id, []).append(day)
        breaks = [(later - earlier).days for own in days.values() for earlier, later in zip(own, own[1:])]
        first_month = [own for own in days.values() if own[0] < TODAY - timedelta(days=170)]

        assert median(breaks) >= 21
        assert any(len(own) == 1 for own in first_month) and any(len(own) > 3 for own in first_month)


def history(db):
    """What the client reports read: the visits, the bookings and the counters of the cards."""
    return (
        db.execute(select(
            Appointment.date, Appointment.datetime, Appointment.client_id, Appointment.staff_id,
            Appointment.attendance, Appointment.create_date,
        ).order_by(Appointment.id)).all(),
        db.execute(select(Client.id, Client.external_id, Client.visits_count, Client.last_visit_date)
                   .order_by(Client.id)).all(),
        db.execute(select(FinancialTransaction.date, FinancialTransaction.amount, FinancialTransaction.client_id)
                   .order_by(FinancialTransaction.id)).all(),
    )


def test_topping_up_day_by_day_writes_the_history_the_seed_writes_at_once():
    """Catches a top-up that forgets whom the earlier days left expected: the worker adds one day at a time.

    The window grows with the days here, so both histories begin on the same day.
    """
    with sqlite_session_with_system() as at_once, sqlite_session_with_system() as daily:
        demo_dataset(at_once, TODAY + timedelta(days=45), window_days=75)
        demo_dataset(daily, TODAY, window_days=30)
        for added in range(1, 46):
            demo_activity.top_up_demo(daily, TODAY + timedelta(days=added), window_days=30 + added, visits=(4, 6))

        assert history(daily) == history(at_once)


def test_a_client_who_is_gone_leaves_the_demo_and_nobody_expected_is_lost_with_them(monkeypatch):
    """Catches the cards of clients who left piling up for good, and a clean-up that drops somebody still expected:
    the catch-up drops them before it adds its days, the daily top-up after they came."""
    monkeypatch.setattr(demo_activity, '_LONGEST_BREAK', 21)
    later = TODAY + timedelta(days=50)
    with sqlite_session_with_system() as at_once, sqlite_session_with_system() as daily:
        _, (company_id,) = demo_dataset(at_once, window_days=60)
        demo_activity.top_up_demo(at_once, later, window_days=60, visits=(4, 6))
        demo_dataset(daily, window_days=60)
        for added in range(1, 51):
            demo_activity.top_up_demo(daily, TODAY + timedelta(days=added), window_days=60, visits=(4, 6))

        assert history(daily) == history(at_once)
        long_ago = later - timedelta(days=59 + 2 * demo_activity._LONGEST_BREAK)
        assert at_once.scalar(select(func.count(Client.id)).where(
            Client.company_id == company_id, Client.last_visit_date < long_ago
        )) == 0


def test_a_history_shorter_than_the_window_is_generated_whole_again():
    """Catches days added to a history that does not fill the window: its clients were never expected by the rule."""
    with sqlite_session_with_system() as db:
        _, (company_id,) = demo_dataset(db, window_days=20)
        old_visits = set(db.scalars(select(Appointment.id)))
        old_clients = set(db.scalars(select(Client.id)))

        assert demo_activity.top_up_demo(db, TODAY, window_days=50, visits=(4, 6)) == 50

        assert visit_days(db, company_id) == days_from(TODAY - timedelta(days=49), TODAY)
        assert not old_visits & set(db.scalars(select(Appointment.id)))
        assert not old_clients & set(db.scalars(select(Client.id)))
        assert db.scalar(
            select(func.count(Appointment.id)).where(Appointment.client_id.not_in(select(Client.id)))
        ) == 0


def test_the_top_up_leaves_the_branch_and_its_people_as_the_seed_made_them():
    """The seed makes the branch as the demo shows it; a top-up that reshaped it would start its history over."""
    with sqlite_session_with_system() as db:
        account = seed_demo.get_or_create_demo_account(db)
        db.flush()
        (company_id,) = seed_demo.generate_demo_companies(db, demo_args(staff_per_company=6), account.id)
        seed_demo.ensure_branches(db, account.id, [company_id])
        db.commit()

        def looks():
            db.expire_all()
            return (
                db.get(Company, company_id).title,
                sorted((row.id, row.name, row.position, row.user_id) for row in db.scalars(select(Staff))),
            )

        seeded = looks()
        demo_activity.top_up_demo(db, TODAY, window_days=10, visits=(4, 6))
        first_day_visits = set(db.scalars(select(Appointment.id).where(Appointment.date == TODAY)))
        demo_activity.top_up_demo(db, TODAY + timedelta(days=1), window_days=10, visits=(4, 6))

        assert looks() == seeded
        assert first_day_visits and first_day_visits <= set(db.scalars(select(Appointment.id)))


def visit_days(db, company_id):
    return set(db.scalars(select(Appointment.date).where(
        Appointment.company_id == company_id, Appointment.attendance != 0
    )))


def days_from(first, last):
    return {first + timedelta(days=offset) for offset in range((last - first).days + 1)}


def test_the_demo_catches_up_after_a_gap_and_keeps_only_the_window():
    """Catches a demo that stops at its seeding day, keeps history forever or loses days in between."""
    with sqlite_session_with_system() as db:
        _, (company_id,) = demo_dataset(db)
        later = TODAY + timedelta(days=40)

        assert demo_activity.top_up_demo(db, later, window_days=70, visits=(4, 6)) == 40

        first = later - timedelta(days=69)
        assert visit_days(db, company_id) == days_from(first, later)
        assert db.scalar(select(func.min(StaffSchedule.date))) == first
        assert db.scalar(select(func.min(FinancialTransaction.date))) >= datetime.combine(first, datetime.min.time())
        assert db.scalar(
            select(func.count(Transaction.id)).where(Transaction.appointment_id.not_in(select(Appointment.id)))
        ) == 0


def test_a_second_top_up_on_the_same_day_changes_nothing():
    """Catches a re-run that doubles the day's visits, money or manual entries."""
    with sqlite_session_with_system() as db:
        demo_dataset(db)
        before = all_rows(db)

        assert demo_activity.top_up_demo(db, TODAY, window_days=70, visits=(4, 6)) == 0

        assert all_rows(db) == before


def all_rows(db):
    return {
        table.fullname: sorted((tuple(row) for row in db.execute(select(table))), key=repr)
        for table in SEED_TABLES
    }


def test_the_top_up_changes_no_row_of_a_real_tenant():
    """Catches a delete or update of the top-up that is not bound to the demo's own companies."""
    with sqlite_session_with_system() as db:
        seed_real_tenant_with_overlapping_external_ids(db)
        old = date(2020, 1, 1)
        db.add_all([
            ServiceCatalog(company_id=1, service_id=1, title='Real cut', price_min=10.0, updated_at=utcnow()),
            Appointment(id=2, external_id=2, company_id=1, staff_id=1, client_id=1, date=old),
            StaffSchedule(id=1, company_id=1, staff_id=1, date=old),
            GoodTransaction(id=1, external_id=1, company_id=1, type_id=1, date=None),
            ManualFactMetric(period_start=old, period_end=old, company_id=1, staff_id=1, metric_code='reviews_qty',
                             value=1, updated_at=utcnow()),
        ])
        db.commit()

        def real_rows():
            tables = [table for table in SEED_TABLES if 'company_id' in table.c]
            return {
                table.fullname: sorted(
                    (tuple(row) for row in db.execute(select(table).where(table.c.company_id == 1))), key=repr
                )
                for table in tables
            } | {'companies': db.execute(select(Company.title, Company.timezone).where(Company.id == 1)).all()}

        before = real_rows()

        demo_dataset(db)
        demo_activity.top_up_demo(db, TODAY + timedelta(days=100), window_days=70, visits=(4, 6))

        assert real_rows() == before


@pytest.mark.parametrize(('of_demo_tenant', 'source_type'), [(True, 'yclients'), (False, 'demo')], ids=[
    'a synced branch of the demo tenant', 'a demo-marked branch of a real tenant',
])
def test_the_top_up_needs_both_the_tenant_and_the_branch_to_be_demo(of_demo_tenant, source_type):
    """Catches a selection that lost one of its two conditions: the worker runs this delete in production daily.

    The branch under test differs from a demo one by a single sign; the demo branch beside it proves the run trims.
    """
    old = datetime.combine(TODAY - timedelta(days=300), datetime.min.time())
    old_models = (Appointment, FinancialTransaction, StaffSchedule)

    def add_old_rows(company_id, row_id, row_source):
        synced = {'id': row_id, 'external_id': row_id, 'source_type': row_source, 'company_id': company_id}
        db.add_all([
            Appointment(**synced, date=old.date()),
            FinancialTransaction(**synced, date=old),
            StaffSchedule(id=row_id, company_id=company_id, staff_id=1, date=old.date()),
        ])

    def old_row_counts(company_id):
        return [
            db.query(model).filter(model.company_id == company_id, model.id.in_([700, 701])).count()
            for model in old_models
        ]

    with sqlite_session_with_system() as db:
        demo_account, (demo_company_id,) = demo_dataset(db)
        db.add(PortalAccount(id=50, label='Real', is_demo=False, created_at=utcnow()))
        db.add(Company(
            id=700, external_id=700, title='Not a demo branch', source_type=source_type, group_id=1,
            portal_account_id=demo_account.id if of_demo_tenant else 50,
        ))
        add_old_rows(700, 700, source_type)
        add_old_rows(demo_company_id, 701, 'demo')
        db.commit()

        demo_activity.top_up_demo(db, TODAY + timedelta(days=1), window_days=70, visits=(4, 6))

        assert old_row_counts(700) == [1, 1, 1]
        assert db.scalar(select(Company.title).where(Company.id == 700)) == 'Not a demo branch'
        assert old_row_counts(demo_company_id) == [0, 0, 0]


def test_the_top_up_refuses_a_demo_company_that_a_real_account_holds():
    """Catches the top-up rewriting a branch that someone linked to a real tenant."""
    with sqlite_session_with_system() as db:
        _, (company_id,) = demo_dataset(db)
        db.add(PortalAccount(id=50, label='Real', is_demo=False, created_at=utcnow()))
        db.execute(PortalBranch.__table__.update().values(portal_account_id=50))
        db.commit()
        before = all_rows(db)

        with pytest.raises(RuntimeError):
            demo_activity.top_up_demo(db, TODAY + timedelta(days=100), window_days=70)

        db.rollback()
        assert all_rows(db) == before


def test_the_worker_tops_the_demo_up_once_a_branch_day(freeze_now):
    """Catches the idle pass regenerating on every tick, or never again after its first day."""
    with sqlite_session_with_system() as db, patch.object(demo_activity, 'top_up_demo', lambda _db, day: day):
        with patch.object(demo_activity, 'factual_branch_date', lambda: TODAY):
            assert demo_activity.top_up_demo_if_due(db) == TODAY
            assert demo_activity.top_up_demo_if_due(db) is None
        tomorrow = TODAY + timedelta(days=1)
        with patch.object(demo_activity, 'factual_branch_date', lambda: tomorrow):
            assert demo_activity.top_up_demo_if_due(db) == tomorrow


def test_a_demo_that_cannot_be_generated_keeps_its_old_activity():
    """Catches a top-up that deletes the history and commits a branch it then cannot fill."""
    with sqlite_session_with_system() as db:
        real_old_demo(db)
        db.query(Staff).update({Staff.fired: 1})
        db.commit()
        before = all_rows(db)

        with pytest.raises(RuntimeError):
            demo_activity.top_up_demo(db, TODAY, window_days=70)

        db.rollback()
        assert all_rows(db) == before


@pytest.mark.asyncio
async def test_the_screens_of_the_demo_owner_have_figures_for_the_current_month(async_session, freeze_now):
    """Catches generated rows that a screen does not count: a tab or report of the demo would open empty."""
    freeze_now(datetime(2026, 12, 23, 18))
    account_id, company_id = await async_session.run_sync(real_old_demo)
    # Half a year is all these screens read; the whole window makes the reports of this test four times slower.
    await async_session.run_sync(lambda db: demo_activity.top_up_demo(db, TODAY, window_days=190, visits=(4, 6)))
    start, scope = date(2026, 12, 1), {'allowed_company_ids': [company_id], 'force_allowed': True}

    summary = await dashboard_service.fetch_summary(
        async_session, start, TODAY, company_id=company_id, allowed_company_ids=[company_id]
    )
    assert summary['revenue']['total'] > 0
    assert summary['average_check']['source_status'] == 'ready'

    plan_fact = await dashboard_service.fetch_plan_fact(
        async_session, start, TODAY, company_id=company_id, **scope
    )
    by_category = {}
    for row in plan_fact['groups']:
        if row['scope'] == 'staff':
            by_category.setdefault(row['category'], set()).update(
                metric['code'] for metric in row['metrics'] if metric.get('fact') and metric.get('plan')
            )
    groups = {'wax_qty', 'camouflage_qty', 'face_care_qty', 'head_care_qty'}
    assert {'revenue', 'opz_qty', 'extra_services_qty'} | groups <= by_category['barber']
    assert {'clients', 'opz_qty', 'cosmo_qty', 'reviews_qty'} <= by_category['administrator']

    ctx = AccessContext(
        user_id=1, role='owner', portal_account_id=account_id, staff_id=None, is_platform_admin=False,
        full_access=False, company_ids=[company_id], is_demo=True, capabilities=ALL_CAPABILITY_CODES,
    )
    # From August: churn only counts clients whose last visit is ninety days old.
    for report in dashboard_reports.fetch_report_registry(ctx):
        payload = await dashboard_reports.fetch_report_data(
            async_session, report['id'], date(2026, 8, 1), TODAY, allowed_company_ids=[company_id],
        )
        assert any(card['value'] for card in payload['cards']) or any(t['rows'] for t in payload['tables']), report

    monthly = await payment_methods.fetch_yandex_pay_editor(
        async_session, '2026-10', portal_account_id=account_id, **scope
    )
    assert monthly['rows'][0]['value']
    assert await async_session.scalar(select(func.count(ManualPaymentDailyAmount.id)))
    assert await async_session.scalar(select(func.count(ManualPaymentAmount.id)))
    assert await async_session.scalar(select(func.count(SyncSourceState.company_id))) == 2
