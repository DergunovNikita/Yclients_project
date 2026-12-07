import assert from 'node:assert/strict';
import test from 'node:test';

import {
  ariaSortValue,
  compareCells,
  nextSort,
  readSort,
  sortRows,
  writeSort,
} from '../src/tableSort.js';

const collator = new Intl.Collator('ru', { sensitivity: 'base', numeric: true });
const columns = {
  id: { value: (row) => row.id },
  name: { value: (row) => row.name },
  rank: { value: (row) => row.rank },
};
const ids = (rows) => rows.map((row) => row.id);

test('numbers compare as numbers, text through the collator with numeric runs and no case', () => {
  assert.ok(compareCells(2, 10, collator) < 0);
  assert.ok(compareCells('Дом 2', 'дом 10', collator) < 0);
  assert.equal(compareCells('abc', 'ABC', collator), 0);
});

test('empty values go last in both directions', () => {
  const rows = [
    { id: 1, name: 'Борис' },
    { id: 2, name: null },
    { id: 3, name: 'Анна' },
    { id: 4, name: '' },
  ];
  assert.deepEqual(ids(sortRows(rows, { key: 'name', dir: 'asc' }, columns, collator)), [3, 1, 2, 4]);
  assert.deepEqual(ids(sortRows(rows, { key: 'name', dir: 'desc' }, columns, collator)), [1, 3, 2, 4]);
});

test('equal values keep id order whichever way the column runs', () => {
  const rows = [{ id: 5, rank: 1 }, { id: 2, rank: 1 }, { id: 9, rank: 0 }, { id: 1, rank: 1 }];
  assert.deepEqual(ids(sortRows(rows, { key: 'rank', dir: 'asc' }, columns, collator)), [9, 1, 2, 5]);
  assert.deepEqual(ids(sortRows(rows, { key: 'rank', dir: 'desc' }, columns, collator)), [1, 2, 5, 9]);
});

test('a tie without an id keeps the input order', () => {
  const rows = [{ name: 'b' }, { name: 'a' }, { name: 'a' }];
  const tagged = rows.map((row, index) => ({ ...row, index }));
  const sorted = sortRows(tagged, { key: 'name', dir: 'asc' }, columns, collator);
  assert.deepEqual(sorted.map((row) => row.index), [1, 2, 0]);
});

test('no sort or an unknown column leaves the order alone and does not touch the input', () => {
  const rows = [{ id: 2 }, { id: 1 }];
  assert.deepEqual(ids(sortRows(rows, null, columns, collator)), [2, 1]);
  assert.deepEqual(ids(sortRows(rows, { key: 'gone', dir: 'asc' }, columns, collator)), [2, 1]);
  sortRows(rows, { key: 'id', dir: 'asc' }, columns, collator);
  assert.deepEqual(ids(rows), [2, 1]);
});

test('a click flips the sorted column and starts another one ascending', () => {
  assert.deepEqual(nextSort(null, 'name'), { key: 'name', dir: 'asc' });
  assert.deepEqual(nextSort({ key: 'name', dir: 'asc' }, 'name'), { key: 'name', dir: 'desc' });
  assert.deepEqual(nextSort({ key: 'name', dir: 'desc' }, 'name'), { key: 'name', dir: 'asc' });
  assert.deepEqual(nextSort({ key: 'name', dir: 'desc' }, 'id'), { key: 'id', dir: 'asc' });
});

test('aria-sort names the direction of the sorted column only', () => {
  const sort = { key: 'name', dir: 'desc' };
  assert.equal(ariaSortValue(sort, 'name'), 'descending');
  assert.equal(ariaSortValue({ key: 'name', dir: 'asc' }, 'name'), 'ascending');
  assert.equal(ariaSortValue(sort, 'id'), 'none');
  assert.equal(ariaSortValue(null, 'id'), 'none');
});

test('the choice is stored and read back; damaged or stale values are ignored', () => {
  const store = new Map();
  const storage = { getItem: (key) => store.get(key) ?? null, setItem: (key, value) => store.set(key, value) };
  assert.equal(readSort(storage, 'k', columns), null);
  writeSort(storage, 'k', { key: 'name', dir: 'desc' });
  assert.deepEqual(readSort(storage, 'k', columns), { key: 'name', dir: 'desc' });
  store.set('k', '{not json');
  assert.equal(readSort(storage, 'k', columns), null);
  store.set('k', JSON.stringify({ key: 'removed', dir: 'asc' }));
  assert.equal(readSort(storage, 'k', columns), null);
  store.set('k', JSON.stringify({ key: 'name', dir: 'sideways' }));
  assert.equal(readSort(storage, 'k', columns), null);
});

test('blocked storage does not break reading or writing', () => {
  const broken = { getItem: () => { throw new Error('blocked'); }, setItem: () => { throw new Error('blocked'); } };
  assert.equal(readSort(broken, 'k', columns), null);
  assert.doesNotThrow(() => writeSort(broken, 'k', { key: 'id', dir: 'asc' }));
  assert.equal(readSort(null, 'k', columns), null);
});
