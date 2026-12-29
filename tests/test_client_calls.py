"""The call log of the «Клиенты» lists: what a mark stores, when it hides a client and returns them, who may mark."""

import json
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update

import auth_deps
from client_calls import ClientNotListed, cancel_call_mark, record_call_mark
from client_statuses import (
    CALL_BOOKED_HIDE_DAYS,
    CALL_CALLBACK_MAX_DAYS,
    CALL_NO_ANSWER_LIMIT,
    CALL_NO_ANSWER_RETRY_DAYS,
    LISTED_STATUSES,
    call_return_day,
    fetch_client_status_counters,
    fetch_client_status_list,
    load_call_marks,
    load_client_people,
    no_answer_streak,
)
from models import ClientCallMark, Company, PortalAuditEvent, PortalUser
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
    _switch_lists,
    _user,
    days_ago,
    seed_portal,
    visit_days,
)

CALLS = '/dashboard/clients/calls'
LIST = '/dashboard/clients/list'
LISTS_DENIED = 'Client lists are not allowed for this role'
NOT_LISTED = 'Client is not in the lists of your branches'
CANCEL_DENIED = 'Only the author can cancel a call mark, on the day it was made'
PHONE = '79160000001'


def later(days: int):
    """The same hour of the branch day `days` after `TODAY`."""
    return NOW + timedelta(days=days)


def day(days: int):
    return TODAY + timedelta(days=days)


# --- the rule ----------------------------------------------------------------------------------------------------
# The numbers are the defaults the call log was built with (29.12.2026); the owner may change them, and a change of a
# constant without him fails here.


def test_a_client_who_said_they_booked_is_asked_again_in_thirty_days():
    assert CALL_BOOKED_HIDE_DAYS == 30
    assert call_return_day('booked', TODAY) == day(30)


def test_an_unanswered_call_is_repeated_in_two_days_and_the_third_in_a_row_is_the_last():
    assert (CALL_NO_ANSWER_RETRY_DAYS, CALL_NO_ANSWER_LIMIT) == (2, 3)
    assert call_return_day('no_answer', TODAY) == day(2)
    assert call_return_day('no_answer', TODAY, earlier=['no_answer']) == day(2)
    assert call_return_day('no_answer', TODAY, earlier=['no_answer', 'no_answer']) is None
    assert call_return_day('no_answer', TODAY, earlier=['no_answer'] * 5) is None


def test_any_other_outcome_starts_the_count_of_unanswered_calls_anew():
    assert no_answer_streak(['no_answer', 'no_answer', 'callback', 'no_answer']) == 1
    assert call_return_day('no_answer', TODAY, earlier=['no_answer', 'no_answer', 'callback']) == day(2)
    assert call_return_day('no_answer', TODAY, earlier=['no_answer', 'callback', 'no_answer']) == day(2)


def test_a_refusal_has_no_day_to_come_back_on():
    assert call_return_day('refused', TODAY) is None


def test_a_callback_is_set_for_a_day_from_tomorrow_to_the_limit():
    assert CALL_CALLBACK_MAX_DAYS == 90
    assert call_return_day('callback', TODAY, callback_day=day(1)) == day(1)
    assert call_return_day('callback', TODAY, callback_day=day(90)) == day(90)
    for wrong in (None, TODAY, day(-1), day(91)):
        with pytest.raises(ValueError):
            call_return_day('callback', TODAY, callback_day=wrong)


@pytest.mark.parametrize('outcome', ['booked', 'no_answer', 'refused'])
def test_a_day_sent_with_an_outcome_that_has_none_is_refused_rather_than_dropped(outcome):
    with pytest.raises(ValueError):
        call_return_day(outcome, TODAY, callback_day=day(3))


def test_an_outcome_the_rule_does_not_know_is_refused():
    with pytest.raises(ValueError):
        call_return_day('called', TODAY)


# --- marks and the list ------------------------------------------------------------------------------------------

COOLING = 100  # card of the client the tests call: three visits, the latest 40 days ago


async def _cooling_client(session):
    await _network(session)
    seed = Seed()
    seed.card(COOLING, ALPHA, f'+{PHONE}', name='Cooling Client')
    seed.visits(COOLING, visit_days(30, 3, 40), ALPHA, staff=11)
    await _save(session, seed)


async def _mark(session, outcome, *, on=0, callback=None, client_id=COOLING, user=None, branches=NETWORK):
    return await record_call_mark(
        session, branches, client_id=client_id, outcome=outcome, callback_day=callback, actor_user_id=user,
        factual_at=later(on),
    )


async def _row(session, *, on=0, client_id=COOLING, branches=NETWORK, viewer=None):
    """The list row of a client on a day, whichever status they hold by then; `None` — they are in no list."""
    for status in LISTED_STATUSES:
        data = await fetch_client_status_list(
            session, branches, status, viewer_user_id=viewer, factual_at=later(on)
        )
        for row in data['rows']:
            if row['client_id'] == client_id:
                return row
    return None


async def _hidden(session, **where):
    return (await _row(session, **where))['call']['hidden']


async def _marks(session):
    return (await session.scalars(select(ClientCallMark).order_by(ClientCallMark.id))).all()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('outcome', 'callback', 'back_in'),
    [('booked', None, 30), ('callback', day(5), 5), ('no_answer', None, 2)],
)
async def test_a_marked_client_is_out_of_the_list_until_the_exact_day_and_comes_back_with_what_was_marked(
    async_session, outcome, callback, back_in
):
    await _cooling_client(async_session)

    state = await _mark(async_session, outcome, callback=callback)

    assert (state['hidden'], state['return_on']) == (True, day(back_in).isoformat())
    assert await _hidden(async_session, on=back_in - 1) is True
    back = (await _row(async_session, on=back_in))['call']
    assert (back['hidden'], back['outcome'], back['mark_day']) == (False, outcome, TODAY.isoformat())
    assert await _hidden(async_session, on=back_in + 20) is False


@pytest.mark.asyncio
async def test_a_refusal_keeps_the_client_out_until_they_come_again(async_session):
    await _cooling_client(async_session)

    state = await _mark(async_session, 'refused')

    assert (state['hidden'], state['return_on']) == (True, None)
    assert await _hidden(async_session, on=200) is True


@pytest.mark.asyncio
async def test_the_third_unanswered_call_in_a_row_keeps_the_client_out_until_they_come_again(async_session):
    await _cooling_client(async_session)

    await _mark(async_session, 'no_answer', on=0)
    second = await _mark(async_session, 'no_answer', on=2)
    assert (second['attempts'], second['return_on']) == (2, day(4).isoformat())
    third = await _mark(async_session, 'no_answer', on=4)

    assert (third['attempts'], third['return_on'], third['hidden']) == (3, None, True)
    assert await _hidden(async_session, on=150) is True
    # What each mark hides until is stored on it: the earlier two are not rewritten by the third.
    assert [mark.return_on for mark in await _marks(async_session)] == [day(2), day(4), None]


@pytest.mark.asyncio
async def test_a_callback_between_unanswered_calls_starts_their_count_anew(async_session):
    await _cooling_client(async_session)
    await _mark(async_session, 'no_answer', on=0)
    await _mark(async_session, 'no_answer', on=2)
    await _mark(async_session, 'callback', on=4, callback=day(6))

    state = await _mark(async_session, 'no_answer', on=6)

    assert (state['attempts'], state['return_on']) == (1, day(8).isoformat())


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['refused', 'booked', 'no_answer'])
async def test_a_new_visit_brings_the_client_back_whatever_was_marked(async_session, outcome):
    await _cooling_client(async_session)
    await _mark(async_session, outcome)
    seed = Seed()
    seed._appointment = 1000
    seed.visit(COOLING, day(1), ALPHA, staff=11)
    await _save(async_session, seed)

    row = await _row(async_session, on=1)

    assert row['call'] is None
    # The mark is history, not gone: the report on calls still counts it.
    assert len(await _marks(async_session)) == 1


@pytest.mark.asyncio
async def test_a_new_visit_ends_the_marks_in_a_list_that_also_holds_people_who_left_earlier(async_session):
    # The read of marks starts at the oldest latest visit among the people listed, so with a neighbour who left
    # before the marked client's pause began the old mark is read again — and must still say nothing.
    await _cooling_client(async_session)
    seed = Seed()
    seed._appointment = 1000
    seed.card(101, ALPHA, '+79160000009')
    seed.visits(101, visit_days(30, 3, 60), ALPHA, staff=11)
    await _save(async_session, seed)
    await _mark(async_session, 'refused')
    seed = Seed()
    seed._appointment = 2000
    seed.visit(COOLING, day(1), ALPHA, staff=11)
    await _save(async_session, seed)

    people = await load_client_people(async_session, NETWORK, factual_at=later(1))

    assert sorted(person.client_id for person in people) == [COOLING, 101]
    assert await load_call_marks(async_session, people) == {}


@pytest.mark.asyncio
async def test_the_latest_mark_of_a_pause_decides(async_session):
    await _cooling_client(async_session)
    await _mark(async_session, 'refused')

    state = await _mark(async_session, 'callback', callback=day(3))

    assert (state['outcome'], state['return_on']) == ('callback', day(3).isoformat())
    assert await _hidden(async_session, on=3) is False


@pytest.mark.asyncio
async def test_a_mark_stores_who_made_it_when_and_what_the_server_knew_about_the_person(async_session):
    await _cooling_client(async_session)
    async_session.add(_user(3, 'manager'))
    await async_session.flush()

    await _mark(async_session, 'no_answer', user=3)

    [mark] = await _marks(async_session)
    assert (mark.portal_account_id, mark.solo_branch_id, mark.person_key) == (1, 0, PHONE)
    assert (mark.client_id, mark.company_id) == (COOLING, ALPHA)
    assert (mark.outcome, mark.return_on) == ('no_answer', day(2))
    assert (mark.status, mark.visit_days, mark.days_since, mark.rhythm_days, mark.last_visit) == (
        'cooling', 3, 40, None, days_ago(40)
    )
    assert (mark.marked_at, mark.mark_day) == (NOW, TODAY)
    assert (mark.author_user_id, mark.author_name) == (3, 'manager name')


@pytest.mark.asyncio
async def test_a_mark_is_made_for_the_person_with_their_visits_in_every_branch_of_the_network(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, f'+{PHONE}')
    seed.card(200, BETA, PHONE)
    seed.visits(100, visit_days(30, 4, 70), ALPHA, staff=11)
    seed.visit(200, days_ago(40), BETA, staff=21)
    await _save(async_session, seed)
    listed = await _row(async_session, client_id=200)

    await _mark(async_session, 'booked', client_id=200, branches=[BETA])

    [mark] = await _marks(async_session)
    # The same numbers the list row shows: the history is the person's, not the card's.
    assert (mark.visit_days, mark.days_since, mark.rhythm_days) == (
        listed['visits'], listed['days_since'], listed['rhythm_days']
    ) == (5, 40, 30)
    assert mark.company_id == BETA
    assert await _hidden(async_session, client_id=200) is True


@pytest.mark.asyncio
async def test_the_same_phone_in_another_network_is_not_touched_by_a_mark(async_session):
    await _cooling_client(async_session)
    seed = Seed()
    seed._appointment = 1000
    seed.card(300, FOREIGN, PHONE)
    seed.visits(300, visit_days(30, 3, 40), FOREIGN)
    await _save(async_session, seed)

    await _mark(async_session, 'refused')

    assert await _hidden(async_session) is True
    theirs = await _row(async_session, client_id=300, branches=[FOREIGN])
    assert theirs['call'] is None
    # And the other way round: their mark is theirs.
    await _mark(async_session, 'no_answer', client_id=300, branches=[FOREIGN])
    assert [mark.portal_account_id for mark in await _marks(async_session)] == [1, 2]
    assert (await _row(async_session))['call']['outcome'] == 'refused'


@pytest.mark.asyncio
async def test_a_card_of_another_network_does_not_mark_the_callers_client_with_the_same_phone(async_session):
    await _cooling_client(async_session)
    seed = Seed()
    seed._appointment = 1000
    seed.card(300, FOREIGN, PHONE)
    seed.visits(300, visit_days(30, 3, 40), FOREIGN)
    await _save(async_session, seed)

    with pytest.raises(ClientNotListed):
        await _mark(async_session, 'refused', client_id=300)

    assert await _marks(async_session) == []


@pytest.mark.asyncio
async def test_a_card_without_a_phone_is_marked_as_a_person_of_its_own(async_session):
    await _network(async_session)
    seed = Seed()
    for card in (100, 101):
        seed.card(card, ALPHA, None)
        seed.visits(card, visit_days(30, 3, 40), ALPHA)
    await _save(async_session, seed)

    await _mark(async_session, 'refused', client_id=101)

    assert [mark.person_key for mark in await _marks(async_session)] == ['card:101']
    assert (await _row(async_session, client_id=100))['call'] is None
    assert await _hidden(async_session, client_id=101) is True


@pytest.mark.asyncio
async def test_marks_change_no_counter_and_the_list_says_how_many_it_hides(async_session):
    await _cooling_client(async_session)
    seed = Seed()
    seed._appointment = 1000
    seed.card(101, ALPHA, '+79160000002')
    seed.visits(101, visit_days(30, 3, 45), ALPHA)
    await _save(async_session, seed)
    before = await fetch_client_status_counters(async_session, NETWORK, factual_at=NOW)

    await _mark(async_session, 'refused')

    assert await fetch_client_status_counters(async_session, NETWORK, factual_at=NOW) == before
    cooling = await fetch_client_status_list(async_session, NETWORK, 'cooling', factual_at=NOW)
    assert (cooling['total'], cooling['hidden'], len(cooling['rows'])) == (2, 1, 2)
    # Back in the list: no longer counted as hidden, though the mark is still told.
    await _mark(async_session, 'no_answer', client_id=101)
    in_two_days = await fetch_client_status_list(async_session, NETWORK, 'cooling', factual_at=later(2))
    assert in_two_days['hidden'] == 1


@pytest.mark.asyncio
async def test_the_list_says_which_days_a_callback_can_be_set_for(async_session):
    await _cooling_client(async_session)

    data = await fetch_client_status_list(async_session, NETWORK, 'cooling', factual_at=NOW)

    assert data['callback_days'] == {'min': day(1).isoformat(), 'max': day(CALL_CALLBACK_MAX_DAYS).isoformat()}
    # A day the list offered is a day the mark takes.
    await _mark(async_session, 'callback', callback=day(CALL_CALLBACK_MAX_DAYS))


@pytest.mark.asyncio
async def test_a_cancelled_mark_leaves_what_the_earlier_marks_of_the_pause_said(async_session):
    await _cooling_client(async_session)
    await _mark(async_session, 'no_answer', on=0, user=None)
    wrong = await _mark(async_session, 'refused', on=2, user=None)

    state = await cancel_call_mark(
        async_session, NETWORK, mark_id=wrong['mark_id'], actor_user_id=None, factual_at=later(2)
    )

    assert (state['outcome'], state['attempts'], state['hidden']) == ('no_answer', 1, False)
    assert (await _row(async_session, on=2))['call'] == state
    assert [mark.outcome for mark in await _marks(async_session)] == ['no_answer']


@pytest.mark.asyncio
async def test_cancelling_the_only_mark_leaves_the_client_as_if_never_called(async_session):
    await _cooling_client(async_session)
    only = await _mark(async_session, 'refused')

    state = await cancel_call_mark(async_session, NETWORK, mark_id=only['mark_id'], actor_user_id=None, factual_at=NOW)

    assert state is None
    assert (await _row(async_session))['call'] is None


@pytest.mark.asyncio
async def test_a_client_of_a_branch_outside_any_network_is_marked_and_unmarked_apart_from_the_same_phone_in_a_network(
    async_session,
):
    unbound = 9
    await _cooling_client(async_session)
    async_session.add(Company(id=unbound, title='Unbound', group_id=1))
    seed = Seed()
    seed._appointment = 1000
    seed.card(900, unbound, PHONE)
    seed.visits(900, visit_days(30, 3, 40), unbound)
    await _save(async_session, seed)
    theirs = {'client_id': 900, 'branches': [unbound]}

    await _mark(async_session, 'no_answer', **theirs)
    # The network's client with the same phone is called a day later: the latest mark of that phone anywhere.
    await _mark(async_session, 'booked', on=1)
    wrong = await _mark(async_session, 'refused', on=2, **theirs)

    assert [(mark.portal_account_id, mark.solo_branch_id) for mark in await _marks(async_session)] == [
        (None, unbound), (1, 0), (None, unbound),
    ]
    assert await _hidden(async_session, on=2, **theirs) is True

    state = await cancel_call_mark(
        async_session, [unbound], mark_id=wrong['mark_id'], actor_user_id=None, factual_at=later(2)
    )

    # Back in the list with what their own earlier mark said, not with the network's.
    assert (state['outcome'], state['hidden']) == ('no_answer', False)
    assert (await _row(async_session, on=2, **theirs))['call'] == state
    assert (await _row(async_session, on=2))['call']['outcome'] == 'booked'


# --- routes ------------------------------------------------------------------------------------------------------
# `seed_portal`: a regular client in each branch (cards 100 in ALPHA, 200 in BETA) and one in the foreign network (300).


@pytest.fixture
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


@pytest_asyncio.fixture
async def portal(async_session, client, login_required, freeze_now):
    freeze_now(NOW)
    await seed_portal(async_session)
    return client


async def _post(portal, who, client_id=100, outcome='no_answer', **more):
    return await portal.post(CALLS, json={'client_id': client_id, 'outcome': outcome, **more}, headers=_auth(who))


async def _cancel(portal, who, mark_id):
    return await portal.delete(f'{CALLS}/{mark_id}', headers=_auth(who))


async def _listed(portal, who, client_id=100):
    response = await portal.get(LIST, params={'status': 'regular'}, headers=_auth(who))
    assert response.status_code == 200, response.text
    data = response.json()['data']
    return data, next(row for row in data['rows'] if row['client_id'] == client_id)


@pytest.mark.asyncio
async def test_whoever_may_open_the_lists_marks_a_client_of_their_branch_and_the_list_hides_them(
    portal, async_session
):
    response = await _post(portal, 'manager')

    assert response.status_code == 200, response.text
    call = response.json()['data']['call']
    assert (call['outcome'], call['hidden'], call['author'], call['can_cancel']) == (
        'no_answer', True, 'manager name', True
    )
    data, row = await _listed(portal, 'manager')
    assert (data['hidden'], row['call']) == (1, call)
    [mark] = await _marks(async_session)
    assert (mark.author_user_id, mark.company_id, mark.status, mark.mark_day) == (3, ALPHA, 'regular', TODAY)


@pytest.mark.asyncio
async def test_a_client_outside_the_callers_branches_or_network_cannot_be_marked(portal, async_session):
    other_branch = await _post(portal, 'manager', client_id=200)
    other_network = await _post(portal, 'owner', client_id=300)
    nobody = await _post(portal, 'owner', client_id=999)

    assert [response.status_code for response in (other_branch, other_network, nobody)] == [404, 404, 404]
    # One answer for «not yours» and «no such client»: the refusal does not say which cards exist. The page compares
    # the text word for word to tell a list that is behind from a route that is not served.
    assert {response.json()['detail'] for response in (other_branch, other_network, nobody)} == {NOT_LISTED}
    assert await _marks(async_session) == []


@pytest.mark.asyncio
async def test_marking_is_closed_to_the_same_roles_the_lists_are_closed_to(portal, async_session):
    for who in ('admin', 'barber'):
        response = await _post(portal, who)
        assert (response.status_code, response.json()['detail']) == (403, LISTS_DENIED)

    await _switch_lists(portal, 'admin', True)

    assert (await _post(portal, 'admin')).status_code == 200
    assert (await _post(portal, 'barber')).status_code == 403
    await _switch_lists(portal, 'manager', False)
    assert (await _post(portal, 'manager')).status_code == 403
    assert [mark.author_user_id for mark in await _marks(async_session)] == [4]


@pytest.mark.asyncio
async def test_a_role_that_lost_the_lists_cannot_cancel_its_own_mark_either(portal, async_session):
    mark_id = (await _post(portal, 'manager')).json()['data']['call']['mark_id']
    await _switch_lists(portal, 'manager', False)

    response = await _cancel(portal, 'manager', mark_id)

    assert (response.status_code, response.json()['detail']) == (403, LISTS_DENIED)
    assert len(await _marks(async_session)) == 1


@pytest.mark.asyncio
async def test_the_demo_login_neither_marks_nor_cancels(portal, async_session):
    mark_id = (await _post(portal, 'owner')).json()['data']['call']['mark_id']

    marked = await _post(portal, 'demo')
    cancelled = await _cancel(portal, 'demo', mark_id)

    assert [response.status_code for response in (marked, cancelled)] == [403, 403]
    assert len(await _marks(async_session)) == 1


@pytest.mark.asyncio
async def test_a_mark_is_cancelled_by_its_author_on_the_day_it_was_made_and_by_nobody_else(
    portal, async_session, freeze_now
):
    mark_id = (await _post(portal, 'manager', outcome='refused')).json()['data']['call']['mark_id']

    by_the_owner = await _cancel(portal, 'owner', mark_id)
    freeze_now(later(1))
    next_day = await _cancel(portal, 'manager', mark_id)

    assert [(response.status_code, response.json()['detail']) for response in (by_the_owner, next_day)] == [
        (403, CANCEL_DENIED), (403, CANCEL_DENIED),
    ]
    assert len(await _marks(async_session)) == 1
    freeze_now(NOW)

    same_day = await _cancel(portal, 'manager', mark_id)

    assert (same_day.status_code, same_day.json()['data']) == (200, {'call': None})
    assert await _marks(async_session) == []
    _, row = await _listed(portal, 'manager')
    assert row['call'] is None


@pytest.mark.asyncio
async def test_the_list_offers_the_cancel_only_to_the_author_and_only_on_the_day(portal, freeze_now):
    await _post(portal, 'manager')

    assert (await _listed(portal, 'manager'))[1]['call']['can_cancel'] is True
    assert (await _listed(portal, 'owner'))[1]['call']['can_cancel'] is False
    freeze_now(later(1))
    assert (await _listed(portal, 'manager'))[1]['call']['can_cancel'] is False


@pytest.mark.asyncio
async def test_a_later_correction_is_a_new_mark_by_anybody_who_holds_the_list(portal, async_session, freeze_now):
    await _post(portal, 'manager', outcome='refused')
    freeze_now(later(1))

    response = await _post(portal, 'owner', outcome='callback', callback_day=day(3).isoformat())

    call = response.json()['data']['call']
    assert (call['outcome'], call['return_on'], call['author']) == ('callback', day(3).isoformat(), 'owner name')
    assert [(mark.outcome, mark.author_user_id) for mark in await _marks(async_session)] == [
        ('refused', 3), ('callback', 1),
    ]


@pytest.mark.asyncio
async def test_a_mark_of_a_branch_the_caller_cannot_open_is_not_there_for_them(portal, async_session):
    mark_id = (await _post(portal, 'owner', client_id=200)).json()['data']['call']['mark_id']

    theirs = await _cancel(portal, 'manager', mark_id)
    missing = await _cancel(portal, 'manager', mark_id + 100)

    assert [(response.status_code, response.json()['detail']) for response in (theirs, missing)] == [
        (404, 'Call mark not found'), (404, 'Call mark not found'),
    ]
    assert len(await _marks(async_session)) == 1


@pytest.mark.asyncio
async def test_a_cancelled_mark_leaves_a_record_that_names_nobody(portal, async_session):
    mark_id = (await _post(portal, 'manager', outcome='refused')).json()['data']['call']['mark_id']

    await _cancel(portal, 'manager', mark_id)

    events = (await async_session.scalars(select(PortalAuditEvent))).all()
    assert [(event.action, event.actor_user_id, event.portal_account_id, event.target_type, event.target_id)
            for event in events] == [('client_call.cancelled', 3, 1, 'client_call_mark', str(mark_id))]
    assert events[0].metadata_json == {
        'outcome': 'refused', 'status': 'regular', 'company_id': ALPHA, 'mark_day': TODAY.isoformat(),
    }
    assert PHONE not in json.dumps(events[0].metadata_json)


@pytest.mark.asyncio
async def test_a_callback_needs_a_day_ahead_and_the_other_outcomes_take_none(portal, async_session):
    without_a_day = await _post(portal, 'manager', outcome='callback')
    today = await _post(portal, 'manager', outcome='callback', callback_day=TODAY.isoformat())
    too_far = await _post(portal, 'manager', outcome='callback', callback_day=day(91).isoformat())
    stray_day = await _post(portal, 'manager', outcome='booked', callback_day=day(3).isoformat())

    assert [response.status_code for response in (without_a_day, today, too_far, stray_day)] == [400] * 4
    assert await _marks(async_session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'body',
    [
        {'client_id': 100, 'outcome': 'called'},
        {'client_id': 100},
        {'outcome': 'refused'},
        {'client_id': 2**31, 'outcome': 'refused'},
        {'client_id': 100, 'outcome': 'callback', 'callback_day': 'tomorrow'},
    ],
)
async def test_a_body_that_is_not_a_mark_is_refused_before_anything_is_read(portal, async_session, body):
    response = await portal.post(CALLS, json=body, headers=_auth('manager'))

    assert response.status_code == 422
    assert await _marks(async_session) == []


@pytest.mark.asyncio
async def test_a_mark_outlives_the_account_of_its_author_and_still_says_who_called(portal, async_session):
    await _post(portal, 'manager', outcome='refused')

    await async_session.execute(delete(PortalUser).where(PortalUser.id == 3))
    await async_session.commit()

    _, row = await _listed(portal, 'owner')
    assert (row['call']['outcome'], row['call']['author']) == ('refused', 'manager name')


@pytest.mark.asyncio
async def test_a_mark_by_an_account_without_a_name_names_nobody_rather_than_showing_its_email(portal, async_session):
    # The list is open to rank-and-file staff, who see no account e-mail anywhere else in the portal.
    await async_session.execute(update(PortalUser).where(PortalUser.id == 3).values(full_name=None))
    await async_session.commit()
    email = await async_session.scalar(select(PortalUser.email).where(PortalUser.id == 3))

    marked = await _post(portal, 'manager', outcome='refused')
    listed = await portal.get(LIST, params={'status': 'regular'}, headers=_auth('owner'))

    [mark] = await _marks(async_session)
    assert (mark.author_user_id, mark.author_name) == (3, None)
    assert marked.json()['data']['call']['author'] is None
    assert email and email not in marked.text and email not in listed.text


@pytest.mark.asyncio
async def test_a_platform_admin_marks_in_the_network_it_named(portal, async_session):
    response = await portal.post(
        CALLS, json={'client_id': 300, 'outcome': 'refused'},
        headers=_auth('platform_admin', **{'X-Portal-Account-Id': '2'}),
    )

    assert response.status_code == 200, response.text
    assert [(mark.portal_account_id, mark.company_id, mark.author_user_id) for mark in await _marks(async_session)] == [
        (2, FOREIGN, 6),
    ]


@pytest.mark.asyncio
async def test_neither_the_answer_to_a_mark_nor_its_refusal_carries_a_name_or_a_phone(portal):
    marked = await _post(portal, 'manager')
    refused = await _post(portal, 'manager', client_id=200)

    for response in (marked, refused):
        assert 'Regular' not in response.text and '7916' not in response.text
