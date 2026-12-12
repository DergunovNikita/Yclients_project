"""Saving a plan month as a whole: what is written, kept and dropped in the four plan tables, for each saving rule.

The rules live in one long function and fail silently: a plan row of a month the owner already handed in is lost or
doubled. Every scenario seeds a stored month, saves a payload, and compares **every row** of `plan_metrics`,
`plan_staff_inputs`, `plan_branch_settings` and `plan_branch_group_settings` (all columns but `id`) with a table
written here. The numbers come from the typed inputs (clients x percent), the clock is frozen so `updated_at` is
either the save's own moment or the seeded one of a row the save must not touch.
"""

import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select, update

import dashboard_service
import manual_fact_editor
import plan_settings
import staff_roles
from plan_settings import save_plan_settings
from kpi_helpers import kpi_group
from models import (
    Company,
    Group,
    PlanBranchGroupSetting,
    PlanBranchSetting,
    PlanMetric,
    PlanStaffInput,
    PortalAuditEvent,
    Staff,
)

MONTH = '2025-01'
START, END = date(2025, 1, 1), date(2025, 1, 31)
NOW = datetime(2025, 3, 1, 9, 0)
SEEDED = datetime(2025, 1, 5, 12, 0)
PLAN = dashboard_service.PLAN_SETTINGS_SOURCE
SHEET, SHEET_SUM = 'google_sheet', 'google_sheet:staff_sum'

TABLE_BY_NAME = {
    'plan_metrics': PlanMetric.__table__,
    'plan_staff_inputs': PlanStaffInput.__table__,
    'plan_branch_settings': PlanBranchSetting.__table__,
    'plan_branch_group_settings': PlanBranchGroupSetting.__table__,
}
STAFF_FIELDS = ('clients', 'avg_check_total', 'reviews_qty', 'cosmo_qty', 'extra_services_qty', 'extra_services_pct')
GROUP_ID_BY_CODE = {'wax_qty': 1, 'kpi_2': 2, 'kpi_3': 3}

# Percents as typed in the editor; the stored value is the fraction.
RULES = {1: {'cosmo': 5, 'opz': 20, 'price': 300}, 2: {'opz': 10}}
BRANCH_1 = {'company_id': 1, 'cosmo_pct': 5, 'opz_pct': 20, 'cosmo_price': 300, 'group_pcts': {}}
BRANCH_2 = {'company_id': 2, 'opz_pct': 10, 'group_pcts': {}}
BARBER_10 = {'company_id': 1, 'staff_id': 10, 'staff_category': 'barber', 'clients': 100, 'avg_check_total': 1000}
BARBER_11 = {'company_id': 1, 'staff_id': 11, 'staff_category': 'barber', 'clients': 60, 'avg_check_total': 800}
ADMIN_20 = {'company_id': 1, 'staff_id': 20, 'staff_category': 'administrator', 'clients': 80, 'reviews_qty': 5}
BARBER_30 = {'company_id': 2, 'staff_id': 30, 'staff_category': 'barber', 'clients': 40, 'avg_check_total': 700}
FIRED_12 = {'company_id': 1, 'staff_id': 12, 'staff_category': 'barber', 'clients': 40, 'avg_check_total': 900}
MIRROR_13 = {'company_id': 1, 'staff_id': 13, 'staff_category': 'barber', 'clients': 10, 'avg_check_total': 500}
FULL_PAYLOAD = ([BRANCH_1, BRANCH_2], [BARBER_10, BARBER_11, ADMIN_20, BARBER_30])


# --- the expected tables ---------------------------------------------------------------------------------------

def _tables(*, metrics=(), inputs=(), settings=(), groups=()) -> dict[str, list[dict]]:
    return {
        'plan_metrics': list(metrics),
        'plan_staff_inputs': list(inputs),
        'plan_branch_settings': list(settings),
        'plan_branch_group_settings': list(groups),
    }


def _merge(*tables: dict[str, list[dict]]) -> dict[str, list[dict]]:
    return {name: [row for table in tables for row in table[name]] for name in TABLE_BY_NAME}


def _metric(company, staff, category, code, value, *, source=PLAN, at=NOW) -> dict:
    return {
        'period_start': START, 'period_end': END, 'company_id': company, 'staff_id': staff,
        'staff_category': category, 'metric_code': code, 'value': float(value), 'source': source, 'updated_at': at,
    }


def _metrics(company, staff, category, values, *, skip=(), at=NOW) -> list[dict]:
    """The rows the save generates for one entity; `skip` — codes a foreign row of the same key keeps instead."""
    return [_metric(company, staff, category, code, value, at=at) for code, value in values.items() if code not in skip]


def _input(payload, at=NOW) -> dict:
    return {
        'period_start': START, 'period_end': END, 'company_id': payload['company_id'],
        'staff_id': payload['staff_id'], 'staff_category': payload['staff_category'],
        **{field_name: (None if payload.get(field_name) is None else float(payload[field_name]))
           for field_name in STAFF_FIELDS},
        'updated_at': at,
    }


def _setting(payload, at=NOW) -> dict:
    def fraction(name):
        return None if payload.get(name) is None else payload[name] / 100.0

    return {
        'period_start': START, 'period_end': END, 'company_id': payload['company_id'],
        'cosmo_pct': fraction('cosmo_pct'), 'opz_pct': fraction('opz_pct'),
        'cosmo_price': None if payload.get('cosmo_price') is None else float(payload['cosmo_price']),
        'updated_at': at,
    }


def _group_setting(company, code, percent, at=NOW) -> dict:
    return {
        'period_start': START, 'period_end': END, 'company_id': company, 'group_id': GROUP_ID_BY_CODE[code],
        'pct': percent / 100.0, 'updated_at': at,
    }


def _barber_values(payload, *, groups=None) -> dict[str, float]:
    """Plan of a barber: clients x branch percents, revenue = clients x check, extras = the groups' pieces."""
    rules = RULES[payload['company_id']]
    clients, check = payload['clients'], payload['avg_check_total']
    cosmo_qty = clients * rules.get('cosmo', 0) // 100
    opz_qty = clients * rules.get('opz', 0) // 100
    pieces = {code: clients * percent // 100 for code, percent in (groups or {}).items()}
    values = {
        'revenue': clients * check, 'avg_check_total': check, 'clients': clients, **pieces,
        'cosmo_qty': cosmo_qty, 'cosmo_sum': cosmo_qty * rules.get('price', 0),
        'opz_qty': opz_qty, 'opz_pct': 100.0 * opz_qty / clients,
    }
    if pieces:
        values['extra_services_qty'] = sum(pieces.values())
        values['extra_services_pct'] = 100.0 * sum(pieces.values()) / clients
    return values


def _admin_values(payload) -> dict[str, float]:
    opz_qty = payload['clients'] * RULES[payload['company_id']]['opz'] // 100
    return {
        'clients': payload['clients'], 'reviews_qty': payload['reviews_qty'],
        'opz_qty': opz_qty, 'opz_pct': 100.0 * opz_qty / payload['clients'],
    }


def _branch_values(barbers: list[dict[str, float]], reviews=0) -> dict[str, float]:
    """The branch plan is the barbers' sum (an administrator adds only reviews), its ratios recomputed."""
    derived = ('avg_check_total', 'opz_pct', 'extra_services_pct')
    values: dict[str, float] = {}
    for barber in barbers:
        for code, value in barber.items():
            if code not in derived:
                values[code] = values.get(code, 0) + value
    if reviews:
        values['reviews_qty'] = reviews
    values['avg_check_total'] = values['revenue'] / values['clients']
    values['opz_pct'] = 100.0 * values['opz_qty'] / values['clients']
    if 'extra_services_qty' in values:
        values['extra_services_pct'] = 100.0 * values['extra_services_qty'] / values['clients']
    return values


# --- the stored month before a save ------------------------------------------------------------------------------

def _foreign(company, staff, code, value, *, source=SHEET) -> dict:
    return _metric(company, staff, 'barber' if staff is not None else None, code, value, source=source, at=SEEDED)


def _saved_settings_and_inputs(staff_payloads, branch_payloads=(BRANCH_1, BRANCH_2)) -> dict[str, list[dict]]:
    """The editing inputs of a month saved earlier, as stored."""
    return _tables(
        settings=[_setting(branch, SEEDED) for branch in branch_payloads],
        inputs=[_input(staff, SEEDED) for staff in staff_payloads],
    )


async def _seed(db, tables: dict[str, list[dict]]):
    db.add_all([
        Group(id=1, title='G'),
        Company(id=1, title='A', group_id=1, portal_account_id=1),
        Company(id=2, title='B', group_id=1, portal_account_id=1),
        Staff(id=10, name='Barber 10', position='Барбер', company_id=1),
        Staff(id=11, name='Barber 11', position='Барбер', company_id=1),
        Staff(id=20, name='Admin 20', position='Администратор', company_id=1),
        Staff(id=30, name='Barber 30', position='Барбер', company_id=2),
        Staff(id=12, name='Fired barber 12', position='Барбер', company_id=1, fired=1),
        # The account of a portal user: a fired one is still not an employee whose plan is carried on.
        Staff(id=13, name='Owner 13', position='owner', company_id=1, fired=1),
        kpi_group(1, 'wax_qty', title='Воск'),
        kpi_group(2, 'kpi_2', title='Борода', is_active=False),
        kpi_group(3, 'kpi_3', title='Брови'),
    ])
    db.add_all(
        [PlanMetric(**row) for row in tables['plan_metrics']]
        + [PlanStaffInput(**row) for row in tables['plan_staff_inputs']]
        + [PlanBranchSetting(**row) for row in tables['plan_branch_settings']]
        + [PlanBranchGroupSetting(**row) for row in tables['plan_branch_group_settings']]
    )
    await db.commit()


# --- the scenarios -----------------------------------------------------------------------------------------------

@dataclass
class Step:
    branches: list[dict]
    staff: list[dict]
    expected: Callable[[datetime], dict[str, list[dict]]]
    edited_companies: list[int]
    edited_staff: list[list[int]]
    replace_existing_plan: bool = False


@dataclass
class Scenario:
    seed: dict[str, list[dict]]
    steps: list[Step] = field(default_factory=list)


def _new_month(at):
    """Everything typed is stored; nothing foreign exists."""
    barbers_c1 = [_barber_values(BARBER_10), _barber_values(BARBER_11)]
    return _tables(
        metrics=[
            *_metrics(1, 10, 'barber', _barber_values(BARBER_10), at=at),
            *_metrics(1, 11, 'barber', _barber_values(BARBER_11), at=at),
            *_metrics(1, 20, 'administrator', _admin_values(ADMIN_20), at=at),
            *_metrics(2, 30, 'barber', _barber_values(BARBER_30), at=at),
            *_metrics(1, None, None, _branch_values(barbers_c1, reviews=5), at=at),
            *_metrics(2, None, None, _branch_values([_barber_values(BARBER_30)]), at=at),
        ],
        inputs=[_input(staff, at) for staff in (BARBER_10, BARBER_11, ADMIN_20, BARBER_30)],
        settings=[_setting(BRANCH_1, at), _setting(BRANCH_2, at)],
    )


# A sheet row of a staff member whose editing input was never saved reads as his input, and keeps its own stamp.
SHEET_ROWS_OF_11 = [
    _foreign(1, 11, 'clients', 60), _foreign(1, 11, 'avg_check_total', 800), _foreign(1, 11, 'revenue', 48000),
]


def _new_month_with_a_sheet_staff(at):
    table = _new_month(at)
    table['plan_metrics'] = [
        row for row in table['plan_metrics']
        if not (row['staff_id'] == 11 and row['metric_code'] in ('clients', 'avg_check_total', 'revenue'))
    ] + SHEET_ROWS_OF_11
    return table


# The month saved earlier, with sheet rows left on top of it by the old way of planning.
SAVED_WITH_SHEET_ROWS = _merge(
    _saved_settings_and_inputs([BARBER_10, BARBER_11, ADMIN_20, BARBER_30]),
    _tables(metrics=[
        _foreign(1, 10, 'revenue', 111),
        _foreign(1, 10, 'extra_services_qty', 222),
        _foreign(1, 11, 'revenue', 333),
        _foreign(2, 30, 'revenue', 444),
        _foreign(1, None, 'revenue', 555, source=SHEET_SUM),
        _foreign(2, None, 'revenue', 666, source=SHEET_SUM),
    ]),
)
BARBER_10_EDITED = {**BARBER_10, 'clients': 120}


def _one_staff_edited(at):
    barbers_c1 = [_barber_values(BARBER_10_EDITED), _barber_values(BARBER_11)]
    return _tables(
        metrics=[
            # Edited: his sheet rows are gone, those without a plan counterpart too (extra_services_qty).
            *_metrics(1, 10, 'barber', _barber_values(BARBER_10_EDITED), at=at),
            # Untouched: the sheet row stays as it was, the other codes are generated.
            *_metrics(1, 11, 'barber', _barber_values(BARBER_11), skip=('revenue',), at=at),
            _foreign(1, 11, 'revenue', 333),
            *_metrics(1, 20, 'administrator', _admin_values(ADMIN_20), at=at),
            *_metrics(2, 30, 'barber', _barber_values(BARBER_30), skip=('revenue',), at=at),
            _foreign(2, 30, 'revenue', 444),
            # The branch of the edited staff member is replaced, the other one keeps its sheet row.
            *_metrics(1, None, None, _branch_values(barbers_c1, reviews=5), at=at),
            *_metrics(2, None, None, _branch_values([_barber_values(BARBER_30)]), skip=('revenue',), at=at),
            _foreign(2, None, 'revenue', 666, source=SHEET_SUM),
        ],
        inputs=[_input(staff, at) for staff in (BARBER_10_EDITED, BARBER_11, ADMIN_20, BARBER_30)],
        settings=[_setting(BRANCH_1, at), _setting(BRANCH_2, at)],
    )


# Sheet rows filed under the other category than the saved one (10 is saved as a barber, 20 as an administrator), one
# of a person the save will not be given at all, and one of the administrator filed under the other branch.
SAVED_WITH_SHEET_ROWS_OF_ANOTHER_CATEGORY = _merge(
    _saved_settings_and_inputs([BARBER_10, ADMIN_20]),
    _tables(metrics=[
        _metric(1, 10, 'administrator', 'extra_services_qty', 222, source=SHEET, at=SEEDED),
        _metric(1, 20, 'barber', 'revenue', 900, source=SHEET, at=SEEDED),
        _metric(1, 11, 'administrator', 'revenue', 333, source=SHEET, at=SEEDED),
        _metric(2, 20, 'barber', 'revenue', 777, source=SHEET, at=SEEDED),
        # Names no category: nothing to file under another one, it stays as it is.
        _metric(1, 20, None, 'cosmo_qty', 5, source=SHEET, at=SEEDED),
    ]),
)


def _sheet_rows_follow_the_saved_category(at):
    return _tables(
        metrics=[
            *_metrics(1, 10, 'barber', _barber_values(BARBER_10), at=at),
            # The value stays, only the category is the saved one: the month never names two for one person.
            _metric(1, 10, 'barber', 'extra_services_qty', 222, source=SHEET, at=SEEDED),
            *_metrics(1, 20, 'administrator', _admin_values(ADMIN_20), at=at),
            _metric(1, 20, 'administrator', 'revenue', 900, source=SHEET, at=SEEDED),
            # Not in the request: nothing gives this person a category, the row is kept as it was.
            _metric(1, 11, 'administrator', 'revenue', 333, source=SHEET, at=SEEDED),
            # Another branch than the one the person's input is filed under: no reader counts it for him.
            _metric(2, 20, 'barber', 'revenue', 777, source=SHEET, at=SEEDED),
            _metric(1, 20, None, 'cosmo_qty', 5, source=SHEET, at=SEEDED),
            *_metrics(1, None, None, _branch_values([_barber_values(BARBER_10)], reviews=5), at=at),
        ],
        inputs=[_input(staff, at) for staff in (BARBER_10, ADMIN_20)],
        settings=[_setting(BRANCH_1, at), _setting(BRANCH_2, at)],
    )


SAVED_WITH_FIRED_STAFF = _merge(
    _saved_settings_and_inputs([BARBER_10, BARBER_11, ADMIN_20, BARBER_30, FIRED_12, MIRROR_13]),
    _tables(metrics=[
        # Generated rows of the earlier save: they are rewritten, not carried.
        *_metrics(1, 12, 'barber', _barber_values(FIRED_12), at=SEEDED),
    ]),
)


def _fired_staff_carried_over(at, fired=FIRED_12):
    barbers_c1 = [_barber_values(BARBER_10), _barber_values(BARBER_11), _barber_values(fired)]
    return _tables(
        metrics=[
            *_metrics(1, 10, 'barber', _barber_values(BARBER_10), at=at),
            *_metrics(1, 11, 'barber', _barber_values(BARBER_11), at=at),
            *_metrics(1, 12, 'barber', _barber_values(fired), at=at),
            *_metrics(1, 20, 'administrator', _admin_values(ADMIN_20), at=at),
            *_metrics(2, 30, 'barber', _barber_values(BARBER_30), at=at),
            *_metrics(1, None, None, _branch_values(barbers_c1, reviews=5), at=at),
            *_metrics(2, None, None, _branch_values([_barber_values(BARBER_30)]), at=at),
        ],
        inputs=[_input(staff, at) for staff in (BARBER_10, BARBER_11, fired, ADMIN_20, BARBER_30)],
        settings=[_setting(BRANCH_1, at), _setting(BRANCH_2, at)],
    )


FIRED_12_EDITED = {**FIRED_12, 'clients': 60}  # evenly divisible: the expected table has no rounding in it
REPLACING_PAYLOAD = ([BRANCH_1, BRANCH_2], [BARBER_10, BARBER_11, ADMIN_20])


def _replaced_plan(at):
    """What was submitted and nothing else: no sheet rows, no fired staff, and branch 2 (no staff sent) is empty."""
    barbers_c1 = [_barber_values(BARBER_10), _barber_values(BARBER_11)]
    return _tables(
        metrics=[
            *_metrics(1, 10, 'barber', _barber_values(BARBER_10), at=at),
            *_metrics(1, 11, 'barber', _barber_values(BARBER_11), at=at),
            *_metrics(1, 20, 'administrator', _admin_values(ADMIN_20), at=at),
            *_metrics(1, None, None, _branch_values(barbers_c1, reviews=5), at=at),
        ],
        inputs=[_input(staff, at) for staff in (BARBER_10, BARBER_11, ADMIN_20)],
        settings=[_setting(BRANCH_1, at), _setting(BRANCH_2, at)],
    )


# A month known only from the old sheet: the staff members' inputs were never saved through the editor.
SHEET_ONLY_MONTH = _merge(
    _tables(settings=[_setting(BRANCH_1, SEEDED), _setting(BRANCH_2, SEEDED)]),
    _tables(metrics=[
        _foreign(1, 10, 'clients', 100), _foreign(1, 10, 'avg_check_total', 1000), _foreign(1, 10, 'revenue', 100000),
        _foreign(1, 11, 'clients', 50), _foreign(1, 11, 'avg_check_total', 800),
        _foreign(2, 30, 'clients', 40), _foreign(2, 30, 'avg_check_total', 700),
        _foreign(1, None, 'revenue', 1, source=SHEET_SUM),
        _foreign(2, None, 'revenue', 2, source=SHEET_SUM),
    ]),
)
SHEET_CODES_OF_10 = ('clients', 'avg_check_total', 'revenue')
SHEET_ONLY_PAYLOAD = ([BRANCH_1, BRANCH_2], [BARBER_10, BARBER_11, BARBER_30])


def _sheet_only_month_saved(at):
    barbers_c1 = [_barber_values(BARBER_10), _barber_values(BARBER_11)]
    return _tables(
        metrics=[
            # Equal to the typed input: not an edit, so the sheet rows stay and the rest is generated around them.
            *_metrics(1, 10, 'barber', _barber_values(BARBER_10), skip=SHEET_CODES_OF_10, at=at),
            _foreign(1, 10, 'clients', 100), _foreign(1, 10, 'avg_check_total', 1000),
            _foreign(1, 10, 'revenue', 100000),
            # Typed clients differ from the sheet's 50: an edit, the staff member's rows are generated.
            *_metrics(1, 11, 'barber', _barber_values(BARBER_11), at=at),
            *_metrics(2, 30, 'barber', _barber_values(BARBER_30), skip=('clients', 'avg_check_total'), at=at),
            _foreign(2, 30, 'clients', 40), _foreign(2, 30, 'avg_check_total', 700),
            *_metrics(1, None, None, _branch_values(barbers_c1), at=at),
            *_metrics(2, None, None, _branch_values([_barber_values(BARBER_30)]), skip=('revenue',), at=at),
            _foreign(2, None, 'revenue', 2, source=SHEET_SUM),
        ],
        inputs=[_input(staff, at) for staff in (BARBER_10, BARBER_11, BARBER_30)],
        settings=[_setting(BRANCH_1, at), _setting(BRANCH_2, at)],
    )


def _second_save_wins(at):
    barber_10 = {**BARBER_10, 'clients': 80}
    return _tables(
        metrics=[
            *_metrics(1, 10, 'barber', _barber_values(barber_10), at=at),
            *_metrics(2, 30, 'barber', _barber_values(BARBER_30), at=at),
            *_metrics(1, None, None, _branch_values([_barber_values(barber_10)]), at=at),
            *_metrics(2, None, None, _branch_values([_barber_values(BARBER_30)]), at=at),
        ],
        inputs=[_input(staff, at) for staff in (barber_10, BARBER_30)],
        settings=[_setting(BRANCH_1, at), _setting(BRANCH_2, at)],
    )


# Branch 1 with three groups: wax (active), kpi_2 (archived since), kpi_3 (active, absent from a stale editor tab).
SAVED_GROUP_PCTS = {'wax_qty': 10, 'kpi_2': 30, 'kpi_3': 50}
SAVED_WITH_GROUPS = _merge(
    _saved_settings_and_inputs([BARBER_10], [BRANCH_1]),
    _tables(
        groups=[_group_setting(1, code, percent, SEEDED) for code, percent in SAVED_GROUP_PCTS.items()],
        metrics=[_foreign(1, None, 'revenue', 777, source=SHEET_SUM)],
    ),
)


def _group_percents_saved(wax_percent, *, branch_is_edited, at):
    """Branch 1 after a save that sets wax to `wax_percent` (None: cleared); the other two groups stay as stored."""
    percents = {**SAVED_GROUP_PCTS, 'wax_qty': wax_percent}
    percents = {code: percent for code, percent in percents.items() if percent is not None}
    barber = _barber_values(BARBER_10, groups=percents)
    branch = _branch_values([barber])
    groups = [
        _group_setting(1, code, percent, SEEDED) for code, percent in SAVED_GROUP_PCTS.items() if code != 'wax_qty'
    ]
    if wax_percent is not None:
        groups.append(_group_setting(1, 'wax_qty', wax_percent, at))
    return _tables(
        metrics=[
            *_metrics(1, 10, 'barber', barber, at=at),
            *_metrics(1, None, None, branch, skip=() if branch_is_edited else ('revenue',), at=at),
            *([] if branch_is_edited else [_foreign(1, None, 'revenue', 777, source=SHEET_SUM)]),
        ],
        inputs=[_input(BARBER_10, at)],
        settings=[_setting(BRANCH_1, at)],
        groups=groups,
    )


def _wax_changed(at):
    return _group_percents_saved(12, branch_is_edited=True, at=at)


def _wax_cleared(at):
    return _group_percents_saved(None, branch_is_edited=True, at=at)


def _wax_untouched(at):
    return _group_percents_saved(10, branch_is_edited=False, at=at)


def _group_branch(group_pcts):
    return {**BRANCH_1, 'group_pcts': group_pcts}


SCENARIOS = {
    'new month: everything typed is stored, nothing foreign': Scenario(
        seed=_tables(),
        steps=[Step(*FULL_PAYLOAD, _new_month, [1, 2], [[1, 10], [1, 11], [1, 20], [2, 30]])],
    ),
    'saved again unchanged: the same rows, foreign ones with their own source and stamp': Scenario(
        seed=_tables(metrics=SHEET_ROWS_OF_11),
        steps=[
            Step(*FULL_PAYLOAD, _new_month_with_a_sheet_staff, [1, 2], [[1, 10], [1, 20], [2, 30]]),
            Step(*FULL_PAYLOAD, _new_month_with_a_sheet_staff, [], []),
        ],
    ),
    'the last save wins: what the second one leaves out is gone': Scenario(
        seed=_tables(),
        steps=[
            Step(*FULL_PAYLOAD, _new_month, [1, 2], [[1, 10], [1, 11], [1, 20], [2, 30]]),
            Step([BRANCH_1, BRANCH_2], [{**BARBER_10, 'clients': 80}, BARBER_30], _second_save_wins, [1], [[1, 10]]),
        ],
    ),
    'one staff member edited: only his and his branch\'s sheet rows are replaced': Scenario(
        seed=SAVED_WITH_SHEET_ROWS,
        steps=[Step(
            [BRANCH_1, BRANCH_2], [BARBER_10_EDITED, BARBER_11, ADMIN_20, BARBER_30], _one_staff_edited,
            [1], [[1, 10]],
        )],
    ),
    'replace_existing_plan: no foreign rows, no fired staff carried': Scenario(
        seed=_merge(
            SAVED_WITH_SHEET_ROWS,
            _tables(inputs=[_input(FIRED_12, SEEDED), _input(MIRROR_13, SEEDED)]),
        ),
        steps=[Step(*REPLACING_PAYLOAD, _replaced_plan, [1, 2], [[1, 10], [1, 11], [1, 20]], True)],
    ),
    'a month known only from the sheet: unchanged inputs keep their rows, edited ones are generated': Scenario(
        seed=SHEET_ONLY_MONTH,
        steps=[Step(*SHEET_ONLY_PAYLOAD, _sheet_only_month_saved, [1], [[1, 11]])],
    ),
    'a sheet row of another category than the saved one is kept with the saved category': Scenario(
        seed=SAVED_WITH_SHEET_ROWS_OF_ANOTHER_CATEGORY,
        steps=[Step([BRANCH_1, BRANCH_2], [BARBER_10, ADMIN_20], _sheet_rows_follow_the_saved_category, [], [])],
    ),
    'a sheet row of a carried-over fired staff member follows his saved category too': Scenario(
        seed=_merge(
            SAVED_WITH_FIRED_STAFF,
            _tables(metrics=[_metric(1, 12, 'administrator', 'extra_services_qty', 222, source=SHEET, at=SEEDED)]),
        ),
        steps=[Step(
            *FULL_PAYLOAD,
            lambda at: _merge(
                _fired_staff_carried_over(at),
                _tables(metrics=[_metric(1, 12, 'barber', 'extra_services_qty', 222, source=SHEET, at=SEEDED)]),
            ),
            [], [],
        )],
    ),
    'a fired staff member with a plan is carried over, a portal account is not': Scenario(
        seed=SAVED_WITH_FIRED_STAFF,
        steps=[Step(*FULL_PAYLOAD, _fired_staff_carried_over, [], [])],
    ),
    # The editor lists the fired staff of the month, so the usual request carries them: they must not be carried
    # over a second time on top of their own row (two rows of one key are a unique-index conflict).
    'a fired staff member sent back in the request stays one row': Scenario(
        seed=SAVED_WITH_FIRED_STAFF,
        steps=[Step(
            [BRANCH_1, BRANCH_2], [BARBER_10, BARBER_11, ADMIN_20, BARBER_30, FIRED_12], _fired_staff_carried_over,
            [], [],
        )],
    ),
    'a fired staff member edited in the request: his row is rewritten, still one row': Scenario(
        seed=SAVED_WITH_FIRED_STAFF,
        steps=[Step(
            [BRANCH_1, BRANCH_2], [BARBER_10, BARBER_11, ADMIN_20, BARBER_30, FIRED_12_EDITED],
            lambda at: _fired_staff_carried_over(at, FIRED_12_EDITED), [1], [[1, 12]],
        )],
    ),
    'group percent: the listed active group is replaced, archived and unlisted ones stay': Scenario(
        seed=SAVED_WITH_GROUPS,
        steps=[Step([_group_branch({'1': 12})], [BARBER_10], _wax_changed, [1], [])],
    ),
    'group percent: an archived group listed as empty is not cleared': Scenario(
        seed=SAVED_WITH_GROUPS,
        steps=[Step([_group_branch({'1': 12, '2': None})], [BARBER_10], _wax_changed, [1], [])],
    ),
    'group percent: an explicit empty value clears the group': Scenario(
        seed=SAVED_WITH_GROUPS,
        steps=[Step([_group_branch({'1': None})], [BARBER_10], _wax_cleared, [1], [])],
    ),
    'group percent: an unlisted group is not an edit, the branch keeps its sheet row': Scenario(
        seed=SAVED_WITH_GROUPS,
        steps=[Step([_group_branch({'1': 10})], [BARBER_10], _wax_untouched, [], [])],
    ),
}


# --- the test --------------------------------------------------------------------------------------------------

async def _dump(db) -> dict[str, list[dict]]:
    out = {}
    for name, table in TABLE_BY_NAME.items():
        rows = (await db.execute(select(table))).mappings().all()
        out[name] = sorted(({key: value for key, value in row.items() if key != 'id'} for row in rows), key=repr)
    return out


async def _last_audit(db) -> dict:
    event = (await db.execute(
        select(PortalAuditEvent).where(PortalAuditEvent.action == 'plan_settings.updated').order_by(
            PortalAuditEvent.id.desc()
        )
    )).scalars().first()
    return event.metadata_json


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', SCENARIOS.values(), ids=list(SCENARIOS))
async def test_a_plan_month_save_writes_keeps_and_drops_exactly_these_rows(async_session, freeze_now, scenario):
    """Catches a plan row lost or doubled, a changed `source` / `updated_at`, a wrong "this was edited" verdict,
    and a lost percent of an archived group, for each of the rules of saving a month."""
    await _seed(async_session, scenario.seed)

    for index, step in enumerate(scenario.steps):
        at = NOW + timedelta(days=index)
        freeze_now(at)
        await save_plan_settings(
            async_session, MONTH, step.branches, step.staff,
            replace_existing_plan=step.replace_existing_plan, actor_user_id=None, portal_account_id=None,
        )
        async_session.expire_all()

        expected = step.expected(at)
        dump = await _dump(async_session)
        for name in TABLE_BY_NAME:
            assert dump[name] == sorted(expected[name], key=repr), f'step {index + 1}: {name}'
        audit = await _last_audit(async_session)
        assert (audit['edited_company_ids'], audit['edited_staff'], audit['replaced_existing_plan']) == (
            step.edited_companies, step.edited_staff, step.replace_existing_plan
        ), f'step {index + 1}: audit'


@pytest.mark.asyncio
async def test_every_row_a_save_writes_carries_the_one_moment_of_that_save(async_session, freeze_now):
    """Catches a row stamped by a second reading of the clock: `updated_at` decides which category of a staff
    member wins when two snapshots disagree, so one save must not leave two moments behind."""
    await _seed(async_session, _tables())
    ticks = itertools.count()
    freeze_now(lambda: NOW + timedelta(seconds=next(ticks)))

    with_a_group = ([_group_branch({'1': 12}), BRANCH_2], FULL_PAYLOAD[1])

    await save_plan_settings(async_session, MONTH, *with_a_group, actor_user_id=None, portal_account_id=None)

    dump = await _dump(async_session)
    assert all(dump[name] for name in TABLE_BY_NAME)
    assert len({row['updated_at'] for rows in dump.values() for row in rows}) == 1


@pytest.mark.asyncio
async def test_plan_metrics_are_added_branches_then_staff_then_foreign(async_session, freeze_now):
    """Catches a reordered insert: the ids of a month's rows follow it, and the dumps above compare rows without ids."""
    await _seed(async_session, SHEET_ONLY_MONTH)
    freeze_now(NOW)

    await save_plan_settings(async_session, MONTH, *SHEET_ONLY_PAYLOAD, actor_user_id=None, portal_account_id=None)

    rows = (await async_session.execute(select(PlanMetric.staff_id, PlanMetric.source).order_by(PlanMetric.id))).all()
    kinds = ['foreign' if row.source != PLAN else 'branch' if row.staff_id is None else 'staff' for row in rows]
    assert set(kinds) == {'branch', 'staff', 'foreign'}
    assert kinds == sorted(kinds, key=['branch', 'staff', 'foreign'].index)


@pytest.mark.asyncio
async def test_a_plan_row_without_a_source_is_kept_like_a_sheet_row(async_session, freeze_now):
    """Catches rows with `source IS NULL` being treated as the editor's own: `source != 'dashboard_plan_settings'`
    is NULL for them, so the filter needs its own branch, or a save of another branch deletes them."""
    await _seed(async_session, SAVED_WITH_SHEET_ROWS)
    await async_session.execute(
        update(PlanMetric).where(PlanMetric.company_id == 2, PlanMetric.source != PLAN).values(source=None)
    )
    await async_session.commit()
    freeze_now(NOW)

    await save_plan_settings(
        async_session, MONTH, [BRANCH_1, BRANCH_2], [BARBER_10_EDITED, BARBER_11, ADMIN_20, BARBER_30],
        actor_user_id=None, portal_account_id=None,
    )

    # Put back as the column's default ('manual'): the ORM leaves a None to it. Still not the editor's own.
    kept = (await async_session.execute(
        select(PlanMetric.staff_id, PlanMetric.metric_code, PlanMetric.value).where(
            PlanMetric.company_id == 2, PlanMetric.source != PLAN
        )
    )).all()
    assert sorted(kept, key=repr) == sorted([(30, 'revenue', 444.0), (None, 'revenue', 666.0)], key=repr)


@pytest.mark.asyncio
async def test_a_save_leaves_no_role_of_the_month_cached_from_before_it(async_session, freeze_now):
    """Catches administrator periods read before a save outliving it: they come from the category of the newest
    plan rows, the save writes rows newer than the sheet's, and one request asks for the roles several times."""
    sheet_says_barber = _metric(1, 20, 'barber', 'clients', 80, source=SHEET, at=SEEDED)
    saved_month = _merge(_saved_settings_and_inputs([ADMIN_20], [BRANCH_1]), _tables(metrics=[sheet_says_barber]))
    await _seed(async_session, saved_month)
    freeze_now(NOW)
    read_roles = staff_roles.administrator_role_periods_by_company
    assert (await read_roles(async_session, START, END, [1]))[1].get(20, []) == []

    await save_plan_settings(async_session, MONTH, [BRANCH_1], [ADMIN_20], actor_user_id=None, portal_account_id=None)

    assert (await read_roles(async_session, START, END, [1]))[1][20] == [(START, END)]


@pytest.mark.asyncio
async def test_saving_a_plan_refreshes_the_roles_the_same_session_already_read(async_session, freeze_now):
    """Catches a save leaving behind an answer about who is an administrator that the session already read: each
    reader keeps its own per-request cache (the monthly roles, the current month's administrator rows, the OPZ
    attribution of one employee), and the save, which changes the plan category they all come from, has to drop
    every one of them."""
    sheet_says_barber = _metric(1, 20, 'barber', 'clients', 80, source=SHEET, at=SEEDED)
    saved_month = _merge(_saved_settings_and_inputs([ADMIN_20], [BRANCH_1]), _tables(metrics=[sheet_says_barber]))
    await _seed(async_session, saved_month)
    freeze_now(datetime(2025, 1, 20, 9, 0))  # the current month is the saved one

    async def what_this_session_reads():
        roles = await staff_roles.administrator_role_periods_by_company(async_session, START, END, [1])
        current_month_rows = await manual_fact_editor.current_month_administrator_keys(async_session, {(1, 20)})
        segments = await dashboard_service._staff_opz_segments(async_session, START, END, START, END, 1, 20)
        return (
            bool(roles[1].get(20)),
            (1, 20) in current_month_rows,
            [segment.records is not None for segment in segments],
        )

    assert await what_this_session_reads() == (False, False, [False])

    await save_plan_settings(async_session, MONTH, [BRANCH_1], [ADMIN_20], actor_user_id=None, portal_account_id=None)

    assert await what_this_session_reads() == (True, True, [True])


@pytest.mark.asyncio
async def test_a_group_of_another_tenant_is_refused_even_when_that_tenant_is_in_the_request(async_session):
    """Catches the tenant check of a percent's group: with branches of two tenants in one request (an API key) the
    other tenant's group is known and active, and only the comparison with the branch's own tenant refuses it."""
    await _seed(async_session, _tables())
    async_session.add_all([
        Company(id=3, title='C', group_id=1, portal_account_id=2),
        kpi_group(4, 'kpi_4', title='Чужая', tenant_id=2),
    ])
    await async_session.commit()

    with pytest.raises(ValueError, match='KPI group 4'):
        await save_plan_settings(
            async_session, MONTH, [_group_branch({'4': 10}), {'company_id': 3, 'group_pcts': {}}], [],
            actor_user_id=None, portal_account_id=None,
        )
    assert not (await _dump(async_session))['plan_branch_group_settings']


@pytest.mark.asyncio
async def test_a_carried_over_row_the_period_rule_refuses_makes_the_month_unsavable(async_session, freeze_now):
    """Catches the staff check running before the carry-over: the carried rows are held to the same rule as typed
    ones, so a fired employee the period no longer knows (here moved to another branch) stops the save."""
    await _seed(async_session, SAVED_WITH_FIRED_STAFF)
    moved = (await async_session.execute(select(Staff).where(Staff.id == 12))).scalar_one()
    moved.company_id = 2
    await async_session.commit()
    freeze_now(NOW)

    with pytest.raises(ValueError, match='staff does not exist or is unrelated to this period: 12'):
        await save_plan_settings(
            async_session, MONTH, [BRANCH_1, BRANCH_2], [BARBER_10, BARBER_11, ADMIN_20, BARBER_30],
            actor_user_id=None, portal_account_id=None,
        )


@pytest.mark.asyncio
async def test_roles_a_save_reads_while_it_runs_are_dropped_too(async_session, freeze_now, monkeypatch):
    """Roles resolved between the plan snapshot and the write are stale once the plan is written."""
    sheet_says_barber = _metric(1, 20, 'barber', 'clients', 80, source=SHEET, at=SEEDED)
    saved_month = _merge(_saved_settings_and_inputs([ADMIN_20], [BRANCH_1]), _tables(metrics=[sheet_says_barber]))
    await _seed(async_session, saved_month)
    freeze_now(NOW)
    original = plan_settings._plan_settings_snapshot

    async def snapshot_after_reading_roles(db, *args, **kwargs):
        await staff_roles.administrator_role_periods_by_company(db, START, END, [1])
        return await original(db, *args, **kwargs)

    monkeypatch.setattr(plan_settings, '_plan_settings_snapshot', snapshot_after_reading_roles)
    await save_plan_settings(async_session, MONTH, [BRANCH_1], [ADMIN_20], actor_user_id=None, portal_account_id=None)
    monkeypatch.undo()

    roles = await staff_roles.administrator_role_periods_by_company(async_session, START, END, [1])
    assert roles[1][20] == [(START, END)]
