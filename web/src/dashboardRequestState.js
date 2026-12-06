import { tableHasRows } from './reports/ranking.js';
import { idListParam, parseIdList, selectedValues } from './multiSelect.js';
import { levelRequestParam } from './staffLevels.js';
import { rowMatchesGroupFilter } from './kpiGroups.js';

export function apiStatusForHttpStatus(status) {
  if (status === 401) return 'auth_required';
  if (status === 403) return 'forbidden';
  if (status === 408 || status === 504) return 'timeout';
  if (status >= 500) return 'server_error';
  return 'error';
}

function payloadErrorMessage(payload, fallback) {
  const detail = payload?.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  if (typeof payload?.message === 'string') return payload.message;
  return fallback;
}

// The bare phrases FastAPI and the site's nginx answer for a route the deployment does not serve:
// English text that says nothing to the user, so the localized fallback is shown instead.
const BARE_ROUTING_MESSAGES = new Set(['not found', 'method not allowed']);

export function responseError(response, payload, fallback) {
  const message = payloadErrorMessage(payload, fallback);
  const isRoutingPhrase = [404, 405].includes(response.status) && BARE_ROUTING_MESSAGES.has(String(message).toLowerCase());
  const error = new Error(isRoutingPhrase ? fallback : message);
  error.status = response.status;
  error.apiStatus = apiStatusForHttpStatus(response.status);
  error.code = payload?.detail?.code || payload?.code || null;
  error.retryable = Boolean(payload?.detail?.retryable ?? payload?.retryable ?? response.status >= 500);
  return error;
}

export function reportDataState(data) {
  if (data?.source_status === 'partial') return 'partial';
  const hasRows = data?.tables?.some(tableHasRows);
  return data?.cards?.length || data?.charts?.length || hasRows ? 'ready' : 'empty';
}

// The filters a report is scoped by. The form, the request, the link and the parser all
// walk this list, so a filter added here cannot reach one of them and quietly miss the
// others — the form side ties each key to its input in one map (FILTER_INPUTS).
export const DEFAULT_GRANULARITY = 'day';

export const REPORT_FILTER_KEYS = [
  'start_date',
  'end_date',
  'company_ids',
  'staff_ids',
  'granularity',
  'staff_position_ids',
];

// Links written before the filters became lists carry one `company_id` / `staff_id`; they read as a list of one.
const LEGACY_SCALAR_KEYS = { company_ids: 'company_id', staff_ids: 'staff_id' };

/**
 * Filter values a report URL asks for.
 *
 * Absent means empty, never "keep what the form happens to hold": going back to an
 * entry that carried no staff filter must drop the one of the report left behind,
 * not inherit it and then write it into that entry.
 */
export function reportFiltersFromParams(params) {
  const value = (key) => params.get(key) || '';
  const filters = {};
  REPORT_FILTER_KEYS.forEach((key) => {
    const legacy = LEGACY_SCALAR_KEYS[key];
    filters[key] = legacy ? idListParam(parseIdList(value(key) || value(legacy))) : value(key);
  });
  filters.granularity = filters.granularity || DEFAULT_GRANULARITY;
  const compare = comparePeriod(value('compare_start_date'), value('compare_end_date'));
  const periodPreset = value('period_preset');
  return {
    ...filters,
    ...compare,
    // A ticked box under a preset carries no window, only `compare_previous` (see reportComparisonRequest).
    compare_enabled: compare.compare_enabled || Boolean(periodPreset && value('compare_previous') === 'true'),
    period_preset: periodPreset,
  };
}

/**
 * Comparison a set of filters actually asks for, or null.
 *
 * Half a window is not a window, and an inverted one is a range the API rejects — both
 * are windows still being typed. The request and the link both take the answer from
 * here, so neither spends a round trip on a period mid-edit.
 */
export function reportCompareParams(filters = {}) {
  const start = filters.compare_start_date;
  const end = filters.compare_end_date;
  if (!filters.compare_enabled || !start || !end || start > end) return null;
  return { compare_start_date: start, compare_end_date: end };
}

/**
 * What the comparison checkbox asks the report endpoint for, or null.
 *
 * A window typed in wins. A ticked box under an Overview preset with no window asks for the
 * preset's own baseline (`compare_previous`), which the server resolves the way the Overview does.
 */
export function reportComparisonRequest(filters = {}) {
  const window = reportCompareParams(filters);
  if (window) return window;
  const empty = !filters.compare_start_date && !filters.compare_end_date;
  return filters.compare_enabled && filters.period_preset && empty ? { compare_previous: 'true' } : null;
}

/**
 * Query of `/dashboard/reports/data`.
 *
 * Parameters a report does not offer are not sent: a hidden granularity select would otherwise
 * keep re-bucketing it invisibly, a ticked comparison box would ask a report that cannot compare, and a level
 * picked on the ratings would narrow every other report invisibly.
 */
export function reportDataParams({ reportId, filters, meta = {} }) {
  const visibility = reportFilterVisibility(meta);
  const params = { report_id: reportId };
  REPORT_FILTER_KEYS.forEach((key) => {
    if (key === 'granularity' && !visibility.granularity) return;
    if (key === 'staff_position_ids' && !visibility.staffLevel) return;
    params[key] = filters[key];
  });
  if (filters.period_preset) params.period_preset = filters.period_preset;
  if (visibility.compare) Object.assign(params, reportComparisonRequest(filters));
  return params;
}

function comparePeriod(start, end) {
  const window = reportCompareParams({
    compare_start_date: start,
    compare_end_date: end,
    compare_enabled: true,
  });
  return {
    compare_start_date: window ? window.compare_start_date : '',
    compare_end_date: window ? window.compare_end_date : '',
    compare_enabled: Boolean(window),
  };
}

/** Query string a report link carries; the inverse of reportFiltersFromParams. */
export function reportSearchParams(filters = {}) {
  const params = new URLSearchParams();
  REPORT_FILTER_KEYS.forEach((key) => {
    if (filters[key]) params.set(key, String(filters[key]));
  });
  // The link asks for exactly what the request does, so a reload keeps the comparison the page was showing.
  Object.entries(reportComparisonRequest(filters) || {}).forEach(([key, value]) => params.set(key, String(value)));
  // Not a filter — it names the Overview preset the period came from, and so the
  // baseline the deltas are measured against. Dropping it here would let a reload
  // silently re-measure the report against a different window than the card that
  // linked to it.
  if (filters.period_preset) params.set('period_preset', String(filters.period_preset));
  return params;
}

/**
 * What a report load should do to the history entry.
 *
 * A load that merely reproduces the current URL — opening a report from a popped
 * entry — leaves history and its position bookkeeping alone.
 */
export function reportHistoryAction({ push, historyUrl, currentUrl }) {
  if (push) return 'push';
  return historyUrl === currentUrl ? 'none' : 'replace';
}

/**
 * Filters a report is actually run and linked with.
 *
 * A report that hides the period ignores it, but the endpoint still wants a valid range.
 * Substituting one keeps a period left inverted on another report from blocking it — and
 * from freezing its link, which would drop the branch the user picked.
 */
export function reportRequestFilters({
  filters,
  periodApplies = true,
  fallbackPeriod,
  staffApplies = true,
}) {
  // The staff select is shared between reports, so a report that has no staff filter must not
  // inherit the one picked on another: it would travel in the request and in the link.
  const scoped = staffApplies ? filters : { ...filters, staff_ids: '' };
  if (periodApplies || !fallbackPeriod) return scoped;
  return { ...scoped, start_date: fallbackPeriod.start, end_date: fallbackPeriod.end };
}

/** A period caught mid-edit — the new start typed before the new end — the API rejects. */
export function reportPeriodIsValid(filters = {}) {
  const start = filters.start_date;
  const end = filters.end_date;
  return !start || !end || start <= end;
}

/**
 * Query string every report link is written from.
 *
 * An inverted period never reaches the address bar — from the report, from the catalog,
 * or from anywhere else — so the last valid link keeps standing while the user types.
 * A report that hides the period is the exception: its user cannot fix what they cannot
 * see, so its link keeps moving and carries the branch and staff they did pick.
 */
export function reportLinkSearch({ filters, currentSearch = '', periodApplies = true }) {
  return !periodApplies || reportPeriodIsValid(filters)
    ? reportSearchParams(filters).toString()
    : currentSearch;
}

/** Whether the report's metadata offers a staff filter (absent means yes, as for the others). */
export function reportStaffApplies(filters = {}) {
  return filters.staff !== false;
}

export function reportFilterVisibility(filters = {}) {
  return {
    dateRange: filters.date_range !== false,
    granularity: filters.granularity !== false,
    compare: filters.compare !== false,
    // Opt-in, unlike the others: only the reports that rank people by a barber level offer it.
    staffLevel: filters.staff_level === true,
  };
}

export function shouldRenderReportDataLabel(raw) {
  return raw !== null && raw !== undefined && raw !== '' && Number.isFinite(Number(raw));
}

export function chartTooltipValue(parsed, indexAxis = 'x') {
  // Arc charts parse to a bare number.
  if (typeof parsed === 'number') return parsed;
  if (!parsed || typeof parsed !== 'object') return null;
  // On a category chart one axis carries the label index rather than the
  // measurement: vertical charts measure on y, horizontal bars on x. Reading the
  // wrong one reports the category position (2025 -> 8) as the value.
  if (indexAxis === 'y') return parsed.x;
  return parsed.y !== undefined ? parsed.y : parsed.x;
}

export function reportRefreshPresentation(previousData) {
  return previousData
    ? { state: 'refreshing', retainedData: previousData }
    : { state: 'loading', retainedData: null };
}

/** The rebuilt list may start a data load only if nothing newer took over, the branches are unchanged and the view is still shown. */
export function staffRefreshAllowsDataLoad(status, expectedBranch, currentBranch, viewIsActive = true) {
  return status !== 'superseded' && String(expectedBranch) === String(currentBranch) && viewIsActive;
}

/**
 * Whether every id a link names is offered by the list (`optionIds`), which must have loaded.
 *
 * `requested` is one id or a list; nothing requested always passes. A link naming something outside the list is a
 * scope the user cannot see, so it is blocked rather than widened to the whole list.
 */
export function reportScopedFilterAllowsLoad(requested, optionsLoaded, optionIds) {
  const wanted = [].concat(requested ?? []).map(String).filter(Boolean);
  if (!wanted.length) return true;
  const listed = new Set((optionIds || []).map(String));
  return Boolean(optionsLoaded) && wanted.every((id) => listed.has(id));
}

/**
 * Scope part of the `/dashboard/bundle` and plan/fact queries: the chosen branches, people and levels of a filter
 * (`{ branch, staff, level }` selects). Empty selections are left out by the request; one id is a list of one.
 */
export function scopeParams(filter) {
  return {
    company_ids: idListParam(selectedValues(filter.branch)),
    staff_ids: idListParam(selectedValues(filter.staff)),
    staff_position_ids: levelRequestParam(filter),
  };
}

export function reportDataCacheKey(params = {}) {
  return JSON.stringify(
    Object.entries(params)
      .filter(([, value]) => value !== undefined && value !== null && value !== '')
      .map(([key, value]) => [key, String(value)])
      .sort(([left], [right]) => left.localeCompare(right)),
  );
}

export function serviceManagementChanges(current = {}, saved = {}) {
  const savedRows = new Map(
    (saved.rows || []).map((row) => [`${row.company_id}:${row.service_id}`, row]),
  );
  const rowChanges = [];
  for (const row of current.rows || []) {
    const previous = savedRows.get(`${row.company_id}:${row.service_id}`);
    // An unreviewed row is sent only once it got a choice (reviewed flips), never as it stands.
    if (row.reviewed === false) continue;
    if (!previous || previous.reviewed === false || previous.kpi_group_id !== row.kpi_group_id) {
      rowChanges.push({ company_id: row.company_id, service_id: row.service_id, kpi_group_id: row.kpi_group_id });
    }
  }
  return { row_changes: rowChanges };
}

// `groupsDirty`: unsaved edits in the KPI-group panel lock the catalogue (a reload would drop them).
export function serviceManagementControls({ loading, hasData, dirty, groupsDirty = false }) {
  return {
    filtersDisabled: Boolean(loading || dirty || groupsDirty),
    editorDisabled: Boolean(loading || groupsDirty),
    refreshDisabled: Boolean(loading || dirty || groupsDirty),
    saveDisabled: Boolean(loading || !hasData || !dirty),
    resetDisabled: Boolean(loading || !hasData || !dirty),
  };
}

export function serviceManagementLoadAllowed({ loading, dirty, groupsDirty = false }) {
  return !loading && !dirty && !groupsDirty;
}

export function serviceManagementNavigationAllowed({ mutationPending, activeView }) {
  return !(mutationPending && activeView === 'serviceManagement');
}

export function latestServiceManagementTimestamp(...values) {
  return values.reduce((latest, value) => {
    if (!value) return latest;
    if (!latest) return value;
    const latestTime = Date.parse(latest);
    const valueTime = Date.parse(value);
    if (Number.isNaN(valueTime)) return latest;
    return Number.isNaN(latestTime) || valueTime > latestTime ? value : latest;
  }, null);
}

export function filterServiceManagementResult(data = {}, { kpi_group: groupFilter } = {}) {
  const rows = (data.rows || []).filter((row) => rowMatchesGroupFilter(row, data.groups, groupFilter));
  return { ...data, rows, total: rows.length };
}

export function settleServiceManagementLoad(request, setLoading) {
  setLoading(false);
  if (request.isCurrent()) request.finish();
}

export async function runServiceManagementMutation(mutate, {
  setLoading,
  onSuccess,
  onError,
}) {
  setLoading(true);
  try {
    const result = await mutate();
    onSuccess(result);
    return { ok: true, result };
  } catch (error) {
    onError(error);
    return { ok: false, error };
  } finally {
    setLoading(false);
  }
}

export function mergeServiceManagementResult(data = {}, result = {}) {
  const rows = [...(data.rows || [])];
  const rowIndexes = new Map(rows.map((row, index) => [`${row.company_id}:${row.service_id}`, index]));
  let newlyReviewed = 0;
  for (const row of result.rows || []) {
    const key = `${row.company_id}:${row.service_id}`;
    const index = rowIndexes.get(key);
    if (index === undefined) {
      rowIndexes.set(key, rows.length);
      rows.push({ ...row });
    } else {
      if (rows[index].reviewed === false && row.reviewed !== false) newlyReviewed += 1;
      rows[index] = { ...rows[index], ...row };
    }
  }
  const merged = { ...data, rows };
  // The notice counts unreviewed services of every branch; the rows just reviewed were part of it.
  if (typeof data.unreviewed_count === 'number') {
    merged.unreviewed_count = Math.max(0, data.unreviewed_count - newlyReviewed);
  }
  return merged;
}

export function createLatestRequestScope() {
  let current = null;
  let sequence = 0;
  return {
    start() {
      current?.controller.abort();
      const request = { id: ++sequence, controller: new AbortController() };
      current = request;
      return {
        signal: request.controller.signal,
        isCurrent: () => current?.id === request.id,
        finish: () => {
          if (current?.id === request.id) current = null;
        },
      };
    },
    abort() {
      current?.controller.abort();
      current = null;
    },
  };
}

export function createTimedAbortContext(externalSignal, {
  slowState,
  onSlow,
  retry,
  timeoutMs,
  slowMs,
  timeoutError,
  supersededError,
  setTimer = globalThis.setTimeout,
  clearTimer = globalThis.clearTimeout,
}) {
  const controller = new AbortController();
  let timedOut = false;
  let superseded = Boolean(externalSignal?.aborted);
  const abortFromExternal = () => {
    superseded = true;
    controller.abort();
  };
  externalSignal?.addEventListener('abort', abortFromExternal, { once: true });
  if (superseded) controller.abort();
  const slowTimer = slowState ? setTimer(() => onSlow?.({ state: 'slow', retry }), slowMs) : null;
  const startTimeout = () => setTimer(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  let timeoutTimer = startTimeout();
  return {
    signal: controller.signal,
    abortError() {
      return timedOut ? timeoutError() : (superseded ? supersededError() : null);
    },
    // Time spent waiting for the user (the password dialog) is not the server's slowness: the
    // timeout stops there and the retried request starts with a full one.
    pauseTimeout() {
      if (timeoutTimer === null) return;
      clearTimer(timeoutTimer);
      timeoutTimer = null;
    },
    resumeTimeout() {
      if (timeoutTimer !== null || timedOut || controller.signal.aborted) return;
      timeoutTimer = startTimeout();
    },
    cleanup() {
      if (slowTimer !== null) clearTimer(slowTimer);
      if (timeoutTimer !== null) clearTimer(timeoutTimer);
      timeoutTimer = null;
      externalSignal?.removeEventListener('abort', abortFromExternal);
    },
  };
}
