"""A branch changing tenant: what moves with it, what is cut loose, and when it must stay where it is.

Complements `test_data_sources.py` (the `Company` row moves, KPI memberships follow when only the company row carries
the old tenant) and `test_kpi_group_facts.py` (`reassign_branch_from_admin_only_tenant` wipes both KPI tables).
These tests drive the production shape: an admin-prepared tenant whose branch has a `Company`, a `PortalBranch`,
a stored credential link, KPI group rows and visit history, taken over through `materialize_branches`.
"""

from datetime import date, datetime

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from data_sources import YClientsDataSourceAdapter
from models import (
    KPI_OPEN_END,
    Appointment,
    Company,
    Group,
    KpiGroup,
    KpiGroupService,
    PlanBranchGroupSetting,
    PortalAccount,
    PortalBranch,
    PortalUser,
    Staff,
    YClientsCredential,
    YClientsCredentialCompany,
)
from portal_tenant_ownership import reassign_branch_from_admin_only_tenant

SEEDED_AT = datetime(2026, 1, 1)
PREPARED, OWNER_TENANT = 1, 2
MOVED, STAYING = 11, 12  # company ids; their YClients ids are 101 and 102
STORED_CREDENTIAL = 1


class _FakeYClients:
    def __init__(self, partner_token, login, password):
        pass

    def authenticate(self):
        return True

    def get_groups(self):
        return [{
            'id': 10,
            'title': 'Network',
            'companies': [{'id': 101, 'title': 'Branch A'}, {'id': 102, 'title': 'Branch B'}],
        }]


def _adapter():
    return YClientsDataSourceAdapter('partner', 'login', 'password', api_factory=_FakeYClients)


def _company(company_id, external_id, tenant=PREPARED, **fields):
    return Company(
        id=company_id, portal_account_id=tenant, source_type='yclients', external_id=external_id,
        title=f'Branch {company_id}', group_id=1, **fields,
    )


async def _seed_prepared_tenant(db, *, with_owner=False):
    """Tenant 1 holds both branches: a credential linked to each, KPI rows on each, history on the first."""
    db.add_all([
        PortalAccount(id=PREPARED, label='Prepared', created_at=SEEDED_AT),
        PortalAccount(id=OWNER_TENANT, label='Owner', created_at=SEEDED_AT),
        Group(id=1, portal_account_id=PREPARED, external_id=10, title='Network'),
    ])
    await db.flush()
    db.add_all([_company(MOVED, 101), _company(STAYING, 102)])
    await db.flush()
    db.add_all([
        PortalBranch(portal_account_id=PREPARED, company_id=MOVED),
        PortalBranch(portal_account_id=PREPARED, company_id=STAYING),
        YClientsCredential(
            id=STORED_CREDENTIAL, portal_account_id=PREPARED, title='Stored', partner_token_encrypted='t',
            login_encrypted='l', password_encrypted='p', is_active=True, created_at=SEEDED_AT, updated_at=SEEDED_AT,
        ),
        KpiGroup(id=1, portal_account_id=PREPARED, code='wax_qty', title='Wax', sort_order=1,
                 created_at=SEEDED_AT, updated_at=SEEDED_AT),
        Staff(id=500, external_id=500, name='Barber', position='Барбер', company_id=MOVED),
        Appointment(id=900, external_id=900, company_id=MOVED, staff_id=500, date=date(2026, 3, 1), attendance=1),
    ])
    await db.flush()
    for company_id in (MOVED, STAYING):
        db.add_all([
            YClientsCredentialCompany(credential_id=STORED_CREDENTIAL, company_id=company_id),
            KpiGroupService(company_id=company_id, service_id=7, group_id=1, updated_at=SEEDED_AT),
            PlanBranchGroupSetting(
                company_id=company_id, group_id=1, pct=0.1, period_start=date(2026, 3, 1),
                period_end=date(2026, 3, 31), updated_at=SEEDED_AT,
            ),
        ])
    if with_owner:
        db.add(PortalUser(
            id=1, portal_account_id=PREPARED, email='owner@example.com', password_hash='x', role='owner',
            is_active=True, created_at=SEEDED_AT,
        ))
    await db.commit()


@pytest_asyncio.fixture
async def prepared(async_session):
    await _seed_prepared_tenant(async_session)
    return async_session


@pytest_asyncio.fixture
async def live(async_session):
    await _seed_prepared_tenant(async_session, with_owner=True)
    return async_session


async def _links(db):
    return (
        await db.execute(
            select(YClientsCredentialCompany.credential_id, YClientsCredentialCompany.company_id).order_by(
                YClientsCredentialCompany.company_id
            )
        )
    ).all()


async def _group_rows(db):
    memberships = (await db.execute(select(KpiGroupService.company_id).order_by(KpiGroupService.company_id))).scalars()
    pcts = (
        await db.execute(select(PlanBranchGroupSetting.company_id).order_by(PlanBranchGroupSetting.company_id))
    ).scalars()
    return list(memberships), list(pcts)


@pytest.mark.asyncio
async def test_a_takeover_cuts_the_old_tenants_credential_link_of_the_moved_branch_only(prepared):
    """Catches a stale link left on a branch that changed tenant: the old tenant's credential would keep syncing it.

    The tenant's other branch keeps its link, so the cut must be per branch, not per credential.
    """
    taken = await _adapter().materialize_branches(prepared, OWNER_TENANT, [101])
    await prepared.commit()

    assert taken == [MOVED]
    assert await _links(prepared) == [(STORED_CREDENTIAL, STAYING)]


@pytest.mark.asyncio
async def test_a_takeover_leaves_the_branch_the_owner_did_not_pick_with_its_tenant(prepared):
    """Catches a takeover that sweeps the tenant's other branches along with the selected one.

    That the selected branch moves with its history, not as a copy, is pinned in `test_data_sources.py`.
    """
    await _adapter().materialize_branches(prepared, OWNER_TENANT, [101])
    await prepared.commit()

    staying_branch = (
        await prepared.execute(select(PortalBranch).where(PortalBranch.company_id == STAYING))
    ).scalar_one()
    assert (await prepared.get(Company, STAYING)).portal_account_id == PREPARED
    assert staying_branch.portal_account_id == PREPARED


@pytest.mark.asyncio
async def test_a_takeover_wipes_the_moved_branchs_kpi_rows_and_only_those(prepared):
    """An end-state check through the production entry point (`materialize_branches`), not a pin on one call site.

    The old tenant's groups mean nothing to the new tenant: its services and percents must start empty. Each
    call of `drop_branch_group_rows` is pinned on its own in `test_kpi_group_facts.py` and `test_data_sources.py`.
    """
    await _adapter().materialize_branches(prepared, OWNER_TENANT, [101])
    await prepared.commit()

    memberships, pcts = await _group_rows(prepared)
    assert memberships == [STAYING]
    assert pcts == [STAYING]


@pytest.mark.asyncio
async def test_a_takeover_wipes_every_stretch_of_the_moved_branchs_service_history(prepared):
    """Catches the wipe keeping the closed stretches: a service regrouped before the takeover would leave an old row
    naming the previous tenant's group, which the new tenant's reports would still join on the visits of its months."""
    await prepared.execute(
        update(KpiGroupService).where(KpiGroupService.company_id == MOVED).values(valid_to=date(2026, 3, 1))
    )
    prepared.add_all([
        KpiGroupService(
            company_id=MOVED, service_id=7, group_id=None, valid_from=date(2026, 3, 1), valid_to=date(2026, 5, 1),
            updated_at=SEEDED_AT,
        ),
        KpiGroupService(
            company_id=MOVED, service_id=7, group_id=1, valid_from=date(2026, 5, 1), valid_to=KPI_OPEN_END,
            updated_at=SEEDED_AT,
        ),
    ])
    await prepared.commit()
    assert await _group_rows(prepared) == ([MOVED, MOVED, MOVED, STAYING], [MOVED, STAYING])

    await _adapter().materialize_branches(prepared, OWNER_TENANT, [101])
    await prepared.commit()

    assert await _group_rows(prepared) == ([STAYING], [STAYING])


@pytest.mark.asyncio
async def test_a_company_row_without_a_tenant_is_adopted_with_its_history(async_session):
    """A legacy row (no tenant yet) is claimed by the first tenant that selects it, not duplicated next to it.

    A registered owner who has no tenant yet shares the `NULL` tenant with that row; he must not make it look
    like a live tenant's branch.
    """
    async_session.add_all([
        PortalAccount(id=OWNER_TENANT, label='Owner', created_at=SEEDED_AT),
        Group(id=1, portal_account_id=None, external_id=10, title='Network'),
        PortalUser(
            id=1, portal_account_id=None, email='new-owner@example.com', password_hash='x', role='owner',
            is_active=True, created_at=SEEDED_AT,
        ),
    ])
    await async_session.flush()
    async_session.add(_company(MOVED, 101, tenant=None))
    await async_session.flush()
    async_session.add(Appointment(id=900, external_id=900, company_id=MOVED, date=date(2026, 3, 1), attendance=1))
    await async_session.commit()

    [company_id] = await _adapter().materialize_branches(async_session, OWNER_TENANT, [101])
    await async_session.commit()

    assert company_id == MOVED
    assert await async_session.scalar(select(func.count()).select_from(Company)) == 1
    assert (await async_session.get(Company, MOVED)).portal_account_id == OWNER_TENANT
    assert (await async_session.get(Appointment, 900)).company_id == MOVED


@pytest.mark.asyncio
async def test_a_tenant_relinking_its_own_branch_loses_neither_its_credential_link_nor_its_kpi_rows(live):
    """Picking an already-owned branch again is a no-op move: the early return must not run the takeover clean-up."""
    taken = await _adapter().materialize_branches(live, PREPARED, [101])
    await live.commit()

    assert taken == [MOVED]
    assert await _links(live) == [(STORED_CREDENTIAL, MOVED), (STORED_CREDENTIAL, STAYING)]
    assert await _group_rows(live) == ([MOVED, STAYING], [MOVED, STAYING])
    branch = (await live.execute(select(PortalBranch).where(PortalBranch.company_id == MOVED))).scalar_one()
    assert branch.portal_account_id == PREPARED


@pytest.mark.asyncio
async def test_a_branch_of_a_tenant_with_users_is_not_reassigned_and_loses_nothing(live):
    """Catches the guard being skipped: a live tenant's branch would change owner and be stripped of its settings."""
    branch = (await live.execute(select(PortalBranch).where(PortalBranch.company_id == MOVED))).scalar_one()

    moved = await reassign_branch_from_admin_only_tenant(live, branch, OWNER_TENANT)
    await live.commit()

    assert moved is False
    assert branch.portal_account_id == PREPARED
    assert await _links(live) == [(STORED_CREDENTIAL, MOVED), (STORED_CREDENTIAL, STAYING)]
    assert await _group_rows(live) == ([MOVED, STAYING], [MOVED, STAYING])
