"""Client statuses: one person across the whole network, classified by how long ago they last came.

The yardstick is plain days since the last visit while the person is little known, and days late against their
own rhythm from `REGULAR_MIN_VISITS` visits.

Unlike the client reports, which count a branch card (`Appointment.client_id`), a person here is a phone number
inside one network (`portal_branches.portal_account_id`): somebody who visits two branches is one client. The
person belongs to the branch of their latest completed visit, so every person is listed in exactly one branch and
the branch counters add up to the network.

The counters carry no personal data. The list does (names and phones), and it is the only place in the portal
that hands them out: the route that serves it is gated by its own capability and writes an audit event.

The list is also where people are called from. How a call went is a mark (`ClientCallMark`, written by
`client_calls.py`); the rule by which a mark hides a person from the list and returns them is here, next to the
status rule, and like it has no SQL twin.

Whether calling changes anything is measured against people nobody called: while a network's switch is on
(`ClientCallHoldout`), every `CALL_HOLDOUT_SHARE`-th pause that reaches «остывает» is kept out of every list for
`CALL_HOLDOUT_DAYS` days. Who is kept is not stored: it is a pure function of the person, the day of their latest
visit and the day the switch was turned on, so a past pause can be worked out again for the report.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from statistics import median
from typing import Any, Callable, Iterable, Optional, Sequence

from sqlalchemy import String, and_, case, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from dashboard_filters import (
    business_appointment_condition,
    client_visit_filters,
    company_scope_clause,
    factual_branch_date,
    factual_now,
    reporting_window_clause,
)
from models import Appointment, Client, ClientCallHoldout, ClientCallMark, Company, PortalBranch, Staff
from plan_fact_payload import round_half_up_int

# A person's own rhythm: the median of their latest gaps between visit days, kept inside bounds. A weekly shave and a
# twice-a-year visitor would otherwise be «late» by a yardstick nobody could act on.
RHYTHM_GAPS = 5
MIN_RHYTHM_DAYS = 21
MAX_RHYTHM_DAYS = 60

# The yardstick depends on how well the person is known. Each number is the last day its status still holds.
# The owner approved them on 29.12.2026; they are the days at which the chance of coming back within a year fell below
# `CHANCE_LEVELS_PCT` on the network's own history (back-test of December 2026), re-derived by hand when he asks.
#
# One visit: days since it.
NEW_CLIENT_DAYS = 60
# Two or three visits, too few for a rhythm: days since the latest one.
FEW_ON_TRACK_DAYS = 30
FEW_COOLING_DAYS = 70
FEW_AT_RISK_DAYS = 160
# `REGULAR_MIN_VISITS` visits and more: days late, that is days since the latest visit minus the own rhythm.
REGULAR_MIN_VISITS = 4
REGULAR_ON_TRACK_LATE_DAYS = 20
REGULAR_COOLING_LATE_DAYS = 60
REGULAR_AT_RISK_LATE_DAYS = 170
ARCHIVE_DAYS = 365
# «Came back» takes the place of the on-track status after a gap this long. No part of what was approved on
# 29.12.2026: the number and the place among the checks stay as they were until the owner decides.
RETURN_GAP_DAYS = 180

# A status holds while the chance of coming back within a year is not below its level; under the last one is «lost».
CHANCE_LEVELS_PCT: dict[str, int] = {'on_track': 70, 'cooling': 50, 'at_risk': 25}
# What the same back-test measured: the share of such clients who came back within a year (snapshots of 2025).
# The page prints them as «N of 10»; they are facts of that measurement, not a part of the rule.
RETURNED_WITHIN_YEAR_PCT: dict[str, int] = {
    'new': 36,
    'one_time': 10,
    'starting': 70,
    'few_cooling': 57,
    'few_at_risk': 32,
    'few_lost': 15,
    'regular': 87,
    'regular_cooling': 54,
    'regular_at_risk': 31,
    'regular_lost': 18,
}

STATUS_NEW = 'new'
STATUS_STARTING = 'starting'
STATUS_REGULAR = 'regular'
STATUS_RETURNED = 'returned'
STATUS_COOLING = 'cooling'
STATUS_AT_RISK = 'at_risk'
STATUS_LOST = 'lost'
STATUS_ONE_TIME = 'one_time'
STATUS_ARCHIVE = 'archive'

# The order the page shows them in: the life of a client from the first visit to the last.
STATUS_ORDER: tuple[str, ...] = (
    STATUS_NEW,
    STATUS_STARTING,
    STATUS_REGULAR,
    STATUS_RETURNED,
    STATUS_COOLING,
    STATUS_AT_RISK,
    STATUS_LOST,
    STATUS_ONE_TIME,
    STATUS_ARCHIVE,
)
# The archive is a number only: nobody acts on a year-old visit, and its list would be the bulk of the base.
LISTED_STATUSES: tuple[str, ...] = tuple(status for status in STATUS_ORDER if status != STATUS_ARCHIVE)

# Above the largest status of one branch (about 1,100 people in December 2026), so that picking a branch, the advice
# the page gives under a cut list, always shows everybody.
MAX_LIST_ROWS = 2000
# A shorter "phone" is a typo or a placeholder; such a card stays a person of its own instead of merging with others.
MIN_PHONE_DIGITS = 10
# YClients attendance of a booking that is still ahead: 0 — expected, 2 — confirmed.
BOOKED_ATTENDANCE = (0, 2)

# What an administrator marks after calling a client from a list, and for how long the mark keeps the client out of it.
# The numbers are defaults the owner may still change (task of 29.12.2026). A mark stores the day it returns the client
# on (`ClientCallMark.return_on`), so changing a number here never moves the marks already made.
CALL_BOOKED = 'booked'
CALL_CALLBACK = 'callback'
CALL_NO_ANSWER = 'no_answer'
CALL_REFUSED = 'refused'
CALL_OUTCOMES: tuple[str, ...] = (CALL_BOOKED, CALL_CALLBACK, CALL_NO_ANSWER, CALL_REFUSED)
# «Записался»: back in the list after this many days, unless a visit came first.
CALL_BOOKED_HIDE_DAYS = 30
# «Не дозвонились»: back after this many days; the `CALL_NO_ANSWER_LIMIT`-th one in a row hides until the next visit.
CALL_NO_ANSWER_RETRY_DAYS = 2
CALL_NO_ANSWER_LIMIT = 3
# «Перезвонить»: the day is chosen from tomorrow to this many days ahead.
CALL_CALLBACK_MAX_DAYS = 90

# Who is left without a call, so that what the calls give can be measured (the owner's order of 29.12.2026): one pause
# in this many that reach «остывает», picked by chance, …
CALL_HOLDOUT_SHARE = 5
# … is in no list for this many days, counted from the day it became «остывает» or, for a pause that already was
# «остывает» or «под риском» then, from the day the network's switch was turned on.
CALL_HOLDOUT_DAYS = 60

# Every number the page's explanation prints, under the name its sentences use: the page has no copy of its own.
# The first day of a range and «N of 10» are worked out here, next to the numbers they come from.
RULES: dict[str, int] = {
    'rhythm_gaps': RHYTHM_GAPS,
    'min_rhythm_days': MIN_RHYTHM_DAYS,
    'max_rhythm_days': MAX_RHYTHM_DAYS,
    'few_visits_from': 2,
    'few_visits_to': REGULAR_MIN_VISITS - 1,
    'regular_min_visits': REGULAR_MIN_VISITS,
    'new_client_days': NEW_CLIENT_DAYS,
    'few_on_track_days': FEW_ON_TRACK_DAYS,
    'few_cooling_from_days': FEW_ON_TRACK_DAYS + 1,
    'few_cooling_days': FEW_COOLING_DAYS,
    'few_at_risk_from_days': FEW_COOLING_DAYS + 1,
    'few_at_risk_days': FEW_AT_RISK_DAYS,
    'regular_on_track_late_days': REGULAR_ON_TRACK_LATE_DAYS,
    'regular_cooling_from_late_days': REGULAR_ON_TRACK_LATE_DAYS + 1,
    'regular_cooling_late_days': REGULAR_COOLING_LATE_DAYS,
    'regular_at_risk_from_late_days': REGULAR_COOLING_LATE_DAYS + 1,
    'regular_at_risk_late_days': REGULAR_AT_RISK_LATE_DAYS,
    'return_gap_days': RETURN_GAP_DAYS,
    'archive_days': ARCHIVE_DAYS,
    'call_booked_hide_days': CALL_BOOKED_HIDE_DAYS,
    'call_no_answer_retry_days': CALL_NO_ANSWER_RETRY_DAYS,
    'call_no_answer_limit': CALL_NO_ANSWER_LIMIT,
    'call_holdout_share': CALL_HOLDOUT_SHARE,
    'call_holdout_days': CALL_HOLDOUT_DAYS,
    **{f'{level}_chance_pct': pct for level, pct in CHANCE_LEVELS_PCT.items()},
    **{f'{group}_of_ten': int(round_half_up_int(pct / 10)) for group, pct in RETURNED_WITHIN_YEAR_PCT.items()},
}

PersonKey = tuple[Optional[int], int, str]


@dataclass(frozen=True)
class ClientPerson:
    """One person of a network as of `today`, with the branch, master and card of the latest visit."""

    key: PersonKey
    status: str
    visit_days: int
    last_visit: date
    days_since: int
    rhythm_days: int | None
    company_id: int
    staff_id: int | None
    client_id: int
    booked_date: date | None


def status_border_days(rhythm_days: int | None) -> tuple[int, int, int]:
    """The last day since the latest visit on which the on-track status, «остывает» and «под риском» still hold.

    For somebody with two visits or more. Without a rhythm (fewer than `REGULAR_MIN_VISITS` visits) the days since
    the visit are read as they are; with one the borders are days late, so they stand that rhythm further on.
    """
    if rhythm_days is None:
        return FEW_ON_TRACK_DAYS, FEW_COOLING_DAYS, FEW_AT_RISK_DAYS
    return (
        rhythm_days + REGULAR_ON_TRACK_LATE_DAYS,
        rhythm_days + REGULAR_COOLING_LATE_DAYS,
        rhythm_days + REGULAR_AT_RISK_LATE_DAYS,
    )


def classify(visit_days: int, recent_days: Sequence[date], today: date) -> tuple[str, int | None, int]:
    """Status, own rhythm and days since the last visit.

    The rhythm is `None` below `REGULAR_MIN_VISITS` visits: the rule does not read it there.

    Args:
        visit_days: every day the person has a completed visit on, over their whole history.
        recent_days: the latest of those days, newest first (`RHYTHM_GAPS + 1` of them are enough).
        today: the branch day the statuses are read on.
    """
    days_since = max((today - recent_days[0]).days, 0)
    gaps = [(later - earlier).days for later, earlier in zip(recent_days, recent_days[1:])][:RHYTHM_GAPS]
    rhythm = None
    if gaps and visit_days >= REGULAR_MIN_VISITS:
        # Whole days, so that the two numbers of the list give the status. The half day of a median is dropped:
        # with whole days since the visit that is exactly the unrounded rule.
        rhythm = int(min(max(median(gaps), MIN_RHYTHM_DAYS), MAX_RHYTHM_DAYS))

    if days_since > ARCHIVE_DAYS:
        return STATUS_ARCHIVE, rhythm, days_since
    if visit_days <= 1 or not gaps:
        return (STATUS_NEW if days_since <= NEW_CLIENT_DAYS else STATUS_ONE_TIME), rhythm, days_since

    # With a rhythm the borders are days late against it; coming early is on track like any day before the first one.
    on_track, cooling, at_risk = status_border_days(rhythm)
    if days_since > at_risk:
        status = STATUS_LOST
    elif days_since > cooling:
        status = STATUS_AT_RISK
    elif days_since > on_track:
        status = STATUS_COOLING
    elif gaps[0] >= RETURN_GAP_DAYS:
        status = STATUS_RETURNED
    else:
        status = STATUS_STARTING if rhythm is None else STATUS_REGULAR
    return status, rhythm, days_since


def cooling_entry_day(visit_days: int, rhythm_days: int | None, last_visit: date) -> date | None:
    """The first day a pause reads «остывает»; `None` for a single visit, which never does.

    Args:
        visit_days: the days with a completed visit the person had when the pause began.
        rhythm_days: their own rhythm then, as `classify` gives it (`None` below `REGULAR_MIN_VISITS` visits).
        last_visit: the day the pause began, that is the latest visit.
    """
    if visit_days < 2:
        return None
    return last_visit + timedelta(days=status_border_days(rhythm_days)[0] + 1)


def holdout_drawn(key: PersonKey, last_visit: date, switched_on: date) -> bool:
    """Whether a switch turned on on `switched_on` leaves the pause that began with `last_visit` without a call.

    The same answer whenever it is asked: a digest of the person and the two days, not Python's per-process
    `hash()`. A new visit is a new pause and a new draw. So is a switch turned on again on another day: kept, the
    draw of the earlier stretch would compare the people it hid from the calls with people who were called
    meanwhile. Stretches begun on one branch day share the draw: the day is the only salt, so the report needs
    nothing but the visits and that day.

    Args:
        switched_on: the branch day the network's switch was turned on (`ClientCallHoldout.started_on`).
    """
    network, solo_branch, person = key
    salted = f'{network}|{solo_branch}|{person}|{last_visit.isoformat()}|{switched_on.isoformat()}'
    return int.from_bytes(hashlib.sha256(salted.encode()).digest()[:8], 'big') % CALL_HOLDOUT_SHARE == 0


def holdout_start(visit_days: int, rhythm_days: int | None, last_visit: date, switched_on: date) -> date | None:
    """The first of the `CALL_HOLDOUT_DAYS` days a drawn pause is left without a call.

    The day the pause became «остывает», or the day the switch was turned on for a pause that was «остывает» or
    «под риском» by then. `None` — the pause takes no part: a single visit, or already «потерян» on that day.
    The same day starts the watch of a pause that was not drawn, which is what makes the two groups comparable.

    Args:
        visit_days, rhythm_days, last_visit: the pause, as for `cooling_entry_day`.
        switched_on: the branch day the network's switch was turned on (`ClientCallHoldout.started_on`).
    """
    entered = cooling_entry_day(visit_days, rhythm_days, last_visit)
    if entered is None:
        return None
    start = max(entered, switched_on)
    last_at_risk_day = last_visit + timedelta(days=status_border_days(rhythm_days)[2])
    return start if start <= last_at_risk_day else None


def is_held(person: ClientPerson, switched_on: date | None, today: date, *, marked: bool) -> bool:
    """Whether the person is left without a call today: in no list, and not to be marked.

    Args:
        switched_on: the day the switch of the person's network was turned on; `None` — it is off, or there is no
            network (a branch outside any network has no switch).
        marked: the person's current pause already has a call mark. Somebody who was called is not «untouched»,
            and a held person cannot be marked, so such a mark was made before the days began.
    """
    if switched_on is None or marked or not holdout_drawn(person.key, person.last_visit, switched_on):
        return False
    start = holdout_start(person.visit_days, person.rhythm_days, person.last_visit, switched_on)
    return start is not None and start <= today < start + timedelta(days=CALL_HOLDOUT_DAYS)


def no_answer_streak(outcomes: Sequence[str]) -> int:
    """How many «не дозвонились» end the marks of a pause (oldest first); any other outcome starts the count anew."""
    streak = 0
    for outcome in reversed(outcomes):
        if outcome != CALL_NO_ANSWER:
            break
        streak += 1
    return streak


def call_return_day(
    outcome: str, today: date, *, callback_day: date | None = None, earlier: Sequence[str] = ()
) -> date | None:
    """The first day a new mark no longer hides the person; `None` — only their next visit brings them back.

    Args:
        outcome: one of `CALL_OUTCOMES`.
        today: the branch day the mark is made on.
        callback_day: the day the person asked to be called on; required for «перезвонить» and refused otherwise.
        earlier: outcomes of the marks already made in this pause, oldest first.

    Raises:
        ValueError: an unknown outcome, or a callback day that is missing, misplaced or outside tomorrow …
            `CALL_CALLBACK_MAX_DAYS` days ahead.
    """
    if outcome == CALL_CALLBACK:
        if callback_day is None:
            raise ValueError('callback_day is required for a callback')
        if not today < callback_day <= today + timedelta(days=CALL_CALLBACK_MAX_DAYS):
            raise ValueError(f'callback_day must be from tomorrow to {CALL_CALLBACK_MAX_DAYS} days ahead')
        return callback_day
    if callback_day is not None:
        raise ValueError('callback_day is only for a callback')
    if outcome == CALL_BOOKED:
        return today + timedelta(days=CALL_BOOKED_HIDE_DAYS)
    if outcome == CALL_NO_ANSWER:
        if no_answer_streak(earlier) + 1 >= CALL_NO_ANSWER_LIMIT:
            return None
        return today + timedelta(days=CALL_NO_ANSWER_RETRY_DAYS)
    if outcome == CALL_REFUSED:
        return None
    raise ValueError('unknown call outcome')


def pause_marks(marks: Sequence[ClientCallMark], last_visit: date) -> list[ClientCallMark]:
    """The marks that still speak about a person: the ones made since their latest visit, in the order given.

    A mark belongs to the pause it was made in (`ClientCallMark.last_visit`). A later visit ends that pause, and
    whatever was marked in it no longer hides the person.
    """
    return [mark for mark in marks if mark.last_visit >= last_visit]


def may_cancel_call(mark: ClientCallMark, user_id: int | None, today: date) -> bool:
    """A mark is cancelled by whoever made it, on the branch day it was made; later it is corrected by a new mark.

    The API key has no user: it cancels the marks that have no author.
    """
    return mark.author_user_id == user_id and mark.mark_day == today


def call_state(marks: Sequence[ClientCallMark], today: date, viewer_user_id: int | None) -> dict[str, Any] | None:
    """What the list says about the calls of a person's current pause; the latest mark decides.

    Args:
        marks: the marks of the pause, oldest first (`pause_marks`).
        viewer_user_id: who the answer is for; it decides `can_cancel`.
    """
    if not marks:
        return None
    latest = marks[-1]
    return {
        'mark_id': latest.id,
        'outcome': latest.outcome,
        'mark_day': latest.mark_day.isoformat(),
        'return_on': latest.return_on.isoformat() if latest.return_on else None,
        'hidden': latest.return_on is None or today < latest.return_on,
        'attempts': no_answer_streak([mark.outcome for mark in marks]),
        'author': latest.author_name,
        'can_cancel': may_cancel_call(latest, viewer_user_id, today),
    }


def _person_of_card(card: Any = Client) -> Any:
    """The phone of a card as a person is told by it, or the card itself when it has no usable phone.

    The phone is compared without its leading plus: that is the only way the same number is written twice in
    YClients (`+7…` and `7…`).
    """
    phone = func.ltrim(func.coalesce(card.phone, ''), '+')
    return case(
        (func.length(phone) >= MIN_PHONE_DIGITS, phone),
        else_=literal('card:').concat(cast(card.id, String)),
    )


def _person_columns() -> tuple[Any, Any, Any]:
    """The three columns that make a person: network, a stand-in for a branch outside any network, phone.

    A branch that no `portal_branches` row gives to a network is a network of its own, so its clients never merge
    with anybody else's by phone.
    """
    solo_branch = case((PortalBranch.portal_account_id.is_(None), Appointment.company_id), else_=0)
    return PortalBranch.portal_account_id, solo_branch, _person_of_card()


def _same_person_as_card(card_id: int | None) -> list[Any]:
    """A filter that keeps only the visits of whoever the card belongs to, in any network; nothing for `None`."""
    if card_id is None:
        return []
    card = aliased(Client)
    return [_person_of_card() == select(_person_of_card(card)).where(card.id == card_id).scalar_subquery()]


def branch_still_ours(today: date, company_column: Any = Appointment.company_id) -> Any:
    """Drop a branch that has left the network whole, not only its days after the handover.

    Its last visits would otherwise read as clients who stopped coming: a wave of «lost» a few months after
    every departure, made of people the network can no longer serve. `company_column` is the branch of whatever
    is read: a visit by default, a call mark for the report on calls.
    """
    return company_column.not_in(select(Company.id).where(Company.reporting_end_date < today))


async def network_company_ids(db: AsyncSession, visible_company_ids: list[int] | None) -> list[int] | None:
    """Every branch of the networks the visible branches belong to; `None` stays «no restriction»."""
    if visible_company_ids is None:
        return None
    if not visible_company_ids:
        return []
    networks = select(PortalBranch.portal_account_id).where(PortalBranch.company_id.in_(visible_company_ids))
    siblings = (
        await db.scalars(select(PortalBranch.company_id).where(PortalBranch.portal_account_id.in_(networks)))
    ).all()
    return sorted({*visible_company_ids, *(int(company_id) for company_id in siblings)})


async def _booked_days(
    db: AsyncSession, company_ids: list[int] | None, today: date, card_id: int | None = None
) -> dict[PersonKey, date]:
    """The nearest booking that is still ahead, per person."""
    network, solo_branch, person = _person_columns()
    filters = [
        Appointment.date >= today,
        Appointment.attendance.in_(BOOKED_ATTENDANCE),
        business_appointment_condition(),
        reporting_window_clause(Appointment.company_id, Appointment.date),
        branch_still_ours(today),
        *_same_person_as_card(card_id),
    ]
    scope = company_scope_clause(Appointment.company_id, None, company_ids)
    if scope is not None:
        filters.append(scope)
    rows = (
        await db.execute(
            select(network, solo_branch, person, func.min(Appointment.date))
            .select_from(Appointment)
            .join(Client, Client.id == Appointment.client_id)
            .outerjoin(PortalBranch, PortalBranch.company_id == Appointment.company_id)
            .where(*filters)
            .group_by(network, solo_branch, person)
        )
    ).all()
    return {(row[0], int(row[1]), row[2]): row[3] for row in rows}


async def load_client_people(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    *,
    factual_at: Optional[datetime] = None,
    card_id: int | None = None,
) -> list[ClientPerson]:
    """People whose latest visit is in one of the visible branches, each with a status as of the branch day.

    The status is read from the person's visits in every branch of the network, including the ones the caller
    may not open: otherwise a client who moved to the neighbouring branch would be «lost» to the first one and
    called back by its manager. Such a person is not returned at all — they belong to the other branch.

    `card_id` reads only whoever that card belongs to (the same phone in another network is another person and
    comes along), with their whole history: the way to find one list row again without working out everybody.
    """
    factual_at = factual_at if factual_at is not None else factual_now()
    today = factual_branch_date(factual_at)
    company_ids = await network_company_ids(db, visible_company_ids)
    if company_ids is not None and not company_ids:
        return []

    network, solo_branch, person = _person_columns()
    partition = (network, solo_branch, person)
    ranked = (
        select(
            network.label('network'),
            solo_branch.label('solo_branch'),
            person.label('person'),
            Appointment.date.label('day'),
            Appointment.company_id.label('company_id'),
            Appointment.staff_id.label('staff_id'),
            Appointment.client_id.label('client_id'),
            func.dense_rank().over(partition_by=partition, order_by=Appointment.date.desc()).label('day_rank'),
            func.row_number()
            .over(
                partition_by=partition,
                order_by=(Appointment.date.desc(), Appointment.datetime.desc().nulls_last(), Appointment.id.desc()),
            )
            .label('visit_rank'),
        )
        .select_from(Appointment)
        .join(Client, Client.id == Appointment.client_id)
        .outerjoin(PortalBranch, PortalBranch.company_id == Appointment.company_id)
        .where(
            *client_visit_filters(None, company_ids, factual_at),
            Appointment.date.is_not(None),
            branch_still_ours(today),
            *_same_person_as_card(card_id),
        )
        .cte('ranked_visits')
    )
    recent_slots = range(1, RHYTHM_GAPS + 2)
    latest = ranked.c.visit_rank == 1
    rows = (
        await db.execute(
            select(
                ranked.c.network,
                ranked.c.solo_branch,
                ranked.c.person,
                func.max(ranked.c.day_rank).label('visit_days'),
                func.max(case((latest, ranked.c.company_id))).label('company_id'),
                func.max(case((latest, ranked.c.staff_id))).label('staff_id'),
                func.max(case((latest, ranked.c.client_id))).label('client_id'),
                *(
                    func.max(case((ranked.c.day_rank == slot, ranked.c.day))).label(f'day_{slot}')
                    for slot in recent_slots
                ),
            ).group_by(ranked.c.network, ranked.c.solo_branch, ranked.c.person)
        )
    ).all()
    booked = await _booked_days(db, company_ids, today, card_id)

    visible = None if visible_company_ids is None else set(visible_company_ids)
    people: list[ClientPerson] = []
    for row in rows:
        if visible is not None and row.company_id not in visible:
            continue
        recent_days = [day for slot in recent_slots if (day := getattr(row, f'day_{slot}')) is not None]
        status, rhythm_days, days_since = classify(int(row.visit_days), recent_days, today)
        key: PersonKey = (row.network, int(row.solo_branch), row.person)
        people.append(
            ClientPerson(
                key=key,
                status=status,
                visit_days=int(row.visit_days),
                last_visit=recent_days[0],
                days_since=days_since,
                rhythm_days=rhythm_days,
                company_id=int(row.company_id),
                staff_id=int(row.staff_id) if row.staff_id is not None else None,
                client_id=int(row.client_id),
                booked_date=booked.get(key),
            )
        )
    return people


async def load_visit_history(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    *,
    factual_at: Optional[datetime] = None,
    since: date | None = None,
) -> dict[PersonKey, list[tuple[date, int]]]:
    """Every day each person has a completed visit on, oldest first, with the branch of that day's latest visit.

    The people are those of every network the visible branches belong to, by the same visits `load_client_people`
    reads (reporting window, no branch that has left), so a past pause can be rebuilt the way the lists saw it:
    a day opens a pause, the days before it give the visit count and the rhythm of that moment. Nobody is left
    out by their branch here: the caller decides whose pauses it may show.

    Args:
        since: read only the days from this one on. For whoever asks what came after a day, not for a pause:
            the count of visit days and the rhythm need the whole history.
    """
    factual_at = factual_at if factual_at is not None else factual_now()
    company_ids = await network_company_ids(db, visible_company_ids)
    if company_ids is not None and not company_ids:
        return {}
    network, solo_branch, person = _person_columns()
    filters = [
        *client_visit_filters(None, company_ids, factual_at),
        Appointment.date.is_not(None),
        branch_still_ours(factual_branch_date(factual_at)),
    ]
    if since is not None:
        filters.append(Appointment.date >= since)
    rows = (
        await db.execute(
            # Plain rows, the day's latest visit picked below: half the time of grouping 130 thousand visits in SQL.
            select(
                network, solo_branch, person, Appointment.date, Appointment.company_id, Appointment.datetime,
                Appointment.id,
            )
            .select_from(Appointment)
            .join(Client, Client.id == Appointment.client_id)
            .outerjoin(PortalBranch, PortalBranch.company_id == Appointment.company_id)
            .where(*filters)
        )
    ).all()
    # The latest visit of a day by the order `load_client_people` ranks visits in: time (none last), then id.
    latest: dict[PersonKey, dict[date, tuple[tuple[bool, Any, int], int]]] = {}
    for row_network, row_solo_branch, row_person, day, company_id, moment, visit_id in rows:
        days = latest.setdefault((row_network, int(row_solo_branch), row_person), {})
        rank = (moment is not None, moment, int(visit_id))
        if day not in days or rank > days[day][0]:
            days[day] = (rank, int(company_id))
    return {key: [(day, days[day][1]) for day in sorted(days)] for key, days in latest.items()}


@dataclass(frozen=True)
class PersonVisit:
    """One completed visit of a person: the day, the branch and the master (none for a visit without one)."""

    day: date
    company_id: int
    staff_id: int | None


async def _load_visits_of(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    factual_at: Optional[datetime],
    mark: Callable[[tuple[Any, Any, Any]], Any],
    keep: Callable[[Any], Any],
    until: date | None = None,
) -> dict[PersonKey, list[PersonVisit]]:
    """Every completed visit of the people `keep` picks, oldest first.

    People are looked for in every branch of the networks the visible branches belong to, so a visit to a branch
    the viewer cannot open is a part of the person's history like any other. Visits of one day keep the order
    they happened in (time, none last, then id): the first one says whose the day is. Nobody is left out by their
    branch here: the caller decides whose visits it may show.

    Unlike the statuses, a branch that has left the network keeps its visits up to its last day: it was the
    network's branch when they happened, and dropping it would turn its old clients into newcomers of the branch
    they moved to.

    Args:
        mark: a value worked out over all of a person's visits, as a window over the columns that make a person.
        keep: the condition on that value which picks the people.
        until: read no visit after this day.
    """
    factual_at = factual_at if factual_at is not None else factual_now()
    company_ids = await network_company_ids(db, visible_company_ids)
    if company_ids is not None and not company_ids:
        return {}
    person = _person_columns()
    filters = [*client_visit_filters(None, company_ids, factual_at), Appointment.date.is_not(None)]
    if until is not None:
        filters.append(Appointment.date <= until)
    visits = (
        select(
            person[0].label('network'),
            person[1].label('solo_branch'),
            person[2].label('person'),
            Appointment.date.label('day'),
            Appointment.datetime.label('moment'),
            Appointment.id.label('visit_id'),
            Appointment.company_id.label('company_id'),
            Appointment.staff_id.label('staff_id'),
            mark(person).label('mark'),
        )
        .select_from(Appointment)
        .join(Client, Client.id == Appointment.client_id)
        .outerjoin(PortalBranch, PortalBranch.company_id == Appointment.company_id)
        .where(*filters)
        .subquery()
    )
    rows = (await db.execute(select(visits).where(keep(visits.c.mark)))).all()
    ordered = sorted(rows, key=lambda row: (row.day, row.moment is None, row.moment or datetime.min, int(row.visit_id)))
    people: dict[PersonKey, list[PersonVisit]] = {}
    for row in ordered:
        people.setdefault((row.network, int(row.solo_branch), row.person), []).append(
            PersonVisit(row.day, int(row.company_id), None if row.staff_id is None else int(row.staff_id))
        )
    return people


async def load_newcomer_visits(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    first_from: date,
    first_to: date,
    *,
    factual_at: Optional[datetime] = None,
) -> dict[PersonKey, list[PersonVisit]]:
    """Every completed visit of the people who first came to their network on `first_from`…`first_to`.

    The first visit is looked for in the whole network (`_load_visits_of`), so somebody who moved from a branch
    the viewer cannot open is not new.
    """
    return await _load_visits_of(
        db,
        visible_company_ids,
        factual_at,
        mark=lambda person: func.min(Appointment.date).over(partition_by=person),
        keep=lambda first_day: and_(first_day >= first_from, first_day <= first_to),
    )


async def load_visitor_visits(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    came_from: date,
    came_to: date,
    *,
    until: date,
    factual_at: Optional[datetime] = None,
) -> dict[PersonKey, list[PersonVisit]]:
    """Every completed visit up to `until` of the people who came to their network on `came_from`…`came_to`.

    The history before the period is whole: it says which visit in a row each visit of the period was.
    """
    came = case((and_(Appointment.date >= came_from, Appointment.date <= came_to), 1), else_=0)
    return await _load_visits_of(
        db,
        visible_company_ids,
        factual_at,
        mark=lambda person: func.max(came).over(partition_by=person),
        keep=lambda came_in_period: came_in_period == 1,
        until=until,
    )


async def load_call_marks(db: AsyncSession, people: Sequence[ClientPerson]) -> dict[PersonKey, list[ClientCallMark]]:
    """The call marks of the pause each of these people is in, oldest first; nobody without marks is in the answer."""
    if not people:
        return {}
    last_visits = {person.key: person.last_visit for person in people}
    networks = sorted({key[0] for key in last_visits if key[0] is not None})
    solo_branches = sorted({key[1] for key in last_visits if key[0] is None})
    scopes = []
    if networks:
        scopes.append(ClientCallMark.portal_account_id.in_(networks))
    if solo_branches:
        scopes.append(
            and_(ClientCallMark.portal_account_id.is_(None), ClientCallMark.solo_branch_id.in_(solo_branches))
        )
    # No pause of these people began earlier: the marks of pauses long over are not read at all.
    filters = [or_(*scopes), ClientCallMark.last_visit >= min(last_visits.values())]
    if len(last_visits) == 1:
        # One person (a mark being written): their marks only, not every mark of the network since their last visit.
        filters.append(ClientCallMark.person_key == next(iter(last_visits))[2])
    rows = (
        await db.scalars(
            select(ClientCallMark).where(*filters).order_by(ClientCallMark.marked_at, ClientCallMark.id)
        )
    ).all()
    by_person: dict[PersonKey, list[ClientCallMark]] = {}
    for mark in rows:
        by_person.setdefault((mark.portal_account_id, mark.solo_branch_id, mark.person_key), []).append(mark)
    return {
        key: marks
        for key, person_marks in by_person.items()
        if key in last_visits and (marks := pause_marks(person_marks, last_visits[key]))
    }


async def load_holdout_days(db: AsyncSession, networks: Iterable[int | None]) -> dict[int, date]:
    """The day the «каждый пятый без звонка» switch was turned on, for the networks where it is on now."""
    network_ids = sorted({network for network in networks if network is not None})
    if not network_ids:
        return {}
    rows = (
        await db.execute(
            # Two presses at once may have left two open rows: the earliest speaks, switching off closes both.
            select(ClientCallHoldout.portal_account_id, func.min(ClientCallHoldout.started_on))
            .where(ClientCallHoldout.portal_account_id.in_(network_ids), ClientCallHoldout.ended_on.is_(None))
            .group_by(ClientCallHoldout.portal_account_id)
        )
    ).all()
    return {int(network): started_on for network, started_on in rows}


async def fetch_client_status_counters(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    *,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """How many people of the visible branches hold each status today, and how many of them are already booked."""
    factual_at = factual_at if factual_at is not None else factual_now()
    people = await load_client_people(db, visible_company_ids, factual_at=factual_at)
    clients = Counter(person.status for person in people)
    booked = Counter(person.status for person in people if person.booked_date is not None)
    return {
        'today': factual_branch_date(factual_at).isoformat(),
        'statuses': [
            {
                'code': status,
                'clients': clients[status],
                'booked': booked[status],
                'listed': status in LISTED_STATUSES,
            }
            for status in STATUS_ORDER
        ],
        'active_clients': sum(clients[status] for status in LISTED_STATUSES),
        'rules': RULES,
    }


def _list_order(person: ClientPerson) -> tuple[Any, ...]:
    """Whom to call first: nobody who is already booked, then the most loyal, then the most recent."""
    return (person.booked_date is not None, -person.visit_days, person.days_since, person.key[2])


async def fetch_client_status_list(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    status: str,
    *,
    viewer_user_id: int | None = None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Names and phones of the people holding a status: personal data, read only for the rows it returns.

    Every row says how the calls of the person's current pause went (`call`, see `call_state`); people a mark hides
    today stay in the answer, flagged, so that a wrong mark can be found and corrected. `viewer_user_id` is who the
    list is for: it decides which marks they may cancel.

    People left without a call (`is_held`) are not in the answer at all, for anybody: only their number is (`held`).
    """
    if status not in LISTED_STATUSES:
        raise ValueError('unknown client status')
    factual_at = factual_at if factual_at is not None else factual_now()
    today = factual_branch_date(factual_at)
    people = sorted(
        (
            person
            for person in await load_client_people(db, visible_company_ids, factual_at=factual_at)
            if person.status == status
        ),
        key=_list_order,
    )
    marks = await load_call_marks(db, people)
    calls = {key: call_state(person_marks, today, viewer_user_id) for key, person_marks in marks.items()}
    switched_on = await load_holdout_days(db, (person.key[0] for person in people))
    listed = [
        person
        for person in people
        if not is_held(person, switched_on.get(person.key[0]), today, marked=person.key in marks)
    ]
    shown = listed[:MAX_LIST_ROWS]

    cards: dict[int, Any] = {}
    staff_names: dict[int, str] = {}
    branch_titles: dict[int, str] = {}
    if shown:
        cards = {
            int(row.id): row
            for row in (
                await db.execute(
                    select(Client.id, Client.name, Client.phone).where(
                        Client.id.in_(sorted({person.client_id for person in shown}))
                    )
                )
            ).all()
        }
        staff_ids = sorted({person.staff_id for person in shown if person.staff_id is not None})
        if staff_ids:
            staff_names = {
                int(row.id): row.name
                for row in (await db.execute(select(Staff.id, Staff.name).where(Staff.id.in_(staff_ids)))).all()
            }
        branch_titles = {
            int(row.id): row.title
            for row in (
                await db.execute(
                    select(Company.id, Company.title).where(
                        Company.id.in_(sorted({person.company_id for person in shown}))
                    )
                )
            ).all()
        }

    return {
        'today': today.isoformat(),
        'status': status,
        # Everybody who can be listed: with `held` it adds up to the status counter of the same branches.
        'total': len(listed),
        # How many of them a call mark keeps out of the list today; the counters do not know about marks.
        'hidden': sum(1 for call in calls.values() if call['hidden']),
        # How many people of the status are left without a call today. A number only: nobody is told who.
        'held': len(people) - len(listed),
        # The days «перезвонить» may be set to.
        'callback_days': {
            'min': (today + timedelta(days=1)).isoformat(),
            'max': (today + timedelta(days=CALL_CALLBACK_MAX_DAYS)).isoformat(),
        },
        'rows': [
            {
                'client_id': person.client_id,
                'name': getattr(cards.get(person.client_id), 'name', None),
                'phone': getattr(cards.get(person.client_id), 'phone', None),
                'visits': person.visit_days,
                'last_visit': person.last_visit.isoformat(),
                'days_since': person.days_since,
                'rhythm_days': person.rhythm_days,
                'company_id': person.company_id,
                'branch': branch_titles.get(person.company_id),
                'staff': staff_names.get(person.staff_id) if person.staff_id is not None else None,
                'booked_date': person.booked_date.isoformat() if person.booked_date else None,
                'call': calls.get(person.key),
            }
            for person in shown
        ],
    }


__all__ = [
    'CALL_HOLDOUT_DAYS',
    'CALL_HOLDOUT_SHARE',
    'CALL_OUTCOMES',
    'LISTED_STATUSES',
    'MAX_LIST_ROWS',
    'REGULAR_MIN_VISITS',
    'RULES',
    'STATUS_ORDER',
    'ClientPerson',
    'PersonVisit',
    'branch_still_ours',
    'call_return_day',
    'call_state',
    'classify',
    'cooling_entry_day',
    'fetch_client_status_counters',
    'fetch_client_status_list',
    'holdout_drawn',
    'holdout_start',
    'is_held',
    'load_call_marks',
    'load_client_people',
    'load_holdout_days',
    'load_newcomer_visits',
    'load_visit_history',
    'load_visitor_visits',
    'may_cancel_call',
    'network_company_ids',
    'no_answer_streak',
    'pause_marks',
    'status_border_days',
]
