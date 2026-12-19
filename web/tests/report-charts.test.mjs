// The timezone is pinned before any Date work: the compare window used to be built with
// toISOString(), which moved it a day back for every zone ahead of UTC.
process.env.TZ = 'Europe/Moscow';

import test from 'node:test';
import assert from 'node:assert/strict';

import {
  axisValueFormat,
  chartRenderType,
  chartSeriesColor,
  chartTooltipValue,
  shouldRenderChartDataLabels,
  shouldRenderReportDataLabel,
} from '../src/reports/chartSpec.js';
import {
  comparePeriodOnLoad,
  defaultComparePeriod,
  monthOfRange,
  monthRange,
  monthValue,
  nextComparePeriod,
  shouldAdoptComparePeriod,
} from '../src/period.js';

// Chart.js resolves colours with @kurkle/color, which accepts hex and the legacy comma
// forms but not CSS Color 4 slash-alpha — an unparseable colour is dropped silently.
const CSS_COLOR = /^(#[0-9a-f]{6}([0-9a-f]{2})?|hsla?\(\d{1,3}, \d{1,3}%, \d{1,3}%(, [\d.]+)?\))$/;

// Chart.js's own parser is the authority, but it is only a transitive dependency here,
// so the regex above stands on its own where a flat node_modules cannot be assumed.
const { Color } = await import('@kurkle/color').catch(() => ({ Color: null }));

const lineSpec = (datasets, labels = []) => ({ type: 'line', labels, datasets });

test('a line with nothing to connect is rendered as bars', () => {
  // granularity=month over a single calendar month: one bucket, one bare marker.
  assert.equal(chartRenderType(lineSpec([
    { label: 'Выручка', data: [2000000] },
    { label: 'Записи', data: [500], axis: 'y1' },
  ], ['2026-08-01'])), 'bar');

  // Each year holding exactly one month draws isolated dots, never a segment.
  assert.equal(chartRenderType(lineSpec([
    { label: '2023', data: [null, null, null, null, 1000, null, null, null, null, null, null, null] },
    { label: '2024', data: [null, null, null, null, null, 2000, null, null, null, null, null, null] },
  ])), 'bar');

  assert.equal(chartRenderType(lineSpec([{ label: 'Выручка', data: [] }])), 'bar');
  assert.equal(chartRenderType(lineSpec([{ label: 'Выручка', data: [null, null, null] }])), 'bar');
});

test('a line with a drawable segment stays a line', () => {
  assert.equal(chartRenderType(lineSpec([
    { label: 'Выручка', data: [400000, 500000, 300000] },
  ])), 'line');

  // Year-over-year: the opening year starts in August, the current one stops in September.
  assert.equal(chartRenderType(lineSpec([
    { label: '2018', data: [null, null, null, null, null, null, null, 60000, 370000, 440000, 420000, 650000] },
    { label: '2026', data: [7000000, 8000000, 9000000, null, null, null, null, null, null, null, null, null] },
  ])), 'line');

  // One series without a segment does not downgrade the whole chart.
  assert.equal(chartRenderType(lineSpec([
    { label: 'Единиц', data: [5, null, 7] },
    { label: 'Выручка', data: [100, 200, 300] },
  ])), 'line');
});

test('non-line specs pass through untouched', () => {
  assert.equal(chartRenderType({ type: 'bar', datasets: [{ data: [1] }] }), 'bar');
  assert.equal(chartRenderType({ type: 'doughnut', datasets: [{ data: [1, 2] }] }), 'doughnut');
  assert.equal(chartRenderType(undefined), 'bar');
});

test('series colours never repeat inside one chart', () => {
  // year_over_year plots 2018..2026: the ninth series used to wrap onto the first colour.
  assert.notEqual(chartSeriesColor(12), chartSeriesColor(0));
  const colors = Array.from({ length: 24 }, (_, index) => chartSeriesColor(index));
  assert.equal(new Set(colors).size, colors.length);
});

test('every series colour is written in a form Chart.js parses', () => {
  for (const index of [0, 7, 8, 12, 100]) {
    assert.match(chartSeriesColor(index), CSS_COLOR);
    if (!Color) continue;
    assert.ok(new Color(chartSeriesColor(index)).valid, `series ${index}: ${chartSeriesColor(index)}`);
  }
});

test('value labels give way as a chart gets crowded, and an arc chart always keeps them', () => {
  const labelled = (type, pointCount, datasetCount) => shouldRenderChartDataLabels({ type, pointCount, datasetCount });
  // A month of daily revenue is labellable; a year-over-year chart of 9 years over 12 months is not.
  assert.equal(labelled('bar', 31, 1), true);
  assert.equal(labelled('line', 31, 2), true);
  assert.equal(labelled('line', 20, 3), true);
  assert.equal(labelled('bar', 92, 1), false);
  assert.equal(labelled('line', 31, 3), false);
  assert.equal(labelled('line', 12, 9), false);
  assert.equal(labelled('doughnut', 300, 9), true);
  for (const type of ['bar', 'line']) {
    for (let datasets = 1; datasets <= 9; datasets += 1) {
      let seenHidden = false;
      for (let points = 1; points <= 200; points += 1) {
        const shown = labelled(type, points, datasets);
        if (seenHidden) assert.equal(shown, false, `${type} ${points} points x ${datasets} came back`);
        if (!shown) seenHidden = true;
      }
    }
  }
});

test('each axis is formatted by the series that measures on it', () => {
  const spec = {
    type: 'line',
    datasets: [
      { label: 'Выручка', data: [1], format: 'money' },
      { label: 'Записи', data: [1], format: 'number', axis: 'y1' },
    ],
  };
  assert.equal(axisValueFormat(spec, 'y'), 'money');
  assert.equal(axisValueFormat(spec, 'y1'), 'number');
  // A count series that omits its format must not inherit roubles from the money series.
  assert.equal(axisValueFormat({ datasets: [{ format: 'money' }, { axis: 'y1' }] }, 'y1'), 'number');
  assert.equal(axisValueFormat({ datasets: [{ format: 'decimal' }] }, 'y1'), 'number');
  assert.equal(axisValueFormat({}, 'y'), 'number');
});

const COMPARE_WINDOWS = [
  ['2026-08-01', '2026-08-31', { start: '2026-07-01', end: '2026-07-31' }],
  ['2026-09-01', '2026-09-01', { start: '2026-08-31', end: '2026-08-31' }],
  ['2026-04-01', '2026-04-30', { start: '2026-03-02', end: '2026-03-31' }],
  ['2025-11-01', '2025-11-30', { start: '2025-10-02', end: '2025-10-31' }],
  ['2026-02-01', '2026-02-28', { start: '2026-01-04', end: '2026-01-31' }],
  ['2026-09-01', '2026-09-05', { start: '2026-08-27', end: '2026-08-31' }],
  // A zone with DST: March is an hour short of 31 elapsed days, November gains one; the calendar length must hold.
  ['2026-03-01', '2026-03-31', { start: '2026-01-29', end: '2026-02-28' }],
  ['2026-11-01', '2026-11-30', { start: '2026-10-02', end: '2026-10-31' }],
];

test('the default compare window is the previous window of the same length, in any viewer timezone', () => {
  const original = process.env.TZ;
  try {
    for (const zone of ['Europe/Moscow', 'UTC', 'America/Los_Angeles', 'Pacific/Kiritimati']) {
      process.env.TZ = zone;
      for (const [start, end, expected] of COMPARE_WINDOWS) {
        assert.deepEqual(defaultComparePeriod(start, end), expected, `${start}..${end} in ${zone}`);
      }
    }
  } finally {
    process.env.TZ = original;
  }
  assert.equal(defaultComparePeriod('', '2026-08-31'), null);
  assert.equal(defaultComparePeriod('2026-08-31', '2026-08-01'), null);
});

test('a picked month runs 1st to last, and stops at today while it is still running', () => {
  const today = new Date(2026, 8, 8);
  assert.equal(monthValue(today), '2026-09');
  assert.deepEqual(monthRange('2026-08', today), { start: '2026-08-01', end: '2026-08-31' });
  assert.deepEqual(monthRange('2026-02', today), { start: '2026-02-01', end: '2026-02-28' });
  // The running month has no facts past today: asking for 30 September would divide
  // every average by three weeks that have not happened.
  assert.deepEqual(monthRange('2026-09', today), { start: '2026-09-01', end: '2026-09-08' });
  // A month yet to start keeps its calendar, which simply holds nothing.
  assert.deepEqual(monthRange('2026-10', today), { start: '2026-10-01', end: '2026-10-31' });

  assert.equal(monthRange('', today), null);
  assert.equal(monthRange('2026-13', today), null);
  assert.equal(monthRange('2026-08-01', today), null);
});

test('the month picker shows back only the window a month would have produced', () => {
  const today = new Date(2026, 8, 8);
  assert.equal(monthOfRange('2026-08-01', '2026-08-31', today), '2026-08');
  assert.equal(monthOfRange('2026-09-01', '2026-09-08', today), '2026-09');

  // The running month stops at today, so its full calendar is somebody's own window.
  assert.equal(monthOfRange('2026-09-01', '2026-09-30', today), '');
  assert.equal(monthOfRange('2026-08-02', '2026-08-31', today), '');
  assert.equal(monthOfRange('2026-08-01', '2026-08-30', today), '');
  assert.equal(monthOfRange('', '', today), '');
});

test('the compare window follows the period only until the user picks one', () => {
  assert.equal(shouldAdoptComparePeriod({ compareStart: '', compareEnd: '', autoPeriod: null }), true);

  // A window that arrived with the link belongs to whoever built the link, so the caller
  // hands the predicate ours:false and it stays out of the way — including once those
  // fields are emptied, which is why the flag is not inferred from the values.
  assert.equal(shouldAdoptComparePeriod({
    compareStart: '2025-08-01', compareEnd: '2025-08-31', autoPeriod: null, ours: false,
  }), false);
  assert.equal(shouldAdoptComparePeriod({
    compareStart: '', compareEnd: '', autoPeriod: null, ours: false,
  }), false);

  const auto = { start: '2026-07-01', end: '2026-07-31' };
  assert.equal(shouldAdoptComparePeriod({
    compareStart: '2026-07-01', compareEnd: '2026-07-31', autoPeriod: auto,
  }), true);
  // Typing a window by hand takes it over; the caller latches ours:false on this answer.
  assert.equal(shouldAdoptComparePeriod({
    compareStart: '2025-08-01', compareEnd: '2025-08-31', autoPeriod: auto,
  }), false);
  // Clearing both fields drops the comparison on purpose: a new period must not revive it.
  assert.equal(shouldAdoptComparePeriod({ compareStart: '', compareEnd: '', autoPeriod: auto }), false);
});

test('the compare window survives a reload and keeps following the period', () => {
  // Walks the states the reports view goes through, through the rules it actually uses.
  const move = (state, period, shown) => {
    const next = nextComparePeriod(state, {
      ...period,
      compareStart: shown.start,
      compareEnd: shown.end,
    });
    return [
      { autoPeriod: next.autoPeriod, ours: next.ours },
      next.window ? { start: next.window.start, end: next.window.end } : shown,
    ];
  };

  const august = { start: '2026-08-01', end: '2026-08-31' };
  const september = { start: '2026-09-01', end: '2026-09-30' };
  const october = { start: '2026-10-01', end: '2026-10-31' };

  // Fresh load, comparison ticked: the default window is offered and follows the period.
  let [state, shown] = move(comparePeriodOnLoad({ ...august, compareStart: '', compareEnd: '' }), august, { start: '', end: '' });
  assert.deepEqual(shown, { start: '2026-07-01', end: '2026-07-31' });
  [state, shown] = move(state, september, shown);
  assert.deepEqual(shown, { start: '2026-08-02', end: '2026-08-31' });

  // Reloading the link that filter change wrote must not freeze the window.
  [state, shown] = move(
    comparePeriodOnLoad({ ...september, compareStart: shown.start, compareEnd: shown.end }),
    september,
    shown,
  );
  assert.deepEqual(shown, { start: '2026-08-02', end: '2026-08-31' });
  [state, shown] = move(state, october, shown);
  // 31 days back from the day before October, so the window straddles two months.
  assert.deepEqual(shown, { start: '2026-08-31', end: '2026-09-30' });

  // A window chosen by hand survives the same reload and every later period change.
  const chosen = { start: '2025-10-01', end: '2025-10-31' };
  let [ownState, ownShown] = move(
    comparePeriodOnLoad({ ...october, compareStart: chosen.start, compareEnd: chosen.end }),
    october,
    chosen,
  );
  assert.deepEqual(ownShown, chosen);
  [ownState, ownShown] = move(ownState, september, ownShown);
  assert.deepEqual(ownShown, chosen);
});

test('null chart points stay unlabeled', () => {
  assert.equal(shouldRenderReportDataLabel(null), false);
  assert.equal(shouldRenderReportDataLabel(undefined), false);
  assert.equal(shouldRenderReportDataLabel(''), false);
  assert.equal(shouldRenderReportDataLabel(0), true);
  assert.equal(shouldRenderReportDataLabel(1250), true);
});

test('chart tooltip reads the measured axis, not the category index', () => {
  // Chart.js parses a vertical bar to {x: <label index>, y: <value>}. Reading x
  // reported the category position as the value: 2025 (the 9th bar) showed "8 ₽".
  assert.equal(chartTooltipValue({ x: 8, y: 93_700_000 }), 93_700_000);
  assert.equal(chartTooltipValue({ x: 8, y: 93_700_000 }, 'x'), 93_700_000);
  // Horizontal bars swap the roles.
  assert.equal(chartTooltipValue({ x: 93_700_000, y: 8 }, 'y'), 93_700_000);
  // Arc charts parse to a bare number.
  assert.equal(chartTooltipValue(4200), 4200);
  assert.equal(chartTooltipValue({ x: 3, y: 0 }), 0);
  assert.equal(chartTooltipValue(null), null);
});
