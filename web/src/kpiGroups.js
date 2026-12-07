// Pure logic of the «Услуги» tab around KPI groups: select options, filters, diffs and who may edit.
// Kept free of the DOM so the node tests can drive it.
import { changedRows, decideDraftRestore } from './editorDrafts.js';

export const KPI_GROUP_TITLE_MAX = 60;
const INT32_MAX = 2147483647;

export const UNREVIEWED_VALUE = 'unreviewed';
export const NO_GROUP_VALUE = 'none';

// Backend: owner, platform_admin and the API-key session edit groups; branch_admin only reads them.
export const KPI_GROUP_EDIT_ROLES = ['platform_admin', 'owner'];

export function canEditKpiGroups({ role, hasApiKey = false, isDemo = false } = {}) {
  if (isDemo) return false;
  if (!role) return Boolean(hasApiKey);
  return KPI_GROUP_EDIT_ROLES.includes(role);
}

export function sortedGroups(groups = []) {
  return [...groups].sort((a, b) => (a.sort_order - b.sort_order) || (a.id - b.id));
}

export function activeGroups(groups = []) {
  return sortedGroups(groups).filter((group) => group.is_active);
}

// A row may only pick groups of its own tenant; a response without tenant ids (older API) offers all of them.
export function groupsForRow(groups = [], row = {}) {
  const tenant = row.portal_account_id;
  if (tenant === null || tenant === undefined) return groups;
  return groups.filter((group) => group.portal_account_id === null
    || group.portal_account_id === undefined
    || group.portal_account_id === tenant);
}

function groupById(groups, id) {
  return (groups || []).find((group) => group.id === id) || null;
}

// A group counts as extra only while it is active: archiving takes it out of every number.
export function rowCountsAsExtra(row, groups) {
  const group = groupById(groups, row.kpi_group_id);
  return Boolean(row.reviewed !== false && group && group.is_active && group.counts_as_extra);
}

export function selectionValue(row) {
  if (row.reviewed === false) return UNREVIEWED_VALUE;
  return row.kpi_group_id === null || row.kpi_group_id === undefined ? NO_GROUP_VALUE : String(row.kpi_group_id);
}

export function decodeSelection(value) {
  if (value === UNREVIEWED_VALUE) return { kpi_group_id: null, reviewed: false };
  if (value === NO_GROUP_VALUE || value === '' || value === undefined) return { kpi_group_id: null, reviewed: true };
  return { kpi_group_id: Number(value), reviewed: true };
}

/**
 * Options of one row's select. `labels` = { none, unreviewedRow, archived(title) } come from i18n.
 * The unreviewed placeholder exists only for a row still unreviewed and cannot be picked again.
 */
export function kpiGroupOptions(groups, row, labels) {
  const selected = selectionValue(row);
  const options = [];
  if (row.reviewed === false) {
    options.push({ value: UNREVIEWED_VALUE, label: labels.unreviewedRow, disabled: true, selected: true });
  }
  options.push({ value: NO_GROUP_VALUE, label: labels.none, disabled: false, selected: selected === NO_GROUP_VALUE });
  for (const group of sortedGroups(groupsForRow(groups, row))) {
    const value = String(group.id);
    if (group.is_active) {
      options.push({ value, label: group.title, disabled: false, selected: selected === value });
    } else if (selected === value) {
      options.push({ value, label: labels.archived(group.title), disabled: true, selected: true });
    }
  }
  if (selected !== UNREVIEWED_VALUE && selected !== NO_GROUP_VALUE && !options.some((option) => option.selected)) {
    options.push({ value: selected, label: `#${selected}`, disabled: true, selected: true });
  }
  return options;
}

function tenantCount(groups) {
  return new Set(groups.map((group) => group.portal_account_id).filter((id) => id !== null && id !== undefined)).size;
}

// With groups of several tenants in one list (API key / platform admin without a single tenant) equal titles stay apart.
export function groupFilterOptions(groups, labels) {
  const mixed = tenantCount(groups) > 1;
  const named = (group) => (mixed ? `${group.title} · #${group.portal_account_id}` : group.title);
  return [
    { value: '', label: labels.all },
    { value: UNREVIEWED_VALUE, label: labels.unreviewed },
    { value: NO_GROUP_VALUE, label: labels.none },
    { value: 'extra', label: labels.extra },
    ...sortedGroups(groups).map((group) => ({
      value: String(group.id),
      label: group.is_active ? named(group) : labels.archived(named(group)),
    })),
  ];
}

export function rowMatchesGroupFilter(row, groups, filter) {
  if (!filter) return true;
  if (filter === UNREVIEWED_VALUE) return row.reviewed === false;
  if (row.reviewed === false) return false;
  if (filter === NO_GROUP_VALUE) return row.kpi_group_id === null || row.kpi_group_id === undefined;
  if (filter === 'extra') return rowCountsAsExtra(row, groups);
  return String(row.kpi_group_id) === String(filter);
}

// A group the filter points at that disappeared (renamed away, other tenant) falls back to «all».
export function validGroupFilter(filter, groups) {
  if (!filter || [UNREVIEWED_VALUE, NO_GROUP_VALUE, 'extra'].includes(filter)) return filter || '';
  return groupById(groups, Number(filter)) ? filter : '';
}

// ---- Drafts of unsaved input ------------------------------------------------------------------

export const serviceRowKey = (row) => `${row.company_id}:${row.service_id}`;

const serviceSelection = (row) => ({ kpi_group_id: row.kpi_group_id ?? null, reviewed: row.reviewed !== false });

/**
 * Catalogue rows worth drafting: those whose choice differs from the saved one. `previous` is what the server held,
 * so a restore can tell whether someone else changed the row since.
 */
export function serviceDraftRows(currentRows = [], savedRows = []) {
  const saved = new Map(savedRows.map((row) => [serviceRowKey(row), serviceSelection(row)]));
  return changedRows(currentRows
    .filter((row) => saved.has(serviceRowKey(row)))
    .map((row) => {
      const server = saved.get(serviceRowKey(row));
      return { key: serviceRowKey(row), cells: serviceSelection(row), server, previous: server };
    }));
}

/** `{ apply: [{ key, value }], dropped }`: `value` is the select value to put back. */
export function serviceDraftRestore(draftRows = [], savedRows = []) {
  const { apply, dropped } = decideDraftRestore(
    draftRows,
    savedRows.map((row) => ({ key: serviceRowKey(row), previous: serviceSelection(row) })),
  );
  return { apply: apply.map(({ key, cells }) => ({ key, value: selectionValue(cells) })), dropped };
}

/**
 * Group-panel rows worth drafting, as the raw field values typed (`sort_order` is the input's string): the panel has
 * no per-row lock, so the draft is trusted only against a fingerprint of the whole loaded list.
 */
export function kpiGroupsDraftCells(formRows = [], groups = []) {
  const byId = new Map(groups.map((group) => [group.id, group]));
  const cells = {};
  for (const row of formRows) {
    const group = byId.get(row.id);
    if (!group) continue;
    // Spacing alone is not an edit: the dirty check compares normalised titles too.
    if (normalizeGroupTitle(row.title) !== group.title
      || row.counts_as_extra !== Boolean(group.counts_as_extra)
      || row.is_active !== Boolean(group.is_active)
      || row.sort_order !== String(group.sort_order)) {
      cells[row.id] = {
        title: row.title,
        counts_as_extra: row.counts_as_extra,
        is_active: row.is_active,
        sort_order: row.sort_order,
      };
    }
  }
  return cells;
}

// ---- Group panel -----------------------------------------------------------------------------

// Python's str.split() whitespace, which the backend collapses; JS \s differs (U+001C..1F, U+0085 vs U+FEFF).
const PYTHON_WHITESPACE = /[\t\n\v\f\r\u001c-\u001f \u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/g;

// Same as backend `_clean_title`: any whitespace run becomes one space, the ends are trimmed.
export function normalizeGroupTitle(title) {
  return String(title ?? '').replace(PYTHON_WHITESPACE, ' ').trim();
}

// What Python's str.isprintable() rejects once whitespace is collapsed: controls, format chars (zero-width), unassigned.
function hasNonPrintable(value) {
  return /[\p{C}\p{Zl}\p{Zp}]/u.test(value) || /\p{Zs}/u.test(value.replaceAll(' ', ''));
}

/** Returns an i18n key for the first problem, or null. */
export function groupTitleProblem(title) {
  const value = normalizeGroupTitle(title);
  if (!value) return 'dash.kpiGroupTitleRequired';
  if ([...value].length > KPI_GROUP_TITLE_MAX) return 'dash.kpiGroupTitleTooLong';
  if (hasNonPrintable(value)) return 'dash.kpiGroupTitleInvalid';
  return null;
}

export function kpiGroupsProblem(current = {}) {
  for (const group of current.groups || []) {
    const problem = groupTitleProblem(group.title);
    if (problem) return problem;
    if (!Number.isInteger(group.sort_order) || Math.abs(group.sort_order) > INT32_MAX) return 'dash.kpiGroupOrderInvalid';
  }
  return null;
}

const GROUP_FIELDS = ['title', 'counts_as_extra', 'is_active', 'sort_order'];

export function kpiGroupChanges(current = {}, saved = {}) {
  const savedById = new Map((saved.groups || []).map((group) => [group.id, group]));
  const changes = [];
  for (const group of current.groups || []) {
    const previous = savedById.get(group.id);
    if (!previous) continue;
    const change = {};
    for (const field of GROUP_FIELDS) {
      if (group[field] !== previous[field]) change[field] = group[field];
    }
    if (Object.keys(change).length) changes.push({ id: group.id, ...change });
  }
  return { changes };
}

export function kpiGroupControls({ canEdit, loading, dirty, servicesDirty = false, servicesLoading = false }) {
  const locked = Boolean(!canEdit || loading || servicesDirty || servicesLoading);
  return {
    inputsDisabled: locked,
    addDisabled: locked || Boolean(dirty),
    saveDisabled: locked || !dirty,
    resetDisabled: locked || !dirty,
  };
}

const STALE_PLAN_GROUP_DETAIL = /^unknown KPI group \d+ for company \d+$/;

// The page was drawn for a set of groups that no longer exists (archived or reassigned in another tab): the answer
// is to reload what the server holds, not to retry the same request.
export function kpiGroupsStateStale(error) {
  const detail = String(error?.message || '');
  return error?.status === 409
    || (error?.status === 404 && detail === 'KPI group not found')
    || (error?.status === 400 && detail === 'unknown or inactive KPI group for this branch');
}

// The plan editor posts a percent for every group it drew; one archived meanwhile is rejected with its id.
export function planSettingsGroupGone(error) {
  return error?.status === 400 && STALE_PLAN_GROUP_DETAIL.test(String(error?.message || ''));
}

// Backend answers in English; the ones a person can trigger get a localized key.
export function kpiGroupErrorKey(error) {
  const detail = String(error?.message || '');
  if (error?.status === 409 || (error?.status === 404 && detail === 'KPI group not found')) {
    return 'dash.kpiGroupsConflict';
  }
  if (error?.status === 400 && detail === 'an active group with this title already exists') {
    return 'dash.kpiGroupTitleDuplicate';
  }
  if (error?.status === 400 && detail === 'unknown or inactive KPI group for this branch') {
    return 'dash.kpiGroupServiceRejected';
  }
  return null;
}
