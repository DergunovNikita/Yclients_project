"""A seeded world, the views asked of it and the snapshot check of the characterization tests of the Plan/fact
and the Overview.

Branch 1 is the rich one (levels, administrators whose role changes between months, rebooked visits, a KPI group,
goods, manual facts, schedule coverage for March only); branch 2 is a lone barber; branch 3 left the tenant.
"""
import json
import math
import os
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import dashboard_service
from kpi_helpers import four_groups, group_member, group_plan_pct
from models import (
    Appointment,
    Company,
    FinancialTransaction,
    GoodTransaction,
    Group,
    ManualFactMetric,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    Staff,
    StaffSchedule,
    SyncSourceState,
    Transaction,
)
from sync_control import STAFF_SCHEDULE_SOURCE

SNAPSHOT_DIR = Path(__file__).parent / 'data'

FACTUAL_AT = datetime(2026, 1, 1, 12, 0)
MARCH = (date(2025, 3, 1), date(2025, 3, 31))
APRIL = (date(2025, 4, 1), date(2025, 4, 30))
# Two months: the roles of the people differ between them, so the answer is built from two role segments.
WINDOW = (MARCH[0], APRIL[1])
SEEDED_AT = datetime(2025, 1, 1)

WAX_SERVICE, CAMOUFLAGE_SERVICE, PLAIN_SERVICE = 10, 11, 12
GOODS_SALE_TYPE_ID = 1

BASE_BARBER, TOP_BARBER, ADMIN_A, ADMIN_B, IDLE_BARBER, BETA_BARBER, GONE_BARBER, BETA_ADMIN = 1, 2, 3, 4, 5, 6, 7, 8


def _visit(id, company_id, client_id, staff_id, day, *, created=None, attendance=1, hour=12):
    return Appointment(
        id=id, company_id=company_id, client_id=client_id, staff_id=staff_id, date=day,
        datetime=datetime.combine(day, time(hour)), attendance=attendance,
        create_date=created or datetime(2024, 1, 1, 9),
    )


def _service_line(visit_id, company_id, service_id, cost, amount=1):
    return Transaction(
        id=visit_id * 10 + service_id, appointment_id=visit_id, company_id=company_id, service_id=service_id,
        service_title=f'service {service_id}', cost=cost, first_cost=cost, amount=amount,
    )


def _payment(id, company_id, visit_id, staff_id, day, amount, service_id):
    return FinancialTransaction(
        id=id, company_id=company_id, record_id=visit_id, visit_id=visit_id, master_id=staff_id,
        sold_item_id=service_id, sold_item_type='service', amount=amount, date=datetime.combine(day, time(12)),
    )


def _plan(month, company_id, staff_id, category, code, value):
    first, last = (MARCH, APRIL)[month - 3]
    return PlanMetric(
        period_start=first, period_end=last, company_id=company_id, staff_id=staff_id, staff_category=category,
        metric_code=code, value=value, updated_at=SEEDED_AT,
    )


def _window_plan(company_id, staff_id, category, code, value):
    return PlanMetric(
        period_start=WINDOW[0], period_end=WINDOW[1], company_id=company_id, staff_id=staff_id,
        staff_category=category, metric_code=code, value=value, updated_at=SEEDED_AT,
    )


def _manual(code, company_id, staff_id, start, end, value):
    return ManualFactMetric(
        period_start=start, period_end=end, company_id=company_id, staff_id=staff_id, metric_code=code,
        value=value, updated_at=SEEDED_AT,
    )


async def seed_world(db) -> None:
    """Three branches of one tenant; the third has left the tenant before the window.

    Branch 1: two barbers of different levels, two administrators (one of them a barber in March), a barber with
    nothing to show, rebooked visits, paid services of a KPI group, a goods sale, schedules covering March only,
    manual reviews and OPZ (daily rows and a whole legacy month), a plan with the branch's rules.
    Branch 2: one barber with a few visits and no administrator.
    """
    db.add_all([
        Group(id=1, title='Group'),
        Company(id=1, title='Alpha', timezone='UTC', group_id=1, portal_account_id=1),
        Company(id=2, title='Beta', timezone='UTC', group_id=1, portal_account_id=1),
        Company(id=3, title='Gone', timezone='UTC', group_id=1, portal_account_id=1,
                reporting_end_date=date(2025, 2, 28)),
        *four_groups(1),
        group_member(1, WAX_SERVICE, 1),
        group_member(2, WAX_SERVICE, 1),
        group_member(1, CAMOUFLAGE_SERVICE, 2),
    ])
    await db.flush()
    db.add_all([
        Staff(id=BASE_BARBER, name='Base barber', position='Барбер', position_id=100, company_id=1),
        Staff(id=TOP_BARBER, name='Top barber', position='ТОП-барбер', position_id=200, company_id=1),
        Staff(id=ADMIN_A, name='Admin A', position='Администратор', position_id=300, company_id=1),
        # A barber in March and an administrator from April: the plan rows below say so month by month.
        Staff(id=ADMIN_B, name='Admin B', position='Барбер', position_id=100, company_id=1),
        Staff(id=IDLE_BARBER, name='Idle barber', position='Барбер', position_id=100, company_id=1),
        Staff(id=BETA_BARBER, name='Beta barber', position='ТОП Барбер', position_id=201, company_id=2),
        Staff(id=GONE_BARBER, name='Gone barber', position='Барбер', position_id=100, company_id=3),
        Staff(id=BETA_ADMIN, name='Beta admin', position='Администратор', position_id=300, company_id=2),
    ])
    await db.flush()
    db.add_all([
        # Branch 1, March.
        _visit(1, 1, 1, BASE_BARBER, date(2025, 3, 3)),
        _visit(2, 1, 1, TOP_BARBER, date(2025, 3, 20), created=datetime(2025, 3, 3, 13)),
        _visit(3, 1, 1, BASE_BARBER, date(2025, 4, 10), attendance=0, created=datetime(2025, 3, 20, 13)),
        _visit(4, 1, 2, BASE_BARBER, date(2025, 1, 10)),
        _visit(5, 1, 2, BASE_BARBER, date(2025, 3, 5)),
        _visit(6, 1, 3, TOP_BARBER, date(2025, 3, 7)),
        _visit(7, 1, 6, ADMIN_A, date(2025, 3, 12)),
        _visit(8, 1, 7, ADMIN_B, date(2025, 3, 14), created=datetime(2025, 3, 1, 9)),
        # Branch 1, April.
        _visit(9, 1, 4, ADMIN_B, date(2025, 4, 2)),
        _visit(10, 1, 5, BASE_BARBER, date(2025, 4, 8)),
        _visit(11, 1, 3, TOP_BARBER, date(2025, 4, 15), created=datetime(2025, 3, 7, 14)),
        _visit(12, 1, 5, TOP_BARBER, date(2025, 4, 22), created=datetime(2025, 4, 8, 15)),
        # Branch 2.
        _visit(20, 2, 7, BETA_BARBER, date(2025, 3, 6)),
        _visit(21, 2, 8, BETA_BARBER, date(2025, 4, 9)),
        _visit(22, 2, 7, BETA_BARBER, date(2025, 4, 20), created=datetime(2025, 3, 6, 15)),
        _visit(23, 2, 9, BETA_ADMIN, date(2025, 4, 25)),
        # A visit of the branch that left: it must not reach the network.
        _visit(30, 3, 9, GONE_BARBER, date(2025, 2, 10)),
    ])
    await db.flush()
    paid = [
        (1, 1, BASE_BARBER, date(2025, 3, 3), WAX_SERVICE, 1500.0),
        (2, 1, TOP_BARBER, date(2025, 3, 20), PLAIN_SERVICE, 2500.0),
        (5, 1, BASE_BARBER, date(2025, 3, 5), CAMOUFLAGE_SERVICE, 1200.0),
        (6, 1, TOP_BARBER, date(2025, 3, 7), WAX_SERVICE, 1800.0),
        (7, 1, ADMIN_A, date(2025, 3, 12), PLAIN_SERVICE, 900.0),
        (9, 1, ADMIN_B, date(2025, 4, 2), WAX_SERVICE, 1000.0),
        (10, 1, BASE_BARBER, date(2025, 4, 8), PLAIN_SERVICE, 2000.0),
        (11, 1, TOP_BARBER, date(2025, 4, 15), WAX_SERVICE, 2200.0),
        (20, 2, BETA_BARBER, date(2025, 3, 6), PLAIN_SERVICE, 3000.0),
        (21, 2, BETA_BARBER, date(2025, 4, 9), WAX_SERVICE, 2600.0),
    ]
    for visit_id, company_id, staff_id, day, service_id, amount in paid:
        db.add(_service_line(visit_id, company_id, service_id, amount))
        db.add(_payment(visit_id, company_id, visit_id, staff_id, day, amount, service_id))
    db.add_all([
        GoodTransaction(
            id=1, company_id=1, type_id=GOODS_SALE_TYPE_ID, master_id=BASE_BARBER, amount=-2, cost=300.0,
            good_title='Шампунь', date=datetime(2025, 3, 15, 12),
        ),
        GoodTransaction(
            id=2, company_id=1, type_id=GOODS_SALE_TYPE_ID, master_id=ADMIN_A, amount=-1, cost=450.0,
            good_title='Воск', date=datetime(2025, 4, 12, 12),
        ),
        GoodTransaction(
            id=3, company_id=2, type_id=GOODS_SALE_TYPE_ID, master_id=BETA_BARBER, amount=-1, cost=200.0,
            good_title='Шампунь', date=datetime(2025, 4, 9, 12),
        ),
    ])
    db.add_all([
        StaffSchedule(staff_id=ADMIN_A, company_id=1, date=day, slot_from=time(9), slot_to=time(21))
        for day in (date(2025, 3, 3), date(2025, 3, 5), date(2025, 3, 7), date(2025, 3, 12), date(2025, 3, 20))
    ])
    # Schedules are known for March only: April's administrators have no coverage to be judged by.
    db.add(SyncSourceState(
        company_id=1, source=STAFF_SCHEDULE_SOURCE, period_start=MARCH[0], period_end=MARCH[1],
    ))
    for month in (3, 4):
        db.add_all([
            _plan(month, 1, None, None, 'revenue', 100000.0 * month),
            _plan(month, 1, None, None, 'clients', 40.0 * month),
            _plan(month, 2, None, None, 'revenue', 30000.0),
            _plan(month, 1, BASE_BARBER, 'barber', 'clients', 20.0),
            _plan(month, 1, TOP_BARBER, 'barber', 'clients', 18.0),
            _plan(month, 1, ADMIN_A, 'administrator', 'clients', 35.0),
            _plan(month, 1, ADMIN_A, 'administrator', 'reviews_qty', 10.0),
            _plan(month, 1, ADMIN_B, 'barber' if month == 3 else 'administrator', 'clients', 12.0),
            _plan(month, 2, BETA_BARBER, 'barber', 'clients', 15.0),
            PlanBranchSetting(
                period_start=(MARCH, APRIL)[month - 3][0], period_end=(MARCH, APRIL)[month - 3][1], company_id=1,
                cosmo_pct=0.1, opz_pct=0.25, cosmo_price=300.0, updated_at=SEEDED_AT,
            ),
            group_plan_pct(1, 1, 0.15, *(MARCH, APRIL)[month - 3]),
        ])
    db.add_all([
        _window_plan(1, None, None, 'revenue', 300000.0),
        _window_plan(1, None, None, 'clients', 140.0),
        _window_plan(2, None, None, 'revenue', 60000.0),
        _window_plan(1, BASE_BARBER, 'barber', 'clients', 40.0),
        _window_plan(1, TOP_BARBER, 'barber', 'clients', 36.0),
        _window_plan(1, ADMIN_A, 'administrator', 'clients', 70.0),
        _window_plan(2, BETA_BARBER, 'barber', 'clients', 30.0),
        PlanStaffInput(
            period_start=WINDOW[0], period_end=WINDOW[1], company_id=1, staff_id=BASE_BARBER,
            staff_category='barber', clients=40.0, avg_check_total=2000.0, updated_at=SEEDED_AT,
        ),
    ])
    db.add_all([
        _plan(3, 2, BETA_ADMIN, 'administrator', 'clients', 11.0),
        _plan(4, 2, BETA_ADMIN, 'administrator', 'reviews_qty', 6.0),
        _manual('reviews_qty', 2, BETA_ADMIN, date(2025, 4, 8), date(2025, 4, 8), 5.0),
        _manual('opz_qty', 2, BETA_ADMIN, date(2025, 4, 9), date(2025, 4, 9), 3.0),
    ])
    db.add_all([
        # Daily rows for the days of April and a whole legacy month for March.
        _manual('reviews_qty', 1, ADMIN_A, date(2025, 4, 3), date(2025, 4, 3), 4.0),
        _manual('opz_qty', 1, ADMIN_A, date(2025, 4, 9), date(2025, 4, 9), 2.0),
        _manual('reviews_qty', 1, ADMIN_B, date(2025, 4, 5), date(2025, 4, 5), 1.0),
        _manual('reviews_qty', 1, ADMIN_A, MARCH[0], MARCH[1], 6.0),
        _manual('opz_qty', 1, ADMIN_A, MARCH[0], MARCH[1], 3.0),
    ])
    await db.commit()


# name -> (arguments of fetch_plan_fact after the session; the window is WINDOW unless `window` is given).
SCENARIOS: dict[str, dict[str, Any]] = {
    'branch': {'company_id': 1},
    'branch_march': {'company_id': 1, 'window': MARCH},
    'branch_ratings': {'company_id': 1, 'for_ratings': True},
    'branch_level': {'company_id': 1, 'staff_position_ids': frozenset({200})},
    'branch_level_ratings': {'company_id': 1, 'staff_position_ids': frozenset({100}), 'for_ratings': True},
    'branch_group': {'company_id': 1, 'staff_id': frozenset({BASE_BARBER, ADMIN_B, IDLE_BARBER})},
    'branch_group_ratings': {'company_id': 1, 'staff_id': frozenset({TOP_BARBER, ADMIN_A}), 'for_ratings': True},
    'branch_without_branch_row': {'company_id': 1, 'include_branch_row': False},
    'branch_without_branch_row_ratings': {'company_id': 1, 'include_branch_row': False, 'for_ratings': True},
    'branch_beta': {'company_id': 2},
    'branch_march_ratings': {'company_id': 1, 'window': MARCH, 'for_ratings': True},
    'selected_barber_without_branch_row_march': {'staff_id': BASE_BARBER, 'include_branch_row': False, 'window': MARCH},
    'branch_group_idle_ratings': {'company_id': 1, 'staff_id': frozenset({IDLE_BARBER, ADMIN_A}), 'for_ratings': True},
    'network_group_idle_ratings': {'staff_id': frozenset({IDLE_BARBER, BETA_BARBER}), 'for_ratings': True},
    'branch_mid_month': {'company_id': 1, 'window': (date(2025, 4, 3), date(2025, 4, 17))},
    'network_mid_month': {'window': (date(2025, 4, 3), date(2025, 4, 17))},
    'selected_barber': {'staff_id': TOP_BARBER},
    'selected_administrator': {'staff_id': ADMIN_A, 'company_id': 1},
    'selected_administrator_ratings': {'staff_id': ADMIN_A, 'for_ratings': True},
    'selected_idle_barber': {'staff_id': IDLE_BARBER},
    'selected_barber_of_another_branch': {'staff_id': TOP_BARBER, 'company_id': 2},
    'selected_barber_without_branch_row': {'staff_id': BASE_BARBER, 'include_branch_row': False},
    'network': {},
    'network_march': {'window': MARCH},
    'network_ratings': {'for_ratings': True},
    'network_level': {'staff_position_ids': frozenset({100, 201})},
    'network_level_ratings': {'staff_position_ids': frozenset({200}), 'for_ratings': True},
    'network_group': {'staff_id': frozenset({TOP_BARBER, BETA_BARBER, IDLE_BARBER})},
    'network_group_one_branch': {'staff_id': frozenset({BASE_BARBER, IDLE_BARBER})},
    'network_group_ratings': {'staff_id': frozenset({ADMIN_A, BETA_BARBER}), 'for_ratings': True},
    'network_without_branch_row': {'include_branch_row': False},
    'network_allowed_one_branch': {'allowed_company_ids': [1], 'force_allowed': True},
    'network_allowed_nothing': {'allowed_company_ids': [], 'force_allowed': True},
    'unknown_branch': {'company_id': 999},
    'unknown_branch_ratings': {'company_id': 999, 'for_ratings': True},
    'unknown_branch_level': {'company_id': 999, 'staff_position_ids': frozenset({100})},
    'unknown_branch_group': {'company_id': 999, 'staff_id': frozenset({BASE_BARBER, TOP_BARBER})},
    'unknown_branch_group_ratings': {
        'company_id': 999, 'staff_id': frozenset({BASE_BARBER, TOP_BARBER}), 'for_ratings': True,
    },
    'branch_that_left': {'company_id': 3},
    'departed_branch_with_selected_staff': {'company_id': 3, 'staff_id': GONE_BARBER},
    'unknown_staff': {'staff_id': 999},
    'unknown_staff_ratings': {'staff_id': 999, 'for_ratings': True},
}


async def run_scenario(db, name: str) -> dict[str, Any]:
    arguments = dict(SCENARIOS[name])
    start, end = arguments.pop('window', WINDOW)
    db.info.clear()
    return await dashboard_service.fetch_plan_fact(db, start, end, factual_at=FACTUAL_AT, **arguments)


# name -> arguments of fetch_summary after the session; the window is WINDOW unless `window` is given.
SUMMARY_SCENARIOS: dict[str, dict[str, Any]] = {
    'network': {},
    'network_month': {'window': MARCH, 'period_preset': 'month'},
    'branch': {'company_id': 1},
    'branch_beta': {'company_id': 2},
    'branch_mid_month': {'company_id': 1, 'window': (date(2025, 4, 3), date(2025, 4, 17))},
    'network_mid_month': {'window': (date(2025, 4, 3), date(2025, 4, 17))},
    'barber': {'company_id': 1, 'staff_id': TOP_BARBER},
    'administrator': {'company_id': 1, 'staff_id': ADMIN_A},
    'administrator_month': {'company_id': 1, 'staff_id': ADMIN_A, 'window': MARCH, 'period_preset': 'month'},
    'administrator_without_schedule': {'company_id': 1, 'staff_id': ADMIN_B, 'window': APRIL},
    'group': {'company_id': 1, 'staff_id': frozenset({BASE_BARBER, TOP_BARBER})},
    'group_of_an_administrator_and_a_barber': {'staff_id': frozenset({ADMIN_A, BETA_BARBER})},
    'allowed_one_branch': {'allowed_company_ids': [1]},
    'allowed_nothing': {'allowed_company_ids': []},
    'branch_that_left': {'company_id': 3},
}


async def run_summary(db, name: str) -> dict[str, Any]:
    arguments = dict(SUMMARY_SCENARIOS[name])
    start, end = arguments.pop('window', WINDOW)
    db.info.clear()
    return await dashboard_service.fetch_summary(db, start, end, factual_at=FACTUAL_AT, **arguments)


def plain(payload: Any) -> Any:
    return json.loads(json.dumps(payload, ensure_ascii=False, default=str))


def differences(expected: Any, actual: Any, path: str = '$') -> list[str]:
    """Where two payloads differ, key order included (the order is part of the response)."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        if list(expected) != list(actual):
            return [f'{path}: keys {list(expected)} != {list(actual)}']
        return [issue for key in expected for issue in differences(expected[key], actual[key], f'{path}.{key}')]
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return [f'{path}: length {len(expected)} != {len(actual)}']
        return [
            issue for index, (left, right) in enumerate(zip(expected, actual))
            for issue in differences(left, right, f'{path}[{index}]')
        ]
    if isinstance(expected, float) and isinstance(actual, float):
        return [] if math.isclose(expected, actual, rel_tol=1e-9, abs_tol=1e-9) else [f'{path}: {expected} != {actual}']
    return [] if expected == actual and type(expected) is type(actual) else [f'{path}: {expected!r} != {actual!r}']


def differences_from_snapshot(file_name: str, actual: Any) -> list[str]:
    """Differences between `actual` and the JSON under `tests/data/`; `PLAN_FACT_SNAPSHOT_UPDATE=1` rewrites it."""
    path = SNAPSHOT_DIR / file_name
    if os.environ.get('PLAN_FACT_SNAPSHOT_UPDATE'):
        SNAPSHOT_DIR.mkdir(exist_ok=True)
        path.write_text(json.dumps(actual, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return differences(json.loads(path.read_text(encoding='utf-8')), actual)
