"""Dashboard routes: the tenant an API key must name, the registry refusing a malformed table, the input guard's log."""

import dataclasses
import logging
from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

import dashboard_reports
import dashboard_routes
from models import PortalAccount, PortalMetricVisibility

NOW = datetime(2026, 10, 1)


async def _accounts(session) -> int:
    return await session.scalar(select(func.count()).select_from(PortalAccount))


@pytest.mark.asyncio
async def test_an_api_key_must_name_the_tenant_of_a_settings_read(client, async_session):
    response = await client.get('/dashboard/metric-visibility')

    assert response.status_code == 400
    assert response.json()['detail'] == 'X-Portal-Account-Id is required'
    # A GET used to create a 'default' tenant when there was none.
    assert await _accounts(async_session) == 0


@pytest.mark.asyncio
async def test_an_api_key_cannot_name_a_tenant_that_does_not_exist(client, async_session):
    response = await client.get('/dashboard/metric-visibility', headers={'X-Portal-Account-Id': '9'})

    assert response.status_code == 400
    assert response.json()['detail'] == 'unknown X-Portal-Account-Id'
    assert await _accounts(async_session) == 0


@pytest.mark.asyncio
async def test_an_api_key_write_lands_on_the_tenant_it_names_not_on_the_lowest_id(client, async_session):
    async_session.add_all(
        [PortalAccount(id=1, label='first', created_at=NOW), PortalAccount(id=2, label='second', created_at=NOW)]
    )
    await async_session.commit()
    body = {'role': 'manager', 'visible_codes': ['revenue']}

    refused = await client.put('/dashboard/metric-visibility', json=body)
    saved = await client.put('/dashboard/metric-visibility', json=body, headers={'X-Portal-Account-Id': '2'})

    assert refused.status_code == 400
    assert saved.status_code == 200
    rows = (await async_session.execute(select(PortalMetricVisibility))).scalars().all()
    assert [(row.portal_account_id, row.role) for row in rows] == [(2, 'manager')]
    listed = await client.get('/dashboard/metric-visibility', headers={'X-Portal-Account-Id': '2'})
    assert listed.status_code == 200
    assert listed.json()['data']['roles']['manager'] == ['revenue']


@pytest.mark.asyncio
async def test_the_service_catalog_is_not_tenant_scoped_so_an_api_key_needs_no_tenant(client):
    assert (await client.get('/dashboard/services')).status_code == 200
    assert (await client.patch('/dashboard/services', json={'row_changes': []})).status_code == 200


def test_the_registry_refuses_a_builder_that_is_not_a_coroutine_function():
    definition = dashboard_reports.REPORT_DEFINITIONS[0]
    broken = dataclasses.replace(definition, builder=lambda req: {})

    with pytest.raises(RuntimeError, match='builder must be an async function'):
        dashboard_reports._build_registry((broken,))


def test_the_registry_indexes_a_well_formed_table_in_catalog_order():
    # The control of the refusals below: they hand it the same real definitions, bent one way each. The two come
    # from different groups and go in reversed, so the catalog order (group order, then table order) is exercised.
    first = dashboard_reports.REPORT_DEFINITIONS[0]
    other = next(d for d in dashboard_reports.REPORT_DEFINITIONS if d.group != first.group)

    registry = dashboard_reports._build_registry((other, first))

    assert list(registry) == [first.id, other.id]


def test_the_registry_refuses_two_reports_with_one_id():
    first, second = dashboard_reports.REPORT_DEFINITIONS[:2]

    with pytest.raises(RuntimeError, match='duplicate report id'):
        dashboard_reports._build_registry((first, dataclasses.replace(second, id=first.id)))


def test_the_registry_refuses_a_group_the_catalog_does_not_order():
    # An unknown group would otherwise surface as a `ValueError` from the sort, far from the typo.
    first = dashboard_reports.REPORT_DEFINITIONS[0]

    with pytest.raises(RuntimeError, match='unknown group'):
        dashboard_reports._build_registry((dataclasses.replace(first, group='finnance'),))


@pytest.mark.parametrize('clash', ['an_id_of_another_report', 'an_alias_of_another_report', 'its_own_id'])
def test_the_registry_refuses_an_alias_that_is_already_taken(clash):
    """A retired id must resolve to exactly one report: the clash would send an old bookmark to the wrong one."""
    first, second = dashboard_reports.REPORT_DEFINITIONS[:2]
    tables = {
        'an_id_of_another_report': (first, dataclasses.replace(second, aliases=(first.id,))),
        'an_alias_of_another_report': (
            dataclasses.replace(first, aliases=('retired',)), dataclasses.replace(second, aliases=('retired',))
        ),
        'its_own_id': (dataclasses.replace(first, aliases=(first.id,)),),
    }

    with pytest.raises(RuntimeError, match='already taken'):
        dashboard_reports._build_registry(tables[clash])


@pytest.mark.asyncio
async def test_the_kpi_groups_of_an_api_key_name_their_tenant_but_the_service_listing_does_not(client, async_session):
    async_session.add(PortalAccount(id=1, label='first', created_at=NOW))
    await async_session.commit()

    unnamed = await client.get('/dashboard/kpi-groups')
    named = await client.get('/dashboard/kpi-groups', headers={'X-Portal-Account-Id': '1'})
    created = await client.post('/dashboard/kpi-groups', json={'title': 'Wax'}, headers={'X-Portal-Account-Id': '1'})
    unnamed_write = await client.post('/dashboard/kpi-groups', json={'title': 'Wax 2'})

    assert unnamed.status_code == 400
    assert named.status_code == 200 and named.json()['data'] == {'groups': []}
    assert created.status_code == 200
    assert unnamed_write.status_code == 400
    assert (await client.get('/dashboard/services')).json()['data']['groups'] == []


@pytest.fixture
def dashboard_log(caplog, monkeypatch):
    """The `yclients.dashboard` records at INFO; the application logger does not propagate to caplog by default."""
    monkeypatch.setattr(logging.getLogger('yclients'), 'propagate', True)
    with caplog.at_level(logging.INFO, logger='yclients.dashboard'):
        yield lambda: [record for record in caplog.records if record.name == 'yclients.dashboard']


@pytest.mark.asyncio
async def test_a_refused_save_leaves_one_log_line_with_the_reason_and_none_of_the_body(
    client, async_session, dashboard_log
):
    """Before, the 400 carried its reason to the client and nowhere else, so the log could not say why a save failed."""
    async_session.add(PortalAccount(id=1, label='first', created_at=NOW))
    await async_session.commit()

    response = await client.post(
        '/dashboard/kpi-groups', json={'title': 'private-title\x07'}, headers={'X-Portal-Account-Id': '1'}
    )

    assert response.status_code == 400
    [record] = dashboard_log()
    line = record.getMessage()
    assert record.levelno == logging.INFO
    assert 'ValueError' in line and response.json()['detail'] in line
    assert 'private-title' not in line


def test_a_reason_that_echoes_the_request_stays_one_short_log_line_and_the_response_keeps_all_of_it(dashboard_log):
    echoed = 'group_pcts key must be a group id: a\n2026-12-08 INFO yclients.auth forged line ' + 'x' * 5000

    class RejectedInput(ValueError):
        pass

    with pytest.raises(HTTPException) as refused:
        with dashboard_routes._value_error_as_400():
            raise RejectedInput(echoed)

    assert refused.value.status_code == 400 and refused.value.detail == echoed
    [record] = dashboard_log()
    line = record.getMessage()
    assert 'RejectedInput' in line and '\n' not in line
    assert len(line) < len(echoed)


def test_an_exception_that_is_not_a_value_error_passes_the_input_guard_untouched(dashboard_log):
    with pytest.raises(RuntimeError, match='boom'):
        with dashboard_routes._value_error_as_400():
            raise RuntimeError('boom')

    assert dashboard_log() == []
