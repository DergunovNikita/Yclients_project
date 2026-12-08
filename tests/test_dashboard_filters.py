"""Pure rules of `dashboard_filters`, the part that needs no database."""

from datetime import date, timedelta

from dashboard_filters import ReportingWindow

END = date(2025, 8, 31)


def test_reporting_window_left_before():
    """Every write that turns away a branch that left the tenant asks this one question. Counting the last day as
    already gone would lock out the edit of the branch's final day, and a missing end read as 'left' would lock out
    every branch that never configured a window."""
    open_ended = ReportingWindow(start=date(2025, 1, 1))
    assert not open_ended.left_before(date(2099, 12, 31))
    assert not ReportingWindow().left_before(date(2000, 1, 1))

    closed = ReportingWindow(end=END)
    assert not closed.left_before(END)
    assert not closed.left_before(END - timedelta(days=1))
    assert closed.left_before(END + timedelta(days=1))

    # The opening day says nothing about whether the branch is still the tenant's.
    assert ReportingWindow(start=END + timedelta(days=10), end=END).left_before(END + timedelta(days=1))
    assert not ReportingWindow(start=date(2025, 1, 1), end=END).left_before(END)
