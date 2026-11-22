// Request items for the reviews / additional-OPZ editors. Pure functions only — the page owns
// the DOM, this owns what a typed cell means and what it is compared against.
import { parseIdList } from './multiSelect.js';

export function manualFactRowKey(companyId, staffId) {
  return `${companyId}:${staffId}`;
}

// Value for a number cell: an empty one stays empty, so it is not read back as a typed zero.
export function formatInputNumber(value) {
  if (value === null || value === undefined || value === '') return '';
  const number = Number(value);
  if (Number.isNaN(number)) return '';
  return String(number);
}

export function storedValue(row) {
  return row.value === null || row.value === undefined ? null : Number(row.value);
}

// What a typed count means: a non-negative number, empty for "nothing entered". Money cells bring their own parser.
export function parseCountInput(raw) {
  const text = String(raw ?? '').trim().replace(',', '.');
  if (text === '') return { value: null };
  const value = Number(text);
  return Number.isFinite(value) && value >= 0 ? { value } : { error: 'invalid' };
}

/**
 * Items for every rendered row of the editor.
 *
 * `previous_value` is the value the last response carried, not what the cell held when it was
 * drawn: it is what the server compares against to notice that someone else saved in between.
 * An empty cell is `null` ("nothing entered"), never `0`. `parse` turns a typed string into `{ value }` or
 * `{ error }`. Returns `{ items }`, or `{ error, row }` for the first cell it refuses.
 */
export function buildManualFactItems(rows, rawByKey, parse = parseCountInput) {
  const items = [];
  for (const row of rows) {
    const raw = rawByKey.get(manualFactRowKey(row.company_id, row.staff_id));
    if (raw === undefined) continue;
    const parsed = parse(raw);
    if (parsed.error) return { error: parsed.error, row };
    items.push({
      company_id: Number(row.company_id),
      staff_id: Number(row.staff_id),
      value: parsed.value,
      previous_value: storedValue(row),
    });
  }
  return { items };
}

/** `'1,2'` (a loaded scope) as the number array a request body carries; `null` when nothing is chosen. */
export function numericIds(list) {
  const ids = parseIdList(list).map(Number);
  return ids.length ? ids : null;
}

/**
 * The day / branches / staff a save is addressed to: the ones the rows were loaded for (`null`: all). The
 * pickers may already show another day (reload in flight or failed), and `previous_value`
 * only means anything against the day it came from.
 */
export function manualFactSaveScope(loadedFilters, liveFilters) {
  const filters = loadedFilters || liveFilters;
  return {
    day: filters.day,
    company_ids: numericIds(filters.branch),
    staff_ids: numericIds(filters.staff),
  };
}
