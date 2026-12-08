import test from 'node:test';
import assert from 'node:assert/strict';

import {
  REPORT_FILTER_KEYS,
  reportCompareParams,
  reportDataCacheKey,
  reportDataParams,
  reportFilterVisibility,
  reportFiltersFromParams,
  reportHistoryAction,
  reportLinkSearch,
  reportPeriodIsValid,
  reportRefreshPresentation,
  reportRequestFilters,
  reportScopedFilterAllowsLoad,
  reportSearchParams,
  reportStaffApplies,
} from '../src/reports/filters.js';

test('year-over-year filter metadata hides the date range, granularity and comparison', () => {
  assert.deepEqual(reportFilterVisibility({
    date_range: false,
    granularity: false,
    compare: false,
  }), {
    dateRange: false,
    granularity: false,
    compare: false,
    staffLevel: false,
  });
});

test('report cache keys include every effective filter and ignore object key order', () => {
  const base = reportDataCacheKey({
    report_id: 'staff_leaderboard',
    start_date: '2026-07-01',
    end_date: '2026-07-18',
    company_id: 1,
    staff_id: 10,
    granularity: 'day',
  });
  assert.equal(base, reportDataCacheKey({
    granularity: 'day',
    staff_id: 10,
    company_id: 1,
    end_date: '2026-07-18',
    start_date: '2026-07-01',
    report_id: 'staff_leaderboard',
  }));
  assert.notEqual(base, reportDataCacheKey({
    report_id: 'staff_leaderboard',
    start_date: '2026-07-01',
    end_date: '2026-07-18',
    company_id: 2,
    staff_id: 10,
    granularity: 'day',
  }));
  assert.notEqual(base, reportDataCacheKey({
    report_id: 'staff_leaderboard',
    start_date: '2026-07-01',
    end_date: '2026-07-18',
    company_id: 1,
    staff_id: 11,
    granularity: 'day',
  }));
});

test('a deep-linked branch or staff never degrades to a broader scope', () => {
  assert.equal(reportScopedFilterAllowsLoad('', false, []), true);
  assert.equal(reportScopedFilterAllowsLoad('17', false, []), false);
  assert.equal(reportScopedFilterAllowsLoad('17', true, [17, 18]), true);
  assert.equal(reportScopedFilterAllowsLoad('17', true, [18]), false);
  // A list is allowed only as a whole: one branch of the link that is not offered blocks it.
  assert.equal(reportScopedFilterAllowsLoad(['17', '18'], true, [17, 18, 19]), true);
  assert.equal(reportScopedFilterAllowsLoad(['17', '20'], true, [17, 18, 19]), false);
  assert.equal(reportScopedFilterAllowsLoad([], false, []), true);
});

test('a report link carries the whole filter state, not just what it mentions', () => {
  const full = reportFiltersFromParams(new URLSearchParams(
    'start_date=2026-08-01&end_date=2026-08-31&company_ids=7,8&staff_ids=42,43'
    + '&granularity=month&compare_start_date=2025-08-01&compare_end_date=2025-08-31',
  ));
  assert.deepEqual(full, {
    start_date: '2026-08-01',
    end_date: '2026-08-31',
    company_ids: '7,8',
    staff_ids: '42,43',
    granularity: 'month',
    staff_position_ids: '',
    compare_start_date: '2025-08-01',
    compare_end_date: '2025-08-31',
    compare_enabled: true,
    period_preset: '',
  });

  // Going back to an entry that named no branch, staff or comparison must drop them
  // rather than inherit the filters of the report being left behind.
  const bare = reportFiltersFromParams(new URLSearchParams('start_date=2026-08-01'));
  assert.equal(bare.company_ids, '');
  assert.equal(bare.staff_ids, '');
  assert.equal(bare.compare_start_date, '');
  assert.equal(bare.compare_enabled, false);
  assert.equal(bare.granularity, 'day');
  // Half a window is not a window: the API rejects one bound without the other.
  const half = reportFiltersFromParams(new URLSearchParams('compare_end_date=2025-08-31'));
  assert.equal(half.compare_enabled, false);
  assert.equal(half.compare_end_date, '');
  // A link written without a preset leaves the report on its own baseline rule.
  assert.equal(bare.period_preset, '');
  assert.equal(
    reportFiltersFromParams(new URLSearchParams('period_preset=quarter')).period_preset,
    'quarter',
  );
});

test('links written before the filters became lists still open, as a list of one', () => {
  const old = reportFiltersFromParams(new URLSearchParams('start_date=2026-08-01&company_id=7&staff_id=42'));
  assert.equal(old.company_ids, '7');
  assert.equal(old.staff_ids, '42');
  // Written again, the link carries the lists.
  const rewritten = reportSearchParams(old);
  assert.equal(rewritten.get('company_ids'), '7');
  assert.equal(rewritten.get('staff_ids'), '42');
  assert.equal(rewritten.has('company_id'), false);
  assert.equal(rewritten.has('staff_id'), false);
  // The list wins when a link somehow holds both; repeats and blanks are dropped.
  const both = reportFiltersFromParams(new URLSearchParams('company_id=1&company_ids=7,,8,7'));
  assert.equal(both.company_ids, '7,8');
});

test('a report link reads back exactly what it was written from', () => {
  const filters = {
    start_date: '2026-08-01',
    end_date: '2026-08-31',
    company_ids: '7,8',
    staff_ids: '42,43',
    granularity: 'month',
    staff_position_ids: '',
    compare_start_date: '2025-08-01',
    compare_end_date: '2025-08-31',
    compare_enabled: true,
    period_preset: '',
  };
  assert.deepEqual(reportFiltersFromParams(reportSearchParams(filters)), filters);

  // The Overview preset rides along so a reload keeps measuring the report against the
  // same baseline as the card that linked to it. It is not a filter and has no input,
  // so nothing else in the link machinery would carry it.
  const fromCard = { ...filters, period_preset: 'week' };
  const link = reportSearchParams(fromCard);
  assert.equal(link.get('period_preset'), 'week');
  assert.deepEqual(reportFiltersFromParams(link), fromCard);

  // An unticked comparison leaves no trace in the link.
  const offRoundTrip = reportFiltersFromParams(
    reportSearchParams({ ...filters, compare_enabled: false }),
  );
  assert.equal(offRoundTrip.compare_enabled, false);
  assert.equal(offRoundTrip.compare_start_date, '');

  // Neither does half a window, which the API would reject on the way back in.
  const halfRoundTrip = reportFiltersFromParams(
    reportSearchParams({ ...filters, compare_end_date: '' }),
  );
  assert.equal(halfRoundTrip.compare_enabled, false);
  assert.equal(halfRoundTrip.compare_start_date, '');

  // An empty form produces an empty link, and granularity comes back at its default.
  assert.equal(reportSearchParams({}).toString(), '');
  assert.equal(reportFiltersFromParams(reportSearchParams({})).granularity, 'day');
});

test('the request and the link ask for the same comparison', () => {
  const base = {
    start_date: '2026-08-01',
    end_date: '2026-08-31',
    granularity: 'month',
    compare_start_date: '2025-08-01',
    compare_end_date: '2025-08-31',
  };
  const cases = [
    { ...base, compare_enabled: true },
    { ...base, compare_enabled: false },
    { ...base, compare_enabled: true, compare_end_date: '' },
    { ...base, compare_enabled: true, compare_start_date: '', compare_end_date: '' },
    // Inverted like the main period, and just as much a window still being typed.
    { ...base, compare_enabled: true, compare_start_date: '2025-09-30', compare_end_date: '2025-08-31' },
  ];
  for (const filters of cases) {
    const request = reportCompareParams(filters);
    const link = reportFiltersFromParams(reportSearchParams(filters));
    assert.equal(link.compare_enabled, Boolean(request), `disagreed on ${JSON.stringify(filters)}`);
    if (!request) continue;
    assert.equal(link.compare_start_date, request.compare_start_date);
    assert.equal(link.compare_end_date, request.compare_end_date);
  }
});

test('only a filter change rewrites the history entry', () => {
  const currentUrl = '/reports/financial_overview?start_date=2026-08-01&granularity=day';
  // Opening a report from the catalog is a navigation.
  assert.equal(reportHistoryAction({
    push: true, historyUrl: currentUrl, currentUrl,
  }), 'push');
  // Changing a filter keeps one entry but makes its URL tell the truth.
  assert.equal(reportHistoryAction({
    push: false,
    historyUrl: '/reports/financial_overview?start_date=2026-08-01&granularity=month',
    currentUrl,
  }), 'replace');
  // Landing on an entry that already says this leaves history untouched.
  assert.equal(reportHistoryAction({
    push: false, historyUrl: currentUrl, currentUrl,
  }), 'none');
});

test('a period caught mid-edit never reaches the address bar', () => {
  const valid = {
    start_date: '2026-08-01',
    end_date: '2026-08-31',
    company_ids: '7',
    granularity: 'month',
  };
  assert.equal(reportPeriodIsValid(valid), true);
  // Typing the new start before the new end inverts the range the API accepts.
  assert.equal(reportPeriodIsValid({ start_date: '2026-09-30', end_date: '2026-09-01' }), false);
  // A single day is a range. An empty bound is not this rule's business: the query
  // parameter is required, so the endpoint rejects it before the ordering matters.
  assert.equal(reportPeriodIsValid({ start_date: '2026-08-01', end_date: '2026-08-01' }), true);
  assert.equal(reportPeriodIsValid({ start_date: '2026-08-01', end_date: '' }), true);

  const currentSearch = 'start_date=2026-06-01&end_date=2026-06-30&granularity=day';
  // Every link — the report's and the catalog's alike — is written through this one rule.
  assert.equal(
    reportLinkSearch({ filters: valid, currentSearch }),
    'start_date=2026-08-01&end_date=2026-08-31&company_ids=7&granularity=month',
  );
  assert.equal(
    reportLinkSearch({ filters: { ...valid, start_date: '2026-09-30', end_date: '2026-09-01' }, currentSearch }),
    currentSearch,
  );

  // The compare row is typed the same way and carries the same hazard: an inverted window
  // reaches neither the request nor the link, so no round trip is spent on a 400.
  const comparing = {
    ...valid,
    compare_enabled: true,
    compare_start_date: '2025-09-30',
    compare_end_date: '2025-08-31',
  };
  assert.equal(reportCompareParams(comparing), null);
  assert.equal(
    reportLinkSearch({ filters: comparing, currentSearch }).includes('compare_start_date'),
    false,
  );
});

test('every report filter reaches the link and comes back', () => {
  // The request, the link and the parser walk REPORT_FILTER_KEYS, so a filter added to it
  // cannot reach the request while quietly falling out of the link a user shares.
  const filters = Object.fromEntries(REPORT_FILTER_KEYS.map((key) => [key, `${key}-value`]));
  filters.granularity = 'month';
  const roundTripped = reportFiltersFromParams(reportSearchParams(filters));
  for (const key of REPORT_FILTER_KEYS) {
    assert.equal(roundTripped[key], filters[key], `${key} did not survive the link`);
  }
});

test('a report that hides the period is run and linked with a valid one', () => {
  // The date inputs are shared, so this report can inherit an inverted range it never shows.
  const inherited = {
    start_date: '2026-09-30',
    end_date: '2026-09-01',
    company_ids: '7',
    granularity: 'day',
  };
  const fallbackPeriod = { start: '2026-08-01', end: '2026-08-31' };

  // A report that uses the period keeps exactly what the form holds.
  assert.deepEqual(
    reportRequestFilters({ filters: inherited, periodApplies: true, fallbackPeriod }),
    inherited,
  );

  const substituted = reportRequestFilters({
    filters: inherited,
    periodApplies: false,
    fallbackPeriod,
  });
  assert.equal(substituted.start_date, '2026-08-01');
  assert.equal(substituted.end_date, '2026-08-31');
  assert.equal(substituted.company_ids, '7');
  // Valid, so the report is neither blocked nor left with a frozen link that would drop
  // the branch the user picked.
  assert.equal(reportPeriodIsValid(substituted), true);
});

test('a report that hides the period still publishes the filters the user did pick', () => {
  // Composed the way reportSearch() composes it: the link is built from the form's own
  // values, and only the freeze rule is told whether the period is in use.
  const inverted = {
    start_date: '2026-09-05',
    end_date: '2026-08-31',
    company_ids: '7',
    granularity: 'day',
  };
  const currentSearch = 'start_date=2026-09-05&end_date=2026-08-31&company_ids=5&granularity=day';

  // A report that shows the period keeps the last valid link while the range is inverted —
  // the user can see the dates and fix them.
  assert.equal(
    reportLinkSearch({ filters: inverted, currentSearch, periodApplies: true }),
    currentSearch,
  );

  // One that hides the period cannot be fixed by its user, so freezing its link would strand
  // the branch they switched to in the data while the URL kept advertising the old one.
  const published = reportLinkSearch({ filters: inverted, currentSearch, periodApplies: false });
  assert.equal(published.includes('company_ids=7'), true);
  assert.equal(published.includes('start_date=2026-09-05'), true);
});

test('a report without a staff filter neither asks for one nor links to one', () => {
  assert.equal(reportStaffApplies({ staff: false }), false);
  assert.equal(reportStaffApplies({ staff: true }), true);
  // Metadata that predates the flag keeps the filter.
  assert.equal(reportStaffApplies({}), true);
  assert.equal(reportStaffApplies(undefined), true);

  const inherited = { start_date: '2026-09-01', end_date: '2026-09-30', company_ids: '7', staff_ids: '42,43' };
  assert.equal(reportRequestFilters({ filters: inherited, staffApplies: false }).staff_ids, '');
  assert.equal(reportRequestFilters({ filters: inherited }).staff_ids, '42,43');
  assert.equal(reportRequestFilters({ filters: inherited, staffApplies: false }).company_ids, '7');
  const both = reportRequestFilters({
    filters: inherited,
    staffApplies: false,
    periodApplies: false,
    fallbackPeriod: { start: '2026-08-01', end: '2026-08-31' },
  });
  assert.equal(both.staff_ids, '');
  assert.equal(both.start_date, '2026-08-01');
});

test('the level filter is offered only by a report whose catalog entry asks for it', () => {
  assert.equal(reportFilterVisibility({}).staffLevel, false);
  assert.equal(reportFilterVisibility({ staff_level: false }).staffLevel, false);
  assert.equal(reportFilterVisibility({ staff_level: true }).staffLevel, true);
});

test('a level rides in the request and the link of a report that offers it, and nowhere else', () => {
  const filters = { start_date: '2026-08-01', end_date: '2026-08-31', staff_position_ids: '7,12' };
  assert.equal(reportDataParams({ reportId: 'staff_leaderboard', filters, meta: { staff_level: true } }).staff_position_ids, '7,12');
  assert.equal(reportDataParams({ reportId: 'other', filters, meta: {} }).staff_position_ids, undefined);
  assert.equal(reportDataParams({ reportId: 'other', filters, meta: { staff_level: false } }).staff_position_ids, undefined);

  const link = reportSearchParams(filters);
  assert.equal(link.get('staff_position_ids'), '7,12');
  assert.equal(reportFiltersFromParams(new URLSearchParams(link.toString())).staff_position_ids, '7,12');
  assert.equal(reportSearchParams({ ...filters, staff_position_ids: '' }).has('staff_position_ids'), false);
  assert.equal(reportFiltersFromParams(new URLSearchParams('start_date=2026-08-01')).staff_position_ids, '');
});

test('the report request carries the chosen branches and people as lists', () => {
  const filters = { start_date: '2026-08-01', end_date: '2026-08-31', company_ids: '7,8', staff_ids: '42,43' };
  const params = reportDataParams({ reportId: 'financial_overview', filters, meta: {} });
  assert.equal(params.company_ids, '7,8');
  assert.equal(params.staff_ids, '42,43');
  assert.equal('company_id' in params, false);
  assert.equal('staff_id' in params, false);
  // The request leaves out what is empty, the cache key too.
  assert.equal(reportDataCacheKey(reportDataParams({ reportId: 'x', filters: { ...filters, staff_ids: '' }, meta: {} }))
    .includes('staff_ids'), false);
});

test('a refresh keeps the report on screen, a first load has nothing to keep', () => {
  const shown = { cards: [{ label: 'Выручка' }] };
  // The loader dims the old data instead of blanking it; the previous payload must come back untouched.
  assert.deepEqual(reportRefreshPresentation(shown), { state: 'refreshing', retainedData: shown });
  assert.equal(reportRefreshPresentation(shown).retainedData, shown);
  assert.deepEqual(reportRefreshPresentation(null), { state: 'loading', retainedData: null });
  assert.deepEqual(reportRefreshPresentation(undefined), { state: 'loading', retainedData: null });
});

test('a one-day comparison window is a valid window', () => {
  // Catches the inverted-window guard turning `start == end` (a single day) into "still being typed".
  const day = { compare_enabled: true, compare_start_date: '2025-08-15', compare_end_date: '2025-08-15' };

  assert.deepEqual(reportCompareParams(day), { compare_start_date: '2025-08-15', compare_end_date: '2025-08-15' });
});
