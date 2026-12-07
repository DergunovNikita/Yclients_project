import assert from 'node:assert/strict';
import test from 'node:test';

import {
  canShowYear,
  initialYear,
  isMonthAllowed,
  monthGrid,
  monthLabel,
  monthNames,
  navigateMonth,
  parseMonthValue,
  shiftYearFocus,
} from '../src/monthPicker.js';

test('the label is the capitalised standalone month and the year, without «г.»', () => {
  assert.equal(monthLabel('2026-11', 'ru'), 'Ноябрь 2026');
  assert.equal(monthLabel('2026-09', 'ru'), 'Сентябрь 2026');
  assert.equal(monthLabel('2026-03', 'en'), 'March 2026');
  assert.equal(monthLabel('2026-03', 'it'), 'Marzo 2026');
  assert.equal(monthLabel('', 'ru'), '');
  assert.equal(monthLabel('2026-13', 'ru'), '');
  assert.equal(monthLabel('garbage', 'ru'), '');
});

test('twelve standalone names, nominative case', () => {
  const names = monthNames('ru');
  assert.equal(names.length, 12);
  assert.equal(names[0], 'Январь');
  assert.equal(names[2], 'Март');
  assert.equal(names[11], 'Декабрь');
});

test('parse accepts only YYYY-MM with a real month', () => {
  assert.deepEqual(parseMonthValue('2026-11'), { year: 2026, month: 11 });
  assert.equal(parseMonthValue('2026-00'), null);
  assert.equal(parseMonthValue('2026-1'), null);
  assert.equal(parseMonthValue(null), null);
});

test('the grid marks the selected and the current month and disables months outside min / max', () => {
  const cells = monthGrid({
    year: 2026, selected: '2026-11', current: '2026-12', min: '2026-03', max: '2026-11', locale: 'ru',
  });
  assert.equal(cells.length, 12);
  assert.deepEqual(cells.filter((cell) => cell.selected).map((cell) => cell.value), ['2026-11']);
  assert.deepEqual(cells.filter((cell) => cell.current).map((cell) => cell.value), ['2026-12']);
  assert.deepEqual(cells.filter((cell) => cell.disabled).map((cell) => cell.month), [1, 2, 12]);
  assert.equal(cells[0].label, 'Январь');
  assert.equal(monthGrid({ year: 2025, selected: '2026-11', locale: 'ru' }).some((cell) => cell.selected), false);
});

test('min and max bound the allowed months inclusively; an empty bound is open', () => {
  assert.equal(isMonthAllowed('2026-03', '2026-03', '2026-05'), true);
  assert.equal(isMonthAllowed('2026-05', '2026-03', '2026-05'), true);
  assert.equal(isMonthAllowed('2026-02', '2026-03', '2026-05'), false);
  assert.equal(isMonthAllowed('2026-06', '2026-03', '2026-05'), false);
  assert.equal(isMonthAllowed('2020-01'), true);
  assert.equal(isMonthAllowed('nope'), false);
});

test('year steps stop where the bounds leave no month to show', () => {
  assert.equal(canShowYear(2026, -1, '2026-03', ''), false);
  assert.equal(canShowYear(2026, 1, '2026-03', ''), true);
  assert.equal(canShowYear(2026, 1, '', '2026-11'), false);
  assert.equal(canShowYear(2026, -1, '', '2026-11'), true);
  assert.equal(canShowYear(2026, 1), true);
});

test('the popover opens on the selected year, else the current one', () => {
  assert.equal(initialYear('2024-05', '2026-12'), 2024);
  assert.equal(initialYear('', '2026-12'), 2026);
});

test('arrows move by a month and by a row, across year ends', () => {
  assert.equal(navigateMonth('2026-11', 'ArrowRight'), '2026-12');
  assert.equal(navigateMonth('2026-12', 'ArrowRight'), '2027-01');
  assert.equal(navigateMonth('2026-01', 'ArrowLeft'), '2025-12');
  assert.equal(navigateMonth('2026-11', 'ArrowUp'), '2026-08');
  assert.equal(navigateMonth('2026-11', 'ArrowDown'), '2027-02');
  assert.equal(navigateMonth('2026-02', 'ArrowUp'), '2025-11');
});

test('PageUp / PageDown change the year, Home / End jump to January / December', () => {
  assert.equal(navigateMonth('2026-11', 'PageUp'), '2025-11');
  assert.equal(navigateMonth('2026-11', 'PageDown'), '2027-11');
  assert.equal(navigateMonth('2026-11', 'Home'), '2026-01');
  assert.equal(navigateMonth('2026-05', 'End'), '2026-12');
});

test('navigation stays inside min / max; Home and End settle on the nearest allowed month', () => {
  const limits = { min: '2026-03', max: '2026-10' };
  assert.equal(navigateMonth('2026-03', 'ArrowLeft', limits), null);
  assert.equal(navigateMonth('2026-10', 'ArrowRight', limits), null);
  assert.equal(navigateMonth('2026-08', 'PageDown', limits), null);
  assert.equal(navigateMonth('2026-05', 'Home', limits), '2026-03');
  assert.equal(navigateMonth('2026-05', 'End', limits), '2026-10');
  assert.equal(navigateMonth('2027-05', 'Home', limits), null);
});

test('keys that are not navigation keys, and values that are not months, move nothing', () => {
  assert.equal(navigateMonth('2026-11', 'Enter'), null);
  assert.equal(navigateMonth('2026-11', 'a'), null);
  assert.equal(navigateMonth('', 'ArrowRight'), null);
});

test('changing the year keeps the month number, clamped into min / max', () => {
  assert.equal(shiftYearFocus('2026-11', 1), '2027-11');
  assert.equal(shiftYearFocus('2026-11', -1, { min: '2025-12' }), '2025-12');
  assert.equal(shiftYearFocus('2026-02', 1, { max: '2027-01' }), '2027-01');
  assert.equal(shiftYearFocus('', 1), null);
});
