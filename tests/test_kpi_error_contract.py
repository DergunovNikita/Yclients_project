"""The texts the SPA recognises in KPI-group errors are one set of constants, and the page spells the same set.

`web/src/kpiGroups.js` tells a duplicate title from a vanished group (and the rest) by the English `detail`
the server sends. A reworded backend string would silently turn those into a generic error banner.
"""

import re
from pathlib import Path

import kpi_groups

PAGE = (Path(__file__).resolve().parent.parent / 'web' / 'src' / 'kpiGroups.js').read_text(encoding='utf-8')

LITERAL_DETAILS = {
    'KPI_GROUP_TITLE_TAKEN_DETAIL': kpi_groups.KPI_GROUP_TITLE_TAKEN_DETAIL,
    'KPI_GROUP_UNAVAILABLE_DETAIL': kpi_groups.KPI_GROUP_UNAVAILABLE_DETAIL,
    'KPI_GROUP_NOT_FOUND_DETAIL': kpi_groups.KPI_GROUP_NOT_FOUND_DETAIL,
}


def test_the_page_compares_against_exactly_the_texts_the_server_sends():
    # Each of these appears twice in the page, so a mere "is it there" would pass with one copy reworded.
    compared = re.findall(r"detail === '([^']+)'", PAGE)

    assert set(compared) == set(LITERAL_DETAILS.values())


def test_the_page_pattern_for_a_vanished_plan_group_matches_the_server_text():
    pattern = re.search(r'STALE_PLAN_GROUP_DETAIL = /(.+)/;', PAGE)
    assert pattern, 'web/src/kpiGroups.js lost STALE_PLAN_GROUP_DETAIL'

    sent = kpi_groups.PLAN_KPI_GROUP_GONE_DETAIL.format(group_id=12, company_id=3)

    assert re.fullmatch(pattern.group(1), sent)
