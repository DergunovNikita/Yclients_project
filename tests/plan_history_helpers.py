"""Seeds for the plan tests that need a KPI group with a life of its own: created, archived or re-flagged in a month."""

from datetime import date

from sqlalchemy import delete, select

from kpi_groups import clear_group_cache
from kpi_helpers import Stretch, clip_to_life, remember_group_life
from models import KPI_HISTORY_START, KPI_OPEN_END, KpiGroup, KpiGroupPeriod, KpiGroupService


async def set_group_stretches(db, group_id: int, stretches: list[Stretch]) -> None:
    """Replace the life of a seeded group; the mirror columns follow the last (open) stretch, as the writer does.

    The group's memberships are recut at the new boundaries and point at the period of each piece, the part before the
    group existed dropped: a membership never straddles a boundary of its group's periods.
    """
    await db.execute(delete(KpiGroupPeriod).where(KpiGroupPeriod.group_id == group_id))
    db.add_all(
        KpiGroupPeriod(group_id=group_id, valid_from=start, valid_to=end, counts_as_extra=extra, is_active=active)
        for start, end, extra, active in stretches
    )
    group = await db.get(KpiGroup, group_id)
    group.counts_as_extra, group.is_active = stretches[-1][2], stretches[-1][3]
    remember_group_life(group_id, stretches)

    members = list((await db.execute(select(KpiGroupService).where(KpiGroupService.group_id == group_id))).scalars())
    spans = [(row.company_id, row.service_id, row.valid_from, row.valid_to, row.updated_at) for row in members]
    for row in members:
        await db.delete(row)
    await db.flush()
    db.add_all(
        KpiGroupService(
            company_id=company_id, service_id=service_id, valid_from=begin, valid_to=finish, group_id=group_id,
            group_period_from=period[0], updated_at=stamp,
        )
        for company_id, service_id, start, end, stamp in spans
        for begin, finish, period in clip_to_life(start, end, stretches)
    )
    await db.commit()
    clear_group_cache(db)


async def archive_group_from(db, group_id: int, month_start: date, *, counts_as_extra: bool = True) -> None:
    """The group was active before `month_start` and is archived from it on."""
    await set_group_stretches(
        db,
        group_id,
        [
            (KPI_HISTORY_START, month_start, counts_as_extra, True),
            (month_start, KPI_OPEN_END, counts_as_extra, False),
        ],
    )


async def create_group_from(db, group_id: int, month_start: date, *, counts_as_extra: bool = True) -> None:
    """The group did not exist before `month_start`."""
    await set_group_stretches(db, group_id, [(month_start, KPI_OPEN_END, counts_as_extra, True)])
