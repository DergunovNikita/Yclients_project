"""Access scope resolution for branch-scoped dashboard queries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from auth_hierarchy import PLATFORM_ADMIN_ROLE, TENANT_OWNER_ROLE
from models import PortalAccount
from plan_config import ALL_MONEY_CODES, PAYLOAD_MONEY_CODES, default_money_codes_for_role
from role_capabilities import ALL_CAPABILITY_CODES, effective_capabilities

# Roles scoped to a whole branch rather than to one staff row. The complement is what
# `AccessContext.staff_id` / `staff_keys` are resolved for, so this decides the manual-fact
# editors (who may enter which rows), the branch payments and the branch totals of Plan/fact.
BRANCH_SCOPE_ROLES = (PLATFORM_ADMIN_ROLE, TENANT_OWNER_ROLE, 'branch_admin', 'manager')

# Roles that are not clamped to their own staff row when reading the dashboard: the branch roles
# and the administrator, who reads every colleague of their branches (money stays per metric).
# `barber` is the only personal role left. This is read-only visibility; writing manual facts
# is still decided by `BRANCH_SCOPE_ROLES` / `manual_fact_staff_keys`.
STAFF_VIEW_ROLES = (*BRANCH_SCOPE_ROLES, 'admin')


@dataclass(frozen=True)
class AccessContext:
    """Resolved access for the current request."""

    user_id: int | None
    role: str | None
    portal_account_id: int | None
    staff_id: int | None
    is_platform_admin: bool
    full_access: bool
    company_ids: list[int] | None  # None = all branches (the API key only: `from_user` turns None into []); [] = none
    money_metrics: frozenset[str] = ALL_MONEY_CODES  # visible money metric codes
    staff_keys: tuple[tuple[int, int], ...] = ()  # (company_id, staff_id) rows the user owns
    is_demo: bool = False  # the shared read-only demo account
    capabilities: frozenset[str] = frozenset()  # `role_capabilities` codes held; empty = fail closed

    @classmethod
    def api_key(cls) -> AccessContext:
        return cls(
            user_id=None,
            role=None,
            portal_account_id=None,
            staff_id=None,
            is_platform_admin=False,
            full_access=True,
            company_ids=None,
            money_metrics=ALL_MONEY_CODES,
            capabilities=ALL_CAPABILITY_CODES,
        )

    @classmethod
    def from_user(
        cls,
        user_id: int,
        role: str,
        portal_account_id: int | None,
        company_ids: list[int] | None,
        staff_id: int | None = None,
        money_metrics: frozenset[str] | None = None,
        staff_keys: tuple[tuple[int, int], ...] = (),
        is_demo: bool = False,
        capabilities: frozenset[str] | None = None,
    ) -> AccessContext:
        is_platform_admin = role == PLATFORM_ADMIN_ROLE
        if money_metrics is None:
            money_metrics = default_money_codes_for_role(role)
        if capabilities is None:
            capabilities = effective_capabilities(role, None, money_metrics)
        return cls(
            user_id=user_id,
            role=role,
            portal_account_id=portal_account_id,
            staff_id=staff_id,
            is_platform_admin=is_platform_admin,
            full_access=False,
            company_ids=company_ids or [],
            money_metrics=frozenset(money_metrics),
            staff_keys=tuple(staff_keys),
            is_demo=is_demo,
            capabilities=frozenset(capabilities),
        )


@dataclass(frozen=True)
class CompanyScope:
    """Normalized company filter passed into dashboard_service."""

    company_id: int | None = None
    allowed_company_ids: list[int] | None = None


def build_company_scope(
    ctx: AccessContext,
    requested_company_id: int | None,
    requested_company_ids: frozenset[int] | None = None,
) -> CompanyScope:
    """Validate requested branch(es) and return SQL scope for dashboard queries.

    `requested_company_ids` is a chosen group of two or more branches: the network path restricted to it. A
    single branch always comes as `requested_company_id`, so one chosen branch behaves exactly like the scalar.
    """
    if ctx.full_access:
        if requested_company_ids:
            return CompanyScope(allowed_company_ids=sorted(requested_company_ids))
        return CompanyScope(company_id=requested_company_id)

    allowed = ctx.company_ids or []
    if not allowed:
        raise HTTPException(status_code=403, detail='No branch access assigned')

    if requested_company_ids:
        if not requested_company_ids <= set(allowed):
            raise HTTPException(status_code=403, detail='Branch not allowed')
        return CompanyScope(allowed_company_ids=sorted(requested_company_ids))

    if requested_company_id is not None:
        if requested_company_id not in allowed:
            raise HTTPException(status_code=403, detail='Branch not allowed')
        return CompanyScope(company_id=requested_company_id)

    if len(allowed) == 1:
        return CompanyScope(company_id=allowed[0])

    return CompanyScope(allowed_company_ids=allowed)


def user_branch_ids(ctx: AccessContext) -> tuple[list[int] | None, bool]:
    """Return branch ids and whether user-scoped filtering is enforced."""
    if ctx.full_access:
        return None, False
    return ctx.company_ids or [], True


def query_scope(
    ctx: AccessContext,
    requested_company_id: int | None,
    requested_company_ids: frozenset[int] | None = None,
) -> dict[str, Any]:
    company_scope = build_company_scope(ctx, requested_company_id, requested_company_ids)
    branch_ids, force_allowed = user_branch_ids(ctx)
    return {
        'company_id': company_scope.company_id,
        'allowed_company_ids': company_scope.allowed_company_ids,
        'branch_ids': branch_ids,
        'force_allowed': force_allowed,
    }


def effective_staff_selection(
    ctx: AccessContext,
    requested: int | frozenset[int] | None,
    company_id: int | None = None,
    allowed_company_ids: list[int] | None = None,
) -> int | frozenset[int] | None:
    """Clamp a personal role to its own staff rows inside the resolved branch scope.

    A role outside `STAFF_VIEW_ROLES` is personal by definition, so an unresolved staff row
    is a refusal, not a pass. A personal login can have no live staff row (a dismissed one is stopped
    before this, see `dismissed_in_yclients`; another may simply have none yet), and falling through would
    hand it the whole branch instead of one row.

    A person owns one row per branch they work in, so the clamp is a set, narrowed to the request's branch
    scope (`company_id` or `allowed_company_ids`; the user's own branches when neither is given). Nothing
    requested gives all those rows: one is returned as an `int`, several as a `frozenset`. A requested person
    or group must lie inside them, otherwise 403. Roles that view the whole branch (`STAFF_VIEW_ROLES`) and
    the API key keep what they asked for; the caller still validates it against the branch scope.
    """
    if ctx.full_access or ctx.role in STAFF_VIEW_ROLES:
        return requested
    if ctx.staff_id is None and not ctx.staff_keys:
        raise HTTPException(status_code=403, detail='No staff row assigned')
    if ctx.staff_keys:
        scope_ids = {company_id} if company_id is not None else set(
            allowed_company_ids if allowed_company_ids is not None else ctx.company_ids or []
        )
        own = {int(staff_id) for row_company_id, staff_id in ctx.staff_keys if row_company_id in scope_ids}
    else:
        own = {int(ctx.staff_id)}
    if not own:
        raise HTTPException(status_code=403, detail='No staff row assigned')
    if requested is None:
        return next(iter(own)) if len(own) == 1 else frozenset(own)
    if not ({int(requested)} if isinstance(requested, int) else set(requested)) <= own:
        raise HTTPException(status_code=403, detail='Staff member not allowed')
    return requested


def manual_fact_staff_keys(ctx: AccessContext) -> frozenset[tuple[int, int]] | None:
    """Rows the principal may enter manual facts for.

    ``None`` means the whole branch scope, the way plan settings already work. A set means
    only these ``(company_id, staff_id)`` pairs — a staff member reporting for themselves owns
    one row per branch they work in, so the answer is a set and not a single staff id.
    """
    if ctx.full_access or ctx.role in BRANCH_SCOPE_ROLES:
        return None
    allowed_companies = ctx.company_ids
    return frozenset(
        (company_id, staff_id)
        for company_id, staff_id in ctx.staff_keys
        if allowed_companies is None or company_id in allowed_companies
    )


def has_capability(ctx: AccessContext, code: str) -> bool:
    """Whether the principal holds a `role_capabilities` capability (the API key holds them all)."""
    return ctx.full_access or code in ctx.capabilities


def can_view_money_metric(ctx: AccessContext, code: str) -> bool:
    """Return whether the current principal may see a specific money metric."""
    return ctx.full_access or code in ctx.money_metrics


def hidden_money_codes(ctx: AccessContext) -> frozenset[str]:
    """Hidden money codes that own keys of the Overview, Plan/fact and ratings payloads (see `PAYLOAD_MONEY_CODES`).

    Codes gating something else (`yandex_pay`: editor columns and one report) have their own predicate.
    """
    if ctx.full_access:
        return frozenset()
    return PAYLOAD_MONEY_CODES - ctx.money_metrics


def can_view_financials(ctx: AccessContext) -> bool:
    """Coarse revenue gate: whether the principal may see revenue-level money data."""
    return can_view_money_metric(ctx, 'revenue')


def can_view_branch_payments(ctx: AccessContext) -> bool:
    """Whether the principal may see branch-level payment totals and enter Yandex Pay.

    Revenue visibility alone is not enough: `admin`/`barber` are not branch-level roles. Branch
    cash/cashless totals are owner-side reporting that an administrator, who reads colleagues'
    counts but not revenue, must not get just because the owner opened `revenue`. One predicate
    guards the report catalog, the report data, the editor and the `/auth/me` flag, so the four
    never disagree.
    """
    return ctx.full_access or (
        ctx.role in BRANCH_SCOPE_ROLES and can_view_financials(ctx) and has_capability(ctx, 'payments.branch_totals')
    )


def can_view_yandex_pay(ctx: AccessContext) -> bool:
    """Whether the principal may see the money side of Yandex Pay by shifts (cashless of a shift, share).

    Separate from `can_view_branch_payments`: that one is the branch-level roles with `revenue` open and never
    admits `admin`, while an administrator enters their own Yandex Pay and the owner may show them (or a manager)
    the share through the one `yandex_pay` code. `barber` has no default and is not a viewing role at all.
    One predicate for the report catalog and data, the editor's money columns and branch-wide access to it.
    """
    return ctx.full_access or (ctx.role in STAFF_VIEW_ROLES and can_view_money_metric(ctx, 'yandex_pay'))


def can_view_report_usage(ctx: AccessContext) -> bool:
    """Whether the principal may read the report-usage analytics of a tenant.

    Platform operators only: tenant owners do not see it. The global API key is not a person
    and has no tenant, so it never qualifies.
    """
    return not ctx.full_access and ctx.role == PLATFORM_ADMIN_ROLE


def can_view_call_report(ctx: AccessContext) -> bool:
    """Whether the principal may read the report on the calls made from the «Клиенты» lists.

    Branch-level roles only. The report says how much each colleague called and how their calls ended, and the
    people who make the calls — the front desk, which the owner may give the lists to — do not read that about
    one another, whatever the capability of the report group says.
    """
    return ctx.full_access or ctx.role in BRANCH_SCOPE_ROLES


FINANCIALS_DENIED_DETAIL = 'Financial metrics are not allowed for this role'
PAYMENT_TOTALS_DENIED_DETAIL = 'Payment totals are not allowed for this role'
YANDEX_PAY_DENIED_DETAIL = 'Yandex Pay is not allowed for this role'
REPORT_USAGE_DENIED_DETAIL = 'Report usage is not available for this role'
CALL_REPORT_DENIED_DETAIL = 'The call report is not allowed for this role'


def require_financial_access(ctx: AccessContext) -> None:
    if not can_view_financials(ctx):
        raise HTTPException(status_code=403, detail=FINANCIALS_DENIED_DETAIL)


PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL = 'X-Portal-Account-Id is required'
TENANT_ACCOUNT_REQUIRED_DETAIL = 'Tenant account is required'


async def require_known_portal_account(
    db: AsyncSession, portal_account_id: int, *, status_code: int, detail: str
) -> None:
    """Refuse a tenant id (from a header or a body) that names no portal account.

    The status and text are the caller's: the admin routes, the credential routes and the dashboard settings
    routes answer a missing or unknown tenant differently on purpose, and the SPA prints `detail` as is.
    """
    if await db.get(PortalAccount, portal_account_id) is None:
        raise HTTPException(status_code=status_code, detail=detail)


def require_tenant_context(ctx: AccessContext, *, allow_full_access: bool = False) -> int | None:
    """Return active tenant id for tenant-scoped endpoints."""
    if ctx.full_access:
        if allow_full_access:
            return None
        raise HTTPException(status_code=400, detail='Tenant scope is required')
    if ctx.is_platform_admin and ctx.portal_account_id is None:
        raise HTTPException(status_code=400, detail=PORTAL_ACCOUNT_HEADER_REQUIRED_DETAIL)
    if ctx.portal_account_id is None:
        raise HTTPException(status_code=403, detail=TENANT_ACCOUNT_REQUIRED_DETAIL)
    return ctx.portal_account_id


def require_sync_company_ids(ctx: AccessContext, requested_company_ids: list[int] | None = None) -> list[int] | None:
    """Validate optional sync branch scope against the current auth context."""
    requested = [int(item) for item in dict.fromkeys(requested_company_ids or [])]
    if ctx.full_access:
        return requested or None
    allowed = ctx.company_ids or []
    if not allowed:
        raise HTTPException(status_code=403, detail='No branch access assigned')
    if requested:
        forbidden = sorted(set(requested) - set(allowed))
        if forbidden:
            raise HTTPException(status_code=403, detail=f'Branches outside scope: {forbidden}')
        return requested
    return allowed
