"""Keeps the shared demo tenant alive: a rolling window of invented activity up to today.

`top_up_demo` is the one writer of demo activity (`scripts/seed_demo.py` and the sync worker both call it). It only
touches companies with `source_type='demo'` owned by an `is_demo` account, in one transaction per run.
"""
from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import count
from statistics import fmean

from sqlalchemy import delete, func, or_, select, true

import clock
from client_statuses import REGULAR_MIN_VISITS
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
# A year and a half. The client reports count a regular's visit only with the three before it and the ninety days
# after it in the history, so the first months of the window read thin there and the last year reads right.
WINDOW_DAYS = 550

# How the clients of the demo live (`_Crowd`). The numbers are set so that the client reports show what a real
# network of barbershops shows: see «Демо-тенант: кто приходит» in docs/sync-and-infra.md.
# The chance to come again after the first visit, after the second or third, and after a regular's.
_BACK_AFTER = (0.30, 0.63, 0.945)
# The usual days between the visits of a branch's clients, by the branch's number. One break in five is a long one,
# so the reports' «цикл стрижки» comes out three or four days longer.
_CYCLE_DAYS = (31, 26, 34)
# How far apart the clients' own paces lie, and the visits of one client: the sigmas of a log-normal.
_PACE_SPREAD = 0.30
_GAP_SPREAD = 0.38
# A break several times the client's own, and the limits of any break in days.
_LONG_BREAK = 0.2
_LONG_BREAK_TIMES = (2.0, 5.0)
_SHORTEST_BREAK = 7
_LONGEST_BREAK = 365
# The chance that a client stays with their master, by the master's place in the branch: what makes the masters
# differ in the reports.
_HOLDS = (0.92, 0.80, 0.66, 0.86, 0.48, 0.74)
# Of those who are not coming again, the share with one more appointment they do not turn up for.
_EMPTY_CHAIR = 0.38
# A client with a next visit within so many days books it before leaving with this chance: what OPZ counts.
_BOOKS_AHEAD_DAYS = 60
_REBOOK = 0.5
# A new branch opens with the clients it would have after this many days of the same life.
_WARM_UP_DAYS = 6 * 365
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

    A branch whose history does not fill the window is generated whole again, its clients too (`_generate_branch`).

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
    for company in companies:
        _complete_catalog(db, company.id)
        _trim(db, company.id, window_start)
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


def negative_keys(db, column):
    """Demo rows take negative keys, continuing downwards: real ids are positive."""
    return count(min(db.scalar(select(func.min(column))) or 0, 0) - 1, -1)


class _Ids:
    def __init__(self, db):
        self._counters = {
            model: negative_keys(db, model.id)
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


def demo_roster(branch_number: int, size: int) -> list[tuple[str, int, str]]:
    """Name, position id and position of each of a demo branch's `size` people; the administrators come first.

    `scripts/seed_demo.py` creates the staff from it, so a new demo is staffed the way the generator expects: at
    least one barber, and administrators once the branch is big enough to have any.
    """
    admins = 2 if size >= 4 else int(size >= 2)
    return [
        (STAFF_NAMES[(index + branch_number * 3) % len(STAFF_NAMES)],
         *(ADMIN_POSITION if index < admins else LEVELS[index % len(LEVELS)]))
        for index in range(size)
    ]


def _complete_catalog(db, company_id: int) -> None:
    """Add the catalogs a branch has none of: `scripts/seed_demo.py` creates a branch and its staff, nothing else."""
    now = clock.utcnow()

    def missing(model) -> bool:
        return db.scalar(select(model.company_id).where(model.company_id == company_id).limit(1)) is None

    if missing(ServiceCatalog):
        for key, (title, price, group) in zip(negative_keys(db, ServiceCatalog.service_id), SERVICES):
            db.add(ServiceCatalog(
                company_id=company_id, service_id=key, title=title, price_min=float(price), duration=3600,
                category_title='Уход' if group is not None else 'Стрижки и борода', updated_at=now,
            ))
    if missing(AccountCatalog):
        # Type 0 is cash, 1 cashless: Yandex Pay is a share of the cashless takings.
        for key, title, kind in zip(negative_keys(db, AccountCatalog.account_id), ACCOUNT_TITLES, (0, 1, 1)):
            db.add(AccountCatalog(company_id=company_id, account_id=key, title=title, type=kind, updated_at=now))
    if missing(GoodCategoryCatalog):
        for key, title in zip(negative_keys(db, GoodCategoryCatalog.category_id), GOOD_CATEGORIES):
            db.add(GoodCategoryCatalog(company_id=company_id, category_id=key, title=title, updated_at=now))
        db.flush()
    if missing(GoodCatalog):
        categories = list(db.scalars(
            select(GoodCategoryCatalog.category_id).where(GoodCategoryCatalog.company_id == company_id)
            .order_by(GoodCategoryCatalog.category_id.desc())
        ))
        for key, (title, price, category) in zip(negative_keys(db, GoodCatalog.good_id), GOODS):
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


def _activity(company_id: int, old) -> list:
    """Deletes of what a branch's days are made of, for the rows whose day column `old` picks."""
    demo = DEMO_SOURCE_TYPE
    old_visits = select(Appointment.id).where(
        Appointment.company_id == company_id, Appointment.source_type == demo, old(Appointment.date)
    )
    return [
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
        *(delete(model).where(model.company_id == company_id, old(model.period_end))
          for model in (ManualFactMetric, ManualPaymentAmount)),
    ]


def _run(db, statements) -> None:
    for statement in statements:
        db.execute(statement.execution_options(synchronize_session=False))


def _gone_before(day: date) -> date:
    """Whoever came last before it is not expected on `day` or later: the longest break, plus days a master is off."""
    return day - timedelta(days=_LONGEST_BREAK + 7)


def _trim(db, company_id: int, before: date) -> None:
    """Delete the branch's activity before `before`, undated goods rows always, and the clients who are gone."""

    def old(column):
        return column < (datetime.combine(before, time.min) if column.type.python_type is datetime else before)

    _run(db, [
        *_activity(company_id, old),
        *(delete(model).where(model.company_id == company_id, old(model.period_end))
          for model in (PlanMetric, PlanBranchSetting, PlanStaffInput, PlanBranchGroupSetting)),
        # The level of a month is the latest one at or before it, so the window's own month stays.
        delete(StaffPositionMonth).where(
            StaffPositionMonth.company_id == company_id, StaffPositionMonth.month < before.replace(day=1),
        ),
        # New clients come every day: without this the cards of those who left would pile up for good.
        delete(Client).where(
            Client.company_id == company_id, Client.source_type == DEMO_SOURCE_TYPE,
            Client.last_visit_date < _gone_before(before),
        ),
    ])


def _forget(db, company_id: int) -> None:
    """Delete every day of the branch and its clients. The plans stay: nobody's visits decide them."""
    _run(db, [
        *_activity(company_id, lambda column: true()),
        delete(Client).where(Client.company_id == company_id, Client.source_type == DEMO_SOURCE_TYPE),
    ])


def _at_work(barbers: int, day: date) -> list[int]:
    """The places in the branch's list of the barbers who work on `day`: four days of six each."""
    return [place for place in range(barbers) if (day.toordinal() + place) % 6 < 4] or list(range(barbers))


@dataclass
class _Card:
    """What the generator keeps of a client between visits: the counters of their card and whose client they are."""

    number: int
    visits: int = 0
    last_day: date | None = None
    # The place of the master they sit with; before the second visit, of the one they would choose.
    master: int = 0
    # The card's row; none while the days before the branch's history are lived through (`_Crowd.settle`).
    client: Client | None = None


class _Crowd:
    """Who comes to a demo branch and when.

    A client has a pace of their own and a master they may leave. After every visit it is drawn whether they come
    again, in how many days and to whom. All of it is drawn from the client's number and the count of their
    visits, so a top-up finds for a client the same next visit the run before it found, and none of it is stored:
    `Client.visits_count` and `Client.last_visit_date` are the whole state.
    """

    def __init__(self, company: Company, barbers: int):
        self._key = company.id
        number = (company.external_id or 1) - 1
        self._cycle = _CYCLE_DAYS[number % len(_CYCLE_DAYS)]
        self._holds = [_HOLDS[(place + number) % len(_HOLDS)] for place in range(barbers)]
        # Whoever leaves a master lands where a chair is free, and chairs are free with the masters people leave:
        # with an even choice the masters who hold their clients would end up with the whole branch.
        self._free = [1 - hold for hold in self._holds]
        # Day -> (card, place of the master, whether the client turns up).
        self._expected: dict[date, list[tuple[_Card, int, bool]]] = defaultdict(list)

    def _own(self, number: int) -> tuple[float, int]:
        """The client's pace against the branch's, and the master they would choose on the first day."""
        rng = random.Random(f'{self._key}:client:{number}')
        return rng.lognormvariate(0, _PACE_SPREAD), rng.randrange(len(self._holds))

    def _after(self, number: int, visits: int, master: int) -> tuple[random.Random, int]:
        """The draws that follow the client's `visits`-th visit; the first of them is the master of the next one."""
        rng = random.Random(f'{self._key}:client:{number}:{visits}')
        if rng.random() >= self._holds[master]:
            master = rng.choices(range(len(self._holds)), weights=self._free)[0]
        return rng, master

    def known(self, client: Client) -> None:
        """Take in a client of an earlier run with the visit that follows; the master is drawn again visit by visit."""
        number = client.external_id
        master = self._own(number)[1]
        for earlier in range(1, client.visits_count):
            master = self._after(number, earlier, master)[1]
        self._expect(_Card(number, client.visits_count, client.last_visit_date, master, client))

    def _expect(self, card: _Card) -> tuple[date, int] | None:
        """File the client under the day of their next appointment; returns it with the master, if there is one."""
        rng, master = self._after(card.number, card.visits, card.master)
        chance = _BACK_AFTER[0 if card.visits == 1 else 1 if card.visits < REGULAR_MIN_VISITS else 2]
        if card.visits == 1:
            # A newcomer is kept by the master, not by the branch: the report on newcomers tells the masters apart.
            chance *= self._holds[card.master] / fmean(self._holds)
        comes = rng.random() < chance
        if not comes and rng.random() >= _EMPTY_CHAIR:
            return None
        days = self._cycle * self._own(card.number)[0] * rng.lognormvariate(0, _GAP_SPREAD)
        if rng.random() < _LONG_BREAK:
            days *= rng.uniform(*_LONG_BREAK_TIMES)
        day = card.last_day + timedelta(days=min(max(round(days), _SHORTEST_BREAK), _LONGEST_BREAK))
        while master not in _at_work(len(self._holds), day):
            day += timedelta(days=1)
        self._expected[day].append((card, master, comes))
        return day, master

    def arrivals(
        self, day: date, rng: random.Random, visits: tuple[int, int], numbers
    ) -> list[tuple[_Card, int, bool]]:
        """Everybody with an appointment on `day`: those whose day has come, and newcomers up to the day's number.

        A newcomer sits with the master they would choose if that one works today, with anybody at work if not.
        """
        # By number, so that a day reads the same whether its clients were filed by this run or taken in by it.
        due = sorted(self._expected.pop(day, []), key=lambda expected: expected[0].number)
        at_work = _at_work(len(self._holds), day)
        for _ in range(max(rng.randint(*visits) - len(due), 0)):
            number = next(numbers)
            card = _Card(number, master=self._own(number)[1])
            due.append((card, card.master if card.master in at_work else rng.choice(at_work), True))
        return due

    def came(self, card: _Card, master: int, day: date) -> tuple[date, int] | None:
        """Count a visit; returns the day and the master of the client's next appointment, if there is one."""
        if card.visits:
            card.master = master
        card.visits += 1
        card.last_day = day
        return self._expect(card)

    def settle(self, first_day: date, visits: tuple[int, int], numbers) -> list[_Card]:
        """Live through the days before `first_day` without writing them; returns the clients still expected.

        A branch that opens with nobody would be all newcomers for its first months and grow a base for years.
        """
        day = first_day - timedelta(days=_WARM_UP_DAYS)
        while day < first_day:
            rng = random.Random(f'{self._key}:{day.isoformat()}')
            for card, master, comes in self.arrivals(day, rng, visits, numbers):
                if comes:
                    self.came(card, master, day)
            day += timedelta(days=1)
        return [card for expected in self._expected.values() for card, _, _ in expected]


def _generate_branch(db, ids: _Ids, company: Company, window_start: date, today: date,
                     visits: tuple[int, int]) -> int:
    # Schedules, unlike visits (bookings lie ahead), begin and end exactly on the first and last generated day.
    first, last = db.execute(
        select(func.min(StaffSchedule.date), func.max(StaffSchedule.date))
        .where(StaffSchedule.company_id == company.id)
    ).one()
    # Who comes on a day follows from who came before it, so days are only added to a history that fills the
    # window. One that begins later (a new branch, a window made longer, a demo left alone for longer than its
    # window) is generated whole again.
    anew = first != window_start
    day = window_start if anew else last + timedelta(days=1)
    if day > today:
        return 0

    staff = _demo_staff(db, company.id)
    admins = [member for member in staff if member.position == ADMIN_POSITION[1]]
    barbers = [member for member in staff if member not in admins]
    if not barbers:
        # The old activity is already deleted in this transaction: committing would leave the demo empty for good.
        raise RuntimeError(f'Demo company {company.id} has no barber to generate visits for')
    if anew:
        _forget(db, company.id)
    services = list(db.scalars(select(ServiceCatalog).where(ServiceCatalog.company_id == company.id)
                               .order_by(ServiceCatalog.service_id.desc())))
    goods = list(db.scalars(select(GoodCatalog).where(GoodCatalog.company_id == company.id)
                            .order_by(GoodCatalog.good_id.desc())))
    accounts = list(db.scalars(select(AccountCatalog).where(AccountCatalog.company_id == company.id)
                               .order_by(AccountCatalog.account_id.desc())))
    booked = defaultdict(list)
    for appointment in db.scalars(select(Appointment).where(
        Appointment.company_id == company.id, Appointment.source_type == DEMO_SOURCE_TYPE,
        Appointment.date >= day, Appointment.attendance == 0,
    ).order_by(Appointment.external_id)):
        booked[appointment.date].append(appointment)
    external = {model: _next_external(db, model, company.id)
                for model in (Appointment, FinancialTransaction, GoodTransaction, Comment, Client)}
    crowd = _Crowd(company, len(barbers))
    if anew:
        for card in crowd.settle(day, visits, external[Client]):
            card.client = _client(ids, company.id, card.number, card.visits, card.last_day)
            db.add(card.client)
    else:
        for client in db.scalars(select(Client).where(
            Client.company_id == company.id, Client.source_type == DEMO_SOURCE_TYPE, Client.visits_count > 0,
            Client.last_visit_date >= _gone_before(day),
        ).order_by(Client.external_id)):
            crowd.known(client)

    generated = 0
    while day <= today:
        _generate_day(db, ids, external, company.id, day, barbers, admins, services, goods, accounts, crowd,
                      booked, visits)
        day += timedelta(days=1)
        generated += 1
    return generated


def _client(ids: _Ids, company_id: int, number: int, visits: int = 0, last_day: date | None = None) -> Client:
    return Client(id=ids(Client), external_id=number, source_type=DEMO_SOURCE_TYPE, company_id=company_id,
                  name=f'{CLIENT_NAMES[number % len(CLIENT_NAMES)]} {number}', visits_count=visits,
                  last_visit_date=last_day)


def _generate_day(db, ids, external, company_id, day, barbers, admins, services, goods, accounts, crowd, booked,
                  visits) -> None:
    rng = random.Random(f'{company_id}:{day.isoformat()}')
    now = clock.utcnow()
    demo = DEMO_SOURCE_TYPE
    # Administrators work two days on and two off.
    working = [barbers[place] for place in _at_work(len(barbers), day)]
    on_duty = [admins[(day.toordinal() // 2) % len(admins)]] if admins else []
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

    bookings = {appointment.client_id: appointment for appointment in booked.pop(day, [])}
    todays = []
    for card, master, comes in crowd.arrivals(day, rng, visits, external[Client]):
        if card.client is None:
            card.client = _client(ids, company_id, card.number)
            db.add(card.client)
        appointment = bookings.pop(card.client.id, None)
        if appointment is None:
            at = moment(rng.randint(10, 20), rng.choice((0, 30)))
            appointment = Appointment(
                id=ids(Appointment), external_id=next(external[Appointment]), source_type=demo,
                company_id=company_id, staff_id=barbers[master].id, client_id=card.client.id,
                created_user_id=creator(), date=day, datetime=at,
                create_date=at - timedelta(days=rng.randint(1, 10)), seance_length=3600,
            )
            db.add(appointment)
        appointment.attendance = 1 if comes else -1
        if comes:
            todays.append((appointment, card, master))
    # Nobody is expected on a booking made for a list of barbers that has changed since.
    for appointment in bookings.values():
        appointment.attendance = -1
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
    for appointment, card, master in todays:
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
        following = crowd.came(card, master, day)
        card.client.visits_count, card.client.last_visit_date = card.visits, day
        # Booked again before leaving: what OPZ counts. The booking is the client's next appointment itself.
        if following and (following[0] - day).days <= _BOOKS_AHEAD_DAYS and rng.random() < _REBOOK:
            later, place = following
            booking = Appointment(
                id=ids(Appointment), external_id=next(external[Appointment]), source_type=demo,
                company_id=company_id, staff_id=barbers[place].id, client_id=appointment.client_id,
                created_user_id=creator(), date=later, datetime=datetime.combine(later, appointment.datetime.time()),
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
