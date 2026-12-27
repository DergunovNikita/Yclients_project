// The comparison window a year back: what the report page asks the API for in the two year modes.
import assert from 'node:assert/strict';
import test from 'node:test';

import { yearAgoComparePeriod } from '../src/period.js';
import { reportComparisonRequest, reportFiltersFromParams } from '../src/reports/filters.js';

const year = (start, end) => yearAgoComparePeriod(start, end, 'year');

test('a plain period keeps its calendar dates a year back', () => {
  assert.deepEqual(year('2026-03-05', '2026-03-20'), { start: '2025-03-05', end: '2025-03-20' });
});

test('a whole month is measured against the whole month, leap February in both directions', () => {
  assert.deepEqual(year('2025-02-01', '2025-02-28'), { start: '2024-02-01', end: '2024-02-29' });
  assert.deepEqual(year('2028-02-01', '2028-02-29'), { start: '2027-02-01', end: '2027-02-28' });
});

test('a period that is not whole months keeps its dates, even when it ends on the last day of a month', () => {
  assert.deepEqual(year('2025-02-28', '2025-02-28'), { start: '2024-02-28', end: '2024-02-28' });
  assert.deepEqual(year('2025-02-15', '2025-02-28'), { start: '2024-02-15', end: '2024-02-28' });
});

test('29 February with no day a year back falls to the 28th instead of spilling into March', () => {
  assert.deepEqual(year('2028-02-29', '2028-03-10'), { start: '2027-02-28', end: '2027-03-10' });
});

test('the weekday mode lands on the same weekdays', () => {
  const window = yearAgoComparePeriod('2026-03-02', '2026-03-08', 'year_weekday');
  const weekday = (value) => new Date(`${value}T00:00:00`).getDay();
  assert.deepEqual(
    [weekday(window.start), weekday(window.end)],
    [weekday('2026-03-02'), weekday('2026-03-08')],
  );
  assert.equal(window.start < '2025-03-10', true);
});

test('a window that would overlap the period or leave the calendar is no window', () => {
  assert.equal(year('2025-01-01', '2026-01-01'), null);
  assert.equal(yearAgoComparePeriod('2025-01-01', '2025-12-31', 'year_weekday'), null);
  assert.equal(year('2000-03-01', '2000-03-31'), null);
  assert.equal(year('2026-03-20', '2026-03-05'), null);
});

test('a year mode without a window does not fall back to the preset baseline', () => {
  const filters = { compare_enabled: true, period_preset: 'year', compare_start_date: '', compare_end_date: '' };
  assert.equal(reportComparisonRequest({ ...filters, compare_mode: 'year' }), null);
});

test('an unknown compare mode in a link is ignored', () => {
  assert.equal(reportFiltersFromParams(new URLSearchParams('compare_mode=decade')).compare_mode, undefined);
});
