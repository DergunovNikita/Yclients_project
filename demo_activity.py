"""Keeps the shared demo tenant alive: a rolling window of invented activity up to today.

`top_up_demo` is the one writer of demo activity (`scripts/seed_demo.py` and the sync worker both call it). It only
touches companies with `source_type='demo'` owned by an `is_demo` account, in one transaction per run.
"""
from __future__ import annotations

import random
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from itertools import count

from sqlalchemy import delete, func, or_, select, true

import clock
from dashboard_filters import factual_branch_date
from dashboard_service import PLAN_SETTINGS_SOURCE
from data_sources import DEMO_SOURCE_TYPE
from models import (
    KPI_HISTORY_START,
    KPI_OPEN_END,
    METHOD_YANDEX_PAY,
    AccountCatalog,
    Appointment,
    Client,
    Comment,
    Company,
    FinancialTransaction,
    GoodCatalog,
    GoodCategoryCatalog,
    GoodTransaction,
    KpiGroup,
    KpiGroupPeriod,
    KpiGroupService,
    ManualFactMetric,
    ManualPaymentAmount,
    ManualPaymentDailyAmount,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    PortalAccount,
    PortalBranch,
    ServiceCatalog,
    Staff,
    StaffPositionMonth,
    StaffSchedule,
    SyncSourceState,
    Transaction,
)
from payment_methods import DAILY_ENTRY_FROM
from plan_config import OPZ_QTY_CODE, REVIEWS_QTY_CODE, MetricCatalog
from plan_values import calculate_plan_settings_metrics, normalize_plan_settings_payload
from report_common import month_end, month_starts
from sync_control import PERSONAL_ACCOUNT_SOURCE, STAFF_SCHEDULE_SOURCE, SyncControlService

# Holds the last branch day the demo was topped up for.
DEMO_TOP_UP_STATE_KEY = 'last_demo_top_up_day'
# Half a year, so that a quarter has the previous one to be compared with.
WINDOW_DAYS = 190

# A catalog cheaper than this was made by the old generator: its activity is replaced as a whole.
_OLD_CATALOG_PRICE = 500
_CLIENT_POOL = 250
_UTC_OFFSET = timedelta(hours=3)

BRANCH_TITLES = ('Барбершоп «Центр»', 'Барбершоп «Север»', 'Барбершоп «Парк»')
# (title, price, KPI group index or None)
SERVICES = (
    ('Мужская стрижка', 2200, None),
    ('Стрижка и борода', 3500, None),
    ('Моделирование бороды', 1600, None),
    ('Детская стрижка', 1500, None),
    ('Удаление волос воском', 1500, 0),
    ('Камуфляж седины', 1900, 1),
    ('Уход за лицом', 1800, 2),
    ('Уход за кожей головы', 1700, 3),
)
# Codes of the groups every tenant got from migration 0064.
GROUPS = (('wax_qty', 'Воск'), ('camouflage_qty', 'Камуфляж'), ('face_care_qty', 'Уход лицо'),
          ('head_care_qty', 'Уход голова'))
GOOD_CATEGORIES = ('Уход за волосами', 'Уход за бородой')
# (title, price, category index)
GOODS = (('Шампунь', 900, 0), ('Бальзам для бороды', 1100, 1), ('Масло для бороды', 1200, 1),
         ('Помада для укладки', 1300, 0), ('Глина для волос', 1400, 0), ('Лосьон после бритья', 800, 1))
STAFF_NAMES = ('Алексей Орлов', 'Мария Белова', 'Иван Громов', 'Павел Ершов', 'Денис Лаптев', 'Роман Зуев',
               'Артём Савин', 'Глеб Носов', 'Илья Руднев', 'Олег Ветров')
CLIENT_NAMES = ('Андрей', 'Борис', 'Виктор', 'Георгий', 'Дмитрий', 'Егор', 'Кирилл', 'Максим', 'Николай', 'Сергей')
LEVELS = ((1, 'Барбер'), (2, 'Топ-барбер'), (3, 'Бренд-барбер'))
ADMIN_POSITION = (4, 'Администратор')
ACCOUNT_TITLES = ('Наличные', 'Банковская карта', 'СБП')


def top_up_demo_if_due(db) -> int | None:
    """The worker's daily housekeeping: top the demo up once per branch day. Returns None when skipped.

    The attempt is recorded first, as for the retention sweeps: a failing top-up waits for the next day.
    """
    control = SyncControlService()
    today = factual_branch_date()
    if control.get_state_values(db, [DEMO_TOP_UP_STATE_KEY])[DEMO_TOP_UP_STATE_KEY] == today.isoformat():
        return None
    control.set_state(db, DEMO_TOP_UP_STATE_KEY, today.isoformat())
    return top_up_demo(db, today)


def top_up_demo(db, today: date | None = None, *, window_days: int = WINDOW_DAYS,
                visits: tuple[int, int] = (10, 16)) -> int:
    """Trim the demo's activity to the window and generate the missing days up to `today`, then commit.

    Returns:
        The number of branch days generated (0: already up to date, or there is no demo).

    Raises:
        RuntimeError: a demo company also belongs to another tenant, or a branch cannot be generated (no barbers).
            Nothing is committed; the caller rolls back.
    """
    today = today or factual_branch_date()
    companies = _demo_companies(db)
    if not companies:
        return 0
    ids = _Ids(db)
    window_start = today - timedelta(days=window_days - 1)
    generated = 0
    for number, company in enumerate(companies):
        upgraded = _upgrade_catalog(db, company, number)
        _complete_catalog(db, company.id)
        _trim(db, company.id, None if upgraded else window_start)
        generated += _generate_branch(db, ids, company, window_start, today, visits)
        _ensure_groups(db, company)
        _ensure_plans(db, company, today)
        _ensure_monthly_payments(db, company.id, window_start, today)
        for source in (PERSONAL_ACCOUNT_SOURCE, STAFF_SCHEDULE_SOURCE):
            db.merge(SyncSourceState(
                company_id=company.id, source=source,
                period_start=window_start - timedelta(days=1), period_end=today,
            ))
    db.commit()
    if generated:
        print(f'✓ Demo topped up to {today}: {generated} branch day(s)')
    return generated


def _demo_companies(db) -> list[Company]:
    companies = list(db.scalars(
        select(Company)
        .join(PortalAccount, PortalAccount.id == Company.portal_account_id)
        .where(PortalAccount.is_demo.is_(True), Company.source_type == DEMO_SOURCE_TYPE)
        .order_by(Company.id.desc())
    ))
    foreign = db.scalar(
        select(PortalBranch.company_id)
        .join(PortalAccount, PortalAccount.id == PortalBranch.portal_account_id)
        .where(
            PortalBranch.company_id.in_([company.id for company in companies]),
            PortalAccount.is_demo.is_not(True),
        )
        .limit(1)
    )
    if foreign is not None:
        raise RuntimeError(f'Demo company {foreign} belongs to a non-demo account')
    return companies


def _negative_keys(db, column):
    """Demo rows take negative keys, continuing downwards: real ids are positive."""
    return count(min(db.scalar(select(func.min(column))) or 0, 0) - 1, -1)


class _Ids:
    def __init__(self, db):
        self._counters = {
            model: _negative_keys(db, model.id)
            for model in (Appointment, Transaction, FinancialTransaction, GoodTransaction, Comment, StaffSchedule,
                          Client)
        }

    def __call__(self, model) -> int:
        return next(self._counters[model])


def _next_external(db, model, company_id: int):
    top = db.scalar(select(func.max(model.external_id)).where(
        model.company_id == company_id, model.source_type == DEMO_SOURCE_TYPE
    ))
    return count((top or 0) + 1)


def _upgrade_catalog(db, company: Company, number: int) -> bool:
    """Rename and reprice the catalog of an old-style demo branch and complete its staff. True when it did."""
    services = list(db.scalars(
        select(ServiceCatalog).where(ServiceCatalog.company_id == company.id)
        .order_by(ServiceCatalog.service_id.desc())
    ))
    if services and all((service.price_min or 0) >= _OLD_CATALOG_PRICE for service in services):
        return False
    company.title = BRANCH_TITLES[number % len(BRANCH_TITLES)]
    company.timezone = company.timezone or 'Europe/Moscow'
    for index, service in enumerate(services):
        service.title, price, _ = SERVICES[index % len(SERVICES)]
        service.price_min = float(price)
        service.category_title = 'Уход' if SERVICES[index % len(SERVICES)][2] is not None else 'Стрижки и борода'
    for index, good in enumerate(db.scalars(
        select(GoodCatalog).where(GoodCatalog.company_id == company.id).order_by(GoodCatalog.good_id.desc())
    )):
        title, price, _ = GOODS[index % len(GOODS)]
        good.title = f'{title} {index // len(GOODS) + 1}'
        good.cost, good.actual_cost, good.unit_short_title = float(price), round(price * 0.55), 'шт'
    for index, account in enumerate(db.scalars(
        select(AccountCatalog).where(AccountCatalog.company_id == company.id)
        .order_by(AccountCatalog.account_id.desc())
    )):
        account.title = ACCOUNT_TITLES[index % len(ACCOUNT_TITLES)]
    staff = _demo_staff(db, company.id)
    admins = 2 if len(staff) >= 4 else int(len(staff) >= 2)
    for index, member in enumerate(staff):
        member.name = STAFF_NAMES[(index + number * 3) % len(STAFF_NAMES)]
        member.position_id, member.position = ADMIN_POSITION if index < admins else LEVELS[index % len(LEVELS)]
        member.specialization = member.position
        member.user_id = member.user_id or 900_000_000 - member.id
    db.flush()
    return True


def _complete_catalog(db, company_id: int) -> None:
    """Add the catalogs a branch has none of: the generator that made the first demo wrote no accounts or goods."""
    now = clock.utcnow()

    def missing(model) -> bool:
        return db.scalar(select(model.company_id).where(model.company_id == company_id).limit(1)) is None

    if missing(ServiceCatalog):
        for key, (title, price, group) in zip(_negative_keys(db, ServiceCatalog.service_id), SERVICES):
            db.add(ServiceCatalog(
                company_id=company_id, service_id=key, title=title, price_min=float(price), duration=3600,
                category_title='Уход' if group is not None else 'Стрижки и борода', updated_at=now,
            ))
    if missing(AccountCatalog):
        # Type 0 is cash, 1 cashless: Yandex Pay is a share of the cashless takings.
        for key, title, kind in zip(_negative_keys(db, AccountCatalog.account_id), ACCOUNT_TITLES, (0, 1, 1)):
            db.add(AccountCatalog(company_id=company_id, account_id=key, title=title, type=kind, updated_at=now))
    if missing(GoodCategoryCatalog):
        for key, title in zip(_negative_keys(db, GoodCategoryCatalog.category_id), GOOD_CATEGORIES):
            db.add(GoodCategoryCatalog(company_id=company_id, category_id=key, title=title, updated_at=now))
        db.flush()
    if missing(GoodCatalog):
        categories = list(db.scalars(
            select(GoodCategoryCatalog.category_id).where(GoodCategoryCatalog.company_id == company_id)
            .order_by(GoodCategoryCatalog.category_id.desc())
        ))
        for key, (title, price, category) in zip(_negative_keys(db, GoodCatalog.good_id), GOODS):
            db.add(GoodCatalog(
                company_id=company_id, good_id=key, title=title, cost=float(price), actual_cost=round(price * 0.55),
                unit_short_title='шт', category_id=categories[category % len(categories)], updated_at=now,
            ))
    db.flush()


def _demo_staff(db, company_id: int) -> list[Staff]:
    return list(db.scalars(
        select(Staff)
        .where(Staff.company_id == company_id, Staff.source_type == DEMO_SOURCE_TYPE, Staff.fired == 0)
        .order_by(Staff.id.desc())
    ))


def _trim(db, company_id: int, before: date | None) -> None:
    """Delete the branch's activity before `before` (all of it when None), undated goods rows always."""

    def old(column):
        if before is None:
            return true()
        return column < (datetime.combine(before, time.min) if column.type.python_type is datetime else before)

    demo = DEMO_SOURCE_TYPE
    old_visits = select(Appointment.id).where(
        Appointment.company_id == company_id, Appointment.source_type == demo, old(Appointment.date)
    )
    statements = [
        delete(Transaction).where(Transaction.company_id == company_id, Transaction.appointment_id.in_(old_visits)),
        delete(Appointment).where(
            Appointment.company_id == company_id, Appointment.source_type == demo, old(Appointment.date)
        ),
        delete(FinancialTransaction).where(
            FinancialTransaction.company_id == company_id, FinancialTransaction.source_type == demo,
            old(FinancialTransaction.date),
        ),
        delete(GoodTransaction).where(
            GoodTransaction.company_id == company_id, GoodTransaction.source_type == demo,
            or_(GoodTransaction.date.is_(None), old(GoodTransaction.date)),
        ),
        delete(Comment).where(Comment.company_id == company_id, Comment.source_type == demo, old(Comment.date)),
        delete(StaffSchedule).where(StaffSchedule.company_id == company_id, old(StaffSchedule.date)),
        delete(ManualPaymentDailyAmount).where(
            ManualPaymentDailyAmount.company_id == company_id, old(ManualPaymentDailyAmount.day)
        ),
    ]
    for model in (ManualFactMetric, ManualPaymentAmount, PlanMetric, PlanBranchSetting, PlanStaffInput,
                  PlanBranchGroupSetting):
        statements.append(delete(model).where(model.company_id == company_id, old(model.period_end)))
    # The level of a month is the latest one at or before it, so the window's own month stays.
    month = before.replace(day=1) if before else None
    statements.append(delete(StaffPositionMonth).where(
        StaffPositionMonth.company_id == company_id,
        *([StaffPositionMonth.month < month] if month else []),
    ))
    for statement in statements:
        db.execute(statement.execution_options(synchronize_session=False))


def _generate_branch(db, ids: _Ids, company: Company, window_start: date, today: date,
                     visits: tuple[int, int]) -> int:
    # Schedules, unlike visits (bookings lie ahead), end exactly on the last generated day.
    last = db.scalar(select(func.max(StaffSchedule.date)).where(StaffSchedule.company_id == company.id))
    day = window_start if last is None else max(window_start, last + timedelta(days=1))
    if day > today:
        return 0

    staff = _demo_staff(db, company.id)
    admins = [member for member in staff if member.position == ADMIN_POSITION[1]]
    barbers = [member for member in staff if member not in admins]
    services = list(db.scalars(select(ServiceCatalog).where(ServiceCatalog.company_id == company.id)
                               .order_by(ServiceCatalog.service_id.desc())))
    goods = list(db.scalars(select(GoodCatalog).where(GoodCatalog.company_id == company.id)
                            .order_by(GoodCatalog.good_id.desc())))
    accounts = list(db.scalars(select(AccountCatalog).where(AccountCatalog.company_id == company.id)
                               .order_by(AccountCatalog.account_id.desc())))
    if not barbers:
        # The old activity is already deleted in this transaction: committing would leave the demo empty for good.
        raise RuntimeError(f'Demo company {company.id} has no barber to generate visits for')
    clients = list(db.scalars(
        select(Client.id).where(Client.company_id == company.id, Client.source_type == DEMO_SOURCE_TYPE)
        .order_by(Client.external_id)
    ))
    booked = defaultdict(list)
    for appointment in db.scalars(select(Appointment).where(
        Appointment.company_id == company.id, Appointment.source_type == DEMO_SOURCE_TYPE,
        Appointment.date >= day, Appointment.attendance == 0,
    ).order_by(Appointment.external_id)):
        booked[appointment.date].append(appointment)
    external = {model: _next_external(db, model, company.id)
                for model in (Appointment, FinancialTransaction, GoodTransaction, Comment, Client)}

    generated = 0
    while day <= today:
        _generate_day(db, ids, external, company.id, day, barbers, admins, services, goods, accounts, clients,
                      booked, visits)
        day += timedelta(days=1)
        generated += 1
    return generated


def _generate_day(db, ids, external, company_id, day, barbers, admins, services, goods, accounts, clients, booked,
                  visits) -> None:
    rng = random.Random(f'{company_id}:{day.isoformat()}')
    now = clock.utcnow()
    demo = DEMO_SOURCE_TYPE
    ordinal = day.toordinal()
    # Barbers work four days of six, administrators two days on and two off.
    working = [member for index, member in enumerate(barbers) if (ordinal + index) % 6 < 4] or barbers
    on_duty = [admins[(ordinal // 2) % len(admins)]] if admins else []
    for member in (*working, *on_duty):
        db.add(StaffSchedule(id=ids(StaffSchedule), staff_id=member.id, date=day, slot_from=time(10),
                             slot_to=time(22), company_id=company_id))
    for member in (*barbers, *admins):
        db.merge(StaffPositionMonth(staff_id=member.id, month=day.replace(day=1), company_id=company_id,
                                    position_id=member.position_id, position_title=member.position, updated_at=now))

    def moment(hour: int, minute: int) -> datetime:
        return datetime.combine(day, time(hour, minute)) - _UTC_OFFSET

    def creator() -> int:
        # 0 is a client booking online.
        return on_duty[0].user_id if on_duty and rng.random() < 0.75 else 0

    def new_client() -> int:
        client_id = ids(Client)
        number = next(external[Client])
        db.add(Client(id=client_id, external_id=number, source_type=demo, company_id=company_id,
                      name=f'{rng.choice(CLIENT_NAMES)} {number}', visits_count=1, last_visit_date=day))
        clients.append(client_id)
        return client_id

    todays = booked.pop(day, [])
    busy = {appointment.client_id for appointment in todays}
    for _ in range(max(rng.randint(*visits) - len(todays), 1)):
        returning = [client for client in clients[-_CLIENT_POOL:] if client not in busy]
        client_id = new_client() if not returning or rng.random() < 0.15 else rng.choice(returning)
        busy.add(client_id)
        at = moment(rng.randint(10, 20), rng.choice((0, 30)))
        appointment = Appointment(
            id=ids(Appointment), external_id=next(external[Appointment]), source_type=demo, company_id=company_id,
            staff_id=rng.choice(working).id, client_id=client_id, created_user_id=creator(), date=day, datetime=at,
            create_date=at - timedelta(days=rng.randint(1, 10)), seance_length=3600, attendance=0,
        )
        db.add(appointment)
        todays.append(appointment)

    for appointment in todays:
        appointment.attendance = rng.choices((1, -1), weights=(91, 9))[0]
    # The visits must be in the database before the lines that refer to them.
    db.flush()

    cashless = 0.0

    def pay(appointment, account, amount, seller_id, sold_item_id, sold_item_type):
        nonlocal cashless
        if account.type == 1:
            cashless += amount
        number = next(external[FinancialTransaction])
        db.add(FinancialTransaction(
            id=ids(FinancialTransaction), external_id=number, source_type=demo,
            date=appointment.datetime + timedelta(hours=1), amount=amount, account_id=account.account_id,
            client_id=appointment.client_id, master_id=seller_id, record_id=appointment.external_id,
            visit_id=appointment.external_id, sold_item_id=sold_item_id, sold_item_type=sold_item_type,
            company_id=company_id,
        ))

    main, extras = services[:4], services[4:]
    for appointment in todays:
        if appointment.attendance != 1:
            continue
        account = rng.choices(accounts, weights=(30, 50, 20)[:len(accounts)] + (1,) * max(len(accounts) - 3, 0))[0]
        lines = [rng.choice(main or services)]
        if extras and rng.random() < 0.3:
            lines.append(rng.choice(extras))
        for service in lines:
            price = float(service.price_min + rng.choice((0, 0, 100, 300)))
            db.add(Transaction(
                id=ids(Transaction), appointment_id=appointment.id, service_id=service.service_id,
                service_title=service.title, cost=price, first_cost=price, amount=1, company_id=company_id,
            ))
            pay(appointment, account, price, appointment.staff_id, service.service_id, 'service')
        if goods and rng.random() < 0.2:
            good = rng.choice(goods)
            total = float(good.cost)
            seller_id = on_duty[0].id if on_duty and rng.random() < 0.6 else appointment.staff_id
            number = next(external[GoodTransaction])
            db.add(GoodTransaction(
                id=ids(GoodTransaction), external_id=number, source_type=demo, document_id=appointment.id,
                date=appointment.datetime + timedelta(hours=1), type_id=1, good_id=good.good_id,
                good_title=good.title, storage_id=1, amount=-1.0, cost_per_unit=total, cost=total, discount=0,
                master_id=seller_id, client_id=appointment.client_id, company_id=company_id,
            ))
            pay(appointment, account, total, seller_id, number, 'goods_transaction')
        if rng.random() < 0.15:
            db.add(Comment(
                id=ids(Comment), external_id=next(external[Comment]), source_type=demo, type='review',
                master_id=appointment.staff_id, date=appointment.datetime + timedelta(hours=2),
                rating=rng.choices((5, 4, 3, 2), weights=(70, 20, 7, 3))[0],
                text=rng.choice(('Отличная стрижка', 'Всё понравилось', 'Пришлось немного подождать', '')),
                user_id=appointment.client_id, record_id=appointment.id, company_id=company_id,
            ))
        # Booked again before leaving: what OPZ counts.
        if rng.random() < 0.3:
            later = day + timedelta(days=rng.randint(10, 35))
            at = datetime.combine(later, appointment.datetime.time())
            booking = Appointment(
                id=ids(Appointment), external_id=next(external[Appointment]), source_type=demo,
                company_id=company_id, staff_id=appointment.staff_id, client_id=appointment.client_id,
                created_user_id=creator(), date=later, datetime=at,
                create_date=appointment.datetime + timedelta(hours=1), seance_length=3600, attendance=0,
            )
            db.add(booking)
            booked[later].append(booking)

    for member in on_duty:
        for code, value in ((REVIEWS_QTY_CODE, rng.randint(0, 2)), (OPZ_QTY_CODE, int(rng.random() < 0.3))):
            if value:
                db.add(ManualFactMetric(period_start=day, period_end=day, company_id=company_id, staff_id=member.id,
                                        metric_code=code, value=value, updated_at=now))
        if day >= DAILY_ENTRY_FROM and cashless:
            db.add(ManualPaymentDailyAmount(
                day=day, company_id=company_id, staff_id=member.id, method_code=METHOD_YANDEX_PAY,
                amount=round(cashless * rng.uniform(0.08, 0.2), -1), updated_at=now,
            ))
    db.flush()


def _ensure_groups(db, company: Company) -> None:
    """Put the extra services of the branch into the demo tenant's KPI groups, creating the groups if it has none."""
    now = clock.utcnow()
    tenant_id = company.portal_account_id
    by_tenant = select(KpiGroup).where(KpiGroup.portal_account_id == tenant_id).order_by(KpiGroup.sort_order,
                                                                                         KpiGroup.id)
    groups = list(db.scalars(by_tenant))
    if not groups:
        for order, (code, title) in enumerate(GROUPS, start=1):
            db.add(KpiGroup(
                portal_account_id=tenant_id, code=code, title=title, counts_as_extra=True, is_active=True,
                sort_order=order, created_at=now, updated_at=now,
                periods=[KpiGroupPeriod(valid_from=KPI_HISTORY_START, valid_to=KPI_OPEN_END, counts_as_extra=True,
                                        is_active=True)],
            ))
        db.flush()
        groups = list(db.scalars(by_tenant))
    groups = [group for group in groups if group.is_active]
    if not groups:
        return
    # A stretch without a group is what the history migration gave every service: that is not an assignment.
    assigned = set(db.scalars(select(KpiGroupService.service_id).where(
        KpiGroupService.company_id == company.id, KpiGroupService.group_id.is_not(None)
    )))
    titles = {title: index for title, _, index in SERVICES if index is not None}
    for service in db.scalars(select(ServiceCatalog).where(ServiceCatalog.company_id == company.id)):
        if service.service_id in assigned or service.title not in titles:
            continue
        group = groups[titles[service.title] % len(groups)]
        db.execute(delete(KpiGroupService).where(
            KpiGroupService.company_id == company.id, KpiGroupService.service_id == service.service_id
        ).execution_options(synchronize_session='fetch'))
        # One stretch per period of the group, so no membership straddles a boundary of its life.
        for period in db.scalars(select(KpiGroupPeriod).where(KpiGroupPeriod.group_id == group.id)):
            db.add(KpiGroupService(
                company_id=company.id, service_id=service.service_id, valid_from=period.valid_from,
                valid_to=period.valid_to, group_id=group.id, group_period_from=period.valid_from, updated_at=now,
            ))
    db.flush()


def _ensure_plans(db, company: Company, today: date) -> None:
    """Plans of the current and the previous month, computed the way the plan editor computes a save."""
    now = clock.utcnow()
    groups = list(db.scalars(
        select(KpiGroup)
        .where(KpiGroup.portal_account_id == company.portal_account_id, KpiGroup.is_active.is_(True))
        .order_by(KpiGroup.sort_order, KpiGroup.id)
    ))
    staff = _demo_staff(db, company.id)
    for month in (today.replace(day=1), (today.replace(day=1) - timedelta(days=1)).replace(day=1)):
        if db.scalar(select(PlanBranchSetting.id).where(
            PlanBranchSetting.company_id == company.id, PlanBranchSetting.period_start == month
        ).limit(1)) is not None:
            continue
        rng = random.Random(f'plan:{company.id}:{month.isoformat()}')
        staff_rows = [
            {'company_id': company.id, 'staff_id': member.id, 'staff_category': 'administrator',
             'clients': rng.randint(180, 220), 'reviews_qty': 20, 'cosmo_qty': 40, 'extra_services_pct': 30}
            if member.position == ADMIN_POSITION[1] else
            {'company_id': company.id, 'staff_id': member.id, 'staff_category': 'barber',
             'clients': rng.randint(50, 70), 'avg_check_total': rng.choice((2600, 2800, 3000))}
            for member in staff
        ]
        branch = {'company_id': company.id, 'cosmo_pct': 20, 'opz_pct': 35, 'cosmo_price': 1100,
                  'group_pcts': {str(group.id): 10 for group in groups}}
        period_start, period_end, branches, inputs = normalize_plan_settings_payload(
            f'{month:%Y-%m}', [branch], staff_rows
        )
        pcts = branches[0].pop('group_pcts')
        branch_metrics, staff_metrics = calculate_plan_settings_metrics(
            [{**branches[0], 'group_pcts': {group.code: pcts[group.id] for group in groups}}],
            inputs,
            MetricCatalog([(group.code, group.title, group.counts_as_extra) for group in groups]),
        )
        period = {'period_start': period_start, 'period_end': period_end, 'company_id': company.id}
        db.add(PlanBranchSetting(
            **period, updated_at=now,
            **{field: branches[0][field] for field in ('cosmo_pct', 'opz_pct', 'cosmo_price')},
        ))
        db.add_all(PlanBranchGroupSetting(**period, group_id=group_id, pct=pct, updated_at=now)
                   for group_id, pct in pcts.items())
        category = {}
        for row in inputs:
            category[row['staff_id']] = row['staff_category']
            db.add(PlanStaffInput(**{**row, **period}, updated_at=now))
        for staff_id, values in [(None, branch_metrics.get(company.id, {})), *staff_metrics.items()]:
            db.add_all(PlanMetric(**period, staff_id=staff_id, staff_category=category.get(staff_id),
                                  metric_code=code, value=value, source=PLAN_SETTINGS_SOURCE, updated_at=now)
                       for code, value in values.items())
    db.flush()


def _ensure_monthly_payments(db, company_id: int, window_start: date, today: date) -> None:
    """Yandex Pay of finished months before the daily entry began: one total per branch and month."""
    for month in month_starts(window_start, today):
        end = month_end(month)
        if month >= DAILY_ENTRY_FROM or end >= today or db.scalar(select(ManualPaymentAmount.id).where(
            ManualPaymentAmount.company_id == company_id, ManualPaymentAmount.period_start == month
        )) is not None:
            continue
        cashless = db.scalar(
            select(func.sum(FinancialTransaction.amount))
            .join(AccountCatalog, (AccountCatalog.company_id == FinancialTransaction.company_id)
                  & (AccountCatalog.account_id == FinancialTransaction.account_id))
            .where(
                FinancialTransaction.company_id == company_id, AccountCatalog.type == 1,
                FinancialTransaction.date >= datetime.combine(month, time.min),
                FinancialTransaction.date < datetime.combine(end + timedelta(days=1), time.min),
            )
        )
        if cashless:
            db.add(ManualPaymentAmount(
                period_start=month, period_end=end, company_id=company_id, method_code=METHOD_YANDEX_PAY,
                amount=round(cashless * 0.14, -1), data_through=end, updated_at=clock.utcnow(),
            ))
