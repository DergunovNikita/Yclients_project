"""Report «Постоянные клиенты по мастерам»: do the regulars come back after a visit, to whom, and how often they come.

Numbers only, as in `reports_new_clients`: no name is read, and the phone stays in the loader's dictionary keys.
The days to come back in, the minimum for a share, the interval and the word against the branch are that report's
own (`RETURN_DAYS`, `MIN_SHARE_CLIENTS`, `return_after`, `ReturnTally`, `against_branch`), so the two reports judge
by one rule.

What is counted is a visit day of a regular: a person of the «Клиенты» section (a phone inside one network) on at
least their `REGULAR_MIN_VISITS`-th day with a completed visit in the network, the line from which the status rule
reads a rhythm of their own. The day belongs to the master and the branch of its earliest visit. «Came back» is
another visit day anywhere in the network within `RETURN_DAYS` days, «to the same master» a visit to that master
in the same days; until those days are over the visit is counted and stays out of both. The cycle is the median of
the days since the person's previous visit day and waits for nothing.

A client comes several times in a period and their visits are alike, so the interval of a share is taken from
what those visits are worth as independent ones (`independent_visits`), not from their plain number.

Only regulars, on purpose. Measured on the network's history of 2024–2026: within ninety days a first visit is
followed by another in about a quarter of the cases, a second or third one in a little over a half, a visit of a
regular in five cases out of six. A master's share over all of their clients therefore follows the share of first
visits among them almost one to one and says who was seated in the chair, not how the master works.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import median
from typing import Any

from client_statuses import REGULAR_MIN_VISITS, PersonVisit, load_visitor_visits
from dashboard_filters import factual_branch_date, staff_in
from plan_fact_payload import round_half_up_int
from report_payload import NO_MASTER, NUMBER_FORMAT, PERCENT_FORMAT, TEXT_FORMAT, ReportRequest, card, table
from reports_clients import branch_horizons
from reports_new_clients import (
    MIN_SHARE_CLIENTS,
    NO_MASTER_CELLS,
    NOTE_BRANCH_LEFT,
    NOTE_HOW_COUNTED,
    NOTE_HOW_TO_READ,
    NOTE_TOO_EARLY,
    RETURN_DAYS,
    ReturnTally,
    against_branch,
    day_text,
    range_text,
    return_after,
    share_bounds,
    titles_of,
)

NOTE_NO_VISITS = 'Визитов постоянных клиентов за период нет'


# --- the rule --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RegularVisit:
    """A visit day of a regular: whose it is, how long after the previous one it came and what followed."""

    day: date
    company_id: int
    staff_id: int | None
    # Days since the person's previous visit day, in whatever branch of the network that was.
    gap_days: int
    # The days to come back in are over, so `back` and `back_to_master` are an answer and not «not yet».
    judged: bool
    back: bool
    back_to_master: bool


def regular_visits_of(
    visits: Sequence[PersonVisit], day_from: date, day_to: date, yesterday: date, left_on: dict[int, date]
) -> list[RegularVisit]:
    """Read one person's visits, oldest first: their visit days of `day_from`…`day_to` on which they were a regular.

    Args:
        yesterday: the last day the visits of a working branch are known in full.
        left_on: the last day of every branch that has left the network. A visit there is judged by that day, like
            a newcomer's first visit (`reports_new_clients.newcomer_of`): silence after it says nothing.
    """
    # Where each visit day begins; the first visit of a day says whose the day is.
    starts = [index for index, visit in enumerate(visits) if not index or visit.day != visits[index - 1].day]
    found = []
    for number in range(REGULAR_MIN_VISITS - 1, len(starts)):
        first = visits[starts[number]]
        if not day_from <= first.day <= day_to:
            continue
        judged, back, back_to_master = return_after(
            visits, starts[number], left_on.get(first.company_id, yesterday)
        )
        found.append(
            RegularVisit(
                day=first.day,
                company_id=first.company_id,
                staff_id=first.staff_id,
                gap_days=(first.day - visits[starts[number - 1]].day).days,
                judged=judged,
                back=back,
                back_to_master=back_to_master,
            )
        )
    return found


# How alike two visits of one client are: the correlation between «a return followed it» of one and of the other.
# Measured on the network's history of 2023–2026 over months, quarters, half-years and years, for masters' rows and
# for branches': 0.10–0.14 for a return to the network and 0.21–0.27 for a return to the same master. The first
# constant is above its range; the second is inside it — at or above every measured value but the months'
# (0.26–0.27), where a client has hardly more than one visit and the correction is next to nothing.
ALIKE_BACK = 0.15
ALIKE_TO_MASTER = 0.25


def independent_visits(visits: int, squares: int, alike: float) -> float:
    """How many independent visits the `visits` of clients amount to for the interval of a share.

    Somebody loyal comes back after most of their visits and somebody leaving after few, so a hundred visits of
    twenty clients say less about a share than a hundred visits of a hundred. The visits are divided by the design
    effect of a share counted over clients, `1 + alike · (m − 1)`, where `m` is how many visits of the same client
    a visit has around it, itself included: `squares / visits`. One visit per client is worth exactly itself.

    Args:
        squares: the sum over clients of the square of their visits among `visits`.
        alike: the correlation between two visits of one client, `ALIKE_BACK` or `ALIKE_TO_MASTER`.
    """
    return visits / (1 + alike * (squares / visits - 1)) if visits else 0.0


@dataclass
class RegularTally(ReturnTally):
    """Visit days of regulars with one master, in one branch or in the whole selection."""

    visits: int = 0
    # The people behind those days. Somebody who sat with two masters is a client of both, so the masters can add
    # up to more than their branch.
    clients: int = 0
    gaps: list[int] = field(default_factory=list)
    # Over clients, the squares of their visits behind either share: `judged` and `with_master`.
    judged_squares: int = 0
    with_master_squares: int = 0

    def add_client(self, visits: Sequence[RegularVisit]) -> None:
        """Count the visits of one client that belong here."""
        self.clients += 1
        for visit in visits:
            self.add(visit)
            self.visits += 1
            self.gaps.append(visit.gap_days)
        judged = [visit for visit in visits if visit.judged]
        self.judged_squares += len(judged) ** 2
        self.with_master_squares += sum(visit.staff_id is not None for visit in judged) ** 2

    @property
    def back_bounds(self) -> tuple[int, int] | None:
        return share_bounds(
            self.back, self.judged, independent_visits(self.judged, self.judged_squares, ALIKE_BACK)
        )

    @property
    def to_master_bounds(self) -> tuple[int, int] | None:
        return share_bounds(
            self.back_to_master,
            self.with_master,
            independent_visits(self.with_master, self.with_master_squares, ALIKE_TO_MASTER),
        )

    @property
    def cycle_days(self) -> int | None:
        """The usual number of days between visits; nothing below `MIN_SHARE_CLIENTS` visits, as for a share."""
        if len(self.gaps) < MIN_SHARE_CLIENTS:
            return None
        return int(round_half_up_int(median(self.gaps)))

    def cells(self) -> dict[str, Any]:
        return {'clients': self.clients, 'visits': self.visits, **super().cells(), 'cycle_days': self.cycle_days}


# The page's words for these numbers say that they count visits, not people: a client comes back many times.
_JUDGED_LABEL = f'Из них {RETURN_DAYS} дней прошло'
_TALLY_COLUMNS = [
    ('clients', 'Клиентов', NUMBER_FORMAT),
    ('visits', 'Визитов', NUMBER_FORMAT),
    ('judged', _JUDGED_LABEL, NUMBER_FORMAT),
    ('back', 'Визитов с возвратом', NUMBER_FORMAT),
    ('back_pct', 'С возвратом, %', PERCENT_FORMAT),
    ('back_range', 'С возвратом, от–до', TEXT_FORMAT),
    ('back_to_master', 'С возвратом к мастеру', NUMBER_FORMAT),
    ('back_to_master_pct', 'К мастеру, %', PERCENT_FORMAT),
    ('back_to_master_range', 'К мастеру, от–до', TEXT_FORMAT),
]
_CYCLE_COLUMN = ('cycle_days', 'Цикл, дней', NUMBER_FORMAT)


# --- the report ------------------------------------------------------------------------------------------------------


async def _period_visits(req: ReportRequest, yesterday: date, left_on: dict[int, date]) -> list[list[RegularVisit]]:
    """The regulars' visit days of the period the viewer may see, person by person: by the day's branch and master."""
    people = await load_visitor_visits(
        req.db,
        req.allowed_company_ids,
        req.start,
        req.end,
        until=req.end + timedelta(days=RETURN_DAYS),
        factual_at=req.factual_at,
    )
    visible = set(req.allowed_company_ids)
    shown = []
    for visits in people.values():
        own = [
            visit
            for visit in regular_visits_of(visits, req.start, req.end, yesterday, left_on)
            if visit.company_id in visible and (req.staff_id is None or staff_in(req.staff_id, visit.staff_id))
        ]
        if own:
            shown.append(own)
    return shown


def _split(visits: Sequence[RegularVisit], key: Callable[[RegularVisit], Any]) -> dict[Any, list[RegularVisit]]:
    parts: dict[Any, list[RegularVisit]] = {}
    for visit in visits:
        parts.setdefault(key(visit), []).append(visit)
    return parts


async def build_regular_clients_by_master(req: ReportRequest) -> dict[str, Any]:
    today = factual_branch_date(req.factual_at)
    left_on = await branch_horizons(req)
    people = await _period_visits(req, today - timedelta(days=1), left_on)
    visits = [visit for own in people for visit in own]
    company_titles, staff_names = await titles_of(req, visits)

    total = RegularTally()
    by_master: dict[tuple[int, int | None], RegularTally] = {}
    by_branch: dict[int, RegularTally] = {}
    for own in people:
        total.add_client(own)
        for master, theirs in _split(own, lambda visit: (visit.company_id, visit.staff_id)).items():
            by_master.setdefault(master, RegularTally()).add_client(theirs)
        for company_id, theirs in _split(own, lambda visit: visit.company_id).items():
            by_branch.setdefault(company_id, RegularTally()).add_client(theirs)

    # As in the report on newcomers: under a staff filter the branches would be the chosen masters' own numbers
    # under the name of what they are compared with, and somebody clamped to their own row is not shown the branch.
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
    master_rows.sort(key=lambda row: (-row['visits'], row['staff_name'], row['staff_key']))
    master_columns = [('staff_name', 'Мастер', TEXT_FORMAT), ('company_title', 'Филиал', TEXT_FORMAT), *_TALLY_COLUMNS]
    if whole_branches:
        master_columns.append(('to_master_vs_branch', 'К мастеру против филиала', TEXT_FORMAT))
    master_columns.append(_CYCLE_COLUMN)
    branch_rows = [
        {'company_id': company_id, 'company_title': company_titles.get(company_id, ''), **tally.cells()}
        for company_id, tally in by_branch.items()
        if whole_branches
    ]
    branch_rows.sort(key=lambda row: (-row['visits'], row['company_title'], row['company_id']))

    several = isinstance(req.staff_id, frozenset)
    of_chosen = 'выбранных мастеров' if several else 'выбранного мастера'
    to_chosen = 'выбранным мастерам' if several else 'выбранному мастеру'

    base = req.base
    base['cards'] = [
        card('Постоянных клиентов', total.clients),
        card('Их визитов', total.visits),
        card(_JUDGED_LABEL, total.judged),
        card(f'Визитов с возвратом за {RETURN_DAYS} дней', total.back),
        card('Визитов с возвратом к тому же мастеру', total.back_to_master),
        card('С возвратом, %', total.back_share, PERCENT_FORMAT),
        card('С возвратом, от–до %', range_text(total.back_bounds), TEXT_FORMAT),
        card('К тому же мастеру, %', total.to_master_share, PERCENT_FORMAT),
        card('К тому же мастеру, от–до %', range_text(total.to_master_bounds), TEXT_FORMAT),
        card('Цикл стрижки, дней', total.cycle_days),
    ]
    base['tables'] = [
        table(
            'regular_clients_by_master',
            'Мастера: возвращаются ли к ним постоянные клиенты',
            master_columns,
            master_rows,
            hide_when_empty=True,
            wrap_headers=True,
        ),
        table(
            'regular_clients_by_branch',
            'Филиалы: с чем сравнивать мастера',
            [('company_title', 'Филиал', TEXT_FORMAT), *_TALLY_COLUMNS, _CYCLE_COLUMN],
            branch_rows,
            hide_when_empty=True,
            wrap_headers=True,
        ),
    ]
    # A branch that has left shows no visits after its last day: its visits without an answer never get one.
    never_judged = sum(1 for visit in visits if not visit.judged and visit.company_id in left_on)
    waiting = [visit.day for visit in visits if not visit.judged and visit.company_id not in left_on]
    if not visits:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_NO_VISITS,
            'text': (
                'В выбранных филиалах за этот период не было визитов постоянных клиентов.'
                if whole_branches else
                f'У {of_chosen} за этот период не было визитов постоянных клиентов.'
            ),
        })
    elif not total.judged and waiting:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_TOO_EARLY,
            'text': (
                f'Ответа, был ли после визита возврат, пока нет ни по одному из этих визитов: в работающих филиалах '
                f'{RETURN_DAYS} дней после визита ещё идут, первый ответ появится не раньше '
                f'{day_text(min(waiting) + timedelta(days=RETURN_DAYS + 1))}. В работающих филиалах ответ уже есть '
                'по визитам не позже '
                f'{day_text(today - timedelta(days=RETURN_DAYS + 1))}. Цикл стрижки от этого срока не зависит.'
            ),
        })
    if never_judged:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_BRANCH_LEFT,
            'text': (
                f'Визитов, по которым отчёт не даёт ответа: {never_judged}. Их филиал ушёл из сети раньше, чем '
                f'прошли {RETURN_DAYS} дней после визита, и его визиты после ухода порталу не видны. Считать '
                'возвратом только приход в другой филиал значило бы занизить долю, поэтому эти визиты входят в '
                '«Визитов» и в цикл, но не в «Визитов с возвратом» и не в проценты с возвратом.'
            ),
        })
    base['notes'].append({
        'kind': 'formula',
        'title': NOTE_HOW_COUNTED,
        'text': (
            f'Постоянный клиент — человек, который пришёл в сеть хотя бы в {REGULAR_MIN_VISITS}-й раз: один на всю '
            'сеть, по номеру телефона, как в разделе «Клиенты». Это не статус «Постоянный» того раздела: статус — о '
            'сегодняшнем дне и только о тех, кто держит свой ритм, поэтому числа различаются. '
            'Считаются его визиты в выбранный период начиная с '
            f'{REGULAR_MIN_VISITS}-го по счёту в сети: более ранние визиты человека сюда не входят, даже если '
            'пришлись на период (несколько визитов за день — один). Каждый визит записан за мастером и филиалом '
            'самого раннего визита дня. «Клиентов» — сколько разных людей сделали эти визиты; побывавший у двух '
            'мастеров есть у обоих, поэтому сумма по мастерам и по филиалам может быть больше итога. '
            '«С возвратом» и «к мастеру» — это число визитов, а не людей: за период один клиент приходит несколько '
            'раз, и каждый его визит считается отдельно; проценты — доли визитов. '
            f'Визит с возвратом — после него клиент пришёл ещё раз в любой филиал сети за {RETURN_DAYS} дней; '
            '«с возвратом к мастеру» — был в эти дни у того же мастера (доля — от визитов, у которых мастер был). '
            f'Пока {RETURN_DAYS} дней после визита не прошли, он есть в «Визитов» и в цикле, но не в «Визитов с '
            'возвратом» и не в процентах. Цикл стрижки — сколько дней обычно проходит от предыдущего визита клиента '
            '(в любом филиале сети) до этого: в половине случаев клиент пришёл раньше, в половине — позже.'
        ),
    })
    base['notes'].append({
        'kind': 'info',
        'title': NOTE_HOW_TO_READ,
        'text': (
            f'Процент визитов с возвратом показан, когда {RETURN_DAYS} дней прошли хотя бы после {MIN_SHARE_CLIENTS} '
            f'визитов (для «к мастеру» — визитов, у которых был мастер), цикл — от {MIN_SHARE_CLIENTS} визитов: на '
            'меньшем числе они скачут от случайности. «От–до» — пределы, в которых лежит настоящая доля; визиты одного '
            'клиента похожи друг на друга, поэтому чем меньше разных клиентов за визитами, тем пределы шире. Все числа '
            '«с возвратом» — это визиты, а не люди. Новичков здесь нет намеренно: после первого визита возврат '
            'бывает в несколько раз реже, и доля по всем визитам показывала бы, сколько новичков досталось мастеру, '
            'а не как он работает; о них — отчёт «Новые клиенты по мастерам». '
            + (
                'Мастеров сравнивайте по «к мастеру» и с их филиалом, а не с мастерами других филиалов: «выше» или '
                '«ниже» стоит, когда доля филиала выходит за «от–до» мастера, «не отличить» — когда разница может '
                'быть случайной. Низкая доля бывает и у мастера, который ушёл или редко выходит: к нему не '
                'вернуться. Цикл — привычка клиентов и филиала: между мастерами он различается мало и во многом '
                'случайно, по нему мастеров не сравнивайте.'
                if whole_branches else
                f'Показаны только визиты к {to_chosen}; возвратом '
                'считается визит к любому мастеру сети. Таблицы филиалов и сравнения с филиалом здесь нет.'
            )
        ),
    })
    return base


__all__ = [
    'ALIKE_BACK',
    'ALIKE_TO_MASTER',
    'NOTE_BRANCH_LEFT',
    'NOTE_HOW_COUNTED',
    'NOTE_HOW_TO_READ',
    'NOTE_NO_VISITS',
    'NOTE_TOO_EARLY',
    'RegularTally',
    'RegularVisit',
    'build_regular_clients_by_master',
    'independent_visits',
    'regular_visits_of',
]
