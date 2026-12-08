"""`fetch_plan_fact` answers the same whole payload however its code is organised.

The payload is read by the SPA, by the ratings report and by money redaction in the router, so a refactor of the
function must not move a number, a key or the order of keys (FastAPI serialises in insertion order). Each scenario
below is the whole answer of one view (one branch, the network, the level and group views, the ratings mode, the
empty answers) over one seeded world, compared with the JSON a previous run stored under `tests/data/`.

A failure here means the answer changed: look at the diff first, and regenerate the files only when the change is
the intended one (`PLAN_FACT_SNAPSHOT_UPDATE=1 pytest tests/test_plan_fact_characterization.py`).

Two properties hold without any snapshot and stay valid whatever the answers become: a branch's row reads the same
in the branch view and in the network view, and the network's cost in queries grows per branch only by the work of
that branch.
"""
from typing import Any

import pytest
from sqlalchemy import event

import dashboard_service
from models import Company, Staff
from plan_fact_world import FACTUAL_AT, SCENARIOS, WINDOW, differences_from_snapshot, plain, run_scenario, seed_world


@pytest.mark.asyncio
@pytest.mark.parametrize('name', sorted(SCENARIOS))
async def test_the_whole_payload_of_every_view_is_what_it_was(async_session, name):
    """Catches any moved number, dropped or renamed key, changed key order or lost diagnostic in a view's answer."""
    await seed_world(async_session)
    actual = plain(await run_scenario(async_session, name))

    assert differences_from_snapshot(f'plan_fact_{name}.json', actual) == []


def _branch_row(payload: dict[str, Any], company_id: int) -> dict[str, Any]:
    group = next(
        group for group in payload['groups'] if group['scope'] == 'branch' and group['company_id'] == company_id
    )
    return {cell['code']: cell['fact'] for cell in group['metrics']}


def _schedule_diagnostics(payload: dict[str, Any], company_id: int | None = None) -> list[dict[str, Any]]:
    return [
        issue for issue in payload['diagnostics']
        if issue['code'] != 'admin_barber_clients_mismatch' and company_id in (None, issue['company_id'])
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('ratings', [False, True])
async def test_a_branch_row_reads_the_same_in_the_branch_view_and_in_the_network_view(async_session, ratings):
    """Catches the two views computing one branch's facts by two copies of the pipeline that drift apart."""
    await seed_world(async_session)
    network = await dashboard_service.fetch_plan_fact(
        async_session, *WINDOW, for_ratings=ratings, factual_at=FACTUAL_AT,
    )
    for company_id in (1, 2):
        async_session.info.clear()
        branch = await dashboard_service.fetch_plan_fact(
            async_session, *WINDOW, company_id=company_id, for_ratings=ratings, factual_at=FACTUAL_AT,
        )
        branch_row = {cell['code']: cell['fact'] for cell in branch['parent_group']['metrics']}
        assert branch_row == _branch_row(network, company_id)
        # The branch view adds the visit-count mismatch of its rows; the schedule coverage is the network's too.
        assert _schedule_diagnostics(branch) == _schedule_diagnostics(network, company_id)


@pytest.mark.asyncio
async def test_the_network_row_is_the_sum_of_its_branch_rows(async_session):
    """Catches the network row drifting from the rows it summarises (revenue, visits, OPZ and reviews are additive)."""
    await seed_world(async_session)
    network = await dashboard_service.fetch_plan_fact(async_session, *WINDOW, factual_at=FACTUAL_AT)
    total = {cell['code']: cell['fact'] for cell in network['groups'][0]['metrics']}
    for code in ('revenue', 'clients', 'opz_qty', 'reviews_qty', 'cosmo_qty'):
        assert total[code] == pytest.approx(sum(_branch_row(network, company_id)[code] for company_id in (1, 2)))


def _count_selects(async_session):
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith('SELECT'):
            statements.append(statement)

    engine = async_session.bind.sync_engine
    event.listen(engine, 'before_cursor_execute', record)
    return statements, lambda: event.remove(engine, 'before_cursor_execute', record)


async def _network_selects(async_session, company_ids: list[int]) -> list[str]:
    statements, stop = _count_selects(async_session)
    try:
        async_session.info.clear()
        await dashboard_service.fetch_plan_fact(
            async_session, *WINDOW, allowed_company_ids=company_ids, force_allowed=True, factual_at=FACTUAL_AT,
        )
    finally:
        stop()
    return statements


@pytest.mark.asyncio
async def test_every_further_branch_adds_the_same_queries_and_no_timezone_lookup(async_session):
    """Catches a per-branch timezone lookup (the cache is warmed once before the loop) and any cost that grows
    faster than the number of branches: identical branches added in turn must cost the same."""
    await seed_world(async_session)
    async_session.add_all([
        Company(id=company_id, title=f'Clone {company_id}', timezone='UTC', group_id=1, portal_account_id=1)
        for company_id in (4, 5, 6)
    ])
    await async_session.flush()
    async_session.add_all([
        Staff(id=40 + company_id, name=f'Clone barber {company_id}', position='Барбер', company_id=company_id)
        for company_id in (4, 5, 6)
    ])
    await async_session.commit()
    two, three, four = [await _network_selects(async_session, ids) for ids in ([1, 4], [1, 4, 5], [1, 4, 5, 6])]

    def timezone_lookups(statements):
        return sum('companies.timezone' in statement for statement in statements)

    assert timezone_lookups(two) == timezone_lookups(three) == timezone_lookups(four)
    assert len(four) - len(three) == len(three) - len(two)
