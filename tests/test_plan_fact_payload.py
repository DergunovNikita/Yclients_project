"""Pure assembly of the Plan/fact response (`plan_fact_payload`)."""

from plan_config import MetricCatalog
from plan_fact_payload import (
    client_fact_diagnostics,
    derive_metric_values,
    goods_kpi_execution_payload,
    is_visible_staff_row,
    metric_cells,
    metric_fact_optional,
    metric_fact_value,
    metric_plan_value,
    round_half_up_int,
    round_metric_value,
    round_optional,
    selected_staff_plan_payload,
    sum_metric_components,
)


def test_plan_and_fact_numbers_round_half_up_not_to_even():
    """Python's `round()` makes 16.5 and 2.5 even (16, 2): plan and manual-fact numbers rely on school rounding."""
    positive = {0.4: 0.0, 0.5: 1.0, 1.5: 2.0, 2.5: 3.0, 16.5: 17.0, 16.49: 16.0}
    negative = {-0.4: 0.0, -0.5: -1.0, -2.5: -3.0, -16.5: -17.0, -16.49: -16.0}
    for value, expected in {**positive, **negative}.items():
        assert round_half_up_int(value) == expected, value

    assert round_metric_value(None, 'number') is None
    assert round_metric_value(None, 'money') is None
    # Whole-number formats go through half-up, money and percent keep two decimals.
    assert round_metric_value(16.5, 'number') == 17.0
    assert round_metric_value(-16.5, 'number') == -17.0
    assert round_metric_value(16.5, 'money') == 16.5
    assert round_metric_value(1234.567, 'money') == 1234.57
    assert round_metric_value(33.3333, 'percent') == 33.33
    assert round_optional(None) is None
    assert round_optional(2.34567) == 2.35


def test_metric_cell_carries_plan_fact_remainder_and_a_completion_status():
    """The remainder, the percent and the traffic light are what the table shows; a flipped sign or threshold lies."""
    def cell(plan, fact, fmt='number'):
        metric = {'code': 'clients', 'format': fmt}
        return metric_cells({} if plan is None else {'clients': plan}, {'clients': fact}, (metric,))[0]

    table = {
        # (plan, fact): (remaining, completion_pct, status)
        (None, 5.0): (None, None, 'no-plan'),
        (100.0, 100.0): (0.0, 100.0, 'ok'),
        (100.0, 150.0): (-50.0, 150.0, 'ok'),
        (100.0, 80.0): (20.0, 80.0, 'warn'),
        (100.0, 79.0): (21.0, 79.0, 'bad'),
        (3.0, 1.0): (2.0, 33.33, 'bad'),
        # A zero plan is «nothing to do»: any non-negative fact meets it, a negative one has no percent.
        (0.0, 0.0): (0.0, 100.0, 'ok'),
        (0.0, -1.0): (1.0, None, 'no-plan'),
    }
    for (plan, fact), expected in table.items():
        result = cell(plan, fact)
        assert (result['remaining'], result['completion_pct'], result['status']) == expected, (plan, fact)

    result = cell(100.0, 80.0)
    assert list(result) == ['code', 'plan', 'fact', 'remaining', 'completion_pct', 'status']
    assert (result['code'], result['plan'], result['fact']) == ('clients', 100.0, 80.0)
    # No fact at all is a zero fact; the display format rounds a half up.
    assert metric_cells({'clients': 10.0}, {}, ({'code': 'clients', 'format': 'number'},))[0]['fact'] == 0.0
    assert cell(16.5, 0.0)['plan'] == 17.0


def test_metric_cell_measures_the_shown_numbers_but_colours_the_exact_percent():
    """The remainder and the percent follow what the table shows (rounded plan and fact); the light does not."""
    number = ({'code': 'clients', 'format': 'number'},)
    money = ({'code': 'revenue', 'format': 'money'},)

    shown = metric_cells({'clients': 10.4}, {'clients': 9.6}, number)[0]
    # 10 against 10 on screen: nothing remains and the plan is met, however close the raw numbers are.
    assert (shown['plan'], shown['fact'], shown['remaining'], shown['completion_pct'], shown['status']) == (
        10.0, 10.0, 0.0, 100.0, 'ok',
    )

    almost = metric_cells({'revenue': 1000.0}, {'revenue': 799.99}, money)[0]
    # The percent reads 80.0, but 79.999 has not reached the threshold: the light must not be rounded up with it.
    assert (almost['completion_pct'], almost['status']) == (80.0, 'bad')


def test_staff_row_is_shown_for_a_plan_or_work_and_administrators_unless_switched_off():
    """A barber without plan and work is nobody, a zero-client plan switches the row off, administrators stay."""
    cases = [
        # (plan, facts, category, shown)
        ({}, {}, 'barber', False),
        ({}, {'clients': 0.0}, 'barber', False),
        ({}, {'clients': 3.0}, 'barber', True),
        ({}, {'clients': 3.0, 'revenue': 0.0}, 'barber', True),
        ({}, {'cosmo_sum': -5.0}, 'barber', True),
        ({'clients': 10.0}, {}, 'barber', True),
        ({'clients': 0.0}, {'clients': 3.0}, 'barber', False),
        ({}, {}, 'administrator', True),
        ({'clients': 0.0}, {}, 'administrator', False),
    ]
    for plan, facts, category, shown in cases:
        assert is_visible_staff_row(plan, facts, category) is shown, (plan, facts, category)


def test_goods_kpi_tile_adds_up_the_group_plans_that_exist_and_all_the_facts():
    """A group nobody planned has no plan (a «no plan» tile), not a zero plan that is already met."""
    # The second group is not counted as an extra service: the tile still lists every active group.
    catalog = MetricCatalog([('wax_qty', 'Воск', True), ('kpi_2', 'Камуфляж', False)])

    def person(wax_plan, wax_fact, camo_fact):
        return {'metrics': [
            {'code': 'wax_qty', 'plan': wax_plan, 'fact': wax_fact},
            {'code': 'kpi_2', 'plan': None, 'fact': camo_fact},
        ]}

    tile = goods_kpi_execution_payload([person(10.0, 6.0, 3.0), person(5.0, 5.0, 1.0), person(None, 0.0, 0.0)], catalog)

    assert [item['code'] for item in tile] == ['wax_qty', 'kpi_2']
    wax, camouflage = tile
    assert (wax['label'], wax['format']) == ('Воск, шт', 'number')
    assert (wax['plan'], wax['fact'], wax['remaining'], wax['completion_pct'], wax['status']) == (
        15.0, 11.0, 4.0, 73.33, 'bad',
    )
    assert (camouflage['plan'], camouflage['fact'], camouflage['remaining'], camouflage['status']) == (
        None, 4.0, None, 'no-plan',
    )


def test_selected_staff_payload_lists_the_category_metrics_with_their_calculation_scope():
    catalog = MetricCatalog([('wax_qty', 'Воск', True)])
    chosen = {'id': 7, 'name': 'Chosen name', 'position': 'Chosen position'}
    cell = {'code': 'clients', 'plan': 10.0, 'fact': 8.0, 'remaining': 2.0, 'completion_pct': 80.0, 'status': 'warn'}

    def group(category, **overrides):
        return {
            'company_id': 1, 'staff_id': 7, 'title': 'Group title', 'position': 'Group position',
            'category': category, 'category_label': category.title(), 'metrics': [cell], **overrides,
        }

    admin = selected_staff_plan_payload(chosen, [group('administrator')], catalog)
    by_code = {metric['code']: metric for metric in admin['metrics']}
    assert list(by_code) == [metric['code'] for metric in catalog.for_category('administrator')]
    identity = (admin['title'], admin['position'], admin['staff_id'], admin['company_id'])
    assert identity == ('Group title', 'Group position', 7, 1)
    # The administrator's visits and ОПЗ are the records assigned to them; their cosmetics are personal.
    assert by_code['clients']['calculation_scope'] == 'administrator_records'
    assert by_code['cosmo_sum']['calculation_scope'] == 'personal'
    assert (by_code['clients']['plan'], by_code['clients']['fact'], by_code['clients']['status']) == (10.0, 8.0, 'warn')
    # A metric with no cell is empty, not zero.
    assert (by_code['opz_qty']['plan'], by_code['opz_qty']['fact'], by_code['opz_qty']['status']) == (None, None, None)

    barber = selected_staff_plan_payload(chosen, [group('barber', title=None, position=None)], catalog)
    assert (barber['title'], barber['position']) == ('Chosen name', 'Chosen position')
    assert [metric['code'] for metric in barber['metrics'] if metric.get('kpi_group')] == ['wax_qty']
    assert all(metric['calculation_scope'] == 'personal' for metric in barber['metrics'])

    assert selected_staff_plan_payload(None, [group('barber')], catalog) is None
    assert selected_staff_plan_payload({'id': 8, 'name': 'Someone else'}, [group('barber')], catalog) is None


def test_client_fact_diagnostic_flags_visits_that_barbers_and_administrators_do_not_agree_on():
    def staff(category, clients):
        return {'category': category, 'metrics': [{'code': 'clients', 'plan': None, 'fact': clients}]}

    barbers = [staff('barber', 6.0), staff('barber', 4.0)]

    mismatch = client_fact_diagnostics(5, barbers + [staff('administrator', 12.5)])

    assert len(mismatch) == 1
    assert (mismatch[0]['code'], mismatch[0]['severity'], mismatch[0]['company_id']) == (
        'admin_barber_clients_mismatch', 'warning', 5,
    )
    assert (mismatch[0]['barber_clients_fact'], mismatch[0]['administrator_clients_fact']) == (10.0, 13.0)
    # A rounding hair is not a mismatch; with one side missing there is nothing to compare.
    assert client_fact_diagnostics(5, barbers + [staff('administrator', 10.005)]) == []
    assert client_fact_diagnostics(5, barbers) == []
    assert client_fact_diagnostics(5, [staff('administrator', 12.4)]) == []


def test_derived_metrics_come_from_the_raw_ones_unless_an_explicit_value_is_kept():
    """Average check, ОПЗ percent and extra-service percent are derived; the choice of denominator is the rule."""
    revenue = {'revenue': 1000.0, 'clients': 4.0}
    assert derive_metric_values(revenue, include_zero_derived=False) == {**revenue, 'avg_check_total': 250.0}
    # Nothing to divide by: derived only when asked for, and then as zero.
    assert derive_metric_values({'revenue': 5.0}, include_zero_derived=False) == {'revenue': 5.0}
    assert derive_metric_values({'revenue': 5.0, 'clients': 0.0}, include_zero_derived=True) == {
        'revenue': 5.0, 'clients': 0.0, 'avg_check_total': 0.0, 'opz_pct': 0.0, 'extra_services_pct': 0.0,
    }
    # A value that is null is not a value.
    assert derive_metric_values({'revenue': None, 'clients': 4.0}, include_zero_derived=False) == {'clients': 4.0}

    opz = derive_metric_values({'opz_qty': 1.0, 'clients': 4.0}, include_zero_derived=False)
    assert opz['opz_pct'] == 25.0
    assert derive_metric_values(
        {'revenue': 1000.0, 'clients': 4.0, 'avg_check_denominator': 8.0}, include_zero_derived=False,
    )['avg_check_total'] == 125.0
    extra = {'extra_services_qty': 3.0, 'clients': 10.0}
    assert derive_metric_values(extra, include_zero_derived=False)['extra_services_pct'] == 30.0
    assert derive_metric_values(
        {**extra, 'extra_services_denominator': 6.0}, include_zero_derived=False,
    )['extra_services_pct'] == 50.0

    explicit = {'avg_check_total': 99.0, **revenue}
    assert derive_metric_values(explicit, include_zero_derived=False)['avg_check_total'] == 99.0
    assert derive_metric_values(explicit, include_zero_derived=False, prefer_explicit=False)['avg_check_total'] == 250.0
    # Every derived percent honours its own explicit value, not only the average check.
    explicit_percents = {**extra, 'opz_qty': 1.0, 'opz_pct': 7.0, 'extra_services_pct': 9.0}
    kept = derive_metric_values(explicit_percents, include_zero_derived=False)
    assert (kept['opz_pct'], kept['extra_services_pct']) == (7.0, 9.0)
    # A quantity without the clients it is measured against has no percent.
    assert 'extra_services_pct' not in derive_metric_values({'extra_services_qty': 3.0}, include_zero_derived=False)
    assert 'opz_pct' not in derive_metric_values({'opz_qty': 3.0}, include_zero_derived=False)


def test_summed_components_derive_their_percents_from_the_sums_not_from_the_parts():
    """A network total is the sum of the raw codes, then derived: averaging the parts' percents would be wrong."""
    catalog = MetricCatalog()
    rows = [
        {'revenue': 100.0, 'clients': 2.0, 'opz_qty': 1.0, 'avg_check_total': 999.0, 'not_a_raw_code': 5.0},
        {'revenue': 50.0, 'clients': 2.0, 'opz_qty': None},
    ]

    total = sum_metric_components(rows, catalog)

    assert total == {
        'revenue': 150.0, 'clients': 4.0, 'opz_qty': 1.0, 'avg_check_total': 37.5, 'opz_pct': 25.0,
    }


def test_metric_lookups_tell_a_missing_cell_from_an_empty_one():
    """Nobody planned or measured a metric (no cell, or `None`) is not the same as a zero that was entered."""
    group = {'metrics': [
        {'code': 'clients', 'plan': None, 'fact': None},
        {'code': 'revenue', 'plan': 0.0, 'fact': 0.0},
        {'code': 'cosmo_qty', 'plan': 5.0, 'fact': 3.0},
    ]}

    assert (metric_fact_optional(group, 'cosmo_qty'), metric_plan_value(group, 'cosmo_qty')) == (3.0, 5.0)
    assert (metric_fact_optional(group, 'revenue'), metric_plan_value(group, 'revenue')) == (0.0, 0.0)
    assert (metric_fact_optional(group, 'clients'), metric_plan_value(group, 'clients')) == (None, None)
    assert (metric_fact_optional(group, 'opz_qty'), metric_plan_value(group, 'opz_qty')) == (None, None)
    assert (metric_fact_optional({}, 'clients'), metric_plan_value({}, 'clients')) == (None, None)
    # The non-optional reader flattens both to zero, which is what the boards sum.
    assert (metric_fact_value(group, 'clients'), metric_fact_value(group, 'opz_qty')) == (0.0, 0.0)
    assert metric_fact_value(group, 'cosmo_qty') == 3.0
