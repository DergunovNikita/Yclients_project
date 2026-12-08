import assert from 'node:assert/strict';
import test from 'node:test';

import { createTrailingTimer, insideHorizontalScroller, periodStepForKey, shiftPeriod, stepUnit } from '../src/period.js';

const at = (value) => new Date(`${value}T00:00:00`);
// 2026-12-09 is a Wednesday.
const TODAY = at('2026-12-09');
const shift = (start, end, preset, step, today = TODAY) => shiftPeriod({ start, end, preset }, step, today);

test('today moves one day and never into the future', () => {
  assert.deepEqual(shift('2026-12-09', '2026-12-09', 'today', -1), { start: '2026-12-08', end: '2026-12-08' });
  assert.equal(shift('2026-12-09', '2026-12-09', 'today', 1), null);
  assert.deepEqual(shift('2026-12-08', '2026-12-08', 'today', 1), { start: '2026-12-09', end: '2026-12-09' });
  assert.deepEqual(shift('2026-12-01', '2026-12-01', 'today', -1), { start: '2026-11-30', end: '2026-11-30' });
});

test('week steps over Monday-Sunday weeks, across month and year ends', () => {
  // Current week (Mon 7th .. today) -> previous full week.
  assert.deepEqual(shift('2026-12-07', '2026-12-09', 'week', -1), { start: '2026-11-30', end: '2026-12-06' });
  assert.equal(shift('2026-12-07', '2026-12-09', 'week', 1), null);
  assert.deepEqual(shift('2026-11-30', '2026-12-06', 'week', 1), { start: '2026-12-07', end: '2026-12-09' });
  assert.deepEqual(shift('2026-11-23', '2026-11-29', 'week', 1), { start: '2026-11-30', end: '2026-12-06' });
  // Year end: the week of Mon 29 Dec 2025 .. Sun 4 Jan 2026.
  const newYear = at('2026-01-20');
  assert.deepEqual(shift('2026-01-05', '2026-01-11', 'week', -1, newYear), { start: '2025-12-29', end: '2026-01-04' });
  assert.deepEqual(shift('2025-12-22', '2025-12-28', 'week', 1, newYear), { start: '2025-12-29', end: '2026-01-04' });
});

test('week anchored on a Sunday start still lands on Monday-Sunday weeks', () => {
  assert.deepEqual(shift('2026-12-06', '2026-12-06', 'week', -1), { start: '2026-11-23', end: '2026-11-29' });
});

test('month steps by whole months; the running one is cut at today', () => {
  assert.deepEqual(shift('2026-12-01', '2026-12-09', 'month', -1), { start: '2026-11-01', end: '2026-11-30' });
  assert.equal(shift('2026-12-01', '2026-12-09', 'month', 1), null);
  assert.deepEqual(shift('2026-11-01', '2026-11-30', 'month', 1), { start: '2026-12-01', end: '2026-12-09' });
  assert.deepEqual(shift('2026-03-01', '2026-03-31', 'month', -1), { start: '2026-02-01', end: '2026-02-28' });
  assert.deepEqual(shift('2026-03-01', '2026-03-31', 'month', 1), { start: '2026-04-01', end: '2026-04-30' });
  assert.deepEqual(shift('2026-01-01', '2026-01-31', 'month', -1), { start: '2025-12-01', end: '2025-12-31' });
});

test('month stepping handles leap years and a 31st today', () => {
  const leap = at('2028-03-31');
  assert.deepEqual(shift('2028-03-01', '2028-03-31', 'month', -1, leap), { start: '2028-02-01', end: '2028-02-29' });
  assert.deepEqual(shift('2028-01-01', '2028-01-31', 'month', 1, leap), { start: '2028-02-01', end: '2028-02-29' });
  // Stepping forward from a 31-day month into a shorter one never overflows into the next.
  assert.deepEqual(shift('2027-01-01', '2027-01-31', 'month', 1, at('2027-12-31')), { start: '2027-02-01', end: '2027-02-28' });
  assert.deepEqual(shift('2026-12-01', '2026-12-09', 'month', -1, at('2026-12-31')), { start: '2026-11-01', end: '2026-11-30' });
});

test('quarter and year steps cover whole units, the current one cut at today', () => {
  assert.deepEqual(shift('2026-10-01', '2026-12-09', 'quarter', -1), { start: '2026-07-01', end: '2026-09-30' });
  assert.equal(shift('2026-10-01', '2026-12-09', 'quarter', 1), null);
  assert.deepEqual(shift('2026-07-01', '2026-09-30', 'quarter', 1), { start: '2026-10-01', end: '2026-12-09' });
  assert.deepEqual(shift('2026-01-01', '2026-03-31', 'quarter', -1), { start: '2025-10-01', end: '2025-12-31' });
  assert.deepEqual(shift('2026-01-01', '2026-12-09', 'year', -1), { start: '2025-01-01', end: '2025-12-31' });
  assert.equal(shift('2026-01-01', '2026-12-09', 'year', 1), null);
  assert.deepEqual(shift('2025-01-01', '2025-12-31', 'year', 1), { start: '2026-01-01', end: '2026-12-09' });
});

test('a custom window moves by its own length and the end is clamped to today', () => {
  assert.deepEqual(shift('2026-11-10', '2026-11-19', '', -1), { start: '2026-10-31', end: '2026-11-09' });
  assert.deepEqual(shift('2026-11-10', '2026-11-19', '', 1), { start: '2026-11-20', end: '2026-11-29' });
  assert.deepEqual(shift('2026-11-30', '2026-12-05', '', 1), { start: '2026-12-06', end: '2026-12-09' });
  assert.equal(shift('2026-12-03', '2026-12-09', '', 1), null);
  assert.equal(shift('2026-12-09', '2026-12-09', '', 1), null);
  assert.deepEqual(shift('2026-12-09', '2026-12-09', '', -1), { start: '2026-12-08', end: '2026-12-08' });
  // An unknown preset is a custom window.
  assert.deepEqual(shift('2026-11-10', '2026-11-19', 'bogus', -1), { start: '2026-10-31', end: '2026-11-09' });
});

test('the supported calendar is never left', () => {
  assert.equal(shift('2000-01-01', '2000-01-01', 'today', -1), null);
  assert.equal(shift('2000-01-01', '2000-01-31', 'month', -1), null);
  assert.equal(shift('2000-01-03', '2000-01-09', 'week', -1), null);
  assert.equal(shift('2000-01-01', '2000-12-31', 'year', -1), null);
  assert.equal(shift('2000-01-05', '2000-01-10', '', -1), null);
  assert.deepEqual(shift('2000-02-01', '2000-02-29', 'month', -1), { start: '2000-01-01', end: '2000-01-31' });
  const late = at('2099-12-31');
  assert.equal(shift('2099-12-31', '2099-12-31', 'today', 1, late), null);
  assert.equal(shift('2099-12-01', '2099-12-31', 'month', 1, late), null);
  assert.deepEqual(shift('2099-11-01', '2099-11-30', 'month', 1, late), { start: '2099-12-01', end: '2099-12-31' });
});

test('invalid input has no step', () => {
  assert.equal(shift('', '', 'month', -1), null);
  assert.equal(shift('2026-12-01', '', 'month', -1), null);
  assert.equal(shift('2026-12-10', '2026-12-01', '', -1), null);
  assert.equal(shift('2026-02-30', '2026-03-01', '', -1), null);
  assert.equal(shift('not-a-date', '2026-03-01', '', -1), null);
  assert.equal(shift('2026-12-01', '2026-12-09', 'month', 0), null);
  assert.equal(shift('1999-12-01', '2026-12-09', '', -1), null);
  assert.equal(shift('2026-12-01', '2100-01-01', '', -1), null);
});

test('the step unit is the preset, else a picked month, else none', () => {
  assert.equal(stepUnit('week', '2026-11'), 'week');
  assert.equal(stepUnit('', '2026-11'), 'month');
  assert.equal(stepUnit('', ''), '');
  assert.deepEqual(shift('2026-11-01', '2026-11-30', stepUnit('', '2026-11'), -1), { start: '2026-10-01', end: '2026-10-31' });
  assert.deepEqual(shift('2026-11-03', '2026-11-12', stepUnit('', ''), -1), { start: '2026-10-24', end: '2026-11-02' });
});

test('a trailing timer runs once after the last call and can be cancelled', async () => {
  let runs = 0;
  const timer = createTrailingTimer(() => { runs += 1; }, 20);
  timer.schedule(); timer.schedule(); timer.schedule();
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(runs, 1);
  timer.schedule(); timer.cancel();
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(runs, 1);
});

test('a node inside a horizontally scrolling box is detected, a box that fits is not', () => {
  const node = (props, parent = null) => ({ nodeType: 1, parentElement: parent, scrollWidth: 100, clientWidth: 100, overflowX: 'visible', ...props });
  const styleOf = (el) => ({ overflowX: el.overflowX });
  const body = node({});
  const wide = node({ overflowX: 'auto', scrollWidth: 900 }, body);
  const fits = node({ overflowX: 'auto' }, body);
  const hiddenOverflow = node({ overflowX: 'hidden', scrollWidth: 900 }, body);
  assert.equal(insideHorizontalScroller(node({}, wide), styleOf), true);
  assert.equal(insideHorizontalScroller(node({}, fits), styleOf), false);
  assert.equal(insideHorizontalScroller(node({}, hiddenOverflow), styleOf), false);
  assert.equal(insideHorizontalScroller(null, styleOf), false);
});

const press = (over = {}) => ({
  key: 'ArrowLeft',
  ctrlKey: false,
  metaKey: false,
  altKey: false,
  shiftKey: false,
  defaultPrevented: false,
  isComposing: false,
  repeat: false,
  ...over,
});
const FREE = { inEditable: false, inMonthPicker: false, modalOpen: false, columnMenuOpen: false, inScroller: false };

test('the arrows step the period back and forward', () => {
  assert.equal(periodStepForKey(press({ key: 'ArrowLeft' }), FREE), -1);
  assert.equal(periodStepForKey(press({ key: 'ArrowRight' }), FREE), 1);
});

test('any other key leaves the page alone', () => {
  for (const key of ['ArrowUp', 'ArrowDown', 'a', 'Enter', 'Home']) {
    assert.equal(periodStepForKey(press({ key }), FREE), null, key);
  }
});

test('a chord, a held key, composition or a handled event is not a step', () => {
  for (const over of [
    { ctrlKey: true },
    { metaKey: true },
    { altKey: true },
    { shiftKey: true },
    { repeat: true },
    { isComposing: true },
    { defaultPrevented: true },
  ]) {
    assert.equal(periodStepForKey(press(over), FREE), null, JSON.stringify(over));
  }
});

test('the arrows belong to a field, the month picker, a dialog, the column menu or a scrolling box when focus is there', () => {
  for (const state of ['inEditable', 'inMonthPicker', 'modalOpen', 'columnMenuOpen', 'inScroller']) {
    assert.equal(periodStepForKey(press({ key: 'ArrowRight' }), { ...FREE, [state]: true }), null, state);
  }
});
