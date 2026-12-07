import './reportTables.css';
import { fetchJson, isSupersededRequest } from '../dashboardApi.js';
import { ReportChartManager } from './charts.js';
import { formatDate, periodSubtitle } from './format.js';
import { escapeHtml } from '../html.js';
import {
  comparePeriodOnLoad,
  defaultReportDates,
  monthOfRange,
  monthRange,
  mountPeriodStep,
  createTrailingTimer,
  nextComparePeriod,
  shiftPeriod,
  shouldAdoptComparePeriod,
  stepUnit,
} from '../period.js';
import { GROUP_LABELS } from './registry.js';
import { publishFilterHeight } from './stickyFilters.js';
import { decodePathSegment, migrateFavorites, resolveReportRoute } from './routing.js';
import { renderReportData } from './renderers/generic.js';
import { intlLocale, t } from '../i18n.js';
import { branchesForPeriod } from '../reportingWindow.js';
import { staffOption } from '../staffLabel.js';
import { mountLoader } from '../loader.js';
import { openTableSnapshot } from '../tableSnapshot.js';
import { chosenLevels, levelIdsParam, levelSelection, selectableLevelOptions } from '../staffLevels.js';
import { enhanceSelect, refreshSelect } from '../customSelect.js';
import { idListParam, keepListed, parseIdList, selectedValues, setSelectedValues } from '../multiSelect.js';
import {
  DEFAULT_GRANULARITY,
  REPORT_FILTER_KEYS,
  createLatestRequestScope,
  reportDataCacheKey,
  reportDataState,
  reportRefreshPresentation,
  reportScopedFilterAllowsLoad,
  staffRefreshAllowsDataLoad,
  reportComparisonRequest,
  reportDataParams,
  reportFilterVisibility,
  reportFiltersFromParams,
  reportHistoryAction,
  reportLinkSearch,
  reportPeriodIsValid,
  reportRequestFilters,
  reportStaffApplies,
} from '../dashboardRequestState.js';

// The one place a filter key is tied to its input: everything else walks
// REPORT_FILTER_KEYS, so a key added without an input here fails loudly instead of
// silently missing the form.
const FILTER_INPUTS = {
  start_date: 'start',
  end_date: 'end',
  company_ids: 'branch',
  staff_ids: 'staff',
  granularity: 'granularity',
  staff_position_ids: 'level',
};

// A copy is shown while the same report reloads, so only the latest few are worth the memory.
const REPORT_DATA_CACHE_LIMIT = 20;

function rememberReportData(cache, cacheKey, data) {
  cache.delete(cacheKey);
  cache.set(cacheKey, data);
  if (cache.size > REPORT_DATA_CACHE_LIMIT) cache.delete(cache.keys().next().value);
}

const FAVORITES_KEY = 'yclients_reports_favorites';

function getFavorites() {
  try {
    return new Set(JSON.parse(localStorage.getItem(FAVORITES_KEY) || '[]'));
  } catch {
    return new Set();
  }
}

function saveFavorites(favorites) {
  try {
    localStorage.setItem(FAVORITES_KEY, JSON.stringify([...favorites]));
  } catch {
    // Storage is a convenience: private mode or a full quota must not break the catalog.
  }
}

// Retired ids follow their alias, so a favourite pinned before the catalog was merged keeps its star.
function migrateStoredFavorites(reports) {
  const { favorites, changed } = migrateFavorites([...getFavorites()], reports);
  if (changed) saveFavorites(new Set(favorites));
}

function uniqueSorted(values) {
  return [...new Set(values.filter(Boolean))].sort((a, b) => a.localeCompare(b, 'ru'));
}

// `selected` is one value or, for a multiple select, the list of them.
function optionHtml(value, label, selected, name = null, key = null) {
  const nameAttr = name === null ? '' : ` data-name="${escapeHtml(name)}"`;
  const keyAttr = key === null ? '' : ` data-key="${escapeHtml(key)}"`;
  const isSelected = [].concat(selected).map(String).includes(String(value));
  return `<option value="${escapeHtml(value)}"${nameAttr}${keyAttr}${isSelected ? ' selected' : ''}>${escapeHtml(label)}</option>`;
}

function reportMatches(report, filters, favorites) {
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

function reportPath(reportId = '', search = '') {
  const query = search ? (search.startsWith('?') ? search : `?${search}`) : '';
  return reportId ? `/reports/${encodeURIComponent(reportId)}${query}` : `/reports${query}`;
}

function reportIdFromLocation() {
  // Links before 2026-06-11 were `/reports?report=<id>`; bookmarks and mailed links still carry them.
  const legacyReportId = new URLSearchParams(window.location.search).get('report');
  if (legacyReportId) return legacyReportId;
  const path = window.location.pathname.replace(/\/+$/, '');
  if (path === '/reports') return '';
  if (!path.startsWith('/reports/')) return '';
  return decodePathSegment(path.slice('/reports/'.length).split('/')[0] || '');
}

// The branch select is filled from the link right away; the staff and level selects are filled by loadStaff, which
// reads their lists first (an option that is not rendered yet cannot be selected).
const LIST_FILTER_KEYS = new Set(['company_ids', 'staff_ids', 'staff_position_ids']);

function applyReportParamsFromLocation(els) {
  const filters = reportFiltersFromParams(new URLSearchParams(window.location.search));
  REPORT_FILTER_KEYS.forEach((key) => {
    if (!LIST_FILTER_KEYS.has(key)) els[FILTER_INPUTS[key]].value = filters[key];
  });
  setSelectedValues(els.branch, parseIdList(filters.company_ids));
  refreshSelect(els.branch);
  els.compareStart.value = filters.compare_start_date;
  els.compareEnd.value = filters.compare_end_date;
  els.compareEnabled.checked = filters.compare_enabled;
  return filters;
}

export function initReports({
  clearError,
  showError,
  setApiState,
  pushHistory = (state, url) => history.pushState(state, '', url),
  replaceHistory = (state, url) => history.replaceState(state, '', url),
  currentUser = () => null,
}) {
  const els = {
    view: document.getElementById('reports-view'),
    count: document.getElementById('reports-count'),
    search: document.getElementById('reports-search'),
    group: document.getElementById('reports-group'),
    role: document.getElementById('reports-role'),
    theme: document.getElementById('reports-theme'),
    favoritesOnly: document.getElementById('reports-favorites'),
    reset: document.getElementById('reports-reset'),
    catalogToolbar: document.getElementById('reports-catalog-toolbar'),
    catalogPanel: document.getElementById('reports-catalog-panel'),
    catalog: document.getElementById('reports-catalog'),
    viewer: document.getElementById('reports-viewer'),
    viewerTitle: document.getElementById('reports-viewer-title'),
    viewerSubtitle: document.getElementById('reports-viewer-subtitle'),
    viewerBack: document.getElementById('reports-viewer-back'),
    content: document.getElementById('reports-report-content'),
    month: document.getElementById('report-month'),
    start: document.getElementById('report-start'),
    end: document.getElementById('report-end'),
    monthField: document.getElementById('report-month')?.closest('label'),
    startField: document.getElementById('report-start')?.closest('label'),
    endField: document.getElementById('report-end')?.closest('label'),
    branch: document.getElementById('report-branch'),
    staff: document.getElementById('report-staff'),
    staffField: document.getElementById('report-staff')?.closest('label'),
    level: document.getElementById('report-level'),
    levelField: document.getElementById('report-level-field'),
    granularity: document.getElementById('report-granularity'),
    compareEnabled: document.getElementById('report-compare-enabled'),
    compareStart: document.getElementById('report-compare-start'),
    compareEnd: document.getElementById('report-compare-end'),
    compareRow: document.querySelector('.report-compare-row'),
    granularityField: document.getElementById('report-granularity')?.closest('label'),
    refresh: document.getElementById('report-refresh'),
    dataLabels: document.getElementById('report-data-labels'),
  };
  if (!els.view) return null;

  // Branch, employee and level are multiple selects (empty = all). The change fires when the menu closes, so
  // picking several entries costs one reload.
  const multiSelectOptions = { commitOnClose: true, clearable: true };
  enhanceSelect(els.branch, { placeholder: t('dash.allBranches'), ...multiSelectOptions });
  enhanceSelect(els.staff, { placeholder: t('dash.allStaff'), ...multiSelectOptions });
  enhanceSelect(els.level, { placeholder: t('dash.allLevels'), ...multiSelectOptions });

  publishFilterHeight(els.viewer, els.view.querySelector('.report-filter-row'));
  // Between the filters and the report: everything it covers or dims is the report content that follows.
  const loader = mountLoader(els.viewer.querySelector(':scope > .view-loader'), { t });

  const charts = new ReportChartManager();
  const reportRequests = createLatestRequestScope();
  const staffRequests = createLatestRequestScope();
  const branchRequests = createLatestRequestScope();
  const catalogRequests = createLatestRequestScope();
  const state = {
    loaded: false,
    // The catalog and the branch list do not change within a session, so leaving the page
    // keeps them (see clear); only the filters and what depends on the period are reset.
    catalogFetched: false,
    branchesFetched: false,
    branchesLoaded: false,
    staffLoaded: false,
    staffIds: [],
    // The list the worker select shows; the level options are grouped from it.
    staffItems: [],
    reports: [],
    branches: [],
    activeReportId: '',
    // The report whose data is in `els.content` right now; empty when the area shows nothing or a message.
    renderedReportId: '',
    periodApplies: true,
    staffApplies: true,
    levelApplies: false,
    granularityApplies: true,
    compareApplies: true,
    // Which Overview preset produced the period, when the user arrived from a card.
    // It picks the same baseline the card measured against; editing the period drops it,
    // exactly as the Overview's own preset buttons do.
    periodPreset: '',
    reportData: new Map(),
    // The params `/dashboard/staff` was last fetched for. loadFromLocation() runs on every
    // back/forward and every report-card link, so without this the list refetches on each
    // one even when the branch and period it depends on have not moved.
    staffParamsKey: null,
    filters: {
      search: '',
      group: '',
      role: '',
      theme: '',
      favoritesOnly: false,
    },
  };

  function reloadActiveReport() {
    if (state.activeReportId) openReport(state.activeReportId, false);
  }

  function ensureFilterWarning() {
    let warning = document.getElementById('reports-filter-warning');
    if (warning) return warning;
    warning = document.createElement('div');
    warning.id = 'reports-filter-warning';
    warning.className = 'reports-note reports-note--warning reports-filter-warning';
    warning.hidden = true;
    els.catalogPanel?.before(warning);
    return warning;
  }

  function showFilterWarning(message, retry) {
    const warning = ensureFilterWarning();
    warning.hidden = false;
    warning.innerHTML = `<strong>${escapeHtml(t('reports.filtersUnavailable'))}</strong><span>${escapeHtml(message)}</span>`;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'alert__retry';
    button.textContent = t('dash.retry');
    button.addEventListener('click', retry);
    warning.appendChild(button);
  }

  function clearFilterWarning() {
    const warning = document.getElementById('reports-filter-warning');
    if (warning) warning.hidden = true;
  }

  let routeNoteTimer = null;

  function clearRouteNote() {
    clearTimeout(routeNoteTimer);
    const note = document.getElementById('reports-route-note');
    if (note) note.hidden = true;
  }

  // `transient` notes explain a redirect that already happened; an error note stays until the next navigation.
  function showRouteNote(text, { transient = false } = {}) {
    clearRouteNote();
    let note = document.getElementById('reports-route-note');
    if (!note) {
      note = document.createElement('div');
      note.id = 'reports-route-note';
      note.className = 'reports-note reports-note--warning';
      note.setAttribute('role', 'status');
      els.view.prepend(note);
    }
    note.hidden = false;
    note.textContent = text;
    if (transient) routeNoteTimer = setTimeout(clearRouteNote, 8000);
  }

  function setCatalogVisible(visible) {
    if (els.catalogToolbar) els.catalogToolbar.hidden = !visible;
    if (els.catalogPanel) els.catalogPanel.hidden = !visible;
  }

  function setDefaultDates() {
    const dates = defaultReportDates();
    els.start.value = els.start.value || dates.start;
    els.end.value = els.end.value || dates.end;
  }

  // The picker shows the month the period was *picked* as, so it stays empty for a
  // hand-typed window that merely happens to run 1st to last: that window keeps the
  // day-stepped baseline its compare field shows, and the two must agree on screen.
  function syncMonthPicker() {
    els.month.value = state.periodPreset === 'month'
      ? monthOfRange(els.start.value, els.end.value)
      : '';
  }

  // ‹ › sit right after the month picker, which hides with its field for a report without a date range.
  const periodSteps = mountPeriodStep(els.month, {
    prevLabel: t('common.periodPrev'),
    nextLabel: t('common.periodNext'),
    onStep: (step) => stepPeriod(step),
  });

  function currentPeriodWindow() {
    return { start: els.start.value, end: els.end.value, preset: stepUnit(state.periodPreset, els.month.value) };
  }

  function refreshPeriodSteps() {
    periodSteps.prev.disabled = !shiftPeriod(currentPeriodWindow(), -1);
    periodSteps.next.disabled = !shiftPeriod(currentPeriodWindow(), 1);
  }

  // Fast clicks and key taps cost one reload: the window moves at once, the request follows the last step.
  const stepReload = createTrailingTimer(() => reloadWithRefreshedStaff());

  // The preset survives a step: the comparison baseline follows it, and a window is never read back into one.
  // A month held by the picker without a preset steps as a month, like choosing the neighbour in the picker.
  function stepPeriod(step) {
    const next = shiftPeriod(currentPeriodWindow(), step);
    if (!next) return;
    if (!state.periodPreset && els.month.value) state.periodPreset = 'month';
    els.start.value = next.start;
    els.end.value = next.end;
    syncMonthPicker();
    syncCompareDefaults();
    renderBranches();
    refreshPeriodSteps();
    stepReload.schedule();
  }
  window.addEventListener('portal:session-transition', () => stepReload.cancel());

  // What the compare inputs were last filled with automatically, and whether they are
  // still ours to move. Once they hold something we did not put there, they are the
  // user's and a new period leaves them alone.
  let autoComparePeriod = null;
  let compareWindowIsOurs = true;

  function syncCompareDefaults() {
    // A preset means the table's own delta is measured against the preset's baseline, not
    // against the day-stepped window this would pre-fill. Showing that window next to a
    // percentage it does not describe is worse than showing none: leave it empty, and let
    // the user type one — which then governs the whole page.
    if (state.periodPreset) {
      // A window we filled in earlier describes a baseline the preset no longer uses,
      // and the checkbox would send it as the comparison, silently overriding the preset.
      if (shouldAdoptComparePeriod({
        compareStart: els.compareStart.value,
        compareEnd: els.compareEnd.value,
        autoPeriod: autoComparePeriod,
        ours: compareWindowIsOurs,
      })) {
        els.compareStart.value = '';
        els.compareEnd.value = '';
      }
      autoComparePeriod = null;
      compareWindowIsOurs = true;
      return;
    }
    const next = nextComparePeriod(
      { autoPeriod: autoComparePeriod, ours: compareWindowIsOurs },
      {
        start: els.start.value,
        end: els.end.value,
        compareStart: els.compareStart.value,
        compareEnd: els.compareEnd.value,
      },
    );
    autoComparePeriod = next.autoPeriod;
    compareWindowIsOurs = next.ours;
    if (!next.window) return;
    els.compareStart.value = next.window.start;
    els.compareEnd.value = next.window.end;
  }

  /** Resolves false when a newer catalog request took over: the caller must leave the page to it. */
  async function ensureLoaded() {
    if (state.loaded) return true;
    const catalogRequest = catalogRequests.start();
    state.branchesLoaded = false;
    setDefaultDates();
    try {
      if (!state.catalogFetched) {
        const reportsPayload = await fetchJson('/dashboard/reports', {}, {
          signal: catalogRequest.signal,
        });
        if (!catalogRequest.isCurrent()) return false;
        state.reports = reportsPayload.data || [];
        state.catalogFetched = true;
        migrateStoredFavorites(state.reports);
        renderFilterOptions();
      }
      const branchRequest = branchRequests.start();
      try {
        if (!state.branchesFetched) {
          const branchesPayload = await fetchJson('/dashboard/branches', {}, {
            signal: branchRequest.signal,
            slowState: false,
          });
          if (!branchRequest.isCurrent() || !catalogRequest.isCurrent()) return false;
          state.branches = branchesPayload.data || [];
          state.branchesFetched = true;
        }
        renderBranches();
        state.branchesLoaded = true;
        clearFilterWarning();
        await loadStaff();
      } catch (error) {
        if (
          !isSupersededRequest(error)
          && branchRequest.isCurrent()
          && catalogRequest.isCurrent()
        ) {
          showFilterWarning(error.message, async () => {
            state.loaded = false;
            await loadFromLocation();
          });
        }
      } finally {
        if (branchRequest.isCurrent()) branchRequest.finish();
      }
      if (!catalogRequest.isCurrent()) return false;
      state.loaded = true;
      return true;
    } catch (error) {
      if (isSupersededRequest(error) || !catalogRequest.isCurrent()) return false;
      throw error;
    } finally {
      if (catalogRequest.isCurrent()) catalogRequest.finish();
    }
  }

  function renderFilterOptions() {
    const selected = {
      group: els.group.value,
      role: els.role.value,
      theme: els.theme.value,
    };
    // The catalog arrives in the backend's group order; sorting the names would scramble it.
    const groups = [...new Set(state.reports.map((report) => report.group))];
    const roles = uniqueSorted(state.reports.flatMap((report) => report.roles || []));
    const themes = uniqueSorted(state.reports.flatMap((report) => report.themes || []));
    els.group.innerHTML = optionHtml('', t('dash.allGroups'), selected.group)
      + groups.map((group) => optionHtml(group, GROUP_LABELS[group] || group, selected.group)).join('');
    els.role.innerHTML = optionHtml('', t('dash.allRoles'), selected.role)
      + roles.map((role) => optionHtml(role, role, selected.role)).join('');
    els.theme.innerHTML = optionHtml('', t('dash.allThemes'), selected.theme)
      + themes.map((theme) => optionHtml(theme, theme, selected.theme)).join('');
  }

  function renderBranches() {
    const selected = selectedValues(els.branch);
    const options = branchesForPeriod(state.branches, els.start.value, els.end.value);
    els.branch.innerHTML = options.map((branch) => optionHtml(branch.id, branch.title, '')).join('');
    // A branch the new period cannot reach drops out of the selection (none left: the whole scope): leaving it
    // selected would filter the report by a branch that is no longer in the list.
    setSelectedValues(els.branch, keepListed(selected, options.map((branch) => branch.id)));
    refreshSelect(els.branch);
  }

  const branchKey = () => idListParam(selectedValues(els.branch));

  function staffParamsKey() {
    return `${branchKey()}|${els.start.value}|${els.end.value}`;
  }

  // What each filter key currently holds, as a request and a link carry it.
  function filterValue(key) {
    if (key === 'company_ids' || key === 'staff_ids') return idListParam(selectedValues(els[FILTER_INPUTS[key]]));
    if (key === 'staff_position_ids') return levelIdsParam(selectedValues(els.level));
    return els[FILTER_INPUTS[key]].value;
  }

  // The selection is passed in rather than read back off the select: a staff id that
  // belongs to another branch matches no option yet and the select reports nothing for it,
  // which silently widened a per-employee link to the whole branch.
  // People and levels exclude each other, so levels only survive when no person is asked for.
  // `desiredLevels` are `{ value, key }` entries: the select's own choice carries the key (kept across scopes), a link only ids.
  function renderLevels(desiredLevels) {
    const options = selectableLevelOptions(state.staffItems, currentUser());
    const selected = levelSelection(options, desiredLevels);
    els.level.innerHTML = options
      .map((option) => optionHtml(option.value, option.label, selected, null, option.key))
      .join('');
    setSelectedValues(els.level, selected);
    refreshSelect(els.level);
    updateLevelField(options.length > 0);
  }

  // Shown only for a report that offers it and only when there is a level to choose. The filter row needs no
  // extra grid track: a report with levels has no granularity select, so the six base tracks fit exactly.
  function updateLevelField(hasOptions = selectableLevelOptions(state.staffItems, currentUser()).length > 0) {
    const visible = state.levelApplies && hasOptions;
    els.levelField.hidden = !visible;
  }

  async function loadStaff(desiredStaffIds = selectedValues(els.staff), desiredLevels = chosenLevels(els.level)) {
    // The list itself depends only on branch + period. Unchanged since the last successful
    // load (e.g. another report card in the same scope, or a back/forward that repeats it),
    // it only needs the selection moved to whatever ids this location asks for.
    if (state.staffLoaded && state.staffParamsKey === staffParamsKey()) {
      const kept = keepListed(desiredStaffIds, state.staffIds);
      setSelectedValues(els.staff, kept);
      refreshSelect(els.staff);
      renderLevels(kept.length ? [] : desiredLevels);
      return 'ready';
    }
    state.staffLoaded = false;
    state.staffIds = [];
    state.staffItems = [];
    const request = staffRequests.start();
    try {
      const payload = await fetchJson('/dashboard/staff', {
        company_ids: branchKey(),
        start_date: els.start.value,
        end_date: els.end.value,
      }, {
        signal: request.signal,
        slowState: false,
      });
      if (!request.isCurrent()) return 'superseded';
      const staff = payload.data || [];
      const selected = keepListed(desiredStaffIds, staff.map((person) => person.id));
      // The branch is named in the label unless exactly one is chosen: the list then spans several.
      const singleBranch = selectedValues(els.branch).length === 1;
      els.staff.innerHTML = staff.map((person) => {
        const { name, text } = staffOption(person, {
          branchTitle: singleBranch ? '' : person.company_title || String(person.company_id),
          translate: t,
        });
        return optionHtml(person.id, text, selected, name);
      }).join('');
      refreshSelect(els.staff);
      state.staffLoaded = true;
      state.staffIds = staff.map((person) => person.id);
      state.staffItems = staff;
      renderLevels(selected.length ? [] : desiredLevels);
      state.staffParamsKey = staffParamsKey();
      clearFilterWarning();
      return 'ready';
    } catch (error) {
      if (isSupersededRequest(error) || !request.isCurrent()) return 'superseded';
      showFilterWarning(error.message, () => loadStaff(desiredStaffIds, desiredLevels));
      return 'failed';
    } finally {
      if (request.isCurrent()) request.finish();
    }
  }

  function collectCatalogFilters() {
    state.filters.search = els.search.value;
    state.filters.group = els.group.value;
    state.filters.role = els.role.value;
    state.filters.theme = els.theme.value;
    state.filters.favoritesOnly = els.favoritesOnly.checked;
  }

  function renderCatalog() {
    collectCatalogFilters();
    setCatalogVisible(true);
    const favorites = getFavorites();
    const filtered = state.reports.filter((report) => reportMatches(report, state.filters, favorites));
    els.count.textContent = t('reports.catalogCount', { total: state.reports.length, shown: filtered.length });
    els.viewer.classList.remove('visible');
    charts.clear();
    if (!filtered.length) {
      els.catalog.innerHTML = `<div class="empty compact">${t('reports.notFound')}</div>`;
      return;
    }
    const grouped = filtered.reduce((acc, report) => {
      (acc[report.group] = acc[report.group] || []).push(report);
      return acc;
    }, {});
    els.catalog.innerHTML = Object.entries(grouped).map(([group, reports]) => `
      <section class="reports-section">
        <div class="reports-section__head">
          <h3>${escapeHtml(GROUP_LABELS[group] || group)}</h3>
          <span>${reports.length.toLocaleString(intlLocale())}</span>
        </div>
        <div class="reports-grid">
          ${reports.map((report) => `
            <article class="report-card" data-report-id="${escapeHtml(report.id)}">
              <button class="report-card__pin${favorites.has(report.id) ? ' active' : ''}" type="button" data-report-pin="${escapeHtml(report.id)}" title="${favorites.has(report.id) ? t('reports.removeFavorite') : t('reports.addFavorite')}">★</button>
              <h4>${escapeHtml(report.title)}</h4>
              <p>${escapeHtml(report.description)}</p>
              <div class="report-card__tags">
                ${(report.themes || []).slice(0, 3).map((theme) => `<span>${escapeHtml(theme)}</span>`).join('')}
              </div>
            </article>
          `).join('')}
        </div>
      </section>
    `).join('');
  }

  function showCatalog(push = true) {
    reportRequests.abort();
    stepReload.cancel();
    loader.stop();
    clearRouteNote();
    state.activeReportId = '';
    state.renderedReportId = '';
    state.periodApplies = true;
    state.staffApplies = true;
    state.levelApplies = false;
    state.granularityApplies = true;
    state.compareApplies = true;
    setCatalogVisible(true);
    els.viewer.classList.remove('visible');
    if (push) pushHistory({ view: 'reports' }, reportPath('', reportSearch()));
    renderCatalog();
  }

  function currentFilters() {
    const filters = {};
    REPORT_FILTER_KEYS.forEach((key) => { filters[key] = filterValue(key); });
    filters.granularity = filters.granularity || DEFAULT_GRANULARITY;
    return {
      ...filters,
      compare_start_date: els.compareStart.value,
      compare_end_date: els.compareEnd.value,
      compare_enabled: els.compareEnabled.checked,
      // Kept out of FILTER_INPUTS on purpose: it has no field, it rides along from the
      // Overview link so the report keeps measuring against the same baseline.
      period_preset: state.periodPreset,
    };
  }

  function requestFilters() {
    return reportRequestFilters({
      filters: currentFilters(),
      periodApplies: state.periodApplies,
      fallbackPeriod: defaultReportDates(),
      staffApplies: state.staffApplies,
    });
  }

  function reportParams(meta) {
    // The same rule that builds the link decides what the request asks for.
    return reportDataParams({ reportId: state.activeReportId, filters: requestFilters(), meta: meta.filters });
  }

  // The link carries the period the form actually holds — a report that ignores the
  // period must not overwrite the one the user picked for every other report.
  function reportSearch() {
    return reportLinkSearch({
      filters: {
        ...currentFilters(),
        ...(state.staffApplies ? {} : { staff_ids: '' }),
        ...(state.levelApplies ? {} : { staff_position_ids: '' }),
        // The select is shared like the staff one: a report without it must not write it into its link.
        ...(state.granularityApplies ? {} : { granularity: '' }),
      },
      currentSearch: window.location.search.replace(/^\?/, ''),
      periodApplies: state.periodApplies,
    });
  }

  function applyReportFilterVisibility(meta) {
    const filters = meta.filters || {};
    const visibility = reportFilterVisibility(filters);
    state.periodApplies = visibility.dateRange;
    state.staffApplies = reportStaffApplies(filters);
    state.granularityApplies = visibility.granularity;
    state.levelApplies = visibility.staffLevel;
    updateLevelField();
    if (els.staffField) els.staffField.hidden = !state.staffApplies;
    if (els.monthField) els.monthField.hidden = !visibility.dateRange;
    if (els.startField) els.startField.hidden = !visibility.dateRange;
    if (els.endField) els.endField.hidden = !visibility.dateRange;
    if (els.granularityField) els.granularityField.hidden = !visibility.granularity;
    state.compareApplies = visibility.compare;
    if (els.compareRow) els.compareRow.hidden = !visibility.compare;
    // The checkbox and the window keep what the user set: a report that cannot compare just does not
    // send them, and the next report that can finds the comparison still ticked.
  }

  async function openReport(requestedId, push = true) {
    const route = resolveReportRoute(requestedId, state.reports);
    if (route.unknown) {
      showCatalog(false);
      replaceHistory({ view: 'reports' }, reportPath('', reportSearch()));
      showRouteNote(t('reports.unknownReport'));
      return;
    }
    const reportId = route.id;
    const meta = state.reports.find((report) => report.id === reportId);
    state.activeReportId = reportId;
    if (route.renamed) {
      showRouteNote(t('reports.renamedReport', { title: meta.title }), { transient: true });
    } else {
      clearRouteNote();
    }
    const request = reportRequests.start();
    applyReportFilterVisibility(meta);
    refreshPeriodSteps();
    const historyState = { view: 'reports', report: reportId };
    const historyUrl = reportPath(reportId, reportSearch());
    const historyAction = reportHistoryAction({
      push,
      historyUrl,
      currentUrl: window.location.pathname + window.location.search,
    });
    if (historyAction === 'push') pushHistory(historyState, historyUrl);
    if (historyAction === 'replace') replaceHistory(historyState, historyUrl);
    setCatalogVisible(false);
    els.viewer.classList.add('visible');
    els.viewerTitle.textContent = meta.title;
    if (!reportPeriodIsValid(requestFilters())) {
      // The new start was typed before the new end. The API rejects that range, so say so
      // rather than spending a request on it — and never leave the previous report's
      // numbers standing under this report's title.
      charts.clear();
      loader.stop();
      state.renderedReportId = '';
      els.viewerSubtitle.textContent = `${formatDate(els.start.value)} .. ${formatDate(els.end.value)}`;
      els.content.innerHTML = `<div class="empty compact">${t('reports.periodInvertedMessage')}</div>`;
      els.refresh.disabled = false;
      clearError();
      setApiState(t('reports.periodInverted'), 'warn');
      request.finish();
      return;
    }
    const requestParams = reportParams(meta);
    const cacheKey = reportDataCacheKey(requestParams);
    const previousData = state.reportData.get(cacheKey);
    const refreshPresentation = reportRefreshPresentation(previousData);
    // Refresh dims what is on screen: the cached copy, or the same report under other filters. Anything else
    // (another report, a message, nothing) is cleared and covered by the full loader.
    const loaderMode = refreshPresentation.retainedData || state.renderedReportId === reportId ? 'refresh' : 'first';
    if (refreshPresentation.retainedData) {
      els.viewerSubtitle.textContent = periodSubtitle(refreshPresentation.retainedData, meta);
      renderReportData(els.content, refreshPresentation.retainedData, charts);
      state.renderedReportId = reportId;
    } else {
      els.viewerSubtitle.textContent = t('common.loadingShort');
      if (loaderMode === 'first') {
        charts.clear();
        els.content.replaceChildren();
        state.renderedReportId = '';
      }
    }
    loader.start(loaderMode);
    els.refresh.disabled = true;
    clearError();
    setApiState(
      refreshPresentation.state === 'refreshing' ? t('dash.apiRefreshing') : t('dash.apiLoading'),
      'warn',
    );
    try {
      const payload = await fetchJson('/dashboard/reports/data', requestParams, {
        signal: request.signal,
        retry: reloadActiveReport,
        onSlow: () => showError(t('dash.apiSlowMessage'), { apiStatus: 'slow', retry: reloadActiveReport }),
      });
      if (!request.isCurrent() || state.activeReportId !== reportId) return;
      const data = payload.data;
      rememberReportData(state.reportData, cacheKey, data);
      els.viewerTitle.textContent = data.title || meta.title;
      els.viewerSubtitle.textContent = periodSubtitle(data, meta);
      renderReportData(els.content, data, charts);
      state.renderedReportId = reportId;
      clearError();
      const dataState = reportDataState(data);
      const asked = currentFilters();
      const compareDropped = Boolean(
        state.compareApplies && asked.compare_enabled && !reportComparisonRequest(asked),
      );
      if (compareDropped) {
        // The report is fine; only its comparison was dropped, and dropping it silently
        // would leave the ticked checkbox claiming a comparison that is not on screen.
        setApiState(t('reports.compareDropped'), 'warn');
      } else if (dataState === 'partial') {
        setApiState(t('dash.apiPartial'), 'warn');
      } else if (dataState === 'empty') {
        setApiState(t('dash.apiEmpty'), 'warn');
      } else {
        setApiState(t('dash.apiConnected'), 'ok');
      }
    } catch (error) {
      if (isSupersededRequest(error) || !request.isCurrent()) return;
      charts.clear();
      showError(error.message, { apiStatus: error.apiStatus, retry: reloadActiveReport });
      if (!previousData) {
        state.renderedReportId = '';
        els.viewerSubtitle.textContent = t('common.errorPrefix');
        els.content.innerHTML = `<div class="empty compact">${t('reports.loadFailed')}</div>`;
      } else {
        renderReportData(els.content, previousData, charts);
        state.renderedReportId = reportId;
      }
    } finally {
      if (request.isCurrent()) {
        // Success renders in this same tick, so stopping here is stopping at the render point.
        loader.stop();
        els.refresh.disabled = false;
        request.finish();
      }
    }
  }

  async function loadFromLocation() {
    try {
      if (!(await ensureLoaded())) return;
    } catch (error) {
      showError(error.message, {
        apiStatus: error.apiStatus,
        retry: async () => {
          state.loaded = false;
          await loadFromLocation();
        },
      });
      showCatalog(false);
      return;
    }
    const requested = applyReportParamsFromLocation(els);
    // The preset names the window it arrived with. A link carrying no dates falls back to
    // the default period below, which the preset does not describe.
    state.periodPreset = requested.start_date && requested.end_date
      ? requested.period_preset || ''
      : '';
    setDefaultDates();
    const loaded = comparePeriodOnLoad({
      start: els.start.value,
      end: els.end.value,
      compareStart: requested.compare_start_date,
      compareEnd: requested.compare_end_date,
    });
    autoComparePeriod = loaded.autoPeriod;
    compareWindowIsOurs = loaded.ours;
    syncCompareDefaults();
    syncMonthPicker();
    const requestedCompanyIds = parseIdList(requested.company_ids);
    const requestedStaffIds = parseIdList(requested.staff_ids);
    const showBlockedScope = () => {
      // An earlier openReport (back/forward while it was loading) is still current and would render over this message.
      reportRequests.abort();
      const retry = async () => {
        state.loaded = false;
        await loadFromLocation();
      };
      showError(t('reports.filtersUnavailable'), { apiStatus: 'error', retry });
      const { id: reportId } = resolveReportRoute(reportIdFromLocation(), state.reports);
      const meta = state.reports.find((report) => report.id === reportId);
      if (meta) {
        state.activeReportId = reportId;
        state.renderedReportId = '';
        charts.clear();
        loader.stop();
        // The aborted request skips its finally, which is what re-enables Refresh.
        els.refresh.disabled = false;
        setCatalogVisible(false);
        els.viewer.classList.add('visible');
        els.viewerTitle.textContent = meta.title;
        els.viewerSubtitle.textContent = t('common.errorPrefix');
        els.content.innerHTML = `<div class="empty compact">${t('reports.loadFailed')}</div>`;
      } else {
        showCatalog(false);
      }
    };
    if (!reportScopedFilterAllowsLoad(
      requestedCompanyIds,
      state.branchesLoaded,
      state.branches.map((branch) => branch.id),
    )) {
      showBlockedScope();
      return;
    }
    const expectedBranch = branchKey();
    // A link naming people wins over a level: the two never filter together.
    const staffStatus = await loadStaff(
      requestedStaffIds,
      requestedStaffIds.length || !requested.staff_position_ids ? [] : [{ value: requested.staff_position_ids }],
    );
    if (staffStatus === 'superseded') return;
    if (!reportScopedFilterAllowsLoad(requestedStaffIds, state.staffLoaded, state.staffIds)) {
      showBlockedScope();
      return;
    }
    if (!staffRefreshAllowsDataLoad(staffStatus, expectedBranch, branchKey())) return;
    const reportId = reportIdFromLocation();
    if (reportId) {
      await openReport(reportId, false);
    } else {
      showCatalog(false);
    }
  }

  function resetFilters() {
    els.search.value = '';
    els.group.value = '';
    els.role.value = '';
    els.theme.value = '';
    els.favoritesOnly.checked = false;
    renderCatalog();
  }

  els.search.addEventListener('input', renderCatalog);
  [els.group, els.role, els.theme].forEach((select) => {
    select.addEventListener('change', renderCatalog);
  });
  els.favoritesOnly.addEventListener('change', renderCatalog);
  els.reset.addEventListener('click', resetFilters);
  els.catalog.addEventListener('click', async (event) => {
    const pin = event.target.closest('[data-report-pin]');
    if (pin) {
      const favorites = getFavorites();
      favorites.has(pin.dataset.reportPin) ? favorites.delete(pin.dataset.reportPin) : favorites.add(pin.dataset.reportPin);
      saveFavorites(favorites);
      renderCatalog();
      return;
    }
    const card = event.target.closest('[data-report-id]');
    if (!card) return;
    await openReport(card.dataset.reportId);
  });
  els.viewerBack.addEventListener('click', () => {
    // Walking out of a report drops its error and its status; the catalog is not it.
    // The pill only claims a healthy API when the catalog on screen really did load.
    clearError();
    if (state.loaded) setApiState(t('dash.apiConnected'), 'ok');
    showCatalog();
  });
  els.refresh.addEventListener('click', reloadActiveReport);
  // One table of the open report: the report's title and period caption it, the table's own title says which one.
  els.content.addEventListener('click', (event) => {
    const button = event.target.closest('[data-report-snapshot]');
    const scroll = button?.closest('[data-report-table]')?.querySelector('.reports-table-scroll');
    if (!scroll || scroll.hidden) return;
    const reportTitle = els.viewerTitle.textContent.trim();
    const tableTitle = button.closest('.reports-panel__head').querySelector('h3').textContent.trim();
    const meta = [tableTitle === reportTitle ? '' : tableTitle, els.viewerSubtitle.textContent.trim()]
      .filter(Boolean)
      .join(' · ');
    openTableSnapshot({
      nodes: [scroll],
      title: reportTitle,
      meta,
      fileParts: [reportTitle, tableTitle],
      trigger: button,
    });
  });
  // The report is requested with the staff select as it stands, so the list for the new
  // scope has to settle first: loadStaff may fall back to "all" for an employee absent from it.
  async function reloadWithRefreshedStaff() {
    stepReload.cancel();
    const expectedBranch = branchKey();
    const staffStatus = await loadStaff();
    if (!staffRefreshAllowsDataLoad(staffStatus, expectedBranch, branchKey())) return;
    reloadActiveReport();
  }
  // The staff list reloads for the chosen branches; the chosen people absent from it drop out of the selection.
  els.branch.addEventListener('change', reloadWithRefreshedStaff);
  [els.start, els.end].forEach((input) => {
    input.addEventListener('change', () => {
      state.periodPreset = '';
      syncCompareDefaults();
      syncMonthPicker();
      renderBranches();
      refreshPeriodSteps();
      return reloadWithRefreshedStaff();
    });
  });
  els.month.addEventListener('change', () => {
    const range = monthRange(els.month.value);
    if (!range) return;
    els.start.value = range.start;
    els.end.value = range.end;
    // A whole month is measured against the whole month before it. Left without the
    // preset, a 30-day window would step back 30 days and start on the 2nd.
    state.periodPreset = 'month';
    syncCompareDefaults();
    renderBranches();
    refreshPeriodSteps();
    return reloadWithRefreshedStaff();
  });
  // A half-written window asks for nothing until its other bound is typed in;
  // reportCompareParams is the only gate, so the checkbox is left as the user set it.
  function clearSelection(select) {
    setSelectedValues(select, []);
    refreshSelect(select);
  }
  els.staff.addEventListener('change', () => {
    if (selectedValues(els.staff).length) clearSelection(els.level);
    reloadActiveReport();
  });
  els.level.addEventListener('change', () => {
    if (selectedValues(els.level).length) clearSelection(els.staff);
    reloadActiveReport();
  });
  [els.granularity, els.compareEnabled, els.compareStart, els.compareEnd].forEach((input) => {
    input.addEventListener('change', reloadActiveReport);
  });
  els.dataLabels.addEventListener('click', () => {
    const enabled = els.dataLabels.getAttribute('aria-pressed') !== 'true';
    els.dataLabels.setAttribute('aria-pressed', enabled ? 'true' : 'false');
    charts.setDataLabels(enabled);
  });

  return {
    loadFromLocation,
    clear: ({ keepCatalog = false } = {}) => {
      stepReload.cancel();
      charts.clear();
      loader.stop();
      state.renderedReportId = '';
      state.loaded = false;
      if (!keepCatalog) {
        state.catalogFetched = false;
        state.branchesFetched = false;
        state.reports = [];
        state.branches = [];
      }
      state.branchesLoaded = false;
      state.staffLoaded = false;
      state.staffIds = [];
      state.staffItems = [];
      state.staffParamsKey = null;
      state.activeReportId = '';
      reportRequests.abort();
      staffRequests.abort();
      branchRequests.abort();
      catalogRequests.abort();
    },
  };
}
