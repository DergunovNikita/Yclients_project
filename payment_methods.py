"""Payment-method breakdown of revenue and the hand-entered Yandex Pay totals.

YClients lists no Yandex Pay payments, so its monthly total per branch is typed in and then
carved out of the cashless bucket. Everything else here is read from the same rows the
Overview's revenue is summed from.
"""

from __future__ import annotations

import math
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import dashboard_service
from dashboard_service import (
    ACCOUNT_TYPE_BUCKETS,
    OTHER_ACCOUNT_BUCKET,
    DateRange,
    _attach_manual_fact_authors,
    _month_slices,
    _month_value,
    _not_mirror_row_clause,
    _plan_month_range,
    branches_not_yet_left,
    factual_branch_date,
    fetch_branches,
    fetch_reporting_windows,
    fetch_revenue_by_account_type,
    reporting_window_clause,
)
from models import METHOD_YANDEX_PAY, ManualPaymentAmount, ManualPaymentDailyAmount
from portal_audit import log_portal_audit
from report_payload import MAX_PERIOD_BUCKETS, ReportInputError

MAX_AMOUNT = Decimal(int(dashboard_service.MAX_INPUT_VALUE))
CENT = Decimal('0.01')
CONFLICT_DETAIL = 'Value was changed by someone else; reload and try again'
# From this day Yandex Pay is entered per day and administrator (`yandex_pay_daily`); earlier months stay monthly.
DAILY_ENTRY_FROM = date(2026, 11, 1)
REASON_STARTS_MID_MONTH = 'period_starts_mid_month'
REASON_BEYOND_PERIOD = 'value_beyond_period'


class PaymentRowNotOpen(ValueError):
    """The branch is not an open row of the editor for this month (unknown, or left the tenant).

    Its own type for the reason the manual-fact editors have one: the text names ids, the SPA
    prints `detail` verbatim, so the router logs it and answers with a generic sentence.
    """


class ManualPaymentConflict(Exception):
    """The stored value differs from the one the editor was showing when the user edited it."""


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def parse_amount(raw: Any, field: str) -> Optional[Decimal]:
    """Validate a posted amount: ``None`` (nothing entered) or a rouble sum rounded to kopecks."""
    if raw is None or raw == '':
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f'{field} must be a number') from None
    if not math.isfinite(number):
        raise ValueError(f'{field} must be a finite number')
    if number < 0:
        raise ValueError(f'{field} cannot be negative')
    exact = Decimal(str(number))
    # Before quantizing: a value like 1e30 does not fit the context precision and would raise
    # `InvalidOperation` there instead of an ordinary validation error.
    if exact > MAX_AMOUNT:
        raise ValueError(f'{field} cannot exceed {MAX_AMOUNT}')
    # `+ 0` turns the "-0.00" that `-0.0` quantizes to into a plain zero.
    return _quantize(exact) + 0


def _money(value: Decimal | float | None) -> float | None:
    return None if value is None else round(float(value), 2)


def _iso(day: Optional[date]) -> Optional[str]:
    return None if day is None else day.isoformat()


def entry_dates(month_start: date, month_end: date, today: date) -> tuple[Optional[date], Optional[date]]:
    """(default, latest) "data through" an editor may offer for a month, or (None, None) before it starts.

    A finished month defaults to its last day. The running month defaults to yesterday: today's
    payments are still arriving, so a total typed now rarely covers them. The 1st has no
    yesterday inside the month, so it offers the 1st itself.
    """
    if month_start > today:
        return None, None
    latest = min(month_end, today)
    if month_end < today:
        return month_end, latest
    return max(month_start, today - timedelta(days=1)), latest


def parse_data_through(raw: Any, month_start: date, month_end: date, today: date) -> Optional[date]:
    """A posted "data through" day, validated against its month and the branch's today."""
    if raw is None:
        return None
    if not isinstance(raw, date) or isinstance(raw, datetime):
        raise ValueError('data_through must be a date')
    if not month_start <= raw <= month_end:
        raise ValueError('data_through must fall inside the month')
    if raw > today:
        raise ValueError('data_through cannot be in the future')
    return raw


async def _editor_branches(
    db: AsyncSession,
    month_start: date,
    company_id: Optional[int],
    allowed_company_ids: Optional[list[int]],
    force_allowed: bool,
) -> list[dict[str, Any]]:
    branches = await fetch_branches(db, allowed_company_ids, force_allowed=force_allowed)
    # A branch that left the tenant is not ours to enter totals for; a month before it opened
    # still is (the value shows with `counted: false`), exactly like the manual-fact editors.
    branches = await branches_not_yet_left(db, branches, month_start)
    if company_id is not None:
        branches = [branch for branch in branches if int(branch['id']) == int(company_id)]
    return branches


async def _stored_amounts(
    db: AsyncSession,
    month_start: date,
    company_ids: list[int],
) -> dict[int, Any]:
    if not company_ids:
        return {}
    rows = (
        await db.execute(
            select(
                ManualPaymentAmount.id,
                ManualPaymentAmount.company_id,
                ManualPaymentAmount.amount,
                ManualPaymentAmount.data_through,
                ManualPaymentAmount.updated_at,
                ManualPaymentAmount.updated_by_user_id,
            ).where(
                ManualPaymentAmount.period_start == month_start,
                ManualPaymentAmount.company_id.in_(company_ids),
                ManualPaymentAmount.method_code == METHOD_YANDEX_PAY,
            )
        )
    ).all()
    return {int(row.company_id): row for row in rows}


def _same_amount(stored: Optional[Decimal | float], expected: Optional[Decimal]) -> bool:
    if stored is None or expected is None:
        return stored is None and expected is None
    return _quantize(Decimal(str(stored))) == expected


def _same_entry(
    row: Any,
    amount: Optional[Decimal],
    data_through: Optional[date],
) -> bool:
    """Does the stored row (or its absence) equal the (amount, data_through) pair?"""
    if row is None:
        return amount is None and data_through is None
    return _same_amount(row.amount, amount) and row.data_through == data_through


async def fetch_yandex_pay_editor(
    db: AsyncSession,
    month: str,
    company_id: Optional[int] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    *,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Editor payload: one row per branch with the stored total and the cashless sum to check it against."""
    month_start, month_end = _plan_month_range(month)
    branches = await _editor_branches(db, month_start, company_id, allowed_company_ids, force_allowed)
    company_ids = [int(branch['id']) for branch in branches]
    stored = await _stored_amounts(db, month_start, company_ids)
    windows = await fetch_reporting_windows(db, company_ids)
    today = factual_branch_date()
    editable = month_start <= today.replace(day=1) and month_start < DAILY_ENTRY_FROM
    default_through, max_through = entry_dates(month_start, month_end, today)
    by_type = {}
    # A month that has not started has no revenue to check against (and `9999-12` would overflow
    # the day window); a started month closed by the daily entry still shows its real cashless sum.
    if company_ids and month_start <= today.replace(day=1):
        by_type = await fetch_revenue_by_account_type(
            db, DateRange(month_start, month_end), company_ids, dashboard_service.factual_now()
        )
    rows = []
    for branch in branches:
        branch_id = int(branch['id'])
        item = stored.get(branch_id)
        window = windows.get(branch_id)
        rows.append({
            'company_id': branch_id,
            'company_title': branch['title'],
            # `None`, not `0`: the editor posts back every row it renders, and a zero for an
            # empty cell would read as an edit and re-sign the row on the first save.
            'value': _money(item.amount) if item is not None else None,
            # The last day the value covers; `None` exactly when there is no value.
            'data_through': _iso(item.data_through) if item is not None else None,
            'default_data_through': _iso(default_through),
            'max_data_through': _iso(max_through),
            'cashless_yclients': _money(by_type.get(branch_id, {}).get(ACCOUNT_TYPE_BUCKETS[1], 0.0)),
            # Same anchor as the report cut: the stored row is judged by its period_end. A month entered by day
            # counts only its daily rows, so a monthly total left in it (November 2026 had some) counts nowhere.
            'counted': month_start < DAILY_ENTRY_FROM and (window is None or window.covers(month_end)),
            'updated_at': item.updated_at.isoformat() if item is not None and item.updated_at else None,
            'updated_by': item.updated_by_user_id if item is not None else None,
        })
    await _attach_manual_fact_authors(db, rows, portal_account_id)
    return {
        'month': _month_value(month_start),
        'period': {'start': month_start.isoformat(), 'end': month_end.isoformat()},
        'editable': editable,
        'daily_from': DAILY_ENTRY_FROM.isoformat(),
        'default_data_through': _iso(default_through),
        'max_data_through': _iso(max_through),
        'total_value': round(sum(row['value'] or 0.0 for row in rows if row['counted']), 2),
        'rows': rows,
    }


async def save_yandex_pay(
    db: AsyncSession,
    month: str,
    company_id: Optional[int],
    items: list[dict[str, Any]],
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    *,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> None:
    """Write changed rows in one transaction, refusing the whole batch if any row went stale.

    A row's value is the pair (amount, data_through). Each item carries the pair the editor
    showed (`previous_value`, `previous_data_through`); it is the optimistic lock. Rows whose
    pair did not change are not touched, so the author column keeps meaning "who last changed
    this" even though the editor posts every row it renders. An amount without a date gets the
    month's default date; no amount clears the row, and the date is ignored.

    Raises:
        ValueError: invalid month, row, amount or date.
        ManualPaymentConflict: a row was changed by someone else since the editor loaded it.
    """
    month_start, month_end = _plan_month_range(month)
    today = factual_branch_date()
    if month_start > today.replace(day=1):
        raise ValueError('month cannot be in the future')
    if month_start >= DAILY_ENTRY_FROM:
        raise ValueError(f'Yandex Pay is entered by day from {DAILY_ENTRY_FROM.isoformat()}')
    default_through, _ = entry_dates(month_start, month_end, today)

    Entry = tuple[Optional[Decimal], Optional[date]]
    changes: dict[int, tuple[Entry, Entry]] = {}
    for item in items:
        try:
            item_company_id = int(item.get('company_id'))
        except (TypeError, ValueError):
            raise ValueError('company_id is required for every row') from None
        if company_id is not None and item_company_id != int(company_id):
            raise ValueError(f'company {item_company_id} does not match selected company {company_id}')
        if item_company_id in changes:
            raise ValueError(f'duplicate company_id: {item_company_id}')
        new_value = parse_amount(item.get('value'), 'value')
        previous_value = parse_amount(item.get('previous_value'), 'previous_value')
        # Without an amount there is nothing for a date to describe, so it is neither checked nor kept.
        new_through = (
            parse_data_through(item.get('data_through'), month_start, month_end, today)
            if new_value is not None
            else None
        )
        previous_through = item.get('previous_data_through')
        if not (previous_through is None or isinstance(previous_through, date)):
            raise ValueError('previous_data_through must be a date')
        changes[item_company_id] = (
            (new_value, new_through),
            (previous_value, previous_through if previous_value is not None else None),
        )
    if not changes:
        return

    branches = await _editor_branches(db, month_start, company_id, allowed_company_ids, force_allowed)
    open_ids = {int(branch['id']) for branch in branches}
    unknown = sorted(set(changes) - open_ids)
    if any(changes[branch_id][1][0] is not None for branch_id in unknown):
        # The editor showed a value for a row that is no longer open (the branch left the tenant
        # since): a stale editor to reload, not a row that was never open.
        raise ManualPaymentConflict(CONFLICT_DETAIL)
    # An untouched empty row writes nothing, so its being closed since the editor loaded must not
    # refuse the rows that were actually edited; only typing into a closed row is refused.
    unknown = [branch_id for branch_id in unknown if changes[branch_id][0][0] is not None]
    if unknown:
        raise PaymentRowNotOpen(f'company {unknown[0]} is not open for entry in {_month_value(month_start)}')

    stored = await _stored_amounts(db, month_start, sorted(changes))
    pending: dict[int, tuple[Entry, Entry]] = {}
    for branch_id, (new, previous) in changes.items():
        if new == previous:
            continue
        row = stored.get(branch_id)
        if not _same_entry(row, *previous):
            raise ManualPaymentConflict(CONFLICT_DETAIL)
        new_value, new_through = new
        if new_value is not None and new_through is None:
            new_through = default_through
        # A default that lands on what is already stored is not an edit either.
        if _same_entry(row, new_value, new_through):
            continue
        pending[branch_id] = ((new_value, new_through), previous)
    if not pending:
        return

    now = dashboard_service.factual_now()
    for branch_id, ((new_value, new_through), (previous_value, previous_through)) in sorted(pending.items()):
        row = stored.get(branch_id)
        if row is None:
            db.add(_new_row(month_start, month_end, branch_id, new_value, new_through, now, actor_user_id))
            try:
                await db.flush()
            except IntegrityError:
                # Someone inserted the same (month, branch) between our read and our write.
                await db.rollback()
                raise ManualPaymentConflict(CONFLICT_DETAIL) from None
            continue
        guard = (
            ManualPaymentAmount.id == row.id,
            ManualPaymentAmount.amount == previous_value,
            ManualPaymentAmount.data_through == previous_through,
        )
        if new_value is None:
            result = await db.execute(delete(ManualPaymentAmount).where(*guard))
        else:
            result = await db.execute(
                update(ManualPaymentAmount)
                .where(*guard)
                .values(
                    amount=new_value,
                    data_through=new_through,
                    updated_at=now,
                    updated_by_user_id=actor_user_id,
                    source='dashboard',
                )
                .execution_options(synchronize_session=False)
            )
        if result.rowcount != 1:
            await db.rollback()
            raise ManualPaymentConflict(CONFLICT_DETAIL)

    await log_portal_audit(
        db,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
        action='manual_payment.updated',
        target_type='manual_payment',
        target_id=_month_value(month_start),
        metadata={
            'method_code': METHOD_YANDEX_PAY,
            'rows': [
                {
                    'company_id': branch_id,
                    'old': _money(previous_value),
                    'new': _money(new_value),
                    'old_data_through': _iso(previous_through),
                    'new_data_through': _iso(new_through),
                }
                for branch_id, ((new_value, new_through), (previous_value, previous_through)) in sorted(
                    pending.items()
                )
            ],
        },
    )
    await db.commit()


def _new_row(
    month_start: date,
    month_end: date,
    company_id: int,
    amount: Decimal,
    data_through: date,
    now: datetime,
    actor_user_id: Optional[int],
) -> ManualPaymentAmount:
    return ManualPaymentAmount(
        period_start=month_start,
        period_end=month_end,
        company_id=company_id,
        method_code=METHOD_YANDEX_PAY,
        amount=amount,
        data_through=data_through,
        source='dashboard',
        updated_at=now,
        updated_by_user_id=actor_user_id,
    )


def _month_end(month_start: date) -> date:
    return month_start.replace(day=monthrange(month_start.year, month_start.month)[1])


def _unapplied_reason(
    start: date,
    end: date,
    month_start: date,
    data_through: date,
) -> tuple[Optional[str], Optional[date]]:
    """Why one stored monthly value cannot stand against this period's revenue, if it cannot.

    A value covers the stretch from the 1st of its month to its "data through" day, so it is
    comparable only with a period that spans that whole stretch: one that starts after the 1st
    has no honest sum for the month's first days, and one that ends before the day the value
    reaches would set more Yandex Pay than revenue against each other. The one rule behind the
    table, the trend line and the notes; a month without a value never reaches it.
    """
    if start > month_start:
        return REASON_STARTS_MID_MONTH, None
    if end < data_through:
        return REASON_BEYOND_PERIOD, data_through
    return None, None


async def fetch_yandex_pay_daily_entries(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
) -> dict[tuple[int, date, int], Decimal]:
    """Stored daily sums `{(company, day, staff): amount}` that count: inside the reporting window, no mirror rows.

    Days before `DAILY_ENTRY_FROM` are not part of this table's story and never returned.
    """
    start = max(start, DAILY_ENTRY_FROM)
    if start > end or not company_ids:
        return {}
    rows = await db.execute(
        select(
            ManualPaymentDailyAmount.company_id,
            ManualPaymentDailyAmount.day,
            ManualPaymentDailyAmount.staff_id,
            ManualPaymentDailyAmount.amount,
        ).where(
            ManualPaymentDailyAmount.method_code == METHOD_YANDEX_PAY,
            ManualPaymentDailyAmount.company_id.in_(company_ids),
            ManualPaymentDailyAmount.day.between(start, end),
            reporting_window_clause(ManualPaymentDailyAmount.company_id, ManualPaymentDailyAmount.day),
            _not_mirror_row_clause(ManualPaymentDailyAmount.staff_id),
        )
    )
    return {
        (int(row.company_id), dashboard_service._coerce_date(row.day), int(row.staff_id)): Decimal(str(row.amount))
        for row in rows.all()
    }


async def _cashless_days(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    today: date,
    factual_at: datetime,
) -> dict[int, set[date]]:
    """Per branch, the by-day days that took cashless revenue and are over (today's payments are still arriving).

    The sums come from `fetch_revenue_by_account_type`, the Overview's own builders; a day is the stored payment
    date cut to a date, the way every report window cuts it.
    """
    first, last = max(start, DAILY_ENTRY_FROM), min(end, today - timedelta(days=1))
    if first > last or not company_ids:
        return {}
    by_moment = await fetch_revenue_by_account_type(
        db, DateRange(first, last), company_ids, factual_at, by_moment=True
    )
    sums: dict[tuple[int, date], float] = {}
    for (branch_id, moment), buckets in by_moment.items():
        key = (branch_id, dashboard_service._coerce_date(moment))
        sums[key] = sums.get(key, 0.0) + buckets.get(ACCOUNT_TYPE_BUCKETS[1], 0.0)
    days: dict[int, set[date]] = {}
    for (branch_id, day), amount in sums.items():
        if amount > 0:
            days.setdefault(branch_id, set()).add(day)
    return days


async def fetch_payment_breakdown(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    factual_at: datetime,
) -> dict[str, Any]:
    """Per-branch revenue split into cash, cashless, Yandex Pay and other accounts.

    Months before `DAILY_ENTRY_FROM` carry a monthly Yandex Pay value that covers its month from the 1st through
    its "data through" day, so it counts into a period only when `start <= 1st of its month` and
    `end >= data through`. That is decided per stored value (`_unapplied_reason`), the same way in the table and
    in `monthly`: a blocked month adds nothing and is listed in `yandex_pay_unapplied_months` with its reason (its
    cashless stays whole), while the other months and every daily row of the period still count. A month without a
    stored value never blocks; it is a missing month.
    From `DAILY_ENTRY_FROM` the figure is the sum of the stored daily rows of the period, which any period
    boundary cuts cleanly; days with cashless revenue and no row are reported (`yandex_pay_missing_days`).
    So a branch's `yandex_pay` equals the sum of the non-empty `monthly` values.
    """
    # Counted before the slices are built: the month axis is bounded like every other time axis of the reports.
    if (end.year - start.year) * 12 + end.month - start.month + 1 > MAX_PERIOD_BUCKETS:
        raise ReportInputError('period is too long: choose a shorter one')
    month_starts = [date(first.year, first.month, 1) for first, _ in _month_slices(start, end)]
    today = factual_branch_date(factual_at)

    windows = await fetch_reporting_windows(db, company_ids)
    # A branch whose window never meets the period has no facts here; listing it would only add
    # a column of zeros (and revive a branch that has already left the tenant).
    branches = [
        branch
        for branch in await fetch_branches(db, company_ids, force_allowed=True)
        if (window := windows.get(int(branch['id']))) is None or window.intersect(start, end) is not None
    ]
    scoped_ids = [int(branch['id']) for branch in branches]
    # One grouped read: the table's period buckets are the sum of the months, which partition them exactly.
    by_month = (
        await fetch_revenue_by_account_type(db, DateRange(start, end), scoped_ids, factual_at, by_month=True)
        if scoped_ids
        else {}
    )
    by_type: dict[int, dict[str, float]] = {}
    for (branch_id, _), buckets in by_month.items():
        total = by_type.setdefault(branch_id, dict.fromkeys(buckets, 0.0))
        for name, amount in buckets.items():
            total[name] += amount

    legacy_months = [month_start for month_start in month_starts if month_start < DAILY_ENTRY_FROM]
    stored: dict[tuple[int, date], tuple[Decimal, date]] = {}
    if scoped_ids and legacy_months:
        rows = await db.execute(
            select(
                ManualPaymentAmount.company_id,
                ManualPaymentAmount.period_start,
                ManualPaymentAmount.amount,
                ManualPaymentAmount.data_through,
            ).where(
                ManualPaymentAmount.method_code == METHOD_YANDEX_PAY,
                ManualPaymentAmount.company_id.in_(scoped_ids),
                # A range, not `IN (months)`: a multi-decade period would overflow the bind-parameter limit.
                ManualPaymentAmount.period_start.between(legacy_months[0], legacy_months[-1]),
                reporting_window_clause(ManualPaymentAmount.company_id, ManualPaymentAmount.period_end),
            )
        )
        stored = {
            (int(row.company_id), row.period_start): (Decimal(str(row.amount)), row.data_through)
            for row in rows.all()
        }
    daily = await fetch_yandex_pay_daily_entries(db, start, end, scoped_ids)
    daily_by_branch: dict[int, dict[date, Decimal]] = {}
    for (branch_id, day, _), amount in daily.items():
        by_day = daily_by_branch.setdefault(branch_id, {})
        by_day[day] = by_day.get(day, Decimal(0)) + amount
    cashless_days = await _cashless_days(db, start, end, scoped_ids, today, factual_at)

    def window_covers(branch_id: int, month_start: date) -> bool:
        window = windows.get(branch_id)
        return window is None or window.covers(_month_end(month_start))

    def window_covers_day(branch_id: int, day: date) -> bool:
        window = windows.get(branch_id)
        return window is None or window.covers(day)

    result = []
    for branch in branches:
        branch_id = int(branch['id'])
        buckets = by_type.get(branch_id, {})
        cash = buckets.get(ACCOUNT_TYPE_BUCKETS[0], 0.0)
        cashless_yclients = buckets.get(ACCOUNT_TYPE_BUCKETS[1], 0.0)
        other = buckets.get(OTHER_ACCOUNT_BUCKET, 0.0)

        covered = [month_start for month_start in legacy_months if window_covers(branch_id, month_start)]
        entries = {
            month_start: stored[(branch_id, month_start)]
            for month_start in covered
            if (branch_id, month_start) in stored
        }
        blocked: list[dict[str, Any]] = []
        counted: dict[date, tuple[Decimal, date]] = {}
        for month_start, entry in entries.items():
            month_reason, month_through = _unapplied_reason(start, end, month_start, entry[1])
            if month_reason is None:
                counted[month_start] = entry
            else:
                blocked.append(
                    {'month': _month_value(month_start), 'reason': month_reason, 'data_through': _iso(month_through)}
                )
        # A month without a value is a gap, never a blocker; one that has not started cannot be entered yet.
        missing = [
            _month_value(month_start)
            for month_start in covered
            if month_start not in entries and month_start <= today.replace(day=1)
        ]
        entered_days = daily_by_branch.get(branch_id, {})
        yandex_pay: Optional[float] = None
        if counted or entered_days:
            yandex_pay = float(
                sum((amount for amount, _ in counted.values()), Decimal(0)) + sum(entered_days.values(), Decimal(0))
            )
        missing_days = [
            day.isoformat()
            for day in sorted(cashless_days.get(branch_id, ()))
            if day not in entered_days and window_covers_day(branch_id, day)
        ]
        through = {_month_value(month_start): entry[1].isoformat() for month_start, entry in counted.items()}
        reason: Optional[str] = None
        if blocked:
            reason = (
                REASON_STARTS_MID_MONTH
                if any(item['reason'] == REASON_STARTS_MID_MONTH for item in blocked)
                else REASON_BEYOND_PERIOD
            )
        # ISO dates sort like dates.
        beyond_through = max((item['data_through'] for item in blocked if item['data_through']), default=None)
        result.append({
            'company_id': branch_id,
            'title': branch['title'],
            'revenue': round(cash + cashless_yclients + other, 2),
            'cash': round(cash, 2),
            'cashless_yclients': round(cashless_yclients, 2),
            'yandex_pay': _money(yandex_pay),
            # `+ 0.0`: a float sum a hair under Yandex Pay rounds to -0.0, which the SPA prints as "-0".
            'cashless': round(cashless_yclients - (yandex_pay or 0.0), 2) + 0.0,
            'other': round(other, 2),
            'yandex_pay_missing_months': missing,
            'yandex_pay_missing_days': missing_days,
            'yandex_pay_data_through': through,
            'yandex_pay_applied': not blocked,
            'yandex_pay_unapplied_reason': reason,
            'yandex_pay_unapplied_data_through': beyond_through,
            'yandex_pay_unapplied_months': blocked,
        })
    monthly = []
    for month_start in month_starts:
        sums = {name: 0.0 for name in (*ACCOUNT_TYPE_BUCKETS.values(), OTHER_ACCOUNT_BUCKET)}
        for branch in branches:
            for name, amount in by_month.get((int(branch['id']), month_start), {}).items():
                sums[name] += amount
        cash = sums[ACCOUNT_TYPE_BUCKETS[0]]
        cashless_yclients = sums[ACCOUNT_TYPE_BUCKETS[1]]
        other = sums[OTHER_ACCOUNT_BUCKET]
        # The table's own rule, asked of each value on its own.
        entered = []
        if month_start >= DAILY_ENTRY_FROM:
            entered = [
                amount
                for branch_days in daily_by_branch.values()
                for day, amount in branch_days.items()
                if day.replace(day=1) == month_start
            ]
        else:
            for branch in branches:
                entry = stored.get((int(branch['id']), month_start))
                if entry is not None and _unapplied_reason(start, end, month_start, entry[1])[0] is None:
                    entered.append(entry[0])
        yandex_pay = float(sum(entered, Decimal(0))) if entered else None
        monthly.append({
            'month': _month_value(month_start),
            'revenue': round(cash + cashless_yclients + other, 2),
            'cash': round(cash, 2),
            'yandex_pay': _money(yandex_pay),
            'cashless': round(cashless_yclients - (yandex_pay or 0.0), 2) + 0.0,
            'other': round(other, 2),
        })
    return {
        'yandex_pay_applied': all(branch['yandex_pay_applied'] for branch in result),
        'branches': result,
        'monthly': monthly,
    }
