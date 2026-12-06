"""Rows that put services into KPI groups, for tests of the fact paths."""

from datetime import datetime

from models import KpiGroup, KpiGroupService, PlanBranchGroupSetting

SEEDED_AT = datetime(2025, 1, 1)
# Test branches 1 and 2 share one tenant unless a test says otherwise.
TENANT_ID = 1


def kpi_group(
    group_id: int,
    code: str,
    *,
    counts_as_extra: bool = True,
    is_active: bool = True,
    title: str | None = None,
    tenant_id: int = TENANT_ID,
    sort_order: int | None = None,
) -> KpiGroup:
    return KpiGroup(
        id=group_id,
        portal_account_id=tenant_id,
        code=code,
        title=title or code,
        counts_as_extra=counts_as_extra,
        is_active=is_active,
        sort_order=group_id if sort_order is None else sort_order,
        created_at=SEEDED_AT,
        updated_at=SEEDED_AT,
    )


def group_member(company_id: int, service_id: int, group_id: int | None) -> KpiGroupService:
    return KpiGroupService(company_id=company_id, service_id=service_id, group_id=group_id, updated_at=SEEDED_AT)


def extra_service(company_id: int, service_id: int) -> list:
    """The group of this one service of this branch, counting as extra: what a `service_labels` row used to say."""
    group_id = company_id * 10_000_000 + service_id
    return [kpi_group(group_id, f'kpi_{group_id}'), group_member(company_id, service_id, group_id)]


FOUR_GROUPS = (
    (1, 'wax_qty', 'Воск'),
    (2, 'camouflage_qty', 'Камуфляж'),
    (3, 'face_care_qty', 'Уход лицо'),
    (4, 'head_care_qty', 'Уход голова'),
)
FOUR_GROUP_ID_BY_CODE = {code: group_id for group_id, code, _ in FOUR_GROUPS}


def four_groups(tenant_id: int = TENANT_ID) -> list[KpiGroup]:
    """The groups migration 0064 gives every tenant, with ids 1-4."""
    return [kpi_group(group_id, code, title=title, tenant_id=tenant_id) for group_id, code, title in FOUR_GROUPS]


def group_plan_pct(company_id: int, group_id: int, fraction: float, start, end) -> PlanBranchGroupSetting:
    return PlanBranchGroupSetting(
        company_id=company_id, group_id=group_id, pct=fraction, period_start=start, period_end=end,
        updated_at=SEEDED_AT,
    )
