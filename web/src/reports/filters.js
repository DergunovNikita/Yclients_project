import { idListParam, parseIdList } from '../multiSelect.js';
import { YEAR_COMPARE_MODES } from '../period.js';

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
  const compareMode = value('compare_mode');
  return {
    ...filters,
    ...compare,
    // Only the year modes are written into links; an unknown value reads as absent.
    ...(YEAR_COMPARE_MODES.includes(compareMode) ? { compare_mode: compareMode } : {}),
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
 * A year mode with no window asks for nothing: the preset's baseline is not a year ago.
 */
export function reportComparisonRequest(filters = {}) {
  const window = reportCompareParams(filters);
  if (window) return window;
  const empty = !filters.compare_start_date && !filters.compare_end_date;
  const presetBaseline = filters.period_preset && empty && !YEAR_COMPARE_MODES.includes(filters.compare_mode);
  return filters.compare_enabled && presetBaseline ? { compare_previous: 'true' } : null;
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
  // Page-only: the API gets the explicit window, the mode lets a reload keep following the period.
  if (YEAR_COMPARE_MODES.includes(filters.compare_mode)) params.set('compare_mode', filters.compare_mode);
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

export function reportRefreshPresentation(previousData) {
  return previousData
    ? { state: 'refreshing', retainedData: previousData }
    : { state: 'loading', retainedData: null };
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

export function reportDataCacheKey(params = {}) {
  return JSON.stringify(
    Object.entries(params)
      .filter(([, value]) => value !== undefined && value !== null && value !== '')
      .map(([key, value]) => [key, String(value)])
      .sort(([left], [right]) => left.localeCompare(right)),
  );
}
