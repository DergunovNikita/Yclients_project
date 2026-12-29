"""Credential routes in the JWT scheme: a credential that is one application token, and the way back to a login."""

import pytest
import pytest_asyncio
from sqlalchemy import select

from conftest import issue_access_token
from data_sources import APP_NOT_CONNECTED_DETAIL
from models import PortalAuditEvent, YClientsCredential
from yclients_credentials import decrypt_secret, new_credential

APP_TOKEN = 'application-jwt-secret'
LOGIN = {'partner_token': 'partner', 'login': 'login', 'password': 'password'}
CREDENTIALS_URL = '/auth/admin/yclients-credentials'


class _FakeYClients:
    """Stands in for the YClients client: accepts one application token or one login and records each build."""

    built: list[tuple] = []
    # YClients ids of the branches the application is connected to: all an application token can list or read.
    connected: list[int] = [1, 2]

    def __init__(self, partner_token, login, password, app_token=None):
        self.secrets = (partner_token, login, password, app_token)
        _FakeYClients.built.append(self.secrets)

    def authenticate(self):
        return self.secrets[3] == APP_TOKEN or self.secrets[:3] == ('partner', 'login', 'password')

    def get_groups(self):
        companies = [{'id': company_id, 'title': f'Branch {company_id}'} for company_id in self.connected]
        return [{'id': 1, 'title': 'G1', 'companies': companies}] if companies else []


@pytest_asyncio.fixture
async def owner(auth_db, monkeypatch):
    monkeypatch.setattr('auth_deps.AUTH_REQUIRE_LOGIN', True)
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'test-encryption-key')
    monkeypatch.setattr('data_sources.YClientsAPI', _FakeYClients)
    _FakeYClients.built = []
    monkeypatch.setattr(_FakeYClients, 'connected', [1, 2])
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


async def _stored_schemes(client, owner) -> list[bool]:
    return [item['has_app_token'] for item in (await client.get(CREDENTIALS_URL, headers=owner)).json()['data']]


@pytest.mark.asyncio
async def test_a_working_credential_moves_to_a_token_only_after_yclients_accepts_it(owner, client):
    """The cut-over itself. From the save on every run goes by the token and the stored login is not tried, so a
    mistyped token must be refused at the save, not found by the next sync."""
    created = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', **LOGIN, 'company_ids': [1]})
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"

    refused = await client.patch(credential_url, headers=owner, json={'app_token': 'mistyped'})

    assert refused.status_code == 400
    assert await _stored_schemes(client, owner) == [False]

    moved = await client.patch(credential_url, headers=owner, json={'app_token': APP_TOKEN})
    checked = await client.post(f'{credential_url}/test', headers=owner)

    assert (moved.status_code, checked.status_code) == (200, 200)
    assert await _stored_schemes(client, owner) == [True]
    assert _FakeYClients.built == [
        ('partner', 'login', 'password', None),  # created on its login
        ('', '', '', 'mistyped'),
        ('', '', '', APP_TOKEN),  # asked before the save
        ('', '', '', APP_TOKEN),  # the saved credential is checked by its token, the login is not sent
    ]


@pytest.mark.asyncio
async def test_spaces_instead_of_a_token_do_not_remove_the_stored_one(owner, client):
    """Only an empty string asks to go back to the login; a slip of the keyboard must not drop a token that
    YClients shows once."""
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN, **LOGIN, 'company_ids': [1]}
    )

    refused = await client.patch(
        f"{CREDENTIALS_URL}/{created.json()['data']['id']}", headers=owner, json={'app_token': '   '}
    )

    assert refused.status_code == 422
    assert await _stored_schemes(client, owner) == [True]


@pytest.mark.asyncio
async def test_a_token_alone_links_the_branches_its_application_is_connected_to(owner, client):
    created = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN})

    assert created.status_code == 200
    assert created.json()['data']['company_ids'] == [1, 2]


@pytest.mark.asyncio
async def test_a_token_whose_application_is_connected_nowhere_is_refused_not_saved_empty(
    owner, client, auth_db, monkeypatch,
):
    """YClients accepts a token before its application is connected to a branch: saved then, the credential would
    have no branches, sync nothing and still look connected."""
    monkeypatch.setattr(_FakeYClients, 'connected', [])

    created = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN})

    assert created.status_code == 400
    assert created.json()['detail'] == APP_NOT_CONNECTED_DETAIL
    assert (await auth_db.execute(select(YClientsCredential))).all() == []


@pytest.mark.asyncio
async def test_a_token_is_refused_while_its_application_is_missing_from_a_branch_of_the_credential(
    owner, client, monkeypatch,
):
    """Such a token is valid, and every run would then fail on that branch with 403 while the credential looks
    healthy: the save and the check both name the branch instead."""
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', **LOGIN, 'company_ids': [1, 2]}
    )
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"
    monkeypatch.setattr(_FakeYClients, 'connected', [1])

    refused = await client.patch(credential_url, headers=owner, json={'app_token': APP_TOKEN})

    assert refused.status_code == 400
    assert refused.json()['detail'].endswith('[2]')
    assert await _stored_schemes(client, owner) == [False]

    # Saved while connected everywhere, then the application is taken off a branch: the check says which one, and
    # the credential is not marked as needing a new token.
    monkeypatch.setattr(_FakeYClients, 'connected', [1, 2])
    assert (await client.patch(credential_url, headers=owner, json={'app_token': APP_TOKEN})).status_code == 200
    monkeypatch.setattr(_FakeYClients, 'connected', [1])

    checked = await client.post(f'{credential_url}/test', headers=owner)

    assert checked.status_code == 400
    assert checked.json()['detail'].endswith('[2]')
    listed = (await client.get(CREDENTIALS_URL, headers=owner)).json()['data']
    assert [(item['has_app_token'], item['needs_reauth']) for item in listed] == [(True, False)]


@pytest.mark.asyncio
async def test_a_credential_left_without_secrets_can_still_be_renamed_and_switched_off(owner, client, auth_db):
    """The «no secrets left» refusal guards a change of secrets; applied to every edit it would leave such a row
    (a token-only credential after a rolled-back release) impossible to switch off."""
    stranded = new_credential(1, 'Stranded', '', '', '')
    auth_db.add(stranded)
    await auth_db.commit()

    edited = await client.patch(
        f'{CREDENTIALS_URL}/{stranded.id}', headers=owner, json={'title': 'Switched off', 'is_active': False}
    )

    assert edited.status_code == 200
    assert [(item['title'], item['is_active']) for item in edited.json()['data']] == [('Switched off', False)]


@pytest.mark.asyncio
async def test_the_connection_check_is_not_an_oracle_for_the_branches_of_another_tenant(owner, client, two_tenants):
    """The «not connected» refusal names YClients ids. Asked about a branch of another tenant before the tenant check,
    it would tell an owner which salons the platform serves: an existing id answered 400 with its number, a missing
    one 403."""
    created = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', **LOGIN, 'company_ids': [1]})
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"
    _FakeYClients.built = []

    new = {'title': 'X', 'app_token': APP_TOKEN}
    answers = [
        await client.post(CREDENTIALS_URL, headers=owner, json={**new, 'company_ids': [3]}),
        await client.post(CREDENTIALS_URL, headers=owner, json={**new, 'company_ids': [99]}),
        await client.patch(credential_url, headers=owner, json={'app_token': APP_TOKEN, 'company_ids': [1, 3]}),
    ]

    assert [answer.status_code for answer in answers] == [403, 403, 403]
    assert _FakeYClients.built == []  # refused before YClients is asked anything
    assert await _stored_schemes(client, owner) == [False]


@pytest.mark.asyncio
async def test_a_branch_added_to_a_token_credential_must_be_connected_too(owner, client, monkeypatch):
    """The token stays, a branch is ticked that its application is not connected to: every run would fail on that
    branch with 403 while the credential looks healthy."""
    monkeypatch.setattr(_FakeYClients, 'connected', [1])
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN, 'company_ids': [1]}
    )
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"

    refused = await client.patch(credential_url, headers=owner, json={'company_ids': [1, 2]})

    assert refused.status_code == 400
    assert refused.json()['detail'].endswith('[2]')
    listed = (await client.get(CREDENTIALS_URL, headers=owner)).json()['data']
    assert [item['company_ids'] for item in listed] == [[1]]


@pytest.mark.asyncio
async def test_a_token_credential_is_edited_without_asking_yclients_when_no_branch_is_added(owner, client, monkeypatch):
    """Renaming, switching off or unticking a branch must work while YClients is down or the token has expired:
    asked on every edit, a credential with a dead token could not even be switched off."""
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN, 'company_ids': [1, 2]}
    )
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"
    monkeypatch.setattr(_FakeYClients, 'authenticate', lambda self: False)
    _FakeYClients.built = []

    edited = await client.patch(
        credential_url, headers=owner, json={'title': 'Paused', 'is_active': False, 'company_ids': [1]}
    )

    assert edited.status_code == 200
    assert [(item['title'], item['is_active'], item['company_ids']) for item in edited.json()['data']] == [
        ('Paused', False, [1]),
    ]
    assert _FakeYClients.built == []


@pytest.mark.asyncio
async def test_the_audit_tells_an_unconnected_application_from_a_rejected_token(owner, client, auth_db, monkeypatch):
    """Both refusals are a failed update: without the reason the trail of «why did the save fail» reads the same."""
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', **LOGIN, 'company_ids': [1, 2]}
    )
    credential_url = f"{CREDENTIALS_URL}/{created.json()['data']['id']}"
    monkeypatch.setattr(_FakeYClients, 'connected', [1])

    await client.patch(credential_url, headers=owner, json={'app_token': 'mistyped'})
    await client.patch(credential_url, headers=owner, json={'app_token': APP_TOKEN})
    monkeypatch.setattr(_FakeYClients, 'connected', [])
    await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Second', 'app_token': APP_TOKEN})

    failed = ['yclients_credentials.update_failed', 'yclients_credentials.create_failed']
    rows = (
        await auth_db.execute(
            select(PortalAuditEvent.action, PortalAuditEvent.metadata_json)
            .where(PortalAuditEvent.action.in_(failed))
            .order_by(PortalAuditEvent.id)
        )
    ).all()
    assert [(action.rsplit('.', 1)[-1], (metadata or {}).get('reason')) for action, metadata in rows] == [
        ('update_failed', None),
        ('update_failed', 'application_not_connected'),
        ('create_failed', 'application_not_connected'),
    ]


@pytest.mark.asyncio
async def test_a_stored_token_that_cannot_be_read_says_so_when_a_branch_is_added(owner, client, monkeypatch):
    """After a lost or rotated encryption key the token is unreadable; answered as «authentication failed» with a
    500, the owner would go and reissue a token in YClients that was never the problem."""
    monkeypatch.setattr(_FakeYClients, 'connected', [1])
    created = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Main', 'app_token': APP_TOKEN, 'company_ids': [1]}
    )
    monkeypatch.setenv('PORTAL_CREDENTIALS_ENCRYPTION_KEY', 'another-key')

    refused = await client.patch(
        f"{CREDENTIALS_URL}/{created.json()['data']['id']}", headers=owner, json={'company_ids': [1, 2]}
    )
    checked = await client.post(f"{CREDENTIALS_URL}/{created.json()['data']['id']}/test", headers=owner)

    assert refused.json()['detail'] == checked.json()['detail']


async def _branches_by_title(client, owner) -> dict[str, list[int]]:
    listed = (await client.get(CREDENTIALS_URL, headers=owner)).json()['data']
    return {item['title']: item['company_ids'] for item in listed}


@pytest.mark.asyncio
async def test_the_same_token_saved_as_a_second_credential_is_refused_and_the_first_keeps_its_branches(
    owner, client, auth_db,
):
    """Saved, the second one took every branch: the first stayed active with none, and the login it stores (the way
    back from the token) was tied to nothing."""
    await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', **LOGIN, 'app_token': APP_TOKEN})

    refused = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Again', 'app_token': APP_TOKEN})

    assert refused.status_code == 409
    assert refused.json()['detail'].endswith('"Main"')
    assert await _branches_by_title(client, owner) == {'Main': [1, 2]}
    # Who tried and when is what an incident is read from afterwards.
    reasons = (
        await auth_db.execute(
            select(PortalAuditEvent.metadata_json)
            .where(PortalAuditEvent.action == 'yclients_credentials.create_failed')
        )
    ).scalars().all()
    assert [(metadata or {}).get('reason') for metadata in reasons] == ['branches_held']


@pytest.mark.asyncio
async def test_a_credential_that_is_switched_off_gives_its_branches_to_a_new_one(owner, client):
    """The way to replace secrets where there is no edit («Sources»): the old one stays stored until the new one
    is accepted, and without this the only order left would be to delete it first."""
    old = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Old', **LOGIN})
    await client.patch(f"{CREDENTIALS_URL}/{old.json()['data']['id']}", headers=owner, json={'is_active': False})

    created = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'New', 'app_token': APP_TOKEN})

    assert created.status_code == 200
    assert await _branches_by_title(client, owner) == {'Old': [], 'New': [1, 2]}


@pytest.mark.asyncio
async def test_a_new_credential_is_refused_a_named_branch_that_another_one_holds(owner, client):
    await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', **LOGIN, 'company_ids': [1]})

    refused = await client.post(
        CREDENTIALS_URL, headers=owner, json={'title': 'Second', **LOGIN, 'company_ids': [1, 2]}
    )

    assert refused.status_code == 409
    assert len(_FakeYClients.built) == 1, 'a refusal known beforehand does not send the secrets to YClients'
    assert await _branches_by_title(client, owner) == {'Main': [1]}


@pytest.mark.asyncio
async def test_a_new_credential_gets_the_branches_nobody_holds_and_a_named_move_still_works(owner, client):
    """A branch opened later comes with a credential of its own; a move between two is asked for by name."""
    await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Main', **LOGIN, 'company_ids': [1]})

    created = await client.post(CREDENTIALS_URL, headers=owner, json={'title': 'Second', 'app_token': APP_TOKEN})

    assert created.status_code == 200
    assert await _branches_by_title(client, owner) == {'Main': [1], 'Second': [2]}

    moved = await client.patch(
        f"{CREDENTIALS_URL}/{created.json()['data']['id']}", headers=owner, json={'company_ids': [1, 2]}
    )

    assert moved.status_code == 200
    assert await _branches_by_title(client, owner) == {'Main': [], 'Second': [1, 2]}
