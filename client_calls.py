"""The call log of the «Клиенты» lists: how a call to a client went, as a mark that hides them from the list.

The page names a client by the card of a list row and says the outcome; everything else a mark stores is what the
server itself knows at that moment (`client_statuses.load_client_people`), so a mark can later be counted by the
status, branch, author and day it was made with. The rule of hiding and returning, and its numbers, live in
`client_statuses` next to the status rule; this module only writes.

A mark is never edited. A wrong one is cancelled (deleted) by its author on the same branch day; later it is
corrected by a new mark, and the latest mark of a pause decides.

The switch that leaves a share of the clients without a call is turned here too (`switch_call_holdout`): one row of
`ClientCallHoldout` per stretch of days it was on. Who is left follows from the rule in `client_statuses`.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from client_statuses import (
    LISTED_STATUSES,
    call_return_day,
    call_state,
    is_held,
    load_call_marks,
    load_client_people,
    load_holdout_days,
    may_cancel_call,
    pause_marks,
)
from dashboard_filters import factual_branch_date, factual_now
from models import ClientCallHoldout, ClientCallMark, PortalUser
from portal_audit import log_portal_audit


class ClientNotListed(LookupError):
    """The card is not the latest one of a person in the lists of the caller's branches.

    Somebody left without a call (`client_statuses.is_held`) is in no list either, and is refused the same way.
    """


class CallMarkNotFound(LookupError):
    """No such mark among the caller's branches."""


class CallCancelDenied(PermissionError):
    """The mark is somebody else's, or the day it was made on is over."""


async def record_call_mark(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    *,
    client_id: int,
    outcome: str,
    callback_day: date | None,
    actor_user_id: int | None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Store how a call to the person of a list row went and return what the row now says about their calls.

    Args:
        visible_company_ids: the caller's branches; the person has to be listed in one of them.
        client_id: the card the list row carries, the one of the person's latest visit.

    Raises:
        ClientNotListed: nobody in the lists of those branches has that card today, or the person is left
            without a call and is in no list.
        ValueError: the outcome and the callback day do not make a mark (`call_return_day`).
    """
    factual_at = factual_at if factual_at is not None else factual_now()
    today = factual_branch_date(factual_at)
    person = next(
        (
            person
            for person in await load_client_people(db, visible_company_ids, factual_at=factual_at, card_id=client_id)
            if person.client_id == client_id and person.status in LISTED_STATUSES
        ),
        None,
    )
    if person is None:
        raise ClientNotListed
    network, solo_branch, person_key = person.key
    earlier = (await load_call_marks(db, [person])).get(person.key, [])
    # Left without a call: in no list, so not to be marked either. Somebody already marked in this pause is not held.
    if not earlier and is_held(person, (await load_holdout_days(db, [network])).get(network), today, marked=False):
        raise ClientNotListed
    return_on = call_return_day(
        outcome, today, callback_day=callback_day, earlier=[mark.outcome for mark in earlier]
    )
    author_name = None
    if actor_user_id is not None:
        # No e-mail fallback, as in `manual_fact_editor`: the list is open to rank-and-file staff.
        full_name = await db.scalar(select(PortalUser.full_name).where(PortalUser.id == actor_user_id))
        author_name = (full_name or '').strip() or None
    mark = ClientCallMark(
        portal_account_id=network,
        solo_branch_id=solo_branch,
        person_key=person_key,
        client_id=person.client_id,
        company_id=person.company_id,
        outcome=outcome,
        return_on=return_on,
        status=person.status,
        visit_days=person.visit_days,
        days_since=person.days_since,
        rhythm_days=person.rhythm_days,
        last_visit=person.last_visit,
        marked_at=factual_at,
        mark_day=today,
        author_user_id=actor_user_id,
        author_name=author_name,
    )
    db.add(mark)
    await db.flush()
    state = call_state([*earlier, mark], today, actor_user_id)
    await db.commit()
    return state


async def cancel_call_mark(
    db: AsyncSession,
    visible_company_ids: list[int] | None,
    *,
    mark_id: int,
    actor_user_id: int | None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any] | None:
    """Delete a mark made by mistake and return what the row says without it (`None` — no calls in this pause).

    Raises:
        CallMarkNotFound: no such mark in the caller's branches.
        CallCancelDenied: not the author, or not the day the mark was made on (`may_cancel_call`).
    """
    today = factual_branch_date(factual_at if factual_at is not None else factual_now())
    mark = await db.get(ClientCallMark, mark_id)
    if mark is None or (visible_company_ids is not None and mark.company_id not in visible_company_ids):
        raise CallMarkNotFound
    if not may_cancel_call(mark, actor_user_id, today):
        raise CallCancelDenied
    person = (mark.portal_account_id, mark.solo_branch_id, mark.person_key)
    last_visit = mark.last_visit
    # The row is gone after this, so the event is what remembers it. No card, no phone: the person is not named.
    await log_portal_audit(
        db,
        actor_user_id=actor_user_id,
        portal_account_id=mark.portal_account_id,
        action='client_call.cancelled',
        target_type='client_call_mark',
        target_id=mark.id,
        metadata={
            'outcome': mark.outcome,
            'status': mark.status,
            'company_id': mark.company_id,
            'mark_day': mark.mark_day.isoformat(),
        },
    )
    await db.delete(mark)
    await db.flush()
    remaining = (
        await db.scalars(
            select(ClientCallMark)
            .where(
                ClientCallMark.portal_account_id.is_(None)
                if person[0] is None
                else ClientCallMark.portal_account_id == person[0],
                ClientCallMark.solo_branch_id == person[1],
                ClientCallMark.person_key == person[2],
            )
            .order_by(ClientCallMark.marked_at, ClientCallMark.id)
        )
    ).all()
    # The cancelled mark was made today, so the pause it was made in is the one the person is still in.
    state = call_state(pause_marks(remaining, last_visit), today, actor_user_id)
    await db.commit()
    return state


async def fetch_call_holdout(db: AsyncSession, portal_account_id: int) -> dict[str, Any]:
    """Whether the network leaves a share of its clients without a call, and since which branch day."""
    started_on = (await load_holdout_days(db, [portal_account_id])).get(portal_account_id)
    return {'enabled': started_on is not None, 'started_on': started_on.isoformat() if started_on else None}


async def switch_call_holdout(
    db: AsyncSession,
    portal_account_id: int,
    *,
    enabled: bool,
    actor_user_id: int | None,
    factual_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Turn the network's switch on or off and return its state (`fetch_call_holdout`).

    Turning on opens a row with today's branch day: the days of everybody who is «остывает» or «под риском»
    already count from it, and the draw is made for that day (`client_statuses.holdout_drawn`), so a switch turned on
    again on another day leaves other people without a call. Turning off closes the row, and everybody is back in
    the lists at once. Asking for the state the switch is already in changes nothing and leaves no event.
    """
    factual_at = factual_at if factual_at is not None else factual_now()
    today = factual_branch_date(factual_at)
    state = await fetch_call_holdout(db, portal_account_id)
    if state['enabled'] == enabled:
        return state
    if enabled:
        db.add(ClientCallHoldout(portal_account_id=portal_account_id, started_on=today, started_at=factual_at))
        metadata = {'started_on': today.isoformat()}
    else:
        await db.execute(
            update(ClientCallHoldout)
            .where(ClientCallHoldout.portal_account_id == portal_account_id, ClientCallHoldout.ended_on.is_(None))
            .values(ended_on=today, ended_at=factual_at)
        )
        metadata = {'started_on': state['started_on'], 'ended_on': today.isoformat()}
    await log_portal_audit(
        db,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
        action='client_call_holdout.started' if enabled else 'client_call_holdout.stopped',
        target_type='portal_account',
        target_id=portal_account_id,
        metadata=metadata,
    )
    await db.commit()
    return await fetch_call_holdout(db, portal_account_id)


__all__ = [
    'CallCancelDenied',
    'CallMarkNotFound',
    'ClientNotListed',
    'cancel_call_mark',
    'fetch_call_holdout',
    'record_call_mark',
    'switch_call_holdout',
]
