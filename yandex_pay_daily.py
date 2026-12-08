"""Yandex Pay entered by day and administrator, and the share of it in the cashless money of their shifts.

From `DAILY_ENTRY_FROM` every administrator types their own Yandex Pay sum for a day (like reviews), and the
metric is that sum against the cashless YClients revenue of their shifts.

Shift attribution of cashless payments (not `_admin_event_assignments`: a payment has no creator to prefer).
Each cashless payment of a branch goes to
1. the administrators (by their role in the payment's day) whose shift slot covers the payment's local moment,
   split equally; else
2. the administrators with any shift dated the payment's day, split equally; else
3. nobody: the payment is `unattributed` for that branch and day.
When some of the owners entered their sum for that day (`entries`) and some did not, the payment goes to the ones
who did: one sum covers the whole branch-day pool, and splitting it would double the entrant's share and invent
a gap for the colleague. Nobody entered, or everybody did: the equal split stays. Hence an administrator's base
for a day can change when a colleague saves later.
Administrators' bases plus `unattributed` always add up to the branch's cashless bucket of the day. The payment's
day is the stored `FinancialTransaction.date` cut to a date, the way every report window cuts it; only the
slot test runs on branch local time.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import dashboard_filters
from dashboard_filters import (
    DateRange,
    StaffSelection,
    branch_timezone,
    branches_not_yet_left,
    company_timezone_names,
    fetch_reporting_windows,
    local_event_moment,
    month_window,
    schedule_slot_covers_local_moment,
    staff_in,
)
from dashboard_service import ACCOUNT_TYPE_BUCKETS, fetch_revenue_by_account_type
from manual_fact_editor import (
    attach_manual_fact_authors,
    current_month_administrator_keys,
    not_mirror_row_clause,
    parse_manual_day,
)
from branches import fetch_branches, resolve_allowed_company_ids
from staff_roles import admin_staff_ids_by_company, administrator_role_periods_by_company
from models import METHOD_YANDEX_PAY, ManualPaymentDailyAmount, Staff, StaffSchedule
from payment_methods import (
    CONFLICT_DETAIL,
    DAILY_ENTRY_FROM,
    ManualPaymentConflict,
    PaymentRowNotOpen,
    fetch_yandex_pay_daily_entries,
    _money,
    _quantize,
    parse_amount,
)
from portal_audit import log_portal_audit

logger = logging.getLogger('yclients.dashboard')


@dataclass(frozen=True)
class YandexPayShiftFacts:
    """Cashless money of administrators' shifts, per branch and day.

    `cashless` — the branch's cashless YClients bucket of the day; `unattributed` — the part of it nobody's shift
    owns. `base[(company, day, staff)]` — the administrator's share of that bucket, a key exists for administrators
    who took a payment. `shifts` — `(company, day, staff)` of administrators (by their role that day) with a shift
    dated that day, plus whoever took a payment of that day (a shift that began the evening before and runs past
    local midnight takes payments dated the next UTC day). `administrators` — who held the role that day.
    """

    cashless: dict[tuple[int, date], float] = field(default_factory=dict)
    unattributed: dict[tuple[int, date], float] = field(default_factory=dict)
    base: dict[tuple[int, date, int], float] = field(default_factory=dict)
    administrators: dict[tuple[int, date], frozenset[int]] = field(default_factory=dict)
    shifts: set[tuple[int, date, int]] = field(default_factory=set)


async def fetch_yandex_pay_shift_facts(
    db: AsyncSession,
    start: date,
    end: date,
    company_ids: list[int],
    *,
    factual_at: Optional[datetime],
    entries: Optional[Collection[tuple[int, date, int]]] = None,
) -> YandexPayShiftFacts:
    """Distribute the cashless payments of `[start, end]` over administrators' shifts (see module docstring).

    The window never starts before `DAILY_ENTRY_FROM`: earlier days are not entered by day at all.

    Args:
        entries: `(company, day, staff)` keys of the sums entered for the window, the counted rows of
            `fetch_yandex_pay_daily_entries` (a stored zero is entered). `None` — nobody is known to have entered.
    """
    start = max(start, DAILY_ENTRY_FROM)
    company_ids = sorted({int(company_id) for company_id in company_ids})
    if start > end or not company_ids:
        return YandexPayShiftFacts()
    entered = entries if entries is not None else ()

    by_moment = await fetch_revenue_by_account_type(
        db, DateRange(start, end), company_ids, factual_at, by_moment=True
    )
    payments = [
        (company_id, moment, amount)
        for (company_id, moment), buckets in by_moment.items()
        if (amount := buckets.get(ACCOUNT_TYPE_BUCKETS[1], 0.0))
    ]
    role_periods = await administrator_role_periods_by_company(db, start, end, company_ids)
    admin_ids = sorted({staff_id for staff_periods in role_periods.values() for staff_id in staff_periods})
    slots: dict[tuple[int, int, date], list[tuple[Any, Any]]] = {}
    if admin_ids:
        schedule_rows = (
            await db.execute(
                select(
                    StaffSchedule.company_id,
                    StaffSchedule.staff_id,
                    StaffSchedule.date,
                    StaffSchedule.slot_from,
                    StaffSchedule.slot_to,
                ).where(
                    StaffSchedule.company_id.in_(company_ids),
                    StaffSchedule.staff_id.in_(admin_ids),
                    StaffSchedule.date.between(start - timedelta(days=1), end + timedelta(days=1)),
                )
            )
        ).all()
        for row in schedule_rows:
            day = dashboard_filters.coerce_date(row.date)
            slots.setdefault((int(row.company_id), int(row.staff_id), day), []).append((row.slot_from, row.slot_to))
    timezones = await company_timezone_names(db, company_ids)

    def administrators_on(company_id: int, day: date) -> frozenset[int]:
        return frozenset(
            staff_id
            for staff_id, periods in role_periods.get(company_id, {}).items()
            if any(period_start <= day <= period_end for period_start, period_end in periods)
        )

    windows = await fetch_reporting_windows(db, company_ids)

    def counted(company_id: int, day: date) -> bool:
        window = windows.get(company_id)
        return window is None or window.covers(day)

    facts = YandexPayShiftFacts()
    for company_id, staff_id, day in slots:
        # A shift outside the reporting window is nobody's: its sum cannot be entered, so it would read as a gap.
        if start <= day <= end and counted(company_id, day) and staff_id in administrators_on(company_id, day):
            facts.shifts.add((company_id, day, staff_id))
    for company_id, moment, amount in sorted(payments, key=lambda item: (item[0], item[1])):
        day = dashboard_filters.coerce_date(moment)
        key = (company_id, day)
        facts.cashless[key] = facts.cashless.get(key, 0.0) + amount
        if key not in facts.administrators:
            facts.administrators[key] = administrators_on(company_id, day)
        admins = facts.administrators[key]
        local = local_event_moment(moment, branch_timezone(timezones.get(company_id)))
        covering = sorted(
            staff_id
            for staff_id in admins
            for slot_day in (local.date() - timedelta(days=1), local.date())
            for slot_from, slot_to in slots.get((company_id, staff_id, slot_day), [])
            if schedule_slot_covers_local_moment(slot_day, slot_from, slot_to, local)
        )
        owners = sorted(set(covering)) or sorted(
            staff_id for staff_id in admins if slots.get((company_id, staff_id, day))
        )
        entrants = [staff_id for staff_id in owners if (company_id, day, staff_id) in entered]
        if entrants:
            owners = entrants
        if not owners:
            facts.unattributed[key] = facts.unattributed.get(key, 0.0) + amount
            continue
        for staff_id in owners:
            base_key = (company_id, day, staff_id)
            facts.base[base_key] = facts.base.get(base_key, 0.0) + amount / len(owners)
            facts.shifts.add(base_key)
    return facts


async def _stored_for_day(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
) -> dict[tuple[int, int], ManualPaymentDailyAmount]:
    """Rows stored for exactly this day (mirror rows excluded: not staff, neither shown nor writable)."""
    if not company_ids:
        return {}
    rows = (
        await db.execute(
            select(ManualPaymentDailyAmount).where(
                ManualPaymentDailyAmount.day == day,
                ManualPaymentDailyAmount.company_id.in_(company_ids),
                ManualPaymentDailyAmount.method_code == METHOD_YANDEX_PAY,
                not_mirror_row_clause(ManualPaymentDailyAmount.staff_id),
            )
        )
    ).scalars().all()
    return {(int(row.company_id), int(row.staff_id)): row for row in rows}


async def fetch_yandex_pay_daily_editor(
    db: AsyncSession,
    day: str,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    money_visible: bool,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Editor rows for one day: the month's administrators plus anyone with a value stored for the day.

    `value` is `None` when nothing is entered (an editor posts every row back, so a zero would read as an edit).
    The money columns `cashless_shift` / `share_pct` exist only with `money_visible`.
    """
    target = parse_manual_day(day)
    month_start, month_end = month_window(target, target)
    payload: dict[str, Any] = {
        'day': target.isoformat(),
        'month': f'{month_start:%Y-%m}',
        'period': {'start': target.isoformat(), 'end': target.isoformat()},
        'daily_from': DAILY_ENTRY_FROM.isoformat(),
        'editable': target >= DAILY_ENTRY_FROM,
        'money_visible': money_visible,
        'total_value': 0.0,
        'month_total_value': 0.0,
        'rows': [],
    }
    if not payload['editable']:
        return payload
    branches = await fetch_branches(db, allowed_company_ids, force_allowed=force_allowed)
    branches = await branches_not_yet_left(db, branches, target)
    if company_id is not None:
        branches = [branch for branch in branches if int(branch['id']) == company_id]
    if allowed_staff_keys is not None:
        owned_company_ids = {company for company, _ in allowed_staff_keys}
        branches = [branch for branch in branches if int(branch['id']) in owned_company_ids]
    company_ids = [int(branch['id']) for branch in branches]
    if not company_ids:
        return payload

    admin_ids_by_company = await admin_staff_ids_by_company(db, month_start, month_end, company_ids)
    stored = await _stored_for_day(db, target, company_ids)
    keys = {(company, staff) for company, ids in admin_ids_by_company.items() for staff in ids} | set(stored)
    if staff_id is not None:
        keys = {key for key in keys if staff_in(staff_id, key[1])}
    if allowed_staff_keys is not None:
        keys &= allowed_staff_keys
    if not keys:
        return payload

    staff_info = {
        int(row.id): row
        for row in (
            await db.execute(
                select(Staff.id, Staff.name, Staff.position).where(Staff.id.in_(sorted({staff for _, staff in keys})))
            )
        ).all()
    }
    # The month figures are what reports count (window cut, no mirrors), not what the rows shown add up to.
    month_entries = await fetch_yandex_pay_daily_entries(db, month_start, month_end, company_ids)
    month_sums: dict[tuple[int, int], Decimal] = {}
    for (company, _, staff), amount in month_entries.items():
        month_sums[(company, staff)] = month_sums.get((company, staff), Decimal(0)) + amount
    windows = await fetch_reporting_windows(db, company_ids)
    shift_rows = (
        await db.execute(
            select(StaffSchedule.company_id, StaffSchedule.staff_id)
            .where(
                StaffSchedule.date == target,
                StaffSchedule.company_id.in_(company_ids),
                StaffSchedule.staff_id.in_(sorted({staff for _, staff in keys})),
            )
            .distinct()
        )
    ).all()
    on_shift = {(int(row.company_id), int(row.staff_id)) for row in shift_rows}
    shift_facts = (
        await fetch_yandex_pay_shift_facts(
            db,
            target,
            target,
            company_ids,
            factual_at=dashboard_filters.factual_now(),
            entries=await fetch_yandex_pay_daily_entries(db, target, target, company_ids),
        )
        if money_visible
        else YandexPayShiftFacts()
    )
    titles = {int(branch['id']): branch['title'] for branch in branches}

    rows = []
    for company, staff in keys:
        info = staff_info.get(staff)
        if info is None:
            continue
        item = stored.get((company, staff))
        window = windows.get(company)
        row = {
            'company_id': company,
            'company_title': titles.get(company),
            'staff_id': staff,
            'staff_name': info.name,
            'position': info.position,
            'is_active': staff in admin_ids_by_company.get(company, []),
            'counted': window is None or window.covers(target),
            'on_shift': (company, staff) in on_shift,
            # `None`, not `0`: nothing entered and an entered zero are different states.
            'value': _money(item.amount) if item is not None else None,
            'month_value': _money(month_sums.get((company, staff), Decimal(0))),
            'updated_at': item.updated_at.isoformat() if item is not None and item.updated_at else None,
            'updated_by': item.updated_by_user_id if item is not None else None,
        }
        if money_visible:
            base = shift_facts.base.get((company, target, staff), 0.0)
            row['cashless_shift'] = round(base, 2)
            row['share_pct'] = (
                round(100 * float(item.amount) / base, 4) if item is not None and base > 0 else None
            )
        rows.append(row)
    await attach_manual_fact_authors(db, rows, portal_account_id)
    position = {company: index for index, company in enumerate(company_ids)}
    rows.sort(key=lambda row: (position[row['company_id']], row['staff_name'] or '', row['staff_id']))
    payload['rows'] = rows
    payload['total_value'] = round(sum(row['value'] or 0.0 for row in rows if row['counted']), 2)
    in_scope = [
        amount
        for (company, _, staff), amount in month_entries.items()
        if (staff_id is None or staff_in(staff_id, staff))
        and (allowed_staff_keys is None or (company, staff) in allowed_staff_keys)
    ]
    payload['month_total_value'] = round(float(sum(in_scope, Decimal(0))), 2)
    return payload


async def save_yandex_pay_daily(
    db: AsyncSession,
    day: str,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    items: list[dict[str, Any]],
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> None:
    """Write the changed rows of one day in one transaction, or refuse the whole batch.

    The rules of `payment_methods.save_yandex_pay` and the manual-fact editors: a row is an edit only where `value`
    differs from `previous_value` (what the editor showed), a stale `previous_value` refuses the whole batch with
    `ManualPaymentConflict`, unchanged rows keep their author, keys are written in sorted order.

    Raises:
        ValueError: invalid day, row or amount (`PaymentRowNotOpen` for a closed row).
        ManualPaymentConflict: a row was changed by someone else since the editor loaded it.
    """
    target = parse_manual_day(day)
    if target < DAILY_ENTRY_FROM:
        raise ValueError(f'Yandex Pay is entered by day from {DAILY_ENTRY_FROM.isoformat()}')
    month_start, month_end = month_window(target, target)
    Entry = tuple[Optional[Decimal], Optional[Decimal]]
    normalized: dict[tuple[int, int], Entry] = {}
    unversioned: set[tuple[int, int]] = set()
    for item in items:
        try:
            item_company_id = int(item.get('company_id'))
            item_staff_id = int(item.get('staff_id'))
        except (TypeError, ValueError):
            raise ValueError('company_id and staff_id are required for every row') from None
        if company_id is not None and item_company_id != int(company_id):
            raise ValueError(f'company {item_company_id} does not match selected company {company_id}')
        if staff_id is not None and not staff_in(staff_id, item_staff_id):
            raise ValueError(f'staff {item_staff_id} is not among the selected staff')
        key = (item_company_id, item_staff_id)
        if key in normalized:
            raise ValueError(f'duplicate row for staff {item_staff_id} in company {item_company_id}')
        normalized[key] = (
            parse_amount(item.get('value'), 'value'),
            parse_amount(item.get('previous_value'), 'previous_value'),
        )
        if 'previous_value' not in item:
            unversioned.add(key)
    if not normalized:
        return

    allowed = await resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
    item_company_ids = sorted({company for company, _ in normalized})
    if allowed is not None:
        invalid_companies = sorted(set(item_company_ids) - set(allowed))
        if invalid_companies:
            raise ValueError(f'company is not allowed: {invalid_companies[0]}')

    admin_ids_by_company = await admin_staff_ids_by_company(db, month_start, month_end, item_company_ids)
    stored = await _stored_for_day(db, target, item_company_ids)
    # Whoever has a value that day stays editable after leaving the role, or it would count with no way to clear it.
    open_keys = {(company, staff) for company, ids in admin_ids_by_company.items() for staff in ids} | set(stored)
    closed = sorted(set(normalized) - open_keys)
    if any(normalized[key][1] is not None for key in closed):
        raise ManualPaymentConflict(CONFLICT_DETAIL)
    closed = [key for key in closed if normalized[key][0] is not None]
    if closed:
        raise PaymentRowNotOpen(f'staff {closed[0][1]} is not an administrator of company {closed[0][0]}')
    if allowed_staff_keys is not None:
        foreign = sorted(set(normalized) - allowed_staff_keys)
        if foreign:
            raise ValueError(f'staff {foreign[0][1]} in company {foreign[0][0]} is not editable by this user')

    def current(key: tuple[int, int]) -> Optional[Decimal]:
        row = stored.get(key)
        return None if row is None else _quantize(Decimal(str(row.amount)))

    changed: dict[tuple[int, int], Entry] = {}
    for key, (value, previous) in normalized.items():
        if value == previous:
            # An editor that predates `previous_value` clears a cell with null, which would read as "untouched".
            if key in unversioned and current(key) is not None:
                raise ManualPaymentConflict(CONFLICT_DETAIL)
            continue
        if key in unversioned and value == current(key):
            continue
        if current(key) != previous:
            raise ManualPaymentConflict(CONFLICT_DETAIL)
        changed[key] = (value, previous)
    if not changed:
        return

    windows = await fetch_reporting_windows(db, sorted({company for company, _ in changed}))
    for company, staff in sorted(changed):
        window = windows.get(company)
        if window is not None and window.left_before(target):
            raise PaymentRowNotOpen(f'company {company} left the tenant before {target.isoformat()}, staff {staff}')

    now = dashboard_filters.factual_now()
    for key, (value, previous) in sorted(changed.items()):
        row = stored.get(key)
        if row is None:
            db.add(
                ManualPaymentDailyAmount(
                    day=target,
                    company_id=key[0],
                    staff_id=key[1],
                    method_code=METHOD_YANDEX_PAY,
                    amount=value,
                    source='dashboard',
                    updated_at=now,
                    updated_by_user_id=actor_user_id,
                )
            )
            try:
                await db.flush()
            except IntegrityError:
                await db.rollback()
                raise ManualPaymentConflict(CONFLICT_DETAIL) from None
            continue
        guard = (ManualPaymentDailyAmount.id == row.id, ManualPaymentDailyAmount.amount == previous)
        if value is None:
            result = await db.execute(delete(ManualPaymentDailyAmount).where(*guard))
        else:
            result = await db.execute(
                update(ManualPaymentDailyAmount)
                .where(*guard)
                .values(amount=value, updated_at=now, updated_by_user_id=actor_user_id, source='dashboard')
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
        target_type='manual_payment_daily',
        target_id=target.isoformat(),
        metadata={
            'method_code': METHOD_YANDEX_PAY,
            'rows': [
                {'company_id': company, 'staff_id': staff, 'old': _money(previous), 'new': _money(value)}
                for (company, staff), (value, previous) in sorted(changed.items())
            ],
        },
    )
    await db.commit()


async def has_yandex_pay_entry(db: AsyncSession, staff_keys: Collection[tuple[int, int]]) -> bool:
    """Whether the daily editor offers any of these own rows now: administrators of the current month or holders
    of a stored value."""
    if not staff_keys:
        return False
    owned = frozenset(staff_keys)
    # `/auth/me` asks this on every focus of the tab: the stored-values query only matters when nothing is open.
    if await current_month_administrator_keys(db, owned):
        return True
    stored = (
        await db.execute(
            select(ManualPaymentDailyAmount.id)
            .where(
                tuple_(ManualPaymentDailyAmount.company_id, ManualPaymentDailyAmount.staff_id).in_(sorted(owned)),
                ManualPaymentDailyAmount.method_code == METHOD_YANDEX_PAY,
                not_mirror_row_clause(ManualPaymentDailyAmount.staff_id),
            )
            .limit(1)
        )
    ).first()
    return stored is not None
