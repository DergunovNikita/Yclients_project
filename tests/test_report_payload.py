import pytest

from report_payload import card, table, without_empty_columns


def test_without_empty_columns_drops_only_optional_columns_with_no_value():
    columns = [('a', 'A', 'text'), ('b', 'B', 'money')]
    assert without_empty_columns(columns, [{'b': 0}], {'b'}) == [columns[0]]
    assert without_empty_columns(columns, [{'b': 3}], {'b'}) == columns


def test_card_flag_is_emitted_only_when_set():
    assert card('A', 1) == {'label': 'A', 'value': 1, 'format': 'number'}
    assert card('A', 1, 'percent', lower_is_better=True)['lower_is_better'] is True


def test_table_flags_mark_columns_and_are_emitted_only_when_set():
    columns = [('k', 'K', 'text'), ('a', 'A', 'number'), ('b', 'B', 'number')]
    plain = table('t', 'T', columns, [])
    assert 'heatmap_columns' not in plain
    assert all('lower_is_better' not in column for column in plain['columns'])
    flagged = table('t', 'T', columns, [], lower_is_better=('b',), heatmap_columns=('a', 'b'))
    assert [column.get('lower_is_better') for column in flagged['columns']] == [None, None, True]
    assert flagged['heatmap_columns'] == ['a', 'b']


@pytest.mark.parametrize('name', ['lower_is_better', 'heatmap_columns'])
def test_table_flags_reject_unknown_columns(name):
    with pytest.raises(ValueError, match='nope'):
        table('t', 'T', [('k', 'K', 'text')], [], **{name: ('nope',)})
