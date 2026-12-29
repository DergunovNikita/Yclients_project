"""Tests for the YClients HTTP client retry hardening."""

import pytest
import requests

from datetime import date, timedelta

from yclients_api import YClientsAPI


def test_configured_cap_bounds_a_large_retry_after():
    # urllib3's default retry_after_max is 6h; a hostile 1-hour 429 header must collapse to the configured max,
    # also on the Retry that urllib3 rebuilds between attempts.
    api = YClientsAPI('token', 'login', 'password', retry_after_max=45)
    retry = api.session.get_adapter('https://api.yclients.com').max_retries
    assert retry.parse_retry_after('3600') == 45
    assert retry.parse_retry_after('5') == 5
    assert retry.new().parse_retry_after('3600') == 45


def test_paginated_fetch_raises_on_page_failure():
    api = YClientsAPI('token', 'login', 'password')
    calls = []

    def fake_get(_url, params):
        calls.append(params['page'])
        if params['page'] == 1:
            return {'data': [{'id': 1}] * api.MAX_PER_PAGE, 'meta': {'total_count': api.MAX_PER_PAGE + 1}}
        return None

    api._get = fake_get

    with pytest.raises(RuntimeError, match='page 2'):
        api._get_all_pages('https://api.example.test/items')

    assert calls == [1, 2]


@pytest.mark.parametrize(
    ('payload', 'message'),
    [
        ({'success': False, 'data': []}, 'success=false'),
        ({'success': True}, 'no data field'),
        ({'success': True, 'data': {'id': 1}}, 'non-list data'),
    ],
)
def test_paginated_fetch_rejects_malformed_success_payload(payload, message):
    api = YClientsAPI('token', 'login', 'password')
    api._get = lambda _url, _params: payload

    with pytest.raises(RuntimeError, match=message):
        api._get_all_pages('https://api.example.test/items')


@pytest.mark.parametrize(
    'method_name',
    [
        'get_records',
        'get_financial_transactions',
        'get_goods_transactions',
        'get_comments',
    ],
)
def test_transactional_paginated_endpoints_return_none_on_auth_failure(method_name):
    api = YClientsAPI('token', 'login', 'password')
    api.authenticate = lambda: False

    assert getattr(api, method_name)('1') is None


@pytest.mark.parametrize('method_name', ['get_services', 'get_staff_schedule'])
def test_snapshot_endpoints_preserve_successful_empty_lists(method_name):
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api._get = lambda *_args, **_kwargs: {'success': True, 'data': []}

    method = getattr(api, method_name)
    args = ('1', '2025-01-01', '2025-01-31') if method_name == 'get_staff_schedule' else ('1',)
    assert method(*args) == []


DATED_METHODS = [
    'get_records',
    'get_financial_transactions',
    'get_goods_transactions',
    'get_comments',
]


def test_dated_fetch_keeps_a_quiet_range_to_a_single_request():
    """A range that fits one page has no boundary to lose rows across."""
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    windows = []

    def fake_get(_url, params):
        windows.append((params['start_date'], params['end_date']))
        return {'success': True, 'data': [{'id': 1}]}

    api._get = fake_get
    items = api.get_financial_transactions('1', start_date='2000-01-01', end_date='2026-09-02')

    # A decade before the branch opened must not be walked month by month.
    assert windows == [('2000-01-01', '2026-09-02')]
    assert items == [{'id': 1}]


@pytest.mark.parametrize('method_name', DATED_METHODS)
def test_dated_fetch_splits_a_range_that_needs_more_than_one_page(method_name):
    """A multi-page response drops rows at the page boundary, so it is split instead."""
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api.MAX_PER_PAGE = 2

    def fake_get(_url, params):
        window = (params['start_date'], params['end_date'])
        span = date.fromisoformat(window[1]) - date.fromisoformat(window[0])
        # Only a single-day range fits one page; anything wider spills over.
        rows = 1 if span.days == 0 else 3
        return {'success': True, 'data': [{'id': f'{window[0]}:{n}'} for n in range(rows)][
            (params['page'] - 1) * api.MAX_PER_PAGE: params['page'] * api.MAX_PER_PAGE
        ]}

    api._get = fake_get
    items = getattr(api, method_name)('1', start_date='2026-07-01', end_date='2026-07-04')

    # Only the single-day leaves contribute; wider probes are discarded, not merged.
    assert sorted(item['id'] for item in items) == [
        '2026-07-01:0', '2026-07-02:0', '2026-07-03:0', '2026-07-04:0',
    ]


def test_dated_fetch_reads_only_one_page_before_deciding_to_split():
    """Probing must not download rows that the split throws away."""
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api.MAX_PER_PAGE = 2
    pages_by_window = {}

    def fake_get(_url, params):
        window = (params['start_date'], params['end_date'])
        pages_by_window.setdefault(window, []).append(params['page'])
        span = date.fromisoformat(window[1]) - date.fromisoformat(window[0])
        rows = 1 if span.days == 0 else 6
        return {'success': True, 'data': [{'id': f'{window[0]}:{n}'} for n in range(rows)][
            (params['page'] - 1) * api.MAX_PER_PAGE: params['page'] * api.MAX_PER_PAGE
        ]}

    api._get = fake_get
    api.get_financial_transactions('1', start_date='2026-07-01', end_date='2026-07-02')

    assert pages_by_window[('2026-07-01', '2026-07-02')] == [1]


def test_a_single_day_busier_than_one_page_is_read_in_full_and_reported_incomplete():
    """A day cannot be split further, so its pages are taken as they come; callers that purge must be told."""
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api.MAX_PER_PAGE = 2
    rows = [{'id': n} for n in range(3)]

    api._get = lambda _url, params: {'success': True, 'data': rows[
        (params['page'] - 1) * api.MAX_PER_PAGE: params['page'] * api.MAX_PER_PAGE
    ]}
    items = api.get_financial_transactions('1', start_date='2026-07-01', end_date='2026-07-01')

    assert [item['id'] for item in items] == [0, 1, 2]
    assert api.last_dated_fetch_complete is False


def test_dated_fetch_without_both_bounds_keeps_a_single_request():
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    calls = []

    def fake_get(_url, params):
        calls.append(params)
        return {'success': True, 'data': [{'id': 1}]}

    api._get = fake_get
    assert api.get_financial_transactions('1') == [{'id': 1}]
    assert api.get_financial_transactions('1', start_date='2026-07-01') == [{'id': 1}]

    assert len(calls) == 2
    assert 'start_date' not in calls[0] and 'end_date' not in calls[0]
    assert calls[1]['start_date'] == '2026-07-01' and 'end_date' not in calls[1]


def test_dated_fetch_drops_a_row_repeated_across_one_day_pages():
    """A day too busy to split can still serve the same row on two of its pages."""
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api.MAX_PER_PAGE = 2
    pages = {1: [{'id': 'a'}, {'id': 'b'}], 2: [{'id': 'b'}, {'id': 'c'}], 3: []}

    api._get = lambda _url, params: {'success': True, 'data': pages[params['page']]}
    items = api.get_financial_transactions('1', start_date='2026-07-01', end_date='2026-07-01')

    assert [item['id'] for item in items] == ['a', 'b', 'c']


def test_dated_fetch_keeps_payloads_that_carry_no_id():
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api._get = lambda _url, _params: {'success': True, 'data': [{'title': 'x'}, {'title': 'y'}]}

    items = api.get_comments('1', start_date='2026-07-01', end_date='2026-07-31')

    assert items == [{'title': 'x'}, {'title': 'y'}]


def test_dated_fetch_stops_when_requests_grow_without_new_rows():
    """If the endpoint ignores the date filter, splitting must fail instead of looping.

    Deliberately runs on the real constants: overriding them here would prove only that
    the check reads its own settings, leaving a raised ceiling free to ship green.
    """
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    calls = []
    # One full page of the same rows for every window, as an unfiltered endpoint answers.
    page = [{'id': n} for n in range(api.MAX_PER_PAGE)]

    def fake_get(_url, params):
        calls.append(params)
        # Finite only so that a disabled guard fails this test instead of hanging it.
        if len(calls) > 2000:
            return {'success': True, 'data': []}
        return {'success': True, 'data': page}

    api._get = fake_get

    with pytest.raises(RuntimeError, match='date filter'):
        api.get_financial_transactions('1', start_date='2000-01-01', end_date='2026-12-31')

    assert len(calls) <= 2000

    # The budget does not outlive the failed fetch: the same client reads the next window normally.
    api._get = lambda _url, _params: {'success': True, 'data': [{'id': 1}]}
    assert api.get_comments('1', start_date='2026-07-01', end_date='2026-07-31') == [{'id': 1}]


def test_fetch_reports_itself_complete_when_every_piece_fits_one_page():
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api.last_dated_fetch_complete = False
    api._get = lambda _url, _params: {'success': True, 'data': [{'id': 1}]}

    api.get_financial_transactions('1', start_date='2026-07-01', end_date='2026-07-31')

    # The flag describes the latest window, not every window the client ever read.
    assert api.last_dated_fetch_complete is True


def test_a_day_that_exactly_fills_one_page_is_not_reported_incomplete():
    """Filling the probe is not the same as spilling past it — one page loses nothing."""
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    api.MAX_PER_PAGE = 2
    rows = [{'id': 1}, {'id': 2}]

    api._get = lambda _url, params: {'success': True, 'data': rows[
        (params['page'] - 1) * api.MAX_PER_PAGE: params['page'] * api.MAX_PER_PAGE
    ]}
    items = api.get_financial_transactions('1', start_date='2026-07-01', end_date='2026-07-01')

    assert [item['id'] for item in items] == [1, 2]
    assert api.last_dated_fetch_complete is True


@pytest.mark.parametrize(
    ('days', 'rows_per_day', 'shape'),
    [
        (90, 25, 'flat'),        # a 90-day refresh window at a real branch's density
        (9490, 8, 'flat'),       # the default 2000-01-01 floor, mostly empty years
        (3170, 25, 'clustered'), # the same volume packed into one weekday in seven
    ],
)
def test_honest_workloads_stay_well_inside_the_split_budget(days, rows_per_day, shape):
    """The guard must bound a broken endpoint without ever firing on a real branch.

    A budget calibrated too small would fail every full sync of a real branch.
    """
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'authenticated'
    start = date(2000, 1, 1)

    rows_by_day = {}
    for offset in range(days):
        day = start + timedelta(days=offset)
        if shape == 'clustered':
            count = rows_per_day * 7 if offset % 7 == 0 else 0
        else:
            count = rows_per_day
        if count:
            rows_by_day[day.isoformat()] = count

    def fake_get(_url, params):
        window_start = date.fromisoformat(params['start_date'])
        window_end = date.fromisoformat(params['end_date'])
        rows = []
        for day_iso, count in rows_by_day.items():
            day = date.fromisoformat(day_iso)
            if window_start <= day <= window_end:
                rows.extend({'id': f'{day_iso}:{n}'} for n in range(count))
        page = params['page']
        return {'success': True, 'data': rows[
            (page - 1) * api.MAX_PER_PAGE: page * api.MAX_PER_PAGE
        ]}

    api._get = fake_get
    items = api.get_financial_transactions(
        '1', start_date=start.isoformat(),
        end_date=(start + timedelta(days=days - 1)).isoformat(),
    )

    assert len(items) == sum(rows_by_day.values())
    assert len(items) == len({item['id'] for item in items})
    assert api.last_dated_fetch_complete is True


class _Response:
    def __init__(self, status_code=200, json_error=False, payload=None):
        self.status_code = status_code
        self.text = 'not json'
        self._json_error = json_error
        self._payload = payload

    def json(self):
        if self._json_error:
            raise ValueError('no json')
        return self._payload


def test_authenticate_returns_false_on_a_non_json_reply():
    api = YClientsAPI('token', 'login', 'password')
    api.session.post = lambda *_a, **_k: _Response(200, json_error=True)

    assert api.authenticate() is False
    assert api.user_token is None


def test_get_reads_a_non_json_200_as_a_soft_refusal():
    """A maintenance stub answering 200 with HTML must read like a 5xx, not crash the step."""
    api = YClientsAPI('token', 'login', 'password', request_delay=0)
    api.user_token = 'user'
    api.session.get = lambda *_a, **_k: _Response(200, json_error=True)

    assert api._get('https://example.test/x') is None


SNAPSHOT_GETTERS = [
    ('get_groups', ()),
    ('get_service_categories', ('1',)),
    ('get_services', ('1',)),
    ('get_staff', ('1',)),
    ('get_accounts', ('1',)),
    ('get_good_categories', ('1',)),
    ('get_staff_schedule', ('1', '2025-01-01', '2025-01-31')),
]


@pytest.mark.parametrize(('method', 'args'), SNAPSHOT_GETTERS)
def test_every_snapshot_getter_reads_a_malformed_answer_as_no_data(method, args):
    """sync_staff fires every CRM row missing from the list, so a bad answer must read as 'no data'."""
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'user'
    api._get = lambda *_a, **_k: {'success': True, 'data': {'id': 1}}

    assert getattr(api, method)(*args) is None


@pytest.mark.parametrize(
    'bad_payload',
    [{'success': False, 'data': []}, {'data': []}, {'success': True}, {'success': True, 'data': {'id': 1}}],
)
def test_snapshot_getter_rejects_each_kind_of_bad_answer(bad_payload):
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'user'
    api._get = lambda *_a, **_k: bad_payload

    assert api.get_staff('1') is None


def test_snapshot_getter_returns_the_list_of_a_valid_answer():
    api = YClientsAPI('token', 'login', 'password')
    api.user_token = 'user'
    api._get = lambda *_a, **_k: {'success': True, 'data': [{'id': 1}]}

    assert api.get_staff('1') == [{'id': 1}]


def test_undated_pagination_stops_when_a_page_repeats_known_rows():
    """An endpoint that ignores `page` would otherwise re-read the same rows forever."""
    api = YClientsAPI('token', 'login', 'password')
    pages = []

    def fake_get(_url, params):
        pages.append(params['page'])
        return {'success': True, 'data': [{'id': i} for i in range(api.MAX_PER_PAGE)]}

    api._get = fake_get

    with pytest.raises(RuntimeError, match='repeated rows'):
        api._get_all_pages('https://api.example.test/clients/1')

    assert pages == [1, 2]


def test_undated_pagination_has_a_hard_page_cap(monkeypatch):
    api = YClientsAPI('token', 'login', 'password')
    monkeypatch.setattr(api, 'MAX_PLAIN_PAGES', 3)
    counter = {'next': 0}

    def fake_get(_url, params):
        start = counter['next']
        counter['next'] += api.MAX_PER_PAGE
        return {'success': True, 'data': [{'id': start + i} for i in range(api.MAX_PER_PAGE)]}

    api._get = fake_get

    with pytest.raises(RuntimeError, match='more than 3 pages'):
        api._get_all_pages('https://api.example.test/goods/1')


def test_undated_pagination_still_reads_distinct_pages_to_the_end():
    api = YClientsAPI('token', 'login', 'password')
    pages = {
        1: [{'id': i} for i in range(api.MAX_PER_PAGE)],
        2: [{'id': 1000 + i} for i in range(5)],
    }
    api._get = lambda _url, params: {'success': True, 'data': pages[params['page']]}

    assert len(api._get_all_pages('https://api.example.test/clients/1')) == api.MAX_PER_PAGE + 5


def test_undated_pagination_tolerates_a_short_last_page_that_overlaps_the_previous_one():
    """A row added while the listing is read shifts the offsets, so the last page can repeat one known id."""
    api = YClientsAPI('token', 'login', 'password')
    pages = {
        1: [{'id': i} for i in range(api.MAX_PER_PAGE)],
        2: [{'id': api.MAX_PER_PAGE - 1}],
    }
    api._get = lambda _url, params: {'success': True, 'data': pages[params['page']]}

    assert len(api._get_all_pages('https://api.example.test/clients/1')) == api.MAX_PER_PAGE + 1


class _AuthResponse:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


@pytest.mark.parametrize(
    ('body', 'authenticated'),
    [
        ({'success': True, 'data': {'user_token': 'abc'}}, True),
        ({'success': True, 'data': {}}, False),
        ({'success': True, 'data': {'user_token': None}}, False),
        ({'success': True, 'data': None}, False),
        ({'success': True, 'data': []}, False),
        ({'success': True}, False),
        ({'success': False, 'data': {'user_token': 'abc'}}, False),
        # The ETL reads any truthy `success`; the analytics layer insists on `is True` (see its own test).
        ({'success': 1, 'data': {'user_token': 'abc'}}, True),
        (['not', 'a', 'dict'], False),
    ],
)
def test_authenticate_succeeds_only_with_a_user_token(body, authenticated):
    api = YClientsAPI('token', 'login', 'password')
    api.session.post = lambda *args, **kwargs: _AuthResponse(body)

    assert api.authenticate() is authenticated
    assert api.user_token == ('abc' if authenticated else None)


def test_the_etl_client_sends_the_headers_the_api_expects_with_its_browser_user_agent():
    """The login and every later call carry the same Accept/Content-Type and the ETL's own User-Agent.

    Catches a header helper shared with the analytics layer dropping the User-Agent the ETL has always sent, or
    sending the bare partner token on a call that needs the user token too.
    """
    api = YClientsAPI('partner', 'login', 'password', request_delay=0)
    sent = {}

    def fake_post(url, headers, json, timeout):
        sent['login'] = (url, headers, json)
        return _AuthResponse({'success': True, 'data': {'user_token': 'user'}})

    def fake_get(url, headers, params, timeout):
        sent['call'] = headers
        return _AuthResponse({'success': True, 'data': []})

    api.session.post = fake_post
    api.session.get = fake_get

    assert api.authenticate() is True
    api._get('https://api.example.test/x')

    common = {
        'Accept': 'application/vnd.yclients.v2+json',
        'Content-Type': 'application/json',
        'User-Agent': YClientsAPI._UA,
    }
    assert sent['login'][2] == {'login': 'login', 'password': 'password'}
    assert sent['login'][1] == {'Authorization': 'Bearer partner', **common}
    assert sent['call'] == {'Authorization': 'Bearer partner, User user', **common}


class _StatusResponse(_AuthResponse):
    def __init__(self, status_code, body=None):
        super().__init__(body if body is not None else {'success': True, 'data': []})
        self.status_code = status_code
        self.text = ''


def test_an_application_token_travels_alone_to_the_partner_host():
    """The JWT scheme: no login call, no `User` part, the new host — and the old scheme is untouched without it.

    Catches the application token being sent as a partner token with a user token glued on (YClients answers 401),
    a login attempt the new host no longer serves, or the old mode silently moving to the new host.
    """
    api = YClientsAPI('', '', '', request_delay=0, app_token='app-jwt')
    sent = []

    def fake_get(url, headers, params=None, timeout=None):
        sent.append((url, headers))
        return _StatusResponse(200)

    def no_login(*_args, **_kwargs):
        raise AssertionError('the JWT scheme has no login call')

    api.session.get = fake_get
    api.session.post = no_login

    assert api.authenticate() is True
    assert api.get_services('7') == []

    assert [url for url, _headers in sent] == [
        'https://partner-api.yclients.ru/api/v1/groups',
        'https://partner-api.yclients.ru/api/v1/company/7/services',
    ]
    for _url, headers in sent:
        assert headers['Authorization'] == 'Bearer app-jwt'
        assert headers['User-Agent'] == YClientsAPI._UA
    assert YClientsAPI('partner', 'login', 'password').base_url == YClientsAPI.BASE_URL


@pytest.mark.parametrize(('status_code', 'accepted'), [(200, True), (403, True), (401, False)])
def test_an_application_token_is_refused_only_by_not_authorized(status_code, accepted):
    """A 403 on the network list is a missing right, not a bad token: the branches decide on their own steps."""
    api = YClientsAPI('', '', '', app_token='app-jwt')
    api.session.get = lambda *args, **kwargs: _StatusResponse(status_code)

    assert api.authenticate() is accepted


def test_an_unreachable_host_does_not_pass_for_an_accepted_application_token():
    api = YClientsAPI('', '', '', app_token='app-jwt')

    def unreachable(*_args, **_kwargs):
        raise requests.ConnectionError('boom')

    api.session.get = unreachable

    assert api.authenticate() is False


def _my_company(company_id, main, *networks):
    """A row of `/companies?my=1&show_groups=1` as YClients sends it: the networks come keyed by id."""
    return {
        'id': company_id, 'title': f'Branch {company_id}', 'timezone': 3, 'timezone_name': 'Europe/Moscow',
        'main_group_id': main, 'main_group': {'id': main, 'title': f'Net {main}'},
        'groups': {str(network): {'id': network, 'title': f'Net {network}'} for network in networks},
    }


def test_an_application_token_reads_its_networks_from_the_branches_it_is_connected_to():
    """`/groups` is empty for an application token: without another source the sync would know no branch and a new
    network could not be connected. Each branch is in several networks at once (a franchise-wide one included) and
    must land in one: a branch that joined the network later stays with the rest of it, not in a network of its own."""
    api = YClientsAPI('', '', '', app_token='app-jwt')
    asked = []
    companies = [
        _my_company(11, 100, 7, 100),
        _my_company(12, 100, 7, 100),
        _my_company(13, 300, 7, 100, 300),  # joined network 100 later: its own main network is 300
        _my_company(14, 400, 400),  # another network altogether
    ]

    def fake_get(url, headers, params=None, timeout=None):
        asked.append((url, params))
        return _StatusResponse(200, {'success': True, 'data': companies, 'meta': []})

    api.session.get = fake_get

    groups = api.get_groups()

    assert [(url, params['my']) for url, params in asked] == [('https://partner-api.yclients.ru/api/v1/companies', 1)]
    assert {group['id']: [company['id'] for company in group['companies']] for group in groups} == {
        100: [11, 12, 13], 400: [14],
    }
    assert (groups[0]['title'], groups[0]['companies'][0]) == (
        'Net 100', {'id': 11, 'title': 'Branch 11', 'timezone': 'Europe/Moscow'},
    )


def test_a_failed_listing_of_the_branches_of_a_token_is_a_failure_not_an_empty_network():
    api = YClientsAPI('', '', '', app_token='app-jwt')
    api.session.get = lambda *args, **kwargs: _StatusResponse(500)

    assert api.get_groups() is None


def _token_networks(companies):
    api = YClientsAPI('', '', '', app_token='app-jwt', request_delay=0)
    api.session.get = lambda url, headers, params=None, timeout=None: _StatusResponse(
        200, {'success': True, 'data': companies, 'meta': []}
    )
    groups = api.get_groups()
    return groups and {group['id']: [company['id'] for company in group['companies']] for group in groups}


def test_branches_with_no_shared_main_network_stay_in_their_own():
    """Two branches that only share the franchise-wide network (nobody's main one) are two networks, not one filed
    under the franchise; and the answer may carry the networks as a list or the ids as text."""
    first = {
        'id': '21', 'title': 'A', 'main_group_id': 500,
        'groups': [{'id': 7, 'title': 'F'}, {'id': 500, 'title': 'N'}],
    }
    second = _my_company(22, 600, 7, 600)
    without_main = {'id': 23, 'title': 'C', 'groups': {'7': {'id': 7, 'title': 'F'}}}

    assert _token_networks([first, second, without_main]) == {500: [21], 600: [22], 7: [23]}


def test_a_listing_with_an_id_that_is_not_a_number_is_a_failure_not_a_crash():
    """`get_groups()` answers None on a failed read and its callers rely on it: an exception here would be a 500 in
    the wizard and a traceback in the sync instead of a failed step."""
    broken = _my_company(31, 100, 100) | {'main_group_id': 'not-a-number'}

    assert _token_networks([broken]) is None
