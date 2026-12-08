"""The pure rules of saving a plan month, on plain rows: what counts as an edit, which fired staff are carried over.

`test_plan_settings_matrix.py` holds the same rules through the database; these tables pin each verdict on its own,
so a wrong one names the case instead of a diff of a month.
"""

from types import SimpleNamespace

import pytest

from plan_settings import detect_plan_edits, fired_staff_carry_over
from plan_values import STAFF_INPUT_FIELDS

# Saved group settings are `{company: {group_id: (code, is_active, fraction)}}`: group 1 active, group 2 archived.
SAVED_GROUPS = {1: {1: ('wax_qty', True, 0.10), 2: ('kpi_2', False, 0.30)}}
SAVED_BRANCH = SimpleNamespace(cosmo_pct=0.05, opz_pct=0.2, cosmo_price=300.0)


def _saved_staff(staff_id=10, company_id=1, **values):
    fields = {name: None for name in STAFF_INPUT_FIELDS}
    return SimpleNamespace(
        company_id=company_id, staff_id=staff_id, staff_category='barber', **{**fields, **values},
    )


def _branch(company_id=1, *, group_pcts=None, **values):
    return {
        'company_id': company_id, 'cosmo_pct': None, 'opz_pct': None, 'cosmo_price': None,
        'group_pcts': group_pcts or {}, **values,
    }


def _staff(staff_id=10, company_id=1, category='barber', **values):
    return {
        'company_id': company_id, 'staff_id': staff_id, 'staff_category': category,
        **{name: None for name in STAFF_INPUT_FIELDS}, **values,
    }


def _detect(branches, staff=(), *, saved_branches=None, saved_staff=None, saved_groups=None, replace=False):
    return detect_plan_edits(
        list(branches), list(staff),
        saved_branch_settings=saved_branches or {}, saved_staff_inputs=saved_staff or {},
        saved_group_settings=saved_groups or {}, replace_existing_plan=replace,
        branch_ids=sorted({branch['company_id'] for branch in branches}),
    )


STORED_STAFF = {10: _saved_staff(clients=100.0, avg_check_total=1000.0)}
UNCHANGED_STAFF = _staff(clients=100.0, avg_check_total=1000.0)
UNCHANGED_BRANCH = _branch(cosmo_pct=0.05, opz_pct=0.2, cosmo_price=300.0, group_pcts={1: 0.10})


@pytest.mark.parametrize(('stored', 'row', 'edited'), [
    pytest.param(False, _staff(), False, id='a new row with nothing typed'),
    pytest.param(False, _staff(clients=100.0), True, id='a new row with a value'),
    pytest.param(True, UNCHANGED_STAFF, False, id='the stored values again'),
    pytest.param(True, {**UNCHANGED_STAFF, 'clients': 120.0}, True, id='a changed value'),
    pytest.param(True, {**UNCHANGED_STAFF, 'avg_check_total': None}, True, id='a cleared value'),
    pytest.param(True, {**UNCHANGED_STAFF, 'staff_category': 'administrator'}, True, id='a changed category'),
])
def test_which_staff_rows_count_as_edited(stored, row, edited):
    """Catches a sheet row replaced although nobody touched the staff member, or kept although he was edited."""
    _, edited_staff = _detect([_branch()], [row], saved_staff=STORED_STAFF if stored else None)

    assert ((1, 10) in edited_staff) is edited


@pytest.mark.parametrize(('stored', 'row', 'edited'), [
    pytest.param(False, _branch(), False, id='a new row with nothing typed'),
    pytest.param(False, _branch(cosmo_pct=0.05), True, id='a new row with a value'),
    pytest.param(False, _branch(group_pcts={1: 0.10}), True, id='a new row with only a group percent'),
    pytest.param(False, _branch(group_pcts={1: None}), False, id='a new row with only an empty group cell'),
    pytest.param(True, UNCHANGED_BRANCH, False, id='the stored values again'),
    pytest.param(True, {**UNCHANGED_BRANCH, 'opz_pct': 0.25}, True, id='a changed value'),
    pytest.param(True, {**UNCHANGED_BRANCH, 'cosmo_price': None}, True, id='a cleared value'),
    pytest.param(True, {**UNCHANGED_BRANCH, 'group_pcts': {1: 0.12}}, True, id='a changed group percent'),
    pytest.param(True, {**UNCHANGED_BRANCH, 'group_pcts': {1: None}}, True, id='a group cleared explicitly'),
    pytest.param(True, {**UNCHANGED_BRANCH, 'group_pcts': {}}, False, id='a group the editor did not list'),
    pytest.param(True, {**UNCHANGED_BRANCH, 'group_pcts': {1: 0.10, 2: None}}, False, id='an archived group, empty'),
])
def test_which_branch_rows_count_as_edited(stored, row, edited):
    """Catches a group percent never shown by a stale tab counted as an edit, or a cleared one counted as none."""
    edited_branches, _ = _detect(
        [row],
        saved_branches={1: SAVED_BRANCH} if stored else None,
        saved_groups=SAVED_GROUPS if stored else None,
    )

    assert (1 in edited_branches) is edited


def test_an_edited_staff_row_makes_only_its_own_branch_edited():
    """Catches the edit of one barber replacing the sheet rows of every branch in the save."""
    edited_branches, edited_staff = _detect(
        [UNCHANGED_BRANCH, _branch(2, opz_pct=0.1)],
        [_staff(clients=120.0, avg_check_total=1000.0)],
        saved_branches={1: SAVED_BRANCH, 2: SimpleNamespace(cosmo_pct=None, opz_pct=0.1, cosmo_price=None)},
        saved_staff=STORED_STAFF,
        saved_groups=SAVED_GROUPS,
    )

    assert (edited_branches, edited_staff) == ({1}, {(1, 10)})


def test_replacing_the_plan_makes_everything_submitted_edited():
    """Catches `replace_existing_plan` leaving a sheet row behind that the owner asked to be replaced."""
    edited_branches, edited_staff = _detect(
        [UNCHANGED_BRANCH, _branch(2, opz_pct=0.1)],
        [UNCHANGED_STAFF],
        saved_branches={1: SAVED_BRANCH},
        saved_staff=STORED_STAFF,
        saved_groups=SAVED_GROUPS,
        replace=True,
    )

    # Branch 2 has no staff in the request and nothing typed that differs: only the replacement edits it.
    assert (edited_branches, edited_staff) == ({1, 2}, {(1, 10)})


FIRED = {10: True, 11: False, 12: True}
SAVED = {
    10: _saved_staff(10, clients=100.0, avg_check_total=1000.0),
    11: _saved_staff(11, clients=60.0, avg_check_total=800.0),
    12: _saved_staff(12, extra_services_qty=3.0, clients=40.0, avg_check_total=900.0),
}


def test_a_fired_staff_row_missing_from_the_request_is_carried_over_in_the_submitted_shape():
    """Catches a fired employee's plan vanishing from the month the first time it is saved without him."""
    carried = fired_staff_carry_over(SAVED, FIRED, {(1, 11)})

    assert carried == [
        _staff(10, clients=100.0, avg_check_total=1000.0),
        _staff(12, clients=40.0, avg_check_total=900.0, extra_services_qty=3.0),
    ]


def test_fired_staff_in_the_request_and_staff_who_are_not_fired_are_not_carried_over():
    """Catches a row carried over next to the submitted one (a duplicate key), or a working employee kept by itself."""
    assert fired_staff_carry_over(SAVED, FIRED, {(1, 10), (1, 12)}) == []
    assert fired_staff_carry_over(SAVED, {**FIRED, 10: False, 12: False}, set()) == []


def test_a_staff_member_without_a_known_state_is_not_carried_over():
    """The save maps a fired portal mirror to False; staff the lookup did not return are treated alike."""
    assert fired_staff_carry_over(SAVED, {}, set()) == []
