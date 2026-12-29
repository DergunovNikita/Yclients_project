"""Client statuses: one person across the whole network, classified by how long ago they last came.

The yardstick is plain days since the last visit while the person is little known, and days late against their
own rhythm from `REGULAR_MIN_VISITS` visits.

Unlike the client reports, which count a branch card (`Appointment.client_id`), a person here is a phone number
inside one network (`portal_branches.portal_account_id`): somebody who visits two branches is one client. The
person belongs to the branch of their latest completed visit, so every person is listed in exactly one branch and
the branch counters add up to the network.

The counters carry no personal data. The list does (names and phones), and it is the only place in the portal
that hands them out: the route that serves it is gated by its own capability and writes an audit event.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from statistics import median
from typing import Any, Optional, Sequence

from sqlalchemy import String, case, cast, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from dashboard_filters import (
    business_appointment_condition,
    client_visit_filters,
    company_scope_clause,
    factual_branch_date,
    factual_now,
    reporting_window_clause,
)
from models import Appointment, Client, Company, PortalBranch, Staff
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

    if rhythm is None:
        measured, on_track_status = days_since, STATUS_STARTING
        on_track, cooling, at_risk = FEW_ON_TRACK_DAYS, FEW_COOLING_DAYS, FEW_AT_RISK_DAYS
    else:
        # Days late. Coming early makes them negative, which is on track.
        measured, on_track_status = days_since - rhythm, STATUS_REGULAR
        on_track, cooling, at_risk = REGULAR_ON_TRACK_LATE_DAYS, REGULAR_COOLING_LATE_DAYS, REGULAR_AT_RISK_LATE_DAYS
    if measured > at_risk:
        status = STATUS_LOST
    elif measured > cooling:
        status = STATUS_AT_RISK
    elif measured > on_track:
        status = STATUS_COOLING
    elif gaps[0] >= RETURN_GAP_DAYS:
        status = STATUS_RETURNED
    else:
        status = on_track_status
    return status, rhythm, days_since


def _person_columns() -> tuple[Any, Any, Any]:
    """The three columns that make a person: network, a stand-in for a branch outside any network, phone.

    The phone is compared without its leading plus: that is the only way the same number is written twice in
    YClients (`+7…` and `7…`). A branch that no `portal_branches` row gives to a network is a network of its own,
    so its clients never merge with anybody else's by phone.
    """
    phone = func.ltrim(func.coalesce(Client.phone, ''), '+')
    person = case(
        (func.length(phone) >= MIN_PHONE_DIGITS, phone),
        else_=literal('card:').concat(cast(Client.id, String)),
    )
    solo_branch = case((PortalBranch.portal_account_id.is_(None), Appointment.company_id), else_=0)
    return PortalBranch.portal_account_id, solo_branch, person


def _branch_still_ours(today: date) -> Any:
    """Drop a branch that has left the network whole, not only its days after the handover.

    Its last visits would otherwise read as clients who stopped coming: a wave of «lost» a few months after
    every departure, made of people the network can no longer serve.
    """
    return Appointment.company_id.not_in(select(Company.id).where(Company.reporting_end_date < today))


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
    db: AsyncSession, company_ids: list[int] | None, today: date
) -> dict[PersonKey, date]:
    """The nearest booking that is still ahead, per person."""
    network, solo_branch, person = _person_columns()
    filters = [
        Appointment.date >= today,
        Appointment.attendance.in_(BOOKED_ATTENDANCE),
        business_appointment_condition(),
        reporting_window_clause(Appointment.company_id, Appointment.date),
        _branch_still_ours(today),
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
) -> list[ClientPerson]:
    """People whose latest visit is in one of the visible branches, each with a status as of the branch day.

    The status is read from the person's visits in every branch of the network, including the ones the caller
    may not open: otherwise a client who moved to the neighbouring branch would be «lost» to the first one and
    called back by its manager. Such a person is not returned at all — they belong to the other branch.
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
            _branch_still_ours(today),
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
    booked = await _booked_days(db, company_ids, today)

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
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Names and phones of the people holding a status: personal data, read only for the rows it returns."""
    if status not in LISTED_STATUSES:
        raise ValueError('unknown client status')
    factual_at = factual_at if factual_at is not None else factual_now()
    people = sorted(
        (
            person
            for person in await load_client_people(db, visible_company_ids, factual_at=factual_at)
            if person.status == status
        ),
        key=_list_order,
    )
    shown = people[:MAX_LIST_ROWS]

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
        'today': factual_branch_date(factual_at).isoformat(),
        'status': status,
        'total': len(people),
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
            }
            for person in shown
        ],
    }


__all__ = [
    'LISTED_STATUSES',
    'MAX_LIST_ROWS',
    'RULES',
    'STATUS_ORDER',
    'ClientPerson',
    'classify',
    'fetch_client_status_counters',
    'fetch_client_status_list',
    'load_client_people',
    'network_company_ids',
]
