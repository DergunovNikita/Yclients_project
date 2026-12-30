"""Report «Звонки клиентам»: what the calls made from the «Клиенты» lists came to, and whether they bring anybody back.

Two parts, numbers only — nothing here reads a name or a phone.

The calls of the period: one call is the latest mark of a person on a day (`ClientCallMark`; a same-day correction
leaves the wrong mark next to the right one), counted by its outcome and by whether the person came within
`CAME_WITHIN_DAYS` days, in all and by who called and by the status the person held then.

What the calls give: for every stretch of days the «каждый пятый без звонка» switch was on (`ClientCallHoldout`),
the pauses left without a call against the pauses that could be called. Who was in which group is not stored
anywhere: every past pause is rebuilt from the person's whole visit history and asked of the pure functions of
`client_statuses` (`holdout_start`, `holdout_drawn`), which are the rule; this module only counts. The verdict under
the numbers is worked out from an interval for the difference of the two shares and from how many people the calls
reached, never written by hand.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from client_statuses import (
    CALL_BOOKED,
    CALL_CALLBACK,
    CALL_HOLDOUT_DAYS,
    CALL_HOLDOUT_SHARE,
    CALL_NO_ANSWER,
    CALL_REFUSED,
    RHYTHM_GAPS,
    STATUS_ORDER,
    PersonKey,
    branch_still_ours,
    classify,
    holdout_drawn,
    holdout_start,
    load_visit_history,
)
from dashboard_filters import factual_branch_date, reporting_window_clause
from models import ClientCallHoldout, ClientCallMark, PortalAccount, PortalBranch
from plan_fact_payload import round_half_up_int
from report_common import percent
from report_payload import DECIMAL_FORMAT, NUMBER_FORMAT, PERCENT_FORMAT, TEXT_FORMAT, ReportRequest, card, table

# «Came» after a call is a completed visit within this many days of it: the same days a pause left without a call is
# watched for, so the two parts of the report speak about one stretch of time.
CAME_WITHIN_DAYS = CALL_HOLDOUT_DAYS

# The verdict on what the calls give.
# The interval for the difference of the two shares covers the true difference 95 times in 100.
INTERVAL_Z = 1.96
# With fewer pauses than this in either group whose days are over, the answer is «too early», whatever the shares.
VERDICT_MIN_PAUSES = 30
# When fewer than this share of the pauses that could be called was called, the «no difference» verdict says so: a
# small difference is then no word on the calls themselves.
LOW_CALLED_SHARE_PCT = 50

VERDICT_TOO_EARLY = 'too_early'
VERDICT_NO_DIFFERENCE = 'no_difference'
VERDICT_CALLS_HELP = 'calls_help'
VERDICT_CALLS_HURT = 'calls_hurt'
VERDICT_NOT_THE_CALLS = 'not_the_calls'

# Titles of the notes the tests look up (their wording is free to change, these names are not).
NOTE_HOW_COUNTED = 'Как считается'
NOTE_NO_CALLS = 'Звонков за период нет'
NOTE_COMPARISON_RULES = 'Как читать сравнение'
NOTE_NEVER_ON = 'Сравнивать пока не с чем'
NOTE_VERDICT = 'Что дают звонки'

GROUP_CALLABLE = 'Можно звонить'
GROUP_HELD = 'Без звонка'

_STATUS_LABELS = {
    'new': 'Новый',
    'starting': 'Начинает ходить',
    'regular': 'Постоянный',
    'returned': 'Вернулся',
    'cooling': 'Остывает',
    'at_risk': 'Под риском',
    'lost': 'Потерян',
    'one_time': 'Был один раз',
    'archive': 'Архив',
}
_UNSIGNED = 'Без имени'


def _day(day: date) -> str:
    return day.strftime('%d.%m.%Y')


def _pct_text(value: float) -> str:
    """A share as a person reads it: one decimal, a comma, no trailing zero («28%», «28,5%»)."""
    return f'{value:.1f}'.rstrip('0').rstrip('.').replace('.', ',') + '%'


# --- the interval and the verdict ------------------------------------------------------------------------------------


def wilson_interval(successes: int, total: int, z: float = INTERVAL_Z) -> tuple[float, float]:
    """Wilson's score interval for a share: unlike «share ± error» it stays inside 0…1 and holds for small groups.

    Raises:
        ValueError: an empty group has no share.
    """
    if total <= 0:
        raise ValueError('an empty group has no share')
    share = successes / total
    centre = share + z * z / (2 * total)
    spread = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return max((centre - spread) / scale, 0.0), min((centre + spread) / scale, 1.0)


def share_difference_interval(
    came_a: int, total_a: int, came_b: int, total_b: int, z: float = INTERVAL_Z
) -> tuple[float, float, float]:
    """The difference of two shares (a minus b) and Newcombe's interval for it, all as fractions.

    The interval is built from the two Wilson intervals (Newcombe 1998, method 10), so it behaves where the plain
    «difference ± error» does not: small groups and shares near 0 or 1.
    """
    share_a, share_b = came_a / total_a, came_b / total_b
    low_a, high_a = wilson_interval(came_a, total_a, z)
    low_b, high_b = wilson_interval(came_b, total_b, z)
    difference = share_a - share_b
    return (
        difference,
        difference - math.hypot(share_a - low_a, high_b - share_b),
        difference + math.hypot(high_a - share_a, share_b - low_b),
    )


@dataclass(frozen=True)
class CallEffect:
    """What the two groups say about the calls; the difference and its interval are in percentage points."""

    verdict: str
    difference: float | None = None
    low: float | None = None
    high: float | None = None


def call_effect(
    callable_came: int, callable_total: int, held_came: int, held_total: int, *, reached: int | None = None
) -> CallEffect:
    """Compare the pauses that could be called with the pauses left without a call, both with their days over.

    «Too early» below `VERDICT_MIN_PAUSES` pauses in either group. Otherwise the interval decides: wholly above
    zero — the calls bring people back, wholly below — fewer came with the calls than without, zero inside — no
    difference can be seen.

    Calls cannot move the share of those who came by more than the share of people they reached. So a difference
    the interval does see, but larger than that share, is «not the calls» whichever way it points; and `high`, the
    most the calls may be adding, is never above that share — in «the calls help» and in «no difference» alike.

    Args:
        reached: how many of `callable_total` a call got through to; `None` — the interval alone decides.
    """
    if min(callable_total, held_total) < VERDICT_MIN_PAUSES:
        return CallEffect(VERDICT_TOO_EARLY)
    difference, low, high = (
        100 * value for value in share_difference_interval(callable_came, callable_total, held_came, held_total)
    )
    seen = not low <= 0 <= high
    if reached is not None:
        # In whole people, not in rounded shares: came_a / total_a - came_b / total_b against reached / total_a.
        if seen and abs(callable_came * held_total - held_came * callable_total) > reached * held_total:
            return CallEffect(VERDICT_NOT_THE_CALLS, difference, low, high)
        # A `high` below zero («fewer came with the calls») is below any share and stays as it is.
        high = min(high, 100 * reached / callable_total)
    if not seen:
        return CallEffect(VERDICT_NO_DIFFERENCE, difference, low, high)
    return CallEffect(VERDICT_CALLS_HELP if low > 0 else VERDICT_CALLS_HURT, difference, low, high)


# --- part one: the calls of the period -------------------------------------------------------------------------------


def latest_marks_of_a_day(marks: Iterable[ClientCallMark]) -> list[ClientCallMark]:
    """One call per person and day: the latest of their marks that day, the marks given oldest first.

    A wrong outcome corrected the same day stays in the log next to the right one, and a lost answer followed by
    «Повторить» stores one call twice: neither is a second call.
    """
    latest: dict[tuple[PersonKey, date], ClientCallMark] = {}
    for mark in marks:
        latest[((mark.portal_account_id, mark.solo_branch_id, mark.person_key), mark.mark_day)] = mark
    return list(latest.values())


def came_after(visit_days: Sequence[date], day: date, *, last_day: date) -> bool:
    """Whether one of the visit days (oldest first) lies after `day` and not after `last_day`."""
    later = bisect_right(visit_days, day)
    return later < len(visit_days) and visit_days[later] <= last_day


@dataclass
class CallTally:
    """The calls of one line of the report: all of them, one caller's, or those made to people of one status."""

    calls: int = 0
    people: set[PersonKey] = field(default_factory=set)
    outcomes: dict[str, int] = field(default_factory=dict)
    # Calls whose `CAME_WITHIN_DAYS` days are over, and how many of those people came in them.
    matured: int = 0
    came: int = 0
    # Calls whose days are still running, kept apart: not yet «did not come». Some of these people have come already.
    running: int = 0
    running_came: int = 0

    def add(self, mark: ClientCallMark, *, came: bool, matured: bool) -> None:
        self.calls += 1
        self.people.add((mark.portal_account_id, mark.solo_branch_id, mark.person_key))
        self.outcomes[mark.outcome] = self.outcomes.get(mark.outcome, 0) + 1
        if matured:
            self.matured += 1
            self.came += came
        else:
            self.running += 1
            self.running_came += came

    @property
    def reached(self) -> int:
        return self.calls - self.outcomes.get(CALL_NO_ANSWER, 0)

    def row(self, **label: Any) -> dict[str, Any]:
        return {
            **label,
            'calls': self.calls,
            'people': len(self.people),
            'reached': self.reached,
            'booked': self.outcomes.get(CALL_BOOKED, 0),
            'callback': self.outcomes.get(CALL_CALLBACK, 0),
            'refused': self.outcomes.get(CALL_REFUSED, 0),
            'no_answer': self.outcomes.get(CALL_NO_ANSWER, 0),
            'matured': self.matured,
            'came': self.came,
            'came_pct': percent(self.came, self.matured, 1),
            'running': self.running,
            'running_came': self.running_came,
        }


_CALL_COLUMNS = [
    ('calls', 'Звонков', NUMBER_FORMAT),
    ('people', 'Клиентов', NUMBER_FORMAT),
    ('reached', 'Дозвонились', NUMBER_FORMAT),
    ('booked', 'Сказали, что записались', NUMBER_FORMAT),
    ('callback', 'Просили перезвонить', NUMBER_FORMAT),
    ('refused', 'Отказались', NUMBER_FORMAT),
    ('no_answer', 'Не дозвонились', NUMBER_FORMAT),
    ('matured', f'{CAME_WITHIN_DAYS} дней прошло', NUMBER_FORMAT),
    ('came', 'Из них пришли', NUMBER_FORMAT),
    ('came_pct', 'Пришли, %', PERCENT_FORMAT),
    ('running', f'{CAME_WITHIN_DAYS} дней ещё идут', NUMBER_FORMAT),
    ('running_came', 'Из них уже пришли', NUMBER_FORMAT),
]


async def _period_marks(req: ReportRequest, today: date) -> list[ClientCallMark]:
    """The marks of the period in the branches of the request, oldest first.

    The branch of a mark is the one the person belonged to then. A branch that has left the network is out whole,
    as it is out of the client base: the visits its people could have come back with are not read either.
    """
    return list(
        (
            await req.db.scalars(
                select(ClientCallMark)
                .where(
                    ClientCallMark.company_id.in_(req.allowed_company_ids),
                    ClientCallMark.mark_day >= req.start,
                    ClientCallMark.mark_day <= req.end,
                    reporting_window_clause(ClientCallMark.company_id, ClientCallMark.mark_day),
                    branch_still_ours(today, ClientCallMark.company_id),
                )
                .order_by(ClientCallMark.marked_at, ClientCallMark.id)
            )
        ).all()
    )


def _author_of(mark: ClientCallMark) -> tuple[str, Any]:
    """Who signed a call: the account while it lives, the name it left behind after that."""
    if mark.author_user_id is not None:
        return 'user', mark.author_user_id
    return 'name', (mark.author_name or '').strip()


def tally_calls(
    calls: Sequence[ClientCallMark], history: dict[PersonKey, list[tuple[date, int]]], today: date
) -> tuple[CallTally, list[dict[str, Any]], list[dict[str, Any]]]:
    """The calls in all, by who called and by the status of the moment.

    Args:
        calls: one mark per call, as `latest_marks_of_a_day` gives them: in the order of the first mark of each
            person's day, which is the order of the days but not always of the calls inside one day.
    """
    total = CallTally()
    # `None` — whoever signed none of their calls: accounts without a name cannot be told apart on the page, so
    # they share one row with the calls nobody is left to answer for.
    by_author: dict[tuple[str, Any] | None, CallTally] = {}
    # An account may have been renamed between two calls: the name on the last of its calls in that order (the
    # latest one, give or take a rename in the middle of a day) speaks for all of them.
    author_names = {
        _author_of(mark): mark.author_name.strip() for mark in calls if (mark.author_name or '').strip()
    }
    by_status: dict[str, CallTally] = {}
    visit_days: dict[PersonKey, list[date]] = {}
    for mark in calls:
        key = (mark.portal_account_id, mark.solo_branch_id, mark.person_key)
        if key not in visit_days:
            visit_days[key] = [day for day, _ in history.get(key, [])]
        last_day = mark.mark_day + timedelta(days=CAME_WITHIN_DAYS)
        # The last of the days must be wholly behind: today's visits are still being made.
        counted = {'came': came_after(visit_days[key], mark.mark_day, last_day=last_day), 'matured': last_day < today}
        author = _author_of(mark) if _author_of(mark) in author_names else None
        for tally in (
            total,
            by_author.setdefault(author, CallTally()),
            by_status.setdefault(mark.status, CallTally()),
        ):
            tally.add(mark, **counted)
    author_rows = sorted(
        (tally.row(author=author_names.get(author, _UNSIGNED)) for author, tally in by_author.items()),
        key=lambda row: (-row['calls'], row['author']),
    )
    known = [status for status in STATUS_ORDER if status in by_status]
    status_rows = [
        by_status[status].row(status=_STATUS_LABELS.get(status, status))
        for status in (*known, *sorted(set(by_status) - set(known)))
    ]
    return total, author_rows, status_rows


# --- part two: the pauses left without a call against the rest -------------------------------------------------------


@dataclass(frozen=True)
class Stretch:
    """The days a network's switch was on, as the report reads them: every row begun on one branch day together.

    Such rows share the draw (the day is its only salt), so read apart they would lose from one group only the
    people called between the switching off and the switching on again.
    """

    network: int
    started_on: date
    started_at: datetime
    # `None` — on now.
    ended_on: date | None


def merge_stretches(rows: Iterable[ClientCallHoldout]) -> list[Stretch]:
    """Stretches of the switch, the latest first: the watch runs from the first turning on of a day to the last off."""
    by_day: dict[tuple[int, date], list[ClientCallHoldout]] = {}
    for row in rows:
        by_day.setdefault((row.portal_account_id, row.started_on), []).append(row)
    stretches = [
        Stretch(
            network=network,
            started_on=started_on,
            started_at=min(row.started_at for row in same_day),
            # Switching off closes every open row, so an open one is the last of its day.
            ended_on=None if any(row.ended_on is None for row in same_day) else max(row.ended_on for row in same_day),
        )
        for (network, started_on), same_day in by_day.items()
    ]
    return sorted(stretches, key=lambda stretch: (stretch.started_on, stretch.network), reverse=True)


@dataclass(frozen=True)
class PauseMark:
    """What the comparison needs of a call mark."""

    mark_day: date
    marked_at: datetime
    outcome: str


@dataclass(frozen=True)
class WatchedPause:
    """One pause of a person as a stretch of the switch saw it."""

    drawn: bool
    # The day after the last one of the watch: the left without a call are back in the lists on it.
    ends_on: date
    # The watch ran its whole length: over by today and, in a closed stretch, by the day the switch was turned off.
    matured: bool
    came: bool
    called: bool
    reached: bool


def watched_pause(
    stretch: Stretch,
    key: PersonKey,
    visit_days: Sequence[date],
    index: int,
    marks: Sequence[PauseMark],
    today: date,
) -> WatchedPause | None:
    """The pause that began with visit day `index` of a person, if the stretch watched it; `None` if it did not.

    Watched is a pause that was «остывает» or «под риском» on a day the switch was on, was still running then and
    had no call before that day (`docs/reporting.md`, «Для отчёта по звонкам»). The day and the group are the
    rule's own answers (`holdout_start`, `holdout_drawn`), asked with the visit count and the rhythm the person
    had when the pause began.

    Args:
        visit_days: every day the person has a completed visit on, oldest first.
        marks: the call marks of this pause (those made while its first day was the person's latest visit).
    """
    last_visit = visit_days[index]
    # The rhythm of that moment: `classify` reads it from the latest days up to the pause, newest first.
    newest_first = visit_days[max(index - RHYTHM_GAPS, 0) : index + 1][::-1]
    rhythm = classify(index + 1, newest_first, last_visit)[1]
    start = holdout_start(index + 1, rhythm, last_visit, stretch.started_on)
    if start is None or start > today:
        return None
    if stretch.ended_on is not None and start >= stretch.ended_on:
        return None
    next_visit = visit_days[index + 1] if index + 1 < len(visit_days) else None
    if next_visit is not None and next_visit <= start:
        return None
    # Called before the watch began: not «untouched» any more, in either group. On the day the switch was turned
    # on the moment decides — a call made that morning came before it.
    if any(
        mark.mark_day < start or (start == stretch.started_on and mark.marked_at < stretch.started_at)
        for mark in marks
    ):
        return None
    ends_on = start + timedelta(days=CALL_HOLDOUT_DAYS)
    # One call a day, as among the calls of the period: the latest mark of a day is the call, in whatever order
    # the marks were read.
    calls: dict[date, PauseMark] = {}
    for mark in marks:
        latest = calls.get(mark.mark_day)
        if mark.mark_day < ends_on and (latest is None or mark.marked_at > latest.marked_at):
            calls[mark.mark_day] = mark
    return WatchedPause(
        drawn=holdout_drawn(key, last_visit, stretch.started_on),
        ends_on=ends_on,
        matured=ends_on <= (stretch.ended_on if stretch.ended_on is not None else today),
        came=next_visit is not None and next_visit < ends_on,
        called=bool(calls),
        reached=any(mark.outcome != CALL_NO_ANSWER for mark in calls.values()),
    )


@dataclass
class GroupTally:
    """The pauses of one group of a stretch. Everything but `watched` and `due` counts pauses whose days are over."""

    watched: int = 0
    matured: int = 0
    came: int = 0
    called: int = 0
    reached: int = 0
    # The days the watch of the pauses still running ends on.
    due: list[date] = field(default_factory=list)

    def add(self, pause: WatchedPause) -> None:
        self.watched += 1
        if not pause.matured:
            self.due.append(pause.ends_on)
            return
        self.matured += 1
        self.came += pause.came
        self.called += pause.called
        self.reached += pause.reached


def tally_stretch(
    stretch: Stretch,
    history: dict[PersonKey, list[tuple[date, int]]],
    marks: dict[tuple[PersonKey, date], list[PauseMark]],
    visible_company_ids: set[int],
    today: date,
) -> tuple[GroupTally, GroupTally]:
    """The pauses a stretch watched in the visible branches: those that could be called, those left without a call.

    A pause belongs to the branch of the visit it began with, as a person belongs to the branch of their latest
    visit in the lists.
    """
    callable_group, held_group = GroupTally(), GroupTally()
    for key, visits in history.items():
        if key[0] != stretch.network:
            continue
        days = [day for day, _ in visits]
        # A pause that ended on or before the day of the switch was never watched: the watch begins no earlier.
        first = max(bisect_right(days, stretch.started_on) - 1, 0)
        for index in range(first, len(days)):
            if visits[index][1] not in visible_company_ids:
                continue
            pause = watched_pause(stretch, key, days, index, marks.get((key, days[index]), ()), today)
            if pause is not None:
                (held_group if pause.drawn else callable_group).add(pause)
    return callable_group, held_group


def first_verdict_day(groups: Sequence[GroupTally]) -> date | None:
    """The day both groups will have `VERDICT_MIN_PAUSES` pauses with their days over, by the pauses watched now.

    `None` — the pauses watched today are too few for that, whenever their days end.
    """
    days = []
    for group in groups:
        missing = VERDICT_MIN_PAUSES - group.matured
        if missing <= 0:
            continue
        if missing > len(group.due):
            return None
        days.append(sorted(group.due)[missing - 1])
    return max(days, default=None)


async def _load_stretches(db: AsyncSession, company_ids: list[int]) -> list[Stretch]:
    networks = select(PortalBranch.portal_account_id).where(PortalBranch.company_id.in_(company_ids))
    return merge_stretches(
        (await db.scalars(select(ClientCallHoldout).where(ClientCallHoldout.portal_account_id.in_(networks)))).all()
    )


async def _load_pause_marks(db: AsyncSession, networks: set[int]) -> dict[tuple[PersonKey, date], list[PauseMark]]:
    """Every call mark of the networks by the pause it was made in, whoever made it and in whichever branch."""
    rows = (
        await db.execute(
            select(
                ClientCallMark.portal_account_id,
                ClientCallMark.solo_branch_id,
                ClientCallMark.person_key,
                ClientCallMark.last_visit,
                ClientCallMark.mark_day,
                ClientCallMark.marked_at,
                ClientCallMark.outcome,
            ).where(ClientCallMark.portal_account_id.in_(sorted(networks)))
        )
    ).all()
    marks: dict[tuple[PersonKey, date], list[PauseMark]] = {}
    for network, solo_branch, person, last_visit, mark_day, marked_at, outcome in rows:
        marks.setdefault(((network, int(solo_branch), person), last_visit), []).append(
            PauseMark(mark_day, marked_at, outcome)
        )
    return marks


def _stretch_label(stretch: Stretch, network_labels: dict[int, str]) -> str:
    days = (
        f'с {_day(stretch.started_on)}, включён'
        if stretch.ended_on is None
        else f'{_day(stretch.started_on)} – {_day(stretch.ended_on)}'
    )
    # Several networks are read at once only by the API key and a platform admin outside a network.
    return f'{network_labels[stretch.network]}: {days}' if network_labels else days


def _comparison_rows(label: str, callable_group: GroupTally, held_group: GroupTally) -> list[dict[str, Any]]:
    callable_pct = percent(callable_group.came, callable_group.matured, 1)
    held_pct = percent(held_group.came, held_group.matured, 1)
    both = callable_group.matured and held_group.matured
    return [
        {
            'stretch': label,
            'group': GROUP_CALLABLE,
            'watched': callable_group.watched,
            'matured': callable_group.matured,
            'came': callable_group.came,
            'came_pct': callable_pct,
            'difference': (
                round(100 * (callable_group.came / callable_group.matured - held_group.came / held_group.matured), 1)
                if both
                else None
            ),
            'called_pct': percent(callable_group.called, callable_group.matured, 1),
            'reached_pct': percent(callable_group.reached, callable_group.matured, 1),
        },
        {
            'stretch': label,
            'group': GROUP_HELD,
            'watched': held_group.watched,
            'matured': held_group.matured,
            'came': held_group.came,
            'came_pct': held_pct,
            'difference': None,
            'called_pct': None,
            'reached_pct': None,
        },
    ]


def _whole(points: float) -> int:
    return int(round_half_up_int(abs(points)))


def _out_of_hundred(points: float) -> str:
    """Percentage points as «N из 100»; under one it is said in words, never «0 из 100»."""
    return f'{_whole(points)} из 100' if _whole(points) else 'меньше одного из 100'


def _shares_sentence(callable_group: GroupTally, held_group: GroupTally) -> str:
    return (
        f'За {CALL_HOLDOUT_DAYS} дней пришли: {_pct_text(100 * callable_group.came / callable_group.matured)} из тех, '
        f'кому можно было звонить (всего таких: {callable_group.matured}), и '
        f'{_pct_text(100 * held_group.came / held_group.matured)} из оставленных без звонка '
        f'(всего: {held_group.matured}).'
    )


def verdict_text(stretch: Stretch, callable_group: GroupTally, held_group: GroupTally) -> str:
    """The plain-words verdict of one stretch, from `call_effect` and the numbers it was given."""
    effect = call_effect(
        callable_group.came, callable_group.matured, held_group.came, held_group.matured,
        reached=callable_group.reached,
    )
    if effect.verdict == VERDICT_TOO_EARLY:
        return _too_early_text(stretch, callable_group, held_group)
    shares = _shares_sentence(callable_group, held_group)
    called_share = 100 * callable_group.called / callable_group.matured
    reached_share = _pct_text(100 * callable_group.reached / callable_group.matured)
    called = f'Звонили: {_pct_text(called_share)} тех, кому можно было звонить; дозвонились: {reached_share}.'
    points = _pct_text(abs(effect.difference)).rstrip('%')
    if effect.verdict == VERDICT_NOT_THE_CALLS:
        return (
            f'Разница есть, но звонками её не объяснить. {shares} Разница между группами — {points} п.п., а '
            f'дозвонились только до {reached_share} тех, кому можно было звонить: так много звонки изменить не '
            'могли. Скорее всего, это случайность. Если клиентам звонят, проверьте, что итог звонка отмечают в '
            f'списках раздела «Клиенты». {called}'
        )
    if effect.verdict == VERDICT_CALLS_HELP:
        # `effect.high` is already cut to the share the calls reached.
        least, most = _whole(effect.low), _whole(effect.high)
        likely = f'от {least} до {most}' if 0 < least < most else f'до {most}'
        return (
            f'Звонки возвращают клиентов: благодаря им приходят примерно {_out_of_hundred(effect.difference)} '
            f'клиентов, которым можно было звонить. {shares} Скорее всего, звонки добавляют {likely} пришедших на '
            f'каждые 100 таких клиентов. {called}'
        )
    if effect.verdict == VERDICT_CALLS_HURT:
        return (
            f'Со звонками пришло меньше, чем без них: примерно на {_out_of_hundred(effect.difference)} клиентов. '
            f'{shares} На случайность это не похоже: стоит послушать, как проходят звонки. {called}'
        )
    # `effect.high` is cut here too: calls that reached nobody are not said to help by up to anything.
    ceiling = (
        f' Если звонки и помогают, то не больше чем на {_out_of_hundred(effect.high)} клиентов.'
        if _whole(effect.high)
        else ''
    )
    # Only here: a verdict that sees a difference must not go on to say that one is hard to see.
    few_called = (
        ' Это немного: пока обзванивают не всех, разницу увидеть трудно.'
        if called_share < LOW_CALLED_SHARE_PCT
        else ''
    )
    return (
        f'Разницы не видно. {shares} Такая разница ({points} п.п.) могла получиться случайно.{ceiling} '
        f'{called}{few_called}'
    )


def _too_early_text(stretch: Stretch, callable_group: GroupTally, held_group: GroupTally) -> str:
    counts = (
        f'{CALL_HOLDOUT_DAYS} дней прошли: можно было звонить — {callable_group.matured}, без звонка — '
        f'{held_group.matured}; для вывода нужно хотя бы по {VERDICT_MIN_PAUSES} в каждой группе.'
    )
    if stretch.ended_on is not None:
        return (
            f'Вывода по этому включению не будет: выключатель выключили {_day(stretch.ended_on)}, раньше, чем '
            f'набралось достаточно клиентов. {counts}'
        )
    if not callable_group.matured and not held_group.matured:
        running = (*callable_group.due, *held_group.due)
        if not running:
            # Nobody's days have begun, so no day can be promised: one counted from the switch may be long past.
            return (
                'Пока рано судить. В выбранных филиалах под наблюдением пока никого нет. Первые результаты появятся '
                f'через {CALL_HOLDOUT_DAYS} дней после того, как под наблюдение попадёт первый клиент; для вывода '
                f'нужно хотя бы по {VERDICT_MIN_PAUSES} клиентов в каждой группе.'
            )
        counts = (
            f'{CALL_HOLDOUT_DAYS} дней ещё не прошли ни у одного клиента; первые результаты появятся '
            f'{_day(min(running))}. Для вывода нужно хотя бы по {VERDICT_MIN_PAUSES} клиентов в каждой группе.'
        )
    due = first_verdict_day((callable_group, held_group))
    when = (
        f'По тем, кто уже под наблюдением, столько наберётся к {_day(due)}.'
        if due is not None
        else (
            'Столько наберётся, когда под наблюдение попадёт больше клиентов: сейчас можно звонить — '
            f'{callable_group.watched}, без звонка — {held_group.watched}.'
        )
    )
    return f'Пока рано судить. {counts} {when}'


_COMPARISON_COLUMNS = [
    ('stretch', 'Выключатель', TEXT_FORMAT),
    ('group', 'Группа', TEXT_FORMAT),
    ('watched', 'Клиентов под наблюдением', NUMBER_FORMAT),
    ('matured', f'{CALL_HOLDOUT_DAYS} дней прошло', NUMBER_FORMAT),
    ('came', 'Из них пришли', NUMBER_FORMAT),
    ('came_pct', 'Пришли, %', PERCENT_FORMAT),
    ('difference', 'Разница, п.п.', DECIMAL_FORMAT),
    ('called_pct', 'Звонили, %', PERCENT_FORMAT),
    ('reached_pct', 'Дозвонились, %', PERCENT_FORMAT),
]


async def build_client_calls(req: ReportRequest) -> dict[str, Any]:
    today = factual_branch_date(req.factual_at)
    calls = latest_marks_of_a_day(await _period_marks(req, today))
    stretches = await _load_stretches(req.db, req.allowed_company_ids)
    history: dict[PersonKey, list[tuple[date, int]]] = {}
    if stretches or calls:
        history = await load_visit_history(
            req.db,
            req.allowed_company_ids,
            factual_at=req.factual_at,
            # A past pause needs the whole history; whether somebody came after a call, only the days since it.
            since=None if stretches else min(mark.mark_day for mark in calls),
        )

    total, author_rows, status_rows = tally_calls(calls, history, today)
    comparison_rows, verdicts = await _comparison(req, stretches, history, today)
    base = req.base
    base['cards'] = [
        card('Звонков', total.calls),
        card('Клиентов обзвонили', len(total.people)),
        card('Дозвонились', total.reached),
        card('Сказали, что записались', total.outcomes.get(CALL_BOOKED, 0)),
        card('Просили перезвонить', total.outcomes.get(CALL_CALLBACK, 0)),
        card('Отказались', total.outcomes.get(CALL_REFUSED, 0)),
        # The share below with what it is a share of: a hundred per cent of one call is not of a hundred calls.
        card(f'Звонков, по которым {CAME_WITHIN_DAYS} дней прошли', total.matured),
        card('Из них клиент пришёл', total.came),
        card(f'Пришли за {CAME_WITHIN_DAYS} дней после звонка', percent(total.came, total.matured, 1), PERCENT_FORMAT),
        card(f'Звонков, по которым {CAME_WITHIN_DAYS} дней ещё идут', total.running),
    ]
    base['tables'] = [
        table(
            'calls_by_author',
            'Кто звонил',
            [('author', 'Кто звонил', TEXT_FORMAT), *_CALL_COLUMNS],
            author_rows,
            hide_when_empty=True,
            wrap_headers=True,
        ),
        table(
            'calls_by_status',
            'Статус клиента в момент звонка',
            [('status', 'Статус', TEXT_FORMAT), *_CALL_COLUMNS],
            status_rows,
            hide_when_empty=True,
            wrap_headers=True,
        ),
        table(
            'call_holdout',
            'Что дают звонки: можно звонить и без звонка',
            _COMPARISON_COLUMNS,
            comparison_rows,
            hide_when_empty=True,
            wrap_headers=True,
        ),
    ]
    # The answer first, the definitions last.
    base['notes'] += verdicts
    if not calls:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_NO_CALLS,
            'text': (
                'В выбранных филиалах за этот период не отмечено ни одного звонка. Итог звонка отмечают в списках '
                'раздела «Клиенты».'
            ),
        })
    base['notes'].append({
        'kind': 'formula',
        'title': NOTE_HOW_COUNTED,
        'text': (
            'Звонок — последняя отметка клиента за день в списках раздела «Клиенты»; отменённая отметка не '
            'считается. Период — день звонка, филиал — тот, где клиент был в последний раз перед звонком. '
            '«Дозвонились» — любой итог, кроме «Не дозвонились». «Пришли» — завершённый визит в течение '
            f'{CAME_WITHIN_DAYS} дней после дня звонка; пока они не прошли, звонок стоит в столбце '
            f'«{CAME_WITHIN_DAYS} дней ещё идут» и в долю пришедших не входит. В отчёте только числа, имён и '
            'телефонов клиентов нет.'
        ),
    })
    if stretches:
        base['notes'].append({
            'kind': 'formula',
            'title': NOTE_COMPARISON_RULES,
            'text': (
                f'Пока включён «Каждый {CALL_HOLDOUT_SHARE}-й без звонка», портал случайно оставляет каждого '
                f'{CALL_HOLDOUT_SHARE}-го клиента из «Остывает» и «Под риском» без звонка на {CALL_HOLDOUT_DAYS} '
                'дней — это группа «Без звонка». «Можно звонить» — все остальные такие клиенты, звонили им или нет. '
                f'За обеими группами смотрят {CALL_HOLDOUT_DAYS} дней с одного и того же дня; пришедший — клиент с '
                'завершённым визитом за это время. «Звонили» и «Дозвонились» считаются среди тех, у кого эти дни '
                'уже прошли. Клиент, которому позвонили до начала наблюдения, в сравнение не входит; вернувшийся и '
                'снова пропавший считается ещё раз. Сравнение идёт за всё время работы выключателя и от выбранного '
                'периода не зависит. Вывод учитывает случайность, но изредка ошибается и он: когда звонки на деле '
                'ничего не меняют, примерно один раз из двадцати числа всё же складываются в «помогают» или '
                '«мешают». Чем больше клиентов набралось, тем вывод надёжнее.'
            ),
        })
    return base


async def _comparison(
    req: ReportRequest,
    stretches: Sequence[Stretch],
    history: dict[PersonKey, list[tuple[date, int]]],
    today: date,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rows of the comparison table and a verdict note per stretch; without a stretch, the note that says so."""
    if not stretches:
        return [], [{
            'kind': 'info',
            'title': NOTE_NEVER_ON,
            'text': (
                f'«Каждый {CALL_HOLDOUT_SHARE}-й без звонка» ещё ни разу не включали, поэтому сравнить клиентов, '
                'которым звонили, не с кем. Включает его владелец на странице «Клиенты»; первые результаты появятся '
                f'через {CALL_HOLDOUT_DAYS} дней после включения.'
            ),
        }]
    networks = {stretch.network for stretch in stretches}
    marks = await _load_pause_marks(req.db, networks)
    network_labels: dict[int, str] = {}
    if len(networks) > 1:
        network_labels = {
            int(account_id): label or f'Сеть {account_id}'
            for account_id, label in (
                await req.db.execute(
                    select(PortalAccount.id, PortalAccount.label).where(PortalAccount.id.in_(sorted(networks)))
                )
            ).all()
        }
    visible = set(req.allowed_company_ids)
    rows: list[dict[str, Any]] = []
    verdicts: list[dict[str, Any]] = []
    for stretch in stretches:
        callable_group, held_group = tally_stretch(stretch, history, marks, visible, today)
        label = _stretch_label(stretch, network_labels)
        rows += _comparison_rows(label, callable_group, held_group)
        verdicts.append({
            'kind': 'info',
            'title': NOTE_VERDICT if len(stretches) == 1 else f'{NOTE_VERDICT} ({label})',
            'text': verdict_text(stretch, callable_group, held_group),
        })
    return rows, verdicts


__all__ = [
    'CAME_WITHIN_DAYS',
    'INTERVAL_Z',
    'LOW_CALLED_SHARE_PCT',
    'NOTE_COMPARISON_RULES',
    'NOTE_HOW_COUNTED',
    'NOTE_NEVER_ON',
    'NOTE_NO_CALLS',
    'NOTE_VERDICT',
    'VERDICT_CALLS_HELP',
    'VERDICT_CALLS_HURT',
    'VERDICT_MIN_PAUSES',
    'VERDICT_NOT_THE_CALLS',
    'VERDICT_NO_DIFFERENCE',
    'VERDICT_TOO_EARLY',
    'GroupTally',
    'PauseMark',
    'Stretch',
    'build_client_calls',
    'call_effect',
    'came_after',
    'first_verdict_day',
    'latest_marks_of_a_day',
    'merge_stretches',
    'share_difference_interval',
    'tally_calls',
    'tally_stretch',
    'verdict_text',
    'watched_pause',
    'wilson_interval',
]
