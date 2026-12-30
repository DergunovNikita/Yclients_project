"""Client statuses: one person across the network, the status rule, the lists with personal data and who gets them."""

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

import auth_deps
import client_statuses
from auth_service import create_access_token, hash_password
from client_statuses import (
    ARCHIVE_DAYS,
    LISTED_STATUSES,
    REGULAR_MIN_VISITS,
    RETURN_GAP_DAYS,
    RULES,
    STATUS_ORDER,
    classify,
    fetch_client_status_counters,
    fetch_client_status_list,
    load_client_people,
)
from conftest import new_session_row
from models import (
    Appointment,
    Client,
    Company,
    Group,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalMetricVisibility,
    PortalUser,
    PortalUserBranch,
    Staff,
)

# 12:00 in the branches: the branch day is 2026-06-15.
NOW = datetime(2026, 6, 15, 9, 0, 0)
TODAY = date(2026, 6, 15)
ALPHA, BETA, FOREIGN = 1, 2, 3
NETWORK = [ALPHA, BETA]


def days_ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def visit_days(gap: int, count: int, last_days_ago: int = 0) -> list[date]:
    """`count` visit days `gap` days apart, newest first, the latest one `last_days_ago` days before today."""
    return [days_ago(last_days_ago + gap * index) for index in range(count)]


def status_of(days: list[date]) -> str:
    return classify(len(days), days, TODAY)[0]


# --- the rule ----------------------------------------------------------------------------------------------------
# The numbers below are the table the owner approved on 29.12.2026: the last day a status holds and the first day
# of the next one. A threshold changed in the code without him fails here.


def test_somebody_seen_once_is_new_for_sixty_days_and_then_a_one_time_client():
    assert status_of([days_ago(0)]) == 'new'
    assert status_of([days_ago(60)]) == 'new'
    assert status_of([days_ago(61)]) == 'one_time'
    assert status_of([days_ago(ARCHIVE_DAYS)]) == 'one_time'


@pytest.mark.parametrize(
    ('days_since', 'status'),
    [(0, 'starting'), (30, 'starting'), (31, 'cooling'), (70, 'cooling'), (71, 'at_risk'), (160, 'at_risk'),
     (161, 'lost'), (ARCHIVE_DAYS, 'lost')],
)
@pytest.mark.parametrize('visits', [2, 3])
@pytest.mark.parametrize('gap', [21, 100])
def test_two_or_three_visits_are_read_by_the_days_since_the_last_one_whatever_the_gaps(
    days_since, status, visits, gap
):
    assert status_of(visit_days(gap, visits, days_since)) == status


@pytest.mark.parametrize(
    ('days_late', 'status'),
    [(-15, 'regular'), (0, 'regular'), (20, 'regular'), (21, 'cooling'), (60, 'cooling'), (61, 'at_risk'),
     (170, 'at_risk'), (171, 'lost')],
)
@pytest.mark.parametrize('rhythm', [25, 50])
def test_a_regular_is_read_by_the_days_late_against_their_own_rhythm(days_late, status, rhythm):
    assert status_of(visit_days(rhythm, 6, rhythm + days_late)) == status


def test_the_fourth_visit_switches_the_yardstick_from_days_since_to_days_late():
    absence, gap = 45, 60

    assert classify(3, visit_days(gap, 3, absence), TODAY)[:2] == ('cooling', None)
    assert classify(4, visit_days(gap, 4, absence), TODAY)[:2] == ('regular', gap)


def test_no_rhythm_is_reported_where_the_rule_does_not_read_one():
    assert classify(1, [TODAY], TODAY)[1] is None
    assert classify(REGULAR_MIN_VISITS - 1, visit_days(40, REGULAR_MIN_VISITS - 1), TODAY)[1] is None
    assert classify(REGULAR_MIN_VISITS, visit_days(40, REGULAR_MIN_VISITS), TODAY)[1] == 40


def test_the_rhythm_is_kept_between_21_and_60_days_and_lateness_counts_from_the_kept_one():
    weekly, rare = 7, 120

    assert classify(6, visit_days(weekly, 6, 41), TODAY)[:2] == ('regular', 21)
    assert classify(6, visit_days(weekly, 6, 42), TODAY)[:2] == ('cooling', 21)
    assert classify(6, visit_days(rare, 6, 80), TODAY)[:2] == ('regular', 60)
    assert classify(6, visit_days(rare, 6, 81), TODAY)[:2] == ('cooling', 60)


def test_the_rhythm_is_the_median_of_the_five_latest_gaps():
    # Newest first. The five latest give 50; four of them would give 40, and so would all six.
    gaps = (30, 30, 50, 50, 50, 21)
    days = [days_ago(sum(gaps[:count])) for count in range(len(gaps) + 1)]

    assert classify(len(days), days, TODAY)[1] == 50
    # One long break among the latest gaps does not move the median.
    after_a_break = [TODAY, days_ago(30), days_ago(60), days_ago(60 + 85), days_ago(60 + 85 + 30)]
    assert classify(5, after_a_break, TODAY)[1] == 30


@pytest.mark.parametrize(
    ('gaps', 'rhythm', 'last_regular_day'),
    [((30, 31, 31, 30), 30, 50), ((31, 32, 32, 31), 31, 51)],
)
def test_a_half_day_of_rhythm_is_dropped_and_the_status_follows_the_number_the_list_shows(
    gaps, rhythm, last_regular_day
):
    # Four gaps with a median half a day above `rhythm`. The borders are the ones of the unrounded median, and the
    # rhythm reported is the number that gives them: a rhythm rounded up moves each border a day later, and one
    # rounded only for the list (30.5 and 31.5 round differently in Python) shows a number the status was not read by.
    def history(absence):
        return [days_ago(absence + sum(gaps[:count])) for count in range(len(gaps) + 1)]

    assert classify(5, history(last_regular_day), TODAY) == ('regular', rhythm, last_regular_day)
    assert classify(5, history(last_regular_day + 1), TODAY) == ('cooling', rhythm, last_regular_day + 1)


def test_a_year_without_a_visit_is_the_archive_before_any_other_check():
    year = ARCHIVE_DAYS + 1

    assert status_of([days_ago(year)]) == 'archive'
    assert status_of(visit_days(40, 3, year)) == 'archive'
    assert status_of(visit_days(40, 6, year)) == 'archive'
    assert status_of([days_ago(year), days_ago(year + RETURN_GAP_DAYS)]) == 'archive'


def test_coming_back_after_a_long_break_stands_in_for_the_on_track_status_until_the_next_visit():
    came_back = [days_ago(10), days_ago(10 + RETURN_GAP_DAYS), days_ago(40 + RETURN_GAP_DAYS)]
    came_again = [days_ago(5), *came_back]

    assert status_of(came_back) == 'returned'
    assert status_of(came_again) == 'regular'
    assert status_of([days_ago(10), days_ago(10 + RETURN_GAP_DAYS - 1)]) == 'starting'


def test_somebody_who_came_back_cools_off_like_anybody_else():
    def came_back(visits, absence):
        long_ago = absence + RETURN_GAP_DAYS
        return [days_ago(absence), *(days_ago(long_ago + 30 * index) for index in range(visits - 1))]

    assert [status_of(came_back(2, absence)) for absence in (30, 31)] == ['returned', 'cooling']
    # Four visits: the rhythm is 30 days, so the 50th day is the last one on track.
    assert [status_of(came_back(4, absence)) for absence in (50, 51)] == ['returned', 'cooling']


def test_days_since_never_goes_below_zero_for_a_visit_dated_ahead():
    assert classify(1, [TODAY + timedelta(days=1)], TODAY)[2] == 0


def test_every_number_the_page_explanation_asks_for_is_sent_by_the_server():
    """The fold-out «how the statuses are worked out» fills its sentences from `rules`: a renamed key prints `{key}`."""
    locale = Path(__file__).resolve().parent.parent / 'web' / 'locales' / 'ru.json'
    sentences = json.loads(locale.read_text(encoding='utf-8'))['clients']['rule']

    asked = {name for sentence in sentences.values() for name in re.findall(r'\{(\w+)\}', sentence)}

    assert asked and asked <= set(RULES)


# --- people across the network ----------------------------------------------------------------------------------


class Seed:
    """Cards and visits with auto ids, so a test reads as a list of who came where and when."""

    def __init__(self):
        self.rows: list = []
        self._appointment = 1

    def card(self, card_id, company, phone, name='Client'):
        self.rows.append(Client(id=card_id, company_id=company, phone=phone, name=name))
        return card_id

    def visit(self, card_id, day, company, staff=None, attendance=1):
        self.rows.append(Appointment(
            id=self._appointment, company_id=company, staff_id=staff, client_id=card_id, date=day,
            attendance=attendance,
        ))
        self._appointment += 1

    def visits(self, card_id, days, company, staff=None):
        for day in days:
            self.visit(card_id, day, company, staff)


async def _network(session, *, alpha=None, beta=None):
    """Two branches of one network and a branch of another; `alpha` / `beta` are extra `Company` fields."""
    session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
        PortalAccount(id=2, label='Other', created_at=datetime(2026, 1, 1)),
        Company(id=ALPHA, title='Alpha', group_id=1, **(alpha or {})),
        Company(id=BETA, title='Beta', group_id=1, **(beta or {})),
        Company(id=FOREIGN, title='Foreign', group_id=1),
    ])
    await session.flush()
    session.add_all([
        PortalBranch(portal_account_id=1, company_id=ALPHA),
        PortalBranch(portal_account_id=1, company_id=BETA),
        PortalBranch(portal_account_id=2, company_id=FOREIGN),
        Staff(id=11, name='Anna', position='Барбер', company_id=ALPHA),
        Staff(id=21, name='Boris', position='Барбер', company_id=BETA),
    ])
    await session.flush()


async def _people(session, branches=NETWORK):
    return await load_client_people(session, branches, factual_at=NOW)


async def _save(session, seed):
    session.add_all(seed.rows)
    await session.flush()


@pytest.mark.asyncio
async def test_a_person_who_visits_two_branches_is_one_client_of_the_branch_visited_last(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.card(200, BETA, '+79160000001')
    seed.visits(100, [days_ago(90), days_ago(60)], ALPHA, staff=11)
    seed.visits(200, [days_ago(30), days_ago(5)], BETA, staff=21)
    await _save(async_session, seed)

    people = await _people(async_session)

    assert len(people) == 1
    person = people[0]
    assert (person.visit_days, person.company_id, person.staff_id, person.client_id) == (4, BETA, 21, 200)
    assert (person.status, person.last_visit, person.days_since) == ('regular', days_ago(5), 5)


@pytest.mark.asyncio
async def test_the_same_number_with_and_without_a_plus_is_one_person(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.card(200, BETA, '79160000001')
    seed.visit(100, days_ago(40), ALPHA)
    seed.visit(200, days_ago(10), BETA)
    await _save(async_session, seed)

    people = await _people(async_session)

    assert [person.visit_days for person in people] == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize('phone', [None, '', '+7916', '12345'])
async def test_cards_without_a_usable_phone_stay_separate_people(async_session, phone):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone)
    seed.card(101, ALPHA, phone)
    seed.visit(100, days_ago(3), ALPHA)
    seed.visit(101, days_ago(4), ALPHA)
    await _save(async_session, seed)

    people = await _people(async_session)

    assert sorted(person.client_id for person in people) == [100, 101]


@pytest.mark.asyncio
async def test_the_same_phone_in_another_network_is_another_person(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.card(300, FOREIGN, '+79160000001')
    seed.visit(100, days_ago(200), ALPHA)
    seed.visit(300, days_ago(2), FOREIGN)
    await _save(async_session, seed)

    ours = await _people(async_session)
    theirs = await _people(async_session, [FOREIGN])
    everyone = await _people(async_session, None)

    assert [(person.company_id, person.visit_days, person.status) for person in ours] == [(ALPHA, 1, 'one_time')]
    assert [(person.company_id, person.visit_days, person.status) for person in theirs] == [(FOREIGN, 1, 'new')]
    assert sorted(person.company_id for person in everyone) == [ALPHA, FOREIGN]


@pytest.mark.asyncio
async def test_a_branch_outside_any_network_does_not_share_people_with_the_others(async_session):
    await _network(async_session)
    async_session.add(Company(id=9, title='Unbound', group_id=1))
    await async_session.flush()
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.card(900, 9, '+79160000001')
    seed.visit(100, days_ago(8), ALPHA)
    seed.visit(900, days_ago(2), 9)
    await _save(async_session, seed)

    everyone = await _people(async_session, None)

    assert sorted((person.company_id, person.visit_days) for person in everyone) == [(ALPHA, 1), (9, 1)]


@pytest.mark.asyncio
async def test_a_branch_that_left_the_network_takes_its_clients_out_of_the_base(async_session):
    left_on = days_ago(100)
    await _network(async_session, beta={'reporting_end_date': left_on})
    seed = Seed()
    seed.card(200, BETA, '+79160000002')
    seed.visits(200, visit_days(30, 5, 110), BETA)
    seed.card(100, ALPHA, '+79160000003')
    seed.card(201, BETA, '+79160000003')
    seed.visit(100, days_ago(20), ALPHA, staff=11)
    seed.visits(201, visit_days(30, 4, 110), BETA)
    await _save(async_session, seed)

    people = await _people(async_session)

    # Nobody is «lost» by a branch that is gone, and its visits are no part of anybody's history.
    assert [(person.client_id, person.visit_days, person.status) for person in people] == [(100, 1, 'new')]


@pytest.mark.asyncio
async def test_a_branch_on_its_last_day_is_still_ours(async_session):
    await _network(async_session, beta={'reporting_end_date': TODAY})
    seed = Seed()
    seed.card(200, BETA, '+79160000002')
    seed.visit(200, days_ago(1), BETA)
    await _save(async_session, seed)

    assert [person.client_id for person in await _people(async_session)] == [200]


@pytest.mark.asyncio
async def test_visits_before_the_branch_opened_are_not_history(async_session):
    await _network(async_session, alpha={'reporting_start_date': days_ago(50)})
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.visits(100, [days_ago(400), days_ago(370), days_ago(10)], ALPHA)
    seed.card(101, ALPHA, '+79160000002')
    seed.visit(101, days_ago(300), ALPHA)
    await _save(async_session, seed)

    people = await _people(async_session)

    assert [(person.client_id, person.visit_days, person.status) for person in people] == [(100, 1, 'new')]


@pytest.mark.asyncio
async def test_only_completed_visits_that_have_happened_count_and_a_booking_ahead_is_marked(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.visit(100, days_ago(70), ALPHA)
    seed.visit(100, days_ago(30), ALPHA, attendance=-1)
    seed.visit(100, days_ago(20), ALPHA, attendance=0)
    seed.visit(100, TODAY + timedelta(days=9), ALPHA, attendance=0)
    seed.visit(100, TODAY + timedelta(days=3), ALPHA, attendance=2)
    seed.visit(100, TODAY + timedelta(days=1), ALPHA, attendance=-1)
    seed.visit(100, TODAY + timedelta(days=2), ALPHA, attendance=1)
    seed.card(101, ALPHA, '+79160000002')
    seed.visit(101, days_ago(70), ALPHA)
    await _save(async_session, seed)

    people = {person.client_id: person for person in await _people(async_session)}

    assert (people[100].visit_days, people[100].days_since) == (1, 70)
    assert people[100].booked_date == TODAY + timedelta(days=3)
    assert people[101].booked_date is None


@pytest.mark.asyncio
async def test_a_booking_in_another_branch_of_the_network_marks_the_person(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.card(200, BETA, '79160000001')
    seed.visit(100, days_ago(70), ALPHA)
    seed.visit(200, TODAY, BETA, attendance=0)
    await _save(async_session, seed)

    people = await _people(async_session, [ALPHA])

    assert [(person.client_id, person.booked_date) for person in people] == [(100, TODAY)]


@pytest.mark.asyncio
async def test_a_client_who_moved_to_another_branch_is_not_lost_to_the_first_one(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.card(200, BETA, '+79160000001')
    seed.visits(100, visit_days(30, 4, 200), ALPHA)
    seed.visit(200, days_ago(10), BETA)
    seed.card(101, ALPHA, '+79160000002')
    seed.visit(101, days_ago(10), ALPHA)
    await _save(async_session, seed)

    alpha = await _people(async_session, [ALPHA])
    beta = await _people(async_session, [BETA])

    assert [person.client_id for person in alpha] == [101]
    # The status of the person in the second branch is read from the whole history, the first branch included.
    assert [(person.client_id, person.visit_days, person.status) for person in beta] == [(200, 5, 'returned')]


@pytest.mark.asyncio
async def test_no_visible_branch_means_nobody(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.visit(100, days_ago(3), ALPHA)
    await _save(async_session, seed)

    assert await _people(async_session, []) == []


@pytest.mark.asyncio
async def test_the_counters_add_up_and_say_who_is_already_booked(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001')
    seed.visit(100, days_ago(3), ALPHA)
    seed.card(101, ALPHA, '+79160000002')
    seed.visit(101, days_ago(4), ALPHA)
    seed.visit(101, TODAY + timedelta(days=5), ALPHA, attendance=0)
    seed.card(200, BETA, '+79160000003')
    seed.visits(200, visit_days(30, 5, 3), BETA)
    seed.card(201, BETA, '+79160000004')
    seed.visit(201, days_ago(ARCHIVE_DAYS + 30), BETA)
    await _save(async_session, seed)

    data = await fetch_client_status_counters(async_session, NETWORK, factual_at=NOW)
    by_code = {row['code']: row for row in data['statuses']}

    assert [row['code'] for row in data['statuses']] == list(STATUS_ORDER)
    assert (by_code['new']['clients'], by_code['new']['booked']) == (2, 1)
    assert (by_code['regular']['clients'], by_code['archive']['clients']) == (1, 1)
    assert data['active_clients'] == 3
    assert [row['code'] for row in data['statuses'] if not row['listed']] == ['archive']
    assert data['today'] == TODAY.isoformat()
    # The page fills the sentences of its explanation from these numbers.
    assert data['rules'] == RULES
    alpha_only = await fetch_client_status_counters(async_session, [ALPHA], factual_at=NOW)
    assert {row['code']: row['clients'] for row in alpha_only['statuses'] if row['clients']} == {'new': 2}


@pytest.mark.asyncio
async def test_the_list_names_the_card_branch_and_master_of_the_latest_visit(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001', name='Old card')
    seed.card(200, BETA, '79160000001', name='Latest card')
    seed.visits(100, visit_days(30, 3, 40), ALPHA, staff=11)
    seed.visit(200, days_ago(10), BETA, staff=21)
    seed.card(101, ALPHA, '+79160000002', name='Somebody new')
    seed.visit(101, days_ago(2), ALPHA)
    await _save(async_session, seed)

    data = await fetch_client_status_list(async_session, NETWORK, 'regular', factual_at=NOW)

    assert (data['status'], data['total'], data['today']) == ('regular', 1, TODAY.isoformat())
    assert data['rows'] == [{
        'client_id': 200,
        'name': 'Latest card',
        'phone': '79160000001',
        'visits': 4,
        'last_visit': days_ago(10).isoformat(),
        'days_since': 10,
        'rhythm_days': 30,
        'company_id': BETA,
        'branch': 'Beta',
        'staff': 'Boris',
        'booked_date': None,
        'call': None,
    }]


@pytest.mark.asyncio
async def test_the_list_puts_the_booked_last_and_the_most_loyal_first_and_is_cut_at_its_limit(
    async_session, monkeypatch
):
    await _network(async_session)
    seed = Seed()
    for card_id, visits, booked in ((100, 4, False), (101, 6, False), (102, 9, True), (103, 5, False)):
        seed.card(card_id, ALPHA, f'+7916000{card_id}')
        seed.visits(card_id, visit_days(30, visits, 3), ALPHA)
        if booked:
            seed.visit(card_id, TODAY + timedelta(days=2), ALPHA, attendance=0)
    await _save(async_session, seed)

    whole = await fetch_client_status_list(async_session, NETWORK, 'regular', factual_at=NOW)
    monkeypatch.setattr(client_statuses, 'MAX_LIST_ROWS', 2)
    cut = await fetch_client_status_list(async_session, NETWORK, 'regular', factual_at=NOW)

    assert [row['client_id'] for row in whole['rows']] == [101, 103, 100, 102]
    assert ([row['client_id'] for row in cut['rows']], cut['total']) == ([101, 103], 4)


@pytest.mark.asyncio
async def test_the_archive_has_no_list(async_session):
    await _network(async_session)

    with pytest.raises(ValueError):
        await fetch_client_status_list(async_session, NETWORK, 'archive', factual_at=NOW)


# --- routes ------------------------------------------------------------------------------------------------------

USER_IDS = {
    'owner': 1, 'branch_admin': 2, 'manager': 3, 'admin': 4, 'barber': 5, 'platform_admin': 6, 'demo': 7,
    'other_owner': 8,
}
PASSWORD_HASH = hash_password('Passw0rd12345!')
STATUSES = '/dashboard/clients/statuses'
LIST = '/dashboard/clients/list'
DENIED = 'Client lists are not allowed for this role'


@pytest.fixture
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


def _user(user_id, role, account=1, **extra):
    return PortalUser(
        id=user_id,
        portal_account_id=None if role == 'platform_admin' else account,
        email=f'{role}{user_id}@example.com',
        password_hash=PASSWORD_HASH,
        full_name=f'{role} name',
        role=role,
        is_active=True,
        email_verified_at=datetime(2026, 1, 1),
        created_at=datetime(2026, 1, 1),
        **extra,
    )


async def seed_portal(async_session):
    """The network with its people, and one client in each branch plus one in the foreign network."""
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, '+79160000001', name='Alpha Regular')
    seed.visits(100, visit_days(30, 5, 3), ALPHA, staff=11)
    seed.card(200, BETA, '+79160000002', name='Beta Regular')
    seed.visits(200, visit_days(30, 5, 4), BETA, staff=21)
    seed.card(300, FOREIGN, '+79160000003', name='Foreign Regular')
    seed.visits(300, visit_days(30, 5, 5), FOREIGN)
    async_session.add_all([
        *seed.rows,
        _user(1, 'owner'),
        _user(2, 'branch_admin'),
        _user(3, 'manager'),
        _user(4, 'admin'),
        _user(5, 'barber'),
        _user(6, 'platform_admin'),
        _user(7, 'owner', is_demo=True),
        _user(8, 'owner', account=2),
        *[PortalUserBranch(user_id=2, company_id=company) for company in NETWORK],
        *[PortalUserBranch(user_id=user, company_id=ALPHA) for user in (3, 4, 5, 7)],
        *[new_session_row(user_id, session_id=user_id) for user_id in USER_IDS.values()],
        Staff(id=104, name='Admin', position='Администратор', company_id=ALPHA, portal_user_id=4),
        Staff(id=105, name='Barber', position='Барбер', company_id=ALPHA, portal_user_id=5),
    ])
    await async_session.commit()


@pytest_asyncio.fixture
async def portal(async_session, client, login_required, freeze_now):
    """The seeded network (`seed_portal`) behind a client that has to log in, on the branch day `TODAY`."""
    freeze_now(NOW)
    await seed_portal(async_session)
    return client


def _auth(who, **extra):
    user_id = USER_IDS[who]
    role = 'owner' if who in ('demo', 'other_owner') else who
    return {'Authorization': f'Bearer {create_access_token(user_id, role, 0, user_id)}', **extra}


async def _regulars(portal, who, **params):
    response = await portal.get(LIST, params={'status': 'regular', **params}, headers=_auth(who))
    assert response.status_code == 200, response.text
    return [row['name'] for row in response.json()['data']['rows']]


async def _audit_events(session):
    return (await session.scalars(select(PortalAuditEvent).order_by(PortalAuditEvent.id))).all()


async def _switch_lists(portal, role, on):
    """The owner ticks or unticks the client lists for a role in the access panel."""
    return await portal.put(
        '/dashboard/metric-visibility',
        json={'role': role, 'visible_codes': [], 'capabilities': {'clients.lists': on}},
        headers=_auth('owner'),
    )


async def _permissions(portal, who):
    return (await portal.get('/auth/me', headers=_auth(who))).json()['data']['permissions']


@pytest.mark.asyncio
@pytest.mark.parametrize('who', ['admin', 'barber'])
async def test_until_the_owner_says_so_the_front_desk_and_the_chair_get_neither_the_counters_nor_the_lists(
    portal, who
):
    for path, params in ((STATUSES, {}), (LIST, {'status': 'regular'})):
        response = await portal.get(path, params=params, headers=_auth(who))

        assert (response.status_code, response.json()['detail']) == (403, DENIED)
    assert 'clients.lists' not in await _permissions(portal, who)


@pytest.mark.asyncio
async def test_an_administrator_gets_the_lists_when_the_owner_switches_them_on_and_the_chair_still_does_not(portal):
    assert (await _switch_lists(portal, 'admin', True)).status_code == 200

    assert 'clients.lists' in await _permissions(portal, 'admin')
    for path, params in ((STATUSES, {}), (LIST, {'status': 'regular'})):
        assert (await portal.get(path, params=params, headers=_auth('admin'))).status_code == 200
        # Same rank, two roles: the administrators' switch is not the barbers'.
        assert (await portal.get(path, params=params, headers=_auth('barber'))).status_code == 403

    await _switch_lists(portal, 'admin', False)

    for path, params in ((STATUSES, {}), (LIST, {'status': 'regular'})):
        assert (await portal.get(path, params=params, headers=_auth('admin'))).status_code == 403


@pytest.mark.asyncio
async def test_an_administrator_with_the_lists_reads_the_whole_branch_and_no_branch_outside_their_own(portal):
    """The list is the branch's clients whoever served them: not the administrator's own staff row, not the network."""
    await _switch_lists(portal, 'admin', True)

    # Anna (staff 11) served the visits; the administrator's own row is 104 and served nobody.
    assert await _regulars(portal, 'admin') == ['Alpha Regular']
    assert await _regulars(portal, 'admin', company_id=ALPHA) == ['Alpha Regular']
    counters = (await portal.get(STATUSES, headers=_auth('admin'))).json()['data']
    assert {row['code']: row['clients'] for row in counters['statuses'] if row['clients']} == {'regular': 1}
    for path, params in ((STATUSES, {}), (LIST, {'status': 'regular'})):
        for branches in ({'company_ids': str(BETA)}, {'company_id': FOREIGN}, {'company_ids': f'{ALPHA},{BETA}'}):
            response = await portal.get(path, params={**params, **branches}, headers=_auth('admin'))

            assert response.status_code == 403, (path, branches)


@pytest.mark.asyncio
async def test_a_list_opened_by_an_administrator_is_recorded_like_anybody_elses(portal, async_session):
    await _switch_lists(portal, 'admin', True)

    await _regulars(portal, 'admin')

    opened = [event for event in await _audit_events(async_session) if event.action == 'client_list.viewed']
    assert [(event.actor_user_id, event.portal_account_id, event.target_id, event.metadata_json)
            for event in opened] == [(4, 1, 'regular', {'company_ids': [ALPHA], 'rows': 1, 'total': 1})]


@pytest.mark.asyncio
async def test_the_owner_cannot_hand_the_lists_to_the_chair(portal, async_session):
    response = await _switch_lists(portal, 'barber', True)

    assert response.status_code == 400
    assert (await async_session.scalars(select(PortalMetricVisibility))).all() == []
    assert (await portal.get(STATUSES, headers=_auth('barber'))).status_code == 403


@pytest.mark.asyncio
async def test_a_switch_stored_for_the_chair_around_the_panel_opens_nothing(portal, async_session):
    """The ceiling holds on read: a row written past the editor must not hand out names and phones."""
    async_session.add(PortalMetricVisibility(
        portal_account_id=1, role='barber', visible_codes=[], capability_overrides={'clients.lists': True},
        updated_at=datetime(2026, 1, 1),
    ))
    await async_session.commit()

    for path, params in ((STATUSES, {}), (LIST, {'status': 'regular'})):
        assert (await portal.get(path, params=params, headers=_auth('barber'))).status_code == 403
    assert 'clients.lists' not in await _permissions(portal, 'barber')


@pytest.mark.asyncio
async def test_managers_hold_the_lists_until_the_owner_switches_them_off(portal):
    for who in ('branch_admin', 'manager'):
        assert (await portal.get(STATUSES, headers=_auth(who))).status_code == 200
        assert 'clients.lists' in await _permissions(portal, who)

    await _switch_lists(portal, 'manager', False)

    for path, params in ((STATUSES, {}), (LIST, {'status': 'regular'})):
        assert (await portal.get(path, params=params, headers=_auth('manager'))).status_code == 403
    assert (await portal.get(STATUSES, headers=_auth('branch_admin'))).status_code == 200
    assert (await portal.get(STATUSES, headers=_auth('owner'))).status_code == 200


@pytest.mark.asyncio
async def test_everybody_reads_the_clients_of_their_own_branches_only(portal):
    assert await _regulars(portal, 'owner') == ['Alpha Regular', 'Beta Regular']
    assert await _regulars(portal, 'branch_admin') == ['Alpha Regular', 'Beta Regular']
    assert await _regulars(portal, 'manager') == ['Alpha Regular']
    assert await _regulars(portal, 'owner', company_ids=str(BETA)) == ['Beta Regular']
    assert await _regulars(portal, 'other_owner') == ['Foreign Regular']


@pytest.mark.asyncio
@pytest.mark.parametrize('path', [STATUSES, LIST])
async def test_a_branch_outside_the_callers_own_is_refused(portal, path):
    params = {'status': 'regular'} if path == LIST else {}

    foreign = await portal.get(path, params={**params, 'company_ids': str(BETA)}, headers=_auth('manager'))
    other_network = await portal.get(path, params={**params, 'company_id': FOREIGN}, headers=_auth('owner'))
    mixed = await portal.get(path, params={**params, 'company_ids': f'{ALPHA},{BETA}'}, headers=_auth('manager'))

    assert [response.status_code for response in (foreign, other_network, mixed)] == [403, 403, 403]


@pytest.mark.asyncio
async def test_the_counters_of_a_manager_count_their_branch_and_carry_no_personal_data(portal):
    response = await portal.get(STATUSES, headers=_auth('manager'))

    data = response.json()['data']
    assert {row['code']: row['clients'] for row in data['statuses'] if row['clients']} == {'regular': 1}
    assert 'Alpha Regular' not in response.text and '79160000001' not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['archive', 'nonsense', ''])
async def test_a_status_without_a_list_is_refused_before_anything_is_read(portal, status):
    response = await portal.get(LIST, params={'status': status}, headers=_auth('owner'))

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_every_listed_status_opens(portal):
    for status in LISTED_STATUSES:
        assert (await portal.get(LIST, params={'status': status}, headers=_auth('owner'))).status_code == 200


@pytest.mark.asyncio
async def test_opening_a_list_is_recorded_without_the_personal_data_and_the_counters_are_not(portal, async_session):
    await portal.get(STATUSES, headers=_auth('manager'))
    assert await _audit_events(async_session) == []

    await _regulars(portal, 'manager')
    await _regulars(portal, 'owner', company_ids=f'{ALPHA},{BETA}')

    events = await _audit_events(async_session)
    assert [(event.action, event.actor_user_id, event.portal_account_id, event.target_type, event.target_id)
            for event in events] == [
        ('client_list.viewed', 3, 1, 'client_status', 'regular'),
        ('client_list.viewed', 1, 1, 'client_status', 'regular'),
    ]
    assert [event.metadata_json for event in events] == [
        {'company_ids': [ALPHA], 'rows': 1, 'total': 1},
        {'company_ids': [ALPHA, BETA], 'rows': 2, 'total': 2},
    ]


@pytest.mark.asyncio
async def test_a_refused_list_is_not_recorded_as_opened(portal, async_session):
    await portal.get(LIST, params={'status': 'regular'}, headers=_auth('admin'))
    await portal.get(LIST, params={'status': 'regular', 'company_ids': str(BETA)}, headers=_auth('manager'))

    assert await _audit_events(async_session) == []


@pytest.mark.asyncio
async def test_the_demo_login_reads_the_lists_and_leaves_no_record(portal, async_session):
    assert await _regulars(portal, 'demo') == ['Alpha Regular', 'Beta Regular']

    assert await _audit_events(async_session) == []


@pytest.mark.asyncio
async def test_a_platform_admin_reads_the_network_it_named_and_the_record_names_that_network(portal, async_session):
    response = await portal.get(
        LIST, params={'status': 'regular'}, headers=_auth('platform_admin', **{'X-Portal-Account-Id': '2'})
    )

    assert [row['name'] for row in response.json()['data']['rows']] == ['Foreign Regular']
    assert [(event.actor_user_id, event.portal_account_id) for event in await _audit_events(async_session)] == [(6, 2)]
