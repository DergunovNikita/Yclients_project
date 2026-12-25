"""Builders for the payment-method and Yandex Pay reports."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

from sqlalchemy import select

from dashboard_filters import factual_branch_date, staff_in
from dashboard_service import _source_coverage_status
from branches import fetch_branches
from models import Staff
from payment_methods import (
    DAILY_ENTRY_FROM,
    REASON_STARTS_MID_MONTH,
    fetch_payment_breakdown,
    fetch_yandex_pay_daily_entries,
)
from report_common import (
    describe_days,
    describe_months,
    format_day,
    format_rubles,
    month_end,
    month_label,
    percent,
    period_key,
    period_starts,
    short_month_label,
)
from report_payload import (
    MONEY_FORMAT,
    NUMBER_FORMAT,
    PERCENT_FORMAT,
    TEXT_FORMAT,
    ReportRequest,
    card,
    chart,
    table,
)
from yandex_pay_daily import fetch_yandex_pay_shift_facts

# Note titles. Tests look notes up by these constants, so renaming a note's wording cannot turn a check that
# a note is absent into one that passes for any reason.
NOTE_NO_DATA = 'Нет данных'
NOTE_METHODOLOGY = 'Методика'
NOTE_NOT_COUNTED = 'Яндекс Пэй не учтён'
NOTE_MISSING_MONTHS = 'Яндекс Пэй введён не за все месяцы'
NOTE_MISSING_DAYS = 'Яндекс Пэй введён не за все дни'
NOTE_PARTIAL_MONTH = 'Яндекс Пэй внесён не за весь месяц'
NOTE_ABOVE_CASHLESS = 'Яндекс Пэй больше безналичных YClients'
NOTE_ABOVE_CASHLESS_BY_MONTH = 'Яндекс Пэй больше безналичных YClients по месяцам'
NOTE_BEFORE_DAILY_ENTRY = f'Дни до {DAILY_ENTRY_FROM:%d.%m.%Y} не входят'
NOTE_ABOVE_CASHLESS_OF_DAY = 'Яндекс Пэй больше безнала YClients за день'
NOTE_OFF_SHIFT = 'Яндекс Пэй введён за дни без смены'
NOTE_SHIFTS_WITHOUT_ENTRY = 'Смены без введённого Яндекс Пэй'
NOTE_UNATTRIBUTED = 'Не распределено'


async def build_payment_methods(req: ReportRequest) -> dict[str, Any]:
    base = req.base
    breakdown = await fetch_payment_breakdown(req.db, req.start, req.end, req.allowed_company_ids, req.factual_at)
    branches = breakdown['branches']
    multi = len(branches) > 1
    # Revenue includes top-ups, so the coverage verdict is the Overview's, not a new one.
    source_status, missing_components = await _source_coverage_status(
        req.db, req.start, req.end, None, None, company_ids_override=req.allowed_company_ids
    )
    base['missing_sources'] = sorted(missing_components)
    if source_status == 'partial':
        base['source_status'] = 'partial'
    if not branches:
        # Every branch of the selection is outside its reporting window for this period: there
        # is no column to draw, and a table of one "Показатель" header reads as a broken report.
        base['notes'].append({
            'kind': 'warning',
            'title': NOTE_NO_DATA,
            'text': 'За выбранный период у филиала нет данных: он не входил в отчётность за эти даты.',
        })
        return base

    def total_of(key: str) -> float | None:
        values = [branch[key] for branch in branches if branch[key] is not None]
        # `+ 0.0` keeps a cancelled-out sum from rounding to -0.0, which the SPA prints as "-0".
        return round(sum(values), 2) + 0.0 if values else None

    total = {
        'revenue': total_of('revenue') or 0.0,
        'cash': total_of('cash') or 0.0,
        'cashless': total_of('cashless') or 0.0,
        'yandex_pay': total_of('yandex_pay'),
        'other': total_of('other') or 0.0,
    }
    forms = [('cash', 'Наличные'), ('cashless', 'Безналичные'), ('yandex_pay', 'Яндекс Пэй')]
    if any(branch['other'] for branch in branches):
        forms.append(('other', 'Прочие кассы'))

    def share(value: float | None, revenue: float) -> float | None:
        return percent(value, revenue, 2) if value is not None else None

    def positive_or_none(value: float | None) -> float | None:
        return value if value is not None and value >= 0 else None

    columns = ([('total', 'Все филиалы')] if multi else []) + [
        (f"company_{branch['company_id']}", branch['title']) for branch in branches
    ]
    column_values = ([total] if multi else []) + branches

    def metric_row(label: str, key: str, as_share: bool) -> dict[str, Any]:
        row: dict[str, Any] = {'metric': label}
        for (column_key, _), values in zip(columns, column_values):
            row[column_key] = share(values[key], values['revenue']) if as_share else values[key]
        return row

    base['cards'] = [
        card('Выручка', total['revenue'], MONEY_FORMAT),
        card('Доля наличных', share(total['cash'], total['revenue']), PERCENT_FORMAT),
        card('Доля безналичных', share(total['cashless'], total['revenue']), PERCENT_FORMAT),
        card('Доля Яндекс Пэй в выручке', share(total['yandex_pay'], total['revenue']), PERCENT_FORMAT),
        card(
            'Доля Яндекс Пэй в безнале YClients',
            share(total['yandex_pay'], sum(branch['cashless_yclients'] for branch in branches)),
            PERCENT_FORMAT,
        ),
    ]
    # The network column is last in the chart, first in the tables: bars read branch by branch.
    chart_rows = branches + ([total] if multi else [])
    chart_labels = [row['title'] for row in branches] + (['Все филиалы'] if multi else [])
    base['charts'] = [
        chart(
            'payment_shares_by_branch',
            'Доли форм оплаты по филиалам',
            'bar',
            chart_labels,
            [
                {
                    'label': label,
                    'data': [share(values[key], values['revenue']) for values in chart_rows],
                    'format': PERCENT_FORMAT,
                }
                for key, label in forms
            ],
            stacked=True,
        ),
        chart(
            'payment_shares_network',
            'Структура выручки',
            'doughnut',
            [label for _, label in forms],
            [{
                'label': 'Доля',
                # An arc is drawn from |value|, so a negative share (Yandex Pay above the cashless
                # sum, flagged in the notes) would show up as a positive slice: left out here, and
                # still negative in the tables.
                'data': [positive_or_none(share(total[key], total['revenue'])) for key, _ in forms],
                'format': PERCENT_FORMAT,
            }],
        ),
    ]
    if not total['revenue']:
        # No revenue, no shares: both charts would be empty frames.
        base['charts'] = []
    # A trend needs two points; the last chart, across the whole grid, because twelve months do not fit half of it.
    monthly = breakdown['monthly']
    trend_drawn = bool(total['revenue']) and len(monthly) >= 2
    if trend_drawn:
        base['charts'].append(chart(
            'payment_shares_by_month',
            'Доли форм оплаты по месяцам',
            'line',
            [short_month_label(row['month']) for row in monthly],
            [
                {
                    'label': label,
                    'data': [share(row[key], row['revenue']) for row in monthly],
                    'format': PERCENT_FORMAT,
                }
                for key, label in forms
            ],
            wide=True,
            x_kind='time',
        ))
    table_columns = [('metric', 'Показатель', TEXT_FORMAT)]
    # Shares first: the structure is what the report is read for, the roubles back it up.
    # Branch titles are long column headers, so they wrap instead of stretching the table.
    base['tables'] = [
        table(
            'payment_shares',
            'Доли форм оплаты',
            table_columns + [(key, label, PERCENT_FORMAT) for key, label in columns],
            [metric_row(label, key, True) for key, label in forms],
            wrap_headers=True,
            row_key='metric',
        ),
        table(
            'payment_amounts',
            'Суммы по формам оплаты',
            table_columns + [(key, label, MONEY_FORMAT) for key, label in columns],
            [metric_row('Выручка', 'revenue', False)] + [metric_row(label, key, False) for key, label in forms],
            wrap_headers=True,
            row_key='metric',
        ),
    ]

    _add_payment_method_notes(
        base, branches, monthly, trend_drawn, req.end, factual_branch_date(req.factual_at)
    )
    return base


def _add_payment_method_notes(
    base: dict[str, Any],
    branches: list[dict[str, Any]],
    monthly: list[dict[str, Any]],
    trend_drawn: bool,
    end: date,
    today: date,
) -> None:
    """The notes of «Формы оплаты», in the order they are shown; reads the breakdown, no database."""
    base['notes'].append({
        'kind': 'info',
        'title': NOTE_METHODOLOGY,
        'text': (
            'Выручка считается так же, как на Обзоре: услуги завершённых визитов, товары и пополнения. '
            'Кассы делятся по типу счёта YClients; счета без типа попадают в «Прочие кассы». '
            f'Яндекс Пэй вычитается из безналичных: по {DAILY_ENTRY_FROM - timedelta(days=1):%d.%m.%Y} вводится '
            'вручную за месяц с 1-го числа по дату «данные по», '
            f'с {DAILY_ENTRY_FROM:%d.%m.%Y} — администраторами по дням. '
            'Доля Яндекс Пэй в выручке и в безнале YClients считается по всему периоду; в отчёте «Яндекс Пэй по '
            'сменам» доля другая: в неё входят только смены, за которые введена сумма. '
            'Пропуски здесь — дни филиала, за которые не введено ничего, а в отчёте по сменам — смены администраторов.'
        ),
    })
    unapplied = [branch for branch in branches if not branch['yandex_pay_applied']]
    if unapplied:
        base['notes'].append(
            {
                'kind': 'warning',
                'title': NOTE_NOT_COUNTED,
                'text': (
                    f'{_unapplied_phrases(unapplied, branches, end)} '
                    'Безналичные этих месяцев показаны целиком, как в YClients; остальной введённый Яндекс Пэй вычтен.'
                    + (' График по месяцам считает так же.' if trend_drawn else '')
                ),
            }
        )
    missing = [branch for branch in branches if branch['yandex_pay_missing_months']]
    if missing:
        # A long period turns "every missing month of every branch" into a wall of text, so a
        # branch with nothing entered is one name in one phrase, and the months are shown
        # only where some were entered and the gap is the news.
        # A blocked month is entered, only not counted here, so it is not "nothing entered".
        untouched = [
            branch['title']
            for branch in missing
            if branch['yandex_pay'] is None and not branch['yandex_pay_unapplied_months']
        ]
        gaps = [
            f"{branch['title']}: {describe_months(branch['yandex_pay_missing_months'])}"
            for branch in missing
            if branch['yandex_pay'] is not None or branch['yandex_pay_unapplied_months']
        ]
        phrases = gaps + ([f"Не введён ни за один месяц периода: {', '.join(untouched)}"] if untouched else [])
        base['notes'].append({
            'kind': 'warning',
            'title': NOTE_MISSING_MONTHS,
            'text': '. '.join(phrases),
        })
    missing_days = [branch for branch in branches if branch['yandex_pay_missing_days']]
    if missing_days:
        # Like the months above: a branch with nothing entered at all is one name, the days are listed where
        # some were entered and the gap is the news.
        untouched = [branch['title'] for branch in missing_days if branch['yandex_pay'] is None]
        gaps = [
            f"{branch['title']}: {describe_days(branch['yandex_pay_missing_days'], end.year)}"
            for branch in missing_days
            if branch['yandex_pay'] is not None
        ]
        phrases = gaps + ([f"Не введён ни за один день периода: {', '.join(untouched)}"] if untouched else [])
        base['notes'].append({
            'kind': 'warning',
            'title': NOTE_MISSING_DAYS,
            'text': '. '.join(phrases),
        })
    partial_note = _data_through_note(branches, end, today)
    if partial_note:
        base['notes'].append(partial_note)
    excess = [branch for branch in branches if branch['cashless'] < 0]
    if excess:
        base['notes'].append({
            'kind': 'warning',
            'title': NOTE_ABOVE_CASHLESS,
            'text': (
                f"{', '.join(branch['title'] for branch in excess)}. "
                'Проверьте введённую сумму или способ проведения оплат Яндекс Пэй в YClients.'
            ),
        })
    # The table nets a branch over the whole period, so one month can dip below zero in the trend
    # while every branch above stays positive; without a word the line reads as a broken report.
    negative_months = [row['month'] for row in monthly if row['cashless'] < 0] if trend_drawn else []
    if negative_months:
        base['notes'].append({
            'kind': 'warning',
            'title': NOTE_ABOVE_CASHLESS_BY_MONTH,
            'text': (
                f"{describe_months(negative_months)}. "
                'Проверьте введённую сумму или способ проведения оплат Яндекс Пэй в YClients.'
            ),
        })


def _unapplied_phrases(unapplied: list[dict[str, Any]], branches: list[dict[str, Any]], end: date) -> str:
    """Which months' Yandex Pay is not netted out of cashless, per branch, and why."""

    def month_phrase(item: dict[str, Any]) -> str:
        if item['reason'] == REASON_STARTS_MID_MONTH:
            return f"{month_label(item['month'])} (период начинается позже 1-го числа)"
        through = format_day(date.fromisoformat(item['data_through']), end.year)
        return f"{month_label(item['month'])} (сумма за дни до {through}, а период кончается раньше)"

    # Branches with the same blocked months share one phrase, as a network of equal branches would be a wall of text.
    groups: dict[str, list[str]] = {}
    for branch in unapplied:
        phrase = ', '.join(month_phrase(item) for item in branch['yandex_pay_unapplied_months'])
        groups.setdefault(phrase, []).append(branch['title'])
    prefix = 'Яндекс Пэй не учтён за месяцы, которые период накрывает не целиком: '
    parts = [
        phrase if len(titles) == len(branches) else f"{', '.join(titles)} — {phrase}"
        for phrase, titles in groups.items()
    ]
    return prefix + '; '.join(parts) + '. Выберите период с 1-го числа месяца и не короче введённых данных.'


def _data_through_note(
    branches: list[dict[str, Any]],
    end: date,
    today: date,
) -> dict[str, Any] | None:
    """Info note for counted Yandex Pay values entered before their month was over, by month and date."""
    partial: dict[str, dict[date, list[str]]] = {}
    for branch in branches:
        for month, iso in branch['yandex_pay_data_through'].items():
            through = date.fromisoformat(iso)
            month_start = date.fromisoformat(f'{month}-01')
            if through < month_end(month_start):
                partial.setdefault(month, {}).setdefault(through, []).append(branch['title'])
    if not partial:
        return None
    lines = []
    for month, by_day in sorted(partial.items()):
        groups = [
            f"{'данные по' if index == 0 else 'по'} {format_day(through, end.year)} — {', '.join(titles)}"
            for index, (through, titles) in enumerate(sorted(by_day.items(), reverse=True))
        ]
        lines.append(f"{month_label(month)}: {'; '.join(groups)}")
    text = '. '.join(lines) + '.'
    revenue_through = min(end, today)
    if any(through < revenue_through for by_day in partial.values() for through in by_day):
        text += (
            f' Выручка YClients посчитана по {format_day(revenue_through, end.year)}, поэтому доля Яндекс Пэй '
            'за дни после даты «данные по» может быть занижена.'
        )
    return {'kind': 'info', 'title': NOTE_PARTIAL_MONTH, 'text': text}


# --- yandex_pay_shifts ------------------------------------------------------------------------------

_YANDEX_PAY_EARLIER_POINTER = (
    f'Яндекс Пэй по сменам считается с {DAILY_ENTRY_FROM:%d.%m.%Y}: раньше его вводили суммой за месяц по филиалу, '
    'без смен. Суммы за более ранние дни — в отчёте «Формы оплаты».'
)


async def build_yandex_pay_shifts(req: ReportRequest) -> dict[str, Any]:
    """Each administrator's Yandex Pay against the cashless revenue of the shifts they entered it for.

    The share is entered Yandex Pay of the shift days over the administrator's part of the cashless payments of
    those days (`yandex_pay_daily`; between co-admins on one slot the part goes to whoever entered a sum that
    day). A shift without an entered sum is "not entered", not zero, so it stays out of the share, and it is
    listed as a gap only when the administrator had cashless money to enter for. A sum entered for a day without
    a shift is shown apart and not in the share. The `yandex_pay` of a row (and the first card) is every sum
    entered in the period, so the table adds up to the cards and to the editor's month total. A period starting
    before `DAILY_ENTRY_FROM` is clipped to it: the report says so and is `partial`.
    """
    base = req.base
    clipped = req.start < DAILY_ENTRY_FROM
    if clipped:
        base['source_status'] = 'partial'
    first, last = max(req.start, DAILY_ENTRY_FROM), min(req.end, factual_branch_date(req.factual_at))
    # Built first: an axis over the length limit is a 400, and it should not cost the queries below.
    axis = period_starts(first, last, req.granularity) if first <= last else []
    if not axis:
        base['notes'].append({
            'kind': 'info',
            'title': NOTE_NO_DATA,
            'text': _YANDEX_PAY_EARLIER_POINTER
            if clipped
            else f'Яндекс Пэй по сменам считается с {DAILY_ENTRY_FROM:%d.%m.%Y}.',
        })
        return base
    company_ids = req.allowed_company_ids
    source_status, missing_components = await _source_coverage_status(
        req.db, first, last, None, None, company_ids_override=company_ids
    )
    base['missing_sources'] = sorted(missing_components)
    if source_status == 'partial':
        base['source_status'] = 'partial'

    # Whole branches' entries, whatever the staff filter: they decide who a shared payment belongs to.
    entries = await fetch_yandex_pay_daily_entries(req.db, first, last, company_ids)
    facts = await fetch_yandex_pay_shift_facts(
        req.db, first, last, company_ids, factual_at=req.factual_at, entries=entries.keys()
    )
    selected = req.staff_id

    def chosen(staff_id: int) -> bool:
        return selected is None or staff_in(selected, staff_id)

    entered_by_admin: dict[tuple[int, int], dict[date, Decimal]] = defaultdict(dict)
    for (company_id, day, staff_id), amount in entries.items():
        if chosen(staff_id):
            entered_by_admin[(company_id, staff_id)][day] = amount
    # Today's shift is still running and the sum is entered at its end: without an entry it is not yet a shift.
    today = factual_branch_date(req.factual_at)
    shift_days: dict[tuple[int, int], set[date]] = defaultdict(set)
    for company_id, day, staff_id in facts.shifts:
        if chosen(staff_id) and (day != today or day in entered_by_admin.get((company_id, staff_id), {})):
            shift_days[(company_id, staff_id)].add(day)
    keys = sorted(set(shift_days) | set(entered_by_admin))

    branch_titles = {int(branch['id']): branch['title'] for branch in await fetch_branches(req.db, company_ids, True)}
    names = {}
    if keys:
        staff_ids = {staff for _, staff in keys}
        staff_rows = await req.db.execute(select(Staff.id, Staff.name).where(Staff.id.in_(staff_ids)))
        names = {int(row.id): row.name for row in staff_rows.all()}

    rows, entered_all, in_share, base_in_share, unentered, off_shift = _shift_figures(
        keys, shift_days, entered_by_admin, facts.base, names, branch_titles, req.granularity
    )

    def total(field: str) -> float:
        return sum(row[field] for row in rows)

    total_yp = round(sum(sum(by_period.values(), Decimal(0)) for by_period in entered_all.values()), 2)
    share_yp = sum(sum(by_period.values(), Decimal(0)) for by_period in in_share.values())
    share_base = total('cashless')
    base['cards'] = [
        card('Яндекс Пэй, ₽', float(total_yp), MONEY_FORMAT),
        card('Из них на сменах с вводом, ₽', round(float(share_yp), 2), MONEY_FORMAT),
        card('Безнал за смены с вводом, ₽', round(share_base, 2), MONEY_FORMAT),
        card(
            'Доля Яндекс Пэй в безнале смен с вводом', percent(float(share_yp), share_base, 2), PERCENT_FORMAT
        ),
        card('Смен с вводом', int(total('entered')), NUMBER_FORMAT),
        card('Смен без ввода', int(total('missing')), NUMBER_FORMAT, lower_is_better=True),
    ]

    def share_of(company_ids_: list[int], key: str) -> float | None:
        yandex_pay = sum((in_share[company].get(key, Decimal(0)) for company in company_ids_), Decimal(0))
        cashless = sum(base_in_share[company].get(key, 0.0) for company in company_ids_)
        return percent(float(yandex_pay), cashless, 2)

    branch_ids = sorted({company for company, _ in keys})
    periods = [
        {
            'period': key,
            'yandex_pay': round(float(sum((entered_all[c].get(key, Decimal(0)) for c in branch_ids), Decimal(0))), 2),
            # The part of it that stands in the share, so the share divides numbers shown in its own row.
            'yandex_pay_in_share': round(
                float(sum((in_share[c].get(key, Decimal(0)) for c in branch_ids), Decimal(0))), 2
            ),
            'cashless': round(sum(base_in_share[c].get(key, 0.0) for c in branch_ids), 2),
            'share_pct': share_of(branch_ids, key),
        }
        for key in axis
    ]
    # A series per branch, or one for the whole selection under a staff filter: a branch's share would then
    # describe the branch while the filter asks about people.
    series_groups = (
        [('Выбранные администраторы', branch_ids)]
        if selected is not None
        else [(branch_titles.get(company, f'#{company}'), [company]) for company in branch_ids]
    )
    base['charts'] = []
    if keys:
        base['charts'] = [
            chart(
                'share_by_period',
                'Доля Яндекс Пэй в безналичных за смены',
                'line',
                axis,
                [
                    {'label': label, 'data': [share_of(group, key) for key in axis], 'format': PERCENT_FORMAT}
                    for label, group in series_groups
                ],
                x_kind='time',
            ),
            chart(
                'amount_by_period',
                'Яндекс Пэй по периодам',
                'bar',
                axis,
                [{'label': 'Яндекс Пэй', 'data': [row['yandex_pay'] for row in periods], 'format': MONEY_FORMAT}],
                x_kind='time',
            ),
        ]
    base['tables'] = [
        table(
            'by_admin',
            'Администраторы',
            [
                ('staff_name', 'Администратор', TEXT_FORMAT),
                ('company_title', 'Филиал', TEXT_FORMAT),
                ('shifts', 'Смен', NUMBER_FORMAT),
                ('entered', 'Смен с вводом', NUMBER_FORMAT),
                ('missing', 'Смен без ввода', NUMBER_FORMAT),
                ('yandex_pay', 'Яндекс Пэй, ₽', MONEY_FORMAT),
                ('yandex_pay_in_share', 'Из них на сменах с вводом, ₽', MONEY_FORMAT),
                ('cashless', 'Безнал за смены с вводом, ₽', MONEY_FORMAT),
                ('share_pct', 'Доля, %', PERCENT_FORMAT),
                ('off_shift', 'Ввод без смены, ₽', MONEY_FORMAT),
            ],
            rows,
            row_key='staff_id',
            lower_is_better=('missing', 'off_shift'),
        ),
        table(
            'periods',
            'По периодам',
            [
                ('period', 'Период', TEXT_FORMAT),
                ('yandex_pay', 'Яндекс Пэй, ₽', MONEY_FORMAT),
                ('yandex_pay_in_share', 'Из них на сменах с вводом, ₽', MONEY_FORMAT),
                ('cashless', 'Безнал за смены с вводом, ₽', MONEY_FORMAT),
                ('share_pct', 'Доля, %', PERCENT_FORMAT),
            ],
            periods,
            row_key='period',
            x_kind='time',
        ),
    ]
    over_cashless = _days_above_cashless(entered_by_admin, facts.cashless, branch_titles, today, selected is None)
    _add_yandex_pay_shift_notes(base, facts, selected is None, unentered, off_shift, over_cashless, clipped)
    return base


class _ShiftFigures(NamedTuple):
    """What «Яндекс Пэй по сменам» shows, worked out from the shifts and the entered sums."""

    rows: list[dict[str, Any]]  # one per administrator and branch, in the table's order
    # The three maps are read by branch without a check: a branch with shifts and no entry has no key of its own.
    entered_all: defaultdict[int, dict[str, Decimal]]  # per branch and period: every entered sum
    in_share: defaultdict[int, dict[str, Decimal]]  # ... the part of it entered on a shift
    base_in_share: defaultdict[int, dict[str, float]]  # ... and the cashless money of those shifts
    unentered: list[tuple[str, int]]  # who has shifts with cashless money and no sum, and how many
    off_shift: list[tuple[str, Decimal]]  # who entered a sum for a day without a shift, and how much


def _shift_figures(
    keys: list[tuple[int, int]],
    shift_days: dict[tuple[int, int], set[date]],
    entered_by_admin: dict[tuple[int, int], dict[date, Decimal]],
    cashless_base: dict[tuple[int, date, int], float],
    names: dict[int, str],
    branch_titles: dict[int, str],
    granularity: str,
) -> _ShiftFigures:
    """Rows and period sums of the shifts report for `keys` (branch, administrator); no database.

    `cashless_base` is the administrator's part of the cashless payments of a branch-day (`yandex_pay_daily`).
    """
    # Per branch and period: all entered sums, and the part that stands in the share (sum and its cashless base).
    entered_all: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    in_share: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    base_in_share: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    rows: list[dict[str, Any]] = []
    unentered: list[tuple[str, int]] = []
    off_shift: list[tuple[str, Decimal]] = []
    for company_id, staff_id in keys:
        days = shift_days.get((company_id, staff_id), set())
        entered = entered_by_admin.get((company_id, staff_id), {})
        counted_days = sorted(day for day in days if day in entered)
        yandex_pay_in_share = sum((entered[day] for day in counted_days), Decimal(0))
        cashless = sum(cashless_base.get((company_id, day, staff_id), 0.0) for day in counted_days)
        off = sum((amount for day, amount in entered.items() if day not in days), Decimal(0))
        # A shift with no cashless money of its own (a co-admin entered the shared sum) had nothing to enter.
        missing = sum(
            1 for day in days if day not in entered and cashless_base.get((company_id, day, staff_id), 0.0) > 0
        )
        for day, amount in entered.items():
            entered_all[company_id][period_key(day, granularity)] += amount
        for day in counted_days:
            key = period_key(day, granularity)
            in_share[company_id][key] += entered[day]
            base_in_share[company_id][key] += cashless_base.get((company_id, day, staff_id), 0.0)
        name = names.get(staff_id) or f'#{staff_id}'
        # Same names recur across branches, and the notes list people without the table's branch column.
        label = f'{name} ({branch_titles.get(company_id) or company_id})' if len(branch_titles) > 1 else name
        if missing:
            unentered.append((label, missing))
        if off > 0:
            off_shift.append((label, off))
        rows.append({
            'staff_id': staff_id,
            'staff_name': name,
            'company_title': branch_titles.get(company_id),
            'shifts': len(days),
            'entered': len(counted_days),
            'missing': missing,
            'yandex_pay': round(float(yandex_pay_in_share + off), 2),
            'yandex_pay_in_share': round(float(yandex_pay_in_share), 2),
            'cashless': round(cashless, 2),
            'share_pct': percent(float(yandex_pay_in_share), cashless, 2),
            'off_shift': round(float(off), 2),
        })
    # The biggest share first; an administrator with no entered shift has none and goes last.
    rows.sort(key=lambda row: (row['share_pct'] is None, -(row['share_pct'] or 0.0), row['staff_name']))
    return _ShiftFigures(rows, entered_all, in_share, base_in_share, unentered, off_shift)


def _days_above_cashless(
    entered_by_admin: dict[tuple[int, int], dict[date, Decimal]],
    cashless_by_day: dict[tuple[int, date], float],
    branch_titles: dict[int, str],
    today: date,
    whole_branches: bool,
) -> list[str]:
    """Branch-days where the entered Yandex Pay is above the branch's cashless money, worded for the note.

    `whole_branches` is false under a staff filter: the branch's cashless sum of the day is then not this
    selection's to see, so only the entered sum is named.
    """
    # The sums of the chosen administrators on one branch-day against the branch's cashless money of that day.
    entered_by_day: dict[tuple[int, date], Decimal] = defaultdict(Decimal)
    for (company_id, _), by_day in entered_by_admin.items():
        for day, amount in by_day.items():
            entered_by_day[(company_id, day)] += amount
    over_cashless = []
    for (company_id, day), amount in sorted(entered_by_day.items()):
        # Today's payments are still arriving from YClients: an entry may run ahead of them.
        if day >= today:
            continue
        cashless_day = cashless_by_day.get((company_id, day), 0.0)
        if float(amount) > cashless_day + 0.005:
            detail = f'введено {format_rubles(amount)}'
            if whole_branches:
                detail += f', безнал {format_rubles(cashless_day)}'
            over_cashless.append(f'{branch_titles.get(company_id) or company_id} — {day:%d.%m} ({detail})')
    return over_cashless


def _add_yandex_pay_shift_notes(
    base: dict[str, Any],
    facts: Any,
    whole_branches: bool,
    unentered: list[tuple[str, int]],
    off_shift: list[tuple[str, Any]],
    over_cashless: list[str],
    clipped: bool,
) -> None:
    notes = base['notes']
    notes.append({
        'kind': 'info',
        'title': NOTE_METHODOLOGY,
        'text': (
            'Каждый безналичный платёж YClients достаётся администраторам, чья смена покрывает время платежа, '
            'иначе администраторам со сменой в день платежа; при нескольких — поровну между теми, кто ввёл сумму '
            'за этот день, а если не ввёл никто — поровну между всеми. Доля — Яндекс Пэй, введённый '
            'администратором за его смены, к его части безналичных за те же смены. Смена без введённой суммы в '
            'долю не входит («не введено» — не ноль) и считается пропуском, только если на ней были безналичные '
            'платежи; сумма за день без смены показана отдельно, но входит в «Яндекс Пэй, ₽». Пропуски здесь — '
            'смены администраторов, а в «Формах оплаты» — дни филиала, за которые не введено ни одной суммы.'
        ),
    })
    if clipped:
        notes.append({
            'kind': 'info',
            'title': NOTE_BEFORE_DAILY_ENTRY,
            'text': _YANDEX_PAY_EARLIER_POINTER,
        })
    if over_cashless:
        notes.append({
            'kind': 'warning',
            'title': NOTE_ABOVE_CASHLESS_OF_DAY,
            'text': '; '.join(over_cashless) + '. Проверьте введённые суммы.',
        })
    if off_shift:
        notes.append({
            'kind': 'warning',
            'title': NOTE_OFF_SHIFT,
            'text': '; '.join(f'{name} — {format_rubles(amount)}' for name, amount in off_shift)
            + '. Проверьте график смен в YClients.',
        })
    if unentered:
        notes.append({
            'kind': 'warning',
            'title': NOTE_SHIFTS_WITHOUT_ENTRY,
            'text': '; '.join(f'{name} — {count}' for name, count in unentered),
        })
    unattributed = round(sum(facts.unattributed.values()), 2)
    if whole_branches and unattributed:
        notes.append({
            'kind': 'info',
            'title': NOTE_UNATTRIBUTED,
            'text': (
                f'{format_rubles(unattributed)} безналичных: платежи, к которым не нашлось администратора со сменой.'
            ),
        })
