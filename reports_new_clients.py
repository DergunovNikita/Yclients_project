"""Report «Новые клиенты по мастерам»: whose chair the newcomers of a period sat in, and whether they came back.

Numbers only. No name is read; the phone is read as the key that makes a person (`PersonKey`), stays in the
loader's dictionary keys and never reaches the payload.

A newcomer is a person of the «Клиенты» section (a phone inside one network, `client_statuses`) whose first
completed visit in the network falls on the period. They are counted to the master and the branch of that visit.
«Came back» is another visit day anywhere in the network within `RETURN_DAYS` days, «to the same master» a visit
to that master in the same days; until those days are over the newcomer is counted as new and stays out of both.

A master's share is a small sample: it is printed with an interval, and only from `MIN_SHARE_CLIENTS` newcomers
whose days are over. The rule is this module's pure functions; like the status rule it has no SQL twin.

The same days, minimum, interval and word against the branch judge the visits of regulars in
`reports_regular_clients`, which takes them from here (`return_after`, `ReturnTally`, `against_branch`).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select

from client_statuses import PersonVisit, load_newcomer_visits
from dashboard_filters import factual_branch_date, staff_in
from models import Company, Staff
from plan_fact_payload import round_half_up_int
from report_common import month_key, month_label, month_starts, percent, short_month_label
from report_payload import (
    NO_MASTER,
    NUMBER_FORMAT,
    PERCENT_FORMAT,
    TEXT_FORMAT,
    ReportRequest,
    card,
    chart,
    table,
)
from reports_client_calls import wilson_interval
from reports_clients import branch_horizons

# «Came back» is a visit within this many days of the first one. Measured on the network's history (first visits of
# 2023–2025, 16 thousand people): of the newcomers who return within a year, 57% have done so by day 60, 73% by
# day 90, 81% by day 120 and 90% by day 180. Ninety days keeps three returns out of four and lets a quarter be read
# three months after it ends; a longer wait adds little and delays every answer. A first return after day 90 makes
# a regular in a third of the cases at best, against 43–53% before it, and masters rank by 90 days as by the year
# (0.95; 60 days — 0.92, 120 — 0.97). Agreed by the owner on 30.12.2026.
RETURN_DAYS = 90
# A share is printed from this many newcomers whose days are over. With fewer it swings by tens of points on a
# handful of people (30 newcomers at 30% is anywhere from 17% to 48%). Thirty is the low end, agreed by the owner on
# 30.12.2026 with the interval and the word against the branch next to it: two random halves of one master's
# newcomers, 30 each, agree at 0.47 on «к мастеру» and at 0.28 on «вернулись» (50 each — 0.56 and 0.39). For
# «к мастеру» the thirty are counted among those whose first visit had a master (`Tally.with_master`).
MIN_SHARE_CLIENTS = 30
# The ladder stops at the visit after the one that makes a regular by the status rule (`REGULAR_MIN_VISITS`).
LADDER_STEPS = 5

# Titles of the notes the tests look up (their wording is free to change, these names are not).
NOTE_HOW_COUNTED = 'Как считается'
NOTE_HOW_TO_READ = 'Как читать'
NOTE_TOO_EARLY = 'Пока рано судить'
NOTE_BRANCH_LEFT = 'Филиал ушёл из сети'
NOTE_NO_NEWCOMERS = 'Новых клиентов за период нет'

# The cells of the column that says whether a master's «к мастеру» share can be told from the branch's.
ABOVE_BRANCH, BELOW_BRANCH, LIKE_BRANCH = 'выше', 'ниже', 'не отличить'


# --- the rule --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Newcomer:
    """Somebody new, as the report counts them: whose they are and what became of them."""

    first_day: date
    company_id: int
    staff_id: int | None
    # Days with a visit so far, the first one included.
    visit_days: int
    # The days to come back in are over, so `back` and `back_to_master` are an answer and not «not yet».
    judged: bool
    back: bool
    back_to_master: bool


def return_after(visits: Sequence[PersonVisit], position: int, last_day: date) -> tuple[bool, bool, bool]:
    """What followed `visits[position]`, one of a person's visits listed oldest first: judged, back, back to the master.

    Args:
        last_day: the last day the visits are known in full for the branch of that visit — yesterday, or the day a
            branch that has left the network stopped reporting. A visit whose `RETURN_DAYS` days reach past it is not
            judged, whatever is known after it: silence after that day says nothing, and a visit to another branch
            alone would count the ones who moved and none of the ones who stayed.
    """
    first = visits[position]
    until = first.day + timedelta(days=RETURN_DAYS)
    if until > last_day:
        return False, False, False
    back = to_master = False
    for index in range(position + 1, len(visits)):
        visit = visits[index]
        if visit.day > until:
            break
        if visit.day > first.day:
            back = True
            to_master = to_master or (first.staff_id is not None and visit.staff_id == first.staff_id)
    return True, back, to_master


def newcomer_of(visits: Sequence[PersonVisit], last_day: date) -> Newcomer:
    """Read one person's visits, oldest first.

    Args:
        last_day: the last day the visits are known in full for the branch of the first visit (see `return_after`).
    """
    first = visits[0]
    judged, back, back_to_master = return_after(visits, 0, last_day)
    return Newcomer(
        first_day=first.day,
        company_id=first.company_id,
        staff_id=first.staff_id,
        visit_days=len({visit.day for visit in visits}),
        judged=judged,
        back=back,
        back_to_master=back_to_master,
    )


def _share(came: int, of: int) -> float | None:
    return percent(came, of, 1) if of >= MIN_SHARE_CLIENTS else None


def share_bounds(came: int, of: int, worth: float | None = None) -> tuple[int, int] | None:
    """The interval the true share lies in, as whole per cent; nothing where the share itself is not printed.

    Args:
        worth: how many independent ones the `of` amount to where they are not independent — several visits of
            one client in `reports_regular_clients`. The share stays `came / of`; only the interval widens.
    """
    if of < MIN_SHARE_CLIENTS:
        return None
    successes, total = (came, of) if worth is None else (came * worth / of, worth)
    low, high = (int(round_half_up_int(100 * bound)) for bound in wilson_interval(successes, total))
    return low, high


def range_text(bounds: tuple[int, int] | None) -> str | None:
    return None if bounds is None else f'{bounds[0]}–{bounds[1]}'


@dataclass
class ReturnTally:
    """Who came back, of one master, one branch or the whole selection.

    What is judged is a newcomer here and a visit of a regular in `reports_regular_clients`: anything with
    `judged`, `staff_id`, `back` and `back_to_master`.
    """

    judged: int = 0
    # Of the judged, those that had a master. Only they can come back «to the same master», so the share of it is
    # taken of them: in some branches and years up to a third of the first visits name no master, and counted in,
    # they would pull the branch's share down and put masters «above» it.
    with_master: int = 0
    back: int = 0
    back_to_master: int = 0

    def add(self, one: Any) -> None:
        self.judged += one.judged
        self.with_master += one.judged and one.staff_id is not None
        self.back += one.back
        self.back_to_master += one.back_to_master

    @property
    def back_share(self) -> float | None:
        return _share(self.back, self.judged)

    @property
    def back_bounds(self) -> tuple[int, int] | None:
        return share_bounds(self.back, self.judged)

    @property
    def to_master_share(self) -> float | None:
        return _share(self.back_to_master, self.with_master)

    @property
    def to_master_bounds(self) -> tuple[int, int] | None:
        return share_bounds(self.back_to_master, self.with_master)

    def cells(self) -> dict[str, Any]:
        return {
            'judged': self.judged,
            'back': self.back,
            'back_pct': self.back_share,
            'back_range': range_text(self.back_bounds),
            'back_to_master': self.back_to_master,
            'back_to_master_pct': self.to_master_share,
            'back_to_master_range': range_text(self.to_master_bounds),
        }


@dataclass
class Tally(ReturnTally):
    """Newcomers of one master, one branch, one month or the whole selection."""

    new: int = 0

    def add(self, newcomer: Newcomer) -> None:
        super().add(newcomer)
        self.new += 1

    def cells(self) -> dict[str, Any]:
        return {'new': self.new, **super().cells()}


# Short headers: the row is wide.
_TALLY_COLUMNS = [
    ('new', 'Новых', NUMBER_FORMAT),
    ('judged', f'{RETURN_DAYS} дней прошло', NUMBER_FORMAT),
    ('back', 'Вернулись', NUMBER_FORMAT),
    ('back_pct', 'Вернулись, %', PERCENT_FORMAT),
    ('back_range', 'Вернулись, от–до', TEXT_FORMAT),
    ('back_to_master', 'К мастеру', NUMBER_FORMAT),
    ('back_to_master_pct', 'К мастеру, %', PERCENT_FORMAT),
    ('back_to_master_range', 'К мастеру, от–до', TEXT_FORMAT),
]


def against_branch(master: ReturnTally, branch: ReturnTally) -> str | None:
    """Whether a master's share of those back to the same master can be told from the branch's.

    Read off the numbers the page prints, so the word never argues with them: the branch's share against the
    master's «от–до». The branch counts the master's own newcomers too, which only makes the word harder to earn;
    visits without a master are in neither share (`ReturnTally.with_master`), and their own row gets no word.
    «Вернулись» gets no such word: masters of one branch differ in it too little for a few dozen newcomers to show
    (see `MIN_SHARE_CLIENTS`), and half of the words would be chance.
    """
    bounds, share = master.to_master_bounds, branch.to_master_share
    if bounds is None or share is None:
        return None
    low, high = bounds
    if share < low:
        return ABOVE_BRANCH
    if share > high:
        return BELOW_BRANCH
    return LIKE_BRANCH


# A visit without a master has nobody to come back to: the row says nothing instead of a zero.
NO_MASTER_CELLS = {'back_to_master': None, 'back_to_master_pct': None, 'back_to_master_range': None}


def ladder_rows(newcomers: Iterable[Newcomer]) -> list[dict[str, Any]]:
    """How many newcomers have reached each visit so far, the first one included.

    Counted to date, with no days to wait for, so a share here needs `MIN_SHARE_CLIENTS` of the people it is a
    share of (the newcomers, the ones who reached the visit before), whether their days to come back are over or not.
    """
    reached = [0] * LADDER_STEPS
    for newcomer in newcomers:
        for step in range(min(newcomer.visit_days, LADDER_STEPS)):
            reached[step] += 1
    rows = []
    for step, clients in enumerate(reached):
        previous = reached[step - 1] if step else None
        rows.append({
            'step': f'{step + 1}-й визит',
            'clients': clients,
            'of_new_pct': percent(clients, reached[0], 1) if reached[0] >= MIN_SHARE_CLIENTS else None,
            'of_previous_pct': (
                percent(clients, previous, 1) if previous is not None and previous >= MIN_SHARE_CLIENTS else None
            ),
        })
    return rows


# --- the report ------------------------------------------------------------------------------------------------------


def day_text(day: date) -> str:
    return day.strftime('%d.%m.%Y')


async def _period_newcomers(req: ReportRequest, yesterday: date, left_on: dict[int, date]) -> list[Newcomer]:
    """The newcomers of the period the viewer may see: by the branch of the first visit, and by its master.

    Args:
        left_on: the last day of every visible branch that has left the network (`branch_horizons`).
    """
    people = await load_newcomer_visits(
        req.db, req.allowed_company_ids, req.start, req.end, factual_at=req.factual_at
    )
    visible = set(req.allowed_company_ids)
    newcomers = []
    for visits in people.values():
        first = visits[0]
        if first.company_id not in visible:
            continue
        if req.staff_id is not None and not staff_in(req.staff_id, first.staff_id):
            continue
        newcomers.append(newcomer_of(visits, left_on.get(first.company_id, yesterday)))
    return newcomers


async def titles_of(req: ReportRequest, counted: Sequence[Any]) -> tuple[dict[int, str], dict[int, str]]:
    """Titles of the branches and names of the masters of whatever is counted (anything with both ids)."""
    company_ids = sorted({one.company_id for one in counted})
    staff_ids = sorted({one.staff_id for one in counted if one.staff_id is not None})
    companies = (
        (await req.db.execute(select(Company.id, Company.title).where(Company.id.in_(company_ids)))).all()
        if company_ids else []
    )
    staff = (
        (await req.db.execute(select(Staff.id, Staff.name).where(Staff.id.in_(staff_ids)))).all()
        if staff_ids else []
    )
    return (
        {int(company_id): title or '' for company_id, title in companies},
        {int(staff_id): name or '' for staff_id, name in staff},
    )


def _month_rows(newcomers: Iterable[Newcomer], months: Sequence[date]) -> list[dict[str, Any]]:
    """The newcomers by the month of the first visit, every month of the axis present: the rows add up to the total."""
    by_month = {month: Tally() for month in months}
    for newcomer in newcomers:
        by_month.setdefault(newcomer.first_day.replace(day=1), Tally()).add(newcomer)
    return [
        {'month': month_label(month_key(month)), 'month_key': month_key(month), **by_month[month].cells()}
        for month in sorted(by_month)
    ]


def _month_charts(month_rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The shares by month as a line, where there is a line to draw: two months with a share at least."""
    if sum(row['back_pct'] is not None for row in month_rows) < 2:
        return []
    return [
        chart(
            'new_clients_back_by_month',
            f'Доля вернувшихся за {RETURN_DAYS} дней, по месяцу первого визита',
            'line',
            [short_month_label(row['month_key']) for row in month_rows],
            [
                {'label': label, 'data': [row[key] for row in month_rows], 'format': PERCENT_FORMAT}
                for key, label in (('back_pct', 'Вернулись'), ('back_to_master_pct', 'К тому же мастеру'))
            ],
            x_kind='time',
        )
    ]


async def build_new_clients_by_master(req: ReportRequest) -> dict[str, Any]:
    today = factual_branch_date(req.factual_at)
    # Built first: an axis over the length limit is a 400, and it should not cost the queries below.
    months = month_starts(req.start, min(req.end, today))
    left_on = await branch_horizons(req)
    newcomers = await _period_newcomers(req, today - timedelta(days=1), left_on)
    company_titles, staff_names = await titles_of(req, newcomers)

    total = Tally()
    by_master: dict[tuple[int, int | None], Tally] = {}
    by_branch: dict[int, Tally] = {}
    for newcomer in newcomers:
        total.add(newcomer)
        by_master.setdefault((newcomer.company_id, newcomer.staff_id), Tally()).add(newcomer)
        by_branch.setdefault(newcomer.company_id, Tally()).add(newcomer)

    # Under a staff filter the branches would repeat the chosen masters' own numbers and pass them off as the
    # branch they are compared with; and somebody clamped to their own row is not shown the branch's — neither
    # its numbers nor on which side of it they stand.
    whole_branches = req.staff_id is None
    master_rows = [
        {
            'staff_key': f'{company_id}:{staff_id if staff_id is not None else "none"}',
            'staff_id': staff_id,
            'staff_name': (staff_names.get(staff_id) if staff_id is not None else None) or NO_MASTER,
            'company_title': company_titles.get(company_id, ''),
            **tally.cells(),
            **(NO_MASTER_CELLS if staff_id is None else {}),
            **({'to_master_vs_branch': against_branch(tally, by_branch[company_id])} if whole_branches else {}),
        }
        for (company_id, staff_id), tally in by_master.items()
    ]
    master_rows.sort(key=lambda row: (-row['new'], row['staff_name'], row['staff_key']))
    master_columns = [('staff_name', 'Мастер', TEXT_FORMAT), ('company_title', 'Филиал', TEXT_FORMAT), *_TALLY_COLUMNS]
    if whole_branches:
        master_columns.append(('to_master_vs_branch', 'К мастеру против филиала', TEXT_FORMAT))
    branch_rows = [
        {'company_id': company_id, 'company_title': company_titles.get(company_id, ''), **tally.cells()}
        for company_id, tally in by_branch.items()
        if whole_branches
    ]
    branch_rows.sort(key=lambda row: (-row['new'], row['company_title'], row['company_id']))

    month_rows = _month_rows(newcomers, months)

    chosen_masters = 'выбранных мастеров' if isinstance(req.staff_id, frozenset) else 'выбранного мастера'

    base = req.base
    base['cards'] = [
        card('Новых клиентов', total.new),
        card(f'Из них {RETURN_DAYS} дней прошло', total.judged),
        card(f'Вернулись за {RETURN_DAYS} дней', total.back),
        card('Вернулись к тому же мастеру', total.back_to_master),
        card('Вернулись, %', total.back_share, PERCENT_FORMAT),
        card('Вернулись, от–до %', range_text(total.back_bounds), TEXT_FORMAT),
        card('К тому же мастеру, %', total.to_master_share, PERCENT_FORMAT),
        card('К тому же мастеру, от–до %', range_text(total.to_master_bounds), TEXT_FORMAT),
    ]
    base['charts'] = _month_charts(month_rows)
    base['tables'] = [
        table(
            'new_clients_by_master',
            'Мастера: кому достались новые клиенты и вернулись ли они',
            master_columns,
            master_rows,
            hide_when_empty=True,
            wrap_headers=True,
        ),
        table(
            'new_clients_by_branch',
            'Филиалы: с чем сравнивать мастера',
            [('company_title', 'Филиал', TEXT_FORMAT), *_TALLY_COLUMNS],
            branch_rows,
            hide_when_empty=True,
            wrap_headers=True,
        ),
        table(
            'new_clients_by_month',
            'Месяцы: сколько пришло новых клиентов и вернулись ли они',
            [('month', 'Месяц первого визита', TEXT_FORMAT), *_TALLY_COLUMNS],
            month_rows if newcomers else [],
            hide_when_empty=True,
            wrap_headers=True,
            row_key='month',
            x_kind='time',
        ),
        table(
            'new_clients_ladder',
            'Лестница визитов: до какого визита новые клиенты дошли к сегодняшнему дню',
            [
                ('step', 'Визит', TEXT_FORMAT),
                ('clients', 'Клиентов', NUMBER_FORMAT),
                ('of_new_pct', '% от новых', PERCENT_FORMAT),
                ('of_previous_pct', '% от предыдущего визита', PERCENT_FORMAT),
            ],
            ladder_rows(newcomers) if newcomers else [],
            hide_when_empty=True,
            wrap_headers=True,
        ),
    ]
    # A branch that has left shows no visits after its last day: its newcomers without an answer never get one,
    # even those seen at another branch since (counting only them would understate the share).
    never_judged = sum(1 for newcomer in newcomers if not newcomer.judged and newcomer.company_id in left_on)
    waiting = [
        newcomer.first_day for newcomer in newcomers if not newcomer.judged and newcomer.company_id not in left_on
    ]
    if not newcomers:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_NO_NEWCOMERS,
            'text': (
                'В выбранных филиалах за этот период никто не пришёл впервые.'
                if whole_branches else
                f'У {chosen_masters} за этот период никто не пришёл впервые.'
            ),
        })
    elif not total.judged and waiting:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_TOO_EARLY,
            'text': (
                f'Ответа пока нет ни по одному из этих новых клиентов: в работающих филиалах {RETURN_DAYS} дней '
                'после первого визита ещё идут, первый ответ появится не раньше '
                f'{day_text(min(waiting) + timedelta(days=RETURN_DAYS + 1))}. В работающих филиалах ответ уже есть по '
                f'тем, кто впервые пришёл не позже {day_text(today - timedelta(days=RETURN_DAYS + 1))}.'
            ),
        })
    if never_judged:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_BRANCH_LEFT,
            'text': (
                f'Новых клиентов, по которым отчёт не даёт ответа: {never_judged}. Их филиал ушёл из сети раньше, '
                f'чем прошли {RETURN_DAYS} дней после первого визита, и его визиты после ухода порталу не видны. '
                'Считать вернувшимися только тех, кто пришёл в другой филиал, значило бы занизить долю, поэтому '
                'они входят в «Новых» и в лестницу визитов, но не в «вернулись» и не в проценты вернувшихся.'
            ),
        })
    base['notes'].append({
        'kind': 'formula',
        'title': NOTE_HOW_COUNTED,
        'text': (
            'Новый клиент — человек, который впервые пришёл в сеть в выбранный период: один на всю сеть, по номеру '
            'телефона, как в разделе «Клиенты». Обзор и отчёт «Новые и повторные клиенты» считают впервые пришедших '
            'в филиал, поэтому новых там обычно больше. Клиент записан за мастером и филиалом первого визита. '
            f'«Вернулся» — пришёл ещё раз в любой филиал сети за {RETURN_DAYS} дней; «к мастеру» — был в эти дни у '
            'того же мастера (доля — от тех, чей первый визит был у мастера). '
            f'Пока {RETURN_DAYS} дней не прошли, клиент есть в «Новых» и в лестнице, но не в '
            '«вернулись» и не в процентах вернувшихся. Таблица месяцев раскладывает тех же клиентов по месяцу '
            'первого визита. Лестница считает визиты к любым мастерам сети на сегодня: у недавнего периода она '
            'ещё вырастет.'
        ),
    })
    base['notes'].append({
        'kind': 'info',
        'title': NOTE_HOW_TO_READ,
        'text': (
            f'Процент вернувшихся показан, когда {RETURN_DAYS} дней прошли хотя бы у {MIN_SHARE_CLIENTS} новых '
            'клиентов (для «к мастеру» — из тех, чей первый визит был у мастера), в лестнице — когда клиентов, от '
            'числа которых он взят, не меньше '
            f'{MIN_SHARE_CLIENTS}: на меньшем числе процент скачет от случайности. «От–до» — пределы, в которых '
            'лежит настоящая доля. '
            + (
                'Мастеров сравнивайте по «к мастеру» и с их филиалом, а не с мастерами других филиалов: «выше» или '
                '«ниже» стоит, когда доля филиала выходит за «от–до» мастера, «не отличить» — когда разница может '
                'быть случайной. '
                if whole_branches else
                f'Показаны только клиенты, чей первый визит был у {chosen_masters}; «вернулись» и лестница считают '
                'визиты к любым мастерам сети. Таблицы филиалов и сравнения с филиалом здесь нет. '
            )
            + 'Квартала для мастера обычно мало — берите полгода или год.'
        ),
    })
    return base


__all__ = [
    'ABOVE_BRANCH',
    'BELOW_BRANCH',
    'LADDER_STEPS',
    'LIKE_BRANCH',
    'MIN_SHARE_CLIENTS',
    'NOTE_BRANCH_LEFT',
    'NOTE_HOW_COUNTED',
    'NOTE_HOW_TO_READ',
    'NOTE_NO_NEWCOMERS',
    'NOTE_TOO_EARLY',
    'NO_MASTER_CELLS',
    'RETURN_DAYS',
    'Newcomer',
    'ReturnTally',
    'Tally',
    'against_branch',
    'build_new_clients_by_master',
    'day_text',
    'ladder_rows',
    'newcomer_of',
    'range_text',
    'return_after',
    'share_bounds',
    'titles_of',
]
