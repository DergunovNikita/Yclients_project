import assert from 'node:assert/strict';
import test from 'node:test';

import { filterPeriod, inputDateValue, overviewPresetRange, previousMonthValue } from '../src/period.js';

const at = (value) => new Date(`${value}T00:00:00`);
const range = (preset, today) => {
  const { start, end } = overviewPresetRange(preset, at(today));
  return { start: inputDateValue(start), end: inputDateValue(end) };
};

test('every preset ends today', () => {
  for (const preset of ['today', 'week', 'month', 'quarter', 'year']) {
    assert.equal(range(preset, '2026-12-09').end, '2026-12-09', preset);
  }
});

test('the week opens on the Monday of the running week, a Sunday still belonging to the week before', () => {
  assert.equal(range('week', '2026-12-09').start, '2026-12-07');
  assert.equal(range('week', '2026-12-08').start, '2026-12-07');
  assert.equal(range('week', '2026-12-07').start, '2026-12-07');
  // getDay() is 0 on Sunday: reading it as the first day of the week would open the window on the Monday after.
  assert.equal(range('week', '2026-12-06').start, '2026-11-30');
});

test('the month opens on the 1st, the quarter on the first day of its first month', () => {
  assert.equal(range('month', '2026-12-09').start, '2026-12-01');
  assert.equal(range('quarter', '2026-11-15').start, '2026-10-01');
  assert.equal(range('quarter', '2026-01-05').start, '2026-01-01');
  assert.equal(range('quarter', '2026-04-01').start, '2026-04-01');
  assert.equal(range('quarter', '2026-06-30').start, '2026-04-01');
});

test('the year opens on 1 January', () => {
  assert.equal(range('year', '2026-12-09').start, '2026-01-01');
  assert.equal(range('year', '2027-01-01').start, '2027-01-01');
});

test('today and an unknown preset are a window of one day', () => {
  assert.deepEqual(range('today', '2026-12-09'), { start: '2026-12-09', end: '2026-12-09' });
  assert.deepEqual(range('fortnight', '2026-12-09'), { start: '2026-12-09', end: '2026-12-09' });
});

test('building a window leaves the day it was given untouched', () => {
  const today = at('2026-12-09');
  overviewPresetRange('quarter', today);
  assert.equal(inputDateValue(today), '2026-12-09');
});

test('the previous month crosses the year and defaults to the month before today', () => {
  assert.equal(previousMonthValue('2026-01'), '2025-12');
  assert.equal(previousMonthValue('2026-03'), '2026-02');
  assert.equal(previousMonthValue('2026-12'), '2026-11');
  assert.equal(previousMonthValue('', at('2026-12-09')), '2026-11');
  assert.equal(previousMonthValue(undefined, at('2027-01-15')), '2026-12');
});

const field = (value) => ({ value });

test('a filter with start and end reads them as typed, even when they are blank', () => {
  assert.deepEqual(
    filterPeriod({ start: field('2026-03-01'), end: field('2026-03-31') }),
    { start: '2026-03-01', end: '2026-03-31' },
  );
  assert.deepEqual(filterPeriod({ start: field(''), end: field('') }), { start: '', end: '' });
});

test('start and end win over the month picker of the same filter', () => {
  const filter = { start: field('2026-03-05'), end: field('2026-03-09'), month: field('2026-01') };
  assert.deepEqual(filterPeriod(filter), { start: '2026-03-05', end: '2026-03-09' });
});

test('a day filter is a window of that one day', () => {
  assert.deepEqual(filterPeriod({ day: field('2026-03-05') }), { start: '2026-03-05', end: '2026-03-05' });
});

test('a month filter is the whole month, the running one cut at today, a half-typed one empty', () => {
  assert.deepEqual(filterPeriod({ month: field('2026-02') }, at('2026-12-09')), { start: '2026-02-01', end: '2026-02-28' });
  assert.deepEqual(filterPeriod({ month: field('2026-12') }, at('2026-12-09')), { start: '2026-12-01', end: '2026-12-09' });
  assert.deepEqual(filterPeriod({ month: field('') }), { start: '', end: '' });
  assert.deepEqual(filterPeriod({ month: field('2026-1') }), { start: '', end: '' });
  assert.deepEqual(filterPeriod({}), { start: '', end: '' });
});
