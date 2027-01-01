"""Report «Новые клиенты по мастерам»: who is new, whose they are, who came back, and who is shown what."""

from datetime import date, datetime, timedelta

import pytest
import pytest_asyncio

import auth_deps
from client_statuses import PersonVisit
from models import Appointment, Staff
from report_helpers import cards, note_titles, notes_titled, table, table_rows
from report_payload import NO_MASTER, ReportRequest
from reports_new_clients import (
    ABOVE_BRANCH,
    BELOW_BRANCH,
    LADDER_STEPS,
    LIKE_BRANCH,
    MIN_SHARE_CLIENTS,
    NOTE_BRANCH_LEFT,
    NOTE_NO_NEWCOMERS,
    NOTE_TOO_EARLY,
    RETURN_DAYS,
    Newcomer,
    Tally,
    against_branch,
    build_new_clients_by_master,
    ladder_rows,
    newcomer_of,
)
from test_client_statuses import (
    ALPHA,
    BETA,
    FOREIGN,
    NETWORK,
    NOW,
    TODAY,
    Seed,
    _auth,
    _network,
    _save,
    days_ago,
    seed_portal,
)

REPORT = '/dashboard/reports/data'
# The masters `_network` seeds, and a second chair of the first branch.
ANNA, BORIS, VERA = 11, 21, 12
# A first visit this long ago has its days to come back over on the branch day `TODAY`.
JUDGED = RETURN_DAYS + 1

# --- the rule ----------------------------------------------------------------------------------------------------

FIRST = days_ago(400)
LONG_AFTER = TODAY


def seen(days_after, staff=ANNA, company=ALPHA):
    return PersonVisit(FIRST + timedelta(days=days_after), company, staff)


def test_a_visit_on_the_last_day_to_come_back_is_a_return_and_one_a_day_later_is_not():
    assert newcomer_of([seen(0), seen(RETURN_DAYS)], LONG_AFTER).back
    assert not newcomer_of([seen(0), seen(RETURN_DAYS + 1)], LONG_AFTER).back


def test_a_second_visit_on_the_first_day_is_not_a_return_and_the_earlier_master_keeps_the_newcomer():
    newcomer = newcomer_of([seen(0), seen(0, staff=VERA)], LONG_AFTER)

    assert (newcomer.staff_id, newcomer.back, newcomer.visit_days) == (ANNA, False, 1)


def test_nobody_is_judged_before_their_days_to_come_back_are_over_even_if_they_already_came():
    last_day_of_the_window = FIRST + timedelta(days=RETURN_DAYS)

    early = newcomer_of([seen(0), seen(10)], last_day_of_the_window - timedelta(days=1))
    in_time = newcomer_of([seen(0), seen(10)], last_day_of_the_window)

    # Counting the early ones as returned would fill the share with the quick and leave the slow for later.
    assert (early.judged, early.back, early.back_to_master) == (False, False, False)
    assert (in_time.judged, in_time.back, in_time.back_to_master) == (True, True, True)


def test_coming_back_to_another_master_is_a_return_to_the_network_but_not_to_the_master():
    to_another = newcomer_of([seen(0), seen(30, staff=VERA)], LONG_AFTER)
    then_to_the_first = newcomer_of([seen(0), seen(30, staff=VERA), seen(60)], LONG_AFTER)
    to_the_first_too_late = newcomer_of([seen(0), seen(30, staff=VERA), seen(RETURN_DAYS + 1)], LONG_AFTER)

    assert (to_another.back, to_another.back_to_master) == (True, False)
    assert then_to_the_first.back_to_master
    assert (to_the_first_too_late.back, to_the_first_too_late.back_to_master) == (True, False)


def test_a_first_visit_without_a_master_is_never_a_return_to_the_master():
    newcomer = newcomer_of([seen(0, staff=None), seen(20, staff=None)], LONG_AFTER)

    assert (newcomer.back, newcomer.back_to_master) == (True, False)


def _tally(judged, back, waiting=0):
    tally = Tally()
    for index in range(judged):
        tally.add(Newcomer(FIRST, ALPHA, ANNA, 1, judged=True, back=index < back, back_to_master=False))
    for _ in range(waiting):
        tally.add(Newcomer(TODAY, ALPHA, ANNA, 1, judged=False, back=False, back_to_master=False))
    return tally


def test_a_share_is_printed_only_from_the_minimum_of_judged_newcomers_and_the_counts_always():
    few = _tally(MIN_SHARE_CLIENTS - 1, back=10).cells()
    enough = _tally(MIN_SHARE_CLIENTS, back=10).cells()

    assert (few['back'], few['back_pct'], few['back_range']) == (10, None, None)
    low, high = (int(bound) for bound in enough['back_range'].split('–'))
    assert low < enough['back_pct'] < high


def test_newcomers_whose_days_are_not_over_do_not_dilute_the_share():
    half = _tally(MIN_SHARE_CLIENTS, back=MIN_SHARE_CLIENTS // 2)
    with_fresh_ones = _tally(MIN_SHARE_CLIENTS, back=MIN_SHARE_CLIENTS // 2, waiting=MIN_SHARE_CLIENTS)

    assert with_fresh_ones.cells()['new'] == 2 * MIN_SHARE_CLIENTS
    assert with_fresh_ones.cells()['back_pct'] == half.cells()['back_pct']


def test_newcomers_without_a_master_do_not_earn_the_to_master_share_its_minimum():
    tally = Tally()
    for staff_id in [ANNA] * (MIN_SHARE_CLIENTS - 1) + [None] * MIN_SHARE_CLIENTS:
        tally.add(Newcomer(FIRST, ALPHA, staff_id, 2, judged=True, back=True, back_to_master=staff_id is not None))

    cells = tally.cells()

    assert cells['back_pct'] is not None and cells['back_range'] is not None
    assert (cells['back_to_master'], cells['back_to_master_pct'], cells['back_to_master_range']) == (
        MIN_SHARE_CLIENTS - 1, None, None
    )


def _to_master(judged, to_master):
    """Newcomers who all came back to the network, `to_master` of them to the same master."""
    return Tally(new=judged, judged=judged, with_master=judged, back=judged, back_to_master=to_master)


def test_a_master_is_told_from_the_branch_only_when_its_share_lies_outside_his_range():
    branch = _to_master(200, 40)

    words = [against_branch(_to_master(40, came), branch) for came in (22, 1, 9)]

    assert words == [ABOVE_BRANCH, BELOW_BRANCH, LIKE_BRANCH]
    # Too few newcomers for a share: no word either, however far from the branch they look.
    assert against_branch(_to_master(MIN_SHARE_CLIENTS - 1, MIN_SHARE_CLIENTS - 1), branch) is None


def test_the_word_is_read_off_the_printed_numbers_so_it_never_argues_with_them():
    # The upper bound is 37.3% and is printed as 37; the branch is printed as 37.2%. By the exact bound the
    # branch is inside, by what the reader sees it is above the master's range.
    master, branch = _to_master(30, 6), _to_master(250, 93)
    assert (master.cells()['back_to_master_range'], branch.to_master_share) == ('10–37', 37.2)

    assert against_branch(master, branch) == BELOW_BRANCH
    # A branch exactly on a printed bound is inside the range.
    assert [against_branch(master, _to_master(100, on_the_bound)) for on_the_bound in (10, 37)] == [LIKE_BRANCH] * 2


def test_the_ladder_counts_everybody_who_reached_a_visit_and_ends_at_its_last_step():
    def with_days(visit_days):
        return Newcomer(FIRST, ALPHA, ANNA, visit_days, judged=True, back=visit_days > 1, back_to_master=False)

    rows = ladder_rows([with_days(1), with_days(1), with_days(2), with_days(LADDER_STEPS + 4)])

    assert [row['clients'] for row in rows] == [4, 2, *([1] * (LADDER_STEPS - 2))]


def test_a_step_of_the_ladder_gets_a_share_only_of_enough_people():
    def climbers(reached_second, stopped_at_first):
        return [
            *(Newcomer(FIRST, ALPHA, ANNA, 3, judged=False, back=False, back_to_master=False)
              for _ in range(reached_second)),
            *(Newcomer(FIRST, ALPHA, ANNA, 1, judged=False, back=False, back_to_master=False)
              for _ in range(stopped_at_first)),
        ]

    too_few_newcomers = ladder_rows(climbers(MIN_SHARE_CLIENTS - 1, 0))
    too_few_at_the_second = ladder_rows(climbers(MIN_SHARE_CLIENTS - 1, 1))
    enough_at_the_second = ladder_rows(climbers(MIN_SHARE_CLIENTS, 0))

    assert [(row['of_new_pct'], row['of_previous_pct']) for row in too_few_newcomers] == [(None, None)] * LADDER_STEPS
    # Enough newcomers for a share of them, but the third visit is a share of too few who made the second.
    second, third = too_few_at_the_second[1], too_few_at_the_second[2]
    assert None not in (second['of_new_pct'], second['of_previous_pct'], third['of_new_pct'])
    assert third['of_previous_pct'] is None
    assert enough_at_the_second[2]['of_previous_pct'] == 100


# --- who is new and whose --------------------------------------------------------------------------------------


def request(session, *, start=None, end=None, branches=NETWORK, staff_id=None):
    return ReportRequest(
        db=session,
        base={'cards': [], 'charts': [], 'tables': [], 'notes': []},
        start=start or days_ago(250),
        end=end or TODAY,
        company_id=None,
        staff_id=staff_id,
        granularity='day',
        allowed_company_ids=list(branches),
        factual_at=NOW,
    )


async def build(session, **scope):
    return await build_new_clients_by_master(request(session, **scope))


def masters(payload):
    """The masters' table as `{staff_id: (new, judged, back, back to the master)}`."""
    return {
        row['staff_id']: (row['new'], row['judged'], row['back'], row['back_to_master'])
        for row in table_rows(payload, 'new_clients_by_master')
    }


def phone(number: int) -> str:
    return f'+7918{number:07d}'


@pytest.mark.asyncio
async def test_a_person_with_a_card_in_two_branches_is_new_once_and_belongs_to_the_master_seen_first(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.card(200, BETA, phone(1).lstrip('+'))
    seed.visit(100, days_ago(150), ALPHA, staff=ANNA)
    seed.visit(200, days_ago(120), BETA, staff=BORIS)
    await _save(async_session, seed)

    payload = await build(async_session)

    # Counted by the card, the same person would be new twice and would never have come back.
    assert masters(payload) == {ANNA: (1, 1, 1, 0)}
    assert cards(payload)['Новых клиентов'] == 1


@pytest.mark.asyncio
async def test_somebody_who_came_earlier_is_not_new_even_if_it_was_to_a_branch_the_viewer_cannot_open(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [days_ago(300), days_ago(100)], ALPHA, staff=ANNA)
    seed.card(200, BETA, phone(2))
    seed.visit(200, days_ago(300), BETA, staff=BORIS)
    seed.card(201, ALPHA, phone(2))
    seed.visit(201, days_ago(100), ALPHA, staff=ANNA)
    seed.card(300, ALPHA, phone(3))
    seed.visit(300, days_ago(100), ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session, start=days_ago(200), branches=[ALPHA])

    assert masters(payload) == {ANNA: (1, 1, 0, 0)}


@pytest.mark.asyncio
async def test_a_branch_the_viewer_cannot_open_keeps_its_newcomers_but_a_return_to_it_counts(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visit(100, days_ago(150), ALPHA, staff=ANNA)
    seed.card(101, BETA, phone(1))
    seed.visit(101, days_ago(120), BETA, staff=BORIS)
    seed.card(200, BETA, phone(2))
    seed.visit(200, days_ago(150), BETA, staff=BORIS)
    await _save(async_session, seed)

    payload = await build(async_session, branches=[ALPHA])

    assert masters(payload) == {ANNA: (1, 1, 1, 0)}
    assert [row['company_id'] for row in table_rows(payload, 'new_clients_by_branch')] == [ALPHA]


@pytest.mark.asyncio
async def test_the_same_phone_in_another_network_is_somebody_else(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(300, FOREIGN, phone(1))
    seed.visit(300, days_ago(300), FOREIGN)
    seed.visit(300, days_ago(120), FOREIGN)
    seed.card(100, ALPHA, phone(1))
    seed.visit(100, days_ago(150), ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session, start=days_ago(200))

    # Neither an old client because of the other network's history, nor back because of a visit there.
    assert masters(payload) == {ANNA: (1, 1, 0, 0)}


@pytest.mark.asyncio
async def test_the_earliest_visit_of_the_first_day_names_the_master_whatever_the_order_of_the_rows(async_session):
    await _network(async_session)
    async_session.add(Staff(id=VERA, name='Vera', position='Барбер', company_id=ALPHA))
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    first_day = days_ago(150)
    # The afternoon visit was written first: the smaller id must not win.
    seed.rows += [
        Appointment(id=9001, company_id=ALPHA, staff_id=ANNA, client_id=100, date=first_day, attendance=1,
                    datetime=datetime.combine(first_day, datetime.min.time()).replace(hour=15)),
        Appointment(id=9002, company_id=ALPHA, staff_id=VERA, client_id=100, date=first_day, attendance=1,
                    datetime=datetime.combine(first_day, datetime.min.time()).replace(hour=9)),
    ]
    await _save(async_session, seed)

    payload = await build(async_session)

    assert masters(payload) == {VERA: (1, 1, 0, 0)}


@pytest.mark.asyncio
async def test_a_no_show_makes_nobody_new_and_the_first_completed_visit_does(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visit(100, days_ago(200), ALPHA, staff=ANNA, attendance=0)
    seed.visit(100, days_ago(100), ALPHA, staff=ANNA)
    await _save(async_session, seed)

    around_the_no_show = await build(async_session, start=days_ago(220), end=days_ago(180))
    around_the_visit = await build(async_session, start=days_ago(120), end=days_ago(80))

    assert masters(around_the_no_show) == {}
    assert NOTE_NO_NEWCOMERS in note_titles(around_the_no_show)
    assert masters(around_the_visit) == {ANNA: (1, 1, 0, 0)}
    assert NOTE_NO_NEWCOMERS not in note_titles(around_the_visit)
    # The last day of the period belongs to it: dropped, the newcomers of the last day of a month would be lost.
    assert masters(await build(async_session, start=days_ago(120), end=days_ago(100))) == {ANNA: (1, 1, 0, 0)}


@pytest.mark.asyncio
async def test_a_newcomer_whose_days_are_not_over_is_new_but_out_of_the_returned_until_they_are(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [days_ago(JUDGED), days_ago(10)], ALPHA, staff=ANNA)
    seed.card(200, ALPHA, phone(2))
    # The last day to come back is today, and today is not over.
    seed.visits(200, [days_ago(RETURN_DAYS), days_ago(10)], ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)
    fresh_only = await build(async_session, start=days_ago(RETURN_DAYS))

    assert masters(payload) == {ANNA: (2, 1, 1, 1)}
    assert NOTE_TOO_EARLY not in note_titles(payload)
    assert masters(fresh_only) == {ANNA: (1, 0, 0, 0)}
    assert NOTE_TOO_EARLY in note_titles(fresh_only)
    assert NOTE_BRANCH_LEFT not in note_titles(fresh_only)


@pytest.mark.asyncio
async def test_the_first_answer_is_dated_by_the_newcomer_who_has_waited_longest(async_session):
    await _network(async_session)
    seed = Seed()
    for number, ago in ((1, 30), (2, 10)):
        seed.card(100 * number, ALPHA, phone(number))
        seed.visit(100 * number, days_ago(ago), ALPHA, staff=ANNA)
    await _save(async_session, seed)

    (note,) = notes_titled(await build(async_session), NOTE_TOO_EARLY)

    earlier, later = (f'{days_ago(ago) + timedelta(days=RETURN_DAYS + 1):%d.%m.%Y}' for ago in (30, 10))
    assert earlier in note['text']
    assert later not in note['text']


@pytest.mark.asyncio
async def test_a_branch_that_left_is_judged_by_its_last_day_and_its_old_clients_are_not_new_elsewhere(async_session):
    left_on = days_ago(100)
    await _network(async_session, beta={'reporting_end_date': left_on})
    seed = Seed()
    # Ninety days fit before the branch left: an answer.
    seed.card(200, BETA, phone(1))
    seed.visits(200, [days_ago(200), days_ago(170)], BETA, staff=BORIS)
    # They do not: the branch's silence after its last day is no answer, whatever the calendar says.
    seed.card(201, BETA, phone(2))
    seed.visit(201, days_ago(150), BETA, staff=BORIS)
    # An old client of the branch that left, who moved to one that stayed.
    seed.card(202, BETA, phone(3))
    seed.visit(202, days_ago(300), BETA, staff=BORIS)
    seed.card(102, ALPHA, phone(3))
    seed.visit(102, days_ago(50), ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)
    the_unanswered_only = await build(async_session, start=days_ago(160), end=days_ago(140))

    assert masters(payload) == {BORIS: (2, 1, 1, 1)}
    assert NOTE_BRANCH_LEFT in note_titles(payload)
    # Nobody to wait for: telling the owner to pick an earlier period would send them after an answer that never comes.
    assert masters(the_unanswered_only) == {BORIS: (1, 0, 0, 0)}
    assert NOTE_BRANCH_LEFT in note_titles(the_unanswered_only)
    assert NOTE_TOO_EARLY not in note_titles(the_unanswered_only)


@pytest.mark.asyncio
async def test_a_visit_outside_a_branch_reporting_window_neither_makes_somebody_old_nor_counts_as_a_return(
    async_session,
):
    await _network(
        async_session,
        alpha={'reporting_start_date': days_ago(200)},
        beta={'reporting_end_date': days_ago(100)},
    )
    seed = Seed()
    # A test record left before the branch opened: counted, it would make a newcomer an old client.
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [days_ago(300), days_ago(150)], ALPHA, staff=ANNA)
    # A visit after the other branch was handed over, inside the days to come back: not the network's any more.
    seed.card(200, ALPHA, phone(2))
    seed.visit(200, days_ago(150), ALPHA, staff=ANNA)
    seed.card(201, BETA, phone(2))
    seed.visit(201, days_ago(80), BETA, staff=BORIS)
    await _save(async_session, seed)

    payload = await build(async_session)

    assert masters(payload) == {ANNA: (2, 2, 0, 0)}


@pytest.mark.asyncio
async def test_a_first_visit_without_a_master_gets_a_row_of_its_own_that_claims_no_return_to_a_master(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [days_ago(150), days_ago(120)], ALPHA)
    await _save(async_session, seed)

    (row,) = table_rows(await build(async_session), 'new_clients_by_master')

    assert (row['staff_id'], row['staff_name'], row['back'], row['back_to_master']) == (None, NO_MASTER, 1, None)


def _says_where_the_branch_is(payload):
    """Whether the masters' table carries the column that places a master against the branch, or a cell of it."""
    masters_table = table(payload, 'new_clients_by_master')
    return ('to_master_vs_branch' in {column['key'] for column in masters_table['columns']}
            or any('to_master_vs_branch' in row for row in masters_table['rows']))


async def _seed_two_masters(session):
    """Alpha: Anna with two newcomers, one of them back to her; Vera with one who never returned."""
    await _network(session)
    session.add(Staff(id=VERA, name='Vera', position='Барбер', company_id=ALPHA))
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [days_ago(150), days_ago(120)], ALPHA, staff=ANNA)
    seed.card(101, ALPHA, phone(2))
    seed.visit(101, days_ago(150), ALPHA, staff=ANNA)
    seed.card(102, ALPHA, phone(3))
    seed.visit(102, days_ago(150), ALPHA, staff=VERA)
    await _save(session, seed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('chosen', 'shown', 'new'),
    [(ANNA, {ANNA: (2, 2, 1, 1)}, 2), (frozenset({ANNA, VERA}), {ANNA: (2, 2, 1, 1), VERA: (1, 1, 0, 0)}, 3)],
)
async def test_under_a_staff_filter_only_the_chosen_masters_newcomers_are_counted_and_no_branch_is_shown(
    async_session, chosen, shown, new
):
    await _seed_two_masters(async_session)

    payload = await build(async_session, staff_id=chosen)

    assert masters(payload) == shown
    assert cards(payload)['Новых клиентов'] == new
    assert table_rows(payload, 'new_clients_ladder')[0]['clients'] == new
    # The branch would be the chosen masters' own numbers under the name of what they are compared with.
    assert table_rows(payload, 'new_clients_by_branch') == []
    assert not _says_where_the_branch_is(payload)


@pytest.mark.asyncio
async def test_without_a_staff_filter_the_branch_row_adds_its_masters_up(async_session):
    await _seed_two_masters(async_session)

    payload = await build(async_session)

    (branch,) = table_rows(payload, 'new_clients_by_branch')
    assert (branch['company_id'], branch['new'], branch['judged'], branch['back']) == (ALPHA, 3, 3, 1)
    assert [row['clients'] for row in table_rows(payload, 'new_clients_ladder')][:3] == [3, 1, 0]


@pytest.mark.asyncio
async def test_no_card_takes_a_number_that_contradicts_the_branch_row(async_session):
    await _network(async_session)
    seed = Seed()
    # Four different counts, so that a card fed with its neighbour's number cannot pass: 5 newcomers still waiting,
    # and of the judged ones some back to their master, some back to nobody in particular, the rest never.
    to_master, elsewhere = 12, 6
    for number in range(MIN_SHARE_CLIENTS):
        seed.card(1000 + number, ALPHA, phone(1000 + number))
        seed.visit(1000 + number, days_ago(150), ALPHA, staff=ANNA)
        if number < to_master + elsewhere:
            seed.visit(1000 + number, days_ago(120), ALPHA, staff=ANNA if number < to_master else None)
    for number in range(5):
        seed.card(2000 + number, ALPHA, phone(2000 + number))
        seed.visit(2000 + number, days_ago(10), ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)

    (branch,) = table_rows(payload, 'new_clients_by_branch')
    assert (branch['new'], branch['judged'], branch['back'], branch['back_to_master']) == (
        MIN_SHARE_CLIENTS + 5, MIN_SHARE_CLIENTS, to_master + elsewhere, to_master
    )
    assert branch['back_range'] and branch['back_to_master_range']
    assert cards(payload) == {
        'Новых клиентов': branch['new'],
        f'Из них {RETURN_DAYS} дней прошло': branch['judged'],
        f'Вернулись за {RETURN_DAYS} дней': branch['back'],
        'Вернулись к тому же мастеру': branch['back_to_master'],
        'Вернулись, %': branch['back_pct'],
        'Вернулись, от–до %': branch['back_range'],
        'К тому же мастеру, %': branch['back_to_master_pct'],
        'К тому же мастеру, от–до %': branch['back_to_master_range'],
    }


@pytest.mark.asyncio
async def test_each_master_is_compared_with_his_own_branch_and_gets_a_word_only_with_a_share(async_session):
    gleb = 22
    await _network(async_session)
    async_session.add_all([
        Staff(id=VERA, name='Vera', position='Барбер', company_id=ALPHA),
        Staff(id=gleb, name='Gleb', position='Барбер', company_id=BETA),
    ])
    seed = Seed()
    card = 1000
    # (branch, master, newcomers, back to the same master, back to a colleague). Alpha keeps few newcomers with
    # their master and Beta most of them, so the whole network's share lies inside Anna's range and her branch's
    # does not; most of Vera's come back, but to Anna. Alpha's many first visits without a master have nobody to
    # come back to: counted into the branch's share, they would bring it down into Vera's range.
    without_a_master = 100
    for company, staff, newcomers, to_master, to_colleague in (
        (ALPHA, ANNA, 40, 22, 0), (ALPHA, VERA, 40, 1, 30), (ALPHA, None, without_a_master, 0, 0),
        (BETA, BORIS, 100, 80, 0), (BETA, gleb, 5, 5, 0),
    ):
        for number in range(newcomers):
            card += 1
            seed.card(card, company, phone(card))
            seed.visit(card, days_ago(150), company, staff=staff)
            if number < to_master:
                seed.visit(card, days_ago(120), company, staff=staff)
            elif number < to_master + to_colleague:
                seed.visit(card, days_ago(120), company, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)

    words = {row['staff_id']: row['to_master_vs_branch'] for row in table_rows(payload, 'new_clients_by_master')}
    assert words == {ANNA: ABOVE_BRANCH, VERA: BELOW_BRANCH, BORIS: LIKE_BRANCH, gleb: None, None: None}
    alpha = next(row for row in table_rows(payload, 'new_clients_by_branch') if row['company_id'] == ALPHA)
    assert (alpha['judged'], alpha['back_to_master']) == (80 + without_a_master, 23)
    assert alpha['back_to_master_pct'] == pytest.approx(100 * 23 / 80, abs=0.1)


@pytest.mark.asyncio
async def test_a_master_gets_a_share_only_when_enough_of_their_newcomers_can_be_judged(async_session):
    await _network(async_session)
    seed = Seed()
    for number in range(MIN_SHARE_CLIENTS):
        seed.card(1000 + number, ALPHA, phone(1000 + number))
        seed.visits(1000 + number, [days_ago(150), days_ago(120)][: 2 if number % 2 else 1], ALPHA, staff=ANNA)
    for number in range(MIN_SHARE_CLIENTS - 1):
        seed.card(2000 + number, BETA, phone(2000 + number))
        seed.visits(2000 + number, [days_ago(150), days_ago(120)], BETA, staff=BORIS)
    await _save(async_session, seed)

    everybody = await build(async_session)
    rows = {row['staff_id']: row for row in table_rows(everybody, 'new_clients_by_master')}

    assert rows[ANNA]['back_pct'] == rows[ANNA]['back_to_master_pct'] == 50
    assert rows[ANNA]['back_range'] and rows[ANNA]['back_to_master_range']
    # Everybody came back to Boris, and a hundred per cent of too few people is still not printed.
    assert (rows[BORIS]['back'], rows[BORIS]['back_pct'], rows[BORIS]['back_range']) == (
        MIN_SHARE_CLIENTS - 1, None, None
    )
    # The cards carry a range exactly where they carry a share: the whole selection has enough people, Boris alone not.
    of_boris = await build(async_session, staff_id=BORIS)
    shares = ('Вернулись, %', 'Вернулись, от–до %', 'К тому же мастеру, %', 'К тому же мастеру, от–до %')
    empty = [cards(shown)[label] is None for shown in (everybody, of_boris) for label in shares]
    assert empty == [False] * 4 + [True] * 4


# --- the months of the first visit -------------------------------------------------------------------------------


def months(payload):
    """The months' table as `{month: (new, judged, back)}`."""
    return {
        row['month_key']: (row['new'], row['judged'], row['back'])
        for row in table_rows(payload, 'new_clients_by_month')
    }


@pytest.mark.asyncio
async def test_the_months_add_up_to_the_total_and_a_month_nobody_came_in_keeps_its_row(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [date(2026, 1, 16), date(2026, 2, 10)], ALPHA, staff=ANNA)
    seed.card(101, ALPHA, phone(2))
    seed.visit(101, date(2026, 1, 31), ALPHA, staff=ANNA)
    seed.card(102, BETA, phone(3))
    seed.visit(102, date(2026, 5, 6), BETA, staff=BORIS)
    await _save(async_session, seed)

    payload = await build(async_session, start=date(2026, 1, 1), end=date(2026, 12, 31))

    # The axis has no hole in it and stops at today: a month that has not begun has no newcomers to show.
    assert months(payload) == {
        '2026-01': (2, 2, 1), '2026-02': (0, 0, 0), '2026-03': (0, 0, 0), '2026-04': (0, 0, 0),
        '2026-05': (1, 0, 0), '2026-06': (0, 0, 0),
    }
    assert sum(new for new, _, _ in months(payload).values()) == cards(payload)['Новых клиентов']


@pytest.mark.asyncio
async def test_a_period_that_cuts_a_month_counts_only_its_own_days_of_that_month(async_session):
    await _network(async_session)
    seed = Seed()
    for number, first_day in enumerate((date(2026, 1, 16), date(2026, 1, 31), date(2026, 2, 1))):
        seed.card(100 + number, ALPHA, phone(number))
        seed.visit(100 + number, first_day, ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session, start=date(2026, 1, 20), end=date(2026, 2, 28))

    # Taken as whole months, January would show a newcomer the cards and the masters of the period do not have.
    assert months(payload) == {'2026-01': (1, 1, 0), '2026-02': (1, 1, 0)}
    assert cards(payload)['Новых клиентов'] == 2


async def _seed_months(session, newcomers_by_first_day):
    await _network(session)
    seed = Seed()
    card = 1000
    for first_day, newcomers in newcomers_by_first_day.items():
        for number in range(newcomers):
            card += 1
            seed.card(card, ALPHA, phone(card))
            seed.visits(card, [first_day, first_day + timedelta(days=20)][: 2 if number % 2 else 1], ALPHA, staff=ANNA)
    await _save(session, seed)


@pytest.mark.asyncio
async def test_the_line_of_months_repeats_the_table_and_is_drawn_only_when_two_months_have_a_share(async_session):
    january, february, march = date(2026, 1, 16), date(2026, 2, 10), date(2026, 3, 5)
    await _seed_months(
        async_session, {january: MIN_SHARE_CLIENTS, february: MIN_SHARE_CLIENTS - 1, march: MIN_SHARE_CLIENTS}
    )

    payload = await build(async_session, start=date(2026, 1, 1), end=date(2026, 3, 31))
    one_month_with_a_share = await build(async_session, start=date(2026, 1, 1), end=date(2026, 2, 28))

    (chart,) = payload['charts']
    rows = table_rows(payload, 'new_clients_by_month')
    assert [series['data'] for series in chart['datasets']] == [
        [row['back_pct'] for row in rows], [row['back_to_master_pct'] for row in rows]
    ]
    # February has too few newcomers for a share: a gap in the line, not a point.
    assert [value is None for value in chart['datasets'][0]['data']] == [False, True, False]
    assert len(chart['labels']) == len(rows)
    # One point is not a line.
    assert one_month_with_a_share['charts'] == []


# --- who is shown what -------------------------------------------------------------------------------------------

CHAIR = 105  # the staff row `seed_portal` gives the barber's login


@pytest.fixture
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


@pytest_asyncio.fixture
async def portal(async_session, client, login_required, freeze_now):
    """The seeded network (`seed_portal`) with newcomers of two masters of Alpha, behind a client that logs in."""
    freeze_now(NOW)
    await seed_portal(async_session)
    seed = Seed()
    seed._appointment = 5000
    seed.card(500, ALPHA, phone(1), name='Newcomer Of Anna')
    seed.visits(500, [days_ago(150), days_ago(120)], ALPHA, staff=ANNA)
    seed.card(501, ALPHA, phone(2), name='Newcomer Of The Chair')
    seed.visit(501, days_ago(150), ALPHA, staff=CHAIR)
    await _save(async_session, seed)
    await async_session.commit()
    return client


async def report(portal, who):
    response = await portal.get(
        REPORT,
        params={
            # Around the first visits seeded here only: `seed_portal`'s own clients first came later.
            'report_id': 'new_clients_by_master', 'start_date': days_ago(160).isoformat(),
            'end_date': days_ago(140).isoformat(),
        },
        headers=_auth(who),
    )
    assert response.status_code == 200, response.text
    return response


@pytest.mark.asyncio
async def test_a_barber_is_shown_their_own_newcomers_and_neither_a_colleague_nor_the_branch(portal):
    payload = (await report(portal, 'barber')).json()['data']

    assert masters(payload) == {CHAIR: (1, 1, 0, 0)}
    assert cards(payload)['Новых клиентов'] == 1
    assert table_rows(payload, 'new_clients_by_branch') == []
    assert not _says_where_the_branch_is(payload)


@pytest.mark.asyncio
async def test_a_manager_reads_every_master_of_the_branch_and_no_client_is_named(portal):
    response = await report(portal, 'manager')
    payload = response.json()['data']

    assert masters(payload) == {ANNA: (1, 1, 1, 1), CHAIR: (1, 1, 0, 0)}
    assert [row['new'] for row in table_rows(payload, 'new_clients_by_branch')] == [2]
    assert _says_where_the_branch_is(payload)
    assert 'Newcomer' not in response.text
    assert phone(1).lstrip('+') not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize('old_id', ['retention_3_6_12', 'client_cohorts', 'month_return'])
async def test_a_link_to_the_retired_report_on_the_return_of_new_clients_opens_this_one(portal, old_id):
    response = await portal.get(
        REPORT,
        params={'report_id': old_id, 'start_date': days_ago(160).isoformat(), 'end_date': days_ago(140).isoformat()},
        headers=_auth('manager'),
    )

    assert response.status_code == 200, response.text
    data = response.json()['data']
    assert (data['report_id'], data['requested_report_id']) == ('new_clients_by_master', old_id)
    assert masters(data) == {ANNA: (1, 1, 1, 1), CHAIR: (1, 1, 0, 0)}
