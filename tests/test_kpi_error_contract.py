"""The texts the SPA recognises in KPI-group errors are one set of constants, and the page spells the same set.

`web/src/kpiGroups.js` tells a conflict from a duplicate title from a vanished group by the English `detail`
the server sends. A reworded backend string would silently turn those into a generic error banner.
"""

import re
from pathlib import Path

import pytest

import kpi_groups

PAGE = (Path(__file__).resolve().parent.parent / 'web' / 'src' / 'kpiGroups.js').read_text(encoding='utf-8')

LITERAL_DETAILS = {
    'KPI_GROUP_TITLE_TAKEN_DETAIL': kpi_groups.KPI_GROUP_TITLE_TAKEN_DETAIL,
    'KPI_GROUP_UNAVAILABLE_DETAIL': kpi_groups.KPI_GROUP_UNAVAILABLE_DETAIL,
    'KPI_GROUP_NOT_FOUND_DETAIL': kpi_groups.KPI_GROUP_NOT_FOUND_DETAIL,
}


@pytest.mark.parametrize('name', LITERAL_DETAILS)
def test_the_page_compares_against_the_text_the_server_sends(name):
    assert f"'{LITERAL_DETAILS[name]}'" in PAGE, f'web/src/kpiGroups.js does not spell {name}'


def test_the_page_pattern_for_a_vanished_plan_group_matches_the_server_text():
    pattern = re.search(r'STALE_PLAN_GROUP_DETAIL = /(.+)/;', PAGE)
    assert pattern, 'web/src/kpiGroups.js lost STALE_PLAN_GROUP_DETAIL'

    sent = kpi_groups.PLAN_KPI_GROUP_GONE_DETAIL.format(group_id=12, company_id=3)

    assert re.fullmatch(pattern.group(1), sent)

