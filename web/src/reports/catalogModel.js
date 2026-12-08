import { escapeHtml } from '../html.js';
import { safeLocalStorage } from '../storage.js';
import { decodePathSegment, migrateFavorites } from './routing.js';

// A copy is shown while the same report reloads, so only the latest few are worth the memory.
export const REPORT_DATA_CACHE_LIMIT = 20;

export function rememberReportData(cache, cacheKey, data) {
  cache.delete(cacheKey);
  cache.set(cacheKey, data);
  if (cache.size > REPORT_DATA_CACHE_LIMIT) cache.delete(cache.keys().next().value);
}

export const FAVORITES_KEY = 'yclients_reports_favorites';

// `storage` is a parameter so the catalog can be exercised without a browser. The default goes through `safeLocalStorage`:
// merely reading `localStorage` throws when the browser blocks site data, and that must read as "no favourites".
export function getFavorites(storage = safeLocalStorage()) {
  try {
    return new Set(JSON.parse(storage.getItem(FAVORITES_KEY) || '[]'));
  } catch {
    return new Set();
  }
}

export function saveFavorites(favorites, storage = safeLocalStorage()) {
  try {
    storage.setItem(FAVORITES_KEY, JSON.stringify([...favorites]));
  } catch {
    // Storage is a convenience: private mode or a full quota must not break the catalog.
  }
}

// Retired ids follow their alias, so a favourite pinned before the catalog was merged keeps its star.
export function migrateStoredFavorites(reports, storage = safeLocalStorage()) {
  const { favorites, changed } = migrateFavorites([...getFavorites(storage)], reports);
  if (changed) saveFavorites(new Set(favorites), storage);
}

export function uniqueSorted(values) {
  return [...new Set(values.filter(Boolean))].sort((a, b) => a.localeCompare(b, 'ru'));
}

// `selected` is one value or, for a multiple select, the list of them.
export function optionHtml(value, label, selected, name = null, key = null) {
  const nameAttr = name === null ? '' : ` data-name="${escapeHtml(name)}"`;
  const keyAttr = key === null ? '' : ` data-key="${escapeHtml(key)}"`;
  const isSelected = [].concat(selected).map(String).includes(String(value));
  return `<option value="${escapeHtml(value)}"${nameAttr}${keyAttr}${isSelected ? ' selected' : ''}>${escapeHtml(label)}</option>`;
}

export function reportMatches(report, filters, favorites) {
  const q = filters.search.trim().toLowerCase();
  if (q) {
    const hay = `${report.title} ${report.description} ${report.id} ${(report.aliases || []).join(' ')}`.toLowerCase();
    if (!hay.includes(q)) return false;
  }
  if (filters.group && report.group !== filters.group) return false;
  if (filters.role && !(report.roles || []).includes(filters.role)) return false;
  if (filters.theme && !(report.themes || []).includes(filters.theme)) return false;
  if (filters.favoritesOnly && !favorites.has(report.id)) return false;
  return true;
}

export function reportPath(reportId = '', search = '') {
  const query = search ? (search.startsWith('?') ? search : `?${search}`) : '';
  return reportId ? `/reports/${encodeURIComponent(reportId)}${query}` : `/reports${query}`;
}

export function reportIdFromLocation(location = window.location) {
  // Links before 2026-06-11 were `/reports?report=<id>`; bookmarks and mailed links still carry them.
  const legacyReportId = new URLSearchParams(location.search).get('report');
  if (legacyReportId) return legacyReportId;
  const path = location.pathname.replace(/\/+$/, '');
  if (path === '/reports') return '';
  if (!path.startsWith('/reports/')) return '';
  return decodePathSegment(path.slice('/reports/'.length).split('/')[0] || '');
}
