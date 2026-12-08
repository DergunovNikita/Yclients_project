import test from 'node:test';
import assert from 'node:assert/strict';

import {
  FAVORITES_KEY,
  REPORT_DATA_CACHE_LIMIT,
  getFavorites,
  migrateStoredFavorites,
  rememberReportData,
  reportIdFromLocation,
  reportMatches,
  reportPath,
  saveFavorites,
  uniqueSorted,
} from '../src/reports/catalogModel.js';
import { MemoryStorage } from './helpers/memory-storage.mjs';

const REPORTS = [
  {
    id: 'finance_overview',
    title: 'Финансовый обзор',
    description: 'Выручка и средний чек',
    group: 'finance',
    roles: ['owner', 'manager'],
    themes: ['деньги'],
    aliases: ['revenue_dynamics'],
  },
  { id: 'peak_load', title: 'Пиковая нагрузка', description: 'Часы и дни', group: 'operations' },
];

const NO_FILTERS = { search: '', group: '', role: '', theme: '', favoritesOnly: false };

function matching(filters, favorites = new Set()) {
  return REPORTS.filter((report) => reportMatches(report, { ...NO_FILTERS, ...filters }, favorites)).map((r) => r.id);
}

test('reportMatches: without filters every report is listed', () => {
  assert.deepEqual(matching({}), ['finance_overview', 'peak_load']);
});

test('reportMatches: search looks at title, description, id and aliases, ignoring case and outer spaces', () => {
  assert.deepEqual(matching({ search: '  ФИНАНСОВЫЙ ' }), ['finance_overview']);
  assert.deepEqual(matching({ search: 'средний чек' }), ['finance_overview']);
  assert.deepEqual(matching({ search: 'peak_' }), ['peak_load']);
  // A retired id still finds its report, so an old bookmark's name is searchable.
  assert.deepEqual(matching({ search: 'revenue_dynamics' }), ['finance_overview']);
  assert.deepEqual(matching({ search: 'нет такого' }), []);
});

test('reportMatches: group, role and theme narrow the list; a report without roles or themes never matches them', () => {
  assert.deepEqual(matching({ group: 'operations' }), ['peak_load']);
  assert.deepEqual(matching({ role: 'owner' }), ['finance_overview']);
  assert.deepEqual(matching({ theme: 'деньги' }), ['finance_overview']);
  assert.deepEqual(matching({ role: 'barber' }), []);
});

test('reportMatches: the filters add up', () => {
  assert.deepEqual(matching({ group: 'finance', role: 'owner', theme: 'деньги', search: 'выручка' }), ['finance_overview']);
  assert.deepEqual(matching({ group: 'finance', role: 'owner', theme: 'деньги', search: 'часы' }), []);
});

test('reportMatches: favorites only keeps pinned reports', () => {
  assert.deepEqual(matching({ favoritesOnly: true }, new Set(['peak_load'])), ['peak_load']);
  assert.deepEqual(matching({ favoritesOnly: true }, new Set()), []);
  // Without the flag a pin changes nothing.
  assert.deepEqual(matching({}, new Set(['peak_load'])), ['finance_overview', 'peak_load']);
});

test('rememberReportData: re-reading a key makes it the freshest, and the oldest copy goes past the limit', () => {
  const cache = new Map();
  for (let index = 0; index < REPORT_DATA_CACHE_LIMIT; index += 1) rememberReportData(cache, `k${index}`, index);
  assert.equal(cache.size, REPORT_DATA_CACHE_LIMIT);

  // k0 is touched again: it must survive the next insertion that overflows the cache.
  rememberReportData(cache, 'k0', 'again');
  assert.equal(cache.size, REPORT_DATA_CACHE_LIMIT);
  rememberReportData(cache, 'fresh', 'x');
  assert.equal(cache.size, REPORT_DATA_CACHE_LIMIT);
  assert.equal(cache.get('k0'), 'again');
  assert.equal(cache.has('k1'), false);
  assert.equal(cache.has('fresh'), true);
});

test('rememberReportData: replacing an existing key does not grow the cache', () => {
  const cache = new Map([['a', 1]]);
  rememberReportData(cache, 'a', 2);
  assert.deepEqual([...cache], [['a', 2]]);
});

test('reportPath: the catalog, a report, an encoded id and a query with or without the question mark', () => {
  assert.equal(reportPath(), '/reports');
  assert.equal(reportPath('', 'a=1'), '/reports?a=1');
  assert.equal(reportPath('peak_load'), '/reports/peak_load');
  assert.equal(reportPath('peak_load', 'a=1'), '/reports/peak_load?a=1');
  assert.equal(reportPath('peak_load', '?a=1'), '/reports/peak_load?a=1');
  assert.equal(reportPath('a b/c'), '/reports/a%20b%2Fc');
});

test('reportIdFromLocation: path id, trailing slashes, extra segments and addresses outside /reports', () => {
  const at = (pathname, search = '') => reportIdFromLocation({ pathname, search });
  assert.equal(at('/reports'), '');
  assert.equal(at('/reports/'), '');
  assert.equal(at('/reports/peak_load'), 'peak_load');
  assert.equal(at('/reports/peak_load/'), 'peak_load');
  assert.equal(at('/reports/peak_load/extra'), 'peak_load');
  assert.equal(at('/reports/a%20b%2Fc'), 'a b/c');
  assert.equal(at('/reportsX/peak_load'), '');
  assert.equal(at('/'), '');
});

test('reportIdFromLocation: a legacy ?report= link wins over the path, a stray percent does not crash', () => {
  assert.equal(reportIdFromLocation({ pathname: '/reports', search: '?report=peak_load' }), 'peak_load');
  assert.equal(reportIdFromLocation({ pathname: '/reports/finance_overview', search: '?report=peak_load' }), 'peak_load');
  assert.equal(reportIdFromLocation({ pathname: '/reports/100%', search: '' }), '100%');
});

test('uniqueSorted: drops empties and duplicates and sorts by the Russian locale', () => {
  assert.deepEqual(uniqueSorted(['б', '', 'а', null, 'б', undefined, 'в']), ['а', 'б', 'в']);
  // Plain code-point order would put "ё" after "я"; the locale keeps it next to "е".
  assert.deepEqual(uniqueSorted(['я', 'ё', 'е']), ['е', 'ё', 'я']);
  assert.deepEqual(uniqueSorted([]), []);
});

test('favorites: stored as a JSON list under one key, read back as a set', () => {
  const storage = new MemoryStorage();
  assert.deepEqual([...getFavorites(storage)], []);
  saveFavorites(new Set(['a', 'b']), storage);
  assert.equal(storage.getItem(FAVORITES_KEY), '["a","b"]');
  // The key is a contract with what browsers already hold: renaming it would silently drop every pinned report.
  assert.equal(FAVORITES_KEY, 'yclients_reports_favorites');
  assert.deepEqual([...getFavorites(storage)], ['a', 'b']);
});

test('favorites: a browser that throws on touching localStorage reads as no favourites and never breaks the catalog', () => {
  // Catches the default storage argument reading the global outside the try: the catalog render would then throw.
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    get() {
      throw new DOMException('site data is blocked', 'SecurityError');
    },
  });
  try {
    assert.deepEqual([...getFavorites()], []);
    assert.doesNotThrow(() => saveFavorites(new Set(['peak_load'])));
    assert.doesNotThrow(() => migrateStoredFavorites(REPORTS));
  } finally {
    if (original) Object.defineProperty(globalThis, 'localStorage', original);
    else delete globalThis.localStorage;
  }
});

test('favorites: broken JSON reads as no favourites, a failing storage does not throw', () => {
  const storage = new MemoryStorage();
  storage.setItem(FAVORITES_KEY, '{not json');
  assert.deepEqual([...getFavorites(storage)], []);

  const full = {
    getItem() { throw new Error('denied'); },
    setItem() { throw new Error('quota'); },
  };
  assert.deepEqual([...getFavorites(full)], []);
  assert.doesNotThrow(() => saveFavorites(new Set(['a']), full));
});

test('migrateStoredFavorites: a retired id follows its alias and the list is rewritten once', () => {
  const storage = new MemoryStorage();
  saveFavorites(new Set(['revenue_dynamics', 'peak_load']), storage);

  migrateStoredFavorites(REPORTS, storage);
  assert.deepEqual([...getFavorites(storage)], ['finance_overview', 'peak_load']);
});

test('migrateStoredFavorites: an up-to-date list is not written back, an unknown id is kept', () => {
  const storage = new MemoryStorage();
  saveFavorites(new Set(['peak_load', 'hidden_for_this_login']), storage);
  let writes = 0;
  const original = storage.setItem.bind(storage);
  storage.setItem = (key, value) => { writes += 1; original(key, value); };

  migrateStoredFavorites(REPORTS, storage);
  assert.equal(writes, 0);
  assert.deepEqual([...getFavorites(storage)], ['peak_load', 'hidden_for_this_login']);
});
