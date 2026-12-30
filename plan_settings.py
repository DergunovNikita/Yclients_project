"""The plan editor: the month as it is stored, the preview of what a row implies, and the save.

An upper layer of the dashboard: it imports `dashboard_service` (staff lists, group percents) and is not re-exported
from it, so every caller imports these names from here. The advisory lock that queues saves of one month
(`PLAN_SETTINGS_LOCK_NAMESPACE`) and the snapshot read after it are part of the contract: do not reorder them.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime
from typing import Any, Optional

from sqlalchemy import delete, func, not_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from branches import fetch_branches, resolve_allowed_company_ids
from dashboard_filters import (
    branches_not_yet_left,
    factual_now,
    fetch_reporting_windows,
    month_value,
    plan_month_range,
)
from dashboard_service import PLAN_SETTINGS_SOURCE, fetch_staff, group_plan_pcts
from kpi_groups import PLAN_KPI_GROUP_GONE_DETAIL, TenantGroup, metric_catalog, tenant_groups
from models import (
    PORTAL_MIRROR_POSITIONS,
    Company,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    Staff,
)
from plan_config import STAFF_CATEGORIES, MetricCatalog
from plan_fact_payload import round_metric_value, round_optional
from plan_values import (
    BRANCH_SETTING_FIELDS,
    PERCENT_SETTING_FIELDS,
    STAFF_INPUT_FIELDS,
    calculate_plan_settings_metrics,
    metric_preview,
    normalize_plan_settings_payload,
    plan_staff_category,
    setting_display_value,
    setting_has_values,
)
from portal_audit import log_portal_audit
from staff_roles import (
    PLAN_IS_NO_TRACE_FROM,
    counts_as_staff,
    drop_role_period_caches,
    period_relevant_staff_clause,
    plan_row_recency,
    worked_in_period_clause,
)


def _payload_branch_setting(
    branch: dict[str, Any],
    setting: PlanBranchSetting | None,
    group_rows: dict[int, tuple[str, bool, float]],
    active_groups_of_tenant: list[TenantGroup],
) -> dict[str, Any]:
    values = {field: setting_display_value(setting, field) for field in BRANCH_SETTING_FIELDS}
    group_pcts = {}
    for group in active_groups_of_tenant:
        row = group_rows.get(group.id)
        group_pcts[str(group.id)] = round_optional(row[2] * 100.0) if row is not None else None
    return {
        'company_id': int(branch['id']),
        'company_title': branch['title'],
        'group_pcts': group_pcts,
        **values,
        'updated_at': setting.updated_at.isoformat() if setting is not None else None,
    }


def _payload_staff_input(staff: dict[str, Any], item: PlanStaffInput | None) -> dict[str, Any]:
    category = (
        item.staff_category
        if item is not None and item.staff_category in STAFF_CATEGORIES
        else plan_staff_category(staff.get('position'))
    )
    return {
        'company_id': int(staff['company_id']),
        'company_title': staff.get('company_title'),
        'staff_id': int(staff['id']),
        'staff_name': staff.get('name'),
        'position': staff.get('position'),
        'user_id': staff.get('user_id'),
        'is_active': staff.get('is_active', True),
        'staff_category': category if category in STAFF_CATEGORIES else 'barber',
        'clients': round_metric_value(item.clients, 'number') if item is not None else None,
        'avg_check_total': round_optional(item.avg_check_total) if item is not None else None,
        'reviews_qty': round_metric_value(item.reviews_qty, 'number') if item is not None else None,
        'cosmo_qty': round_metric_value(item.cosmo_qty, 'number') if item is not None else None,
        'extra_services_qty': (
            round_metric_value(item.extra_services_qty, 'number') if item is not None else None
        ),
        'extra_services_pct': round_optional(item.extra_services_pct) if item is not None else None,
        'updated_at': item.updated_at.isoformat() if item is not None else None,
    }


def _category_vote(row: PlanMetric) -> tuple[bool, Any, int]:
    """Which of a staff member's plan rows names his category for the editor: one with a category, then the newest."""
    return (row.staff_category in STAFF_CATEGORIES, *plan_row_recency(row))


async def _plan_settings_snapshot(
    db: AsyncSession,
    period_start: date,
    period_end: date,
    company_ids: list[int],
) -> tuple[dict[int, PlanBranchSetting], dict[int, PlanStaffInput], dict[int, dict[int, tuple[str, bool, float]]]]:
    branch_conditions = [
        PlanBranchSetting.period_start == period_start,
        PlanBranchSetting.period_end == period_end,
    ]
    staff_conditions = [
        PlanStaffInput.period_start == period_start,
        PlanStaffInput.period_end == period_end,
    ]
    legacy_conditions = [
        PlanMetric.period_start == period_start,
        PlanMetric.period_end == period_end,
        PlanMetric.staff_id.is_not(None),
        PlanMetric.metric_code.in_(STAFF_INPUT_FIELDS),
    ]
    branch_conditions.append(PlanBranchSetting.company_id.in_(company_ids))
    staff_conditions.append(PlanStaffInput.company_id.in_(company_ids))
    legacy_conditions.append(PlanMetric.company_id.in_(company_ids))
    branch_rows = (
        await db.execute(
            select(PlanBranchSetting).where(*branch_conditions)
        )
    ).scalars().all()
    staff_rows = (
        await db.execute(
            select(PlanStaffInput).where(*staff_conditions)
        )
    ).scalars().all()
    staff_by_id = {int(row.staff_id): row for row in staff_rows}
    legacy_metric_rows = (
        await db.execute(
            select(PlanMetric).where(*legacy_conditions)
        )
    ).scalars().all()
    legacy_values: dict[int, dict[str, float]] = {}
    legacy_meta: dict[int, PlanMetric] = {}
    for row in legacy_metric_rows:
        staff_id = int(row.staff_id)
        if staff_id in staff_by_id:
            continue
        legacy_values.setdefault(staff_id, {})[row.metric_code] = float(row.value)
        current = legacy_meta.get(staff_id)
        if current is None or _category_vote(row) > _category_vote(current):
            legacy_meta[staff_id] = row
    position_by_staff = {
        int(row.id): row.position
        for row in (
            await db.execute(
                select(Staff.id, Staff.position).where(Staff.id.in_(list(legacy_values)))
            )
        ).all()
    }
    for staff_id, values in legacy_values.items():
        meta = legacy_meta[staff_id]
        staff_by_id[staff_id] = PlanStaffInput(
            period_start=period_start,
            period_end=period_end,
            company_id=int(meta.company_id),
            staff_id=staff_id,
            staff_category=(
                meta.staff_category
                if meta.staff_category in STAFF_CATEGORIES
                else plan_staff_category(position_by_staff.get(staff_id))
            ),
            updated_at=meta.updated_at,
            **values,
        )
    return (
        {int(row.company_id): row for row in branch_rows},
        staff_by_id,
        await group_plan_pcts(db, period_start, period_end, company_ids),
    )


async def _fired_without_work(
    db: AsyncSession,
    staff_ids: Collection[int],
    period_start: date,
    period_end: date,
) -> set[int]:
    """The fired staff among `staff_ids` with no trace of work in the month."""
    if not staff_ids:
        return set()
    rows = await db.execute(
        select(Staff.id).where(
            Staff.id.in_(sorted(staff_ids)),
            Staff.fired != 0,
            counts_as_staff(),
            not_(worked_in_period_clause(period_start, period_end)),
        )
    )
    return {int(staff_id) for staff_id in rows.scalars()}


async def fetch_plan_settings(
    db: AsyncSession,
    month: str,
    copy_from: Optional[str] = None,
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
) -> dict[str, Any]:
    period_start, period_end = plan_month_range(month)
    source_start, source_end = plan_month_range(copy_from) if copy_from else (period_start, period_end)
    branches = await fetch_branches(db, allowed_company_ids, force_allowed=force_allowed)
    # A branch that left the tenant has no plan to set for the months after it went; a month
    # before it opened stays editable, like any value the `counted` flag marks as ignored.
    branches = await branches_not_yet_left(db, branches, period_start)
    company_ids = [int(branch['id']) for branch in branches]
    branch_settings, staff_inputs, group_settings = await _plan_settings_snapshot(
        db,
        source_start,
        source_end,
        company_ids,
    )
    # The groups as they stood in the edited month, with their flags of that month: a closed month keeps the
    # definition it was planned with. With `copy_from` the percents come from the source month, but only the groups
    # of the target month take them (the lookup below is by the target's groups).
    groups = [group for group in await tenant_groups(db, company_ids, on=period_start) if group.is_active]
    catalog = await metric_catalog(db, company_ids, period_start, period_end)
    tenant_by_company = dict(
        (await db.execute(select(Company.id, Company.portal_account_id).where(Company.id.in_(company_ids)))).all()
    ) if company_ids else {}
    groups_by_company = {
        company_id: [group for group in groups if group.portal_account_id == tenant_id]
        for company_id, tenant_id in tenant_by_company.items()
    }
    # Whoever left before the month is not offered a plan for it. In the months before the rule his plan was counted, so
    # there only an empty row, filed for everyone the editor lists, is left out.
    gone_staff_ids = await _fired_without_work(
        db,
        [
            staff_id
            for staff_id, item in staff_inputs.items()
            if source_start >= PLAN_IS_NO_TRACE_FROM
            or all(getattr(item, field) is None for field in STAFF_INPUT_FIELDS)
        ],
        source_start,
        source_end,
    )
    # No period here: the payload below already keeps only staff of the branches that
    # survived the cut above, and a period would disagree with it on months before opening.
    staff_rows = await fetch_staff(
        db,
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
        include_staff_ids=[staff_id for staff_id in staff_inputs if staff_id not in gone_staff_ids],
    )

    payload_branches = [
        _payload_branch_setting(
            branch,
            branch_settings.get(int(branch['id'])),
            group_settings.get(int(branch['id']), {}),
            groups_by_company.get(int(branch['id']), []),
        )
        for branch in branches
    ]
    payload_staff = [
        _payload_staff_input(staff, staff_inputs.get(int(staff['id'])))
        for staff in staff_rows
        if (
            any(int(branch['id']) == int(staff['company_id']) for branch in branches)
            and (copy_from is None or staff.get('is_active', True))
        )
    ]
    code_by_group_id = {str(group.id): group.code for group in groups}
    calculation_branches = [
        {
            **branch,
            **{
                field: (
                    float(branch[field]) / 100.0
                    if branch.get(field) is not None
                    else None
                )
                for field in PERCENT_SETTING_FIELDS
            },
            'group_pcts': {
                code_by_group_id[group_id]: float(pct) / 100.0
                for group_id, pct in branch['group_pcts'].items()
                if pct is not None
            },
        }
        for branch in payload_branches
    ]
    branch_metrics, staff_metrics = calculate_plan_settings_metrics(
        calculation_branches,
        payload_staff,
        catalog,
    )
    saved_at_candidates = [
        value
        for row in [*branch_settings.values(), *staff_inputs.values()]
        if (value := getattr(row, 'updated_at', None)) is not None
    ]
    last_saved_at = max(saved_at_candidates).isoformat() if saved_at_candidates and not copy_from else None

    return {
        'month': month_value(period_start),
        'period': {'start': period_start.isoformat(), 'end': period_end.isoformat()},
        'copy_from': month_value(source_start) if copy_from else None,
        'last_saved_at': last_saved_at,
        'groups': [
            {'id': group.id, 'code': group.code, 'title': group.title, 'counts_as_extra': group.counts_as_extra}
            for group in groups
        ],
        'branches': [
            {
                **branch,
                'preview': metric_preview(branch_metrics.get(int(branch['company_id']), {}), catalog),
            }
            for branch in payload_branches
        ],
        'staff': [
            {
                **staff,
                'preview': metric_preview(staff_metrics.get(int(staff['staff_id']), {}), catalog),
            }
            for staff in payload_staff
        ],
    }


PLAN_SETTINGS_CONFLICT_DETAIL = 'Plan was changed by someone else; reload and try again'


# First key of the two-int advisory lock form, a key space of its own next to the sync's single bigint lock.
PLAN_SETTINGS_LOCK_NAMESPACE = 7301


class PlanSettingsConflict(Exception):
    """A concurrent save of the same month wrote rows this one was about to insert."""


def _staff_keys(rows: list[dict[str, Any]]) -> set[tuple[int, int]]:
    return {(int(row['company_id']), int(row['staff_id'])) for row in rows}


def _submitted_group_pcts(row: dict[str, Any]) -> dict[int, float]:
    return {group_id: pct for group_id, pct in row['group_pcts'].items() if pct is not None}


def _saved_active_group_pcts(
    row: dict[str, Any],
    saved_group_settings: dict[int, dict[int, tuple[str, bool, float]]],
) -> dict[int, float]:
    # Only the groups the editor listed: a group it never showed (created in another tab) is not an edit. `is_active`
    # is the group's state in the saved month (`group_plan_pcts`), the same one `_validate_plan_branches` checks.
    return {
        group_id: pct
        for group_id, (_, is_active, pct) in saved_group_settings.get(int(row['company_id']), {}).items()
        if is_active and group_id in row['group_pcts']
    }


def _branch_row_has_values(row: dict[str, Any]) -> bool:
    return setting_has_values(row, BRANCH_SETTING_FIELDS) or bool(_submitted_group_pcts(row))


def detect_plan_edits(
    normalized_branches: list[dict[str, Any]],
    normalized_staff: list[dict[str, Any]],
    *,
    saved_branch_settings: dict[int, PlanBranchSetting],
    saved_staff_inputs: dict[int, PlanStaffInput],
    saved_group_settings: dict[int, dict[int, tuple[str, bool, float]]],
    replace_existing_plan: bool,
    branch_ids: list[int],
) -> tuple[set[int], set[tuple[int, int]]]:
    """Branches and staff rows whose typed values differ from the stored month: their foreign plan rows are replaced.

    A new row with nothing typed is not an edit. An edited staff row makes its branch edited too, and
    `replace_existing_plan` makes everything submitted edited.

    Returns:
        `(edited_branch_ids, edited_staff_keys)`, the keys being `(company_id, staff_id)`.
    """
    edited_staff_keys: set[tuple[int, int]] = set()
    for row in normalized_staff:
        saved = saved_staff_inputs.get(int(row['staff_id']))
        if saved is None:
            edited = setting_has_values(row, STAFF_INPUT_FIELDS)
        else:
            edited = row['staff_category'] != saved.staff_category or any(
                row.get(field) != getattr(saved, field, None) for field in STAFF_INPUT_FIELDS
            )
        if edited:
            edited_staff_keys.add((int(row['company_id']), int(row['staff_id'])))
    if replace_existing_plan:
        edited_staff_keys.update(_staff_keys(normalized_staff))

    edited_branch_ids: set[int] = set()
    for row in normalized_branches:
        company_id = int(row['company_id'])
        saved = saved_branch_settings.get(company_id)
        if saved is None:
            edited = _branch_row_has_values(row)
        else:
            edited = any(row.get(field) != getattr(saved, field, None) for field in BRANCH_SETTING_FIELDS)
        if edited or _submitted_group_pcts(row) != _saved_active_group_pcts(row, saved_group_settings):
            edited_branch_ids.add(company_id)
    edited_branch_ids.update(company for company, _ in edited_staff_keys)
    if replace_existing_plan:
        edited_branch_ids.update(branch_ids)
    return edited_branch_ids, edited_staff_keys


def fired_staff_carry_over(
    saved_staff_inputs: dict[int, PlanStaffInput],
    fired_by_staff: dict[int, bool],
    submitted_keys: set[tuple[int, int]],
) -> list[dict[str, Any]]:
    """Stored inputs of fired staff the save was not given, in the shape of a submitted row.

    A fired employee belongs to the months he worked in, so a save that no longer lists him must not drop his plan.
    """
    return [
        {
            'company_id': int(item.company_id),
            'staff_id': int(item.staff_id),
            'staff_category': item.staff_category,
            **{field: getattr(item, field) for field in STAFF_INPUT_FIELDS},
        }
        for item in saved_staff_inputs.values()
        if fired_by_staff.get(int(item.staff_id), False)
        and (int(item.company_id), int(item.staff_id)) not in submitted_keys
    ]


def _plan_row_edited(
    company_id: int,
    staff_id: Optional[int],
    edited_branch_ids: set[int],
    edited_staff_keys: set[tuple[int, int]],
) -> bool:
    if staff_id is None:
        return company_id in edited_branch_ids
    return (company_id, staff_id) in edited_staff_keys


def _adopt_foreign_category(
    normalized_staff: list[dict[str, Any]],
    saved_staff_inputs: dict[int, PlanStaffInput],
    legacy_plan_values: list[dict[str, Any]],
    edited_staff_keys: set[tuple[int, int]],
) -> None:
    """A staff row with nothing typed and no input stored decides nothing: it takes the category the foreign rows give.

    Its category is the editor's default (the position, or the sheet rows of the input fields), and filing it over a
    sheet row that says otherwise would turn that person into the other one in every report. A row with values typed
    (every submitted row under `replace_existing_plan`) or with a stored input decides its category itself. An input
    the snapshot builds out of sheet rows has no `id`: it is not stored, so it decides nothing either.
    """
    foreign_category: dict[tuple[int, int], str] = {}
    for row in legacy_plan_values:  # oldest first, so the newest wins
        if row['staff_id'] is not None and row['staff_category'] in STAFF_CATEGORIES:
            foreign_category[(row['company_id'], row['staff_id'])] = row['staff_category']
    for row in normalized_staff:
        key = (int(row['company_id']), int(row['staff_id']))
        stored = saved_staff_inputs.get(key[1])
        if (stored is None or stored.id is None) and key not in edited_staff_keys and key in foreign_category:
            row['staff_category'] = foreign_category[key]


def _in_submitted_category(row: dict[str, Any], category_by_staff: dict[tuple[int, int], str]) -> dict[str, Any]:
    """A foreign row kept for a staff member the save was given, filed under the category the save gives them.

    The value stays; only a different category is replaced, so that one month never names two categories for one
    employee: the plan rows come out the same in every reader, whichever of them it meets first.
    """
    category = category_by_staff.get((row['company_id'], row['staff_id']))
    if category is None or row['staff_category'] not in STAFF_CATEGORIES or row['staff_category'] == category:
        return row
    return {**row, 'staff_category': category}


def _generated_plan_rows(
    *,
    normalized_branches: list[dict[str, Any]],
    normalized_staff: list[dict[str, Any]],
    all_groups: list[TenantGroup],
    group_by_id: dict[int, TenantGroup],
    saved_group_settings: dict[int, dict[int, tuple[str, bool, float]]],
    legacy_plan_values: list[dict[str, Any]],
    edited_branch_ids: set[int],
    edited_staff_keys: set[tuple[int, int]],
    replace_existing_plan: bool,
    now: datetime,
) -> list[dict[str, Any]]:
    """`PlanMetric` fields (the period aside) a save writes: branch rows, staff rows, then the foreign rows it keeps.

    A foreign row (not written by this editor) survives unless its branch or staff member was edited, or a row was
    generated for the same key, so the generated rows come first. `replace_existing_plan` keeps no foreign rows.
    The generated-key guard is a guard only: today an edited key has no foreign row left to collide with.
    """
    # Plan values are generated for every group that existed in the month, the one archived in it too (its saved
    # percents stay), so that restoring it within the month finds its branch plan; reads only show the active groups.
    # Each group counts as extra by the flag it had in that month.
    generation_catalog = MetricCatalog(
        list({group.code: (group.code, group.title, group.counts_as_extra) for group in reversed(all_groups)}.values())
    )
    calculation_branches = []
    for row in normalized_branches:
        company_id = int(row['company_id'])
        pcts_by_code = {
            group_by_id[group_id].code: pct for group_id, pct in _submitted_group_pcts(row).items()
        }
        for group_id, (code, is_active, pct) in saved_group_settings.get(company_id, {}).items():
            if not is_active or group_id not in row['group_pcts']:
                pcts_by_code[code] = pct
        calculation_branches.append({**row, 'group_pcts': pcts_by_code})
    branch_metric_values, staff_metric_values = calculate_plan_settings_metrics(
        calculation_branches, normalized_staff, generation_catalog
    )
    staff_rows = {int(row['staff_id']): row for row in normalized_staff}
    entities = [(company_id, None, None, values) for company_id, values in branch_metric_values.items()]
    entities += [
        (int(staff_rows[staff_id]['company_id']), staff_id, staff_rows[staff_id]['staff_category'], values)
        for staff_id, values in staff_metric_values.items()
    ]

    legacy_metric_keys = {(row['company_id'], row['staff_id'], row['metric_code']) for row in legacy_plan_values}
    generated_metric_keys: set[tuple[int, int | None, str]] = set()
    rows: list[dict[str, Any]] = []
    for company_id, staff_id, staff_category, values in entities:
        edited = _plan_row_edited(company_id, staff_id, edited_branch_ids, edited_staff_keys)
        for metric_code, value in values.items():
            key = (company_id, staff_id, metric_code)
            if key in legacy_metric_keys and not edited:
                continue
            generated_metric_keys.add(key)
            rows.append({
                'company_id': company_id,
                'staff_id': staff_id,
                'staff_category': staff_category,
                'metric_code': metric_code,
                'value': value,
                'source': PLAN_SETTINGS_SOURCE,
                'updated_at': now,
            })

    if not replace_existing_plan:
        category_by_staff = {
            (int(row['company_id']), int(row['staff_id'])): row['staff_category'] for row in normalized_staff
        }
        for row in legacy_plan_values:
            key = (row['company_id'], row['staff_id'], row['metric_code'])
            if key not in generated_metric_keys and not _plan_row_edited(
                row['company_id'], row['staff_id'], edited_branch_ids, edited_staff_keys
            ):
                rows.append(_in_submitted_category(row, category_by_staff))
    return rows


async def _validate_plan_branches(
    db: AsyncSession,
    period_start: date,
    normalized_branches: list[dict[str, Any]],
    branch_ids: list[int],
    allowed_company_ids: Optional[list[int]],
    force_allowed: bool,
) -> tuple[list[TenantGroup], dict[int, TenantGroup]]:
    """Refuse branches outside the scope, unknown ones, ones gone from the tenant, and a KPI group that is gone.

    Returns:
        Every group of the branches' tenants that existed in the month (archived in it too), as it stood then, as a
        list and by id. A percent is accepted only for a group that was active in that month.
    """
    allowed = await resolve_allowed_company_ids(db, allowed_company_ids, force_allowed)
    if allowed is not None:
        invalid = sorted(set(branch_ids) - set(allowed))
        if invalid:
            raise ValueError(f'company is not allowed: {invalid[0]}')

    company_rows = (
        await db.execute(select(Company.id, Company.portal_account_id).where(Company.id.in_(branch_ids)))
    ).all()
    existing_company_ids = {int(row.id) for row in company_rows}
    missing_company_ids = sorted(set(branch_ids) - existing_company_ids)
    if missing_company_ids:
        raise ValueError(f'company does not exist: {missing_company_ids[0]}')
    tenant_by_company = {int(row.id): row.portal_account_id for row in company_rows}
    all_groups = await tenant_groups(db, branch_ids, on=period_start)
    group_by_id = {group.id: group for group in all_groups}
    for row in normalized_branches:
        for group_id, pct in row['group_pcts'].items():
            group = group_by_id.get(group_id)
            if pct is None:
                continue  # an empty cell asks for nothing, even of a group archived since the editor loaded
            if group is None or not group.is_active or group.portal_account_id != tenant_by_company[row['company_id']]:
                raise ValueError(PLAN_KPI_GROUP_GONE_DETAIL.format(group_id=group_id, company_id=row['company_id']))
    # Same upper cut as the editor's own listing (`branches_not_yet_left`): a plan for months after the
    # branch left the tenant could never be shown again.
    windows = await fetch_reporting_windows(db, branch_ids)
    for branch_id in branch_ids:
        window = windows.get(branch_id)
        if window is not None and window.left_before(period_start):
            raise ValueError(f'company {branch_id} left the tenant before {period_start:%Y-%m}')
    return all_groups, group_by_id


async def _validate_plan_staff(
    db: AsyncSession,
    normalized_staff: list[dict[str, Any]],
    saved_staff_inputs: dict[int, PlanStaffInput],
    period_start: date,
    period_end: date,
) -> None:
    """Refuse a staff row that is unrelated to the period, to its branch, or has a category the plan does not allow.

    Runs after the fired staff of the stored month are carried over: they are checked by the same rule, and a month
    holding one the rule refuses could never be saved again.
    """
    staff_ids = sorted({int(row['staff_id']) for row in normalized_staff})
    if not staff_ids:
        return
    existing_category_by_staff = {int(item.staff_id): item.staff_category for item in saved_staff_inputs.values()}
    staff_rows = (
        await db.execute(
            select(Staff.id, Staff.company_id, Staff.name, Staff.position, Staff.fired)
            .where(
                Staff.id.in_(staff_ids),
                period_relevant_staff_clause(period_start, period_end, period_start, period_end),
            )
        )
    ).all()
    valid_staff: dict[int, Any] = {int(row.id): row for row in staff_rows}
    for row in normalized_staff:
        staff_row = valid_staff.get(int(row['staff_id']))
        if staff_row is None:
            raise ValueError(f'staff does not exist or is unrelated to this period: {row["staff_id"]}')
        if int(staff_row.company_id) != int(row['company_id']):
            raise ValueError(f'staff {row["staff_id"]} does not belong to company {row["company_id"]}')
        expected_category = plan_staff_category(
            staff_row.position,
            existing_category_by_staff.get(int(row['staff_id'])),
        )
        if row['staff_category'] != expected_category:
            raise ValueError(f'staff {row["staff_id"]} category must be {expected_category}')


async def _foreign_plan_metrics(
    db: AsyncSession,
    period_start: date,
    period_end: date,
    branch_ids: list[int],
) -> list[dict[str, Any]]:
    """Plan rows of the month written by anything but this editor (the imported sheet), as plain dicts.

    Dicts, read before the month's rows are deleted: ORM objects would expire with the delete. Oldest first
    (`plan_row_recency`), so that the last row of an employee is the one the readers go by.
    """
    rows = (
        await db.execute(
            select(PlanMetric).where(
                PlanMetric.period_start == period_start,
                PlanMetric.period_end == period_end,
                PlanMetric.company_id.in_(branch_ids),
                or_(
                    PlanMetric.source.is_(None),
                    PlanMetric.source != PLAN_SETTINGS_SOURCE,
                ),
            ).order_by(PlanMetric.updated_at, PlanMetric.id)
        )
    ).scalars().all()
    return [
        {
            'company_id': int(row.company_id),
            'staff_id': int(row.staff_id) if row.staff_id is not None else None,
            'staff_category': row.staff_category,
            'metric_code': row.metric_code,
            'value': float(row.value),
            'source': row.source,
            'updated_at': row.updated_at,
        }
        for row in rows
    ]


async def save_plan_settings(
    db: AsyncSession,
    month: str,
    branches: list[dict[str, Any]],
    staff: list[dict[str, Any]],
    allowed_company_ids: Optional[list[int]] = None,
    force_allowed: bool = False,
    replace_existing_plan: bool = False,
    *,
    actor_user_id: Optional[int],
    portal_account_id: Optional[int],
) -> dict[str, Any]:
    period_start, period_end, normalized_branches, normalized_staff = normalize_plan_settings_payload(
        month, branches, staff
    )
    # Staff categories come from the plan, so anything cached from before this write is stale.
    drop_role_period_caches(db)
    branch_ids = sorted({int(row['company_id']) for row in normalized_branches})
    if not branch_ids:
        raise ValueError('at least one branch setting is required')
    staff_company_ids = sorted({int(row['company_id']) for row in normalized_staff})
    unlisted_staff_company_ids = sorted(set(staff_company_ids) - set(branch_ids))
    if unlisted_staff_company_ids:
        raise ValueError(f'staff company is not included in branches: {unlisted_staff_company_ids[0]}')

    all_groups, group_by_id = await _validate_plan_branches(
        db, period_start, normalized_branches, branch_ids, allowed_company_ids, force_allowed
    )

    # Saving is delete-all + insert, so two saves of one month must queue up: the second would
    # otherwise delete nothing and collide with the first one's rows on the unique indexes.
    # Taken before the snapshot is read, so the second save plans on what the first one wrote.
    if db.get_bind().dialect.name == 'postgresql':
        month_key = period_start.year * 12 + period_start.month
        await db.execute(select(func.pg_advisory_xact_lock(PLAN_SETTINGS_LOCK_NAMESPACE, month_key)))

    saved_branch_settings, saved_staff_inputs, saved_group_settings = await _plan_settings_snapshot(
        db,
        period_start,
        period_end,
        branch_ids,
    )
    # Whoever left before the month takes no part in its plan, but what is stored for him stays as it is: the save
    # neither counts nor rewrites it, nor takes a row for him from a page opened before he left.
    gone_staff_ids: set[int] = set()
    if period_start >= PLAN_IS_NO_TRACE_FROM:
        gone_staff_ids = await _fired_without_work(
            db, {*saved_staff_inputs, *(int(row['staff_id']) for row in normalized_staff)}, period_start, period_end
        )
        saved_staff_inputs = {
            staff_id: item for staff_id, item in saved_staff_inputs.items() if staff_id not in gone_staff_ids
        }
        normalized_staff = [row for row in normalized_staff if int(row['staff_id']) not in gone_staff_ids]
    saved_staff_rows = (
        await db.execute(
            select(Staff.id, Staff.fired, Staff.position).where(Staff.id.in_(list(saved_staff_inputs)))
        )
    ).all()
    # A fired mirror row is carried over like any fired employee below, but it is not staff and would be refused.
    fired_by_staff = {
        int(row.id): bool(row.fired) and row.position not in PORTAL_MIRROR_POSITIONS for row in saved_staff_rows
    }
    edited_branch_ids, edited_staff_keys = detect_plan_edits(
        normalized_branches,
        normalized_staff,
        saved_branch_settings=saved_branch_settings,
        saved_staff_inputs=saved_staff_inputs,
        saved_group_settings=saved_group_settings,
        replace_existing_plan=replace_existing_plan,
        branch_ids=branch_ids,
    )
    if not replace_existing_plan:
        # After the edits are detected: a carried-over row is not something the save was asked to change.
        normalized_staff.extend(
            fired_staff_carry_over(saved_staff_inputs, fired_by_staff, _staff_keys(normalized_staff))
        )

    await _validate_plan_staff(db, normalized_staff, saved_staff_inputs, period_start, period_end)
    # Before the deletes below: afterwards there is nothing left to read.
    legacy_plan_values = [
        row
        for row in await _foreign_plan_metrics(db, period_start, period_end, branch_ids)
        if row['staff_id'] not in gone_staff_ids
    ]
    _adopt_foreign_category(normalized_staff, saved_staff_inputs, legacy_plan_values, edited_staff_keys)
    # factual_now(), not datetime.now(): updated_at feeds the newest-wins tie-break that
    # decides a staff member's category (admin vs barber), and must use the same clock
    # as the rest of the dashboard rather than the host's local time.
    now = factual_now()
    await db.execute(
        delete(PlanBranchSetting).where(
            PlanBranchSetting.period_start == period_start,
            PlanBranchSetting.period_end == period_end,
            PlanBranchSetting.company_id.in_(branch_ids),
        )
    )
    active_group_ids = {group.id for group in all_groups if group.is_active}
    for row in normalized_branches:
        # Percents of archived groups and of groups the editor did not list stay (a stale tab never showed them).
        replaced = active_group_ids & set(row['group_pcts'])
        if replaced:
            await db.execute(
                delete(PlanBranchGroupSetting).where(
                    PlanBranchGroupSetting.period_start == period_start,
                    PlanBranchGroupSetting.period_end == period_end,
                    PlanBranchGroupSetting.company_id == int(row['company_id']),
                    PlanBranchGroupSetting.group_id.in_(replaced),
                )
            )
    await db.execute(
        delete(PlanStaffInput).where(
            PlanStaffInput.period_start == period_start,
            PlanStaffInput.period_end == period_end,
            PlanStaffInput.company_id.in_(branch_ids),
            PlanStaffInput.staff_id.not_in(gone_staff_ids),
        )
    )
    await db.execute(
        delete(PlanMetric).where(
            PlanMetric.period_start == period_start,
            PlanMetric.period_end == period_end,
            PlanMetric.company_id.in_(branch_ids),
            or_(PlanMetric.staff_id.is_(None), PlanMetric.staff_id.not_in(gone_staff_ids)),
        )
    )

    for row in normalized_branches:
        if not _branch_row_has_values(row):
            continue
        for group_id, pct in _submitted_group_pcts(row).items():
            db.add(
                PlanBranchGroupSetting(
                    period_start=period_start,
                    period_end=period_end,
                    company_id=row['company_id'],
                    group_id=group_id,
                    pct=pct,
                    updated_at=now,
                )
            )
        db.add(
            PlanBranchSetting(
                period_start=period_start,
                period_end=period_end,
                company_id=row['company_id'],
                cosmo_pct=row.get('cosmo_pct'),
                opz_pct=row.get('opz_pct'),
                cosmo_price=row.get('cosmo_price'),
                updated_at=now,
            )
        )

    for row in normalized_staff:
        db.add(
            PlanStaffInput(
                period_start=period_start,
                period_end=period_end,
                company_id=row['company_id'],
                staff_id=row['staff_id'],
                staff_category=row['staff_category'],
                clients=row.get('clients'),
                avg_check_total=row.get('avg_check_total'),
                reviews_qty=row.get('reviews_qty'),
                cosmo_qty=row.get('cosmo_qty'),
                extra_services_qty=row.get('extra_services_qty'),
                extra_services_pct=row.get('extra_services_pct'),
                updated_at=now,
            )
        )

    plan_rows = _generated_plan_rows(
        normalized_branches=normalized_branches,
        normalized_staff=normalized_staff,
        all_groups=all_groups,
        group_by_id=group_by_id,
        saved_group_settings=saved_group_settings,
        legacy_plan_values=legacy_plan_values,
        edited_branch_ids=edited_branch_ids,
        edited_staff_keys=edited_staff_keys,
        replace_existing_plan=replace_existing_plan,
        now=now,
    )
    for row in plan_rows:
        db.add(PlanMetric(period_start=period_start, period_end=period_end, **row))

    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise PlanSettingsConflict(PLAN_SETTINGS_CONFLICT_DETAIL) from None

    await log_portal_audit(
        db,
        actor_user_id=actor_user_id,
        portal_account_id=portal_account_id,
        action='plan_settings.updated',
        target_type='plan_settings',
        target_id=month_value(period_start),
        metadata={
            'company_ids': branch_ids,
            'edited_company_ids': sorted(edited_branch_ids),
            'edited_staff': [[company, staff_id] for company, staff_id in sorted(edited_staff_keys)],
            'replaced_existing_plan': replace_existing_plan,
        },
    )
    await db.commit()
    # Anything the save itself resolved between the first drop and the write is stale too.
    drop_role_period_caches(db)
    return await fetch_plan_settings(
        db,
        month_value(period_start),
        allowed_company_ids=allowed_company_ids,
        force_allowed=force_allowed,
    )
