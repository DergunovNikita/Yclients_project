"""Report «Постоянные клиенты по мастерам»: which visits are a regular's, whose, what followed, who sees what."""

from datetime import timedelta

import pytest
import pytest_asyncio

import auth_deps
from client_statuses import REGULAR_MIN_VISITS, PersonVisit
from models import Staff
from report_helpers import cards, note_titles, table, table_rows
from report_payload import NO_MASTER, ReportRequest
from reports_new_clients import (
    ABOVE_BRANCH,
    BELOW_BRANCH,
    LIKE_BRANCH,
    MIN_SHARE_CLIENTS,
    RETURN_DAYS,
    Tally,
    against_branch,
)
from reports_regular_clients import (
    NOTE_BRANCH_LEFT,
    NOTE_NO_VISITS,
    NOTE_TOO_EARLY,
    RegularTally,
    RegularVisit,
    build_regular_clients_by_master,
    regular_visits_of,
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

# --- the rule ----------------------------------------------------------------------------------------------------

START = days_ago(1000)
GAP = 30
# The day of the visit that makes a regular in `history()`, counted from `START`.
MADE_REGULAR = GAP * (REGULAR_MIN_VISITS - 1)


def seen(days_after, staff=ANNA, company=ALPHA):
    return PersonVisit(START + timedelta(days=days_after), company, staff)


def history(days=REGULAR_MIN_VISITS, **whose):
    """Visit days `GAP` days apart from `START`; by default the last one is the first visit of a regular."""
    return [seen(GAP * number, **whose) for number in range(days)]


def regular(visits, *, period=(START, TODAY), yesterday=TODAY, left_on=None):
    return regular_visits_of(visits, *period, yesterday, left_on or {})


def test_a_visit_counts_from_the_one_that_makes_a_regular_and_none_before_it():
    visits = history(REGULAR_MIN_VISITS + 1)

    assert [visit.day for visit in regular(visits)] == [visits[-2].day, visits[-1].day]
    assert regular(history(REGULAR_MIN_VISITS - 1)) == []


def test_two_visits_of_one_day_are_one_day_and_the_earlier_one_names_the_master():
    a_day_short = [*history(REGULAR_MIN_VISITS - 1), seen(MADE_REGULAR - GAP, staff=VERA)]

    # Counted as a day of its own, the second visit of a day would make a regular one visit too early.
    assert regular(a_day_short) == []
    (visit,) = regular([*a_day_short, seen(MADE_REGULAR, staff=VERA), seen(MADE_REGULAR)])
    assert (visit.staff_id, visit.gap_days) == (VERA, GAP)


def test_history_before_the_period_and_in_another_branch_makes_the_regular_and_dates_the_gap():
    late = MADE_REGULAR + 400
    visits = [*history(REGULAR_MIN_VISITS - 1, company=BETA, staff=BORIS), seen(late)]

    (visit,) = regular(visits, period=(START + timedelta(days=late - 1), TODAY))

    assert (visit.company_id, visit.staff_id, visit.gap_days) == (ALPHA, ANNA, late - (MADE_REGULAR - GAP))


def test_a_visit_outside_the_period_is_history_or_a_return_but_never_a_row():
    visits = history(REGULAR_MIN_VISITS + 2)
    middle = visits[-2].day

    (visit,) = regular(visits, period=(middle, middle))

    assert (visit.day, visit.back) == (middle, True)


def test_a_visit_on_the_last_day_to_come_back_is_a_return_and_one_a_day_later_is_not():
    in_time = regular([*history(), seen(MADE_REGULAR + RETURN_DAYS)])[0]
    late = regular([*history(), seen(MADE_REGULAR + RETURN_DAYS + 1)])[0]

    assert (in_time.back, late.back) == (True, False)


def test_no_visit_is_judged_before_its_days_to_come_back_are_over_even_if_the_client_already_came():
    visits = [*history(), seen(MADE_REGULAR + 10)]
    last_day_of_the_window = visits[-2].day + timedelta(days=RETURN_DAYS)

    early = regular(visits, yesterday=last_day_of_the_window - timedelta(days=1))[0]
    in_time = regular(visits, yesterday=last_day_of_the_window)[0]

    # Counting the early ones as returned would fill the share with the quick and leave the slow for later.
    assert (early.judged, early.back, early.back_to_master) == (False, False, False)
    assert (in_time.judged, in_time.back, in_time.back_to_master) == (True, True, True)


def test_a_visit_to_a_branch_that_left_is_judged_by_the_last_day_of_that_branch():
    visits = [*history(), seen(MADE_REGULAR + 10)]
    a_day_too_early = visits[-2].day + timedelta(days=RETURN_DAYS - 1)

    assert not regular(visits, left_on={ALPHA: a_day_too_early})[0].judged
    # Another branch leaving says nothing about the visits of this one.
    assert regular(visits, left_on={BETA: START})[0].judged


def test_coming_back_to_another_master_is_a_return_to_the_network_but_not_to_the_master():
    to_another = regular([*history(), seen(MADE_REGULAR + 30, staff=VERA)])[0]
    then_to_the_same = regular([*history(), seen(MADE_REGULAR + 30, staff=VERA), seen(MADE_REGULAR + 60)])[0]
    to_the_same_too_late = regular(
        [*history(), seen(MADE_REGULAR + 30, staff=VERA), seen(MADE_REGULAR + RETURN_DAYS + 1)]
    )[0]

    to_the_same_then_another = regular([*history(), seen(MADE_REGULAR + 30), seen(MADE_REGULAR + 60, staff=VERA)])[0]

    assert (to_another.back, to_another.back_to_master) == (True, False)
    assert then_to_the_same.back_to_master
    assert (to_the_same_too_late.back, to_the_same_too_late.back_to_master) == (True, False)
    # Whoever the client saw last within the days, they did come back to the master.
    assert to_the_same_then_another.back_to_master


def test_a_visit_without_a_master_is_never_a_return_to_the_master():
    visit = regular([*history(staff=None), seen(MADE_REGULAR + 20, staff=None)])[0]

    assert (visit.back, visit.back_to_master) == (True, False)


def _counted(gap_days=GAP, judged=True, back=False, staff=ANNA):
    """A visit; one with a master that was followed by a return was followed by a return to that master."""
    to_master = back and staff is not None
    return RegularVisit(TODAY, ALPHA, staff, gap_days, judged=judged, back=back, back_to_master=to_master)


def _tally(*clients):
    """A tally of clients, each given as the list of their visits."""
    tally = RegularTally()
    for visits in clients:
        tally.add_client(visits)
    return tally


def _bounds(cells, key='back_range'):
    return tuple(int(bound) for bound in cells[key].split('–'))


def test_the_cycle_is_the_middle_gap_so_one_client_back_after_two_years_does_not_move_it():
    tally = _tally(*([_counted(gap_days)] for gap_days in [GAP] * (MIN_SHARE_CLIENTS - 1) + [700]))

    assert tally.cells()['cycle_days'] == GAP


def test_the_cycle_needs_the_minimum_of_visits_but_not_their_days_to_come_back():
    few = _tally(*([_counted()] for _ in range(MIN_SHARE_CLIENTS - 1)))
    fresh = _tally(*([_counted(judged=False)] for _ in range(MIN_SHARE_CLIENTS)))

    assert few.cells()['cycle_days'] is None
    # A gap is known on the day of the visit: the newest period has a cycle before it has a share.
    assert (fresh.cells()['cycle_days'], fresh.cells()['back_pct']) == (GAP, None)


def _wider(cells, than, key):
    (low, high), (other_low, other_high) = _bounds(cells, key), _bounds(than, key)
    return low < other_low and other_high < high


def test_the_same_visits_of_fewer_clients_get_a_wider_range_and_one_visit_per_client_gets_the_newcomers_one():
    visits = 36
    strangers = _tally(*([_counted(back=number % 2 == 0)] for number in range(visits)))
    thrice = _tally(*([_counted(back=client % 2 == 0)] * 3 for client in range(visits // 3)))
    nine_times = _tally(*([_counted(back=client % 2 == 0)] * 9 for client in range(visits // 9)))
    newcomers = Tally(judged=visits, with_master=visits, back=visits // 2, back_to_master=visits // 2)

    assert {tally.cells()['back_pct'] for tally in (strangers, thrice, nine_times)} == {50}
    for key in ('back_range', 'back_to_master_range'):
        # One visit per client is an independent trial each: the range a newcomers' share of the same size gets.
        assert strangers.cells()[key] == newcomers.cells()[key]
        assert _wider(thrice.cells(), than=strangers.cells(), key=key)
        assert _wider(nine_times.cells(), than=thrice.cells(), key=key)


def test_a_visit_that_is_no_part_of_a_share_is_no_part_of_its_range():
    clients = range(40)
    thrice = _tally(*([_counted(back=client % 2 == 0)] * 3 for client in clients))
    and_one_waiting = _tally(*([*[_counted(back=client % 2 == 0)] * 3, _counted(judged=False)] for client in clients))
    and_one_without_a_master = _tally(*(
        [*[_counted(back=client % 2 == 0)] * 3, _counted(back=client % 2 == 0, staff=None)] for client in clients
    ))

    # Counted as one more visit of the client, it would widen a range it has nothing to do with.
    assert and_one_waiting.cells()['back_range'] == thrice.cells()['back_range']
    assert and_one_waiting.cells()['back_to_master_range'] == thrice.cells()['back_to_master_range']
    assert and_one_without_a_master.cells()['back_to_master_range'] == thrice.cells()['back_to_master_range']


def test_one_visit_without_a_return_does_not_make_a_range_surer_than_the_share_everybody_reached():
    loyal = [[_counted(back=True)] * 12 for _ in range(3)]
    everybody = _tally(*loyal)
    one_miss = _tally([_counted(), *loyal[0][1:]], *loyal[1:])
    as_many_strangers = _tally(*([_counted(back=True)] for _ in range(36)))

    # The worse result of the same three clients must not come out above a branch the better one is not told from.
    assert _bounds(one_miss.cells())[0] <= _bounds(everybody.cells())[0]
    assert _bounds(everybody.cells())[0] < _bounds(as_many_strangers.cells())[0]


def test_a_master_is_not_told_from_the_branch_by_many_visits_of_a_few_clients():
    branch = _tally(*([_counted(back=number < 60)] for number in range(200)))
    four_clients = _tally(*([_counted(back=client < 2)] * 10 for client in range(4)))
    forty_clients = _tally(*([_counted(back=number < 20)] for number in range(40)))

    # Half of either master's visits were followed by a return to them, against under a third in the branch.
    assert four_clients.cells()['back_to_master_pct'] == forty_clients.cells()['back_to_master_pct'] == 50
    assert against_branch(forty_clients, branch) == ABOVE_BRANCH
    assert against_branch(four_clients, branch) == LIKE_BRANCH


# --- whose visit it is -------------------------------------------------------------------------------------------

# Three visit days that make nobody a regular yet, and the two that follow: the fourth and a return to it.
BEFORE = [days_ago(300), days_ago(270), days_ago(240)]
FOURTH, FIFTH = days_ago(200), days_ago(170)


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
    return await build_regular_clients_by_master(request(session, **scope))


def masters(payload):
    """The masters' table as `{staff_id: (clients, visits, judged, back, back to the master)}`."""
    return {
        row['staff_id']: (row['clients'], row['visits'], row['judged'], row['back'], row['back_to_master'])
        for row in table_rows(payload, 'regular_clients_by_master')
    }


def phone(number: int) -> str:
    return f'+7918{number:07d}'


@pytest.mark.asyncio
async def test_a_person_with_cards_in_two_branches_is_a_regular_by_the_visits_to_both(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.card(200, BETA, phone(1).lstrip('+'))
    seed.visits(100, BEFORE[:2], ALPHA, staff=ANNA)
    seed.visits(200, [BEFORE[2], FOURTH, FIFTH], BETA, staff=BORIS)
    await _save(async_session, seed)

    payload = await build(async_session)

    # Counted by the card, neither branch would have seen the person often enough.
    assert masters(payload) == {BORIS: (1, 2, 2, 1, 1)}
    assert cards(payload)['Постоянных клиентов'] == 1


@pytest.mark.asyncio
async def test_a_regular_of_two_branches_is_a_client_of_both_and_each_branch_counts_only_its_own_visits(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.card(200, BETA, phone(1))
    seed.visits(100, [*BEFORE, FOURTH], ALPHA, staff=ANNA)
    seed.visit(200, FIFTH, BETA, staff=BORIS)
    await _save(async_session, seed)

    payload = await build(async_session)

    branches = {
        row['company_id']: (row['clients'], row['visits']) for row in table_rows(payload, 'regular_clients_by_branch')
    }
    # The branches add up to more clients than the card, but never to more visits.
    assert branches == {ALPHA: (1, 1), BETA: (1, 1)}
    assert (cards(payload)['Постоянных клиентов'], cards(payload)['Их визитов']) == (1, 2)


@pytest.mark.asyncio
async def test_visits_to_a_branch_the_viewer_cannot_open_are_history_and_returns_but_not_rows(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(200, BETA, phone(1))
    seed.visits(200, BEFORE, BETA, staff=BORIS)
    seed.card(100, ALPHA, phone(1))
    seed.visit(100, FOURTH, ALPHA, staff=ANNA)
    seed.visit(200, FIFTH, BETA, staff=BORIS)
    await _save(async_session, seed)

    payload = await build(async_session, branches=[ALPHA])

    assert masters(payload) == {ANNA: (1, 1, 1, 1, 0)}
    assert [row['company_id'] for row in table_rows(payload, 'regular_clients_by_branch')] == [ALPHA]


@pytest.mark.asyncio
async def test_the_same_phone_in_another_network_is_somebody_else(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(300, FOREIGN, phone(1))
    seed.visits(300, BEFORE, FOREIGN)
    seed.card(100, ALPHA, phone(1))
    seed.visit(100, FOURTH, ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)

    assert masters(payload) == {}
    assert NOTE_NO_VISITS in note_titles(payload)


@pytest.mark.asyncio
async def test_a_no_show_is_not_a_visit_day(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, BEFORE[:2], ALPHA, staff=ANNA)
    seed.visit(100, BEFORE[2], ALPHA, staff=ANNA, attendance=0)
    seed.visits(100, [FOURTH, FIFTH], ALPHA, staff=ANNA)
    await _save(async_session, seed)

    # Only the last day is the fourth the client really came on.
    assert masters(await build(async_session)) == {ANNA: (1, 1, 1, 0, 0)}


@pytest.mark.asyncio
async def test_only_the_visit_days_of_the_period_are_rows_its_first_and_last_day_included(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [*BEFORE, FOURTH, FIFTH, days_ago(140)], ALPHA, staff=ANNA)
    await _save(async_session, seed)

    both = await build(async_session, start=FOURTH, end=FIFTH)
    neither = await build(async_session, start=FOURTH + timedelta(days=1), end=FIFTH - timedelta(days=1))

    assert masters(both) == {ANNA: (1, 2, 2, 2, 2)}
    assert masters(neither) == {}
    assert NOTE_NO_VISITS not in note_titles(both)


@pytest.mark.asyncio
async def test_a_fresh_visit_is_counted_but_out_of_the_returned_until_its_days_are_over(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    # The last day to come back after the newest visit is today, and today is not over.
    seed.visits(100, [*BEFORE, days_ago(RETURN_DAYS + 1), days_ago(RETURN_DAYS)], ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)
    fresh_only = await build(async_session, start=days_ago(RETURN_DAYS))

    assert masters(payload) == {ANNA: (1, 2, 1, 1, 1)}
    assert NOTE_TOO_EARLY not in note_titles(payload)
    assert masters(fresh_only) == {ANNA: (1, 1, 0, 0, 0)}
    assert NOTE_TOO_EARLY in note_titles(fresh_only)
    assert NOTE_BRANCH_LEFT not in note_titles(fresh_only)


@pytest.mark.asyncio
async def test_a_branch_that_left_is_judged_by_its_last_day_and_its_visits_stay_the_history_of_its_clients(
    async_session,
):
    left_on = days_ago(100)
    await _network(async_session, beta={'reporting_end_date': left_on})
    seed = Seed()
    # Ninety days after the fourth visit fit before the branch left; after the fifth they do not, and the visit
    # after the handover is not the network's any more.
    seed.card(200, BETA, phone(1))
    seed.visits(200, [*BEFORE, FOURTH, days_ago(150), days_ago(80)], BETA, staff=BORIS)
    # An old client of the branch that left, who moved to one that stayed: a regular there from the first visit.
    seed.card(201, BETA, phone(2))
    seed.visits(201, BEFORE, BETA, staff=BORIS)
    seed.card(101, ALPHA, phone(2))
    seed.visit(101, days_ago(150), ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)
    the_unanswered_only = await build(async_session, start=days_ago(160), end=days_ago(140), branches=[BETA])

    assert masters(payload) == {BORIS: (1, 2, 1, 1, 1), ANNA: (1, 1, 1, 0, 0)}
    assert NOTE_BRANCH_LEFT in note_titles(payload)
    # Nobody to wait for: telling the owner it is too early would send them after an answer that never comes.
    assert masters(the_unanswered_only) == {BORIS: (1, 1, 0, 0, 0)}
    assert NOTE_BRANCH_LEFT in note_titles(the_unanswered_only)
    assert NOTE_TOO_EARLY not in note_titles(the_unanswered_only)


@pytest.mark.asyncio
async def test_a_record_left_before_the_branch_opened_makes_nobody_a_regular(async_session):
    await _network(async_session, alpha={'reporting_start_date': days_ago(350)})
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [days_ago(400), *BEFORE[:2], FOURTH], ALPHA, staff=ANNA)
    await _save(async_session, seed)

    assert masters(await build(async_session)) == {}


@pytest.mark.asyncio
async def test_visits_without_a_master_get_a_row_of_their_own_that_claims_no_return_to_a_master(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [*BEFORE, FOURTH, FIFTH], ALPHA)
    await _save(async_session, seed)

    (row,) = table_rows(await build(async_session), 'regular_clients_by_master')

    assert (row['staff_id'], row['staff_name'], row['visits'], row['back'], row['back_to_master']) == (
        None, NO_MASTER, 2, 1, None
    )


def _says_where_the_branch_is(payload):
    """Whether the masters' table carries the column that places a master against the branch, or a cell of it."""
    masters_table = table(payload, 'regular_clients_by_master')
    return ('to_master_vs_branch' in {column['key'] for column in masters_table['columns']}
            or any('to_master_vs_branch' in row for row in masters_table['rows']))


async def _seed_two_masters(session):
    """Alpha: one regular who went from Anna to Vera, and one who stays with Vera."""
    await _network(session)
    session.add(Staff(id=VERA, name='Vera', position='Барбер', company_id=ALPHA))
    seed = Seed()
    seed.card(100, ALPHA, phone(1))
    seed.visits(100, [*BEFORE, FOURTH], ALPHA, staff=ANNA)
    seed.visit(100, FIFTH, ALPHA, staff=VERA)
    seed.card(101, ALPHA, phone(2))
    seed.visits(101, [*BEFORE, FOURTH, FIFTH], ALPHA, staff=VERA)
    await _save(session, seed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('chosen', 'shown', 'clients', 'visits'),
    [
        (ANNA, {ANNA: (1, 1, 1, 1, 0)}, 1, 1),
        (frozenset({ANNA, VERA}), {ANNA: (1, 1, 1, 1, 0), VERA: (2, 3, 3, 1, 1)}, 2, 4),
    ],
)
async def test_under_a_staff_filter_only_the_visits_to_the_chosen_masters_are_counted_and_no_branch_is_shown(
    async_session, chosen, shown, clients, visits
):
    await _seed_two_masters(async_session)

    payload = await build(async_session, staff_id=chosen)

    assert masters(payload) == shown
    assert (cards(payload)['Постоянных клиентов'], cards(payload)['Их визитов']) == (clients, visits)
    # The branch would be the chosen masters' own numbers under the name of what they are compared with.
    assert table_rows(payload, 'regular_clients_by_branch') == []
    assert not _says_where_the_branch_is(payload)


@pytest.mark.asyncio
async def test_the_branch_adds_its_masters_visits_up_and_counts_a_client_of_two_masters_once(async_session):
    await _seed_two_masters(async_session)

    payload = await build(async_session)

    (branch,) = table_rows(payload, 'regular_clients_by_branch')
    assert (branch['clients'], branch['visits'], branch['judged'], branch['back'], branch['back_to_master']) == (
        2, 4, 4, 2, 1
    )
    assert sum(row['clients'] for row in table_rows(payload, 'regular_clients_by_master')) == 3
    assert _says_where_the_branch_is(payload)


# The period that holds the fourth visits of `_seed_regulars` and none of the returns to them.
THE_FOURTH_ONLY = {'start': FOURTH - timedelta(days=5), 'end': FOURTH + timedelta(days=5)}


def _seed_regulars(seed, first_card, company, staff, people, to_master=0, elsewhere=0, colleague=None):
    """Regulars whose fourth visit was with `staff`: `to_master` of them came back to them, `elsewhere` to `colleague`.

    The returns are visits of regulars themselves, on the day `FIFTH`.
    """
    for number in range(people):
        card = first_card + number
        seed.card(card, company, phone(card))
        seed.visits(card, [*BEFORE, FOURTH], company, staff=staff)
        if number < to_master:
            seed.visit(card, FIFTH, company, staff=staff)
        elif number < to_master + elsewhere:
            seed.visit(card, FIFTH, company, staff=colleague)


@pytest.mark.asyncio
async def test_no_card_takes_a_number_that_contradicts_the_branch_row(async_session):
    await _network(async_session)
    seed = Seed()
    # Different counts everywhere, so that a card fed with its neighbour's number cannot pass: of the judged
    # visits some were followed by a return to the master, some by a return to nobody in particular, the rest by
    # none; the returns are visits of regulars themselves, and five more visits are too fresh for an answer.
    to_master, elsewhere, fresh = 12, 6, 5
    _seed_regulars(seed, 1000, ALPHA, ANNA, MIN_SHARE_CLIENTS, to_master, elsewhere)
    for number in range(fresh):
        seed.card(2000 + number, ALPHA, phone(2000 + number))
        seed.visits(2000 + number, [*BEFORE, days_ago(10)], ALPHA, staff=ANNA)
    await _save(async_session, seed)

    payload = await build(async_session)

    (branch,) = table_rows(payload, 'regular_clients_by_branch')
    returns = to_master + elsewhere
    assert (branch['clients'], branch['visits'], branch['judged'], branch['back'], branch['back_to_master']) == (
        MIN_SHARE_CLIENTS + fresh, MIN_SHARE_CLIENTS + returns + fresh, MIN_SHARE_CLIENTS + returns, returns, to_master
    )
    assert branch['back_range'] and branch['back_to_master_range']
    # Most visits came forty days after the previous one; the returns sooner, the fresh ones much later.
    assert branch['cycle_days'] == (FOURTH - BEFORE[2]).days
    assert cards(payload) == {
        'Постоянных клиентов': branch['clients'],
        'Их визитов': branch['visits'],
        f'Из них {RETURN_DAYS} дней прошло': branch['judged'],
        f'Визитов с возвратом за {RETURN_DAYS} дней': branch['back'],
        'Визитов с возвратом к тому же мастеру': branch['back_to_master'],
        'С возвратом, %': branch['back_pct'],
        'С возвратом, от–до %': branch['back_range'],
        'К тому же мастеру, %': branch['back_to_master_pct'],
        'К тому же мастеру, от–до %': branch['back_to_master_range'],
        'Цикл стрижки, дней': branch['cycle_days'],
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
    # Alpha keeps few regulars with their master and Beta most of them, so the whole network's share lies inside
    # Anna's range and her branch's does not; most of Vera's come back, but to Anna. Alpha's many visits without a
    # master have nobody to come back to: counted into the branch's share, they would bring it down into Vera's range.
    without_a_master = 100
    _seed_regulars(seed, 1000, ALPHA, ANNA, 40, to_master=22)
    _seed_regulars(seed, 2000, ALPHA, VERA, 40, to_master=1, elsewhere=30, colleague=ANNA)
    _seed_regulars(seed, 3000, ALPHA, None, without_a_master)
    _seed_regulars(seed, 4000, BETA, BORIS, 100, to_master=80)
    _seed_regulars(seed, 5000, BETA, gleb, 5, to_master=5)
    await _save(async_session, seed)

    payload = await build(async_session, **THE_FOURTH_ONLY)

    words = {row['staff_id']: row['to_master_vs_branch'] for row in table_rows(payload, 'regular_clients_by_master')}
    assert words == {ANNA: ABOVE_BRANCH, VERA: BELOW_BRANCH, BORIS: LIKE_BRANCH, gleb: None, None: None}
    alpha = next(row for row in table_rows(payload, 'regular_clients_by_branch') if row['company_id'] == ALPHA)
    assert (alpha['judged'], alpha['back_to_master']) == (80 + without_a_master, 23)
    assert alpha['back_to_master_pct'] == pytest.approx(100 * 23 / 80, abs=0.1)


# --- who is shown what -------------------------------------------------------------------------------------------

CHAIR = 105  # the staff row `seed_portal` gives the barber's login


@pytest.fixture
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


@pytest_asyncio.fixture
async def portal(async_session, client, login_required, freeze_now):
    """The seeded network (`seed_portal`) with a regular of each of two masters of Alpha, behind a login."""
    freeze_now(NOW)
    await seed_portal(async_session)
    seed = Seed()
    seed._appointment = 5000
    seed.card(500, ALPHA, phone(1), name='Regular Of Anna')
    seed.visits(500, [*BEFORE, FOURTH, FIFTH], ALPHA, staff=ANNA)
    seed.card(501, ALPHA, phone(2), name='Regular Of The Chair')
    seed.visits(501, [*BEFORE, FOURTH, FIFTH], ALPHA, staff=CHAIR)
    await _save(async_session, seed)
    await async_session.commit()
    return client


async def report(portal, who):
    response = await portal.get(
        REPORT,
        params={
            # Around the visits seeded here only: `seed_portal`'s own regulars came later.
            'report_id': 'regular_clients_by_master', 'start_date': (FOURTH - timedelta(days=5)).isoformat(),
            'end_date': (FIFTH + timedelta(days=5)).isoformat(),
        },
        headers=_auth(who),
    )
    assert response.status_code == 200, response.text
    return response


@pytest.mark.asyncio
async def test_a_barber_is_shown_the_visits_to_their_own_chair_and_neither_a_colleague_nor_the_branch(portal):
    payload = (await report(portal, 'barber')).json()['data']

    assert masters(payload) == {CHAIR: (1, 2, 2, 1, 1)}
    assert cards(payload)['Постоянных клиентов'] == 1
    assert table_rows(payload, 'regular_clients_by_branch') == []
    assert not _says_where_the_branch_is(payload)


@pytest.mark.asyncio
async def test_a_manager_reads_every_master_of_the_branch_and_no_client_is_named(portal):
    response = await report(portal, 'manager')
    payload = response.json()['data']

    assert masters(payload) == {ANNA: (1, 2, 2, 1, 1), CHAIR: (1, 2, 2, 1, 1)}
    assert [row['visits'] for row in table_rows(payload, 'regular_clients_by_branch')] == [4]
    assert _says_where_the_branch_is(payload)
    assert 'Regular Of' not in response.text
    assert phone(1).lstrip('+') not in response.text
