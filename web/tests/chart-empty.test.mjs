import assert from 'node:assert/strict';
import test from 'node:test';

import { chartEmptyState, chartSeriesColor } from '../src/reports/chartSpec.js';

test('no labels, or no numeric value at all, is "noData"', () => {
  assert.equal(chartEmptyState([], [{ data: [] }]), 'noData');
  assert.equal(chartEmptyState(undefined, undefined), 'noData');
  assert.equal(chartEmptyState(['a', 'b'], []), 'noData');
  assert.equal(chartEmptyState(['a', 'b'], [{ data: [null, undefined] }, { data: [null, null] }]), 'noData');
  assert.equal(chartEmptyState(['a'], [{ data: [''] }]), 'noData');
});

test('numbers that are all zero are "allZero"', () => {
  assert.equal(chartEmptyState(['a', 'b'], [{ data: [0, 0] }]), 'allZero');
  assert.equal(chartEmptyState(['a', 'b'], [{ data: [0, null] }, { data: ['0', 0] }]), 'allZero');
});

test('any non-zero value, in any series, keeps the chart', () => {
  assert.equal(chartEmptyState(['a', 'b'], [{ data: [0, 0] }, { data: [0, 3] }]), null);
  assert.equal(chartEmptyState(['a'], [{ data: [-2] }]), null);
  // A zero current window beside a real comparison series is still worth drawing.
  assert.equal(chartEmptyState(['a'], [{ data: [0] }, { data: [5], compare: true }]), null);
});

test('series colours come from the palette first and are generated past it', () => {
  const palette = ['#111111', '#222222'];
  assert.equal(chartSeriesColor(1, palette), '#222222');
  assert.match(chartSeriesColor(2, palette), /^hsl\(/);
  assert.notEqual(chartSeriesColor(2, palette, true), chartSeriesColor(2, palette, false));
});
