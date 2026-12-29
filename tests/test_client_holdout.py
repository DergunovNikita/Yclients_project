"""«Каждый пятый без звонка»: who is left out of the «Клиенты» lists, for how long, and who may turn the switch."""

from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

import auth_deps
from client_calls import (
    ClientNotListed,
    cancel_call_mark,
    fetch_call_holdout,
    record_call_mark,
    switch_call_holdout,
)
from client_statuses import (
    CALL_HOLDOUT_DAYS,
    CALL_HOLDOUT_SHARE,
    LISTED_STATUSES,
    ClientPerson,
    classify,
    cooling_entry_day,
    fetch_client_status_counters,
    fetch_client_status_list,
    holdout_drawn,
    holdout_start,
    is_held,
)
from models import ClientCallHoldout, ClientCallMark, Company, PortalAuditEvent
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
    visit_days,
)

CALLS = '/dashboard/clients/calls'
LIST = '/dashboard/clients/list'
STATUSES = '/dashboard/clients/statuses'
SWITCH = '/dashboard/clients/holdout'
NOT_LISTED = 'Client is not in the lists of your branches'
SWITCH_DENIED = 'Not allowed to switch the call holdout'


def later(days: int):
    """The same hour of the branch day `days` after `TODAY`."""
    return NOW + timedelta(days=days)


def day(days: int) -> date:
    return TODAY + timedelta(days=days)


def phone_for(
    drawn: bool, last_visit: date, switched_on: date, *, network: int | None = 1, solo_branch: int = 0, skip: int = 0
) -> str:
    """A phone whose pause beginning on `last_visit` is (or is not) drawn by a switch turned on on `switched_on`.

    `skip` gives the next such phone. None of them is a phone `seed_portal` gives its own clients: the same phone
    would be the same person.
    """
    found = (
        phone
        for phone in (f'7916{number:07d}' for number in range(1001, 2000))
        if holdout_drawn((network, solo_branch, phone), last_visit, switched_on) is drawn
    )
    for _ in range(skip):
        next(found)
    return next(found)


# The switch of the tests of `is_held` alone: turned on long before the pauses below cool off.
LONG_ON = days_ago(100)


def person(last_days_ago: int, *, visits: int = 3, rhythm: int | None = None, drawn: bool = True) -> ClientPerson:
    last_visit = days_ago(last_days_ago)
    return ClientPerson(
        key=(1, 0, phone_for(drawn, last_visit, LONG_ON)), status='cooling', visit_days=visits,
        last_visit=last_visit, days_since=last_days_ago, rhythm_days=rhythm, company_id=ALPHA, staff_id=None,
        client_id=1, booked_date=None,
    )


# --- the rule ----------------------------------------------------------------------------------------------------
# One in five for sixty days is what the owner ordered on 29.12.2026: a constant changed without him fails here.


def test_every_fifth_is_left_without_a_call_for_sixty_days():
    assert (CALL_HOLDOUT_SHARE, CALL_HOLDOUT_DAYS) == (5, 60)


def test_the_draw_of_a_pause_never_changes_between_two_readings_or_two_processes():
    # Python's own `hash()` of a string differs from process to process: a held client would come and go with every
    # restart of the server. The pinned answers are those of the digest of the person, the visit day and the day
    # the switch was turned on: a digest changed while a switch is on would draw its people anew in mid-count.
    key = (1, 0, '79160000001')
    switched_on = date(2026, 2, 1)

    drawn_days = [
        offset for offset in range(40) if holdout_drawn(key, date(2026, 1, 1) + timedelta(days=offset), switched_on)
    ]

    assert drawn_days == [4, 9, 11, 14, 16, 26, 28, 31, 32, 34]


def test_a_new_visit_draws_the_person_again_and_the_same_phone_elsewhere_is_drawn_on_its_own():
    last_visit = date(2026, 1, 11)
    switched_on = date(2026, 2, 1)
    phones = [f'7916{number:07d}' for number in range(200)]

    by_day = {
        holdout_drawn((1, 0, '79160000001'), last_visit + timedelta(days=offset), switched_on) for offset in range(30)
    }
    other_network = [holdout_drawn((2, 0, phone), last_visit, switched_on) for phone in phones]
    solo_branch = [holdout_drawn((None, 9, phone), last_visit, switched_on) for phone in phones]

    assert by_day == {True, False}
    ours = [holdout_drawn((1, 0, phone), last_visit, switched_on) for phone in phones]
    assert other_network != ours and solo_branch != ours


def test_about_one_pause_in_five_is_drawn():
    # 20 000 made-up people of one day: a fifth is 4 000, and chance alone moves it by some 60 either way.
    people = 20_000
    last_visit = date(2026, 3, 1)

    drawn = sum(holdout_drawn((1, 0, f'79{number:09d}'), last_visit, date(2026, 4, 1)) for number in range(people))

    assert 0.185 < drawn / people < 0.215


def test_a_switch_turned_on_again_on_another_day_draws_anew_instead_of_keeping_the_same_people():
    # Kept, the draw of the first stretch would compare people it hid from the calls with people who were called
    # meanwhile. Drawn anew, only about a fifth of those left without a call the first time is left again.
    last_visit = date(2026, 3, 1)
    keys = [(1, 0, f'79{number:09d}') for number in range(20_000)]

    first = {key for key in keys if holdout_drawn(key, last_visit, date(2026, 4, 1))}
    again = {key for key in keys if holdout_drawn(key, last_visit, date(2026, 4, 8))}

    assert 0.17 < len(first & again) / len(first) < 0.23


@pytest.mark.parametrize(('visits', 'gap'), [(2, 21), (2, 200), (3, 100), (4, 30), (6, 25), (6, 7), (6, 120)])
def test_the_days_begin_on_the_first_day_the_status_rule_reads_the_pause_as_cooling(visits, gap):
    # The day has its own arithmetic over the ladder `classify` reads: a day off holds people a day early or late.
    def status_on(the_day):
        return classify(visits, visit_days(gap, visits), the_day)[0]

    rhythm = classify(visits, visit_days(gap, visits), TODAY)[1]

    entered = cooling_entry_day(visits, rhythm, TODAY)

    assert status_on(entered) == 'cooling'
    assert status_on(entered - timedelta(days=1)) in ('starting', 'regular', 'returned')
    # Switched on long before: the days begin with the status.
    assert holdout_start(visits, rhythm, TODAY, switched_on=TODAY - timedelta(days=400)) == entered


@pytest.mark.parametrize(('visits', 'gap'), [(3, 40), (6, 25), (6, 120)])
def test_a_pause_that_was_already_lost_when_the_switch_was_turned_on_takes_no_part(visits, gap):
    def status_on(the_day):
        return classify(visits, visit_days(gap, visits), the_day)[0]

    rhythm = classify(visits, visit_days(gap, visits), TODAY)[1]
    first_lost_day = next(the_day for the_day in map(day, range(400)) if status_on(the_day) == 'lost')
    last_at_risk_day = first_lost_day - timedelta(days=1)

    # Still «под риском» on the day of switching on: the days count from that day.
    assert holdout_start(visits, rhythm, TODAY, switched_on=last_at_risk_day) == last_at_risk_day
    assert holdout_start(visits, rhythm, TODAY, switched_on=first_lost_day) is None


def test_somebody_seen_once_never_cools_off_and_is_never_held():
    assert cooling_entry_day(1, None, TODAY) is None
    assert holdout_start(1, None, TODAY, switched_on=TODAY) is None


def test_a_drawn_pause_is_held_for_exactly_sixty_days():
    # Three visits, the latest 31 days ago: today is the first day of «остывает».
    held = person(31)

    def held_on(days):
        return is_held(held, switched_on=LONG_ON, today=day(days), marked=False)

    assert [held_on(-1), held_on(0), held_on(59), held_on(60)] == [False, True, True, False]


def test_nobody_is_held_while_the_switch_is_off_or_when_the_draw_passed_them_by():
    assert is_held(person(31), switched_on=None, today=TODAY, marked=False) is False
    assert is_held(person(31, drawn=False), switched_on=LONG_ON, today=TODAY, marked=False) is False


def test_somebody_already_called_in_this_pause_is_not_held():
    assert is_held(person(31), switched_on=LONG_ON, today=TODAY, marked=True) is False


# --- the lists ---------------------------------------------------------------------------------------------------

HELD, FREE = 100, 101  # cards: a client the draw picked and one it passed by


async def _clients(session, *, last_days_ago=40, visits=3, gap=30, extra=(), switch_on=0):
    """The network with two clients of the same history in ALPHA: card HELD is drawn, card FREE is not.

    Drawn by a switch turned on on the day `switch_on` (the `on` the test gives `_switch`): another day draws anew.
    """
    await _network(session)
    seed = Seed()
    last_visit = days_ago(last_days_ago)
    for card, drawn in ((HELD, True), (FREE, False)):
        seed.card(card, ALPHA, f'+{phone_for(drawn, last_visit, day(switch_on))}', name=f'Client {card}')
        seed.visits(card, visit_days(gap, visits, last_days_ago), ALPHA, staff=11)
    for add in extra:
        add(seed)
    await _save(session, seed)


async def _switch(session, enabled=True, *, on=0, network=1):
    return await switch_call_holdout(session, network, enabled=enabled, actor_user_id=None, factual_at=later(on))


async def _list(session, status, *, on=0, branches=NETWORK):
    return await fetch_client_status_list(session, branches, status, factual_at=later(on))


async def _where(session, card, *, on=0, branches=NETWORK):
    """The status whose list carries the card on a day; `None` — the card is in no list."""
    for status in LISTED_STATUSES:
        data = await _list(session, status, on=on, branches=branches)
        if any(row['client_id'] == card for row in data['rows']):
            return status
    return None


async def _mark(session, card, outcome='no_answer', *, on=0, branches=NETWORK):
    return await record_call_mark(
        session, branches, client_id=card, outcome=outcome, callback_day=None, actor_user_id=None,
        factual_at=later(on),
    )


@pytest.mark.asyncio
async def test_nobody_is_held_until_the_switch_is_turned_on(async_session):
    await _clients(async_session)

    cooling = await _list(async_session, 'cooling')

    assert sorted(row['client_id'] for row in cooling['rows']) == [HELD, FREE]
    assert (cooling['total'], cooling['held']) == (2, 0)
    assert await fetch_call_holdout(async_session, 1) == {'enabled': False, 'started_on': None}


@pytest.mark.asyncio
async def test_a_held_client_is_sent_to_nobody_and_the_list_only_says_how_many_are_held(async_session):
    await _clients(async_session)
    await _switch(async_session)

    cooling = await _list(async_session, 'cooling')

    # Not flagged, not hidden behind «показать отмеченных»: the row is not in the answer at all.
    assert [row['client_id'] for row in cooling['rows']] == [FREE]
    assert (cooling['total'], cooling['held'], cooling['hidden']) == (1, 1, 0)
    assert await _where(async_session, HELD) is None


@pytest.mark.asyncio
async def test_a_held_client_cannot_be_marked_and_the_neighbour_can(async_session):
    await _clients(async_session)
    await _switch(async_session)

    with pytest.raises(ClientNotListed):
        await _mark(async_session, HELD)
    await _mark(async_session, FREE)

    marks = (await async_session.scalars(select(ClientCallMark))).all()
    assert [mark.client_id for mark in marks] == [FREE]


@pytest.mark.asyncio
async def test_holding_changes_no_counter(async_session):
    await _clients(async_session)
    before = await fetch_client_status_counters(async_session, NETWORK, factual_at=NOW)

    await _switch(async_session)

    assert await fetch_client_status_counters(async_session, NETWORK, factual_at=NOW) == before
    cooling = next(status for status in before['statuses'] if status['code'] == 'cooling')
    listed = await _list(async_session, 'cooling')
    assert cooling['clients'] == listed['total'] + listed['held'] == 2


@pytest.mark.asyncio
async def test_somebody_who_cools_off_after_the_switch_is_held_from_that_day_for_sixty_days(async_session):
    # Three visits, the latest 20 days ago: «остывает» begins in 11 days.
    await _clients(async_session, last_days_ago=20)
    await _switch(async_session)

    assert await _where(async_session, HELD, on=10) == 'starting'
    assert await _where(async_session, HELD, on=11) is None
    assert await _where(async_session, HELD, on=11 + CALL_HOLDOUT_DAYS - 1) is None
    # The first day after the sixty: back like anybody else, by then «под риском».
    assert await _where(async_session, HELD, on=11 + CALL_HOLDOUT_DAYS) == 'at_risk'
    assert await _where(async_session, FREE, on=11) == 'cooling'
    await _mark(async_session, HELD, on=11 + CALL_HOLDOUT_DAYS)


@pytest.mark.asyncio
@pytest.mark.parametrize(('last_days_ago', 'status'), [(40, 'cooling'), (95, 'at_risk')])
async def test_people_already_cooling_or_at_risk_are_held_from_the_day_the_switch_is_turned_on(
    async_session, last_days_ago, status
):
    await _clients(async_session, last_days_ago=last_days_ago, switch_on=3)
    assert await _where(async_session, HELD) == status

    await _switch(async_session, on=3)

    assert await _where(async_session, HELD, on=2) == status
    assert await _where(async_session, HELD, on=3) is None
    assert await _where(async_session, HELD, on=3 + CALL_HOLDOUT_DAYS - 1) is None
    assert await _where(async_session, HELD, on=3 + CALL_HOLDOUT_DAYS) == 'at_risk'


@pytest.mark.asyncio
async def test_a_held_client_stays_out_of_the_lost_list_until_the_sixty_days_are_over(async_session):
    # «Под риском» for ten more days on the day of switching on: sliding into «потерян» must not open them to a call.
    await _clients(async_session, last_days_ago=150)
    await _switch(async_session)

    lost = await _list(async_session, 'lost', on=30)

    assert [row['client_id'] for row in lost['rows']] == [FREE]
    assert lost['held'] == 1
    assert await _where(async_session, HELD, on=CALL_HOLDOUT_DAYS) == 'lost'


@pytest.mark.asyncio
async def test_a_client_who_was_already_lost_when_the_switch_was_turned_on_is_not_held(async_session):
    await _clients(async_session, last_days_ago=200)

    await _switch(async_session)

    assert await _where(async_session, HELD) == 'lost'
    assert (await _list(async_session, 'lost'))['held'] == 0


@pytest.mark.asyncio
async def test_a_client_called_before_the_switch_is_not_held_and_a_cancelled_call_is_no_call(async_session):
    await _clients(async_session)
    state = await _mark(async_session, HELD, 'no_answer')

    await _switch(async_session)

    cooling = await _list(async_session, 'cooling')
    assert sorted(row['client_id'] for row in cooling['rows']) == [HELD, FREE]
    assert (cooling['held'], cooling['hidden']) == (0, 1)
    # Still theirs to call again when the mark runs out.
    assert await _where(async_session, HELD, on=2) == 'cooling'
    # A mark taken back was a wrong press, not a call: without it the client is «untouched» and held.
    await cancel_call_mark(async_session, NETWORK, mark_id=state['mark_id'], actor_user_id=None, factual_at=NOW)
    assert await _where(async_session, HELD) is None


@pytest.mark.asyncio
async def test_a_new_visit_ends_the_days_without_a_call(async_session):
    await _clients(async_session)
    await _switch(async_session)
    seed = Seed()
    seed._appointment = 1000
    seed.visit(HELD, day(5), ALPHA, staff=11)
    await _save(async_session, seed)

    assert await _where(async_session, HELD, on=4) is None
    assert await _where(async_session, HELD, on=5) == 'regular'


@pytest.mark.asyncio
async def test_turning_the_switch_off_returns_everybody_at_once(async_session):
    await _clients(async_session)
    await _switch(async_session)

    state = await _switch(async_session, False, on=7)

    assert state == {'enabled': False, 'started_on': None}
    cooling = await _list(async_session, 'cooling', on=7)
    assert sorted(row['client_id'] for row in cooling['rows']) == [HELD, FREE]
    assert cooling['held'] == 0
    await _mark(async_session, HELD, on=7)


@pytest.mark.asyncio
async def test_turned_on_again_on_another_day_others_are_held_from_that_day_and_the_earlier_stretch_is_kept(
    async_session,
):
    await _clients(async_session)
    await _switch(async_session)
    await _switch(async_session, False, on=7)
    last_visit = days_ago(40)
    held_first, passed_first = ((1, 0, phone_for(drawn, last_visit, TODAY)) for drawn in (True, False))
    # A later day whose own draw swaps the two clients; sixty days after it both are still «под риском».
    again = next(
        on
        for on in range(8, 60)
        if not holdout_drawn(held_first, last_visit, day(on)) and holdout_drawn(passed_first, last_visit, day(on))
    )

    state = await _switch(async_session, on=again)

    assert state == {'enabled': True, 'started_on': day(again).isoformat()}
    # The draw of the first stretch is not kept: whoever it hid from the calls may be called now …
    assert await _where(async_session, HELD, on=again) in ('cooling', 'at_risk')
    # … and whoever the new day draws is held for sixty days counted from that day.
    assert await _where(async_session, FREE, on=again) is None
    assert await _where(async_session, FREE, on=again + CALL_HOLDOUT_DAYS - 1) is None
    assert await _where(async_session, FREE, on=again + CALL_HOLDOUT_DAYS) == 'at_risk'
    rows = (await async_session.scalars(select(ClientCallHoldout).order_by(ClientCallHoldout.id))).all()
    # What the report on calls reads: each stretch with its own days.
    assert [(row.portal_account_id, row.started_on, row.ended_on) for row in rows] == [
        (1, TODAY, day(7)), (1, day(again), None),
    ]
    assert [(row.started_at, row.ended_at) for row in rows] == [(NOW, later(7)), (later(again), None)]


@pytest.mark.asyncio
async def test_asking_for_the_state_the_switch_is_in_keeps_the_day_it_was_turned_on(async_session):
    await _clients(async_session)
    await _switch(async_session)

    again = await _switch(async_session, on=5)

    assert again == {'enabled': True, 'started_on': TODAY.isoformat()}
    assert len((await async_session.scalars(select(ClientCallHoldout))).all()) == 1
    assert await _switch(async_session, False, network=2) == {'enabled': False, 'started_on': None}


@pytest.mark.asyncio
async def test_two_open_stretches_left_by_two_presses_at_once_read_as_one_and_close_together(async_session):
    await _clients(async_session)
    async_session.add_all([
        ClientCallHoldout(portal_account_id=1, started_on=day(-2), started_at=later(-2)),
        ClientCallHoldout(portal_account_id=1, started_on=day(-2), started_at=later(-2)),
    ])
    await async_session.flush()

    assert await fetch_call_holdout(async_session, 1) == {'enabled': True, 'started_on': day(-2).isoformat()}
    await _switch(async_session, False)

    assert await fetch_call_holdout(async_session, 1) == {'enabled': False, 'started_on': None}
    assert await _where(async_session, HELD) == 'cooling'


@pytest.mark.asyncio
async def test_the_switch_of_one_network_holds_nobody_of_another_or_of_a_branch_outside_any_network(async_session):
    unbound = 9
    last_visit = days_ago(40)

    def others(seed):
        seed.card(300, FOREIGN, phone_for(True, last_visit, TODAY, network=2))
        seed.visits(300, visit_days(30, 3, 40), FOREIGN)
        seed.card(900, unbound, phone_for(True, last_visit, TODAY, network=None, solo_branch=unbound))
        seed.visits(900, visit_days(30, 3, 40), unbound)

    async_session.add(Company(id=unbound, title='Unbound', group_id=1))
    await _clients(async_session, extra=[others])

    await _switch(async_session)

    assert await _where(async_session, HELD) is None
    assert await _where(async_session, 300, branches=[FOREIGN]) == 'cooling'
    assert await _where(async_session, 900, branches=[unbound]) == 'cooling'
    # Every network at once (the API key): each is read by its own switch.
    everybody = await _list(async_session, 'cooling', branches=None)
    assert sorted(row['client_id'] for row in everybody['rows']) == [FREE, 300, 900]
    assert everybody['held'] == 1
    await _switch(async_session, network=2)
    assert await _where(async_session, 300, branches=[FOREIGN]) is None
    assert await _where(async_session, 900, branches=[unbound]) == 'cooling'


@pytest.mark.asyncio
async def test_a_held_client_of_a_neighbouring_branch_is_counted_only_where_they_belong(async_session):
    last_visit = days_ago(40)

    def neighbour(seed):
        seed.card(200, BETA, phone_for(True, last_visit, TODAY, skip=1))
        seed.visits(200, visit_days(30, 3, 40), BETA, staff=21)

    await _clients(async_session, extra=[neighbour])
    await _switch(async_session)

    assert (await _list(async_session, 'cooling', branches=[ALPHA]))['held'] == 1
    assert (await _list(async_session, 'cooling', branches=[BETA]))['held'] == 1
    assert (await _list(async_session, 'cooling'))['held'] == 2


@pytest.mark.asyncio
async def test_the_rows_cut_from_a_long_list_are_cut_after_the_held_are_taken_out(async_session, monkeypatch):
    # Cut first, a held client would take a place among the rows sent and the list would come one short.
    import client_statuses

    monkeypatch.setattr(client_statuses, 'MAX_LIST_ROWS', 1)
    last_visit = days_ago(40)
    held_phone = phone_for(True, last_visit, TODAY)
    # The held client is the first of the list's own order (the same history, the smaller phone).
    free_phone = next(
        phone for phone in (phone_for(False, last_visit, TODAY, skip=skip) for skip in range(50)) if phone > held_phone
    )
    await _network(async_session)
    seed = Seed()
    for card, phone in ((HELD, held_phone), (FREE, free_phone)):
        seed.card(card, ALPHA, phone)
        seed.visits(card, visit_days(30, 3, 40), ALPHA)
    await _save(async_session, seed)
    await _switch(async_session)

    cooling = await _list(async_session, 'cooling')

    assert [row['client_id'] for row in cooling['rows']] == [FREE]
    assert (cooling['total'], cooling['held']) == (1, 1)


# --- routes ------------------------------------------------------------------------------------------------------
# `seed_portal`: a regular client in each branch (cards 100 in ALPHA, 200 in BETA), one in the foreign network (300),
# and the people of the network; here two cooling clients are added to ALPHA, one drawn (500) and one not (501).

DRAWN, PASSED = 500, 501


@pytest.fixture
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


@pytest_asyncio.fixture
async def portal(async_session, client, login_required, freeze_now):
    freeze_now(NOW)
    await seed_portal(async_session)
    seed = Seed()
    seed._appointment = 5000
    last_visit = days_ago(40)
    for card, drawn in ((DRAWN, True), (PASSED, False)):
        seed.card(card, ALPHA, f'+{phone_for(drawn, last_visit, TODAY)}', name=f'Cooling {card}')
        seed.visits(card, visit_days(30, 3, 40), ALPHA, staff=11)
    await _save(async_session, seed)
    await async_session.commit()
    return client


async def _put(portal, who, enabled=True, **headers):
    return await portal.put(SWITCH, json={'enabled': enabled}, headers=_auth(who, **headers))


async def _cooling(portal, who):
    response = await portal.get(LIST, params={'status': 'cooling'}, headers=_auth(who))
    assert response.status_code == 200, response.text
    return response


async def _events(session):
    return (await session.scalars(select(PortalAuditEvent).order_by(PortalAuditEvent.id))).all()


@pytest.mark.asyncio
async def test_the_owner_turns_the_switch_and_the_day_is_kept(portal, async_session):
    response = await _put(portal, 'owner')

    assert response.status_code == 200, response.text
    assert response.json()['data'] == {'holdout': {'enabled': True, 'started_on': TODAY.isoformat()}}
    [row] = (await async_session.scalars(select(ClientCallHoldout))).all()
    assert (row.portal_account_id, row.started_on, row.ended_on) == (1, TODAY, None)


@pytest.mark.asyncio
@pytest.mark.parametrize('who', ['branch_admin', 'manager', 'admin', 'barber'])
async def test_nobody_below_the_owner_turns_the_switch(portal, async_session, who):
    response = await _put(portal, who)

    assert (response.status_code, response.json()['detail']) == (403, SWITCH_DENIED)
    assert (await async_session.scalars(select(ClientCallHoldout))).all() == []


@pytest.mark.asyncio
async def test_the_demo_login_does_not_turn_the_switch(portal, async_session):
    response = await _put(portal, 'demo')

    assert response.status_code == 403
    assert (await async_session.scalars(select(ClientCallHoldout))).all() == []


@pytest.mark.asyncio
async def test_a_platform_admin_turns_the_switch_of_the_network_it_names_and_of_no_other(portal, async_session):
    unnamed = await _put(portal, 'platform_admin')
    unknown = await _put(portal, 'platform_admin', **{'X-Portal-Account-Id': '999'})
    named = await _put(portal, 'platform_admin', **{'X-Portal-Account-Id': '2'})

    assert [response.status_code for response in (unnamed, unknown, named)] == [400, 400, 200]
    assert [row.portal_account_id for row in (await async_session.scalars(select(ClientCallHoldout))).all()] == [2]


@pytest.mark.asyncio
async def test_the_api_key_turns_the_switch_of_the_network_it_names_and_none_without_a_name(
    client, async_session, freeze_now
):
    # No login is asked for here (the plain `client`): the caller is the API key, which has no network of its own.
    freeze_now(NOW)
    await _network(async_session)
    await async_session.commit()

    unnamed = await client.put(SWITCH, json={'enabled': True})
    named = await client.put(SWITCH, json={'enabled': True}, headers={'X-Portal-Account-Id': '2'})

    assert [unnamed.status_code, named.status_code] == [400, 200]
    assert named.json()['data'] == {'holdout': {'enabled': True, 'started_on': TODAY.isoformat()}}
    assert [row.portal_account_id for row in (await async_session.scalars(select(ClientCallHoldout))).all()] == [2]


@pytest.mark.asyncio
async def test_an_owner_turns_only_the_switch_of_their_own_network(portal, async_session):
    # The header that names a network is the platform admin's: an owner sending it still switches their own.
    response = await _put(portal, 'other_owner', **{'X-Portal-Account-Id': '1'})

    assert response.status_code == 200
    assert [row.portal_account_id for row in (await async_session.scalars(select(ClientCallHoldout))).all()] == [2]
    cooling = (await _cooling(portal, 'owner')).json()['data']
    assert (cooling['held'], cooling['total']) == (0, 2)


@pytest.mark.asyncio
async def test_each_turn_of_the_switch_leaves_a_record_and_a_repeated_one_leaves_none(
    portal, async_session, freeze_now
):
    await _put(portal, 'owner')
    await _put(portal, 'owner')
    freeze_now(later(7))
    await _put(portal, 'owner', enabled=False)
    await _put(portal, 'owner', enabled=False)

    events = await _events(async_session)
    assert [(event.action, event.actor_user_id, event.portal_account_id, event.target_type, event.target_id)
            for event in events] == [
        ('client_call_holdout.started', 1, 1, 'portal_account', '1'),
        ('client_call_holdout.stopped', 1, 1, 'portal_account', '1'),
    ]
    assert [event.metadata_json for event in events] == [
        {'started_on': TODAY.isoformat()},
        {'started_on': TODAY.isoformat(), 'ended_on': day(7).isoformat()},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [{}, {'enabled': 'yes'}, {'enabled': 1}, {'enabled': None}])
async def test_a_body_that_does_not_say_on_or_off_is_refused(portal, async_session, body):
    response = await portal.put(SWITCH, json=body, headers=_auth('owner'))

    assert response.status_code == 422
    assert (await async_session.scalars(select(ClientCallHoldout))).all() == []


@pytest.mark.asyncio
async def test_the_counters_tell_the_state_of_the_switch_only_to_who_may_turn_it(portal):
    await _put(portal, 'owner')

    async def holdout(who, **headers):
        response = await portal.get(STATUSES, headers=_auth(who, **headers))
        assert response.status_code == 200, response.text
        return response.json()['data'].get('holdout', 'absent')

    assert await holdout('owner') == {'enabled': True, 'started_on': TODAY.isoformat()}
    assert await holdout('platform_admin', **{'X-Portal-Account-Id': '1'}) == {
        'enabled': True, 'started_on': TODAY.isoformat(),
    }
    assert await holdout('other_owner') == {'enabled': False, 'started_on': None}
    # The demo login is an owner by role, and read-only: no switch to draw.
    assert [await holdout(who) for who in ('branch_admin', 'manager', 'demo')] == ['absent'] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize('who', ['owner', 'branch_admin', 'manager'])
async def test_nobody_is_shown_a_held_client_not_even_the_owner(portal, who):
    await _put(portal, 'owner')

    response = await _cooling(portal, who)

    data = response.json()['data']
    assert [row['client_id'] for row in data['rows']] == [PASSED]
    assert (data['total'], data['held']) == (1, 1)
    assert f'Cooling {DRAWN}' not in response.text


@pytest.mark.asyncio
async def test_marking_a_held_client_is_refused_like_a_client_who_is_not_listed(portal, async_session):
    await _put(portal, 'owner')

    held = await portal.post(CALLS, json={'client_id': DRAWN, 'outcome': 'refused'}, headers=_auth('manager'))
    free = await portal.post(CALLS, json={'client_id': PASSED, 'outcome': 'refused'}, headers=_auth('manager'))

    # The same words as for a card that is not theirs: the refusal does not say that the client is held.
    assert (held.status_code, held.json()['detail']) == (404, NOT_LISTED)
    assert free.status_code == 200, free.text
    assert [mark.client_id for mark in (await async_session.scalars(select(ClientCallMark))).all()] == [PASSED]


@pytest.mark.asyncio
async def test_the_record_of_an_opened_list_counts_the_people_sent_not_the_held(portal, async_session):
    await _put(portal, 'owner')

    await _cooling(portal, 'manager')

    viewed = [event for event in await _events(async_session) if event.action == 'client_list.viewed']
    assert [(event.metadata_json['rows'], event.metadata_json['total']) for event in viewed] == [(1, 1)]
