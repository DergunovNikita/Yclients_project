"""Read-only check that a YClients application token (JWT) can read everything the portal reads.

YClients switches partner tokens off on 2027-01-25: every method the sync and the dashboard call then needs
the application token, sent alone as ``Authorization: Bearer <jwt>`` to the partner host. This script asks each
of those methods once per branch for a single day and prints only the HTTP status and the number of rows — never
the rows themselves and never the token. It writes nothing and does not touch the database.

An application reads a branch only after it is connected to it. With ``--partner-token-file`` and
``--application-id`` the script first asks the marketplace, with the partner token, where the application is
installed, and prints the fields of that connection record (its own status, not branch data);
``--connection-only`` stops there. The marketplace knows an application by its number (the digits in the
application's link); the ``application_id`` claim inside an application token is a different, UUID identifier.

Tokens are read from files or from ``YCLIENTS_APP_TOKEN`` / ``YCLIENTS_PARTNER_TOKEN``, never from the command
line (which would leave them in the shell history and in ``ps``). Branch ids are YClients ids
(``companies.external_id``).

Run: ``python -m scripts.check_yclients_access --token-file ~/.yclients_app_token --company-ids 111,222``
"""
from __future__ import annotations

import argparse
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import jwt
import requests

from clock import utcnow
from yclients_api import YClientsAPI, partner_headers

# The host the sync itself uses in the JWT scheme; the marketplace methods live at its root, not under /api/v1.
BASE_URL = YClientsAPI.APP_BASE_URL
ROOT_URL = BASE_URL.removesuffix('/api/v1')
TOKEN_ENV = 'YCLIENTS_APP_TOKEN'
PARTNER_TOKEN_ENV = 'YCLIENTS_PARTNER_TOKEN'
# Well under the documented limit of 5 requests a second per address.
REQUEST_PAUSE_SECONDS = 0.5
TIMEOUT_SECONDS = 30
NOTE_LIMIT = 150
# A refused token fails every method the same way: the remaining requests would only spend the rate limit.
STOP_STATUSES = (None, 401)
# A connection record may carry the notification key the marketplace stores for a branch.
SECRET_FIELD_MARKERS = ('key', 'token', 'secret', 'hash', 'password')


@dataclass(frozen=True)
class Check:
    label: str
    path: str
    params: dict = field(default_factory=dict)
    base: str = BASE_URL


@dataclass(frozen=True)
class Outcome:
    check: Check
    status: int | None
    ok: bool
    rows: int | None
    note: str


GROUPS_CHECK = Check('Сети и филиалы', 'groups')
# `/groups` answers an application token with an empty list; its branches are the ones this method lists.
MY_COMPANIES_CHECK = Check('Мои филиалы', 'companies', {'my': 1, 'show_groups': 1})


def company_checks(company_id: int, day: date) -> list[Check]:
    """One request per method the sync client and the dashboard analytics call for a branch.

    Dated lists ask for one day and one page; the undated ones (clients, goods) for a single row: the answer
    only has to prove access, and the less personal data travels the better.
    """
    window = {'start_date': day.isoformat(), 'end_date': day.isoformat()}
    one_page = {'page': 1, 'count': YClientsAPI.MAX_PER_PAGE, **window}
    one_row = {'page': 1, 'count': 1}
    return [
        Check('Категории услуг', f'company/{company_id}/service_categories'),
        Check('Услуги', f'company/{company_id}/services'),
        Check('Сотрудники', f'company/{company_id}/staff'),
        Check('Клиенты', f'clients/{company_id}', one_row),
        Check('Кассы', f'accounts/{company_id}'),
        Check('Категории товаров', f'company/{company_id}/goods_categories/0'),
        Check('Товары', f'goods/{company_id}', one_row),
        Check('Записи', f'records/{company_id}', one_page),
        Check('Оплаты', f'transactions/{company_id}', one_page),
        Check('Товарные операции', f'storages/transactions/{company_id}', one_page),
        Check('Отзывы', f'comments/{company_id}/', one_page),
        Check('Графики сотрудников', f'company/{company_id}/staff/schedule', window),
        Check(
            'Аналитика',
            f'company/{company_id}/analytics/overall/',
            {'date_from': day.isoformat(), 'date_to': day.isoformat()},
        ),
    ]


def connection_checks(app_id: int, company_ids: list[int]) -> list[Check]:
    """Marketplace methods that say where the application is installed; they live outside ``/api/v1``."""
    return [
        Check(
            'Филиалы, подключившие приложение',
            f'marketplace/application/{app_id}/salons',
            {'page': 1, 'count': 100},
            base=ROOT_URL,
        ),
        *(
            Check(
                f'Подключение в филиале {company_id}',
                f'marketplace/salon/{company_id}/application/{app_id}',
                base=ROOT_URL,
            )
            for company_id in company_ids
        ),
    ]


def describe_token(token: str) -> str:
    """What the token says about itself, signature unchecked: its expiry day and claim names, never the values."""
    try:
        # Unverified on purpose (the scanner's finding is accepted): the script only prints the expiry day and the
        # claim names of a token its owner has just issued; YClients checks the signature on every request. The
        # marker works only as the line right above the call.
        # nosemgrep: python.jwt.security.unverified-jwt-decode.unverified-jwt-decode
        claims = jwt.decode(token, options={'verify_signature': False})
    except jwt.PyJWTError:
        return 'не похож на JWT — проверьте, что в файле новый токен'
    expires = claims.get('exp')
    if isinstance(expires, int | float) and not isinstance(expires, bool):
        expiry = f'действует до {datetime.fromtimestamp(expires, UTC).date().isoformat()}'
    else:
        expiry = 'срок действия не указан'
    return f'{expiry}; поля: {", ".join(sorted(claims))}'


def _refusal_text(body: object, token: str) -> str:
    meta = body.get('meta') if isinstance(body, dict) else None
    message = meta.get('message') if isinstance(meta, dict) else None
    if not message:
        return 'ответ без пояснения'
    return str(message).replace(token, '***')[:NOTE_LIMIT]


def probe(session: requests.Session, token: str, check: Check) -> tuple[Outcome, object]:
    """Ask one method once. Returns the outcome and the answer's `data`, which the caller must not print."""
    headers = {**partner_headers(token), 'User-Agent': YClientsAPI._UA}
    try:
        response = session.get(
            f'{check.base}/{check.path}', headers=headers, params=check.params, timeout=TIMEOUT_SECONDS
        )
    except requests.RequestException as exc:
        # Only the class: the text of a requests error can quote the request.
        return Outcome(check, None, False, None, exc.__class__.__name__), None
    try:
        body = response.json()
    except ValueError:
        body = None
    data = body.get('data') if isinstance(body, dict) else None
    ok = response.status_code == 200 and isinstance(body, dict) and body.get('success') is True
    rows = len(data) if isinstance(data, list) else None
    note = '' if ok else _refusal_text(body, token)
    return Outcome(check, response.status_code, ok, rows, note), data


def _print_outcome(outcome: Outcome) -> None:
    mark = '✓' if outcome.ok else '✗'
    status = outcome.status if outcome.status is not None else 'нет ответа'
    rows = f', строк: {outcome.rows}' if outcome.rows is not None else ''
    note = f' — {outcome.note}' if outcome.note else ''
    print(f'  {mark} {outcome.check.label}: {status}{rows}{note}')


def _connection_summary(data: object, token: str) -> str:
    """The plain fields of an application's connection record, without anything that looks like a secret."""
    status = data.get('connection_status') if isinstance(data, dict) else None
    if not isinstance(status, dict):
        return ''
    parts = [
        f'{key}={value}'
        for key, value in sorted(status.items())
        if isinstance(value, str | int | float | bool)
        and not any(marker in key.lower() for marker in SECRET_FIELD_MARKERS)
    ]
    return ', '.join(parts).replace(token, '***')[:NOTE_LIMIT]


def run_connection_checks(
    session: requests.Session,
    partner_token: str,
    app_id: int,
    company_ids: list[int],
    pause: float = REQUEST_PAUSE_SECONDS,
) -> list[Outcome]:
    outcomes = []
    for check in connection_checks(app_id, company_ids):
        time.sleep(pause)
        outcome, data = probe(session, partner_token, check)
        outcomes.append(outcome)
        _print_outcome(outcome)
        summary = _connection_summary(data, partner_token)
        if summary:
            print(f'    {summary}')
        if outcome.status in STOP_STATUSES:
            print('  Токен партнёра не принят или адрес недоступен — остальные филиалы не спрашивались.')
            break
    return outcomes


def _listed_company_ids(companies: object) -> set[int]:
    rows = companies if isinstance(companies, list) else []
    return {company.get('id') for company in rows if isinstance(company, dict)}


def run_checks(
    session: requests.Session,
    token: str,
    company_ids: list[int],
    day: date,
    pause: float = REQUEST_PAUSE_SECONDS,
) -> list[Outcome]:
    outcome, _groups = probe(session, token, GROUPS_CHECK)
    outcomes = [outcome]
    _print_outcome(outcome)
    if outcome.status in STOP_STATUSES:
        print('  Токен не принят или адрес недоступен — филиалы не проверялись.')
        return outcomes
    time.sleep(pause)
    outcome, companies = probe(session, token, MY_COMPANIES_CHECK)
    outcomes.append(outcome)
    _print_outcome(outcome)
    if outcome.ok:
        listed = _listed_company_ids(companies)
        print(
            f'  филиалов, к которым подключено приложение: {len(listed)}, из запрошенных найдено: '
            f'{len(listed & set(company_ids))} из {len(company_ids)}'
        )
    # A refused list does not decide the branches: each is still asked method by method.
    for company_id in company_ids:
        print(f'\nФилиал {company_id}')
        for check in company_checks(company_id, day):
            time.sleep(pause)
            outcome, _data = probe(session, token, check)
            outcomes.append(outcome)
            _print_outcome(outcome)
    return outcomes


def read_token(token_file: str | None, env: str = TOKEN_ENV) -> str:
    if token_file:
        token = Path(token_file).expanduser().read_text(encoding='utf-8').strip()
    else:
        token = os.environ.get(env, '').strip()
    if not token:
        raise SystemExit(f'Нет токена: передайте файл с токеном или переменную {env}')
    return token


def _company_ids(value: str) -> list[int]:
    try:
        ids = [int(item) for item in value.split(',') if item.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError('ids must be integers separated by commas') from exc
    if not ids:
        raise argparse.ArgumentTypeError('at least one id is required')
    return list(dict.fromkeys(ids))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Check what a YClients application token can read')
    parser.add_argument('--token-file', help=f'File holding the token (otherwise the {TOKEN_ENV} variable)')
    parser.add_argument(
        '--company-ids', required=True, type=_company_ids, help='YClients branch ids separated by commas'
    )
    parser.add_argument('--day', type=date.fromisoformat, help='Day to ask dated lists for (default: yesterday, UTC)')
    parser.add_argument(
        '--partner-token-file',
        help=f'File holding the partner token: also ask where the application is installed (or {PARTNER_TOKEN_ENV})',
    )
    parser.add_argument(
        '--application-id', type=int, help='Marketplace number of the application (the digits in its link)'
    )
    parser.add_argument(
        '--connection-only', action='store_true', help='Ask only where the application is installed, no branch data'
    )
    args = parser.parse_args(argv)
    args.ask_connection = bool(args.connection_only or args.partner_token_file or args.application_id)
    if args.ask_connection and args.application_id is None:
        parser.error('--application-id is required to ask where the application is installed')
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Both tokens are read before the first request: a missing file must not stop the run halfway.
    token = None if args.connection_only else read_token(args.token_file)
    partner_token = read_token(args.partner_token_file, PARTNER_TOKEN_ENV) if args.ask_connection else None
    day = args.day or utcnow().date() - timedelta(days=1)
    print(f'Адрес: {ROOT_URL}')
    outcomes: list[Outcome] = []
    with requests.Session() as session:
        if partner_token:
            print(f'Токен партнёра: {describe_token(partner_token)}')
            print('\nПодключение приложения к филиалам')
            outcomes += run_connection_checks(session, partner_token, args.application_id, args.company_ids)
        if token:
            print(f'\nТокен приложения: {describe_token(token)}')
            print(f'День для записей, оплат, товаров, отзывов, графиков и аналитики: {day.isoformat()}')
            outcomes += run_checks(session, token, args.company_ids, day)
    failed = sum(1 for outcome in outcomes if not outcome.ok)
    print(f'\nИтог: прошло {len(outcomes) - failed} из {len(outcomes)}')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
