"""Yandex Pay by day: the shift attribution of cashless payments and the by-day editor."""

from datetime import date, datetime, time, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import auth_deps
import payment_methods
import reports_payments
import yandex_pay_daily
from auth_service import create_access_token, hash_password
from conftest import new_session_row
from dashboard_filters import DateRange
from dashboard_reports import REPORT_REGISTRY
from dashboard_service import ACCOUNT_TYPE_BUCKETS, fetch_revenue_by_account_type
from models import (
    AccountCatalog,
    Company,
    FinancialTransaction,
    Group,
    ManualPaymentAmount,
    ManualPaymentDailyAmount,
    PortalAccount,
    PortalAuditEvent,
    PortalBranch,
    PortalMetricVisibility,
    PortalUser,
    PortalUserBranch,
    Staff,
    StaffSchedule,
)
from payment_methods import DAILY_ENTRY_FROM, fetch_yandex_pay_daily_entries
from report_common import format_day, format_rubles, month_label
from report_helpers import note_titles, notes_titled
from reports_payments import (
    NOTE_ABOVE_CASHLESS_OF_DAY,
    NOTE_BEFORE_DAILY_ENTRY,
    NOTE_METHODOLOGY,
    NOTE_MISSING_DAYS,
    NOTE_MISSING_MONTHS,
    NOTE_NO_DATA,
    NOTE_NOT_COUNTED,
    NOTE_OFF_SHIFT,
    NOTE_SHIFTS_WITHOUT_ENTRY,
    NOTE_UNATTRIBUTED,
)
from yandex_pay_daily import fetch_yandex_pay_shift_facts, save_yandex_pay_daily

FROZEN_NOW = datetime(2026, 12, 15, 12, 0)
DAY = date(2026, 12, 3)
EDITOR = '/dashboard/payments/yandex_pay_daily'
USER_IDS = {'owner': 1, 'branch_admin': 2, 'manager': 3, 'admin': 4, 'barber': 5, 'demo': 6}
ADMIN_A, ADMIN_B, BARBER, MIRROR = 14, 16, 15, 18
CASHLESS = ACCOUNT_TYPE_BUCKETS[1]
# Every title a report of this module can carry: a title is a fixed name, never a sentence with the figures in it.
NOTE_TITLES = {value for name, value in vars(reports_payments).items() if name.startswith('NOTE_')}
PASSWORD_HASH = hash_password('Passw0rd12345!')


@pytest.fixture(autouse=True)
def frozen_login(monkeypatch, freeze_now):
    freeze_now(FROZEN_NOW)
    monkeypatch.setattr(auth_deps, 'AUTH_REQUIRE_LOGIN', True)


def _user(user_id, role, **extra):
    return PortalUser(
        id=user_id, portal_account_id=1, email=f'user{user_id}@example.com', password_hash=PASSWORD_HASH,
        full_name=f'{role} name', role=role, is_active=True, email_verified_at=datetime(2026, 1, 1),
        created_at=datetime(2026, 1, 1), **extra,
    )


@pytest_asyncio.fixture
async def seeded(async_session):
    """Branch 1 with administrators A (the `admin` login) and B, a barber and a portal mirror row; branch 2 apart."""
    async_session.add_all([
        Group(id=1, title='G'),
        PortalAccount(id=1, label='Tenant', created_at=datetime(2026, 1, 1)),
        Company(id=1, title='Alpha', group_id=1),
        Company(id=2, title='Beta', group_id=1),
    ])
    await async_session.flush()
    async_session.add_all([
        *[PortalBranch(portal_account_id=1, company_id=company) for company in (1, 2)],
        *[
            _user(user_id, 'owner' if role == 'demo' else role, is_demo=role == 'demo')
            for role, user_id in USER_IDS.items()
        ],
        *[PortalUserBranch(user_id=user, company_id=1) for user in (2, 3, 4, 5)],
        *[new_session_row(user_id, session_id=user_id) for user_id in USER_IDS.values()],
        Staff(id=ADMIN_A, name='Anna', position='Администратор', company_id=1, portal_user_id=4),
        Staff(id=ADMIN_B, name='Bella', position='Администратор', company_id=1),
        Staff(id=BARBER, name='Boris', position='Барбер', company_id=1, portal_user_id=5),
        Staff(id=MIRROR, name='Owner mirror', position='owner', company_id=1, source_type='portal'),
        Staff(id=20, name='Carla', position='Администратор', company_id=2),
        AccountCatalog(company_id=1, account_id=10, title='Касса', type=0, updated_at=FROZEN_NOW),
        AccountCatalog(company_id=1, account_id=11, title='Эквайринг', type=1, updated_at=FROZEN_NOW),
    ])
    await async_session.commit()
    return async_session


def _pay(fact_id, hour_utc, amount, day=DAY, account=11):
    return FinancialTransaction(
        id=fact_id, company_id=1, date=datetime(day.year, day.month, day.day, hour_utc), amount=amount,
        account_id=account, sold_item_type='goods_transaction', master_id=BARBER,
    )


def _shift(staff_id, slot_from, slot_to, day=DAY):
    return StaffSchedule(
        company_id=1, staff_id=staff_id, date=day, slot_from=time(slot_from), slot_to=time(slot_to)
    )


async def _facts(session, start=DAY, end=DAY):
    return await fetch_yandex_pay_shift_facts(session, start, end, [1], factual_at=FROZEN_NOW)


async def _cashless(session, start=DAY, end=DAY):
    buckets = await fetch_revenue_by_account_type(session, DateRange(start, end), [1], FROZEN_NOW)
    return buckets.get(1, {}).get(CASHLESS, 0.0)


# --- shift attribution (UTC hours: Moscow is +3) ---------------------------------------


@pytest.mark.asyncio
async def test_a_payment_goes_to_the_administrator_on_shift_and_barbers_get_nothing(seeded):
    seeded.add_all([
        _pay(1, 9, 100.0), _pay(2, 9, 55.0, account=10),
        _shift(ADMIN_A, 10, 22), _shift(BARBER, 10, 22),
    ])
    await seeded.commit()

    facts = await _facts(seeded)

    assert facts.base == {(1, DAY, ADMIN_A): 100.0}
    assert facts.cashless == {(1, DAY): 100.0} and facts.unattributed == {}
    assert facts.administrators[(1, DAY)] == {ADMIN_A, ADMIN_B}


@pytest.mark.asyncio
async def test_overlapping_shifts_split_equally(seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22)])
    await seeded.commit()

    assert (await _facts(seeded)).base == {(1, DAY, ADMIN_A): 50.0, (1, DAY, ADMIN_B): 50.0}


@pytest.mark.asyncio
async def test_different_slots_split_by_the_time_of_the_payment_in_branch_time(seeded):
    # 08:00 UTC = 11:00 Moscow (A, 10-16); 15:00 UTC = 18:00 Moscow (B, 16-22).
    seeded.add_all([
        _pay(1, 8, 100.0), _pay(2, 15, 70.0), _shift(ADMIN_A, 10, 16), _shift(ADMIN_B, 16, 22),
    ])
    await seeded.commit()

    assert (await _facts(seeded)).base == {(1, DAY, ADMIN_A): 100.0, (1, DAY, ADMIN_B): 70.0}


@pytest.mark.asyncio
async def test_a_payment_outside_every_slot_is_shared_by_the_shifts_of_that_day(seeded):
    seeded.add_all([_pay(1, 5, 100.0), _shift(ADMIN_A, 10, 16), _shift(ADMIN_B, 16, 22)])  # 08:00 Moscow
    await seeded.commit()

    assert (await _facts(seeded)).base == {(1, DAY, ADMIN_A): 50.0, (1, DAY, ADMIN_B): 50.0}


@pytest.mark.asyncio
async def test_without_an_administrator_shift_the_payment_is_unattributed(seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(BARBER, 10, 22)])
    await seeded.commit()

    facts = await _facts(seeded)

    assert facts.base == {} and facts.unattributed == {(1, DAY): 100.0}


@pytest.mark.asyncio
async def test_bases_and_the_unattributed_part_add_up_to_the_cashless_bucket(seeded):
    other = date(2026, 12, 4)
    seeded.add_all([
        _pay(1, 8, 100.1), _pay(2, 9, 33.33), _pay(3, 15, 70.7), _pay(4, 2, 12.0),
        _pay(5, 9, 40.0, day=other),  # a day without any shift
        _shift(ADMIN_A, 10, 16), _shift(ADMIN_B, 10, 22), _shift(ADMIN_B, 16, 22),
    ])
    await seeded.commit()

    facts = await _facts(seeded, DAY, other)

    for day in (DAY, other):
        attributed = sum(value for (_, base_day, _), value in facts.base.items() if base_day == day)
        total = attributed + facts.unattributed.get((1, day), 0.0)
        assert total == pytest.approx(await _cashless(seeded, day, day))
        assert total == pytest.approx(facts.cashless[(1, day)])
    assert facts.unattributed == {(1, other): 40.0}


@pytest.mark.asyncio
async def test_a_shift_across_midnight_covers_a_payment_after_local_midnight(seeded):
    # 22:00 UTC on the 3rd = 01:00 Moscow on the 4th: still the shift that began on the 3rd at 20:00.
    seeded.add_all([_pay(1, 22, 100.0), _shift(ADMIN_A, 20, 4), _shift(ADMIN_B, 4, 20)])
    await seeded.commit()

    assert (await _facts(seeded)).base == {(1, DAY, ADMIN_A): 100.0}


@pytest.mark.asyncio
async def test_days_before_daily_entry_are_not_distributed(seeded):
    last_monthly_day = date(2026, 10, 31)
    seeded.add_all([_pay(1, 9, 100.0, day=last_monthly_day), _shift(ADMIN_A, 10, 22, day=last_monthly_day)])
    await seeded.commit()

    facts = await _facts(seeded, last_monthly_day, last_monthly_day)

    assert facts.base == {} and facts.cashless == {} and facts.unattributed == {}


@pytest.mark.asyncio
async def test_by_moment_adds_up_to_the_same_bucket(seeded):
    seeded.add_all([_pay(1, 8, 100.0), _pay(2, 15, 70.0), _pay(3, 9, 5.0, account=10)])
    await seeded.commit()

    by_moment = await fetch_revenue_by_account_type(seeded, DateRange(DAY, DAY), [1], FROZEN_NOW, by_moment=True)

    cashless = {moment: buckets[CASHLESS] for (_, moment), buckets in by_moment.items() if buckets[CASHLESS]}
    assert cashless == {datetime(2026, 12, 3, 8): 100.0, datetime(2026, 12, 3, 15): 70.0}
    assert sum(cashless.values()) == await _cashless(seeded)


# --- editor ------------------------------------------------------------------------------


def _auth(role):
    user_id = USER_IDS[role]
    return {'Authorization': f'Bearer {create_access_token(user_id, "owner" if role == "demo" else role, 0, user_id)}'}


@pytest_asyncio.fixture
async def client(seeded, client):
    """The shared client, with this module's data in place before the first request."""
    return client


async def _get(client, role='owner', day=DAY, expect=200, **params):
    response = await client.get(EDITOR, headers=_auth(role), params={'day': day.isoformat(), **params})
    assert response.status_code == expect, response.text
    return response.json()['data'] if expect == 200 else response


async def _save(client, items, role='owner', day=DAY, **extra):
    return await client.post(
        EDITOR, headers=_auth(role), json={'day': day.isoformat(), 'items': items, **extra}
    )


def _rows(data):
    return {row['staff_id']: row for row in data['rows']}


def _item(staff_id, value, previous=None, company_id=1):
    return {'company_id': company_id, 'staff_id': staff_id, 'value': value, 'previous_value': previous}


async def _stored(session):
    rows = (await session.execute(select(ManualPaymentDailyAmount))).scalars().all()
    return sorted((row.staff_id, row.day, float(row.amount)) for row in rows)


async def _audits(session):
    return (await session.execute(
        select(PortalAuditEvent).where(PortalAuditEvent.action == 'manual_payment.updated')
    )).scalars().all()


@pytest.mark.asyncio
async def test_owner_sees_administrators_with_shift_flag_and_the_share_of_their_shift_cashless(client, seeded):
    seeded.add_all([_pay(1, 9, 1000.0), _shift(ADMIN_A, 10, 22)])
    await seeded.commit()
    assert (await _save(client, [_item(ADMIN_A, 250.0)])).status_code == 200

    data = await _get(client, company_id=1)

    rows = _rows(data)
    assert set(rows) == {ADMIN_A, ADMIN_B}  # barber and mirror rows are not on the sheet
    assert (rows[ADMIN_A]['on_shift'], rows[ADMIN_B]['on_shift']) == (True, False)
    assert (rows[ADMIN_A]['cashless_shift'], rows[ADMIN_A]['share_pct']) == (1000.0, 25.0)
    assert (rows[ADMIN_B]['value'], rows[ADMIN_B]['share_pct']) == (None, None)
    assert data['daily_from'] == DAILY_ENTRY_FROM.isoformat() and data['money_visible'] is True
    assert (data['total_value'], data['month_total_value'], rows[ADMIN_A]['month_value']) == (250.0, 250.0, 250.0)


@pytest.mark.asyncio
async def test_access_by_role(client, seeded):
    assert (await _get(client, 'branch_admin'))['money_visible'] is True
    assert (await _get(client, 'manager', expect=403)).status_code == 403
    # A barber owns a staff row, so like the manual-fact editors they get an empty sheet, and typing is refused.
    assert (await _get(client, 'barber'))['rows'] == []
    assert (await _save(client, [_item(BARBER, 5.0)], role='barber')).status_code == 400

    seeded.add(PortalMetricVisibility(
        portal_account_id=1, role='manager', visible_codes=['yandex_pay'], updated_at=FROZEN_NOW
    ))
    await seeded.commit()
    manager = await _get(client, 'manager')
    assert manager['money_visible'] is True and 'cashless_shift' in manager['rows'][0]

    # An administrator enters their own row and, by default, sees no money columns.
    own = await _get(client, 'admin')
    assert [row['staff_id'] for row in own['rows']] == [ADMIN_A]
    assert own['money_visible'] is False
    assert not {'cashless_shift', 'share_pct'} & own['rows'][0].keys()
    assert (await _get(client, 'admin', expect=403, staff_id=ADMIN_B)).status_code == 403

    seeded.add(PortalMetricVisibility(
        portal_account_id=1, role='admin', visible_codes=['yandex_pay'], updated_at=FROZEN_NOW
    ))
    await seeded.commit()
    assert 'share_pct' in (await _get(client, 'admin'))['rows'][0]


@pytest.mark.asyncio
async def test_an_administrator_writes_only_their_own_row(client, seeded):
    foreign = await _save(client, [_item(ADMIN_B, 10.0)], role='admin')
    assert foreign.status_code == 403

    own = await _save(client, [_item(ADMIN_A, 10.0)], role='admin')
    assert own.status_code == 200
    assert 'cashless_shift' not in own.json()['data']['rows'][0]
    assert await _stored(seeded) == [(ADMIN_A, DAY, 10.0)]


@pytest.mark.asyncio
async def test_demo_reads_but_cannot_write(client, seeded):
    assert (await _get(client, 'demo'))['rows']
    refused = await _save(client, [_item(ADMIN_A, 10.0)], role='demo')
    assert refused.status_code == 403
    assert await _stored(seeded) == []


@pytest.mark.asyncio
async def test_days_outside_the_entry_range(client, seeded):
    future = await _get(client, day=date(2026, 12, 16), expect=400)
    assert 'day' in future.json()['detail']
    assert (await _save(client, [_item(ADMIN_A, 1.0)], day=date(2026, 12, 16))).status_code == 400

    old = await _get(client, day=date(2026, 10, 31))
    assert (old['editable'], old['rows']) == (False, [])
    refused = await _save(client, [_item(ADMIN_A, 1.0)], day=date(2026, 10, 31))
    assert refused.status_code == 400
    assert await _stored(seeded) == []
    assert (await _get(client, day=date(2026, 11, 1)))['editable'] is True


@pytest.mark.asyncio
async def test_save_rounds_half_up_signs_the_row_and_audits(client, seeded):
    saved = await _save(client, [_item(ADMIN_A, 100.005), _item(ADMIN_B, 0.0)])

    assert saved.status_code == 200, saved.text
    assert await _stored(seeded) == [(ADMIN_A, DAY, 100.01), (ADMIN_B, DAY, 0.0)]  # a zero is a value
    rows = _rows(saved.json()['data'])
    assert (rows[ADMIN_A]['updated_by'], rows[ADMIN_A]['updated_by_name']) == (1, 'owner name')
    event = (await _audits(seeded))[0]
    assert (event.target_type, event.target_id) == ('manual_payment_daily', DAY.isoformat())
    assert event.metadata_json['rows'] == [
        {'company_id': 1, 'staff_id': ADMIN_A, 'old': None, 'new': 100.01},
        {'company_id': 1, 'staff_id': ADMIN_B, 'old': None, 'new': 0.0},
    ]


@pytest.mark.asyncio
async def test_unchanged_rows_keep_their_author_and_a_blind_save_writes_nothing(client, seeded):
    await _save(client, [_item(ADMIN_A, 600.0)], role='owner')
    first = _rows(await _get(client))[ADMIN_A]

    rows = (await _get(client))['rows']
    blind = await _save(client, [_item(r['staff_id'], r['value'], r['value']) for r in rows], role='branch_admin')
    assert blind.status_code == 200
    assert len(await _audits(seeded)) == 1

    saved = await _save(client, [_item(ADMIN_A, 600.0, 600.0), _item(ADMIN_B, 7.0, None)], role='branch_admin')
    rows = _rows(saved.json()['data'])
    assert (rows[ADMIN_A]['updated_by'], rows[ADMIN_A]['updated_at']) == (1, first['updated_at'])
    assert rows[ADMIN_B]['updated_by'] == 2


@pytest.mark.asyncio
async def test_a_stale_previous_value_refuses_the_whole_batch(client, seeded):
    await _save(client, [_item(ADMIN_A, 500.0)])

    stale = await _save(client, [_item(ADMIN_B, 10.0), _item(ADMIN_A, 700.0, 400.0)])

    assert stale.status_code == 409
    assert stale.json()['detail'] == 'Value was changed by someone else; reload and try again'
    assert await _stored(seeded) == [(ADMIN_A, DAY, 500.0)]
    assert len(await _audits(seeded)) == 1


@pytest.mark.asyncio
async def test_an_edit_of_a_row_cleared_meanwhile_is_a_conflict(client, seeded):
    """The editor showed 500, a colleague cleared it: with no row left, only the comparison with what is stored
    refuses the edit, and without it the save would insert 700 over a value nobody saw."""
    await _save(client, [_item(ADMIN_A, 500.0)])
    await _save(client, [_item(ADMIN_A, None, 500.0)])

    late = await _save(client, [_item(ADMIN_A, 700.0, 500.0)])

    assert late.status_code == 409
    assert await _stored(seeded) == []


@pytest.mark.asyncio
async def test_a_row_without_previous_value_is_a_row_shown_empty(client, seeded):
    """No lock value reads as an empty cell: it may fill one, it may not replace a stored sum, and a null with
    no lock value is an untouched row, so clearing needs `previous_value`."""
    await _save(client, [_item(ADMIN_A, 500.0)])

    replace = await _save(client, [{'company_id': 1, 'staff_id': ADMIN_A, 'value': 1.0}])
    clear = await _save(client, [{'company_id': 1, 'staff_id': ADMIN_A, 'value': None}])
    fill = await _save(client, [{'company_id': 1, 'staff_id': ADMIN_B, 'value': 2.0}])

    assert replace.status_code == 409
    assert clear.status_code == 200, clear.text
    assert fill.status_code == 200, fill.text
    assert await _stored(seeded) == [(ADMIN_A, DAY, 500.0), (ADMIN_B, DAY, 2.0)]


@pytest.mark.asyncio
async def test_null_clears_a_value(client, seeded):
    await _save(client, [_item(ADMIN_A, 500.0)])

    cleared = await _save(client, [_item(ADMIN_A, None, 500.0)])

    assert cleared.status_code == 200
    assert _rows(cleared.json()['data'])[ADMIN_A]['value'] is None
    assert await _stored(seeded) == []


@pytest.mark.asyncio
async def test_closed_rows(client, seeded):
    seeded.add_all([ManualPaymentDailyAmount(
        day=DAY, company_id=1, staff_id=BARBER, method_code='yandex_pay', amount=5, updated_at=FROZEN_NOW
    )])
    await seeded.commit()

    # The barber holds a value, so the row stays visible and clearable; the mirror row never is.
    assert BARBER in _rows(await _get(client))
    refused = await _save(client, [_item(MIRROR, 5.0)])
    # The SPA prints this verbatim: the reason with the ids stays in the log.
    assert refused.status_code == 400 and refused.json()['detail'] == 'Payment row is not open for entry'
    assert (await _save(client, [_item(20, 5.0, company_id=2)])).status_code == 200

    # An untouched empty closed row does not refuse the batch; one that showed a value is a conflict.
    assert (await _save(client, [_item(MIRROR, None), _item(ADMIN_A, 3.0)])).status_code == 200
    assert (await _save(client, [_item(MIRROR, None, 9.0)])).status_code == 409
    assert (await _save(client, [_item(MIRROR, 5.0, 9.0)])).status_code == 409


@pytest.mark.asyncio
async def test_a_value_left_on_a_mirror_row_is_not_shown(client, seeded):
    seeded.add(ManualPaymentDailyAmount(
        day=DAY, company_id=1, staff_id=MIRROR, method_code='yandex_pay', amount=5, updated_at=FROZEN_NOW
    ))
    await seeded.commit()

    assert MIRROR not in _rows(await _get(client))


@pytest.mark.asyncio
async def test_duplicate_rows_and_booleans_are_400_and_a_foreign_branch_is_403(client, seeded):
    assert (await _save(client, [_item(ADMIN_A, 1.0), _item(ADMIN_A, 2.0)])).status_code == 400
    assert (await _save(client, [_item(ADMIN_A, True)])).status_code == 422
    assert (await _save(client, [_item(ADMIN_A, -1.0)])).status_code == 400
    assert (await _save(client, [_item(20, 1.0, company_id=2)], role='branch_admin')).status_code == 403
    assert await _stored(seeded) == []


@pytest.mark.asyncio
async def test_entries_count_only_inside_the_reporting_window(client, seeded):
    company = await seeded.get(Company, 1)
    company.reporting_end_date = date(2026, 12, 2)
    await seeded.commit()
    seeded.add_all([
        ManualPaymentDailyAmount(
            day=day, company_id=1, staff_id=staff, method_code='yandex_pay', amount=amount, updated_at=FROZEN_NOW
        )
        for day, staff, amount in [(date(2026, 12, 2), ADMIN_A, 10), (DAY, ADMIN_A, 20), (DAY, MIRROR, 30)]
    ])
    await seeded.commit()

    entries = await fetch_yandex_pay_daily_entries(seeded, date(2026, 11, 1), date(2026, 12, 31), [1])

    assert {key: float(value) for key, value in entries.items()} == {(1, date(2026, 12, 2), ADMIN_A): 10.0}


# --- the monthly editor, /auth/me, visibility --------------------------------------------


@pytest.mark.asyncio
async def test_a_shift_outside_the_reporting_window_is_not_a_shift(seeded):
    company = await seeded.get(Company, 1)
    company.reporting_end_date = date(2026, 12, 2)
    await seeded.commit()
    seeded.add_all([_shift(ADMIN_A, 10, 22, day=date(2026, 12, 2)), _shift(ADMIN_A, 10, 22)])
    await seeded.commit()

    facts = await _facts(seeded, date(2026, 12, 1), date(2026, 12, 5))

    assert facts.shifts == {(1, date(2026, 12, 2), ADMIN_A)}


@pytest.mark.asyncio
async def test_the_monthly_editor_closes_from_the_daily_cutover_and_keeps_october(client, seeded):
    monthly = '/dashboard/payments/yandex_pay'
    seeded.add_all([
        ManualPaymentAmount(
            period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), company_id=1, method_code='yandex_pay',
            amount=700, data_through=date(2026, 11, 17), source='dashboard', updated_at=FROZEN_NOW,
        ),
        _pay(10, 9, 5000.0, day=date(2026, 11, 10)),
    ])
    await seeded.commit()
    november = await client.get(monthly, headers=_auth('owner'), params={'month': '2026-11'})
    assert november.json()['data']['editable'] is False
    # A total typed before November went by day is still shown, marked as counting nowhere, next to the real cashless.
    [stored] = [row for row in november.json()['data']['rows'] if row['company_id'] == 1]
    assert (stored['value'], stored['counted'], stored['cashless_yclients']) == (700.0, False, 5000.0)
    assert november.json()['data']['total_value'] == 0
    assert november.json()['data']['daily_from'] == DAILY_ENTRY_FROM.isoformat()
    refused = await client.post(
        monthly, headers=_auth('owner'), json={'month': '2026-11', 'items': [{'company_id': 1, 'value': 5}]}
    )
    assert refused.status_code == 400

    october = await client.get(monthly, headers=_auth('owner'), params={'month': '2026-10'})
    assert october.json()['data']['editable'] is True
    saved = await client.post(
        monthly, headers=_auth('owner'), json={'month': '2026-10', 'items': [{'company_id': 1, 'value': 5}]}
    )
    assert saved.status_code == 200
    assert await seeded.scalar(select(func.count()).select_from(ManualPaymentAmount)) == 2


@pytest.mark.asyncio
async def test_me_reports_the_yandex_pay_scope(client, seeded):
    seeded.add(Staff(id=21, name='Dima', position='Барбер', company_id=2))
    await seeded.commit()

    async def scope(role):
        return (await client.get('/auth/me', headers=_auth(role))).json()['data']['yandex_pay_scope']

    # The tab picks its editor by this date; the server's cutover is the only source of it.
    me = (await client.get('/auth/me', headers=_auth('owner'))).json()['data']
    assert me['yandex_pay_daily_from'] == DAILY_ENTRY_FROM.isoformat()

    assert {role: await scope(role) for role in ('owner', 'branch_admin', 'manager', 'admin', 'barber')} == {
        'owner': 'branch', 'branch_admin': 'branch', 'manager': 'none', 'admin': 'self', 'barber': 'none',
    }
    seeded.add(PortalMetricVisibility(
        portal_account_id=1, role='manager', visible_codes=['yandex_pay'], updated_at=FROZEN_NOW
    ))
    await seeded.commit()
    assert await scope('manager') == 'branch'


@pytest.mark.asyncio
async def test_metric_visibility_lists_yandex_pay_closed_for_staff_roles(client):
    response = await client.get('/dashboard/metric-visibility', headers=_auth('owner'))

    data = response.json()['data']
    assert 'yandex_pay' in [metric['code'] for metric in data['money_metrics']]
    assert {role: 'yandex_pay' in codes for role, codes in data['defaults'].items()} == {
        'branch_admin': True, 'manager': False, 'admin': False, 'barber': False,
    }


# --- the Yandex Pay part of "Формы оплаты" -----------------------------------------------


def _entry(day, staff_id, amount, company_id=1):
    return ManualPaymentDailyAmount(
        day=day, company_id=company_id, staff_id=staff_id, method_code='yandex_pay', amount=amount,
        updated_at=FROZEN_NOW,
    )


async def _breakdown(session, start, end):
    result = await payment_methods.fetch_payment_breakdown(session, start, end, [1], FROZEN_NOW)
    return result, result['branches'][0]


async def _december(session):
    """Cashless 100 / 200 / 50 on the 3rd / 4th / 5th, 70 today; sums entered for the first two days only."""
    session.add_all([
        _pay(1, 9, 100.0), _pay(2, 9, 200.0, day=date(2026, 12, 4)), _pay(3, 9, 50.0, day=date(2026, 12, 5)),
        _pay(4, 9, 70.0, day=date(2026, 12, 15)), _pay(5, 9, 400.0, account=10),
        _entry(DAY, ADMIN_A, 20), _entry(DAY, ADMIN_B, 5), _entry(date(2026, 12, 4), ADMIN_A, 10),
    ])
    await session.commit()


@pytest.mark.asyncio
async def test_a_period_inside_the_daily_era_carves_out_the_sum_of_its_rows_and_names_the_gaps(seeded):
    await _december(seeded)

    month, branch = await _breakdown(seeded, date(2026, 12, 1), date(2026, 12, 31))

    assert (branch['yandex_pay'], branch['cashless_yclients'], branch['cashless']) == (35.0, 420.0, 385.0)
    # The 5th took cashless money and has no row; today's payments are still arriving, so they are no gap.
    assert branch['yandex_pay_missing_days'] == ['2026-12-05']
    assert branch['yandex_pay_applied'] is True
    assert [(row['month'], row['yandex_pay']) for row in month['monthly']] == [('2026-12', 35.0)]
    # Any boundary cuts days cleanly, unlike a monthly total.
    _, week = await _breakdown(seeded, date(2026, 12, 4), date(2026, 12, 10))
    assert (week['yandex_pay'], week['yandex_pay_missing_days']) == (10.0, ['2026-12-05'])


@pytest.mark.asyncio
async def test_a_branch_with_no_rows_at_all_has_no_figure_not_zero(seeded):
    seeded.add(_pay(1, 9, 100.0))
    await seeded.commit()

    _, branch = await _breakdown(seeded, date(2026, 12, 1), date(2026, 12, 31))

    assert (branch['yandex_pay'], branch['cashless']) == (None, 100.0)
    assert branch['yandex_pay_missing_days'] == ['2026-12-03']


@pytest.mark.asyncio
async def test_a_period_across_the_cutover_adds_the_monthly_total_and_the_daily_rows(seeded):
    await _december(seeded)
    seeded.add_all([
        _pay(10, 9, 5000.0, day=date(2026, 10, 10)),
        ManualPaymentAmount(
            period_start=date(2026, 10, 1), period_end=date(2026, 10, 31), company_id=1, method_code='yandex_pay',
            amount=1000, data_through=date(2026, 10, 31), source='dashboard', updated_at=FROZEN_NOW,
        ),
        # A monthly total of a by-day month counts nowhere: November is entered by day.
        ManualPaymentAmount(
            period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), company_id=1, method_code='yandex_pay',
            amount=700, data_through=date(2026, 11, 17), source='dashboard', updated_at=FROZEN_NOW,
        ),
        _entry(date(2026, 11, 18), ADMIN_A, 3),
    ])
    await seeded.commit()

    month, branch = await _breakdown(seeded, date(2026, 10, 1), date(2026, 12, 31))

    assert branch['yandex_pay'] == 1038.0
    assert branch['yandex_pay_missing_months'] == []
    assert [(row['month'], row['yandex_pay']) for row in month['monthly']] == [
        ('2026-10', 1000.0), ('2026-11', 3.0), ('2026-12', 35.0),
    ]


def _legacy(month, amount, through=None, company_id=1):
    first = date(2026, month, 1)
    last = date(2026, month + 1, 1) - timedelta(days=1)
    return ManualPaymentAmount(
        period_start=first, period_end=last, company_id=company_id, method_code='yandex_pay', amount=amount,
        data_through=through or last, source='dashboard', updated_at=FROZEN_NOW,
    )


@pytest.mark.asyncio
async def test_a_blocked_legacy_month_blocks_only_itself_and_the_daily_rows_still_count(seeded):
    await _december(seeded)
    seeded.add_all([_pay(10, 9, 5000.0, day=date(2026, 10, 20)), _legacy(10, 1000.0)])
    await seeded.commit()

    month, branch = await _breakdown(seeded, date(2026, 10, 15), date(2026, 12, 31))

    # The period starts mid-October, which has no honest monthly figure; the days from the cutover are unaffected.
    assert branch['yandex_pay'] == 35.0 and branch['yandex_pay_applied'] is False
    assert branch['yandex_pay_unapplied_reason'] == payment_methods.REASON_STARTS_MID_MONTH
    assert branch['yandex_pay_unapplied_months'] == [
        {'month': '2026-10', 'reason': payment_methods.REASON_STARTS_MID_MONTH, 'data_through': None}
    ]
    assert branch['cashless'] == branch['cashless_yclients'] - 35.0
    assert branch['yandex_pay_data_through'] == {}
    assert month['monthly'][-1]['yandex_pay'] == 35.0


@pytest.mark.asyncio
async def test_of_two_legacy_months_only_the_covered_one_counts(seeded):
    seeded.add_all([_legacy(9, 300.0), _legacy(10, 1000.0)])
    await seeded.commit()

    month, branch = await _breakdown(seeded, date(2026, 9, 1), date(2026, 10, 20))

    assert branch['yandex_pay'] == 300.0 and branch['yandex_pay_applied'] is False
    assert branch['yandex_pay_unapplied_reason'] == payment_methods.REASON_BEYOND_PERIOD
    assert branch['yandex_pay_unapplied_data_through'] == '2026-10-31'
    assert branch['yandex_pay_unapplied_months'] == [
        {'month': '2026-10', 'reason': payment_methods.REASON_BEYOND_PERIOD, 'data_through': '2026-10-31'}
    ]
    assert branch['yandex_pay_data_through'] == {'2026-09': '2026-09-30'}
    assert [row['yandex_pay'] for row in month['monthly']] == [300.0, None]


@pytest.mark.asyncio
async def test_a_month_without_a_value_never_blocks_the_daily_rows_and_is_a_missing_month(seeded):
    await _december(seeded)
    seeded.add(_entry(date(2026, 11, 20), ADMIN_A, 7))
    await seeded.commit()

    _, branch = await _breakdown(seeded, date(2026, 10, 15), date(2026, 12, 31))

    assert branch['yandex_pay'] == 42.0 and branch['yandex_pay_applied'] is True
    assert branch['yandex_pay_unapplied_months'] == []
    assert branch['yandex_pay_missing_months'] == ['2026-10']


@pytest.mark.asyncio
@pytest.mark.parametrize('start, end', [
    (date(2026, 10, 15), date(2026, 11, 30)),
    (date(2026, 10, 27), date(2026, 11, 2)),
    (date(2026, 10, 1), date(2026, 11, 30)),
    (date(2026, 10, 1), date(2026, 10, 20)),
    (date(2026, 9, 1), date(2026, 12, 31)),
])
async def test_the_branch_figure_is_the_sum_of_the_trend_across_the_cutover(seeded, start, end):
    seeded.add_all([
        _legacy(9, 300.0), _legacy(10, 1000.0), _entry(date(2026, 11, 3), ADMIN_A, 20),
        _entry(date(2026, 11, 28), ADMIN_B, 40),
    ])
    await seeded.commit()

    month, branch = await _breakdown(seeded, start, end)

    values = [row['yandex_pay'] for row in month['monthly'] if row['yandex_pay'] is not None]
    assert (branch['yandex_pay'] or 0.0) == sum(values)


@pytest.mark.asyncio
async def test_the_report_names_the_blocked_months_and_the_gap_title_has_no_count(client, seeded):
    await _december(seeded)
    seeded.add_all([_pay(10, 9, 5000.0, day=date(2026, 10, 20)), _legacy(10, 1000.0)])
    await seeded.commit()

    response = await client.get(REPORT, headers=_auth('owner'), params={
        'report_id': 'payment_methods', 'start_date': '2026-10-15', 'end_date': '2026-12-31', 'company_id': 1,
    })
    assert response.status_code == 200, response.text
    data = response.json()['data']
    _, branch = await _breakdown(seeded, date(2026, 10, 15), date(2026, 12, 31))

    blocked = branch['yandex_pay_unapplied_months']
    assert [(item['month'], item['reason']) for item in blocked] == [
        ('2026-10', payment_methods.REASON_STARTS_MID_MONTH)
    ]
    (not_counted,) = notes_titled(data, NOTE_NOT_COUNTED)
    assert not_counted['kind'] == 'warning'
    assert all(month_label(item['month']) in not_counted['text'] for item in blocked)
    assert branch['yandex_pay_missing_days']
    assert [note['kind'] for note in notes_titled(data, NOTE_MISSING_DAYS)] == ['warning']
    assert set(note_titles(data)) <= NOTE_TITLES
    cards = {item['label']: item['value'] for item in data['cards']}
    assert 'Доля Яндекс Пэй' not in cards
    assert cards['Доля Яндекс Пэй в выручке'] == pytest.approx(35.0 / data_revenue(data) * 100, abs=0.01)
    assert cards['Доля Яндекс Пэй в безнале YClients'] == pytest.approx(35.0 / (5000.0 + 420.0) * 100, abs=0.01)
    labels = [item['label'] for item in data['cards']]
    assert labels.index('Доля Яндекс Пэй в безнале YClients') == labels.index('Доля Яндекс Пэй в выручке') + 1


def data_revenue(data):
    table = next(item for item in data['tables'] if item['id'] == 'payment_amounts')
    return next(row for row in table['rows'] if row['metric'] == 'Выручка')['company_1']


# --- the Yandex Pay shifts report -------------------------------------------------------

REPORT = '/dashboard/reports/data'
PERIOD = {'start_date': '2026-12-01', 'end_date': '2026-12-31'}


async def _shifts_report(client, role='owner', expect=200, **params):
    response = await client.get(
        REPORT, headers=_auth(role), params={'report_id': 'yandex_pay_shifts', **PERIOD, **params}
    )
    assert response.status_code == expect, response.text
    return response.json()['data'] if expect == 200 else response


async def _open_yandex_pay(session, role):
    session.add(PortalMetricVisibility(
        portal_account_id=1, role=role, visible_codes=['yandex_pay'], updated_at=FROZEN_NOW
    ))
    await session.commit()


def _cards(data):
    return {item['label']: item['value'] for item in data['cards']}


@pytest_asyncio.fixture
async def shifts(seeded):
    """3rd: A alone (100, enters 25). 4th: A and B share 200 (enter 10 and 40). 5th: B enters 30 with no shift.
    6th: A works, takes 50 and enters nothing. 7th: 70 cashless with no administrator at all."""
    day = date
    seeded.add_all([
        _pay(1, 9, 100.0), _pay(2, 9, 200.0, day=day(2026, 12, 4)), _pay(3, 9, 50.0, day=day(2026, 12, 6)),
        _pay(4, 9, 70.0, day=day(2026, 12, 7)),
        _shift(ADMIN_A, 10, 22), _shift(ADMIN_A, 10, 22, day=day(2026, 12, 4)),
        _shift(ADMIN_B, 10, 22, day=day(2026, 12, 4)), _shift(ADMIN_A, 10, 22, day=day(2026, 12, 6)),
        _entry(DAY, ADMIN_A, 25), _entry(day(2026, 12, 4), ADMIN_A, 10), _entry(day(2026, 12, 4), ADMIN_B, 40),
        _entry(day(2026, 12, 5), ADMIN_B, 30),
    ])
    await seeded.commit()
    return seeded


@pytest.mark.asyncio
async def test_the_report_gives_each_administrator_the_share_of_their_shifts_with_a_sum(client, shifts):
    data = await _shifts_report(client)
    assert [item['label'] for item in data['cards'] if item.get('lower_is_better')] == ['Смен без ввода']
    by_admin = next(item for item in data['tables'] if item['id'] == 'by_admin')
    assert [c['key'] for c in by_admin['columns'] if c.get('lower_is_better')] == ['missing', 'off_shift']

    assert _cards(data) == {
        'Яндекс Пэй, ₽': 105.0,
        'Из них на сменах с вводом, ₽': 75.0,
        'Безнал за смены с вводом, ₽': 300.0,
        'Доля Яндекс Пэй в безнале смен с вводом': 25.0,
        'Смен с вводом': 3,
        'Смен без ввода': 1,
    }
    by_admin = next(item for item in data['tables'] if item['id'] == 'by_admin')
    assert [
        (row['staff_id'], row['shifts'], row['entered'], row['missing'], row['yandex_pay'],
         row['yandex_pay_in_share'], row['cashless'], row['share_pct'], row['off_shift'])
        for row in by_admin['rows']
    ] == [
        # The biggest share first; the 30 of the 5th is outside their shifts: in `yandex_pay`, not in the share.
        (ADMIN_B, 1, 1, 0, 70.0, 40.0, 100.0, 40.0, 30.0),
        (ADMIN_A, 3, 2, 1, 35.0, 35.0, 200.0, 17.5, 0.0),  # the shift of the 6th has 50 cashless and no sum
    ]
    assert [c['key'] for c in by_admin['columns']] == [
        'staff_name', 'company_title', 'shifts', 'entered', 'missing', 'yandex_pay', 'yandex_pay_in_share',
        'cashless', 'share_pct', 'off_shift',
    ]
    assert by_admin['row_key'] == 'staff_id'
    # Warnings name who typed outside a shift and who left a shift empty; 70 ₽ had no administrator to go to.
    assert {note['title'] for note in data['notes'] if note['kind'] == 'warning'} == {
        NOTE_OFF_SHIFT, NOTE_SHIFTS_WITHOUT_ENTRY,
        NOTE_ABOVE_CASHLESS_OF_DAY,  # the 30 of the 5th, a day with no cashless money
    }
    (unattributed,) = notes_titled(data, NOTE_UNATTRIBUTED)
    assert unattributed['kind'] == 'info' and format_rubles(70.0) in unattributed['text']


def _note_texts(data, title):
    return [note['text'] for note in notes_titled(data, title)]


@pytest.mark.asyncio
async def test_notes_write_money_in_russian_and_name_the_branch_only_when_there_are_several(client, shifts):
    shifts.add_all([
        Staff(id=21, name='Anna', position='Администратор', company_id=2),
        StaffSchedule(company_id=2, staff_id=21, date=DAY, slot_from=time(10), slot_to=time(22)),
        _shift(ADMIN_A, 10, 22, day=date(2026, 12, 8)), _pay(5, 9, 10.0, day=date(2026, 12, 8)),
        _entry(date(2026, 12, 9), ADMIN_A, 12345),
        # Anna of Beta works the 3rd with cashless money of her own and enters nothing.
        AccountCatalog(company_id=2, account_id=11, title='Эквайринг', type=1, updated_at=FROZEN_NOW),
        FinancialTransaction(
            id=50, company_id=2, date=datetime(2026, 12, 3, 9), amount=40.0, account_id=11,
            sold_item_type='goods_transaction',
        ),
    ])
    await shifts.commit()

    network = await _shifts_report(client)
    single = await _shifts_report(client, company_id=1)

    # The same name works in two branches: the network note tells them apart, a one-branch report does not need to.
    assert _note_texts(network, NOTE_SHIFTS_WITHOUT_ENTRY) == ['Anna (Alpha) — 2; Anna (Beta) — 1']
    assert _note_texts(single, NOTE_SHIFTS_WITHOUT_ENTRY) == ['Anna — 2']
    # Whole rubles without ".00", thousands apart by spaces.
    (off_shift,) = _note_texts(network, NOTE_OFF_SHIFT)
    assert off_shift.startswith('Anna (Alpha) — 12 345 ₽; Bella (Alpha) — 30 ₽.')


@pytest.mark.asyncio
async def test_the_periods_table_and_charts_run_on_a_full_axis_and_compare(client, shifts):
    data = await _shifts_report(
        client, granularity='day', compare_start_date='2026-12-01', compare_end_date='2026-12-10'
    )

    periods = next(item for item in data['tables'] if item['id'] == 'periods')
    assert (periods['x_kind'], len(periods['rows'])) == ('time', 15)  # 1 to 15 December, quiet days included
    assert periods['rows'][2] == {
        'period': '2026-12-03', 'yandex_pay': 25.0, 'yandex_pay_in_share': 25.0, 'cashless': 100.0, 'share_pct': 25.0,
    }
    assert {chart['id']: chart['x_kind'] for chart in data['charts']} == {
        'share_by_period': 'time', 'amount_by_period': 'time',
    }
    assert [dataset['label'] for dataset in data['charts'][0]['datasets']] == ['Alpha']
    assert {item['id'] for item in data['comparison']['tables']} == {'by_admin', 'periods'}
    assert {row['label'] for row in data['comparison']['rows']} == set(_cards(data))

    monthly = await _shifts_report(client, granularity='month')
    # The 30 typed on a day without a shift is in the sum but not in the share, whose numbers sit in the same row.
    assert [(row['period'], row['yandex_pay'], row['yandex_pay_in_share'], row['cashless'], row['share_pct'])
            for row in next(item for item in monthly['tables'] if item['id'] == 'periods')['rows']
            ] == [('2026-12-01', 105.0, 75.0, 300.0, 25.0)]


@pytest.mark.asyncio
async def test_a_sum_for_a_day_without_a_shift_is_flagged_only_when_there_is_one(client, seeded):
    """A "check the shift schedule" warning that names nobody sends the owner after a mistake that is not there."""
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _entry(DAY, ADMIN_A, 25)])
    await seeded.commit()

    def by_admin(data):
        rows = next(item for item in data['tables'] if item['id'] == 'by_admin')['rows']
        return {row['staff_id']: row for row in rows}

    on_shift = await _shifts_report(client)

    assert NOTE_OFF_SHIFT not in note_titles(on_shift)
    row = by_admin(on_shift)[ADMIN_A]
    assert (row['off_shift'], row['yandex_pay'], row['yandex_pay_in_share']) == (0.0, 25.0, 25.0)

    # The same administrator types a sum for the 5th, which they do not work: now there is something to flag.
    seeded.add(_entry(date(2026, 12, 5), ADMIN_A, 30))
    await seeded.commit()
    seeded.info.clear()

    off_shift = await _shifts_report(client)

    (note,) = notes_titled(off_shift, NOTE_OFF_SHIFT)
    assert note['kind'] == 'warning'
    assert 'Anna' in note['text']  # the warning names the administrator who typed it
    row = by_admin(off_shift)[ADMIN_A]
    assert (row['off_shift'], row['yandex_pay'], row['yandex_pay_in_share'], row['share_pct']) == (
        30.0, 55.0, 25.0, 25.0
    )

    # A filter on that administrator keeps the warning; a filter on somebody else drops it with the rest of their rows.
    assert NOTE_OFF_SHIFT in note_titles(await _shifts_report(client, staff_id=ADMIN_A))
    assert NOTE_OFF_SHIFT not in note_titles(await _shifts_report(client, staff_id=ADMIN_B))


@pytest.mark.asyncio
async def test_a_shift_that_took_no_payment_is_still_a_shift(client, seeded):
    # B works the 4th without a single cashless payment of their own: entering a sum that day is not "no shift".
    day = date(2026, 12, 4)
    seeded.add_all([
        _pay(1, 8, 100.0, day=day), _shift(ADMIN_A, 10, 16, day=day), _shift(ADMIN_B, 20, 22, day=day),
        _entry(day, ADMIN_B, 15),
    ])
    await seeded.commit()

    data = await _shifts_report(client)

    table = next(item for item in data['tables'] if item['id'] == 'by_admin')
    by_admin = {row['staff_id']: row for row in table['rows']}
    assert (by_admin[ADMIN_B]['shifts'], by_admin[ADMIN_B]['entered'], by_admin[ADMIN_B]['off_shift']) == (1, 1, 0.0)
    assert by_admin[ADMIN_B]['share_pct'] is None


@pytest.mark.asyncio
async def test_a_shift_of_today_counts_only_once_a_sum_is_entered(client, seeded):
    # The shift is still running and the sum is entered at its end: no entry yet is not "a shift without entry".
    today = FROZEN_NOW.date()
    seeded.add_all([
        _pay(1, 8, 100.0, day=today), _pay(2, 8, 60.0, day=today),
        _shift(ADMIN_A, 10, 22, day=today), _shift(ADMIN_B, 10, 22, day=today),
    ])
    await seeded.commit()
    window = {'start_date': today.isoformat(), 'end_date': today.isoformat()}

    waiting = await _shifts_report(client, **window)
    assert (_cards(waiting)['Смен с вводом'], _cards(waiting)['Смен без ввода']) == (0, 0)
    assert all(row['shifts'] == 0 for table in waiting['tables'] if table['id'] == 'by_admin' for row in table['rows'])
    assert not notes_titled(waiting, NOTE_SHIFTS_WITHOUT_ENTRY)

    seeded.add(_entry(today, ADMIN_A, 20))
    await seeded.commit()
    entered = await _shifts_report(client, **window)
    assert (_cards(entered)['Смен с вводом'], _cards(entered)['Смен без ввода']) == (1, 0)
    # A entered the sum of the shared day: the whole pool (160) is hers, B has nothing to enter and no gap.
    assert _cards(entered)['Доля Яндекс Пэй в безнале смен с вводом'] == 20 / 160 * 100


@pytest.mark.asyncio
async def test_a_staff_filter_narrows_to_those_people_and_shows_nothing_of_the_branch(client, shifts):
    data = await _shifts_report(client, staff_id=ADMIN_B)

    by_admin = next(item for item in data['tables'] if item['id'] == 'by_admin')
    assert [row['staff_id'] for row in by_admin['rows']] == [ADMIN_B]
    assert _cards(data)['Яндекс Пэй, ₽'] == 70.0
    assert [dataset['label'] for dataset in data['charts'][0]['datasets']] == ['Выбранные администраторы']
    # The branch-level "not attributed" note is the only other info note a whole-branch report carries.
    assert [note['title'] for note in data['notes'] if note['kind'] == 'info'] == [NOTE_METHODOLOGY]


@pytest.mark.asyncio
async def test_a_period_before_the_cutover_has_nothing_to_report(client, shifts):
    data = await _shifts_report(client, start_date='2026-10-01', end_date='2026-10-31')

    assert (data['cards'], data['tables'], data['charts']) == ([], [], [])
    assert [(note['kind'], note['title']) for note in data['notes']] == [('info', NOTE_NO_DATA)]
    # The note sends the reader to the report that holds the earlier sums, by the name the catalog gives it.
    assert data['source_status'] == 'partial'
    assert REPORT_REGISTRY['payment_methods'].title in data['notes'][0]['text']


@pytest.mark.asyncio
async def test_who_may_open_the_report(client, seeded):
    async def listed(role):
        catalog = (await client.get('/dashboard/reports', headers=_auth(role))).json()['data']
        return 'yandex_pay_shifts' in {item['id'] for item in catalog}

    roles = ('owner', 'branch_admin', 'manager', 'admin', 'barber', 'demo')
    assert {role: await listed(role) for role in roles} == {
        'owner': True, 'branch_admin': True, 'manager': False, 'admin': False, 'barber': False, 'demo': False,
    }
    for role in ('manager', 'admin', 'barber'):
        assert (await _shifts_report(client, role, expect=403)).status_code == 403
    assert (await _shifts_report(client, 'demo', expect=404)).status_code == 404

    await _open_yandex_pay(seeded, 'manager')
    await _open_yandex_pay(seeded, 'admin')
    assert await listed('manager') and await listed('admin')
    colleagues = await _shifts_report(client, 'admin')  # reads the whole branch, not only their own row
    assert colleagues['source_status'] in ('ready', 'partial')
    await _open_yandex_pay(seeded, 'barber')
    assert (await _shifts_report(client, 'barber', expect=403)).status_code == 403


@pytest.mark.asyncio
async def test_an_administrator_with_the_code_open_reads_their_colleagues_rows(client, shifts):
    await _open_yandex_pay(shifts, 'admin')

    data = await _shifts_report(client, 'admin')

    by_admin = next(item for item in data['tables'] if item['id'] == 'by_admin')
    assert {row['staff_id'] for row in by_admin['rows']} == {ADMIN_A, ADMIN_B}


# --- the older money codes keep governing the Overview, Plan/fact and the ratings -----------


@pytest.mark.asyncio
async def test_a_role_without_yandex_pay_still_sees_the_revenue_it_was_given(client, seeded):
    visibility = PortalMetricVisibility(
        portal_account_id=1, role='manager', visible_codes=['revenue', 'avg_check', 'cosmo_sum'],
        updated_at=FROZEN_NOW,
    )
    seeded.add(visibility)
    await seeded.commit()
    params = {'start_date': '2026-12-01', 'end_date': '2026-12-10', 'company_id': 1}

    bundle = await client.get('/dashboard/bundle', headers=_auth('manager'), params=params)
    plan_fact = await client.get('/dashboard/widget/plan_fact', headers=_auth('manager'), params=params)
    ratings = await client.get(
        REPORT, headers=_auth('manager'), params={**params, 'report_id': 'staff_leaderboard'}
    )

    for response in (bundle, plan_fact, ratings):
        assert response.status_code == 200, response.text
    assert not bundle.json()['data'].get('financials_hidden')
    assert not bundle.json()['data']['summary'].get('financials_hidden')
    assert not plan_fact.json()['data'].get('financials_hidden')
    assert not ratings.json()['data'].get('financials_hidden')

    visibility.visible_codes = ['avg_check', 'cosmo_sum']
    await seeded.commit()
    closed = await client.get('/dashboard/bundle', headers=_auth('manager'), params=params)
    assert closed.json()['data']['financials_hidden'] is True


@pytest.mark.asyncio
async def test_an_edited_value_comes_back_edited_in_the_response(client, seeded):
    await _save(client, [_item(ADMIN_A, 500.0)])

    edited = await _save(client, [_item(ADMIN_A, 700.0, 500.0)])

    assert edited.status_code == 200
    assert _rows(edited.json()['data'])[ADMIN_A]['value'] == 700.0
    assert _rows(await _get(client))[ADMIN_A]['value'] == 700.0


# --- several branches and people in one editor ------------------------------------------


@pytest.mark.asyncio
async def test_the_daily_editor_reads_and_writes_the_chosen_branches_and_people(client, seeded):
    both = await _get(client, company_ids='1,2')
    assert set(_rows(both)) == {ADMIN_A, ADMIN_B, 20}
    assert set(_rows(await _get(client, company_ids='1,2', staff_ids=f'{ADMIN_A},20'))) == {ADMIN_A, 20}
    assert set(_rows(await _get(client, company_ids='2,1', staff_ids=str(ADMIN_B)))) == {ADMIN_B}

    scope = {'company_ids': [1, 2], 'staff_ids': [ADMIN_A, 20]}
    outside = await _save(client, [_item(ADMIN_A, 1.0), _item(ADMIN_B, 2.0)], **scope)
    assert outside.status_code == 400
    assert await _stored(seeded) == []

    saved = await _save(client, [_item(ADMIN_A, 1.0), _item(20, 2.0, company_id=2)], **scope)
    assert saved.status_code == 200
    assert {row['staff_id'] for row in saved.json()['data']['rows']} == {ADMIN_A, 20}
    assert await _stored(seeded) == [(ADMIN_A, DAY, 1.0), (20, DAY, 2.0)]

    narrow = await _save(client, [_item(20, 3.0, 2.0, company_id=2)], company_ids=[1, 3], staff_ids=[ADMIN_A, 20])
    assert narrow.status_code in (400, 403)
    assert await _stored(seeded) == [(ADMIN_A, DAY, 1.0), (20, DAY, 2.0)]


@pytest.mark.asyncio
async def test_the_list_filters_follow_the_dashboard_rules(client, seeded):
    assert (await _get(client, expect=400, company_id=1, company_ids='1,2')).status_code == 400
    assert (await _get(client, expect=400, staff_id=ADMIN_A, staff_ids=f'{ADMIN_A},{ADMIN_B}')).status_code == 400
    assert (await _get(client, expect=400, staff_ids='x')).status_code == 400
    assert (await _get(client, expect=403, company_ids='1,999')).status_code == 403
    assert (await _get(client, expect=400, staff_ids=f'{ADMIN_A},999')).status_code == 400
    assert (await _get(client, 'branch_admin', expect=403, company_ids='1,2')).status_code == 403
    assert (await _save(client, [], company_id=1, company_ids=[1, 2])).status_code == 400
    # One id in a list is the scalar.
    assert set(_rows(await _get(client, staff_ids=str(ADMIN_A)))) == {ADMIN_A}


@pytest.mark.asyncio
async def test_an_administrator_cannot_widen_their_own_rows_with_a_group(client, seeded):
    assert (await _get(client, 'admin', expect=403, staff_ids=f'{ADMIN_A},{ADMIN_B}')).status_code == 403
    refused = await _save(client, [_item(ADMIN_A, 1.0)], role='admin', staff_ids=[ADMIN_A, ADMIN_B])
    assert refused.status_code == 403
    assert await _stored(seeded) == []


@pytest.mark.asyncio
async def test_the_monthly_editor_takes_a_branch_group(client, seeded):
    monthly = '/dashboard/payments/yandex_pay'
    both = await client.get(monthly, headers=_auth('owner'), params={'month': '2026-10', 'company_ids': '1,2'})
    assert {row['company_id'] for row in both.json()['data']['rows']} == {1, 2}
    only_two = await client.get(monthly, headers=_auth('owner'), params={'month': '2026-10', 'company_ids': '2'})
    assert {row['company_id'] for row in only_two.json()['data']['rows']} == {2}

    outside = await client.post(
        monthly,
        headers=_auth('owner'),
        json={'month': '2026-10', 'company_ids': [2], 'items': [{'company_id': 1, 'value': 5}]},
    )
    assert outside.status_code == 400
    assert await seeded.scalar(select(func.count()).select_from(ManualPaymentAmount)) == 0
    saved = await client.post(
        monthly,
        headers=_auth('owner'),
        json={'month': '2026-10', 'company_ids': [1, 2], 'items': [{'company_id': 2, 'value': 5}]},
    )
    assert saved.status_code == 200
    assert await seeded.scalar(select(func.count()).select_from(ManualPaymentAmount)) == 1


@pytest.mark.asyncio
async def test_the_review_editor_takes_the_same_groups(client, seeded):
    url = '/dashboard/plan/reviews_fact'
    query = {'day': DAY.isoformat(), 'company_ids': '1,2', 'staff_ids': f'{ADMIN_A},20'}
    read = await client.get(url, headers=_auth('owner'), params=query)
    assert {row['staff_id'] for row in read.json()['data']['rows']} == {ADMIN_A, 20}

    body = {'day': DAY.isoformat(), 'company_ids': [1, 2], 'staff_ids': [ADMIN_A, 20]}
    outside = await client.post(url, headers=_auth('owner'), json={**body, 'items': [_item(ADMIN_B, 3.0)]})
    assert outside.status_code == 400
    saved = await client.post(url, headers=_auth('owner'), json={**body, 'items': [_item(20, 3.0, company_id=2)]})
    assert saved.status_code == 200
    assert {row['staff_id']: row['value'] for row in saved.json()['data']['rows']} == {ADMIN_A: None, 20: 3.0}
    assert (await client.get(url, headers=_auth('owner'), params={**query, 'staff_id': 20})).status_code == 400


# --- the base follows the administrators who entered a sum -------------------------------


async def _facts_after_entries(session, start=DAY, end=DAY):
    entries = await fetch_yandex_pay_daily_entries(session, start, end, [1])
    return await fetch_yandex_pay_shift_facts(session, start, end, [1], factual_at=FROZEN_NOW, entries=entries.keys())


@pytest.mark.asyncio
async def test_one_entrant_of_two_overlapping_admins_owns_the_whole_pool(seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22), _entry(DAY, ADMIN_A, 30)])
    await seeded.commit()

    facts = await _facts_after_entries(seeded)

    assert facts.base == {(1, DAY, ADMIN_A): 100.0}
    assert facts.shifts == {(1, DAY, ADMIN_A), (1, DAY, ADMIN_B)}  # the colleague still worked the day


@pytest.mark.asyncio
async def test_both_entering_or_nobody_entering_keeps_the_equal_split(seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22)])
    await seeded.commit()

    assert (await _facts_after_entries(seeded)).base == {(1, DAY, ADMIN_A): 50.0, (1, DAY, ADMIN_B): 50.0}

    seeded.add_all([_entry(DAY, ADMIN_A, 30), _entry(DAY, ADMIN_B, 20)])
    await seeded.commit()

    assert (await _facts_after_entries(seeded)).base == {(1, DAY, ADMIN_A): 50.0, (1, DAY, ADMIN_B): 50.0}


@pytest.mark.asyncio
async def test_an_entered_zero_is_an_entry(seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22), _entry(DAY, ADMIN_B, 0)])
    await seeded.commit()

    assert (await _facts_after_entries(seeded)).base == {(1, DAY, ADMIN_B): 100.0}


@pytest.mark.asyncio
async def test_without_entries_the_old_split_stays_the_default(seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22), _entry(DAY, ADMIN_A, 30)])
    await seeded.commit()

    assert (await _facts(seeded)).base == {(1, DAY, ADMIN_A): 50.0, (1, DAY, ADMIN_B): 50.0}


@pytest.mark.asyncio
async def test_bases_and_unattributed_still_add_up_when_entries_pick_the_owners(seeded):
    other = date(2026, 12, 4)
    seeded.add_all([
        _pay(1, 8, 100.1), _pay(2, 9, 33.33), _pay(3, 15, 70.7), _pay(4, 9, 40.0, day=other),
        _shift(ADMIN_A, 10, 16), _shift(ADMIN_B, 10, 22), _shift(ADMIN_B, 16, 22),
        _entry(DAY, ADMIN_B, 10), _entry(other, ADMIN_A, 5),
    ])
    await seeded.commit()

    facts = await _facts_after_entries(seeded, DAY, other)

    for day in (DAY, other):
        attributed = sum(value for (_, base_day, _), value in facts.base.items() if base_day == day)
        assert attributed + facts.unattributed.get((1, day), 0.0) == pytest.approx(facts.cashless[(1, day)])
        assert facts.cashless[(1, day)] == pytest.approx(await _cashless(seeded, day, day))
    assert facts.base[(1, DAY, ADMIN_B)] == pytest.approx(100.1 + 33.33 + 70.7)  # the entrant takes the pool
    assert facts.unattributed == {(1, other): 40.0}  # nobody had a shift the 4th


def _by_admin(data):
    return {row['staff_id']: row for row in next(item for item in data['tables'] if item['id'] == 'by_admin')['rows']}


@pytest.mark.asyncio
async def test_a_colleague_of_the_entrant_has_nothing_to_enter_and_no_gap(client, seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22), _entry(DAY, ADMIN_A, 30)])
    await seeded.commit()

    data = await _shifts_report(client)

    rows = _by_admin(data)
    assert (rows[ADMIN_A]['shifts'], rows[ADMIN_A]['entered'], rows[ADMIN_A]['missing']) == (1, 1, 0)
    assert (rows[ADMIN_A]['cashless'], rows[ADMIN_A]['share_pct']) == (100.0, 30.0)
    # The shift counts, but there was no money of their own to enter for: not a gap.
    assert (rows[ADMIN_B]['shifts'], rows[ADMIN_B]['entered'], rows[ADMIN_B]['missing']) == (1, 0, 0)
    assert (_cards(data)['Смен без ввода'], _cards(data)['Смен с вводом']) == (0, 1)
    assert not notes_titled(data, NOTE_SHIFTS_WITHOUT_ENTRY)


@pytest.mark.asyncio
async def test_nobody_entering_leaves_both_admins_with_a_gap(client, seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22)])
    await seeded.commit()

    data = await _shifts_report(client, company_id=1)

    rows = _by_admin(data)
    assert (rows[ADMIN_A]['missing'], rows[ADMIN_B]['missing']) == (1, 1)
    assert _cards(data)['Смен без ввода'] == 2
    (gaps,) = notes_titled(data, NOTE_SHIFTS_WITHOUT_ENTRY)
    assert gaps['kind'] == 'warning'
    assert all(rows[admin]['staff_name'] in gaps['text'] for admin in (ADMIN_A, ADMIN_B))


@pytest.mark.asyncio
async def test_a_shift_with_no_cashless_money_is_a_shift_but_not_a_gap(client, seeded):
    other = date(2026, 12, 4)
    seeded.add_all([_shift(ADMIN_A, 10, 22, day=other)])
    await seeded.commit()

    data = await _shifts_report(client)

    row = _by_admin(data)[ADMIN_A]
    assert (row['shifts'], row['entered'], row['missing']) == (1, 0, 0)
    assert _cards(data)['Смен без ввода'] == 0


@pytest.mark.asyncio
async def test_the_by_admin_table_adds_up_to_the_cards(client, shifts):
    data = await _shifts_report(client)

    rows = list(_by_admin(data).values())
    cards = _cards(data)
    assert sum(row['yandex_pay'] for row in rows) == pytest.approx(cards['Яндекс Пэй, ₽'])
    assert sum(row['yandex_pay_in_share'] for row in rows) == pytest.approx(cards['Из них на сменах с вводом, ₽'])
    assert sum(row['missing'] for row in rows) == cards['Смен без ввода']
    assert sum(row['entered'] for row in rows) == cards['Смен с вводом']
    assert sum(row['cashless'] for row in rows) == pytest.approx(cards['Безнал за смены с вводом, ₽'])
    for row in rows:
        assert row['yandex_pay'] == pytest.approx(row['yandex_pay_in_share'] + row['off_shift'])


@pytest.mark.asyncio
async def test_an_admin_row_shows_every_sum_they_entered_like_their_editor_month(client, seeded):
    # 100 on the shift day, 18 900 on a day without a shift: the row says 19 000, as the editor's month does.
    other = date(2026, 12, 10)
    seeded.add_all([
        _pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _entry(DAY, ADMIN_A, 100), _entry(other, ADMIN_A, 18900),
    ])
    await seeded.commit()

    row = _by_admin(await _shifts_report(client))[ADMIN_A]
    editor = await _get(client, company_id=1)

    assert (row['yandex_pay'], row['yandex_pay_in_share'], row['off_shift']) == (19000.0, 100.0, 18900.0)
    assert _rows(editor)[ADMIN_A]['month_value'] == row['yandex_pay']


@pytest.mark.asyncio
async def test_a_period_starting_before_the_cutover_is_clipped_and_says_so(client, shifts):
    data = await _shifts_report(client, start_date='2026-10-15')

    assert data['source_status'] == 'partial'
    (clipped,) = notes_titled(data, NOTE_BEFORE_DAILY_ENTRY)
    assert clipped['kind'] == 'info'
    # It names the day the report starts from and the report that holds the sums before it.
    assert f'{DAILY_ENTRY_FROM:%d.%m.%Y}' in clipped['text']
    assert REPORT_REGISTRY['payment_methods'].title in clipped['text']
    whole = await _shifts_report(client)
    assert not notes_titled(whole, NOTE_BEFORE_DAILY_ENTRY)


@pytest.mark.asyncio
async def test_a_comparison_window_before_the_cutover_is_partial(client, shifts):
    straddling = await _shifts_report(client, compare_previous='true')
    before = await _shifts_report(client, compare_start_date='2026-10-01', compare_end_date='2026-10-20')

    assert straddling['comparison']['source_status'] == 'partial'
    assert before['comparison']['source_status'] == 'partial'


@pytest.mark.asyncio
async def test_a_sum_over_the_cashless_of_its_day_is_flagged(client, seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _entry(DAY, ADMIN_A, 150), _entry(DAY, ADMIN_B, 20)])
    await seeded.commit()

    whole = await _shifts_report(client)
    filtered = await _shifts_report(client, staff_id=ADMIN_A)
    fine = await _shifts_report(client, start_date='2026-12-04', end_date='2026-12-05')

    (over,) = notes_titled(whole, NOTE_ABOVE_CASHLESS_OF_DAY)
    assert over['kind'] == 'warning'
    assert all(token in over['text'] for token in ('Alpha', f'{DAY:%d.%m}', format_rubles(170), format_rubles(100)))
    # The entered sum comes before the cashless it exceeds: swapping them would still contain both numbers.
    assert over['text'].index(format_rubles(170)) < over['text'].index(format_rubles(100))
    # The branch's cashless is a branch-level figure: not shown under a staff filter.
    (over_filtered,) = notes_titled(filtered, NOTE_ABOVE_CASHLESS_OF_DAY)
    assert format_rubles(150) in over_filtered['text'] and format_rubles(100) not in over_filtered['text']
    assert not notes_titled(fine, NOTE_ABOVE_CASHLESS_OF_DAY)


@pytest.mark.asyncio
async def test_the_over_cashless_warning_skips_today_whose_payments_are_still_arriving(client, seeded):
    today = date(2026, 12, 15)
    seeded.add_all([_pay(1, 9, 100.0, day=today), _shift(ADMIN_A, 10, 22, day=today), _entry(today, ADMIN_A, 150)])
    await seeded.commit()

    report = await _shifts_report(client, start_date='2026-12-14', end_date='2026-12-15')

    assert not notes_titled(report, NOTE_ABOVE_CASHLESS_OF_DAY)


@pytest.mark.asyncio
async def test_the_editor_month_total_counts_entries_of_people_without_a_row_that_day(client, seeded):
    # The barber is not an administrator: no row on the sheet, but the sum is stored and reports count it.
    company = await seeded.get(Company, 1)
    company.reporting_end_date = date(2026, 12, 10)
    await seeded.commit()
    seeded.add_all([
        _entry(date(2026, 12, 4), BARBER, 40), _entry(DAY, ADMIN_A, 10),
        _entry(date(2026, 12, 20), ADMIN_A, 500),  # after the branch left the tenant: counts nowhere
    ])
    await seeded.commit()

    data = await _get(client, company_id=1)

    assert set(_rows(data)) == {ADMIN_A, ADMIN_B}
    assert (data['month_total_value'], data['total_value'], _rows(data)[ADMIN_A]['month_value']) == (50.0, 10.0, 10.0)
    narrowed = await _get(client, company_id=1, staff_id=ADMIN_A)
    assert narrowed['month_total_value'] == 10.0


@pytest.mark.asyncio
async def test_the_editor_cashless_follows_who_entered(client, seeded):
    seeded.add_all([_pay(1, 9, 100.0), _shift(ADMIN_A, 10, 22), _shift(ADMIN_B, 10, 22)])
    await seeded.commit()
    assert (await _save(client, [_item(ADMIN_A, 30.0)])).status_code == 200

    rows = _rows(await _get(client, company_id=1))
    assert (rows[ADMIN_A]['cashless_shift'], rows[ADMIN_A]['share_pct']) == (100.0, 30.0)
    assert (rows[ADMIN_B]['cashless_shift'], rows[ADMIN_B]['share_pct']) == (0.0, None)

    # The colleague saves later and the pool is split again.
    assert (await _save(client, [_item(ADMIN_B, 20.0)])).status_code == 200
    rows = _rows(await _get(client, company_id=1))
    assert (rows[ADMIN_A]['cashless_shift'], rows[ADMIN_A]['share_pct']) == (50.0, 60.0)
    assert (rows[ADMIN_B]['cashless_shift'], rows[ADMIN_B]['share_pct']) == (50.0, 40.0)


@pytest.mark.asyncio
async def test_a_blocked_month_is_not_nothing_entered_in_the_missing_months_note(client, seeded):
    seeded.add_all([_pay(10, 9, 500.0, day=date(2026, 10, 20)), _legacy(10, 1000.0, through=date(2026, 10, 26))])
    await seeded.commit()

    response = await client.get(REPORT, headers=_auth('owner'), params={
        'report_id': 'payment_methods', 'start_date': '2026-09-01', 'end_date': '2026-10-25', 'company_id': 1,
    })
    assert response.status_code == 200, response.text
    data = response.json()['data']
    _, branch = await _breakdown(seeded, date(2026, 9, 1), date(2026, 10, 25))
    # October is entered, only not countable here; September is the gap.
    assert [item['month'] for item in branch['yandex_pay_unapplied_months']] == ['2026-10']
    assert branch['yandex_pay_missing_months'] == ['2026-09']
    assert branch['yandex_pay'] is None

    (not_counted,) = notes_titled(data, NOTE_NOT_COUNTED)
    (missing,) = notes_titled(data, NOTE_MISSING_MONTHS)
    assert month_label('2026-10') in not_counted['text']
    # The period ends before the cutover: the note must not talk about days outside it.
    assert f'{DAILY_ENTRY_FROM:%d.%m.%Y}' not in not_counted['text']
    # The gap is listed by its month; a branch with nothing entered at all is named without months, and here the
    # branch is named once, with its month: a blocked month is entered, only not counted.
    assert month_label('2026-09') in missing['text'] and month_label('2026-10') not in missing['text']
    assert missing['text'].count('Alpha') == 1


def test_branches_with_the_same_blocked_months_share_one_phrase():
    blocked = [{'month': '2026-10', 'reason': payment_methods.REASON_STARTS_MID_MONTH, 'data_through': None}]
    branches = [{'title': name, 'yandex_pay_unapplied_months': blocked} for name in ('Alpha', 'Beta', 'Gamma')]

    # Every branch shares the month: it is said once and no branch needs naming.
    text = reports_payments._unapplied_phrases(branches, branches, date(2026, 12, 31))
    assert text.count(month_label('2026-10')) == 1
    assert not any(branch['title'] in text for branch in branches)

    # Two of three: the month is still said once, and the two that have it are named, the third is not.
    text = reports_payments._unapplied_phrases(branches[:2], branches, date(2026, 12, 31))
    assert text.count(month_label('2026-10')) == 1
    assert 'Alpha' in text and 'Beta' in text and 'Gamma' not in text


def test_each_blocked_month_is_explained_by_its_own_reason():
    mid_month = {'month': '2026-10', 'reason': payment_methods.REASON_STARTS_MID_MONTH, 'data_through': None}
    beyond = {'month': '2026-10', 'reason': payment_methods.REASON_BEYOND_PERIOD, 'data_through': '2026-10-26'}

    def phrase(item):
        branches = [{'title': 'Alpha', 'yandex_pay_unapplied_months': [item]}]
        return reports_payments._unapplied_phrases(branches, branches, date(2026, 12, 31))

    # A sum that reaches past the period end names the day it reaches; a period that starts late has no such day.
    assert format_day(date(2026, 10, 26), 2026) in phrase(beyond)
    assert format_day(date(2026, 10, 26), 2026) not in phrase(mid_month)
    assert phrase(mid_month) != phrase(beyond)


def test_a_blocked_month_writes_its_day_against_the_year_the_period_ends_in():
    """A sum that reaches into next year's period names the day with its own year: "26.10" would read as 2027."""
    day = date(2026, 10, 26)
    branches = [{
        'title': 'Alpha',
        'yandex_pay_unapplied_months': [
            {'month': '2026-10', 'reason': payment_methods.REASON_BEYOND_PERIOD, 'data_through': day.isoformat()}
        ],
    }]

    text = reports_payments._unapplied_phrases(branches, branches, date(2027, 6, 30))

    assert format_day(day, 2027) != format_day(day, day.year)  # the check below is not vacuous
    assert format_day(day, 2027) in text


# --- the daily editor under a competing save, and the rows it must refuse ----------------------------------------


def _daily_row(staff_id, amount, day=DAY, company_id=1):
    return ManualPaymentDailyAmount(
        day=day, company_id=company_id, staff_id=staff_id, method_code='yandex_pay', amount=amount,
        updated_at=FROZEN_NOW,
    )


def _competitor_commits_after_the_read(monkeypatch, competitor):
    """Let `competitor(db)` commit once, between the editor's read of the day's rows and its guarded write.

    The competing write is its own commit, before the save writes anything. The rows already read stay stale in the
    session (`expire_on_commit=False`), so the save's own comparison with them still passes: only the guards of
    the write itself can notice, as in production where the other save is another transaction.
    """
    real_stored = yandex_pay_daily._stored_for_day
    fired = []

    async def stale_read(db, day, company_ids):
        rows = await real_stored(db, day, company_ids)
        if not fired:
            fired.append(True)
            await competitor(db)
            await db.commit()
        return rows

    monkeypatch.setattr(yandex_pay_daily, '_stored_for_day', stale_read)


@pytest.mark.asyncio
@pytest.mark.parametrize('new_value', [111.0, None], ids=['overwrite', 'clear'])
async def test_a_sum_changed_between_the_read_and_the_write_is_a_conflict_and_leaves_the_batch_unwritten(
    client, seeded, monkeypatch, new_value
):
    """Lost update: a colleague saves B's sum after our read. The `amount = previous` guard and the rowcount check
    are the only things that see it; without them the colleague's sum is overwritten or deleted, and the row of A
    written just before it stays in the base although the answer was a 409."""
    seeded.add_all([_daily_row(ADMIN_A, 100), _daily_row(ADMIN_B, 200)])
    await seeded.commit()

    async def colleague_changes_b(db):
        await db.execute(
            ManualPaymentDailyAmount.__table__.update()
            .where(ManualPaymentDailyAmount.staff_id == ADMIN_B)
            .values(amount=250)
        )

    _competitor_commits_after_the_read(monkeypatch, colleague_changes_b)
    response = await _save(client, [_item(ADMIN_A, 111.0, 100.0), _item(ADMIN_B, new_value, 200.0)])

    assert response.status_code == 409
    assert await _stored(seeded) == [(ADMIN_A, DAY, 100.0), (ADMIN_B, DAY, 250.0)]
    assert await _audits(seeded) == []


@pytest.mark.asyncio
async def test_a_first_entry_lost_to_a_colleague_is_a_conflict_and_the_retry_works(client, seeded, monkeypatch):
    """Two people fill the same empty cell at once: the unique index refuses the second insert. Without the
    `IntegrityError` handling that is a 500, and the row of A inserted just before it would stay."""

    async def colleague_enters_b(db):
        db.add(_daily_row(ADMIN_B, 300))

    _competitor_commits_after_the_read(monkeypatch, colleague_enters_b)
    response = await _save(client, [_item(ADMIN_A, 10.0), _item(ADMIN_B, 20.0)])

    assert response.status_code == 409
    assert await _stored(seeded) == [(ADMIN_B, DAY, 300.0)]
    assert await _audits(seeded) == []

    reloaded = _rows(await _get(client))
    assert (reloaded[ADMIN_A]['value'], reloaded[ADMIN_B]['value']) == (None, 300.0)
    retry = await _save(client, [_item(ADMIN_A, 10.0), _item(ADMIN_B, 20.0, 300.0)])
    assert retry.status_code == 200
    assert await _stored(seeded) == [(ADMIN_A, DAY, 10.0), (ADMIN_B, DAY, 20.0)]
    assert len(await _audits(seeded)) == 1


@pytest.mark.asyncio
async def test_a_batch_writes_its_rows_in_key_order_whatever_order_the_editor_posts_them(client, seeded):
    """Two saves over the same rows must wait on each other in one direction only; the payload order (the editor's
    row order, different for every user's sorting) could cross the waits into a PostgreSQL deadlock, a 500."""
    response = await _save(client, [_item(20, 3.0, company_id=2), _item(ADMIN_B, 2.0), _item(ADMIN_A, 1.0)])

    assert response.status_code == 200, response.text
    written = (await seeded.execute(select(ManualPaymentDailyAmount).order_by(ManualPaymentDailyAmount.id))).scalars()
    assert [(row.company_id, row.staff_id) for row in written] == [(1, ADMIN_A), (1, ADMIN_B), (2, 20)]


@pytest.mark.asyncio
@pytest.mark.parametrize('end_offset, status', [(-1, 400), (0, 200)], ids=['left_the_day_before', 'leaves_that_day'])
async def test_a_branch_that_left_the_tenant_before_the_day_refuses_the_whole_batch(
    client, seeded, end_offset, status
):
    """Both ends of the reporting window are inclusive. A sum for a day after it would be invisible to every
    report, and one such row must not let the rest of the batch (another branch) through half-written."""
    company = await seeded.get(Company, 1)
    company.reporting_end_date = DAY + timedelta(days=end_offset)
    await seeded.commit()

    response = await _save(client, [_item(ADMIN_A, 10.0), _item(20, 5.0, company_id=2)])

    assert response.status_code == status, response.text
    expected = [(ADMIN_A, DAY, 10.0), (20, DAY, 5.0)] if status == 200 else []
    assert await _stored(seeded) == expected
    assert len(await _audits(seeded)) == (1 if status == 200 else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('call, rows', [
    pytest.param({}, [{'company_id': 1, 'value': 5.0}], id='no_staff_id'),
    pytest.param({}, [{'company_id': 'x', 'staff_id': ADMIN_A, 'value': 5.0}], id='company_id_not_a_number'),
    pytest.param({'company_id': 1}, [_item(20, 5.0, company_id=2)], id='other_company_than_the_selected_one'),
    pytest.param({'allowed_company_ids': [1]}, [_item(20, 5.0, company_id=2)], id='company_outside_the_allowed'),
    pytest.param(
        {'allowed_staff_keys': frozenset({(1, ADMIN_A)})}, [_item(ADMIN_B, 5.0)], id='staff_not_among_own_rows'
    ),
])
async def test_a_row_outside_the_selection_or_the_access_refuses_the_whole_batch(seeded, call, rows):
    """The service is the safety net behind the router checks: a row the caller may not send refuses the batch,
    including the valid row in front of it."""
    batch = [_item(ADMIN_A, 3.0), *rows]

    with pytest.raises(ValueError) as refusal:
        await save_yandex_pay_daily(
            seeded, DAY.isoformat(), call.get('company_id'), None, batch,
            allowed_company_ids=call.get('allowed_company_ids'), allowed_staff_keys=call.get('allowed_staff_keys'),
            actor_user_id=1, portal_account_id=1,
        )

    assert not isinstance(refusal.value, payment_methods.PaymentRowNotOpen)
    assert await _stored(seeded) == []
    assert await _audits(seeded) == []


@pytest.mark.asyncio
async def test_saving_no_rows_changes_nothing_and_answers_with_the_editor(client, seeded):
    """A smoke test of the empty payload: the answer is the editor exactly as a fresh read shows it.

    The early return for an empty batch is an optimisation, so this cannot tell it from the full path; it catches
    an empty save that answers without the rows, or that writes a row or an audit event on the way.
    """
    before = await _get(client)

    response = await _save(client, [])

    assert response.status_code == 200
    assert response.json()['data']['rows'] == before['rows'] != []
    assert await _stored(seeded) == [] and await _audits(seeded) == []
