"""The application-token access check: what it sends, what it prints, and that it covers the sync client.

The script is run against the live YClients API with a real token, so the properties that matter are that the
token goes only where it should, never reaches the output, and that a refusal cannot pass for success.
"""
import inspect
from datetime import date

import jwt

import scripts.check_yclients_access as access_check
from yclients_api import YClientsAPI

TOKEN = 'application-token-value'
DAY = date(2026, 12, 20)


class _Response:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError('not json')
        return self._body


class _Session:
    """Stands in for requests.Session: records every call and answers from `answer(path)`."""

    def __init__(self, answer):
        self.calls = []
        self._answer = answer

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append((url, headers, params))
        return self._answer(url.removeprefix(f'{access_check.BASE_URL}/'))


def _granted(_path):
    return _Response(200, {'success': True, 'data': []})


def _refused(status, message='Forbidden'):
    return _Response(status, {'success': False, 'data': None, 'meta': {'message': message}})


def test_every_request_carries_only_the_application_token_to_the_partner_host():
    session = _Session(_granted)

    access_check.run_checks(session, TOKEN, [7], DAY, pause=0)

    assert len(session.calls) > 1
    for url, headers, _params in session.calls:
        assert url.startswith('https://partner-api.yclients.ru/api/v1/')
        # The old scheme appended `, User <user token>`; the application token travels alone.
        assert headers['Authorization'] == f'Bearer {TOKEN}'


def test_a_refused_method_fails_the_run_and_the_token_never_reaches_the_output(tmp_path, monkeypatch, capsys):
    token_file = tmp_path / 'token'
    token_file.write_text(f'{TOKEN}\n', encoding='utf-8')

    def answer(path):
        if path.startswith('transactions/'):
            return _refused(403, f'no rights for {TOKEN}')
        return _granted(path)

    monkeypatch.setattr(access_check.requests, 'Session', lambda: _Session(answer))
    monkeypatch.setattr(access_check.time, 'sleep', lambda _seconds: None)

    exit_code = access_check.main(['--token-file', str(token_file), '--company-ids', '7', '--day', DAY.isoformat()])

    assert exit_code == 1
    assert TOKEN not in capsys.readouterr().out


def test_a_rejected_token_stops_before_the_branches_are_asked():
    session = _Session(lambda _path: _refused(401, 'Необходима авторизация'))

    outcomes = access_check.run_checks(session, TOKEN, [7, 8], DAY, pause=0)

    assert len(session.calls) == 1
    assert [outcome.ok for outcome in outcomes] == [False]


def test_a_refused_network_list_does_not_skip_the_branches():
    """An application token may read a branch and still be refused the network list: the branches decide."""

    def answer(path):
        return _refused(403) if path == 'groups' else _granted(path)

    session = _Session(answer)

    outcomes = access_check.run_checks(session, TOKEN, [7], DAY, pause=0)

    assert not outcomes[0].ok
    assert len(outcomes) > 1
    assert all(outcome.ok for outcome in outcomes[1:])


def test_a_page_that_is_not_json_is_a_refusal():
    """A maintenance page answers 200 with HTML; it must not read as access granted."""
    session = _Session(lambda _path: _Response(200, None))

    outcomes = access_check.run_checks(session, TOKEN, [7], DAY, pause=0)

    assert not any(outcome.ok for outcome in outcomes)


def test_the_token_description_names_claims_without_their_values():
    token = jwt.encode({'exp': 1830000000, 'partner': 'claim-value-to-hide'}, 'k' * 32, algorithm='HS256')

    description = access_check.describe_token(token)

    assert 'claim-value-to-hide' not in description
    assert 'partner' in description


def test_a_token_that_is_not_a_jwt_is_described_instead_of_raising():
    assert TOKEN not in access_check.describe_token(TOKEN)


def _sync_client_paths() -> set[str]:
    """Every path the sync client requests, collected by calling each of its `get_*` methods once."""
    api = YClientsAPI('partner', 'login', 'password', request_delay=0)
    api.user_token = 'user'
    seen: set[str] = set()

    def fake_get(url, params=None):
        seen.add(url.removeprefix(f'{api.base_url}/'))
        return {'success': True, 'data': []}

    api._get = fake_get
    arguments = {'company_id': '7', 'start_date': DAY.isoformat(), 'end_date': DAY.isoformat()}
    for name, method in inspect.getmembers(api, inspect.ismethod):
        if name.startswith('get_'):
            parameters = inspect.signature(method).parameters
            method(**{key: value for key, value in arguments.items() if key in parameters})
    return seen


def test_the_check_asks_every_method_the_sync_client_reads():
    """A sync step added later must be added to the check too, or its missing right shows up only in production."""
    probed = {access_check.GROUPS_CHECK.path} | {check.path for check in access_check.company_checks(7, DAY)}

    assert _sync_client_paths() <= probed
