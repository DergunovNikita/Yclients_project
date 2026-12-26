// The buckets of a time axis that are not over yet: which one is running, which have not begun, and what the
// chart does with them. A day drawn as finished while it is still filling reads as a collapse.
process.env.TZ = 'Europe/Moscow';

import test from 'node:test';
import assert from 'node:assert/strict';

import { stubCanvas, stubLocaleStorage } from './stub-canvas.mjs';

stubLocaleStorage();

const { openBuckets, withOpenBuckets } = await import('../src/reports/openBuckets.js');
const { ReportChartManager } = await import('../src/reports/charts.js');

const DAYS = ['2026-12-24', '2026-12-25', '2026-12-26', '2026-12-27', '2026-12-28'];
const period = (extra = {}) => ({ start: DAYS[0], end: DAYS.at(-1), today: '2026-12-26', ...extra });

test('today is the running bucket, the days after it have not begun', () => {
  assert.deepEqual(openBuckets(DAYS, period()), { running: 2, futureFrom: 3 });
  // Weeks and months are keyed by their first day: the bucket that began last holds today.
  const weeks = ['2026-12-07', '2026-12-14', '2026-12-21', '2026-12-28'];
  assert.deepEqual(openBuckets(weeks, period({ start: '2026-12-07', end: '2026-12-31' })), { running: 2, futureFrom: 3 });
  // A window that reaches today on its last day has a running bucket and nothing after it.
  assert.deepEqual(openBuckets(DAYS.slice(0, 3), period({ end: '2026-12-26' })), { running: 2, futureFrom: 3 });
  // A window that has not started: nothing runs, everything is ahead.
  assert.deepEqual(openBuckets(DAYS, period({ today: '2026-12-01' })), { running: -1, futureFrom: 0 });
});

test('a window that ended before today has no open bucket, whatever its last week or month looks like', () => {
  assert.equal(openBuckets(DAYS, period({ today: '2026-12-29' })), null);
  // Month buckets, window cut at yesterday: December is not over, but every day asked for is.
  assert.equal(openBuckets(['2026-11-01', '2026-12-01'], period({ start: '2026-11-01', end: '2026-12-25' })), null);
});

test('an axis the page cannot date is left alone', () => {
  // Month names made by the server, and a payload without the day the facts were read on.
  assert.equal(openBuckets(['ноя 2026', 'дек 2026'], period()), null);
  assert.equal(openBuckets(DAYS, { start: DAYS[0], end: DAYS.at(-1) }), null);
  assert.equal(openBuckets([], period()), null);
});

test('zeros of days that have not begun become gaps; facts and booked visits stay', () => {
  const spec = {
    id: 'visits',
    open: { running: 2, futureFrom: 3 },
    datasets: [
      { label: 'Визиты', data: [0, 30, 12, 0, 0] },
      { label: 'Записи', data: [31, 35, 20, 7, null] },
    ],
  };
  const [visits, bookings] = withOpenBuckets(spec).datasets.map((dataset) => dataset.data);
  // A closed day with no visits is a fact, and today's partial value is shown as it is.
  assert.deepEqual(visits, [0, 30, 12, null, null]);
  assert.deepEqual(bookings, [31, 35, 20, 7, null]);
  assert.deepEqual(spec.datasets[0].data, [0, 30, 12, 0, 0], 'the spec a theme redraw starts from is not rewritten');

  const closed = { id: 'closed', datasets: [{ data: [0, 0] }] };
  assert.equal(withOpenBuckets(closed), closed);
});

test('a chart with days ahead draws a line that stops at today, and the comparison keeps its whole length', () => {
  const manager = new ReportChartManager();
  const { canvas } = stubCanvas({ width: 900, height: 300 });
  const spec = {
    id: 'revenue',
    type: 'line',
    x_kind: 'time',
    labels: DAYS,
    open: { running: 2, futureFrom: 3 },
    datasets: [{ label: 'Выручка', data: [100, 120, 40, 0, 0], format: 'money' }],
  };
  const previous = { id: 'revenue', labels: DAYS, datasets: [{ label: 'Выручка', data: [90, 95, 110, 105, 99] }] };
  manager.render(canvas, spec, previous, '24.11.2026 – 28.11.2026');

  const [current, compared] = manager.instances.get('revenue').data.datasets;
  assert.deepEqual(current.data, [100, 120, 40, null, null]);
  // The earlier window is over: its days pair with ours by position and none of them is a gap.
  assert.deepEqual(compared.data, [90, 95, 110, 105, 99]);
  manager.clear();
});

test('one finished day and a running one are still two points of a line; a single point with days ahead is a bar', () => {
  const manager = new ReportChartManager();
  const draw = (id, data, open) => {
    const { canvas } = stubCanvas({ width: 900, height: 300 });
    manager.render(canvas, { id, type: 'line', x_kind: 'time', labels: DAYS.slice(0, data.length), open, datasets: [{ label: 'x', data }] });
    return manager.instances.get(id).config.type;
  };
  assert.equal(draw('two', [100, 40, 0], { running: 1, futureFrom: 2 }), 'line');
  // Without the gaps the zeros ahead would count as points and the lone real one would be drawn as a line to zero.
  assert.equal(draw('one', [40, 0, 0], { running: 0, futureFrom: 1 }), 'bar');
  manager.clear();
});

const drawOn = (manager) => (id, type, data, open) => {
  const { canvas } = stubCanvas({ width: 900, height: 300 });
  manager.render(canvas, { id, type, x_kind: 'time', labels: DAYS.slice(0, data.length), open, datasets: [{ label: 'x', data }] });
  return manager.instances.get(id);
};

test('the running bucket is drawn apart from the finished ones, as a bar and as a line', () => {
  const manager = new ReportChartManager();
  const draw = drawOn(manager);
  const open = { running: 2, futureFrom: 3 };

  const bars = draw('bars', 'bar', [10, 12, 4], open).getDatasetMeta(0).data.map((bar) => bar.options);
  const fills = bars.map((bar) => bar.backgroundColor);
  assert.equal(fills[0], fills[1]);
  assert.notEqual(fills[2], fills[0]);
  // Pale alone it would pass for a comparison bar; the outline is what tells the two apart.
  assert.ok(bars[2].borderWidth > bars[0].borderWidth);

  const line = draw('line', 'line', [10, 12, 4], open).data.datasets[0];
  // Only the segment that reaches the running point changes; the finished part of the line stays as it was.
  assert.equal(line.segment.borderDash({ p1DataIndex: 1 }), undefined);
  assert.ok(line.segment.borderDash({ p1DataIndex: 2 }));
  assert.notEqual(line.pointBackgroundColor({ dataIndex: 2 }), line.pointBackgroundColor({ dataIndex: 1 }));

  // A window that is over has nothing to mark.
  assert.equal(draw('closed', 'line', [10, 12, 4], null).data.datasets[0].segment, undefined);
  manager.clear();
});

test('a bar series whose first bucket is the running one keeps its own colour in the legend', () => {
  const manager = new ReportChartManager();
  const draw = drawOn(manager);
  const swatch = (chart) => chart.legend.legendItems[0].fillStyle;
  const own = swatch(draw('closed', 'bar', [10, 12], null));

  // One month, still running: Chart.js would take the swatch from that pale first bar.
  const first = draw('first', 'bar', [10, 12], { running: 0, futureFrom: 1 });
  assert.notEqual(first.getDatasetMeta(0).data[0].options.backgroundColor, own, 'the bar itself is pale');
  assert.equal(swatch(first), own);
  manager.clear();
});
