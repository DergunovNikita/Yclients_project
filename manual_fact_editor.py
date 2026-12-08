"""The manual-fact editors (reviews, extra OPZ): who may enter what for a day, and the optimistic-lock write.

An upper layer of the dashboard: it imports `dashboard_service` (plan period, administrator OPZ) and is not re-exported
from it, so every caller imports these names from here.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection
from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import and_, delete, exists, or_, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from auth_hierarchy import PLATFORM_ADMIN_ROLE
from branches import fetch_branches, resolve_allowed_company_ids
from dashboard_filters import (
    MIN_REPORT_DATE,
    StaffSelection,
    branches_not_yet_left,
    coerce_date,
    factual_branch_date,
    factual_now,
    fetch_reporting_windows,
    month_value,
    month_window,
    plan_month_range,
    staff_in,
)
from dashboard_service import admin_opz_by_staff_for_period, resolve_plan_period
from plan_values import MAX_INPUT_VALUE
from models import ManualFactMetric, PortalUser, Staff
from plan_config import OPZ_QTY_CODE, REVIEWS_QTY_CODE
from plan_fact_payload import round_half_up_int
from portal_audit import log_portal_audit
from staff_roles import admin_staff_ids_by_company, administrator_role_periods_by_company, counts_as_staff


MANUAL_DAY_FORMAT = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def parse_manual_day(raw: Any) -> date:
    """The editors' day: strictly `YYYY-MM-DD`, and never later than the branch's today.

    `strptime` alone also takes `2026-1-5`, and the SPA sends one canonical form.
    """
    text = str(raw or '').strip()
    try:
        if not MANUAL_DAY_FORMAT.match(text):
            raise ValueError
        day = datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        raise ValueError('day must be in YYYY-MM-DD format') from None
    if day > factual_branch_date():
        raise ValueError('day is in the future')
    if day < MIN_REPORT_DATE:
        raise ValueError(f'day is before {MIN_REPORT_DATE}')
    return day


def not_mirror_row_clause(staff_column: Any = ManualFactMetric.staff_id) -> Any:
    return ~exists(select(1).where(Staff.id == staff_column, ~counts_as_staff()))


async def _stored_manual_facts(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
    metric_code: str,
) -> dict[tuple[int, int], list[ManualFactMetric]]:
    """Rows stored for exactly this day, without the reporting-start cut.

    The editor shows everything that is stored, including values the dashboard refuses to
    count: a value nobody can see is also a value nobody can correct. The one exception is a value
    left on a portal account's mirror row: those rows are not staff, so they are neither shown nor
    writable (the reports ignore them too). Other days and legacy whole-month rows are not
    returned: a save replaces what this returns, and must never touch them.
    """
    if not company_ids:
        return {}
    rows = (
        await db.execute(
            select(ManualFactMetric).where(
                ManualFactMetric.period_start == day,
                ManualFactMetric.period_end == day,
                ManualFactMetric.company_id.in_(company_ids),
                ManualFactMetric.metric_code == metric_code,
                not_mirror_row_clause(),
            )
        )
    ).scalars().all()
    out: dict[tuple[int, int], list[ManualFactMetric]] = {}
    for item in rows:
        out.setdefault((int(item.company_id), int(item.staff_id)), []).append(item)
    return out


async def _manual_month_values(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
    metric_code: str,
) -> tuple[dict[tuple[int, int], float], dict[tuple[int, int], float]]:
    """Per (branch, staff): the sum of daily rows over the month of `day`, and the legacy whole-month value.

    Legacy rows are those of the month that span more than one day. A legacy zero adds nothing and cannot
    double count a daily value, so it is treated as absent: a key without a non-zero one is not in the second dict.
    """
    if not company_ids:
        return {}, {}
    month_start, month_end = month_window(day, day)
    rows = (
        await db.execute(
            select(
                ManualFactMetric.company_id,
                ManualFactMetric.staff_id,
                ManualFactMetric.period_start,
                ManualFactMetric.period_end,
                ManualFactMetric.value,
            ).where(
                ManualFactMetric.period_start >= month_start,
                ManualFactMetric.period_end <= month_end,
                ManualFactMetric.company_id.in_(company_ids),
                ManualFactMetric.metric_code == metric_code,
                not_mirror_row_clause(),
            )
        )
    ).all()
    daily: dict[tuple[int, int], float] = {}
    legacy: dict[tuple[int, int], float] = {}
    for row in rows:
        key = (int(row.company_id), int(row.staff_id))
        is_daily = coerce_date(row.period_start) == coerce_date(row.period_end)
        if not is_daily and not row.value:
            continue
        target = daily if is_daily else legacy
        target[key] = target.get(key, 0.0) + float(row.value or 0.0)
    return daily, legacy


async def current_month_administrator_keys(
    db: AsyncSession,
    staff_keys: Collection[tuple[int, int]],
) -> frozenset[tuple[int, int]]:
    """Of these `(company, staff)` rows, the ones that are administrators in the current month.

    `/auth/me` asks it for both the manual-fact tabs and the by-day Yandex Pay tab on every focus: one answer per
    request (the roles do not change under a read-only session).
    """
    owned = frozenset(staff_keys)
    month_start, month_end = plan_month_range(month_value(factual_branch_date()))
    cache: dict[Any, Any] = db.info.setdefault('current_month_administrator_keys', {})
    cached = cache.get((month_start, owned))
    if cached is not None:
        return cached
    admin_ids_by_company = await admin_staff_ids_by_company(
        db, month_start, month_end, sorted({company_id for company_id, _ in owned})
    )
    keys = frozenset(
        key
        for company_id, staff_ids in admin_ids_by_company.items()
        for staff_id in staff_ids
        if (key := (company_id, staff_id)) in owned
    )
    cache[(month_start, owned)] = keys
    return keys


async def manual_fact_entry_keys(
    db: AsyncSession,
    staff_keys: Collection[tuple[int, int]],
) -> frozenset[tuple[int, int]]:
    """Own rows the manual-fact editors would show for the current month.

    Answers the single question the portal asks before drawing the tabs: has this staff
    member anything to enter at all. A barber has not — both manual metrics are
    administrator ones.
    """
    if not staff_keys:
        return frozenset()
    # One answer for both editors: a leftover value of either metric keeps the tabs open,
    # and the tab that has nothing to show renders its own empty state.
    owned = frozenset(staff_keys)
    editable = set(await current_month_administrator_keys(db, owned))
    # A value left behind by someone who stopped being an administrator keeps their tabs open.
    # Deliberately unbounded by month and metric, unlike the `stored` lookup in
    # `_write_manual_facts`: this one only answers whether there is anything to enter at all, and
    # the widest answer can still only open a tab — which rows a month shows is decided again.
    stored = (
        await db.execute(
            select(ManualFactMetric.company_id, ManualFactMetric.staff_id)
            .where(
                tuple_(ManualFactMetric.company_id, ManualFactMetric.staff_id).in_(sorted(owned)),
                not_mirror_row_clause(),
            )
            .distinct()
        )
    ).all()
    editable |= {(int(row.company_id), int(row.staff_id)) for row in stored}
    return owned & editable


async def attach_manual_fact_authors(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    portal_account_id: Optional[int],
) -> None:
    """Fill `updated_by_name` so the editor shows who entered the value last.

    Names are read with their own SELECT instead of a join: manual facts live in the
    tenant schema and portal users in `system`. `updated_by_user_id` is a bare integer with
    no FK, so the tenant filter is what keeps a stale id from rendering a foreign name — hence
    `portal_account_id` has no default anywhere on the way in: omitting it is a TypeError, not a
    silently unscoped lookup. `None` is the API-key principal, which has no tenant to scope to.
    """
    user_ids = {int(row['updated_by']) for row in rows if row.get('updated_by') is not None}
    names: dict[int, str] = {}
    if user_ids:
        stmt = select(PortalUser.id, PortalUser.full_name).where(PortalUser.id.in_(sorted(user_ids)))
        if portal_account_id is not None:
            # A platform admin editing a tenant holds no tenant of their own
            # (`ck_portal_users_platform_admin_no_tenant`), so the filter has to admit them
            # explicitly or their own save comes back unsigned.
            stmt = stmt.where(
                or_(
                    PortalUser.portal_account_id == portal_account_id,
                    and_(
                        PortalUser.portal_account_id.is_(None),
                        PortalUser.role == PLATFORM_ADMIN_ROLE,
                    ),
                )
            )
        names = {
            int(user.id): (user.full_name or '').strip()
            for user in (await db.execute(stmt)).all()
        }
    for row in rows:
        author_id = row.get('updated_by')
        # No email fallback: the editors are open to rank-and-file staff now.
        row['updated_by_name'] = (names.get(int(author_id)) or None) if author_id is not None else None


async def _fetch_manual_facts(
    db: AsyncSession,
    day: str,
    metric_code: str,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Editor rows for one day; the month of that day supplies the roster and the month totals.

    Plans are monthly, so who is an administrator is answered for the calendar month, not for
    the day. `value` is the day's own stored value; `month_value` sums the daily rows of the
    whole month; `legacy_month_value` is a whole-month row from before daily entry, and a row
    that has one cannot be entered by day (`editable: false`).
    """
    target = parse_manual_day(day)
    month_start, month_end = month_window(target, target)
    branches = await fetch_branches(db, allowed_company_ids, force_allowed=force_allowed)
    # A branch that left the tenant is not ours to enter facts for; a day before it opened
    # still is, and its stored value keeps showing with `counted: false` so it can be fixed.
    branches = await branches_not_yet_left(db, branches, target)
    if company_id is not None:
        branches = [branch for branch in branches if int(branch['id']) == company_id]
    if allowed_staff_keys is not None:
        # Resolving administrators of branches whose rows are discarded a few lines below is
        # pure waste, and this path is now reachable by every employee, not only by admins.
        owned_company_ids = {company for company, _ in allowed_staff_keys}
        branches = [branch for branch in branches if int(branch['id']) in owned_company_ids]
    company_ids = [int(branch['id']) for branch in branches]
    empty_payload = {
        'day': target.isoformat(),
        'month': month_value(month_start),
        'period': {'start': target.isoformat(), 'end': target.isoformat()},
        'metric_code': metric_code,
        'total_value': 0.0,
        'month_total_value': 0.0,
        'rows': [],
    }
    if not company_ids:
        return empty_payload

    admin_ids_by_company = await admin_staff_ids_by_company(db, month_start, month_end, company_ids)
    stored = await _stored_manual_facts(db, target, company_ids, metric_code)
    keys = {
        (company, staff)
        for company, staff_ids in admin_ids_by_company.items()
        for staff in staff_ids
    } | set(stored)
    if staff_id is not None:
        keys = {key for key in keys if staff_in(staff_id, key[1])}
    if allowed_staff_keys is not None:
        keys &= allowed_staff_keys
    if not keys:
        return empty_payload

    month_daily, month_legacy = await _manual_month_values(db, target, company_ids, metric_code)
    titles = {int(branch['id']): branch['title'] for branch in branches}
    staff_info = {
        int(row.id): row
        for row in (
            await db.execute(
                select(Staff.id, Staff.name, Staff.position)
                .where(Staff.id.in_(sorted({staff for _, staff in keys})))
            )
        ).all()
    }

    payload_rows = []
    for company, staff in keys:
        info = staff_info.get(staff)
        if info is None:
            continue
        items = stored.get((company, staff), [])
        latest = max(items, key=lambda item: item.updated_at, default=None)
        legacy = month_legacy.get((company, staff))
        payload_rows.append({
            'company_id': company,
            'company_title': titles.get(company),
            'staff_id': staff,
            'staff_name': info.name,
            'position': info.position,
            'is_active': staff in admin_ids_by_company.get(company, []),
            # `None`, not `0`: the editor posts back every row it renders, so an empty cell
            # returning a zero would read as an edit and take the author of every untouched
            # row on the first save of the day. Nothing entered is not a value of zero.
            'value': round_half_up_int(sum(float(item.value or 0.0) for item in items)) if items else None,
            # What a whole-month Plan/fact counts for the person: the legacy value stands in for the days.
            'month_value': round_half_up_int(month_daily.get((company, staff), 0.0) + (legacy or 0.0)),
            'legacy_month_value': round_half_up_int(legacy) if legacy is not None else None,
            'editable': legacy is None,
            'updated_at': latest.updated_at.isoformat() if latest is not None else None,
            'updated_by': latest.updated_by_user_id if latest is not None else None,
        })
    await attach_manual_fact_authors(db, payload_rows, portal_account_id)
    branch_position = {company: position for position, company in enumerate(company_ids)}
    payload_rows.sort(
        key=lambda row: (branch_position[row['company_id']], row['staff_name'] or '', row['staff_id'])
    )
    return {
        **empty_payload,
        'total_value': round_half_up_int(sum(float(row['value'] or 0.0) for row in payload_rows)),
        'month_total_value': round_half_up_int(sum(row['month_value'] for row in payload_rows)),
        'rows': payload_rows,
    }


async def fetch_manual_review_facts(
    db: AsyncSession,
    day: str,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    return await _fetch_manual_facts(
        db,
        day,
        REVIEWS_QTY_CODE,
        company_id,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        portal_account_id=portal_account_id,
    )


async def _admin_opz_current_values(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
) -> dict[tuple[int, int], float]:
    """Calculated OPZ of one day per administrator, taken from the Plan/fact distribution itself.

    Same call chain as a single-branch Plan/fact over the window day..day, plan period included.
    The whole staff set of the branch takes part even when the editor is filtered down to
    one row: narrowing it earlier would hand the remaining administrators events that are
    not theirs.
    """
    values: dict[tuple[int, int], float] = {}
    for company_id in company_ids:
        plan_start, plan_end = await resolve_plan_period(db, day, day, [company_id])
        totals = await admin_opz_by_staff_for_period(db, day, day, plan_start, plan_end, company_id)
        for staff_id, value in totals.items():
            values[(int(company_id), int(staff_id))] = float(value)
    return values


async def _countable_manual_opz_keys(
    db: AsyncSession,
    day: date,
    company_ids: list[int],
) -> set[tuple[int, int]]:
    """(branch, staff) pairs whose value for this day would reach the reports.

    Answered from the roles and the reporting window alone, without looking at what is
    stored: the editor has to warn before a value is typed, not after it is saved.
    """
    if not company_ids:
        return set()
    # Same cut as `reporting_window_clause(company_id, period_end)` applied to a daily row
    # (its end is the day), in Python: the flag is answered before a row exists.
    reporting_windows = await fetch_reporting_windows(db, company_ids)
    role_periods = await administrator_role_periods_by_company(db, day, day, company_ids)
    keys: set[tuple[int, int]] = set()
    for company_id, staff_periods in role_periods.items():
        window = reporting_windows.get(int(company_id))
        if window is not None and not window.covers(day):
            continue
        for staff_id, periods in staff_periods.items():
            if any(period_start <= day <= period_end for period_start, period_end in periods):
                keys.add((int(company_id), int(staff_id)))
    return keys


async def fetch_manual_opz_facts(
    db: AsyncSession,
    day: str,
    company_id: Optional[int] = None,
    staff_id: Optional[StaffSelection] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Editor payload for additional OPZ of one day: calculated value, manual top-up and their sum."""
    payload = await _fetch_manual_facts(
        db,
        day,
        OPZ_QTY_CODE,
        company_id,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        portal_account_id=portal_account_id,
    )
    target = parse_manual_day(day)
    company_ids = sorted({int(row['company_id']) for row in payload['rows']})
    # Only the branches actually rendered: a staff filter or a branch without
    # administrators must not drag the whole network through the distribution.
    current_values = await _admin_opz_current_values(db, target, company_ids)
    # A value only reaches the reports through the administrator months and the
    # reporting window. The flag answers "would a value entered here count?", so the
    # editor can say so before the value is typed, not after it is saved and dropped.
    counted_keys = await _countable_manual_opz_keys(db, target, company_ids)
    for row in payload['rows']:
        key = (int(row['company_id']), int(row['staff_id']))
        current = current_values.get(key, 0.0)
        row['current_value'] = round_half_up_int(current)
        counted = key in counted_keys
        row['counted'] = counted
        row['total_value'] = round_half_up_int(
            current + (float(row['value'] or 0.0) if counted else 0.0)
        )
    counted_rows = [row for row in payload['rows'] if row['counted']]
    payload['manual_total'] = round_half_up_int(
        sum(float(row['value'] or 0.0) for row in counted_rows)
    )
    payload['current_total'] = round_half_up_int(
        sum(float(row['current_value'] or 0.0) for row in payload['rows'])
    )
    # `total_value` keeps the meaning it has in the shared payload (the manual sum); the
    # combined number this editor shows gets its own name.
    payload['total_value'] = payload['manual_total']
    payload['combined_total'] = round_half_up_int(
        sum(float(row['total_value'] or 0.0) for row in payload['rows'])
    )
    return payload


MANUAL_FACT_CONFLICT_DETAIL = 'Value was changed by someone else; reload and try again'


# `(company_id, staff_id)` -> `(value, previous_value)` of one editor row.
_ManualRows = dict[tuple[int, int], tuple[float | None, float | None]]


class ManualFactConflict(Exception):
    """The stored value differs from the one the editor was showing when the user edited it."""


class ManualFactRowNotOpen(ValueError):
    """The row exists but is not open for entry on the requested day.

    Its own type because the editors are reachable by rank-and-file staff now: the detailed
    reason belongs in the log, not in the sentence the SPA prints to whoever pressed Save.
    """


def _stored_manual_value(
    stored: dict[tuple[int, int], list[ManualFactMetric]],
    key: tuple[int, int],
) -> float | None:
    """What the editor currently shows for one row — `None` when nothing is stored."""
    items = stored.get(key)
    if not items:
        return None
    return round_half_up_int(sum(float(item.value or 0.0) for item in items))


def parse_manual_value(raw: Any, metric_code: str, staff_id: int) -> float | None:
    """A posted cell as the editor shows it: `None` (nothing entered) or a whole count for the day."""
    if raw in (None, ''):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f'invalid {metric_code} fact for staff {staff_id}') from None
    if not math.isfinite(value):
        raise ValueError(f'invalid {metric_code} fact for staff {staff_id}')
    if value < 0:
        raise ValueError(f'{metric_code} fact cannot be negative for staff {staff_id}')
    if value > MAX_INPUT_VALUE:
        raise ValueError(f'{metric_code} fact cannot exceed {MAX_INPUT_VALUE:.0f} for staff {staff_id}')
    return round_half_up_int(value)


def parse_manual_items(
    items: list[dict[str, Any]],
    scoped_company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    metric_code: str,
) -> tuple[_ManualRows, set[tuple[int, int]]]:
    """Posted rows keyed by `(company_id, staff_id)` as `(value, previous_value)`.

    The second result holds the keys of rows that carry no `previous_value` field at all
    (an editor that predates it), which is not the same as an explicit null.

    Raises:
        ValueError: a row without ids, outside the selected branch or staff, repeated, or with a bad number.
    """
    normalized_items: _ManualRows = {}
    unversioned: set[tuple[int, int]] = set()
    for item in items:
        try:
            item_company_id = int(item.get('company_id'))
            item_staff_id = int(item.get('staff_id'))
        except (TypeError, ValueError):
            raise ValueError('company_id and staff_id are required for every row') from None
        if scoped_company_id is not None and item_company_id != scoped_company_id:
            raise ValueError(f'staff {item_staff_id} does not belong to selected company {scoped_company_id}')
        if staff_id is not None and not staff_in(staff_id, item_staff_id):
            raise ValueError(f'staff {item_staff_id} is not among the selected staff')
        if (item_company_id, item_staff_id) in normalized_items:
            raise ValueError(f'duplicate row for staff {item_staff_id} in company {item_company_id}')
        normalized_items[(item_company_id, item_staff_id)] = (
            parse_manual_value(item.get('value'), metric_code, item_staff_id),
            parse_manual_value(item.get('previous_value'), metric_code, item_staff_id),
        )
        if 'previous_value' not in item:
            unversioned.add((item_company_id, item_staff_id))
    return normalized_items, unversioned


def select_changed_rows(
    normalized_items: _ManualRows,
    unversioned: set[tuple[int, int]],
    stored: dict[tuple[int, int], list[ManualFactMetric]],
) -> _ManualRows:
    """The rows of a save that are real edits, as `(value, previous_value)`; the rest write nothing.

    The editor posts every row it renders, not just the edited one. A row is an edit only when
    its value differs from `previous_value` — what the last GET showed — and never because it
    differs from what is stored now: that difference is someone else's save, and writing the
    stale value back would silently undo it and re-sign the row to whoever pressed Save.
    Comparison is on the rounded sum the editor shows. A legacy row whose raw value merely
    rounds to the submitted one therefore keeps its raw value — resaving is not a
    normalisation pass, and every value written since `0040` is already a whole month integer.

    Raises:
        ManualFactConflict: an edited row no longer holds what the editor showed for it. Nothing is
            returned then: one stale row refuses the whole batch.
    """
    changed_items: _ManualRows = {}
    for key, (value, previous) in normalized_items.items():
        if value == previous:
            # An editor that predates `previous_value` clears a cell with null, which here would
            # read as "untouched" and drop the clear without a word.
            if key in unversioned and _stored_manual_value(stored, key) is not None:
                raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
            continue
        current = _stored_manual_value(stored, key)
        # The same client posts the rows it did not touch with their stored value; that is no edit.
        if key in unversioned and value == current:
            continue
        if current != previous:
            raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
        changed_items[key] = (value, previous)
    return changed_items


async def _assert_changed_rows_open(
    db: AsyncSession,
    target: date,
    metric_code: str,
    changed_items: _ManualRows,
) -> None:
    """Refuse an edit to a row that is closed for entry on `target` by its branch's window or a monthly value.

    Raises:
        ManualFactRowNotOpen: the branch left the tenant before `target`, or the row's month holds a legacy value.
    """
    # Same upper cut as the editor's own listing (`branches_not_yet_left`): days after a branch
    # left the tenant are not ours to enter, and a value written there could never be shown again.
    windows = await fetch_reporting_windows(db, sorted({company for company, _ in changed_items}))
    for company, staff in sorted(changed_items):
        window = windows.get(company)
        if window is not None and window.left_before(target):
            raise ManualFactRowNotOpen(f'company {company} left the tenant before {target.isoformat()}, staff {staff}')
    # A whole-month value from before daily entry still covers this month: a day value next to it
    # would be counted on top. The editor shows such a row as closed;
    # an untouched one is ignored by `select_changed_rows`.
    changed_company_ids = sorted({company for company, _ in changed_items})
    _, legacy_values = await _manual_month_values(db, target, changed_company_ids, metric_code)
    for company, staff in sorted(changed_items):
        if (company, staff) in legacy_values:
            raise ManualFactRowNotOpen(
                f'staff {staff} in company {company} holds a whole-month value for {target:%Y-%m}'
            )


async def _write_manual_facts(
    db: AsyncSession,
    day: str,
    metric_code: str,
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

    Each row carries `previous_value`, the value the editor showed when it loaded; it is the
    optimistic lock. Rows whose value equals it are not touched, so the author column keeps
    meaning "who last changed this" even though the editor posts every row it renders.

    Only rows of exactly this day are read and replaced; other days and legacy whole-month rows are
    never touched. A row whose month still holds a legacy value cannot be edited by day (the two
    would add up), and a branch whose reporting window ended before the day is closed.

    Raises:
        ValueError: invalid day, row or value (`ManualFactRowNotOpen` for a closed row).
        ManualFactConflict: a row was changed by someone else since the editor loaded it.
    """
    target = parse_manual_day(day)
    month_start, _ = month_window(target, target)
    normalized_items, unversioned = parse_manual_items(
        items, int(company_id) if company_id is not None else None, staff_id, metric_code
    )
    if not normalized_items:
        return

    allowed = await resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
    item_company_ids = sorted({company for company, _ in normalized_items})
    if allowed is not None:
        invalid_company_ids = sorted(set(item_company_ids) - set(allowed))
        if invalid_company_ids:
            raise ValueError(f'company is not allowed: {invalid_company_ids[0]}')

    month_end = month_window(target, target)[1]
    admin_ids_by_company = await admin_staff_ids_by_company(
        db, month_start, month_end, item_company_ids
    )
    stored = await _stored_manual_facts(db, target, item_company_ids, metric_code)
    # Staff who already have a value that day stay editable even after they stop being administrators —
    # otherwise their value would keep counting in the branch total with no way to clear it.
    valid_staff_keys = {
        (company, staff)
        for company, staff_ids in admin_ids_by_company.items()
        for staff in staff_ids
    } | set(stored)
    invalid_keys = sorted(set(normalized_items) - valid_staff_keys)
    if any(normalized_items[key][1] is not None for key in invalid_keys):
        # The editor showed a value for this row and it is gone: someone cleared it since.
        # That is a stale editor to reload, not a row that was never open.
        raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
    # An untouched empty row writes nothing, so its being closed since the editor loaded
    # (a staff member fired by the sync) must not refuse the rows that were actually edited.
    invalid_keys = [key for key in invalid_keys if normalized_items[key][0] is not None]
    if invalid_keys:
        invalid_company_id, invalid_staff_id = invalid_keys[0]
        raise ManualFactRowNotOpen(
            f'staff {invalid_staff_id} is not an active administrator in company {invalid_company_id}'
        )
    # A staff member reporting for themselves may only touch their own rows; branch-level
    # roles pass `None` and keep the whole branch.
    if allowed_staff_keys is not None:
        foreign_keys = sorted(set(normalized_items) - allowed_staff_keys)
        if foreign_keys:
            foreign_company_id, foreign_staff_id = foreign_keys[0]
            raise ValueError(
                f'staff {foreign_staff_id} in company {foreign_company_id} is not editable by this user'
            )

    changed_items = select_changed_rows(normalized_items, unversioned, stored)
    if not changed_items:
        return

    await _assert_changed_rows_open(db, target, metric_code, changed_items)

    # Rewritten as delete + insert, not update, so the new value replaces whatever the day holds.
    # Each deleted row is guarded by the exact value
    # read above, so a concurrent save that slipped in after the read leaves the count short.
    # Keys go in sorted order: two saves over the same rows then wait on each other in one
    # direction only, where payload order (the editor's row order) could cross the waits into
    # a PostgreSQL deadlock.
    now = factual_now()
    for (item_company_id, item_staff_id), (value, _) in sorted(changed_items.items()):
        replaced = stored.get((item_company_id, item_staff_id), [])
        if replaced:
            result = await db.execute(
                delete(ManualFactMetric)
                .where(or_(*(
                    and_(ManualFactMetric.id == item.id, ManualFactMetric.value == item.value)
                    for item in sorted(replaced, key=lambda item: item.id)
                )))
            )
            if result.rowcount != len(replaced):
                await db.rollback()
                raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL)
        if value is None:
            continue
        db.add(
            ManualFactMetric(
                period_start=target,
                period_end=target,
                company_id=item_company_id,
                staff_id=item_staff_id,
                metric_code=metric_code,
                value=value,
                source='dashboard',
                updated_at=now,
                updated_by_user_id=actor_user_id,
            )
        )
        try:
            await db.flush()
        except IntegrityError:
            # Someone inserted the same (day, branch, staff) row between our read and our write.
            await db.rollback()
            raise ManualFactConflict(MANUAL_FACT_CONFLICT_DETAIL) from None

    await log_portal_audit(
        db,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
        action='manual_fact.updated',
        target_type='manual_fact',
        target_id=target.isoformat(),
        metadata={
            'metric_code': metric_code,
            'day': target.isoformat(),
            'company_ids': sorted({company for company, _ in changed_items}),
            # Pairs, not bare staff ids: one save may span branches.
            'rows': [[company, staff] for company, staff in sorted(changed_items)],
            'cleared': [
                [company, staff]
                for (company, staff), (value, _) in sorted(changed_items.items())
                if value is None
            ],
        },
    )
    await db.commit()


async def save_manual_facts(
    db: AsyncSession,
    day: str,
    metric_code: str,
    company_id: Optional[int],
    staff_id: Optional[StaffSelection],
    items: list[dict[str, Any]],
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    allowed_staff_keys: Optional[frozenset[tuple[int, int]]] = None,
    *,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    """Save one metric's editor rows and return the editor as the next GET would show it."""
    await _write_manual_facts(
        db,
        day,
        metric_code,
        company_id,
        staff_id,
        items,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
    )
    fetch_editor = fetch_manual_opz_facts if metric_code == OPZ_QTY_CODE else fetch_manual_review_facts
    return await fetch_editor(
        db,
        day,
        int(company_id) if company_id is not None else None,
        staff_id,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        allowed_staff_keys=allowed_staff_keys,
        portal_account_id=portal_account_id,
    )
