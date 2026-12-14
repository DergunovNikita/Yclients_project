"""Rows that put services into KPI groups, for tests of the fact paths."""

from datetime import date, datetime

from sqlalchemy import select

from kpi_groups import ACTIVE_GROUP_LINK, IS_EXTRA_GROUP, group_timeline, transaction_group_on
from models import (
    KPI_HISTORY_START,
    KPI_OPEN_END,
    Appointment,
    KpiGroup,
    KpiGroupPeriod,
    KpiGroupService,
    PlanBranchGroupSetting,
    Transaction,
)

SEEDED_AT = datetime(2025, 1, 1)
# Test branches 1 and 2 share one tenant unless a test says otherwise.
TENANT_ID = 1

# `(valid_from, valid_to, counts_as_extra, is_active)`, contiguous, the last one open: the life of a group.
Stretch = tuple[date, date, bool, bool]

# The life of every group the helpers built in the running test, by id. A membership stretch points at the period of its
# group it lies in and never straddles a boundary of the group's life (invariant I, `docs/kpi-groups.md`), so
# `group_member` / `member_stretches` read the life from here and a test describes each group once. Emptied before every
# test (`tests/conftest.py`), so a group that was not built by these helpers is an error, not a stale answer.
_LIVES: dict[int, list[Stretch]] = {}


def forget_group_lives() -> None:
    _LIVES.clear()


def remember_group_life(group_id: int, stretches: list[Stretch]) -> None:
    _LIVES[group_id] = list(stretches)


def clip_to_life(start: date, end: date, life: list[Stretch]) -> list[tuple[date, date, Stretch]]:
    """`[start, end)` cut at every boundary of `life`, each piece with the period of the group it lies in; the part of
    the range where the group did not exist yet is left out."""
    pieces = [(max(start, period[0]), min(end, period[1]), period) for period in life]
    return [piece for piece in pieces if piece[0] < piece[1]]


def kpi_group_with_life(
    group_id: int,
    code: str,
    stretches: list[Stretch],
    *,
    title: str | None = None,
    tenant_id: int = TENANT_ID,
    sort_order: int | None = None,
) -> KpiGroup:
    """A group with the given life; the mirror columns are the last (open) stretch, as `kpi_group_admin` writes them."""
    remember_group_life(group_id, stretches)
    return KpiGroup(
        id=group_id,
        portal_account_id=tenant_id,
        code=code,
        title=title or code,
        counts_as_extra=stretches[-1][2],
        is_active=stretches[-1][3],
        sort_order=group_id if sort_order is None else sort_order,
        created_at=SEEDED_AT,
        updated_at=SEEDED_AT,
        periods=[
            KpiGroupPeriod(valid_from=begin, valid_to=finish, counts_as_extra=extra, is_active=active)
            for begin, finish, extra, active in stretches
        ],
    )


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
    """A group that has always been as given; a test of history builds the life it needs with `kpi_group_with_life`."""
    return kpi_group_with_life(
        group_id,
        code,
        [(KPI_HISTORY_START, KPI_OPEN_END, counts_as_extra, is_active)],
        title=title,
        tenant_id=tenant_id,
        sort_order=sort_order,
    )


def member_stretches(
    company_id: int,
    service_id: int,
    group_id: int,
    start: date = KPI_HISTORY_START,
    end: date = KPI_OPEN_END,
) -> list[KpiGroupService]:
    """The pair in the group over `[start, end)`, one stretch per period of the group's life that the range covers."""
    return [
        KpiGroupService(
            company_id=company_id,
            service_id=service_id,
            valid_from=begin,
            valid_to=finish,
            group_id=group_id,
            group_period_from=period[0],
            updated_at=SEEDED_AT,
        )
        for begin, finish, period in clip_to_life(start, end, _LIVES[group_id])
    ]


def group_member(company_id: int, service_id: int, group_id: int | None) -> KpiGroupService:
    """The pair in the group for as long as the group has existed in one state; `None`: reviewed, in no group."""
    if group_id is None:
        return KpiGroupService(company_id=company_id, service_id=service_id, group_id=None, updated_at=SEEDED_AT)
    stretches = member_stretches(company_id, service_id, group_id)
    if len(stretches) != 1:
        raise ValueError(f'group {group_id} changed state: describe the membership with member_stretches')
    return stretches[0]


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


async def seed_service_lines(db, days, services=(10, 11, 12, 13), company_id=1):
    """One visit on each day with one line of each service: what the fact link classifies. Visit ids count from 1."""
    for number, day in enumerate(days, start=1):
        db.add(Appointment(
            id=number, company_id=company_id, date=day, datetime=datetime(day.year, day.month, day.day, 12),
            attendance=1,
        ))
    await db.flush()
    db.add_all(
        Transaction(appointment_id=number, company_id=company_id, service_id=service_id, service_title='x', amount=1)
        for number in range(1, len(days) + 1)
        for service_id in services
    )
    await db.commit()


async def classified_lines(db):
    """What the production fact link makes of each seeded line: `{(day, service): (group, counts_as_extra) | None}`."""
    rows = await db.execute(
        select(Appointment.date, Transaction.service_id, KpiGroupService.group_id, IS_EXTRA_GROUP)
        .select_from(Appointment)
        .join(Transaction, Transaction.appointment_id == Appointment.id)
        .outerjoin(ACTIVE_GROUP_LINK, transaction_group_on(await group_timeline(db)))
    )
    return {
        (day, service_id): (group_id, bool(extra)) if group_id is not None else None
        for day, service_id, group_id, extra in rows
    }
