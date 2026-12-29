"""The public connection request of the selling page: who is mailed, what is refused, what a flood meets."""

import pytest
from httpx import ASGITransport, AsyncClient

import api
import auth_rate_limit
import auth_routes
import auth_service
from clock import utcnow
from models import PortalUser

REQUEST = {
    'name': 'Ирина Соколова',
    'contact': '+7 900 123-45-67',
    'network': 'Barber Point',
    'branches': '2-5',
    'consent': True,
}


@pytest.fixture
def letters(monkeypatch):
    """Every letter the request route hands to the mail sender: (recipients, body)."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(auth_service, 'send_auth_email', lambda to, subject, body: sent.append((to, body)))
    return sent


def _platform_admin(user_id: int, email: str, *, is_active: bool = True) -> PortalUser:
    return PortalUser(
        id=user_id,
        portal_account_id=None,
        email=email,
        password_hash='x',
        full_name='Platform admin',
        role='platform_admin',
        is_active=is_active,
        email_verified_at=utcnow(),
        created_at=utcnow(),
    )


@pytest.mark.asyncio
async def test_a_request_reaches_the_active_platform_admins_with_what_the_visitor_left(client, two_tenants, letters):
    two_tenants.add(_platform_admin(60, 'second.admin@example.com'))
    two_tenants.add(_platform_admin(61, 'left.the.team@example.com', is_active=False))
    two_tenants.add(_platform_admin(62, 'bootstrap@portal.local'))  # a synthetic login, not an inbox
    await two_tenants.commit()

    response = await client.post('/auth/connect-request', json=REQUEST)

    assert response.status_code == 200, response.text
    assert len(letters) == 1
    recipients, body = letters[0]
    # Tenant owners and managers of `two_tenants` are not asked: only the people who can create a network.
    assert recipients.split(', ') == ['platform.tenancy@example.com', 'second.admin@example.com']
    for value in ('Ирина Соколова', '+7 900 123-45-67', 'Barber Point', '2-5'):
        assert value in body


@pytest.mark.asyncio
async def test_a_line_break_typed_into_a_field_does_not_start_a_line_of_the_letter(client, two_tenants, letters):
    await client.post('/auth/connect-request', json=REQUEST)
    forged = await client.post(
        '/auth/connect-request',
        json={**REQUEST, 'name': 'Ирина\nКонтакт: someone.else@example.com', 'network': 'Barber\r\nPoint'},
    )

    assert forged.status_code == 200
    honest, with_breaks = (body.splitlines() for _, body in letters)
    assert len(with_breaks) == len(honest)


@pytest.mark.asyncio
async def test_a_filled_trap_field_mails_nobody_and_the_script_is_not_told(client, two_tenants, letters):
    response = await client.post('/auth/connect-request', json={**REQUEST, 'trap': '+1 555 0100'})

    assert response.status_code == 200
    assert letters == []


@pytest.mark.asyncio
async def test_a_request_without_consent_is_refused_and_mails_nobody(client, two_tenants, letters):
    response = await client.post('/auth/connect-request', json={**REQUEST, 'consent': False})

    assert response.status_code == 422
    assert letters == []


@pytest.mark.asyncio
async def test_one_address_cannot_send_more_than_its_share_and_does_not_spend_another_one_s(
    client, two_tenants, letters
):
    allowed = auth_rate_limit._CONNECT_REQUEST_MAX_PER_IP

    statuses = [(await client.post('/auth/connect-request', json=REQUEST)).status_code for _ in range(allowed + 1)]
    elsewhere = ASGITransport(app=api.app, client=('198.51.100.7', 50000))
    async with AsyncClient(transport=elsewhere, base_url='http://test') as other_visitor:
        from_another_address = await other_visitor.post('/auth/connect-request', json=REQUEST)

    assert statuses == [200] * allowed + [429]
    assert from_another_address.status_code == 200
    assert len(letters) == allowed + 1


@pytest.mark.asyncio
async def test_the_ceiling_for_all_callers_refuses_a_request_and_leaves_the_visitor_their_own_share(
    client, two_tenants, letters, monkeypatch
):
    monkeypatch.setattr(auth_rate_limit, '_CONNECT_REQUEST_MAX_TOTAL', 1)
    monkeypatch.setattr(auth_rate_limit, '_CONNECT_REQUEST_MAX_PER_IP', 2)

    first = await client.post('/auth/connect-request', json=REQUEST)
    over_the_ceiling = await client.post('/auth/connect-request', json=REQUEST)
    # The hour of the shared bucket passes; the visitor's own bucket is as the two calls above left it.
    del auth_rate_limit._connect_request_hits[auth_rate_limit._EVERY_CALLER]
    after_the_hour = await client.post('/auth/connect-request', json=REQUEST)

    assert (first.status_code, over_the_ceiling.status_code, after_the_hour.status_code) == (200, 429, 200)
    assert len(letters) == 2


@pytest.mark.asyncio
async def test_a_switched_off_form_takes_no_request(client, two_tenants, letters, monkeypatch):
    monkeypatch.setattr(auth_routes, 'CONNECT_REQUESTS_ENABLED', False)

    response = await client.post('/auth/connect-request', json=REQUEST)

    assert response.status_code == 503
    assert letters == []


@pytest.mark.asyncio
@pytest.mark.parametrize(('mail_leaves_the_server', 'status', 'mailed'), [(True, 200, 1), (False, 503, 0)])
async def test_in_production_a_request_is_taken_only_when_its_letter_can_reach_a_reader(
    client, two_tenants, letters, monkeypatch, mail_leaves_the_server, status, mailed
):
    monkeypatch.setattr(auth_routes, 'IS_PRODUCTION', True)
    monkeypatch.setattr(auth_routes, 'email_is_deliverable', lambda: mail_leaves_the_server)

    response = await client.post('/auth/connect-request', json=REQUEST)

    assert response.status_code == status
    assert len(letters) == mailed


@pytest.mark.asyncio
@pytest.mark.parametrize('only_a_synthetic_admin', [False, True])
async def test_with_no_platform_admin_inbox_to_read_it_a_request_is_refused(
    client, auth_db, letters, only_a_synthetic_admin
):
    if only_a_synthetic_admin:
        auth_db.add(_platform_admin(62, 'bootstrap@portal.local'))
        await auth_db.commit()

    response = await client.post('/auth/connect-request', json=REQUEST)

    assert response.status_code == 503
    assert letters == []


@pytest.mark.asyncio
async def test_a_letter_that_did_not_leave_is_an_error_the_visitor_sees(client, two_tenants, monkeypatch):
    def refuse(to, subject, body):
        raise OSError('smtp is down')

    monkeypatch.setattr(auth_service, 'send_auth_email', refuse)

    response = await client.post('/auth/connect-request', json=REQUEST)

    assert response.status_code == 502
    # The failure names no part of the request: the detail is printed by clients and lands in support notes.
    assert 'Соколова' not in response.text and '900' not in response.text
