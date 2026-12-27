"""Credential routes in the JWT scheme: a credential that is one application token, and the way back to a login."""

import pytest
import pytest_asyncio
from sqlalchemy import select

from conftest import issue_access_token
from models import YClientsCredential
from yclients_credentials import decrypt_secret

APP_TOKEN = 'application-jwt-secret'
LOGIN = {'partner_token': 'partner', 'login': 'login', 'password': 'password'}
CREDENTIALS_URL = '/auth/admin/yclients-credentials'


class _FakeYClients:
    """Stands in for the YClients client: accepts one application token or one login and records each build."""

    built: list[tuple] = []

    def __init__(self, partner_token, login, password, app_token=None):
        self.secrets = (partner_token, login, password, app_token)
        _FakeYClients.built.append(self.secrets)

    def authenticate(self):
        return self.secrets[3] == APP_TOKEN or self.secrets[:3] == ('partner', 'login', 'password')


@pytest_asyncio.fixture
async def owner(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    monkeypatch.setattr('data_sources.YClientsAPI', _FakeYClients)
    _FakeYClients.built = []
    return {'Authorization': f'Bearer {await issue_access_token(auth_db, 1, "owner")}'}


@pytest.mark.asyncio
async def test_a_credential_is_created_and_checked_on_an_application_token_alone(owner, client, auth_db):
    """No partner token, no login: the token is the whole credential, and it never comes back in a response."""
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN, 'company_ids': [1]}
    )

    assert created.status_code == 200
    data = created.json()['data']
    assert (data['has_app_token'], data['has_login'], data['has_password']) == (True, False, False)
    assert APP_TOKEN not in created.text
    stored = (await auth_db.execute(select(YClientsCredential))).scalar_one()
    assert stored.partner_token_encrypted is None
    assert decrypt_secret(stored.app_token_encrypted) == APP_TOKEN

    checked = await client.post(f"{CREDENTIALS_URL}/{data['id']}/test", headers=owner)

    assert checked.status_code == 200
    assert _FakeYClients.built == [('', '', '', APP_TOKEN)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize('secrets', [{}, {'login': 'login', 'password': 'password'}, {'partner_token': 'partner'}])
async def test_half_a_scheme_is_refused_before_yclients_is_asked(owner, client, secrets):
    """A login without its partner token (or the reverse) cannot authenticate: not worth a call, nor a stored row."""
    created = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', **secrets, 'company_ids': [1]})
    tested = await client.post(f'{CREDENTIALS_URL}/test', headers=owner, json=secrets)

    assert (created.status_code, tested.status_code) == (422, 400)
    assert _FakeYClients.built == []


@pytest.mark.asyncio
async def test_the_only_secret_of_a_credential_cannot_be_removed(owner, client):
    """Removing the token is the way back to the login; with no login behind it, it would leave a dead credential."""
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN, 'company_ids': [1]}
    )
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"

    refused = await client.patch(credential_url, headers=owner, json={'app_token': ''})

    assert refused.status_code == 400
    listed = (await client.get(CREDENTIALS_URL, headers=owner)).json()['data']
    assert [item['has_app_token'] for item in listed] == [True]


@pytest.mark.asyncio
async def test_removing_the_token_returns_a_credential_with_a_login_to_the_old_scheme(owner, client):
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN, **LOGIN, 'company_ids': [1]}
    )
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"

    removed = await client.patch(credential_url, headers=owner, json={'app_token': ''})
    checked = await client.post(f'{credential_url}/test', headers=owner)

    assert (removed.status_code, checked.status_code) == (200, 200)
    assert [item['has_app_token'] for item in removed.json()['data']] == [False]
    # Created on the token; after the removal the same credential is checked on its login, with no token at all.
    assert _FakeYClients.built == [('partner', 'login', 'password', APP_TOKEN), ('partner', 'login', 'password', None)]
