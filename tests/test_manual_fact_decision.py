"""The optimistic lock of the manual-fact editors, and the parsing in front of it, with no database.

`select_changed_rows` decides which posted rows are edits, which are untouched and which refuse the whole
save. Getting it wrong either way is a lost update: the editor posts every row it renders, so a rule that
compares with what is stored (instead of what the editor showed) rewrites a colleague's value under the
wrong author, and a rule that is too lax drops a clear or overwrites someone else's number without a word.
"""
import pytest

from plan_values import MAX_INPUT_VALUE
from manual_fact_editor import ManualFactConflict, parse_manual_items, select_changed_rows
from models import ManualFactMetric

KEY = (1, 10)
OTHER = (1, 11)


def _stored(*values, key=KEY):
    """Stored rows of one editor cell: one per value (a legacy month could be split in several)."""
    return {key: [ManualFactMetric(id=index, value=value) for index, value in enumerate(values, start=1)]}


@pytest.mark.parametrize(
    ('value', 'previous', 'stored', 'expected'),
    [
        pytest.param(5, 3, _stored(7), ManualFactConflict, id='stale_tab_someone_saved_other'),
        pytest.param(3, 3, _stored(3), {}, id='nothing_changed'),
        pytest.param(5, 3, _stored(3), {KEY: (5, 3)}, id='edit_over_current_value'),
        pytest.param(None, 3, _stored(3), {KEY: (None, 3)}, id='clear_with_previous'),
        pytest.param(None, None, {}, {}, id='untouched_empty_row'),
        # A null with no `previous_value` is an untouched empty cell, whatever is stored: clearing needs the field.
        pytest.param(None, None, _stored(3), {}, id='null_without_previous_is_untouched_over_a_stored_value'),
        pytest.param(4, None, {}, {KEY: (4, None)}, id='fill_of_an_empty_cell'),
        pytest.param(4, None, _stored(3), ManualFactConflict, id='shown_empty_but_someone_filled_it'),
        pytest.param(5, 5, _stored(2.4, 2.6), {}, id='legacy_fraction_rounds_to_the_shown_sum'),
        pytest.param(5, 3, _stored(3.4), {KEY: (5, 3)}, id='edit_compares_the_rounded_stored_sum'),
        # The editor posts every rendered row: someone else's save in an untouched row is not our edit.
        pytest.param(5, 5, _stored(7), {}, id='untouched_row_that_changed_meanwhile_is_left_alone'),
        # "Nothing entered" and "entered 0" are different states all the way down.
        pytest.param(2, None, _stored(0), ManualFactConflict, id='shown_empty_but_zero_stored'),
        pytest.param(2, 0, _stored(0), {KEY: (2, 0)}, id='edit_over_stored_zero'),
        pytest.param(2, 0, {}, ManualFactConflict, id='shown_zero_but_erased_meanwhile'),
        pytest.param(5, 3, {OTHER: _stored(3, key=OTHER)[OTHER]}, ManualFactConflict,
                     id='stored_value_of_another_row_is_not_ours'),
    ],
)
def test_a_row_is_an_edit_only_against_what_the_editor_showed(value, previous, stored, expected):
    """Catches a lock that is too lax (clear or overwrite without a word) or too strict (rewrites untouched rows)."""
    if expected is ManualFactConflict:
        with pytest.raises(ManualFactConflict):
            select_changed_rows({KEY: (value, previous)}, stored)
    else:
        assert select_changed_rows({KEY: (value, previous)}, stored) == expected


def test_one_stale_row_refuses_the_whole_batch():
    """No partial save: a fresh edit next to a stale row must not be returned for writing."""
    stored = {**_stored(3), **_stored(7, key=OTHER)}
    rows = {KEY: (5, 3), OTHER: (9, 4)}

    with pytest.raises(ManualFactConflict):
        select_changed_rows(rows, stored)


def test_a_batch_keeps_only_the_edited_rows_and_leaves_its_input_alone():
    """The untouched rows of a full-editor post drop out, and the caller's dicts are not rewritten."""
    third = (1, 12)
    rows = {KEY: (5, 3), OTHER: (8, 8), third: (None, None)}
    stored = {**_stored(3), **_stored(8, key=OTHER)}
    before = (dict(rows), {key: list(items) for key, items in stored.items()})

    changed = select_changed_rows(rows, stored)

    assert changed == {KEY: (5, 3)}
    assert (rows, stored) == before


def _item(staff_id=10, company_id=1, **fields):
    return {'company_id': company_id, 'staff_id': staff_id, **fields}


def test_rows_are_keyed_by_branch_and_staff_with_value_and_previous_value():
    items = [_item(10, value=2.5, previous_value=1), _item(11, value='', previous_value=''), _item(10, 2, value=4)]

    rows = parse_manual_items(items, None, None, 'reviews_qty')

    # A row without the field reads as an explicit null: the editor showed an empty cell.
    assert rows == {(1, 10): (3, 1), (1, 11): (None, None), (2, 10): (4, None)}
    assert parse_manual_items([_item(value=1)], None, None, 'reviews_qty') == {(1, 10): (1, None)}


def test_no_rows_parse_to_nothing():
    assert parse_manual_items([], 1, 10, 'opz_qty') == {}


@pytest.mark.parametrize(
    ('items', 'company_id', 'staff', 'reason'),
    [
        pytest.param([{'staff_id': 10, 'value': 1}], None, None, 'required', id='no_company'),
        pytest.param([{'company_id': 1, 'value': 1}], None, None, 'required', id='no_staff'),
        pytest.param([_item(staff_id=None, value=1)], None, None, 'required', id='null_staff'),
        pytest.param([_item(staff_id='abc', value=1)], None, None, 'required', id='word_staff'),
        pytest.param([_item(10, value=1), _item(10, value=2)], None, None, 'duplicate', id='same_key_twice'),
        pytest.param([_item(10, company_id=2, value=1)], 1, None, 'does not belong', id='row_outside_the_company'),
        pytest.param([_item(11, value=1)], None, 10, 'not among', id='row_outside_the_one_staff'),
        pytest.param([_item(12, value=1)], None, frozenset({10, 11}), 'not among', id='row_outside_the_staff_group'),
        pytest.param([_item(value=float('nan'))], None, None, 'invalid', id='nan_value'),
        pytest.param([_item(value=float('inf'))], None, None, 'invalid', id='infinite_value'),
        pytest.param([_item(value=-1)], None, None, 'negative', id='negative_value'),
        pytest.param([_item(value=MAX_INPUT_VALUE + 1)], None, None, 'exceed', id='value_above_the_cap'),
        pytest.param([_item(value=1, previous_value=-1)], None, None, 'negative', id='bad_previous_value'),
        pytest.param([_item(value=1, previous_value=MAX_INPUT_VALUE + 1)], None, None, 'exceed',
                     id='previous_value_above_the_cap'),
    ],
)
def test_a_malformed_row_refuses_the_save(items, company_id, staff, reason):
    """Each refusal names its own reason; the sentence reaches the editor as a 400, so a wrong check is visible."""
    with pytest.raises(ValueError, match=reason):
        parse_manual_items(items, company_id, staff, 'reviews_qty')


@pytest.mark.parametrize(
    ('staff', 'posted'),
    [(None, (10, 11, 12)), (10, (10,)), (frozenset({10, 11}), (10, 11))],
    ids=['no_selection', 'one_staff', 'staff_group'],
)
def test_rows_inside_the_selection_pass(staff, posted):
    rows = parse_manual_items([_item(staff_id, value=1) for staff_id in posted], 1, staff, 'opz_qty')

    assert set(rows) == {(1, staff_id) for staff_id in posted}
