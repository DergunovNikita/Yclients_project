"""Report «Звонки клиентам»: the calls of a period, the pauses left without a call against the rest, who reads it."""

import re
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import update

import auth_deps
from auth_scope import CALL_REPORT_DENIED_DETAIL
from client_statuses import CALL_HOLDOUT_DAYS, LISTED_STATUSES, fetch_client_status_list, load_visit_history
from models import ClientCallHoldout, ClientCallMark, Company
from reports_client_calls import (
    LOW_CALLED_SHARE_PCT,
    NOTE_COMPARISON_RULES,
    NOTE_HOW_COUNTED,
    NOTE_NEVER_ON,
    NOTE_NO_CALLS,
    NOTE_VERDICT,
    VERDICT_CALLS_HELP,
    VERDICT_CALLS_HURT,
    VERDICT_MIN_PAUSES,
    VERDICT_NO_DIFFERENCE,
    VERDICT_NOT_THE_CALLS,
    VERDICT_TOO_EARLY,
    GroupTally,
    PauseMark,
    Stretch,
    call_effect,
    first_verdict_day,
    latest_marks_of_a_day,
    merge_stretches,
    share_difference_interval,
    verdict_text,
    watched_pause,
    wilson_interval,
)
from test_client_holdout import phone_for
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
    days_ago,
    seed_portal,
)

REPORT = '/dashboard/reports/data'
CATALOG = '/dashboard/reports'
# The people of these tests: none of them is a phone `seed_portal` or `phone_for` hands out.
ANNA, BORIS, VERA, GLEB, DINA = (f'7917000000{number}' for number in range(1, 6))


@pytest.fixture
def login_required(monkeypatch):
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


@pytest_asyncio.fixture
async def portal(async_session, client, login_required, freeze_now):
    """The seeded network (`seed_portal`) behind a client that has to log in, on the branch day `TODAY`."""
    freeze_now(NOW)
    await seed_portal(async_session)
    return client


def seed_from(first_visit_id: int) -> Seed:
    """A `Seed` whose visits are numbered from `first_visit_id`: `seed_portal` and the seeds below must not meet."""
    seed = Seed()
    seed._appointment = first_visit_id
    return seed


def day(days: int):
    return TODAY + timedelta(days=days)


def moment(days_before: int, hour: int = 9) -> datetime:
    """An hour (UTC) of the branch day `days_before` days before `TODAY`; 9 is the branch noon."""
    return (NOW - timedelta(days=days_before)).replace(hour=hour)


def call(phone, days_before, outcome, *, hour=9, company=ALPHA, network=1, status='cooling', last_visit=None,
         author=None, name=None):
    """A call mark as the log stores one, made `days_before` days ago."""
    return ClientCallMark(
        portal_account_id=network, solo_branch_id=0, person_key=phone, client_id=1, company_id=company,
        outcome=outcome, return_on=None, status=status, visit_days=3, days_since=40, rhythm_days=None,
        last_visit=last_visit or days_ago(days_before + 40), marked_at=moment(days_before, hour),
        mark_day=days_ago(days_before), author_user_id=author, author_name=name,
    )


def stretch_of(switched_days_ago: int, *, ended_days_ago: int | None = None, network: int = 1) -> Stretch:
    return Stretch(
        network=network, started_on=days_ago(switched_days_ago), started_at=moment(switched_days_ago),
        ended_on=None if ended_days_ago is None else days_ago(ended_days_ago),
    )


def switch_row(switched_days_ago: int, *, ended_days_ago: int | None = None, network: int = 1, hour: int = 9):
    return ClientCallHoldout(
        portal_account_id=network, started_on=days_ago(switched_days_ago),
        started_at=moment(switched_days_ago, hour),
        ended_on=None if ended_days_ago is None else days_ago(ended_days_ago),
        ended_at=None if ended_days_ago is None else moment(ended_days_ago),
    )


async def report(portal, who='owner', *, start=None, end=None, **params):
    # A platform admin has no network of its own: it names one.
    network = {'X-Portal-Account-Id': '1'} if who == 'platform_admin' else {}
    return await portal.get(
        REPORT,
        params={
            'report_id': 'client_calls', 'start_date': (start or days_ago(80)).isoformat(),
            'end_date': (end or TODAY).isoformat(), **params,
        },
        headers=_auth(who, **network),
    )


async def data_of(portal, who='owner', **params):
    response = await report(portal, who, **params)
    assert response.status_code == 200, response.text
    return response.json()['data']


def table(data, table_id):
    return next(item for item in data['tables'] if item['id'] == table_id)['rows']


def notes(data, title):
    return [note for note in data['notes'] if note['title'].startswith(title)]


# --- the interval and the verdict --------------------------------------------------------------------------------
# The published examples of Newcombe's paper (Statistics in Medicine, 1998): a formula changed by hand fails here.


def test_the_interval_of_a_share_is_wilsons():
    low, high = wilson_interval(81, 263)

    assert (round(low, 4), round(high, 4)) == (0.2553, 0.3662)


def test_the_interval_of_a_share_stays_between_nobody_and_everybody_in_a_small_group():
    nobody, everybody = wilson_interval(0, 5), wilson_interval(5, 5)

    assert nobody[0] == 0 and 0 < nobody[1] < 1
    assert 0 < everybody[0] < 1 and everybody[1] == 1
    with pytest.raises(ValueError):
        wilson_interval(0, 0)


def test_the_interval_of_a_difference_is_newcombes():
    difference, low, high = share_difference_interval(56, 70, 48, 80)

    assert (round(difference, 4), round(low, 4), round(high, 4)) == (0.2, 0.0524, 0.3339)


def test_too_few_finished_pauses_in_either_group_is_too_early_whatever_the_shares():
    few = VERDICT_MIN_PAUSES - 1

    assert call_effect(few, few, 0, 500).verdict == VERDICT_TOO_EARLY
    assert call_effect(500, 500, 0, few).verdict == VERDICT_TOO_EARLY
    assert call_effect(0, 0, 0, 0).verdict == VERDICT_TOO_EARLY
    # Exactly the least number is judged.
    assert call_effect(VERDICT_MIN_PAUSES, VERDICT_MIN_PAUSES, 0, VERDICT_MIN_PAUSES).verdict == VERDICT_CALLS_HELP


def test_equal_shares_are_no_difference():
    effect = call_effect(300, 1000, 60, 200)

    assert effect.verdict == VERDICT_NO_DIFFERENCE
    assert effect.difference == 0 and effect.low < 0 < effect.high


def test_a_difference_the_interval_cannot_tell_from_chance_is_no_difference():
    # Half against a third reads loud, but thirty people a group could give it by chance.
    assert call_effect(15, 30, 10, 30).verdict == VERDICT_NO_DIFFERENCE


def test_more_people_back_among_those_who_could_be_called_is_the_calls_helping_by_that_many_in_a_hundred():
    effect = call_effect(400, 1000, 50, 200)

    assert effect.verdict == VERDICT_CALLS_HELP
    assert round(effect.difference, 6) == 15 and 0 < effect.low < 15 < effect.high


def test_fewer_people_back_among_those_who_could_be_called_is_said_too():
    effect = call_effect(250, 1000, 80, 200)

    assert effect.verdict == VERDICT_CALLS_HURT
    assert round(effect.difference, 6) == -15 and effect.high < 0


@pytest.mark.parametrize(
    'callable_came, held_came, verdict', [(400, 50, VERDICT_CALLS_HELP), (250, 80, VERDICT_CALLS_HURT)]
)
def test_a_difference_larger_than_the_share_the_calls_reached_is_not_the_calls_doing(
    callable_came, held_came, verdict
):
    # Fifteen in a hundred apart, either way: calls cannot move more people than they reached.
    def judged(reached):
        return call_effect(callable_came, 1000, held_came, 200, reached=reached).verdict

    assert judged(150) == verdict
    assert judged(149) == VERDICT_NOT_THE_CALLS
    # Nobody marked how a call went: whatever the groups show, no call made it.
    assert judged(0) == VERDICT_NOT_THE_CALLS


def test_what_the_calls_reached_matters_only_to_a_difference_that_is_seen():
    assert call_effect(300, 1000, 60, 200, reached=0).verdict == VERDICT_NO_DIFFERENCE
    assert call_effect(5, 5, 0, 500, reached=0).verdict == VERDICT_TOO_EARLY


def test_the_calls_are_not_promised_to_add_more_than_they_reached():
    # 40% against 25%: the interval alone reaches past 18 in a hundred.
    whole_interval = call_effect(400, 1000, 50, 200, reached=300).high

    assert whole_interval > 18
    assert call_effect(400, 1000, 50, 200, reached=180).high == 18
    # Nor where no difference is seen: «if the calls help at all, then by no more than» is no more than they reached.
    unseen = call_effect(300, 1000, 60, 200, reached=20)
    assert (unseen.verdict, unseen.high) == (VERDICT_NO_DIFFERENCE, 2)
    assert call_effect(300, 1000, 60, 200, reached=0).high == 0


def test_the_day_of_the_first_verdict_is_the_day_the_slower_group_has_enough_finished_pauses():
    enough = GroupTally(matured=VERDICT_MIN_PAUSES)
    two_short = GroupTally(matured=VERDICT_MIN_PAUSES - 2, due=[day(9), day(3), day(5)])

    assert first_verdict_day((enough, two_short)) == day(5)
    assert first_verdict_day((two_short, GroupTally(matured=VERDICT_MIN_PAUSES - 1, due=[day(30)]))) == day(30)
    # The pauses watched today are too few, whenever their days end.
    assert first_verdict_day((enough, GroupTally(matured=VERDICT_MIN_PAUSES - 2, due=[day(3)]))) is None


# By the verdict: who came of a thousand pauses that could be called and of two hundred left without a call, and
# how many of the thousand the calls reached.
JUDGED = {
    VERDICT_CALLS_HELP: (400, 50, 300),
    VERDICT_CALLS_HURT: (250, 80, 300),
    VERDICT_NO_DIFFERENCE: (300, 60, 300),
    VERDICT_NOT_THE_CALLS: (400, 50, 100),
}


def judged_text(verdict: str, *, called: int = 700, reached: int | None = None) -> str:
    callable_came, held_came, judged_reached = JUDGED[verdict]
    return verdict_text(
        stretch_of(100),
        GroupTally(
            watched=1000, matured=1000, came=callable_came, called=called,
            reached=judged_reached if reached is None else reached,
        ),
        GroupTally(watched=200, matured=200, came=held_came),
    )


def wording(text: str) -> str:
    """A verdict without its numbers: two texts of one wording say the same thing of different numbers."""
    return re.sub(r'\d+(,\d+)?', '#', text)


@pytest.mark.parametrize('verdict', list(JUDGED))
def test_a_judged_stretch_is_put_into_words_with_the_size_of_both_groups(verdict):
    callable_came, held_came, reached = JUDGED[verdict]

    text = judged_text(verdict)

    assert call_effect(callable_came, 1000, held_came, 200, reached=reached).verdict == verdict
    assert '1000' in text and '200' in text


@pytest.mark.parametrize('verdict', [VERDICT_CALLS_HELP, VERDICT_CALLS_HURT])
def test_a_difference_the_calls_reached_too_few_people_to_make_is_not_worded_as_their_doing(verdict):
    # Fifteen in a hundred between the groups: calls that reached 150 of the thousand could have made them, calls
    # that reached a hundred, or nobody, could not — and the page must not say they did.
    their_doing = wording(judged_text(verdict, reached=300))

    assert wording(judged_text(verdict, reached=150)) == their_doing
    assert wording(judged_text(verdict, reached=100)) != their_doing
    assert wording(judged_text(verdict, reached=0)) != their_doing


def test_where_no_difference_is_seen_calls_that_reached_nobody_are_not_said_to_help_by_up_to_anything():
    reached_many = wording(judged_text(VERDICT_NO_DIFFERENCE))

    # The most the calls may yet be adding is said while they reached somebody, and is not once they reached nobody.
    assert wording(judged_text(VERDICT_NO_DIFFERENCE, reached=20)) == reached_many
    assert wording(judged_text(VERDICT_NO_DIFFERENCE, reached=0)) != reached_many


@pytest.mark.parametrize('verdict', list(JUDGED))
def test_too_few_calls_are_given_as_the_reason_only_where_no_difference_is_seen(verdict):
    few, enough = (judged_text(verdict, called=10 * LOW_CALLED_SHARE_PCT - short) for short in (10, 0))

    # The same numbers but for the share called. Where no difference is seen a low share may be why, and that is
    # said; a verdict that does see a difference must not go on to say that one is hard to see.
    assert (wording(few) != wording(enough)) == (verdict == VERDICT_NO_DIFFERENCE)


def test_with_nobody_under_watch_no_day_of_the_first_result_is_promised():
    nobody = GroupTally()

    # A day counted from the switch would be long past for a switch turned on a hundred days ago.
    assert verdict_text(stretch_of(100), nobody, nobody) == verdict_text(stretch_of(0), nobody, nobody)
    # With somebody under watch, the day their sixty days end is the day of the first result.
    sooner, later = (
        verdict_text(stretch_of(100), GroupTally(watched=1, due=[due]), nobody) for due in (day(5), day(9))
    )
    assert sooner != later


# --- one pause as a stretch of the switch saw it -----------------------------------------------------------------
# Three visits a week apart, so no rhythm: the pause reads «остывает» from its 31st day (`holdout_start`).

SWITCHED = 100


def pause_days(last_days_ago: int, *, later_visit_days_ago: int | None = None):
    """Visit days of somebody with three visits, the last `last_days_ago` days ago, and maybe one visit after."""
    days = [days_ago(last_days_ago + 14), days_ago(last_days_ago + 7), days_ago(last_days_ago)]
    return days if later_visit_days_ago is None else [*days, days_ago(later_visit_days_ago)]


def watch(days, *, marks=(), stretch=None, drawn=False, index=2):
    stretch = stretch or stretch_of(SWITCHED)
    key = (1, 0, phone_for(drawn, days[index], stretch.started_on))
    return watched_pause(stretch, key, days, index, marks, TODAY)


def mark_at(days_before: int, outcome: str = 'booked', hour: int = 9) -> PauseMark:
    return PauseMark(days_ago(days_before), moment(days_before, hour), outcome)


def test_a_pause_that_cools_while_the_switch_is_on_is_watched_from_that_day_in_the_group_the_draw_gives():
    # The last visit 95 days ago: «остывает» from day 31, that is 64 days ago; the sixty days ended 4 days ago.
    could_be_called, left = watch(pause_days(95)), watch(pause_days(95), drawn=True)

    assert (could_be_called.drawn, left.drawn) == (False, True)
    assert could_be_called.ends_on == left.ends_on == days_ago(4)
    assert could_be_called.matured and not could_be_called.came and not could_be_called.called


def test_a_pause_that_already_cooled_when_the_switch_was_turned_on_is_watched_from_that_day():
    # Cooling since 119 days ago, the switch 100 days ago: the days run from the switch.
    assert watch(pause_days(150)).ends_on == days_ago(SWITCHED - CALL_HOLDOUT_DAYS)


def test_a_single_visit_and_a_pause_lost_before_the_switch_are_not_watched():
    assert watch([days_ago(95)], index=0) is None
    # 161 days without a visit on the day of the switch: «потерян» already.
    assert watch(pause_days(SWITCHED + 161)) is None
    assert watch(pause_days(SWITCHED + 160)) is not None


def test_a_pause_that_ended_before_it_cooled_is_not_watched():
    # Back on the very day the watch would begin: the pause never cooled.
    assert watch(pause_days(95, later_visit_days_ago=64)) is None
    assert watch(pause_days(95, later_visit_days_ago=63)) is not None


def test_a_pause_called_before_the_watch_began_is_in_neither_group():
    assert watch(pause_days(95), marks=[mark_at(65)]) is None
    assert watch(pause_days(95), marks=[mark_at(65)], drawn=True) is None
    # A call on the first day of the watch is a call of the watch.
    called = watch(pause_days(95), marks=[mark_at(64, 'no_answer')])
    assert called.called and not called.reached


def test_on_the_day_of_the_switch_a_call_before_it_takes_the_pause_out_and_a_call_after_it_does_not():
    cooled_before = pause_days(150)

    assert watch(cooled_before, marks=[mark_at(SWITCHED, hour=8)]) is None
    assert watch(cooled_before, marks=[mark_at(SWITCHED, hour=10)]).reached


def test_a_call_after_the_sixty_days_is_no_call_of_the_watch():
    late = watch(pause_days(95), marks=[mark_at(4)])
    in_time = watch(pause_days(95), marks=[mark_at(5)])

    assert not late.called and in_time.called and in_time.reached


def test_a_wrong_outcome_corrected_the_same_day_is_one_call_of_the_watch_with_the_later_outcome():
    # Both marks stay in the log and come in no order the report could rely on: the later one is the call.
    not_reached = watch(pause_days(95), marks=[mark_at(50, 'no_answer', hour=10), mark_at(50, 'booked', hour=8)])
    reached = watch(pause_days(95), marks=[mark_at(50, 'no_answer', hour=8), mark_at(50, 'booked', hour=10)])
    reached_another_day = watch(
        pause_days(95), marks=[mark_at(50, 'no_answer', hour=10), mark_at(50, 'booked', hour=8), mark_at(40)]
    )

    assert not_reached.called and not not_reached.reached
    assert reached.reached and reached_another_day.reached


def test_a_visit_on_the_day_the_left_are_back_in_the_lists_does_not_count():
    # The watch ends 4 days ago: on that day the left without a call could be phoned again.
    on_the_last_day = watch(pause_days(95, later_visit_days_ago=5))
    a_day_late = watch(pause_days(95, later_visit_days_ago=4))

    assert on_the_last_day.came and not a_day_late.came


def test_a_pause_whose_days_are_still_running_is_watched_but_not_finished():
    running = watch(pause_days(40, later_visit_days_ago=2))

    assert not running.matured and running.came and running.ends_on == day(51)
    # The last of the days is yesterday: finished today.
    assert watch(pause_days(91)).matured and not watch(pause_days(90)).matured


def test_a_pause_that_cools_only_tomorrow_is_not_watched_yet():
    assert watch(pause_days(30)) is None
    assert watch(pause_days(31)) is not None


def test_a_closed_stretch_watches_what_cooled_before_it_was_closed_and_finishes_what_had_its_sixty_days():
    days = pause_days(95)  # watched from 64 days ago, sixty days over 4 days ago

    assert watch(days, stretch=stretch_of(SWITCHED, ended_days_ago=64)) is None
    cut_short = watch(days, stretch=stretch_of(SWITCHED, ended_days_ago=5))
    whole = watch(days, stretch=stretch_of(SWITCHED, ended_days_ago=4))
    assert cut_short is not None and not cut_short.matured
    assert whole.matured


def test_a_past_pause_is_read_with_the_visits_the_person_had_then():
    # Three visits when the pause began, so «остывает» from day 31 — though by now the person has six visits and
    # a rhythm that would have moved that day.
    then = pause_days(95)
    by_now = [*then, days_ago(30), days_ago(20), days_ago(10)]

    assert watch(by_now).ends_on == watch(then).ends_on == days_ago(4)


def test_the_rhythm_of_a_regular_moves_the_day_the_watch_begins():
    # Five visits 40 days apart: the rhythm is 40, «остывает» from day 61 — 34 days ago for a visit 95 days ago.
    regular = [days_ago(95 + 40 * gap) for gap in range(4, -1, -1)]

    assert watch(regular, index=4).ends_on == days_ago(34 - CALL_HOLDOUT_DAYS)


# --- stretches -----------------------------------------------------------------------------------------------------


def test_stretches_begun_on_one_day_are_read_as_one_from_the_first_turning_on_to_the_last_off():
    rows = [
        switch_row(SWITCHED, ended_days_ago=SWITCHED, hour=7),
        switch_row(SWITCHED, ended_days_ago=20, hour=11),
        switch_row(10),
        switch_row(10, network=2),
    ]

    stretches = merge_stretches(rows)

    assert [(item.network, item.started_on, item.ended_on) for item in stretches] == [
        (2, days_ago(10), None), (1, days_ago(10), None), (1, days_ago(SWITCHED), days_ago(20)),
    ]
    assert stretches[-1].started_at == moment(SWITCHED, 7)


def test_a_call_between_switching_off_and_on_again_the_same_day_is_a_call_of_the_watch():
    # Read apart, the second stretch would drop this pause as «called before the switch» — from one group only.
    rows = [switch_row(SWITCHED, ended_days_ago=SWITCHED, hour=7), switch_row(SWITCHED, hour=11)]
    days = pause_days(150)
    called_between = [mark_at(SWITCHED, hour=9)]

    (merged,) = merge_stretches(rows)

    assert watch(days, marks=called_between, stretch=merged).called
    assert watch(days, marks=called_between, stretch=merge_stretches(rows[1:])[0]) is None


def test_an_open_row_keeps_the_stretch_of_its_day_open():
    (stretch,) = merge_stretches([switch_row(5, ended_days_ago=5, hour=7), switch_row(5, hour=8)])

    assert stretch.ended_on is None


# --- one call ------------------------------------------------------------------------------------------------------


def test_a_mark_corrected_the_same_day_is_one_call_with_the_later_outcome():
    marks = [
        call(ANNA, 5, 'no_answer', hour=8), call(ANNA, 5, 'booked', hour=10),
        call(ANNA, 3, 'refused'), call(BORIS, 5, 'callback'),
    ]

    calls = latest_marks_of_a_day(marks)

    assert sorted((item.person_key, item.mark_day, item.outcome) for item in calls) == sorted([
        (ANNA, days_ago(5), 'booked'), (ANNA, days_ago(3), 'refused'), (BORIS, days_ago(5), 'callback'),
    ])


# --- the history a pause is rebuilt from ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_history_gives_every_visit_day_once_with_the_branch_visited_last_that_day(async_session):
    await _network(async_session)
    seed = Seed()
    seed.card(100, ALPHA, f'+{ANNA}')
    seed.card(200, BETA, ANNA)
    seed.visits(100, [days_ago(50), days_ago(50), days_ago(20)], ALPHA)
    seed.visits(200, [days_ago(20)], BETA)
    seed.visit(100, days_ago(10), ALPHA, attendance=0)
    seed.card(300, FOREIGN, ANNA)
    seed.visit(300, days_ago(5), FOREIGN)
    await _save(async_session, seed)

    history = await load_visit_history(async_session, [ALPHA], factual_at=NOW)
    since = await load_visit_history(async_session, [ALPHA], factual_at=NOW, since=days_ago(20))

    # Asked for one branch, the whole network of that branch is read; the other network is another person.
    assert history == {(1, 0, ANNA): [(days_ago(50), ALPHA), (days_ago(20), BETA)]}
    assert since == {(1, 0, ANNA): [(days_ago(20), BETA)]}
    assert await load_visit_history(async_session, [], factual_at=NOW) == {}


@pytest.mark.asyncio
async def test_a_branch_that_left_the_network_is_out_of_the_history(async_session):
    await _network(async_session, beta={'reporting_end_date': days_ago(1)})
    seed = Seed()
    seed.card(100, ALPHA, ANNA)
    seed.card(200, BETA, ANNA)
    seed.visits(100, [days_ago(50)], ALPHA)
    seed.visits(200, [days_ago(20)], BETA)
    await _save(async_session, seed)

    assert await load_visit_history(async_session, NETWORK, factual_at=NOW) == {(1, 0, ANNA): [(days_ago(50), ALPHA)]}


# --- part one: the calls of a period -------------------------------------------------------------------------------


async def seed_calls(session):
    """Six calls of the network and one of another network.

    Anna: wrongly «не дозвонились» and corrected to «записался» 70 days ago, called again 68 days ago, came 50
    days ago. Boris: refused 70 days ago, never came. Vera (Beta): asked to be called back 10 days ago, came 5
    days ago. Gleb: not reached 10 days ago. A call 100 days ago is before the period.
    """
    seed = seed_from(10_000)
    seed.card(1000, ALPHA, ANNA)
    seed.visits(1000, [days_ago(130), days_ago(110), days_ago(50)], ALPHA)
    seed.card(1001, BETA, VERA)
    seed.visits(1001, [days_ago(60), days_ago(50), days_ago(5)], BETA)
    seed.card(1002, FOREIGN, DINA)
    seed.visits(1002, [days_ago(60), days_ago(3)], FOREIGN)
    session.add_all([
        *seed.rows,
        call(ANNA, 70, 'no_answer', hour=8, author=4, name='admin name'),
        call(ANNA, 70, 'booked', hour=10, author=4, name='admin name'),
        call(ANNA, 68, 'no_answer', author=3, name='manager name', status='at_risk'),
        call(BORIS, 70, 'refused', author=3, name='manager name', status='at_risk'),
        call(VERA, 10, 'callback', company=BETA, author=4, name='admin name'),
        call(GLEB, 10, 'no_answer', author=4, name='admin name'),
        call(GLEB, 100, 'no_answer', author=4, name='admin name'),
        call(DINA, 10, 'booked', company=FOREIGN, network=2, name='Somebody else'),
    ])
    await session.commit()


@pytest.mark.asyncio
async def test_the_calls_of_a_period_are_counted_by_outcome_and_by_who_came_within_sixty_days(portal, async_session):
    await seed_calls(async_session)

    data = await data_of(portal)

    # Calls, people, reached, said they booked, asked for a callback, refused; calls whose sixty days are over, how
    # many of those people came and their share; calls still running.
    assert [card['value'] for card in data['cards']] == [5, 4, 3, 1, 1, 1, 3, 2, 66.7, 2]
    by_author = {row['author']: row for row in table(data, 'calls_by_author')}
    assert by_author['admin name'] == {
        'author': 'admin name', 'calls': 3, 'people': 3, 'reached': 2, 'booked': 1, 'callback': 1, 'refused': 0,
        'no_answer': 1, 'matured': 1, 'came': 1, 'came_pct': 100.0, 'running': 2, 'running_came': 1,
    }
    assert by_author['manager name'] == {
        'author': 'manager name', 'calls': 2, 'people': 2, 'reached': 1, 'booked': 0, 'callback': 0, 'refused': 1,
        'no_answer': 1, 'matured': 2, 'came': 1, 'came_pct': 50.0, 'running': 0, 'running_came': 0,
    }
    # «Остывает» before «под риском», as the statuses are listed everywhere.
    assert [(row['calls'], row['matured'], row['came']) for row in table(data, 'calls_by_status')] == [
        (3, 1, 1), (2, 2, 1),
    ]
    assert not notes(data, NOTE_NO_CALLS) and len(notes(data, NOTE_HOW_COUNTED)) == 1


@pytest.mark.asyncio
async def test_the_period_is_the_day_of_the_call_and_the_branch_is_the_branch_of_the_mark(portal, async_session):
    await seed_calls(async_session)

    last_fortnight = await data_of(portal, start=days_ago(14))
    beta = await data_of(portal, company_ids=str(BETA))
    long_ago = await data_of(portal, start=days_ago(100), end=days_ago(100))

    assert [card['value'] for card in last_fortnight['cards']][:2] == [2, 2]
    assert [card['value'] for card in beta['cards']][:4] == [1, 1, 1, 0]
    assert [row['callback'] for row in table(beta, 'calls_by_author')] == [1]
    assert [card['value'] for card in long_ago['cards']][:2] == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize('called_days_ago, visit_days_ago, matured, came', [
    (61, 1, True, True),  # the sixtieth day after the call still counts
    (62, 1, True, False),  # the sixty-first does not
    (61, 61, True, False),  # a visit on the day of the call is not «came after it»
    (60, 59, False, True),  # the last of the sixty days is today: still running, though the person has come
])
async def test_came_is_a_visit_on_one_of_the_sixty_days_after_the_call_and_the_days_must_be_over(
    portal, async_session, called_days_ago, visit_days_ago, matured, came
):
    seed = seed_from(10_000)
    seed.card(1000, ALPHA, ANNA)
    seed.visits(1000, [days_ago(200), days_ago(visit_days_ago)], ALPHA)
    async_session.add_all([*seed.rows, call(ANNA, called_days_ago, 'booked')])
    await async_session.commit()

    (row,) = table(await data_of(portal), 'calls_by_status')

    assert (row['matured'], row['came'], row['running'], row['running_came']) == (
        int(matured), int(matured and came), int(not matured), int(not matured and came),
    )


@pytest.mark.asyncio
async def test_calls_signed_with_two_names_of_one_account_are_one_caller_and_an_unsigned_call_is_kept(
    portal, async_session
):
    async_session.add_all([
        call(ANNA, 5, 'booked', author=4, name='Old name'),
        call(BORIS, 4, 'booked', author=4, name='New name'),
        call(VERA, 3, 'refused', author=None, name=None),
    ])
    await async_session.commit()

    rows = table(await data_of(portal), 'calls_by_author')

    assert [(row['author'] == 'New name', row['calls']) for row in rows] == [(True, 2), (False, 1)]


@pytest.mark.asyncio
async def test_callers_who_never_signed_a_call_share_one_row_and_a_signed_account_keeps_its_own(
    portal, async_session
):
    async_session.add_all([
        call(ANNA, 5, 'booked', author=4), call(BORIS, 4, 'booked', author=5), call(VERA, 3, 'refused'),
        call(GLEB, 3, 'refused', author=3, name='manager name'),
        # Signed once is signed: that name tells the account from the others on every call it made.
        call(DINA, 2, 'booked', author=3),
    ])
    await async_session.commit()

    rows = table(await data_of(portal), 'calls_by_author')

    assert sorted((row['author'] == 'manager name', row['calls']) for row in rows) == [(False, 3), (True, 2)]


@pytest.mark.asyncio
async def test_the_calls_of_a_branch_that_left_the_network_are_out_like_its_clients(portal, async_session):
    await seed_calls(async_session)
    await async_session.execute(update(Company).where(Company.id == BETA).values(reporting_end_date=days_ago(1)))
    await async_session.commit()

    data = await data_of(portal)

    assert [card['value'] for card in data['cards']][:2] == [4, 3]


# --- part two: the pauses left without a call against the rest -----------------------------------------------------


async def seed_watch(session):
    """A switch turned on 100 days ago and eight pauses, each of somebody with three visits.

    Could be called (Alpha): one called and back in time, one called in vain, one called before the watch (in no
    group), one whose days still run. Left without a call: one back in time, one back on the day the watch ended
    (too late), one of Beta. And one pause of another network.
    """
    switched = days_ago(SWITCHED)
    seed = seed_from(20_000)
    people = {}

    def person(name, card_id, last_days_ago, *, drawn, company=ALPHA, network=1, back_days_ago=None):
        # The next phone with that draw nobody here has yet: the same phone would be the same person.
        phone = next(
            phone
            for phone in (
                phone_for(drawn, days_ago(last_days_ago), switched, network=network, skip=skip) for skip in range(99)
            )
            if phone not in people.values()
        )
        people[name] = phone
        seed.card(card_id, company, phone)
        seed.visits(card_id, pause_days(last_days_ago, later_visit_days_ago=back_days_ago), company)

    person('called and back', 2001, 95, drawn=False, back_days_ago=30)
    person('called in vain', 2002, 95, drawn=False)
    person('called before the watch', 2003, 95, drawn=False)
    person('still running', 2004, 40, drawn=False)
    person('left and back', 2005, 95, drawn=True, back_days_ago=10)
    person('left and back too late', 2006, 95, drawn=True, back_days_ago=4)
    person('left in beta', 2007, 95, drawn=True, company=BETA)
    person('another network', 2008, 95, drawn=False, company=FOREIGN, network=2)
    paused = days_ago(95)
    session.add_all([
        *seed.rows,
        switch_row(SWITCHED),
        call(people['called and back'], 60, 'booked', last_visit=paused),
        call(people['called in vain'], 50, 'no_answer', last_visit=paused),
        call(people['called before the watch'], 66, 'refused', last_visit=paused),
    ])
    await session.commit()
    return people


@pytest.mark.asyncio
async def test_the_two_groups_of_a_stretch_are_counted_side_by_side(portal, async_session):
    await seed_watch(async_session)

    data = await data_of(portal)

    could_be_called, left = table(data, 'call_holdout')
    assert could_be_called['stretch'] == left['stretch']
    assert {key: value for key, value in could_be_called.items() if key not in ('stretch', 'group')} == {
        'watched': 3, 'matured': 2, 'came': 1, 'came_pct': 50.0, 'difference': 16.7, 'called_pct': 100.0,
        'reached_pct': 50.0,
    }
    assert {key: value for key, value in left.items() if key not in ('stretch', 'group')} == {
        'watched': 3, 'matured': 3, 'came': 1, 'came_pct': 33.3, 'difference': None, 'called_pct': None,
        'reached_pct': None,
    }
    assert len(notes(data, NOTE_VERDICT)) == 1 and len(notes(data, NOTE_COMPARISON_RULES)) == 1
    assert not notes(data, NOTE_NEVER_ON)


@pytest.mark.asyncio
async def test_the_comparison_does_not_move_with_the_period(portal, async_session):
    await seed_watch(async_session)

    whole = await data_of(portal)
    one_day = await data_of(portal, start=TODAY)

    assert table(one_day, 'call_holdout') == table(whole, 'call_holdout')
    assert [card['value'] for card in one_day['cards']][0] == 0


@pytest.mark.asyncio
async def test_a_pause_belongs_to_the_branch_it_began_in(portal, async_session):
    await seed_watch(async_session)

    alpha = table(await data_of(portal, company_ids=str(ALPHA)), 'call_holdout')
    beta = table(await data_of(portal, company_ids=str(BETA)), 'call_holdout')

    assert [(row['watched'], row['matured']) for row in alpha] == [(3, 2), (2, 2)]
    assert [(row['watched'], row['matured']) for row in beta] == [(0, 0), (1, 1)]


@pytest.mark.asyncio
async def test_a_closed_stretch_and_a_later_one_are_read_each_on_its_own(portal, async_session):
    await seed_watch(async_session)
    # Closed on the day the sixty days of the first pauses ended, and turned on again two days later.
    await async_session.execute(update(ClientCallHoldout).values(ended_on=days_ago(4), ended_at=moment(4)))
    async_session.add(switch_row(2))
    await async_session.commit()

    data = await data_of(portal)

    later, earlier = table(data, 'call_holdout')[:2], table(data, 'call_holdout')[2:]
    assert [(row['watched'], row['matured']) for row in earlier] == [(3, 2), (3, 3)]
    # The later stretch draws anew, so only the sum is known: the pause still cooling and the one of Beta. Whoever
    # was called in the earlier stretch is «called before the watch» of this one, whoever came back is not paused.
    assert sum(row['watched'] for row in later) == 2 and not any(row['matured'] for row in later)
    assert len({row['stretch'] for row in (*later, *earlier)}) == 2
    assert len(notes(data, NOTE_VERDICT)) == 2


@pytest.mark.asyncio
async def test_the_switches_of_two_networks_read_at_once_are_told_apart_each_with_its_own_pauses(
    client, async_session, freeze_now
):
    # Nobody logs in here: the caller is the API key, the one reader of every network at once.
    freeze_now(NOW)
    await _network(async_session)
    await seed_watch(async_session)
    async_session.add(switch_row(SWITCHED, network=2))
    await async_session.commit()

    response = await client.get(REPORT, params={
        'report_id': 'client_calls', 'start_date': days_ago(80).isoformat(), 'end_date': TODAY.isoformat(),
    })

    assert response.status_code == 200, response.text
    data = response.json()['data']
    watched = {}
    for row in table(data, 'call_holdout'):
        watched.setdefault(row['stretch'], []).append(row['watched'])
    # Each stretch is signed with its account (`_network` names them): six pauses of the first, one of the other.
    assert {('Tenant' in stretch, 'Other' in stretch, *counts) for stretch, counts in watched.items()} == {
        (True, False, 3, 3), (False, True, 1, 0),
    }
    assert len(notes(data, NOTE_VERDICT)) == 2


@pytest.mark.asyncio
async def test_the_people_the_lists_hide_today_are_the_running_pauses_the_report_counts_as_left(
    async_session, freeze_now
):
    # The lists ask `is_held` of the pause a person is in today; the report rebuilds that same pause, the person's
    # latest one, from the history (`watched_pause`). As many people must be hidden as there are such pauses that
    # are drawn and still inside their sixty days, or the report compares somebody the lists never hid. An earlier
    # pause is not compared: one that ended with a visit may still be inside its sixty days for the report, but
    # the lists hide nobody for it.
    freeze_now(NOW)
    await _network(async_session)
    async_session.add(switch_row(45))
    seed = Seed()
    for number in range(240):
        card_id = 5000 + number
        visits = 1 + number % 6
        last = 20 + (number * 7) % 190
        gap = 25 + number % 30
        seed.card(card_id, ALPHA if number % 3 else BETA, f'7918{number:07d}')
        seed.visits(card_id, [days_ago(last + gap * index) for index in range(visits)], ALPHA)
    await _save(async_session, seed)

    hidden = sum([
        (await fetch_client_status_list(async_session, NETWORK, status, factual_at=NOW))['held']
        for status in LISTED_STATUSES
    ])
    history = await load_visit_history(async_session, NETWORK, factual_at=NOW)
    left_today = 0
    for key, visits in history.items():
        visit_days = [visit_day for visit_day, _ in visits]
        pause = watched_pause(stretch_of(45), key, visit_days, len(visit_days) - 1, (), TODAY)
        left_today += pause is not None and pause.drawn and not pause.matured

    assert hidden == left_today > 10


# --- nothing to show yet -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_with_no_call_and_no_switch_the_report_says_so_instead_of_showing_empty_tables(portal):
    data = await data_of(portal)

    assert [card['value'] for card in data['cards']] == [0, 0, 0, 0, 0, 0, 0, 0, None, 0]
    assert [item['rows'] for item in data['tables']] == [[], [], []]
    assert all(item['hide_when_empty'] for item in data['tables'])
    assert len(notes(data, NOTE_NO_CALLS)) == 1 and len(notes(data, NOTE_NEVER_ON)) == 1
    assert not notes(data, NOTE_VERDICT) and not notes(data, NOTE_COMPARISON_RULES)


@pytest.mark.asyncio
async def test_a_switch_turned_on_today_is_watched_at_once_and_judged_later(portal, async_session):
    seed = seed_from(10_000)
    seed.card(3001, ALPHA, phone_for(False, days_ago(40), TODAY))
    seed.visits(3001, pause_days(40), ALPHA)
    async_session.add_all([*seed.rows, switch_row(0)])
    await async_session.commit()

    data = await data_of(portal)

    assert [(row['watched'], row['matured'], row['came_pct']) for row in table(data, 'call_holdout')] == [
        (1, 0, None), (0, 0, None),
    ]
    assert len(notes(data, NOTE_VERDICT)) == 1 and not notes(data, NOTE_NEVER_ON)


# --- who reads it --------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize('who', ['admin', 'barber'])
async def test_the_front_desk_and_the_chair_do_not_read_how_much_their_colleagues_called(portal, async_session, who):
    await seed_calls(async_session)
    # Not even the administrators the owner gave the lists to: they make the calls the report counts.
    await _switch_lists(portal, 'admin', True)

    response = await report(portal, who)
    catalog = await portal.get(CATALOG, headers=_auth(who))

    assert response.status_code == 403 and response.json()['detail'] == CALL_REPORT_DENIED_DETAIL
    assert 'client_calls' not in {item['id'] for item in catalog.json()['data']}
    assert 'admin name' not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize('who', ['owner', 'branch_admin', 'manager', 'platform_admin'])
async def test_the_owner_and_the_managing_roles_read_the_report(portal, async_session, who):
    await seed_calls(async_session)

    response = await report(portal, who)
    catalog = await portal.get(CATALOG, headers=_auth(who))

    assert response.status_code == 200, response.text
    assert 'client_calls' in {item['id'] for item in catalog.json()['data']}


@pytest.mark.asyncio
async def test_a_branch_manager_reads_the_calls_and_the_pauses_of_their_branches_only(portal, async_session):
    await seed_watch(async_session)
    async_session.add(call(VERA, 10, 'callback', company=BETA))
    await async_session.commit()

    data = await data_of(portal, 'manager')
    whole_network = await data_of(portal)
    foreign = await report(portal, 'manager', company_ids=str(BETA))

    # The manager works in Alpha: the call marked in Beta and the pause that began in Beta are not theirs.
    assert [card['value'] for card in data['cards']][:2] == [3, 3]
    assert [card['value'] for card in whole_network['cards']][:2] == [4, 4]
    assert [row['watched'] for row in table(data, 'call_holdout')] == [3, 2]
    assert [row['watched'] for row in table(whole_network, 'call_holdout')] == [3, 3]
    assert foreign.status_code == 403


@pytest.mark.asyncio
async def test_another_network_gets_neither_the_calls_nor_the_switch_of_this_one(portal, async_session):
    await seed_calls(async_session)
    await seed_watch(async_session)

    theirs = await data_of(portal, 'other_owner')
    ours = await data_of(portal)

    # Their own call and their own watched pause are theirs alone; the switch of the first network is not theirs.
    assert [card['value'] for card in theirs['cards']][:4] == [1, 1, 1, 1]
    assert table(theirs, 'call_holdout') == [] and len(notes(theirs, NOTE_NEVER_ON)) == 1
    assert [row['author'] for row in table(theirs, 'calls_by_author')] == ['Somebody else']
    assert 'Somebody else' not in {row['author'] for row in table(ours, 'calls_by_author')}


@pytest.mark.asyncio
async def test_the_demo_network_has_no_call_report(portal):
    response = await report(portal, 'demo')
    catalog = await portal.get(CATALOG, headers=_auth('demo'))

    assert response.status_code == 404
    assert 'client_calls' not in {item['id'] for item in catalog.json()['data']}


@pytest.mark.asyncio
async def test_the_report_carries_no_name_and_no_phone_of_a_client(portal, async_session):
    people = await seed_watch(async_session)
    await seed_calls(async_session)

    body = (await report(portal)).text

    assert not [phone for phone in (*people.values(), ANNA, BORIS, VERA, GLEB) if phone in body]
    assert 'Client' not in body  # the name `Seed` gives every card
