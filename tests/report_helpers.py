"""Helpers for reading a report payload the way the page does (through its tables) and report seeds tests share."""

from datetime import date, datetime
from typing import Any

from dashboard_service import fetch_plan_fact
from models import Appointment, Client, Company, Group, Staff, SyncSourceState


def cards(report: dict[str, Any]) -> dict[str, Any]:
    """The report's cards as `{label: value}`."""
    return {card['label']: card['value'] for card in report['cards']}


def table(report: dict[str, Any], table_id: str) -> dict[str, Any]:
    """The whole table `table_id` (columns, notes and rows); raises if the report has no such table."""
    for item in report['tables']:
        if item['id'] == table_id:
            return item
    raise KeyError(f"{table_id!r} is not a table of {report.get('report_id')!r}: {[t['id'] for t in report['tables']]}")


def table_rows(report: dict[str, Any], table_id: str) -> list[dict[str, Any]]:
    """Rows of the table `table_id`; raises if the report has no such table."""
    for table in report['tables']:
        if table['id'] == table_id:
            return table['rows']
    raise KeyError(f"{table_id!r} is not a table of {report.get('report_id')!r}: {[t['id'] for t in report['tables']]}")


def notes_titled(report: dict[str, Any], title: str) -> list[dict[str, Any]]:
    """Notes of the report with `title`: pass the builder module's `NOTE_*` constant, not a literal."""
    return [note for note in report['notes'] if note['title'] == title]


def note_titles(report: dict[str, Any]) -> list[str]:
    """Titles of the report's notes, in order."""
    return [note['title'] for note in report['notes']]


class SummaryResponse:
    """`GET /dashboard/bundle` seen as a summary-only response: `json()['data']` is the Overview summary.

    The SPA reads the summary from the bundle, so the Overview contract is tested through it.
    """

    def __init__(self, response: Any) -> None:
        self._response = response
        self.status_code = response.status_code
        self.text = response.text
        self.headers = response.headers

    def json(self) -> Any:
        body = self._response.json()
        if self.status_code == 200:
            return {**body, 'data': body['data']['summary']}
        return body


async def get_summary(client: Any, **kwargs: Any) -> SummaryResponse:
    return SummaryResponse(await client.get('/dashboard/bundle', **kwargs))


async def _branch_plan_fact_facts(db, start, end, company_id=1):
    """The branch row of Plan/fact as `{metric code: fact}`."""
    result = await fetch_plan_fact(db, start, end, company_id=company_id)
    return {cell['code']: cell['fact'] for cell in result['parent_group']['metrics']}


def _yoy_source_states(company_id: int, period_start: date, period_end: date):
    return [
        SyncSourceState(
            company_id=company_id,
            source=source,
            period_start=period_start,
            period_end=period_end,
        )
        for source in (
            'appointments_detail',
            'financial_transactions_detail',
            'goods_transactions_detail',
        )
    ]


REPORT_NOW_2026 = datetime(2026, 8, 1, 12, 0)


def _opz_client_fixtures():
    """Client 1 rebooks in January and February 2025; client 2 rebooks once in 2024.

    Each visit is completed on day D, and the next booking is created on D for a later date.
    """
    return [
        Group(id=1, title='G1'),
        Company(id=1, title='Salon', group_id=1),
        Staff(id=1, name='Master', position='Барбер', company_id=1),
        Client(id=1, name='Twice in a year', company_id=1),
        Client(id=2, name='Once in 2024', company_id=1),
    ]


def _opz_appointments():
    return [
        Appointment(
            id=1, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 1, 10), datetime=datetime(2025, 1, 10, 10), attendance=1,
        ),
        # Booked on the January visit's day: the January event.
        Appointment(
            id=2, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 2, 5), datetime=datetime(2025, 2, 5, 10),
            create_date=datetime(2025, 1, 10, 12), attendance=1,
        ),
        # Booked on the February visit's day: the February event, the same client's second in 2025.
        Appointment(
            id=3, company_id=1, staff_id=1, client_id=1,
            date=date(2025, 3, 1), create_date=datetime(2025, 2, 5, 12), attendance=0,
        ),
        Appointment(
            id=4, company_id=1, staff_id=1, client_id=2,
            date=date(2024, 3, 10), datetime=datetime(2024, 3, 10, 10), attendance=1,
        ),
        Appointment(
            id=5, company_id=1, staff_id=1, client_id=2,
            date=date(2024, 4, 1), create_date=datetime(2024, 3, 10, 12), attendance=0,
        ),
    ]
