"""HTTP routes for product dashboard JSON (Chart.js / SPA)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Annotated, Any, Callable, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BeforeValidator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_types import INT32_MAX, INT32_MIN, Int32Id
from auth_deps import forbid_demo, get_dashboard_access
from auth_hierarchy import CREDENTIAL_ADMIN_ROLES
from auth_scope import (
    AccessContext,
    PAYMENT_TOTALS_DENIED_DETAIL,
    PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL,
    STAFF_VIEW_ROLES,
    YANDEX_PAY_DENIED_DETAIL,
    can_view_branch_payments,
    can_view_financials,
    can_view_yandex_pay,
    effective_staff_selection,
    has_capability,
    hidden_money_codes,
    manual_fact_staff_keys,
    query_scope,
    require_financial_access,
    require_known_portal_account,
    require_tenant_context,
    user_branch_ids,
)
import dashboard_filters
from clock import utcnow
from dashboard_filters import (
    MAX_REPORT_DATE,
    MIN_REPORT_DATE,
    OverviewPeriodPreset,
    StaffSelection,
)
# The route signatures use the models by name, and this module's postponed annotations resolve them here.
from dashboard_payloads import (
    MAX_FILTER_IDS,
    BranchOrderPayload,
    ClientCallHoldoutPayload,
    ClientCallPayload,
    KpiGroupCreatePayload,
    KpiGroupsPayload,
    ManualFactsPayload,
    MetricVisibilityPayload,
    PlanSettingsPayload,
    ServiceManagementPayload,
    YandexPayDailyPayload,
    YandexPayPayload,
)
from dashboard_redaction import (
    hide_plan_fact_financials,
    hide_staff_leaderboard_financials,
    hide_summary_financials,
)
from dashboard_service import (
    fetch_plan_fact,
    fetch_revenue_daily,
    fetch_last_shift_days,
    fetch_staff,
    fetch_summary,
    fetch_top_services,
    level_group_staff_count,
    level_titles_include_administrators,
    staff_filter_echo,
    staff_ids_for_levels,
)
from plan_settings import (
    PLAN_SETTINGS_CONFLICT_DETAIL,
    PlanSettingsConflict,
    fetch_plan_settings,
    save_plan_settings,
)
from manual_fact_editor import (
    MANUAL_FACT_CONFLICT_DETAIL,
    ManualFactConflict,
    ManualFactRowNotOpen,
    fetch_manual_opz_facts,
    fetch_manual_review_facts,
    save_manual_facts,
)
from branches import fetch_branches, fetch_tenant_branch_order, save_branch_order
from client_calls import (
    CallCancelDenied,
    CallMarkNotFound,
    ClientNotListed,
    cancel_call_mark,
    fetch_call_holdout,
    record_call_mark,
    switch_call_holdout,
)
from client_statuses import LISTED_STATUSES, fetch_client_status_counters, fetch_client_status_list
from dashboard_reports import (
    REPORT_GRANULARITIES,
    REPORT_USAGE_ID,
    fetch_report_data,
    fetch_report_registry,
    report_access_denied,
    resolve_report_id,
)
from database import get_async_db
from kpi_group_admin import (
    KpiGroupNotFound,
    KpiGroupsConflict,
    create_group,
    fetch_dashboard_services,
    list_groups,
    save_service_management,
    update_groups,
)
from kpi_groups import KPI_GROUP_NOT_FOUND_DETAIL, KPI_GROUPS_CONFLICT_DETAIL
from models import (
    Company, PortalMetricVisibility, Staff, SyncState, YClientsCredential, YClientsCredentialCompany,
)
from plan_config import (
    ALL_MONEY_CODES,
    CONFIGURABLE_MONEY_ROLES,
    MONEY_METRICS,
    OPZ_QTY_CODE,
    REVIEWS_QTY_CODE,
    default_money_codes_for_role,
    stored_money_codes,
)
from payment_methods import (
    CONFLICT_DETAIL,
    ManualPaymentConflict,
    PaymentRowNotOpen,
    fetch_yandex_pay_editor,
    save_yandex_pay,
)
from portal_audit import log_portal_audit
from role_capabilities import (
    ALL_CAPABILITY_CODES,
    CAPABILITIES,
    CAPABILITY_SECTIONS,
    default_capability_map,
    stored_capability_map,
)
from report_payload import ReportCalculationError, ReportInputError
from report_usage import fetch_report_usage, track_report_usage
from sync_control import transactional_state_key
from sync_orchestrator import get_sync_status
from sync_parsing import serialize_dt
from yandex_pay_daily import fetch_yandex_pay_daily_editor, save_yandex_pay_daily

# Under `yclients`, whose handler and level `api._configure_logging` sets: a module-named logger would drop INFO.
logger = logging.getLogger('yclients.dashboard')

router = APIRouter()

METRIC_VISIBILITY_CONFLICT_DETAIL = 'Visibility was changed by someone else; reload and try again'
# The reason a closed row gives names staff and branch ids and goes to the log, while the SPA prints `detail`
# verbatim: these two texts are its contract.
MANUAL_FACT_ROW_CLOSED_DETAIL = 'Manual fact row is not open for entry'
PAYMENT_ROW_CLOSED_DETAIL = 'Payment row is not open for entry'
CLIENT_LISTS_DENIED_DETAIL = 'Client lists are not allowed for this role'
CLIENT_LISTS_CAPABILITY = 'clients.lists'
# The page compares these three refusals of the call log word for word (`STALE_LIST_DETAILS` and `CANCEL_DENIED_DETAIL`
# in web/src/clientsView.js) and says them in its own words: changing a text here needs the same change in `web/`.
CLIENT_NOT_LISTED_DETAIL = 'Client is not in the lists of your branches'
CALL_MARK_NOT_FOUND_DETAIL = 'Call mark not found'
CALL_CANCEL_DENIED_DETAIL = 'Only the author can cancel a call mark, on the day it was made'
# A tuple subscript is the same as listing the values: the query parameter takes a listed status or answers 422.
ClientListStatus = Literal[LISTED_STATUSES]

# Which Overview preset produced the window. It picks the baseline the deltas measure
# against, so an unknown value is rejected rather than quietly falling back to another
# comparison. Absent means the dates were typed by hand. The set of presets lives with
# the baseline rule that consumes it, so the two cannot drift apart.
# Query() has to live inside the Annotated: as a default value it replaces the field and
# the validator below never runs, so `?period_preset=` would 422 the whole view.
PeriodPreset = Annotated[
    OverviewPeriodPreset | None,
    # An empty value means absent. A typo still fails loudly, because the preset decides
    # which window every delta on the page is measured against.
    BeforeValidator(lambda value: value or None),
    Query(description='Preset the window came from'),
]


def _assert_supported_dates(field_names: tuple[str, str], *days: date) -> None:
    if any(day < MIN_REPORT_DATE or day > MAX_REPORT_DATE for day in days):
        raise HTTPException(
            status_code=400,
            detail=f'{field_names[0]} and {field_names[1]} must be between {MIN_REPORT_DATE} and {MAX_REPORT_DATE}',
        )


def _parse_range(start: date, end: date) -> tuple[date, date]:
    if start > end:
        raise HTTPException(status_code=400, detail='start_date must be <= end_date')
    _assert_supported_dates(('start_date', 'end_date'), start, end)
    return start, end


def _require_capability(
    ctx: AccessContext, *codes: str, detail: str = 'Settings are not allowed for this role'
) -> None:
    """403 unless the caller holds one of the `role_capabilities` codes; the structural checks of the route stay."""
    if not any(has_capability(ctx, code) for code in codes):
        raise HTTPException(status_code=403, detail=detail)


def _require_manual_fact_access(ctx: AccessContext) -> frozenset[tuple[int, int]] | None:
    """Rows the caller may see and edit in the reviews / additional-OPZ editors.

    ``None`` is the branch-wide scope the settings admins and branch managers get. A set is
    the self-service scope: a staff member enters their own value and nobody else's; 403 is
    for a portal user owning no staff row at all.

    Which of those rows the editors actually show is decided per requested month downstream,
    by the same administrator rule the write path applies — so a barber reaches this far and
    gets an empty table, while the portal keeps the tabs off their screen entirely
    (`manual_fact_entry_keys`).
    """
    _require_capability(ctx, 'manual_facts.edit', detail='Manual facts are not available')
    staff_keys = manual_fact_staff_keys(ctx)
    if staff_keys is not None and not staff_keys:
        raise HTTPException(status_code=403, detail='Manual facts are not available')
    return staff_keys


def _require_yandex_pay_daily_access(ctx: AccessContext) -> frozenset[tuple[int, int]] | None:
    """Rows the caller may see and enter in the by-day Yandex Pay editor.

    `None` — the whole branch scope, for the branch-level roles that may see Yandex Pay at all (a manager only when
    the owner opened `yandex_pay`); a set — an administrator's own rows. 403 for the rest.
    """
    staff_keys = manual_fact_staff_keys(ctx)
    if staff_keys is None:
        if not can_view_yandex_pay(ctx):
            raise HTTPException(status_code=403, detail=YANDEX_PAY_DENIED_DETAIL)
    elif not staff_keys:
        raise HTTPException(status_code=403, detail='Yandex Pay is not available')
    return staff_keys


def _require_branch_payments_access(ctx: AccessContext) -> None:
    """403 for the payment-totals editors; the rule itself is `can_view_branch_payments`."""
    if not can_view_branch_payments(ctx):
        raise HTTPException(status_code=403, detail=PAYMENT_TOTALS_DENIED_DETAIL)


def _assert_manual_fact_staff_allowed(
    staff_keys: frozenset[tuple[int, int]] | None,
    staff_id: StaffSelection | None,
) -> None:
    """The «Работник» filter, which carries no company of its own — hence the id-only match.

    Its sibling `_assert_manual_fact_rows_allowed` matches the whole pair, because payload rows
    do carry one. `Staff.id` is a global primary key, so the id alone still identifies the row.
    """
    if staff_keys is None or staff_id is None:
        return
    owned = {owned_staff_id for _, owned_staff_id in staff_keys}
    chosen = staff_id if isinstance(staff_id, frozenset) else {staff_id}
    if not chosen <= owned:
        raise HTTPException(status_code=403, detail='Staff member not allowed')


def _assert_payment_rows_in_scope(ctx: AccessContext, items: list[Any]) -> None:
    """A row of someone else's branch is a denial, not a malformed payload; the service would answer 400."""
    if ctx.full_access:
        return
    allowed = set(ctx.company_ids or [])
    if any(item.company_id not in allowed for item in items):
        raise HTTPException(status_code=403, detail='Branch not allowed')


def _assert_manual_fact_rows_allowed(
    staff_keys: frozenset[tuple[int, int]] | None,
    items: list[Any],
) -> None:
    """A row the caller does not own is an access denial, not a malformed payload.

    The service repeats the check as a safety net for any other caller, but it can only
    answer with a `ValueError` → 400 carrying an internal English sentence, which the SPA
    shows verbatim. Denying here keeps the status honest for the access log too.
    """
    if staff_keys is None:
        return
    for item in items:
        if (item.company_id, item.staff_id) not in staff_keys:
            raise HTTPException(status_code=403, detail='Staff member not allowed')


def _parse_id_list(raw: str | None, name: str) -> frozenset[int] | None:
    """A list query value (`staff_position_ids`, `company_ids`, `staff_ids`): comma-separated non-zero int32s.

    `None` when absent or empty; repeated ids collapse.
    """
    if raw is None or not raw.strip():
        return None
    ids: set[int] = set()
    for part in raw.split(','):
        part = part.strip()
        digits = part[1:] if part.startswith('-') else part
        # The length check comes first: `int()` of a thousands-digit string raises instead of answering.
        if not (
            digits.isascii() and digits.isdigit() and len(digits) <= 10
            and int(part) != 0 and INT32_MIN <= int(part) <= INT32_MAX
        ):
            raise HTTPException(status_code=400, detail=f'{name} must be comma-separated non-zero integers')
        ids.add(int(part))
    if len(ids) > MAX_FILTER_IDS:
        raise HTTPException(status_code=400, detail=f'{name} takes at most {MAX_FILTER_IDS} ids')
    return frozenset(ids)


def _one_or_group(
    one: int | None, raw_list: str | list[int] | None, one_name: str, list_name: str
) -> tuple[int | None, frozenset[int] | None]:
    """A filter sent as a scalar or as a list: `(id, None)` for no or one choice, `(None, ids)` for two or more.

    A one-element list is the scalar, so every downstream path (administrator mode, the single-branch view,
    YClients analytics) is the one the old links already take. Sending both spellings is a 400. The list is a query
    string, or an already-typed list from a request body (no more than `MAX_FILTER_IDS` there, by the payload model).
    """
    ids = _parse_id_list(raw_list, list_name) if isinstance(raw_list, str) or raw_list is None else (
        frozenset(raw_list) or None
    )
    if ids is None:
        return one, None
    if one is not None:
        raise HTTPException(status_code=400, detail=f'{one_name} and {list_name} cannot be combined')
    if len(ids) == 1:
        return next(iter(ids)), None
    return None, ids


async def _validate_dashboard_scope(
    db: AsyncSession,
    company_id: int | None,
    staff_id: StaffSelection | None,
    compare_staff_id: int | None = None,
    allowed_company_ids: list[int] | None = None,
    selected_company_ids: frozenset[int] | None = None,
) -> None:
    """400 for an unknown branch or person, 403 for a branch outside `allowed_company_ids`.

    `selected_company_ids` are the branches a request chose as a group (already inside the principal's scope, and
    passed on as `allowed_company_ids`); `staff_id` may be a group, and then every member must exist in the scope.
    """
    if company_id is not None:
        if allowed_company_ids is not None and company_id not in allowed_company_ids:
            raise HTTPException(status_code=403, detail='Branch not allowed')
        company_exists = await db.scalar(select(Company.id).where(Company.id == company_id).limit(1))
        if company_exists is None:
            raise HTTPException(status_code=400, detail='unknown company_id')
    if selected_company_ids:
        known = await db.scalar(
            select(func.count()).select_from(Company).where(Company.id.in_(sorted(selected_company_ids)))
        )
        if known != len(selected_company_ids):
            raise HTTPException(status_code=400, detail='unknown company_id')

    for field_name, candidate_staff_id in (('staff_id', staff_id), ('compare_staff_id', compare_staff_id)):
        if candidate_staff_id is None:
            continue
        group = isinstance(candidate_staff_id, frozenset)
        conditions = [Staff.id.in_(sorted(candidate_staff_id)) if group else Staff.id == candidate_staff_id]
        if company_id is not None:
            conditions.append(Staff.company_id == company_id)
        if allowed_company_ids is not None:
            conditions.append(Staff.company_id.in_(allowed_company_ids))
        if group:
            known_staff = (await db.scalars(select(Staff.id).where(*conditions))).all()
            missing = len(known_staff) != len(candidate_staff_id)
        else:
            missing = await db.scalar(select(Staff.id).where(*conditions).limit(1)) is None
        if missing:
            raise HTTPException(status_code=400, detail=f'unknown {field_name}')


def _scope_branch_ids(scope: dict[str, Any]) -> list[int] | None:
    """Branches a request's queries may read: the chosen group when there is one, otherwise the principal's own."""
    return scope['allowed_company_ids'] if scope['allowed_company_ids'] is not None else scope['branch_ids']


def _editor_scope(
    ctx: AccessContext,
    company_id: int | None,
    company_ids: str | list[int] | None,
    staff_id: int | None = None,
    staff_ids: str | list[int] | None = None,
) -> tuple[dict[str, Any], frozenset[int] | None, StaffSelection | None]:
    """Branch and staff filters of an entry editor (reviews, OPZ, Yandex Pay), as a scalar or a list.

    Unlike `_validated_widget_scope`, no personal-role clamp: an editor shows all of the caller's own rows at once
    (`_assert_manual_fact_staff_allowed` guards them). Returns the SQL scope, the chosen branch group and the staff
    selection; `scope['company_id']` is one chosen branch, `_scope_branch_ids(scope)` the branches to read.
    """
    company_id, branch_group = _one_or_group(company_id, company_ids, 'company_id', 'company_ids')
    staff_id, staff_group = _one_or_group(staff_id, staff_ids, 'staff_id', 'staff_ids')
    selected = staff_group if staff_group is not None else staff_id
    return query_scope(ctx, company_id, branch_group), branch_group, selected


async def _validated_widget_scope(
    db: AsyncSession,
    ctx: AccessContext,
    company_id: int | None,
    company_ids: str | None,
    staff_id: int | None,
    staff_ids: str | None,
) -> tuple[dict[str, Any], StaffSelection | None]:
    """Branch and staff filters of a dashboard request, as the scalar or list spelling, resolved and checked.

    Returns the SQL scope and the staff selection after the personal-role clamp: an `int` for one person,
    a `frozenset` for a group, `None` for nobody in particular.
    """
    company_id, branch_group = _one_or_group(company_id, company_ids, 'company_id', 'company_ids')
    staff_id, staff_group = _one_or_group(staff_id, staff_ids, 'staff_id', 'staff_ids')
    scope = query_scope(ctx, company_id, branch_group)
    selected_staff = effective_staff_selection(
        ctx,
        staff_group if staff_group is not None else staff_id,
        scope['company_id'],
        scope['allowed_company_ids'],
    )
    await _validate_dashboard_scope(
        db,
        scope['company_id'],
        selected_staff,
        allowed_company_ids=_scope_branch_ids(scope),
        selected_company_ids=branch_group,
    )
    return scope, selected_staff


async def _require_visibility_portal_account_id(
    db: AsyncSession, ctx: AccessContext, x_portal_account_id: int | None
) -> int:
    """Tenant of a metric-visibility route. An API key or platform admin has none of its own, so it has to name one."""
    portal_account_id = x_portal_account_id if ctx.full_access else ctx.portal_account_id
    if portal_account_id is not None and (ctx.full_access or ctx.is_platform_admin):
        # The id came from the header: an unknown one would surface as a misleading FK conflict on save.
        await require_known_portal_account(
            db, portal_account_id, status_code=400, detail='unknown X-Portal-Account-Id'
        )
    if portal_account_id is None:
        raise HTTPException(status_code=400, detail=PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL)
    return portal_account_id


@contextmanager
def _value_error_as_400() -> Iterator[None]:
    """Answer a `ValueError` the service raised for a rejected input as 400 with its message.

    Wrap the whole try/except of a route, not a part of it: handlers for narrower exceptions
    (conflicts, closed rows) must see them first, even when they subclass `ValueError`. The reason is logged: the
    response carries it to the client, but nothing else records why a save was refused.
    """
    try:
        yield
    except ValueError as exc:
        # Escaped and capped: a message may echo a key of the request body.
        logger.info('dashboard input rejected: %s: %.200r', type(exc).__name__, str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get('/branches')
async def dashboard_branches(
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    branch_ids, force_allowed = user_branch_ids(ctx)
    return {
        'success': True,
        'data': await fetch_branches(db, branch_ids, force_allowed=force_allowed),
    }


@router.get('/staff')
async def dashboard_staff(
    company_id: Int32Id | None = Query(None, description='Optional YClients company (salon) id'),
    company_ids: str | None = Query(None, description='Comma-separated company ids'),
    start_date: date | None = Query(None),
    end_date: date | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    # The dates are optional so that callers which only administer staff keep the whole
    # scope; the dashboard filters pass them and get the branches that period can report on.
    start, end = (None, None) if start_date is None or end_date is None else _parse_range(start_date, end_date)
    company_id, branch_group = _one_or_group(company_id, company_ids, 'company_id', 'company_ids')
    scope = query_scope(ctx, company_id, branch_group)
    # A personal role (barber) lists only its own rows (403 when it has none): colleagues are not its to read.
    staff = await fetch_staff(
        db,
        scope['company_id'],
        allowed_company_ids=_scope_branch_ids(scope),
        force_allowed=scope['force_allowed'],
        start=start,
        end=end,
        staff_id=effective_staff_selection(ctx, None, scope['company_id'], scope['allowed_company_ids']),
    )
    # The selectors never read the YClients user id; the plan editor gets it from `fetch_staff` itself.
    items = [{key: value for key, value in row.items() if key != 'user_id'} for row in staff]
    if not ctx.full_access and ctx.role not in STAFF_VIEW_ROLES:
        # Own rows only (the clamp above): where the person works NOW, so the first view opens on the right branch.
        last_shifts = await fetch_last_shift_days(db, items)
        for item in items:
            day = last_shifts.get((int(item['company_id']), int(item['id'])))
            item['last_shift_date'] = day.isoformat() if day else None
    return {'success': True, 'data': items}


@router.get('/services')
async def dashboard_services(
    company_id: Int32Id | None = Query(None),
    q: str | None = Query(None),
    category: str | None = Query(None),
    kpi_group: str = Query('', description="'', 'unreviewed', 'none', 'extra' or a KPI group id"),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """Current branch service catalog with each service's KPI group and the groups to pick from."""
    _require_capability(ctx, 'services.manage')
    scope = query_scope(ctx, company_id)
    with _value_error_as_400():
        data = await fetch_dashboard_services(
            db,
            company_id=scope['company_id'],
            q=q,
            category=category,
            kpi_group=kpi_group,
            # The caller's branches, not the request's: the backlog counts every branch they may edit.
            allowed_company_ids=scope['branch_ids'],
        )
    return {'success': True, 'data': data}


@router.patch('/services', dependencies=[Depends(forbid_demo)])
async def dashboard_services_save(
    payload: ServiceManagementPayload,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """Atomically persist the KPI group of each changed service."""
    _require_capability(ctx, 'services.manage')
    allowed_company_ids, _ = user_branch_ids(ctx)
    with _value_error_as_400():
        try:
            data = await save_service_management(
                db,
                row_changes=[item.model_dump() for item in payload.row_changes],
                allowed_company_ids=allowed_company_ids,
                actor_user_id=ctx.user_id,
                portal_account_id=ctx.portal_account_id,
            )
        except KpiGroupsConflict as exc:
            logger.warning('service groups save refused, concurrent save: user=%s', ctx.user_id)
            raise HTTPException(status_code=409, detail=KPI_GROUPS_CONFLICT_DETAIL) from exc
    return {'success': True, 'data': data}


@router.get('/kpi-groups')
async def dashboard_kpi_groups(
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    # The Services view reads the groups to pick from; `kpi_groups.manage` requires `services.manage`.
    _require_capability(ctx, 'services.manage')
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    return {'success': True, 'data': {'groups': await list_groups(db, portal_account_id)}}


@router.post('/kpi-groups', dependencies=[Depends(forbid_demo)])
async def dashboard_kpi_group_create(
    payload: KpiGroupCreatePayload,
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_capability(ctx, 'kpi_groups.manage', detail='Not allowed to manage KPI groups')
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    with _value_error_as_400():
        try:
            group = await create_group(
                db,
                portal_account_id=portal_account_id,
                actor_user_id=ctx.user_id,
                title=payload.title,
                counts_as_extra=payload.counts_as_extra,
            )
        except KpiGroupsConflict as exc:
            logger.warning('kpi group create refused, concurrent write: user=%s', ctx.user_id)
            raise HTTPException(status_code=409, detail=KPI_GROUPS_CONFLICT_DETAIL) from exc
    return {'success': True, 'data': {'group': group}}


@router.patch('/kpi-groups', dependencies=[Depends(forbid_demo)])
async def dashboard_kpi_groups_save(
    payload: KpiGroupsPayload,
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_capability(ctx, 'kpi_groups.manage', detail='Not allowed to manage KPI groups')
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    with _value_error_as_400():
        try:
            groups = await update_groups(
                db,
                portal_account_id=portal_account_id,
                actor_user_id=ctx.user_id,
                changes=[item.model_dump(exclude_unset=True) for item in payload.changes],
            )
        except KpiGroupNotFound as exc:
            raise HTTPException(status_code=404, detail=KPI_GROUP_NOT_FOUND_DETAIL) from exc
        except KpiGroupsConflict as exc:
            logger.warning('kpi groups save refused, concurrent write: user=%s', ctx.user_id)
            raise HTTPException(status_code=409, detail=KPI_GROUPS_CONFLICT_DETAIL) from exc
    return {'success': True, 'data': {'groups': groups}}


async def _client_branches(
    db: AsyncSession, ctx: AccessContext, company_id: int | None, company_ids: str | None
) -> list[int] | None:
    """Branches whose clients a client-status route reads: the chosen ones, else all the caller may open.

    `None` is the API key with no branch named: every network, each on its own.
    """
    _require_capability(ctx, CLIENT_LISTS_CAPABILITY, detail=CLIENT_LISTS_DENIED_DETAIL)
    company_id, branch_group = _one_or_group(company_id, company_ids, 'company_id', 'company_ids')
    scope = query_scope(ctx, company_id, branch_group)
    await _validate_dashboard_scope(
        db,
        scope['company_id'],
        None,
        allowed_company_ids=_scope_branch_ids(scope),
        selected_company_ids=branch_group,
    )
    return [scope['company_id']] if scope['company_id'] is not None else _scope_branch_ids(scope)


@router.get('/clients/statuses')
async def dashboard_client_statuses(
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None, description='Comma-separated company ids'),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """How many clients hold each status today. Numbers only: no names, no phones.

    Whoever may turn the «каждый пятый без звонка» switch of the network also gets its state (`holdout`); the page
    draws the switch by that key, so everybody else has neither the key nor the switch.
    """
    branches = await _client_branches(db, ctx, company_id, company_ids)
    data = await fetch_client_status_counters(db, branches)
    # The API key names no network on this route; the demo login cannot switch.
    if ctx.role in CREDENTIAL_ADMIN_ROLES and ctx.portal_account_id is not None and not ctx.is_demo:
        data['holdout'] = await fetch_call_holdout(db, ctx.portal_account_id)
    return {'success': True, 'data': data}


@router.get('/clients/list')
async def dashboard_client_list(
    status: ClientListStatus = Query(...),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None, description='Comma-separated company ids'),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """Names and phones of the clients holding a status: the one route that hands out personal data."""
    branches = await _client_branches(db, ctx, company_id, company_ids)
    data = await fetch_client_status_list(db, branches, status, viewer_user_id=ctx.user_id)
    if not ctx.is_demo:
        # Written before the answer leaves: a list nobody can be shown to have opened is not served. The demo
        # tenant holds invented people, and its shared login would only fill the journal.
        await log_portal_audit(
            db,
            actor_user_id=ctx.user_id,
            portal_account_id=ctx.portal_account_id,
            action='client_list.viewed',
            target_type='client_status',
            target_id=status,
            metadata={'company_ids': branches, 'rows': len(data['rows']), 'total': data['total']},
        )
        await db.commit()
    return {'success': True, 'data': data}


@router.post('/clients/calls', dependencies=[Depends(forbid_demo)])
async def dashboard_client_call_mark(
    payload: ClientCallPayload,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """Record how a call to a client of the lists went. Whoever may open the lists may mark, in their own branches."""
    branches = await _client_branches(db, ctx, None, None)
    with _value_error_as_400():
        try:
            call = await record_call_mark(
                db,
                branches,
                client_id=payload.client_id,
                outcome=payload.outcome,
                callback_day=payload.callback_day,
                actor_user_id=ctx.user_id,
            )
        except ClientNotListed as exc:
            raise HTTPException(status_code=404, detail=CLIENT_NOT_LISTED_DETAIL) from exc
    return {'success': True, 'data': {'call': call}}


@router.delete('/clients/calls/{mark_id}', dependencies=[Depends(forbid_demo)])
async def dashboard_client_call_cancel(
    mark_id: Int32Id,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """Take back a call mark made by mistake: its author, on the day it was made."""
    branches = await _client_branches(db, ctx, None, None)
    try:
        call = await cancel_call_mark(db, branches, mark_id=mark_id, actor_user_id=ctx.user_id)
    except CallMarkNotFound as exc:
        raise HTTPException(status_code=404, detail=CALL_MARK_NOT_FOUND_DETAIL) from exc
    except CallCancelDenied as exc:
        raise HTTPException(status_code=403, detail=CALL_CANCEL_DENIED_DETAIL) from exc
    return {'success': True, 'data': {'call': call}}


@router.put('/clients/holdout', dependencies=[Depends(forbid_demo)])
async def dashboard_client_call_holdout_switch(
    payload: ClientCallHoldoutPayload,
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """Turn the «каждый пятый без звонка» switch of a network: its owner, or a platform admin naming the network."""
    _require_visibility_admin(ctx, 'switch the call holdout')
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    holdout = await switch_call_holdout(db, portal_account_id, enabled=payload.enabled, actor_user_id=ctx.user_id)
    return {'success': True, 'data': {'holdout': holdout}}


@router.get('/reports')
async def dashboard_reports(
    ctx: AccessContext = Depends(get_dashboard_access),
):
    """Report catalog for the product reports SPA, narrowed to what the role may open."""
    return {'success': True, 'data': fetch_report_registry(ctx)}


@router.get('/reports/data')
async def dashboard_report_data(
    report_id: str = Query(...),
    start_date: date = Query(...),
    end_date: date = Query(...),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None, description='Comma-separated company ids'),
    staff_id: Int32Id | None = Query(None),
    staff_ids: str | None = Query(None, description='Comma-separated staff ids'),
    granularity: str = Query('day', description='day, week or month'),
    compare_start_date: date | None = Query(None),
    compare_end_date: date | None = Query(None),
    compare_staff_id: Int32Id | None = Query(None),
    compare_previous: bool = Query(
        False, description='Compare with the Overview baseline of the period; an explicit compare window wins'
    ),
    period_preset: PeriodPreset = None,
    staff_position_ids: str | None = Query(None, description='Comma-separated barber level position ids'),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    start, end = _parse_range(start_date, end_date)
    position_ids = _parse_id_list(staff_position_ids, 'staff_position_ids')
    # A malformed list is a 400 before the report is even looked up; the shared resolver below parses them again.
    one_company, branch_group = _one_or_group(company_id, company_ids, 'company_id', 'company_ids')
    one_staff, staff_group = _one_or_group(staff_id, staff_ids, 'staff_id', 'staff_ids')
    # Every gate speaks about the canonical report: a retired id must not dodge the check
    # of the report it now resolves to, nor inherit the one it used to have.
    canonical_id = resolve_report_id(report_id)
    if canonical_id is None:
        raise HTTPException(status_code=400, detail='unknown report_id')
    # The same rule that narrows the catalog: a direct URL (a bookmark) must not reach what the card hides.
    denied = report_access_denied(ctx, canonical_id)
    if denied is not None:
        raise HTTPException(status_code=denied[0], detail=denied[1])
    if granularity not in REPORT_GRANULARITIES:
        raise HTTPException(status_code=400, detail='granularity must be one of day, week, month')
    if canonical_id == REPORT_USAGE_ID:
        # Tenant-wide analytics: no branch scope to resolve, and the registry builder cannot run it.
        return {
            'success': True,
            'data': await fetch_report_usage(db, require_tenant_context(ctx), start, end, granularity),
        }
    # What the client asked for, noted before the clamps below rewrite it.
    requested_staff_filter = one_staff is not None or staff_group is not None
    compare_requested = bool(
        compare_start_date or compare_end_date or compare_staff_id is not None or compare_previous
    )
    scope, selected_staff = await _validated_widget_scope(db, ctx, company_id, company_ids, staff_id, staff_ids)
    if compare_staff_id is not None:
        # Clamping an absent value would turn "no staff comparison" into a comparison with oneself.
        compare_staff_id = effective_staff_selection(
            ctx, compare_staff_id, scope['company_id'], scope['allowed_company_ids']
        )
        await _validate_dashboard_scope(
            db, scope['company_id'], None, compare_staff_id, allowed_company_ids=_scope_branch_ids(scope)
        )
    if (compare_start_date is None) ^ (compare_end_date is None):
        raise HTTPException(status_code=400, detail='compare_start_date and compare_end_date must be passed together')
    if compare_start_date is not None and compare_end_date is not None:
        _assert_supported_dates(('compare_start_date', 'compare_end_date'), compare_start_date, compare_end_date)
    with track_report_usage(
        ctx,
        is_demo=ctx.is_demo,
        report_id=canonical_id,
        requested_report_id=report_id,
        start=start,
        end=end,
        granularity=granularity,
        period_preset=period_preset,
        compare_used=compare_requested,
        staff_filter=requested_staff_filter,
        company_filter=one_company is not None or branch_group is not None,
    ) as usage:
        try:
            data = await fetch_report_data(
                db,
                report_id,
                start,
                end,
                scope['company_id'],
                selected_staff,
                granularity,
                compare_start_date,
                compare_end_date,
                compare_staff_id,
                allowed_company_ids=scope['allowed_company_ids'],
                period_preset=period_preset,
                compare_previous=compare_previous,
                staff_position_ids=position_ids,
            )
        except ReportInputError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ReportCalculationError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    'code': 'report_calculation_failed',
                    'message': 'Не удалось рассчитать рейтинги за выбранный период.',
                    'retryable': True,
                },
            ) from exc
        usage.source_status = data.get('source_status')
    if canonical_id == 'staff_leaderboard':
        data = hide_staff_leaderboard_financials(data, hidden_money_codes(ctx))
    return {'success': True, 'data': data}


async def _tenant_sync_health(
    db: AsyncSession, portal_account_id: int, company_ids: list[int] | None,
) -> dict[str, Any] | None:
    """The tenant's own sync freshness, or None when it has no credentials to sync with.

    The global run status says nothing about one tenant: a run that skipped a tenant whose
    credentials broke still ends `success`. Freshness is therefore the oldest per-branch
    checkpoint (written only when that branch's records, payments, goods and comments all
    loaded), and `failed` is the credential's own `needs_reauth` flag, which auth and decrypt
    failures set and the next successful auth clears.
    """
    credentials = (await db.execute(
        select(YClientsCredential.id, YClientsCredential.needs_reauth).where(
            YClientsCredential.portal_account_id == portal_account_id,
            YClientsCredential.is_active.is_(True),
        )
    )).all()
    if not credentials:
        return None
    linked = set((await db.execute(
        select(YClientsCredentialCompany.company_id).where(
            YClientsCredentialCompany.credential_id.in_([row.id for row in credentials])
        )
    )).scalars().all())
    if company_ids is not None:
        linked &= set(company_ids)
    keys = [transactional_state_key(company_id) for company_id in sorted(linked)]
    checkpoints = {}
    if keys:
        checkpoints = dict((await db.execute(
            select(SyncState.key, SyncState.updated_at).where(SyncState.key.in_(keys))
        )).all())
    # A branch that never completed a pass has no checkpoint, and the tenant is only as fresh as it.
    stamps = [checkpoints.get(key) for key in keys]
    fresh_at = min(stamps) if stamps and all(stamps) else None
    return {
        'last_successful_sync_at': serialize_dt(fresh_at),
        'failed': any(row.needs_reauth for row in credentials),
    }


@router.get('/widget/sync_status')
async def dashboard_widget_sync_status(
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    portal_account_id = require_tenant_context(ctx, allow_full_access=True)
    sync_payload = await asyncio.to_thread(get_sync_status)
    # The run is global, so tenants get only what the header line needs: no log path, run
    # message (raw exception text), initiator or job queue. /sync/status keeps the full payload.
    last_run = sync_payload.get('last_run')
    sync = {
        'running': sync_payload['running'],
        'last_successful_sync_at': sync_payload.get('last_successful_sync_at'),
        'last_run': {'status': last_run['status'], 'finished_at': last_run['finished_at']} if last_run else None,
        'tenant_sync_failed': False,
    }
    health = await _tenant_sync_health(db, portal_account_id, ctx.company_ids) if portal_account_id else None
    if health is not None:
        # The global timestamp and run would read as this tenant's even when it was skipped; a
        # null last_run also keeps the page from falling back to the global run's finish time.
        sync.update(
            last_successful_sync_at=health['last_successful_sync_at'],
            last_run=None,
            tenant_sync_failed=health['failed'],
        )
    return {'success': True, 'data': {'sync': sync}}


@router.get('/widget/plan_fact')
async def dashboard_widget_plan_fact(
    start_date: date = Query(...),
    end_date: date = Query(...),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None, description='Comma-separated company ids'),
    staff_id: Int32Id | None = Query(None),
    staff_ids: str | None = Query(None, description='Comma-separated staff ids'),
    staff_position_ids: str | None = Query(None, description='Comma-separated barber level position ids'),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    start, end = _parse_range(start_date, end_date)
    position_ids = _parse_id_list(staff_position_ids, 'staff_position_ids')
    scope, selected_staff = await _validated_widget_scope(db, ctx, company_id, company_ids, staff_id, staff_ids)
    _, force_allowed = user_branch_ids(ctx)
    plan_fact = await fetch_plan_fact(
        db,
        start,
        end,
        scope['company_id'],
        selected_staff,
        allowed_company_ids=_scope_branch_ids(scope),
        force_allowed=force_allowed,
        # The staff clamp left a personal role its own rows only: whole-branch totals are not its to read.
        include_branch_row=ctx.full_access or ctx.role in STAFF_VIEW_ROLES,
        staff_position_ids=position_ids,
    )
    hidden = hidden_money_codes(ctx)
    if hidden:
        plan_fact = hide_plan_fact_financials(plan_fact, hidden)
    return {
        'success': True,
        'data': plan_fact,
    }


@router.get('/plan/settings')
async def dashboard_plan_settings(
    month: str = Query(..., description='Plan settings month in YYYY-MM format'),
    copy_from: str | None = Query(None, description='Optional source month in YYYY-MM format'),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_capability(ctx, 'plan.settings')
    require_financial_access(ctx)
    branch_ids, force_allowed = user_branch_ids(ctx)
    with _value_error_as_400():
        data = await fetch_plan_settings(
            db,
            month,
            copy_from,
            allowed_company_ids=branch_ids,
            force_allowed=force_allowed,
        )
    return {'success': True, 'data': data}


@router.post('/plan/settings', dependencies=[Depends(forbid_demo)])
async def dashboard_plan_settings_save(
    payload: PlanSettingsPayload,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_capability(ctx, 'plan.settings')
    require_financial_access(ctx)
    branch_ids, force_allowed = user_branch_ids(ctx)
    with _value_error_as_400():
        try:
            data = await save_plan_settings(
                db,
                payload.month,
                [item.model_dump() for item in payload.branches],
                [item.model_dump() for item in payload.staff],
                allowed_company_ids=branch_ids,
                force_allowed=force_allowed,
                replace_existing_plan=payload.copy_from is not None,
                actor_user_id=ctx.user_id,
                portal_account_id=ctx.portal_account_id,
            )
        except PlanSettingsConflict as exc:
            logger.warning('plan settings save refused, concurrent save: month=%s user=%s', payload.month, ctx.user_id)
            raise HTTPException(status_code=409, detail=PLAN_SETTINGS_CONFLICT_DETAIL) from exc
    return {'success': True, 'data': data}


async def _manual_fact_get(
    db: AsyncSession,
    ctx: AccessContext,
    fetch_fn: Callable[..., Any],
    day: str,
    company_id: int | None,
    company_ids: str | None,
    staff_id: int | None,
    staff_ids: str | None,
) -> dict[str, Any]:
    """Shared read path for the reviews / additional-OPZ editors — only `fetch_fn` differs.

    Scope is checked against the database (`_validate_dashboard_scope`) because the editor
    must be able to say "unknown branch" before anyone types a value, unlike the save path
    below, which validates rows against the staff/company keys it already owns.
    """
    staff_keys = _require_manual_fact_access(ctx)
    scope, branch_group, staff = _editor_scope(ctx, company_id, company_ids, staff_id, staff_ids)
    _assert_manual_fact_staff_allowed(staff_keys, staff)
    await _validate_dashboard_scope(
        db,
        scope['company_id'],
        staff,
        allowed_company_ids=_scope_branch_ids(scope),
        selected_company_ids=branch_group,
    )
    with _value_error_as_400():
        data = await fetch_fn(
            db,
            day,
            scope['company_id'],
            staff,
            allowed_company_ids=_scope_branch_ids(scope),
            force_allowed=scope['force_allowed'],
            allowed_staff_keys=staff_keys,
            portal_account_id=ctx.portal_account_id,
        )
    return {'success': True, 'data': data}


async def _manual_fact_post(
    db: AsyncSession,
    ctx: AccessContext,
    metric_code: str,
    payload: ManualFactsPayload,
) -> dict[str, Any]:
    """Shared write path for the reviews / additional-OPZ editors — only `metric_code` differs.

    Deliberately does not call `_validate_dashboard_scope`, unlike `_manual_fact_get` above:
    `save_manual_facts` rejects any row whose (company_id, staff_id) is not a currently open one via
    `ManualFactRowNotOpen`, so an unknown company or staff id is already refused downstream.
    """
    day = payload.day
    staff_keys = _require_manual_fact_access(ctx)
    scope, _, staff = _editor_scope(ctx, payload.company_id, payload.company_ids, payload.staff_id, payload.staff_ids)
    _assert_manual_fact_staff_allowed(staff_keys, staff)
    _assert_manual_fact_rows_allowed(staff_keys, payload.items)
    with _value_error_as_400():
        try:
            data = await save_manual_facts(
                db,
                day,
                metric_code,
                scope['company_id'],
                staff,
                [item.model_dump() for item in payload.items],
                allowed_company_ids=_scope_branch_ids(scope),
                force_allowed=scope['force_allowed'],
                allowed_staff_keys=staff_keys,
                actor_user_id=ctx.user_id,
                portal_account_id=ctx.portal_account_id,
            )
        except ManualFactConflict as exc:
            logger.info('manual fact save refused, stale value: day=%s user=%s', day, ctx.user_id)
            raise HTTPException(status_code=409, detail=MANUAL_FACT_CONFLICT_DETAIL) from exc
        except ManualFactRowNotOpen as exc:
            # The reason names staff and branch ids, and the SPA prints `detail` verbatim —
            # the editors are open to rank-and-file staff now, so it belongs in the log.
            logger.info('manual fact row not open for entry: %s', exc)
            raise HTTPException(status_code=400, detail=MANUAL_FACT_ROW_CLOSED_DETAIL) from exc
    return {'success': True, 'data': data}


@router.get('/plan/reviews_fact')
async def dashboard_plan_reviews_fact(
    day: str = Query(..., description='Reviews fact day in YYYY-MM-DD format'),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None),
    staff_id: Int32Id | None = Query(None),
    staff_ids: str | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    return await _manual_fact_get(
        db, ctx, fetch_manual_review_facts, day, company_id, company_ids, staff_id, staff_ids
    )


@router.post('/plan/reviews_fact', dependencies=[Depends(forbid_demo)])
async def dashboard_plan_reviews_fact_save(
    payload: ManualFactsPayload,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    return await _manual_fact_post(db, ctx, REVIEWS_QTY_CODE, payload)


@router.get('/plan/opz_fact')
async def dashboard_plan_opz_fact(
    day: str = Query(..., description='Additional OPZ day in YYYY-MM-DD format'),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None),
    staff_id: Int32Id | None = Query(None),
    staff_ids: str | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    return await _manual_fact_get(
        db, ctx, fetch_manual_opz_facts, day, company_id, company_ids, staff_id, staff_ids
    )


@router.post('/plan/opz_fact', dependencies=[Depends(forbid_demo)])
async def dashboard_plan_opz_fact_save(
    payload: ManualFactsPayload,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    return await _manual_fact_post(db, ctx, OPZ_QTY_CODE, payload)


async def _yandex_pay_editor(
    db: AsyncSession,
    ctx: AccessContext,
    month: str,
    scope: dict[str, Any],
) -> dict[str, Any]:
    with _value_error_as_400():
        data = await fetch_yandex_pay_editor(
            db,
            month,
            scope['company_id'],
            allowed_company_ids=_scope_branch_ids(scope),
            force_allowed=scope['force_allowed'],
            portal_account_id=ctx.portal_account_id,
        )
    return {'success': True, 'data': data}


@router.get('/payments/yandex_pay')
async def dashboard_yandex_pay(
    month: str = Query(..., description='Month in YYYY-MM format'),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_branch_payments_access(ctx)
    scope, branch_group, _ = _editor_scope(ctx, company_id, company_ids)
    await _validate_dashboard_scope(
        db,
        scope['company_id'],
        None,
        allowed_company_ids=_scope_branch_ids(scope),
        selected_company_ids=branch_group,
    )
    return await _yandex_pay_editor(db, ctx, month, scope)


@router.post('/payments/yandex_pay', dependencies=[Depends(forbid_demo)])
async def dashboard_yandex_pay_save(
    payload: YandexPayPayload,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_branch_payments_access(ctx)
    scope, _, _ = _editor_scope(ctx, payload.company_id, payload.company_ids)
    _assert_payment_rows_in_scope(ctx, payload.items)
    with _value_error_as_400():
        try:
            await save_yandex_pay(
                db,
                payload.month,
                scope['company_id'],
                [item.model_dump() for item in payload.items],
                allowed_company_ids=_scope_branch_ids(scope),
                force_allowed=scope['force_allowed'],
                actor_user_id=ctx.user_id,
                portal_account_id=ctx.portal_account_id,
            )
        except ManualPaymentConflict as exc:
            logger.info('yandex pay save refused, stale value: month=%s user=%s', payload.month, ctx.user_id)
            raise HTTPException(status_code=409, detail=CONFLICT_DETAIL) from exc
        except PaymentRowNotOpen as exc:
            logger.info('yandex pay row not open for entry: %s', exc)
            raise HTTPException(status_code=400, detail=PAYMENT_ROW_CLOSED_DETAIL) from exc
    return await _yandex_pay_editor(db, ctx, payload.month, scope)


async def _yandex_pay_daily_editor(
    db: AsyncSession,
    ctx: AccessContext,
    staff_keys: frozenset[tuple[int, int]] | None,
    day: str,
    scope: dict[str, Any],
    staff: StaffSelection | None,
) -> dict[str, Any]:
    with _value_error_as_400():
        data = await fetch_yandex_pay_daily_editor(
            db,
            day,
            scope['company_id'],
            staff,
            allowed_company_ids=_scope_branch_ids(scope),
            force_allowed=scope['force_allowed'],
            allowed_staff_keys=staff_keys,
            money_visible=can_view_yandex_pay(ctx),
            portal_account_id=ctx.portal_account_id,
        )
    return {'success': True, 'data': data}


@router.get('/payments/yandex_pay_daily')
async def dashboard_yandex_pay_daily(
    day: str = Query(..., description='Day in YYYY-MM-DD format'),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None),
    staff_id: Int32Id | None = Query(None),
    staff_ids: str | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    staff_keys = _require_yandex_pay_daily_access(ctx)
    scope, branch_group, staff = _editor_scope(ctx, company_id, company_ids, staff_id, staff_ids)
    _assert_manual_fact_staff_allowed(staff_keys, staff)
    await _validate_dashboard_scope(
        db,
        scope['company_id'],
        staff,
        allowed_company_ids=_scope_branch_ids(scope),
        selected_company_ids=branch_group,
    )
    return await _yandex_pay_daily_editor(db, ctx, staff_keys, day, scope, staff)


@router.post('/payments/yandex_pay_daily', dependencies=[Depends(forbid_demo)])
async def dashboard_yandex_pay_daily_save(
    payload: YandexPayDailyPayload,
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    staff_keys = _require_yandex_pay_daily_access(ctx)
    scope, _, staff = _editor_scope(ctx, payload.company_id, payload.company_ids, payload.staff_id, payload.staff_ids)
    _assert_manual_fact_staff_allowed(staff_keys, staff)
    _assert_manual_fact_rows_allowed(staff_keys, payload.items)
    _assert_payment_rows_in_scope(ctx, payload.items)
    with _value_error_as_400():
        try:
            await save_yandex_pay_daily(
                db,
                payload.day,
                scope['company_id'],
                staff,
                [item.model_dump() for item in payload.items],
                allowed_company_ids=_scope_branch_ids(scope),
                force_allowed=scope['force_allowed'],
                allowed_staff_keys=staff_keys,
                actor_user_id=ctx.user_id,
                portal_account_id=ctx.portal_account_id,
            )
        except ManualPaymentConflict as exc:
            logger.info('yandex pay daily save refused, stale value: day=%s user=%s', payload.day, ctx.user_id)
            raise HTTPException(status_code=409, detail=CONFLICT_DETAIL) from exc
        except PaymentRowNotOpen as exc:
            logger.info('yandex pay daily row not open for entry: %s', exc)
            raise HTTPException(status_code=400, detail=PAYMENT_ROW_CLOSED_DETAIL) from exc
    return await _yandex_pay_daily_editor(db, ctx, staff_keys, payload.day, scope, staff)


def _require_visibility_admin(ctx: AccessContext, action: str = 'configure metric visibility') -> None:
    if not (ctx.full_access or ctx.role in CREDENTIAL_ADMIN_ROLES):
        raise HTTPException(status_code=403, detail=f'Not allowed to {action}')


@router.get('/metric-visibility')
async def dashboard_metric_visibility(
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_visibility_admin(ctx)
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    rows = (
        await db.execute(
            select(PortalMetricVisibility).where(PortalMetricVisibility.portal_account_id == portal_account_id)
        )
    ).scalars().all()
    stored = {row.role: row.visible_codes for row in rows}
    overrides = {row.role: row.capability_overrides for row in rows}
    roles = {role: sorted(stored_money_codes(stored.get(role), role)) for role in CONFIGURABLE_MONEY_ROLES}
    return {
        'success': True,
        'data': {
            'money_metrics': [{'code': m['code'], 'label': m['label']} for m in MONEY_METRICS],
            'roles': roles,
            'defaults': {role: sorted(default_money_codes_for_role(role)) for role in CONFIGURABLE_MONEY_ROLES},
            'capability_sections': [{'code': code, 'label': label} for code, label in CAPABILITY_SECTIONS],
            'capabilities': [
                {
                    'code': capability.code,
                    'label': capability.label,
                    'section': capability.section,
                    'roles': list(capability.configurable_roles),
                    'requires': list(capability.requires),
                    'requires_money': list(capability.requires_money),
                }
                for capability in CAPABILITIES
            ],
            # What the owner ticked, not what survives the dependencies: the editor shows the switches as saved.
            'role_capabilities': {
                role: stored_capability_map(role, overrides.get(role)) for role in CONFIGURABLE_MONEY_ROLES
            },
        },
    }


@router.put('/metric-visibility', dependencies=[Depends(forbid_demo)])
async def dashboard_metric_visibility_save(
    payload: MetricVisibilityPayload,
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_visibility_admin(ctx)
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    if payload.role not in CONFIGURABLE_MONEY_ROLES:
        raise HTTPException(status_code=400, detail='Role visibility is not configurable')
    unknown = sorted(set(payload.visible_codes) - ALL_MONEY_CODES)
    if unknown:
        raise HTTPException(status_code=400, detail=f'Unknown money metric codes: {unknown}')
    visible_codes = sorted({code for code in payload.visible_codes if code in ALL_MONEY_CODES})
    capabilities = payload.capabilities
    if capabilities is not None:
        unknown_capabilities = sorted(set(capabilities) - ALL_CAPABILITY_CODES)
        if unknown_capabilities:
            raise HTTPException(status_code=400, detail=f'Unknown capability codes: {unknown_capabilities}')
        not_configurable = sorted(set(capabilities) - set(default_capability_map(payload.role)))
        if not_configurable:
            raise HTTPException(
                status_code=400, detail=f'Capabilities are not configurable for this role: {not_configurable}'
            )

    row = (
        await db.execute(
            select(PortalMetricVisibility).where(
                PortalMetricVisibility.portal_account_id == portal_account_id,
                PortalMetricVisibility.role == payload.role,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = PortalMetricVisibility(
            portal_account_id=portal_account_id,
            role=payload.role,
            visible_codes=visible_codes,
            capability_overrides=capabilities,
            updated_at=utcnow(),
        )
        db.add(row)
    else:
        row.visible_codes = visible_codes
        if capabilities is not None:
            row.capability_overrides = capabilities
        row.updated_at = utcnow()
    stored_capabilities = row.capability_overrides
    await log_portal_audit(
        db,
        actor_user_id=ctx.user_id,
        portal_account_id=portal_account_id,
        action='metric_visibility.updated',
        target_type='role',
        target_id=payload.role,
        metadata={'visible_codes': visible_codes} | ({} if capabilities is None else {'capabilities': capabilities}),
    )
    try:
        await db.commit()
    except IntegrityError:
        # Two first saves of the same (tenant, role) both saw no row; the second one hits the unique index.
        await db.rollback()
        raise HTTPException(status_code=409, detail=METRIC_VISIBILITY_CONFLICT_DETAIL) from None
    return {
        'success': True,
        'data': {'role': payload.role, 'visible_codes': visible_codes, 'capabilities': stored_capabilities},
    }


@router.get('/branch-order')
async def dashboard_branch_order(
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_visibility_admin(ctx, 'configure the branch order')
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    return {'success': True, 'data': await fetch_tenant_branch_order(db, portal_account_id)}


@router.put('/branch-order', dependencies=[Depends(forbid_demo)])
async def dashboard_branch_order_save(
    payload: BranchOrderPayload,
    x_portal_account_id: Int32Id | None = Header(default=None),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    _require_visibility_admin(ctx, 'configure the branch order')
    portal_account_id = await _require_visibility_portal_account_id(db, ctx, x_portal_account_id)
    with _value_error_as_400():
        company_ids = await save_branch_order(db, portal_account_id, payload.company_ids)
        await log_portal_audit(
            db,
            actor_user_id=ctx.user_id,
            portal_account_id=portal_account_id,
            action='branch_order.updated',
            target_type='portal_account',
            target_id=str(portal_account_id),
            metadata={'company_ids': company_ids},
        )
        await db.commit()
    return {'success': True, 'data': await fetch_tenant_branch_order(db, portal_account_id)}


@router.get('/bundle')
async def dashboard_bundle(
    start_date: date = Query(...),
    end_date: date = Query(...),
    company_id: Int32Id | None = Query(None),
    company_ids: str | None = Query(None, description='Comma-separated company ids'),
    staff_id: Int32Id | None = Query(None),
    staff_ids: str | None = Query(None, description='Comma-separated staff ids'),
    period_preset: PeriodPreset = None,
    staff_position_ids: str | None = Query(None, description='Comma-separated barber level position ids'),
    db: AsyncSession = Depends(get_async_db),
    ctx: AccessContext = Depends(get_dashboard_access),
):
    start, end = _parse_range(start_date, end_date)
    position_ids = _parse_id_list(staff_position_ids, 'staff_position_ids')
    scope, staff_id = await _validated_widget_scope(db, ctx, company_id, company_ids, staff_id, staff_ids)
    factual_at = dashboard_filters.factual_now()
    level_filter = None
    if position_ids is not None and staff_id is None:
        # The selected barbers stand in for the staff filter as a group, the same people in every window. A selected
        # (or clamped) person wins and the level is ignored, as in Plan/fact. An empty group stays a group: it
        # matches nobody instead of falling back to the whole branch.
        group, titles = await staff_ids_for_levels(
            db, end, scope['company_id'], scope['allowed_company_ids'], position_ids
        )
        # `staff_count` counts the people the numbers are about: members still working or with a completed visit.
        staff_count = await level_group_staff_count(
            db, group, start, end, scope['company_id'], scope['allowed_company_ids'], factual_at
        )
        level_filter = {
            'position_ids': sorted(position_ids),
            'titles': titles,
            'staff_count': staff_count,
            'includes_administrators': level_titles_include_administrators(titles),
        }
        staff_id = group
    summary = await fetch_summary(
        db,
        start,
        end,
        scope['company_id'],
        staff_id,
        allowed_company_ids=scope['allowed_company_ids'],
        factual_at=factual_at,
        period_preset=period_preset,
    )
    if level_filter is not None:
        summary['level_filter'] = level_filter
    elif isinstance(staff_id, frozenset):
        summary['staff_filter'] = staff_filter_echo(staff_id)
    hidden = hidden_money_codes(ctx)
    can_see_financials = can_view_financials(ctx)
    daily = await fetch_revenue_daily(
        db,
        start,
        end,
        scope['company_id'],
        staff_id,
        allowed_company_ids=scope['allowed_company_ids'],
        include_financials=can_see_financials,
        factual_at=factual_at,
        administrator_attribution=True,
    )
    if not can_see_financials:
        return {
            'success': True,
            'data': {
                'source_status': summary.get('source_status', 'ready'),
                'missing_sources': summary.get('missing_sources', []),
                'summary': hide_summary_financials(summary, hidden),
                'revenue_daily': daily,
                'top_services': [],
                'extra_services': [],
                'financials_hidden': True,
            },
        }
    if hidden:
        summary = hide_summary_financials(summary, hidden)
    services = await fetch_top_services(
        db,
        start,
        end,
        scope['company_id'],
        10,
        staff_id,
        allowed_company_ids=scope['allowed_company_ids'],
        factual_at=factual_at,
        use_administrator_schedule=True,
    )
    # An administrator's Overview hides the extras table, so the second services query is not worth running.
    extra_services = []
    if summary['service_attribution']['mode'] != 'administrator_schedule':
        extra_services = await fetch_top_services(
            db,
            start,
            end,
            scope['company_id'],
            None,
            staff_id,
            allowed_company_ids=scope['allowed_company_ids'],
            factual_at=factual_at,
            use_administrator_schedule=True,
            only_extra=True,
        )
    return {
        'success': True,
        'data': {
            'source_status': summary.get('source_status', 'ready'),
            'missing_sources': summary.get('missing_sources', []),
            'summary': summary,
            'revenue_daily': daily,
            'top_services': services,
            'extra_services': extra_services,
        },
    }
