// Sortable table headers. Two layers: pure comparison (`compareCells`, `sortRows`, `nextSort`, `readSort`, `writeSort`),
// importable by node tests, and `mountSortHeaders`, which wires `<th data-sort="key">` cells to it.
// A page gives each column a `value(row)`; a value of null, undefined or '' is "empty" and sorts last in both
// directions, numbers compare as numbers, anything else through the collator the page passes in.
import { safeLocalStorage } from './storage.js';

const DIRECTIONS = ['asc', 'desc'];

const isEmpty = (value) => value === null || value === undefined || value === '' || Number.isNaN(value);

/** Order of two cell values in ascending direction; empty values are the caller's business (see `sortRows`). */
export function compareCells(a, b, collator) {
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  return collator.compare(String(a), String(b));
}

/**
 * Rows ordered by `sort = {key, dir}` (a new array). Empty values go last whichever way the column runs; ties keep the
 * order `tie(row)` gives (ids by default), so a re-render never shuffles equal rows. No sort or an unknown key: input order.
 */
export function sortRows(rows, sort, columns, collator, tie = (row) => row.id) {
  const column = sort && columns[sort.key];
  if (!column) return [...rows];
  const sign = sort.dir === 'desc' ? -1 : 1;
  const keyed = rows.map((row, index) => ({ row, index, value: column.value(row) }));
  keyed.sort((left, right) => {
    const leftEmpty = isEmpty(left.value);
    const rightEmpty = isEmpty(right.value);
    if (leftEmpty || rightEmpty) {
      if (leftEmpty && rightEmpty) return compareTie(left, right, tie, collator);
      return leftEmpty ? 1 : -1;
    }
    const order = compareCells(left.value, right.value, collator) * sign;
    return order || compareTie(left, right, tie, collator);
  });
  return keyed.map((item) => item.row);
}

function compareTie(left, right, tie, collator) {
  const a = tie(left.row);
  const b = tie(right.row);
  if (isEmpty(a) || isEmpty(b)) return left.index - right.index;
  return compareCells(a, b, collator) || left.index - right.index;
}

/**
 * The click on a header: another column starts in `firstDir`, the sorted one flips. A `resettable` table has a third
 * step: after the flip the sort is taken off (null).
 */
export function nextSort(current, key, { firstDir = 'asc', resettable = false } = {}) {
  if (current?.key !== key) return { key, dir: firstDir };
  if (resettable && current.dir !== firstDir) return null;
  return { key, dir: current.dir === 'asc' ? 'desc' : 'asc' };
}

export function ariaSortValue(current, key) {
  if (current?.key !== key) return 'none';
  return current.dir === 'desc' ? 'descending' : 'ascending';
}

/** A stored sort, or null when it is missing, damaged or names a column the table no longer has. */
export function readSort(storage, storageKey, columns) {
  try {
    const parsed = JSON.parse(storage?.getItem(storageKey) ?? 'null');
    if (parsed && columns[parsed.key] && DIRECTIONS.includes(parsed.dir)) return { key: parsed.key, dir: parsed.dir };
  } catch {
    // Blocked storage or a damaged value: the table just starts unsorted.
  }
  return null;
}

/** Stores the choice; a sort that was taken off (null) removes the key. */
export function writeSort(storage, storageKey, sort) {
  try {
    if (sort) storage?.setItem(storageKey, JSON.stringify(sort));
    else storage?.removeItem(storageKey);
  } catch {
    // The choice then lives until the page is closed.
  }
}

/**
 * Turns every `th[data-sort]` of `table` into a button with `aria-sort` and an arrow (tableSort.css), keeps the choice
 * in localStorage under `storageKey` and calls `onChange` after a click. A column may name its `firstDir`;
 * `resettable` adds the third click that takes the sort off.
 * @returns {{apply: (rows: object[]) => object[], current: () => ({key: string, dir: string} | null)}}
 */
export function mountSortHeaders(table, {
  storageKey, columns, collator, onChange, tie, resettable = false, storage = safeLocalStorage(),
}) {
  let sort = readSort(storage, storageKey, columns);
  const headers = [...table.querySelectorAll('th[data-sort]')];

  function paint() {
    headers.forEach((th) => th.setAttribute('aria-sort', ariaSortValue(sort, th.dataset.sort)));
  }

  headers.forEach((th) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'sort-button';
    button.append(...th.childNodes);
    th.append(button);
    button.addEventListener('click', () => {
      sort = nextSort(sort, th.dataset.sort, { firstDir: columns[th.dataset.sort]?.firstDir, resettable });
      writeSort(storage, storageKey, sort);
      paint();
      onChange();
    });
  });
  paint();

  return {
    apply: (rows) => sortRows(rows, sort, columns, collator, tie),
    current: () => sort,
  };
}
