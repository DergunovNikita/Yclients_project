"""Money removal from the Overview, Plan/fact and ratings payloads, on the payloads themselves.

The endpoint tests prove a role gets the right codes; these prove what each code takes out of a payload.
"""

from copy import deepcopy

import pytest

from dashboard_redaction import (
    REVENUE_BLOCK_COUNT_FIELDS,
    hide_plan_fact_financials,
    hide_staff_leaderboard_financials,
    hide_summary_financials,
)
from plan_config import PAYLOAD_MONEY_CODES


def _summary():
    return {
        'revenue': {
            'total': 900.0,
            'appointments': 6,
            'appointments_change_pct': 5.0,
            'service_count': 9,
            'service_count_change_pct': 1.0,
            'goods_count': 3,
            'goods_count_change_pct': 0.5,
            'extra_service_count': 2,
            'extra_service_count_change_pct': 4.0,
            'goods_revenue': 300.0,
            # A money field somebody adds to the block later: hidden until it is listed as a count.
            'tips_total': 40.0,
        },
        'average_check': {
            'total': 150.0,
            'source_status': 'ready',
        },
        'average_check_source_status': 'ready',
        'opz_pct': 12.0,
        'administrator_personal': {'metrics': {'cosmo_sum': 700.0, 'clients': 3}},
    }


def test_hiding_revenue_leaves_the_counts_and_drops_every_field_the_block_does_not_list_as_one():
    shown = hide_summary_financials(_summary(), frozenset({'revenue'}))

    money = {'total', 'goods_revenue', 'tips_total'}
    counts = {key: value for key, value in _summary()['revenue'].items() if key not in money}
    assert shown['revenue'] == counts and len(counts) == 8
    assert set(shown['revenue']) <= REVENUE_BLOCK_COUNT_FIELDS
    assert shown['financials_hidden'] is True


def test_hiding_the_average_check_removes_its_block_and_leaves_the_revenue_block_whole():
    shown = hide_summary_financials(_summary(), frozenset({'avg_check'}))

    assert 'average_check' not in shown and 'average_check_source_status' not in shown
    assert shown['revenue'] == _summary()['revenue']


def test_an_administrators_own_money_follows_the_plan_codes_and_their_counts_stay():
    shown = hide_summary_financials(_summary(), frozenset({'cosmo_sum'}))

    assert shown['administrator_personal']['metrics'] == {'clients': 3}
    # Hiding one money code takes nothing else: the revenue and the average check are not its to remove.
    assert shown['revenue'] == _summary()['revenue'] and shown['average_check'] == _summary()['average_check']
    assert shown['opz_pct'] == 12.0


def test_hiding_money_from_a_summary_does_not_touch_the_summary_it_was_given():
    summary = _summary()

    hide_summary_financials(summary, frozenset({'revenue', 'avg_check', 'cosmo_sum'}))

    assert summary == _summary()


def _plan_fact():
    return {
        'groups': [{
            'title': 'Alpha',
            'rows': [
                {'code': 'revenue', 'format': 'money', 'fact': 900.0},
                {'code': 'clients', 'format': 'number', 'fact': 6},
                {'code': 'avg_check_total', 'format': 'money', 'fact': 150.0},
                {'code': 'invented_money', 'format': 'money', 'fact': 1.0},
            ],
        }],
    }


def _codes(payload):
    return [row['code'] for group in payload['groups'] for row in group['rows']]


def test_hiding_a_money_code_removes_its_plan_cells_and_nothing_else():
    shown = hide_plan_fact_financials(_plan_fact(), frozenset({'revenue'}))

    assert _codes(shown) == ['clients', 'avg_check_total', 'invented_money']
    assert shown['financials_hidden'] is True


def test_hiding_all_money_removes_every_money_cell_even_one_no_code_claims():
    shown = hide_plan_fact_financials(_plan_fact(), PAYLOAD_MONEY_CODES)

    assert _codes(shown) == ['clients']


def _ratings():
    cosmo_row = {'staff': 'A', 'qty': 2.0, 'sum': 900.0, 'avg': 450.0, 'pct': 12.5}
    extra_row = {'staff': 'A', 'qty': 3.0, 'sum': 500.0, 'avg': 166.0}
    # Each list holds its own copy, as a payload built per list does: a shared dict would let one removal hide
    # a missed one in the other list.
    return {
        'cards': [{'label': 'Top barber revenue'}],
        'charts': [{'id': 'revenue_barber'}],
        'tables': [
            {'id': 'revenue_barber', 'columns': [{'key': 'sum'}], 'rows': [{'sum': 1.0}]},
            {
                'id': 'extra_services',
                'columns': [{'key': key} for key in extra_row],
                'rows': [dict(extra_row)],
                'ranking': {
                    'options': [{'key': 'qty'}, {'key': 'sum'}, {'key': 'avg'}],
                    'rows_by_metric': {key: [dict(extra_row)] for key in ('qty', 'sum', 'avg')},
                },
            },
            {'id': 'cosmo_barber', 'columns': [{'key': key} for key in cosmo_row], 'rows': [dict(cosmo_row)]},
            {'id': 'reviews_admin', 'columns': [{'key': 'qty'}], 'rows': [{'qty': 4}]},
        ],
    }


def _table(report, table_id):
    return next(table for table in report['tables'] if table['id'] == table_id)


def test_hiding_revenue_empties_the_mixed_ratings_of_money_and_keeps_the_counts():
    report = _ratings()
    shown = hide_staff_leaderboard_financials(report, frozenset({'revenue'}))

    assert report == _ratings()

    assert shown['cards'] == [] and shown['charts'] == []
    assert [table['id'] for table in shown['tables']] == ['extra_services', 'cosmo_barber', 'reviews_admin']
    extra = _table(shown, 'extra_services')
    assert [column['key'] for column in extra['columns']] == ['staff', 'qty']
    assert extra['rows'] == [{'staff': 'A', 'qty': 3.0}]
    assert [option['key'] for option in extra['ranking']['options']] == ['qty']
    assert list(extra['ranking']['rows_by_metric']) == ['qty']
    assert extra['ranking']['rows_by_metric']['qty'] == [{'staff': 'A', 'qty': 3.0}]
    # The cosmetics share divides by personal revenue: shown beside the amount it gives the revenue back.
    cosmo = _table(shown, 'cosmo_barber')
    assert [column['key'] for column in cosmo['columns']] == ['staff', 'qty', 'sum', 'avg']
    assert cosmo['rows'] == [{'staff': 'A', 'qty': 2.0, 'sum': 900.0, 'avg': 450.0}]
    assert shown['financials_hidden'] is True


def test_hiding_the_cosmetics_sum_drops_the_cosmetics_tables_and_keeps_the_rest():
    shown = hide_staff_leaderboard_financials(_ratings(), frozenset({'cosmo_sum'}))

    assert [table['id'] for table in shown['tables']] == ['revenue_barber', 'extra_services', 'reviews_admin']
    assert shown['cards'] == _ratings()['cards']


@pytest.mark.parametrize('hidden', sorted(PAYLOAD_MONEY_CODES))
def test_ratings_with_any_money_hidden_lose_the_comparison_block(hidden):
    """The ratings build no comparison today; one registry flag would, and nothing else here cleans its amounts."""
    report = {**_ratings(), 'comparison': {'cards': [{'value': 900.0}]}}

    assert 'comparison' not in hide_staff_leaderboard_financials(report, frozenset({hidden}))
    assert hide_staff_leaderboard_financials(report, frozenset())['comparison'] == report['comparison']


def test_ratings_of_a_role_that_hides_nothing_arrive_as_they_were_without_the_flag():
    report = _ratings()
    before = deepcopy(report)

    shown = hide_staff_leaderboard_financials(report, frozenset())

    assert shown == before and 'financials_hidden' not in shown
    assert report == before
