import {
  BarController,
  BarElement,
  CategoryScale,
  Chart,
  Filler,
  Legend,
  LinearScale,
  LineController,
  LineElement,
  PointElement,
  Tooltip,
} from 'chart.js';
// Side-effect only: registers the global responsive tick/legend plugin shared with the
// report viewer's charts.js — see chartResponsive.js for how/why it applies before layout.
import './chartResponsive.js';
import { setChartEmptyState } from './chartEmpty.js';
import { chartColor, onChartThemeChange } from './chartTheme.js';
import { chartEmptyState } from './reports/chartSpec.js';
import { enhanceSelect, refreshSelect, setSelectExclusive, syncSelectDisabled } from './customSelect.js';
import { mountJumpNav } from './jumpNav.js';
import { planBoard } from './planBoard.js';
import {
  acquireStartupSession,
  authFetch,
  ensureOnboardingComplete,
  getSelectedPortalAccountId,
  loadCurrentUserQuietly,
  redirectToLogin,
  registerUnsavedWork,
  requiresLogin,
  setSelectedPortalAccountId,
  USER_ADMIN_ROLES,
} from './auth.js';
import {
  fetchJson as sharedFetchJson,
  isSupersededRequest,
  patchJson as sharedPatchJson,
  postJson as sharedPostJson,
  apiKey,
} from './dashboardApi.js';
import {
  canEditKpiGroups,
  decodeSelection,
  groupFilterOptions,
  kpiGroupChanges,
  kpiGroupControls,
  kpiGroupOptions,
  kpiGroupsDraftCells,
  kpiGroupsProblem,
  normalizeGroupTitle,
  groupTitleProblem,
  kpiGroupErrorKey,
  kpiGroupsStateStale,
  planSettingsGroupGone,
  rowCountsAsExtra,
  serviceDraftRestore,
  serviceDraftRows,
  sortedGroups,
  validGroupFilter,
} from './kpiGroups.js';
import {
  createLatestRequestScope,
  filterServiceManagementResult,
  latestServiceManagementTimestamp,
  mergeServiceManagementResult,
  reportSearchParams,
  scopeParams,
  serviceManagementChanges,
  serviceManagementControls,
  serviceManagementLoadAllowed,
  runServiceManagementMutation,
  settleServiceManagementLoad,
  staffRefreshAllowsDataLoad,
} from './dashboardRequestState.js';

import { escapeHtml } from './html.js';
import { mergedStaffTable, spansBranches } from './planStaffTable.js';
import { alignedColumnWidths, unionColumnKeys } from './planTableColumns.js';
import {
  administratorCards,
  appointmentsCards,
  cardsHtml,
  clientsCards,
  formatMetricValue,
  kpiCards,
  revenueCards,
  servicesCards,
  staffBranchCards,
  usesAdministratorSchedule,
  visitCards,
} from './overviewCards.js';
import {
  BRANCH_PLAN_SETTING_FIELDS,
  planSettingsBranchValue,
  planSettingsRowGroups,
  planSettingsGroupField,
  STAFF_PLAN_SETTING_FIELDS_BY_CATEGORY,
  buildPlanSettingsPayload,
  applyPlanSettingsCells,
  isScheduleAttributionDiagnostic,
  planSettingsInputReader,
  planSettingsTypedCells,
} from './planSettings.js';
import {
  filterPlanFactForDisplay,
  hideMoneyPlanMetrics,
  normalizeHiddenPlanMetricCodes,
  setPlanMetricHidden,
} from './planMetricVisibility.js';
import {
  branchToday,
  inputDateValue,
  monthOfRange,
  monthRange,
  monthValue,
  createTrailingTimer,
  insideHorizontalScroller,
  mountPeriodStep,
  shiftPeriod,
  stepUnit,
} from './period.js';
import './periodStep.css';
import { branchesForPeriod } from './reportingWindow.js';
// Shared with Reports: a financials_hidden field (e.g. revenue.service_revenue for the manager
// default, see AGENTS.md) renders as "—" instead of a misleading "0 ₽", and formatDate pins a
// date-only string to local midnight so it does not render a day early west of UTC.
import {
  formatDate,
  formatMoney,
  formatNumber,
  formatValue,
} from './reports/format.js';
import { canEnterManualFacts, entersManualFactsForSelf } from './manualFactAccess.js';
import { canViewBranchPayments } from './branchPaymentsAccess.js';
import { canEnterYandexPay, defaultYandexPayMode, entersYandexPayForSelf } from './yandexPayAccess.js';
import { formatInputNumber } from './manualFactInput.js';
import { createManualEditors } from './manualEditors.js';
import './editorDrafts.css';
import './loader.css';
import './tableSnapshot.css';
import { keepFactRows } from './planSnapshot.js';
import { openTableSnapshot } from './tableSnapshot.js';
import { mountLoader, stopLoaderWithRequest } from './loader.js';
import { bindDraftFlush, createDraftController, fingerprint } from './editorDrafts.js';
import { formatBranchDateTime } from './timestamps.js';
import { administratorsOnly, branchRowTitle, staffOption } from './staffLabel.js';
import {
  canPickLevel,
  chosenLevels,
  levelReportParams,
  levelSelection,
  selectableLevelOptions,
} from './staffLevels.js';
import { idListParam, keepListed, selectedValues, setSelectedValues } from './multiSelect.js';
import { isMultiBranchAdministrator, personalBranchSelection } from './personalScope.js';
import { initReports } from './reports/index.js';
import { applyTranslations, getLocale, mountLanguageSwitcher, roleLabel, t } from './i18n.js';
import {
  createUnsavedChangesGuard,
  editEventChecksDraft,
  editorSaveDockState,
  historyNavigationDecision,
  shouldHandleSameTabNavigation,
} from './unsavedChanges.js';

// Only bar and line charts (line/bar controllers, mixed in the OPZ chart) are used here —
// see reports/charts.js for the doughnut-capable registration the report viewer needs.
// Filler backs the revenue chart's `fill: true`; Legend/Tooltip are relied on implicitly
// (only renderServicesChart turns the legend off) by every chart built in this file.
Chart.register(
  BarController,
  LineController,
  BarElement,
  LineElement,
  PointElement,
  CategoryScale,
  LinearScale,
  Legend,
  Tooltip,
  Filler,
);

document.documentElement.lang = getLocale();
applyTranslations();

const DEMO_AUTOLOGIN = import.meta.env.VITE_DEMO_AUTOLOGIN;
let currentUser = null;

const els = {
  kpi: document.getElementById('kpi'),
  visitMetrics: document.getElementById('visit-metrics'),
  clientsMetrics: document.getElementById('clients-metrics'),
  revenueMetrics: document.getElementById('revenue-metrics'),
  servicesMetrics: document.getElementById('services-metrics'),
  staffPersonalScope: document.getElementById('staff-personal-scope'),
  staffPersonalTitle: document.getElementById('staff-personal-title'),
  staffPersonalDescription: document.getElementById('staff-personal-description'),
  staffAdminMetrics: document.getElementById('staff-admin-metrics'),
  staffAdminOpz: document.getElementById('staff-admin-opz'),
  opzChartPanel: document.getElementById('opz-chart-panel'),
  staffBranchScope: document.getElementById('staff-branch-scope'),
  staffBranchTitle: document.getElementById('staff-branch-title'),
  staffBranchMetrics: document.getElementById('staff-branch-metrics'),
  staffBranchDetails: document.getElementById('staff-branch-details'),
  servicesSection: document.getElementById('services-overview-section'),
  servicesDetails: document.getElementById('services-details'),
  error: document.getElementById('error'),
  apiState: document.getElementById('api-state'),
  syncState: document.getElementById('sync-state'),
  periodLabel: document.getElementById('period-label'),
  revenueMeta: document.getElementById('revenue-meta'),
  appointmentsMeta: document.getElementById('appointments-meta'),
  appointmentsMetrics: document.getElementById('appointments-metrics'),
  appointmentsWarning: document.getElementById('appointments-warning'),
  servicesMeta: document.getElementById('services-meta'),
  extraServicesMeta: document.getElementById('extra-services-meta'),
  planMeta: document.getElementById('plan-meta'),
  tableMeta: document.getElementById('table-meta'),
  planInsights: document.getElementById('plan-insights'),
  shell: document.querySelector('.shell'),
  planFactTable: document.getElementById('plan-fact-table'),
  planSnapshot: document.getElementById('plan-snapshot'),
  planFactTitle: document.getElementById('plan-fact-title'),
  planViewButtons: document.querySelectorAll('[data-plan-view]'),
  planColumnPicker: document.getElementById('plan-column-picker'),
  planColumnToggle: document.getElementById('plan-column-toggle'),
  planColumnMenu: document.getElementById('plan-column-menu'),
  planColumnList: document.getElementById('plan-column-list'),
  planColumnLabel: document.getElementById('plan-column-label'),
  planColumnCount: document.getElementById('plan-column-count'),
  planColumnsHideMoney: document.getElementById('plan-columns-hide-money'),
  planColumnsShowAll: document.getElementById('plan-columns-show-all'),
  reviewFactEditor: document.getElementById('review-fact-editor'),
  reviewFactMeta: document.getElementById('review-fact-meta'),
  reviewFactSelfHint: document.getElementById('review-fact-self-hint'),
  reviewFactSave: document.getElementById('review-fact-save'),
  opzFactEditor: document.getElementById('opz-fact-editor'),
  opzFactMeta: document.getElementById('opz-fact-meta'),
  opzFactSelfHint: document.getElementById('opz-fact-self-hint'),
  opzFactSave: document.getElementById('opz-fact-save'),
  yandexPayEditor: document.getElementById('yandex-pay-editor'),
  yandexPayMeta: document.getElementById('yandex-pay-meta'),
  yandexPayFromHint: document.getElementById('yandex-pay-from-hint'),
  yandexPaySelfHint: document.getElementById('yandex-pay-self-hint'),
  yandexPaySave: document.getElementById('yandex-pay-save'),
  yandexPayMonthlyEditor: document.getElementById('yandex-pay-monthly-editor'),
  yandexPayMonthlyMeta: document.getElementById('yandex-pay-monthly-meta'),
  yandexPayMonthlyFutureHint: document.getElementById('yandex-pay-monthly-future-hint'),
  yandexPayMonthlyDailyHint: document.getElementById('yandex-pay-monthly-daily-hint'),
  yandexPayMonthlySave: document.getElementById('yandex-pay-monthly-save'),
  servicesTable: document.getElementById('services-table'),
  extraServicesTable: document.getElementById('extra-services-table'),
  revenueChart: document.getElementById('revenue-chart'),
  appointmentsChart: document.getElementById('appointments-chart'),
  opzChart: document.getElementById('opz-chart'),
  servicesChart: document.getElementById('services-chart'),
  overviewView: document.getElementById('overview-view'),
  planView: document.getElementById('plan-view'),
  planSettingsView: document.getElementById('plan-settings-view'),
  serviceManagementView: document.getElementById('service-management-view'),
  reviewFactsView: document.getElementById('review-facts-view'),
  opzFactsView: document.getElementById('opz-facts-view'),
  yandexPayView: document.getElementById('yandex-pay-view'),
  yandexPayMonthlyView: document.getElementById('yandex-pay-monthly-view'),
  reportsView: document.getElementById('reports-view'),
  viewLinks: [...document.querySelectorAll('[data-view-link]')],
  planSettingsMonth: document.getElementById('plan-settings-month'),
  planSettingsLoad: document.getElementById('plan-settings-load'),
  planSettingsCopy: document.getElementById('plan-settings-copy'),
  planSettingsReset: document.getElementById('plan-settings-reset'),
  planSettingsSave: document.getElementById('plan-settings-save'),
  planSettingsDirty: document.getElementById('plan-settings-dirty'),
  planSettingsSaved: document.getElementById('plan-settings-saved'),
  planSettingsBranchMeta: document.getElementById('plan-settings-branch-meta'),
  planSettingsStaffMeta: document.getElementById('plan-settings-staff-meta'),
  planSettingsBranches: document.getElementById('plan-settings-branches'),
  planSettingsStaff: document.getElementById('plan-settings-staff'),
  floatingEditorSave: document.getElementById('floating-editor-save'),
  floatingEditorSaveStatus: document.getElementById('floating-editor-save-status'),
  floatingEditorSaveButton: document.getElementById('floating-editor-save-button'),
  serviceFilterBranch: document.getElementById('service-filter-branch'),
  serviceFilterCategory: document.getElementById('service-filter-category'),
  serviceFilterQuery: document.getElementById('service-filter-query'),
  serviceFilterGroup: document.getElementById('service-filter-group'),
  serviceUnreviewedNotice: document.getElementById('service-unreviewed-notice'),
  serviceUnreviewedText: document.getElementById('service-unreviewed-text'),
  serviceUnreviewedShow: document.getElementById('service-unreviewed-show'),
  kpiGroupsPanel: document.getElementById('kpi-groups-panel'),
  kpiGroupsMeta: document.getElementById('kpi-groups-meta'),
  kpiGroupsHint: document.getElementById('kpi-groups-hint'),
  kpiGroupsError: document.getElementById('kpi-groups-error'),
  kpiGroupsTable: document.getElementById('kpi-groups-table'),
  kpiGroupsDirty: document.getElementById('kpi-groups-dirty'),
  kpiGroupsReset: document.getElementById('kpi-groups-reset'),
  kpiGroupsSave: document.getElementById('kpi-groups-save'),
  kpiGroupAddForm: document.getElementById('kpi-group-add-form'),
  kpiGroupAddTitle: document.getElementById('kpi-group-add-title'),
  kpiGroupAddExtra: document.getElementById('kpi-group-add-extra'),
  kpiGroupAddSubmit: document.getElementById('kpi-group-add-submit'),
  serviceFilterLoad: document.getElementById('service-filter-load'),
  serviceCatalogMeta: document.getElementById('service-catalog-meta'),
  serviceCatalogTable: document.getElementById('service-catalog-table'),
  serviceManagementDirty: document.getElementById('service-management-dirty'),
  serviceManagementReset: document.getElementById('service-management-reset'),
  serviceManagementSave: document.getElementById('service-management-save'),
  tenantSwitcher: document.getElementById('tenant-switcher'),
  tenantSelect: document.getElementById('tenant-select'),
  tenantMeta: document.getElementById('tenant-meta'),
  overviewPresetButtons: [...document.querySelectorAll('[data-overview-preset]')],
  compareNote: document.getElementById('overview-compare-note'),
  profileSettingsLink: document.querySelector('#user-profile-link a[href]'),
  unsavedChangesDialog: document.getElementById('unsaved-changes-dialog'),
  unsavedChangesStay: document.getElementById('unsaved-changes-stay'),
};

const filterEls = {
  overview: {
    month: document.getElementById('overview-month'),
    start: document.getElementById('overview-start'),
    end: document.getElementById('overview-end'),
    branch: document.getElementById('overview-branch'),
    staff: document.getElementById('overview-staff'),
    level: document.getElementById('overview-level'),
    load: document.getElementById('overview-load'),
  },
  plan: {
    month: document.getElementById('plan-month'),
    start: document.getElementById('plan-start'),
    end: document.getElementById('plan-end'),
    branch: document.getElementById('plan-branch'),
    staff: document.getElementById('plan-staff'),
    level: document.getElementById('plan-level'),
    load: document.getElementById('plan-load'),
  },
  reviewFacts: {
    day: document.getElementById('review-fact-day'),
    branch: document.getElementById('review-fact-branch'),
    staff: document.getElementById('review-fact-staff'),
    load: document.getElementById('review-fact-load'),
  },
  opzFacts: {
    day: document.getElementById('opz-fact-day'),
    branch: document.getElementById('opz-fact-branch'),
    staff: document.getElementById('opz-fact-staff'),
    load: document.getElementById('opz-fact-load'),
  },
  yandexPay: {
    day: document.getElementById('yandex-pay-day'),
    branch: document.getElementById('yandex-pay-branch'),
    staff: document.getElementById('yandex-pay-staff'),
    load: document.getElementById('yandex-pay-load'),
  },
  // No worker filter: the monthly amount belongs to a branch and a month, not to a person.
  yandexPayMonthly: {
    month: document.getElementById('yandex-pay-monthly-month'),
    branch: document.getElementById('yandex-pay-monthly-branch'),
    load: document.getElementById('yandex-pay-monthly-load'),
  },
};

// Branch, worker and level are multiple selects (empty = all): the change fires when the menu closes, so picking
// several entries costs one reload. The hand-entry editors use them too (their worker list is administrators only).
const MULTI_SELECT_OPTIONS = { commitOnClose: true, clearable: true };
// The hand-entry editors are for administrators: their worker list holds no barbers.
const ADMINISTRATOR_ONLY_FILTERS = () => [filterEls.reviewFacts, filterEls.opzFacts, filterEls.yandexPay];
const customFilterDropdowns = {};
Object.values(filterEls).forEach((filter) => {
  customFilterDropdowns[filter.branch.id] = enhanceSelect(filter.branch, {
    placeholder: t('dash.allBranches'),
    ...MULTI_SELECT_OPTIONS,
  });
  if (filter.staff) {
    customFilterDropdowns[filter.staff.id] = enhanceSelect(filter.staff, {
      placeholder: ADMINISTRATOR_ONLY_FILTERS().includes(filter) ? t('dash.allAdministrators') : t('dash.allWorkers'),
      ...MULTI_SELECT_OPTIONS,
    });
  }
  if (filter.level) {
    customFilterDropdowns[filter.level.id] = enhanceSelect(filter.level, {
      placeholder: t('dash.allLevels'),
      ...MULTI_SELECT_OPTIONS,
    });
  }
});

// The services filters are single selects: one branch, one category, one group.
const serviceFilterDropdowns = [
  [els.serviceFilterBranch, t('dash.allBranches')],
  [els.serviceFilterCategory, t('dash.allCategories')],
  [els.serviceFilterGroup, t('dash.kpiGroupFilterAll')],
].map(([select, placeholder]) => enhanceSelect(select, { placeholder }));

const charts = {
  revenue: null,
  appointments: null,
  opz: null,
  services: null,
  staffPlanGroups: [],
  goodsKpi: null,
};

// Plan/fact metrics live on different scales (money vs counts vs %), so each
// scale gets its own chart to stay readable.
const PLAN_SCALE_GROUPS = [
  // Money metrics differ in magnitude between themselves (revenue vs avg check),
  // so each gets its own chart, laid out in a single row.
  { format: 'money', labelKey: 'dash.scaleMoney', color: 'chart-1', perMetric: true },
  { format: 'number', labelKey: 'dash.scaleCount', color: 'chart-2' },
  { format: 'percent', labelKey: 'dash.scalePercent', color: 'chart-3' },
];

let activeView = 'overview';
const jumpNav = mountJumpNav();
let branchOptions = [];
let planSettingsData = null;
let planSettingsSavedData = null;
let planSettingsSavedSnapshot = '';
let planSettingsDirty = false;
let planSettingsLoadedMonth = '';
let planSettingsSaving = false;
let planSettingsLoading = false;
let serviceManagementData = { rows: [], categories: [], groups: [], unreviewed_count: 0 };
let kpiGroupsData = { groups: [] };
let kpiGroupsSavedSnapshot = '';
let kpiGroupsDirty = false;
let kpiGroupsBusy = false;
let serviceManagementSavedData = null;
let serviceManagementSavedSnapshot = '';
let serviceManagementDirty = false;
let serviceManagementLoading = false;
let serviceManagementMutationPending = false;
// The filters the rows on screen were loaded for; the controls may already show a choice the guard is asking about.
let serviceManagementLoadedParams = null;
let reportsController = null;
let selectedTenant = null;
let retryCurrentView = null;
let currentPlanFactPayload = null;
// Scope line of the rendered plan/fact view; the fact-only snapshot captions itself with it.
let planScopeText = '';
let hiddenPlanMetricCodes = new Set();
// "table" (plan/fact rows) or "board" (plan values only, one column per person); remembered per viewer.
const PLAN_VIEW_KEY = 'portal-plan-fact-view/v1';
const PLAN_VIEW_MODES = ['table', 'board'];
let planViewMode = readPlanViewMode();
// The own staff rows of a personal account holding administrator rows in several branches, once startSession found it: its branch
// and employee selects on the Overview and Plan/fact then hold one choice (applyPersonalBranchDefault). Null for everyone else.
let multiBranchAdministratorRows = null;
const singleBranchViewFilters = () => [filterEls.overview, filterEls.plan];
const loadedStaffFilters = new WeakSet();
// The last staff list each filter received (`/dashboard/staff`).
const staffItemsByFilter = new WeakMap();
const staffRequestScopes = new WeakMap();
const viewRequestScopes = {
  overview: createLatestRequestScope(),
  plan: createLatestRequestScope(),
  planSettings: createLatestRequestScope(),
  serviceManagement: createLatestRequestScope(),
  reviewFacts: createLatestRequestScope(),
  opzFacts: createLatestRequestScope(),
  yandexPayFacts: createLatestRequestScope(),
  yandexPayMonthly: createLatestRequestScope(),
  branches: createLatestRequestScope(),
  syncStatus: createLatestRequestScope(),
};
const viewsWithData = new Set();
// One loading indicator per data view, drawn into the placeholder that follows the view's controls.
const viewLoaders = Object.fromEntries(Object.entries({
  overview: els.overviewView,
  plan: els.planView,
  planSettings: els.planSettingsView,
  serviceManagement: els.serviceManagementView,
  reviewFacts: els.reviewFactsView,
  opzFacts: els.opzFactsView,
  yandexPayFacts: els.yandexPayView,
  yandexPayMonthly: els.yandexPayMonthlyView,
}).map(([view, viewEl]) => [view, mountLoader(viewEl.querySelector(':scope > .view-loader'), { t })]));
const HISTORY_POSITION_KEY = 'dashboardPosition';
let historyPosition = 0;
let currentHistoryUrl = window.location.href;
let suppressedHistoryTraversal = null;
let handlingHistoryNavigation = false;
let historyCorrectionPromise = null;
let unsavedDialogResolve = null;

function showUnsavedChangesDialog() {
  if (!els.unsavedChangesDialog || typeof els.unsavedChangesDialog.showModal !== 'function') {
    return Promise.resolve(window.confirm(t('dash.unsavedChangesMessage')));
  }
  const trigger = document.activeElement;
  els.unsavedChangesDialog.returnValue = 'stay';
  els.unsavedChangesDialog.showModal();
  queueMicrotask(() => els.unsavedChangesStay?.focus());
  return new Promise((resolve) => {
    unsavedDialogResolve = (shouldLeave) => {
      if (!shouldLeave && trigger instanceof HTMLElement) trigger.focus();
      resolve(shouldLeave);
    };
  });
}

function finishUnsavedChangesDialog() {
  const resolve = unsavedDialogResolve;
  unsavedDialogResolve = null;
  resolve?.(els.unsavedChangesDialog.returnValue === 'leave');
}

function hasProtectedDirtyChanges() {
  return (
    (activeView === 'planSettings' && planSettingsDirty)
    || (activeView === 'serviceManagement' && (serviceManagementDirty || kpiGroupsDirty))
    || Boolean(manualEditors.byView[activeView]?.dirty)
  );
}

function protectedSavePending() {
  return (
    (activeView === 'planSettings' && planSettingsSaving)
    || (activeView === 'serviceManagement' && (serviceManagementMutationPending || kpiGroupsBusy))
    || Boolean(manualEditors.byView[activeView]?.saving)
  );
}

function discardProtectedChanges() {
  if (activeView === 'planSettings') resetPlanSettingsToSaved();
  if (activeView === 'serviceManagement') {
    resetServiceManagementToSaved();
    resetKpiGroupsToSaved();
  }
  manualEditors.byView[activeView]?.discard();
}

const protectedChangesGuard = createUnsavedChangesGuard({
  isDirty: hasProtectedDirtyChanges,
  isBlocked: protectedSavePending,
  confirmLeave: showUnsavedChangesDialog,
  onDiscard: discardProtectedChanges,
});

// Unsaved input survives a reload or a session that ended under the page (sessionStorage, this tab only). The key
// carries the person and the tenant, so another login never sees it; demo has no editors to draft.
const editorDrafts = createDraftController({
  identity: () => {
    if (currentUser?.is_demo) return null;
    if (!currentUser && !apiKey) return null;
    const accountId = currentUser?.role === 'platform_admin' || !currentUser
      ? getSelectedPortalAccountId()
      : currentUser.portal_account_id;
    return { userId: currentUser?.id ?? 'api-key', accountId: accountId ?? '' };
  },
});
bindDraftFlush(editorDrafts);

const manualEditors = createManualEditors({
  els,
  filterEls,
  host: {
    drafts: editorDrafts,
    fetchJson,
    postJson,
    beginViewRequest,
    clearError,
    showError,
    setApiState,
    setFilterLoading,
    setLoadedApiState,
    loadSyncStatus,
    // The editors only ever add to it; here that also lifts the loader at the render point.
    viewsWithData: { add: markViewLoaded },
    isSupersededRequest,
    updateFloatingEditorSave,
    refreshStaffForBranch,
    refilterForPeriod,
    guard: protectedChangesGuard,
    filterDropdowns: customFilterDropdowns,
  },
});

function updateFloatingEditorSave() {
  const state = editorSaveDockState({
    activeView,
    planSettingsDirty,
    planSettingsSaving,
    reviewFactDirty: manualEditors.review.dirty,
    reviewFactSaving: manualEditors.review.saving,
    opzFactDirty: manualEditors.opz.dirty,
    opzFactSaving: manualEditors.opz.saving,
    yandexPayDirty: manualEditors.yandex.dirty,
    yandexPaySaving: manualEditors.yandex.saving,
    yandexPayMonthlyDirty: manualEditors.monthly.dirty,
    yandexPayMonthlySaving: manualEditors.monthly.saving,
    serviceManagementDirty: serviceManagementDirty || kpiGroupsDirty,
    serviceManagementSaving: serviceManagementMutationPending || kpiGroupsBusy,
    isDemo: document.body.classList.contains('demo-mode'),
  });
  els.floatingEditorSave.hidden = !state.visible;
  document.body.classList.toggle('floating-editor-save-visible', state.visible);
  if (!state.visible) return;
  els.floatingEditorSaveStatus.textContent = t('dash.unsavedChanges');
  // Rows of one month with the picker already on another: saving then would write the wrong month.
  els.floatingEditorSaveButton.disabled = state.saving
    || (activeView === 'planSettings' && planSettingsLoading)
    || (activeView === 'serviceManagement' && serviceManagementLoading);
  els.floatingEditorSaveButton.textContent = state.saving ? t('common.saving') : t('dash.saveChanges');
}

function runDashboardNavigation(action) {
  return protectedChangesGuard.run(action);
}

function dashboardPath(view) {
  const paths = {
    overview: '/#overview',
    plan: '/#plan-fact',
    planSettings: '/#plan-settings',
    serviceManagement: '/#services',
    reviewFacts: '/#review-facts',
    opzFacts: '/#opz-facts',
    yandexPayFacts: '/#yandex-pay-daily',
    yandexPayMonthly: '/#yandex-pay-monthly',
    reports: '/reports',
  };
  return paths[view] || paths.overview;
}

function replaceDashboardHistory(state, url = window.location.href) {
  history.replaceState({
    ...(history.state || {}),
    ...state,
    [HISTORY_POSITION_KEY]: historyPosition,
  }, '', url);
  currentHistoryUrl = new URL(url, window.location.href).href;
}

function pushDashboardHistory(state, url) {
  historyPosition += 1;
  history.pushState({ ...state, [HISTORY_POSITION_KEY]: historyPosition }, '', url);
  currentHistoryUrl = new URL(url, window.location.href).href;
}

function restoreHistoryPosition(delta) {
  if (!delta) return Promise.resolve();
  return new Promise((resolve) => {
    suppressedHistoryTraversal = {
      expectedPosition: historyPosition,
      resolve,
    };
    history.go(delta);
  });
}

els.unsavedChangesDialog?.addEventListener('close', finishUnsavedChangesDialog);
els.unsavedChangesDialog?.addEventListener('cancel', (event) => {
  event.preventDefault();
  els.unsavedChangesDialog.close('stay');
});
els.unsavedChangesDialog?.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') return;
  event.preventDefault();
  event.stopPropagation();
  els.unsavedChangesDialog.close('stay');
});
els.unsavedChangesDialog?.addEventListener('click', (event) => {
  if (event.target === els.unsavedChangesDialog) els.unsavedChangesDialog.close('stay');
});

// Whatever the editors hold that is not on the server yet. The session layer asks before it wipes the
// page for a dead session, and the beforeunload guard asks before the tab closes.
function hasUnsavedEditorWork() {
  return planSettingsDirty
    || planSettingsSaving
    || Object.values(manualEditors.byView).some((editor) => editor.dirty || editor.saving)
    || serviceManagementDirty
    || serviceManagementMutationPending
    || kpiGroupsDirty
    || kpiGroupsBusy;
}
registerUnsavedWork(hasUnsavedEditorWork);

// The page is being torn down on purpose (logout, session ended, another user): the browser's
// "leave this site?" prompt would only block the redirect, and the input is already preserved.
let sessionLeaving = false;
window.addEventListener('portal:session-transition', () => {
  sessionLeaving = true;
  Object.values(viewRequestScopes).forEach((scope) => scope.abort());
  Object.values(viewLoaders).forEach((loader) => loader.stop());
  reportsController?.clear();
  currentPlanFactPayload = null;
  hiddenPlanMetricCodes = new Set();
  setPlanColumnPickerOpen(false);
  renderPlanColumnPicker();
});

const SETTINGS_ADMIN_ROLES = new Set(USER_ADMIN_ROLES);
const SETTINGS_VIEWS = new Set(['planSettings', 'serviceManagement']);
// Manual facts are not settings: a staff member enters their own value and the branch
// manager corrects it, so these two tabs follow the server-side scope instead of the role.
const MANUAL_FACT_VIEWS = new Set(['reviewFacts', 'opzFacts']);
// Branch-wide money by payment form (the monthly Yandex Pay entry): not a settings tab and not a per-person fact, so
// it has its own server-side flag (`branch_payments_access`) and not even every manual-fact role has it.
const BRANCH_PAYMENT_VIEWS = new Set(['yandexPayMonthly']);
// The daily Yandex Pay entry is per administrator: the server's `yandex_pay_scope` says who enters and for whom.
const YANDEX_PAY_VIEWS = new Set(['yandexPayFacts']);
// One «Яндекс Пэй» tab over both editors (by day and the monthly sums before the cutover); a switch inside picks one.
const YANDEX_PAY_TAB = 'yandexPay';
const YANDEX_PAY_MODE_VIEWS = { daily: 'yandexPayFacts', monthly: 'yandexPayMonthly' };
// Hidden by the owner on 22.11.2026 (nobody entered extra OPZ in November): only the interface goes, the editor, its API
// and the values already entered (they still count in reports) stay.
const HIDDEN_VIEWS = new Set(['opzFacts']);

function hasSettingsAdminAccess() {
  if (apiKey && !currentUser) return true;
  return SETTINGS_ADMIN_ROLES.has(currentUser?.role);
}

function manualFactAccessOptions() {
  return { hasApiKey: Boolean(apiKey) };
}

function hasManualFactAccess() {
  return canEnterManualFacts(currentUser, manualFactAccessOptions());
}

function hasBranchPaymentsAccess() {
  return canViewBranchPayments(currentUser, manualFactAccessOptions());
}

function hasYandexPayAccess() {
  return canEnterYandexPay(currentUser, manualFactAccessOptions());
}

function canAccessView(view) {
  if (HIDDEN_VIEWS.has(view)) return false;
  if (view === YANDEX_PAY_TAB) return canAccessView(defaultYandexPayView());
  if (MANUAL_FACT_VIEWS.has(view)) return hasManualFactAccess();
  if (YANDEX_PAY_VIEWS.has(view)) return hasYandexPayAccess();
  if (BRANCH_PAYMENT_VIEWS.has(view)) return hasBranchPaymentsAccess();
  return !SETTINGS_VIEWS.has(view) || hasSettingsAdminAccess();
}

function defaultYandexPayView() {
  const mode = defaultYandexPayMode({
    daily: canAccessView(YANDEX_PAY_MODE_VIEWS.daily),
    monthly: canAccessView(YANDEX_PAY_MODE_VIEWS.monthly),
    today: inputDateValue(branchToday()),
    dailyFrom: currentUser?.yandex_pay_daily_from || null,
  });
  return YANDEX_PAY_MODE_VIEWS[mode];
}

function isYandexPayView(view) {
  return Object.values(YANDEX_PAY_MODE_VIEWS).includes(view);
}

// The tab, or a Yandex Pay editor this person may not open (an old link), lands on the editor they may.
function accessibleView(view) {
  if (view === YANDEX_PAY_TAB || (isYandexPayView(view) && !canAccessView(view))) view = defaultYandexPayView();
  return canAccessView(view) ? view : 'overview';
}

function setViewLinksHidden(view, hidden) {
  els.viewLinks
    .filter((link) => link.dataset.viewLink === view)
    .forEach((link) => {
      link.hidden = hidden;
    });
}

function applyDashboardPermissions() {
  const hideSettings = !hasSettingsAdminAccess();
  SETTINGS_VIEWS.forEach((view) => setViewLinksHidden(view, hideSettings));
  els.planSettingsView.hidden = hideSettings;
  els.serviceManagementView.hidden = hideSettings;
  MANUAL_FACT_VIEWS.forEach((view) => setViewLinksHidden(view, !canAccessView(view)));
  els.reviewFactsView.hidden = !canAccessView('reviewFacts');
  els.opzFactsView.hidden = !canAccessView('opzFacts');
  const hideBranchPayments = !hasBranchPaymentsAccess();
  BRANCH_PAYMENT_VIEWS.forEach((view) => setViewLinksHidden(view, hideBranchPayments));
  els.yandexPayMonthlyView.hidden = hideBranchPayments;
  const hideYandexPay = !hasYandexPayAccess();
  YANDEX_PAY_VIEWS.forEach((view) => setViewLinksHidden(view, hideYandexPay));
  els.yandexPayView.hidden = hideYandexPay;
  setViewLinksHidden(YANDEX_PAY_TAB, hideYandexPay && hideBranchPayments);
  // The switch between the two editors exists only for someone who may open both.
  document.querySelectorAll('[data-yandex-pay-modes]').forEach((node) => {
    node.hidden = hideYandexPay || hideBranchPayments;
  });
  applyManualFactSelfScope();
}

// Reporting for yourself leaves nobody to pick from, so the worker filter goes away.
function applyManualFactSelfScope() {
  const selfOnly = entersManualFactsForSelf(currentUser, manualFactAccessOptions());
  [filterEls.reviewFacts, filterEls.opzFacts].forEach((filter) => {
    const label = filter.staff.closest('label');
    if (label) label.hidden = selfOnly;
  });
  els.reviewFactSelfHint.hidden = !selfOnly;
  els.opzFactSelfHint.hidden = !selfOnly;
  const yandexSelfOnly = entersYandexPayForSelf(currentUser, manualFactAccessOptions());
  const yandexStaffLabel = filterEls.yandexPay.staff.closest('label');
  if (yandexStaffLabel) yandexStaffLabel.hidden = yandexSelfOnly;
  els.yandexPaySelfHint.hidden = !yandexSelfOnly;
}

function setOverviewSectionHidden(section, hidden) {
  document.querySelectorAll(`[data-overview-section="${section}"]`).forEach((node) => {
    node.hidden = hidden;
  });
}

function applyFinancialVisibility(summary) {
  const financialsHidden = Boolean(summary?.financials_hidden);
  // An administrator's sections by master contradict his own block: he is rarely the master of a visit.
  const administrator = usesAdministratorSchedule(summary);
  setOverviewSectionHidden('revenue', financialsHidden || administrator);
  // Without the revenue metric the section keeps its count cards (services and goods sold); the panels below them
  // are all money (charts and tables of revenue), so they go, and a section left with no card goes entirely.
  setOverviewSectionHidden('services', administrator || (financialsHidden && !servicesCards(summary).cards.length));
  els.servicesDetails.hidden = financialsHidden;
  setOverviewSectionHidden('appointments', administrator);
  setOverviewSectionHidden('clients', administrator);
  els.kpi.hidden = administrator;
}

function setApiState(text, kind = 'warn') {
  els.apiState.textContent = text;
  els.apiState.className = `pill ${kind}`;
}

function setApiStatus(status) {
  const states = {
    loading: [t('dash.apiLoading'), 'warn'],
    refreshing: [t('dash.apiRefreshing'), 'warn'],
    slow: [t('dash.apiSlow'), 'warn'],
    partial: [t('dash.apiPartial'), 'warn'],
    empty: [t('dash.apiEmpty'), 'warn'],
    ready: [t('dash.apiConnected'), 'ok'],
    auth_required: [t('dash.apiAuthRequired'), 'warn'],
    forbidden: [t('dash.apiForbidden'), 'error'],
    timeout: [t('dash.apiTimeout'), 'error'],
    server_error: [t('dash.apiServerError'), 'error'],
    error: [t('dash.apiError'), 'error'],
  };
  const [label, kind] = states[status] || states.error;
  setApiState(label, kind);
}

function setErrorMessage(message, retry = null) {
  els.error.textContent = message;
  retryCurrentView = retry;
  if (retry) {
    const action = document.createElement('button');
    action.type = 'button';
    action.className = 'alert__retry';
    action.textContent = t('dash.retry');
    action.addEventListener('click', () => retry());
    els.error.appendChild(document.createTextNode(' '));
    els.error.appendChild(action);
  }
  els.error.classList.add('visible');
}

function showError(message, { apiStatus = 'error', retry = null } = {}) {
  setErrorMessage(message, retry);
  setApiStatus(apiStatus);
}

function showSlowNotice(retry = null) {
  setErrorMessage(t('dash.apiSlowMessage'), retry);
  setApiStatus('slow');
}

function clearError() {
  els.error.textContent = '';
  els.error.classList.remove('visible');
  retryCurrentView = null;
}

function requestScopeForStaff(filter) {
  if (!staffRequestScopes.has(filter)) staffRequestScopes.set(filter, createLatestRequestScope());
  return staffRequestScopes.get(filter);
}

function beginViewRequest(view) {
  const request = viewRequestScopes[view].start();
  const hasData = viewsWithData.has(view);
  setApiStatus(hasData ? 'refreshing' : 'loading');
  viewLoaders[view]?.start(hasData ? 'refresh' : 'first');
  // A successful load lifts the loader at its render point (markViewLoaded), before it waits for sync_status. Every
  // other way a current request ends — error, superseded error, early return — passes through finish().
  return stopLoaderWithRequest(request, () => viewLoaders[view]?.stop());
}

// The view's data is on screen: later loads refresh over it, and its loader stops.
function markViewLoaded(view) {
  viewsWithData.add(view);
  viewLoaders[view]?.stop();
}

function setLoadedApiState(data, { empty = false } = {}) {
  const appointmentsStatus = data?.summary?.appointments_breakdown?.source_status;
  const summaryStatus = data?.summary?.source_status;
  if (data?.source_status === 'partial' || summaryStatus === 'partial' || appointmentsStatus === 'unavailable') {
    setApiStatus('partial');
  } else {
    setApiStatus(empty ? 'empty' : 'ready');
  }
}

function showFilterWarning(input, message, retry) {
  const host = input?.closest('label') || input?.parentElement;
  if (!host) return;
  let warning = host.querySelector(':scope > .filter-load-warning');
  if (!warning) {
    warning = document.createElement('span');
    warning.className = 'filter-load-warning';
    host.appendChild(warning);
  }
  warning.textContent = message;
  if (retry) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = t('dash.retry');
    button.addEventListener('click', retry);
    warning.appendChild(document.createTextNode(' '));
    warning.appendChild(button);
  }
}

function clearFilterWarning(input) {
  const host = input?.closest('label') || input?.parentElement;
  host?.querySelector(':scope > .filter-load-warning')?.remove();
}

function requestOptions(options = {}) {
  return {
    ...options,
    onSlow: () => showSlowNotice(options.retry || retryCurrentView),
  };
}

function fetchJson(path, params, options = {}) {
  return sharedFetchJson(path, params, requestOptions(options));
}

function postJson(path, body, options = {}) {
  return sharedPostJson(path, body, requestOptions(options));
}

function patchJson(path, body, options = {}) {
  return sharedPatchJson(path, body, requestOptions(options));
}

function defaultDates(filter) {
  const now = branchToday();
  const start = new Date(now.getFullYear(), now.getMonth(), 1);
  filter.end.value = inputDateValue(now);
  filter.start.value = inputDateValue(start);
  filter.month.value = monthOfRange(filter.start.value, filter.end.value, now);
}

/**
 * Move a period onto the month its picker holds.
 *
 * Returns false for a half-typed month, which leaves the period where it was rather
 * than reloading the view against a window nobody asked for.
 */
function applyFilterMonth(filter) {
  const range = monthRange(filter.month.value);
  if (!range) return false;
  filter.start.value = range.start;
  filter.end.value = range.end;
  return true;
}

function setManualFactDefaults() {
  const day = inputDateValue(branchToday());
  filterEls.reviewFacts.day.value = day;
  filterEls.opzFacts.day.value = day;
  filterEls.yandexPay.day.value = day;
  filterEls.yandexPayMonthly.month.value = monthValue(branchToday());
  limitManualFactPeriods();
}

// A day or month that has not started has nothing to enter; the server refuses it too. Read per
// activation: a tab left open across midnight would otherwise keep the old limit.
function limitManualFactPeriods() {
  filterEls.reviewFacts.day.max = inputDateValue(branchToday());
  filterEls.opzFacts.day.max = inputDateValue(branchToday());
  filterEls.yandexPay.day.max = inputDateValue(branchToday());
  filterEls.yandexPayMonthly.month.max = monthValue(branchToday());
}

function overviewPresetRange(preset) {
  const end = branchToday();
  const start = new Date(end);
  if (preset === 'week') {
    const day = start.getDay() || 7;
    start.setDate(start.getDate() - day + 1);
  } else if (preset === 'month') {
    start.setDate(1);
  } else if (preset === 'quarter') {
    start.setMonth(Math.floor(start.getMonth() / 3) * 3, 1);
  } else if (preset === 'year') {
    start.setMonth(0, 1);
  }
  return { start, end };
}

// Which preset the Overview window came from; the backend picks its baseline from it.
// Kept here rather than read back off the buttons, because a month chosen in the picker
// keeps the month-over-month baseline while no button is lit: September measured against
// the 30 days before it would start on 2 August and drop that month's first day.
// Empty once the dates are edited by hand, and an empty param is dropped from the query.
let overviewPreset = 'month';

function highlightOverviewPreset(preset) {
  els.overviewPresetButtons.forEach((button) => {
    button.classList.toggle('active', button.dataset.overviewPreset === preset);
  });
}

/**
 * Rebuild the branch and employee lists for the period a filter now holds.
 *
 * The employee list is scoped by the same window, so it is stale the moment the period moves: a branch
 * that left takes its people out of the filter with it, and the selected employee may go too. A view
 * that loads for the new period therefore waits for the list — a request sent first would carry the old
 * employee while the selector already reads "all". Resolves false when a newer rebuild took over.
 */
async function refilterForPeriod(filter) {
  renderBranchOptions(filter);
  if (!filter.staff) return true;
  const status = await loadStaff(filter, { force: true });
  return staffRefreshAllowsDataLoad(status, '', '', filterForView(activeView) === filter);
}

function setOverviewPreset(preset) {
  const filter = filterEls.overview;
  const range = overviewPresetRange(preset);
  filter.start.value = inputDateValue(range.start);
  filter.end.value = inputDateValue(range.end);
  overviewPreset = preset;
  highlightOverviewPreset(preset);
  // Only the month button picks a month; the shorter presets can land on the same window
  // by accident (a quarter opening today, in its first month) without meaning one.
  filter.month.value = preset === 'month'
    ? monthOfRange(filter.start.value, filter.end.value)
    : '';
}

/** The period is no longer the one a preset or the month picker chose. */
function clearOverviewPeriodChoice() {
  overviewPreset = '';
  highlightOverviewPreset('');
  filterEls.overview.month.value = '';
}

function currentMonthValue() {
  return monthValue(branchToday());
}

function previousMonthValue(month) {
  const [year, monthNumber] = String(month || currentMonthValue()).split('-').map(Number);
  return monthValue(new Date(year, monthNumber - 2, 1));
}

// `levelFilter` is the summary's `level_filter`: under it only a report that can filter by role gets a link, and
// it carries the role. Null means no link at all.
function overviewReportUrl(reportId, levelFilter) {
  const levelParams = levelReportParams(reportId, levelFilter);
  if (!levelParams) return null;
  const filter = filterEls.overview;
  const params = reportSearchParams({
    ...levelParams,
    start_date: filter.start.value,
    end_date: filter.end.value,
    company_ids: idListParam(selectedValues(filter.branch)),
    staff_ids: idListParam(selectedValues(filter.staff)),
    granularity: 'month',
    // The report recomputes the same new/repeat deltas, so it has to measure against the
    // same baseline as the card that links to it.
    period_preset: overviewPreset,
  });
  return `/reports/${encodeURIComponent(reportId)}?${params.toString()}`;
}

function renderCards(target, cards) {
  target.innerHTML = cardsHtml(cards);
}

function renderKpi(summary) {
  renderCards(els.kpi, kpiCards(summary));
}

// Where the OPZ chart lives when the Appointments section is not shown (an administrator selected).
const opzChartHome = els.opzChartPanel.parentElement;

// A role filter names its group where a chosen person would be named; the server never combines it with a person.
function renderGroupScope(title, description) {
  els.staffPersonalScope.hidden = false;
  els.staffPersonalScope.removeAttribute('data-jump-target');
  els.staffAdminMetrics.hidden = true;
  els.staffAdminOpz.hidden = true;
  opzChartHome.appendChild(els.opzChartPanel);
  els.staffPersonalTitle.textContent = title;
  els.staffPersonalDescription.textContent = description;
}

function renderLevelScope(levelFilter) {
  renderGroupScope(
    t('dash.levelScope', {
      title: (levelFilter.titles || []).join(', ') || t('dash.level'),
      count: formatNumber(levelFilter.staff_count ?? 0),
    }),
    t('dash.levelScopeDescription'),
  );
}

// Several chosen people are one group, as a role is: the title counts them, the server's echo says how many it found.
function renderStaffGroupScope(staffFilter, chosenCount) {
  renderGroupScope(
    t('dash.staffGroupScope', { count: formatNumber(staffFilter?.staff_count ?? chosenCount) }),
    t('dash.staffGroupScopeDescription'),
  );
}

// A personal account on an administrator row is clamped to it without choosing it: the server answers in administrator mode and
// the page names them from the one row their list holds. `null` for everyone else (a chosen person comes from the select).
function personalAdministratorName(summary) {
  if (canPickLevel(currentUser) || !usesAdministratorSchedule(summary)) return null;
  const rows = staffItemsByFilter.get(filterEls.overview) || [];
  return rows.length === 1 ? rows[0].name : t('dash.worker');
}

function renderStaffPersonalScope(summary) {
  const selectedOptions = Array.from(filterEls.overview.staff.selectedOptions);
  // A group the server clamps a personal role to (its own rows in several branches) is not a choice: no «chosen» title.
  if (selectedOptions.length > 1) {
    renderStaffGroupScope(summary.staff_filter, selectedOptions.length);
    return;
  }
  const selectedOption = selectedOptions[0];
  const ownName = selectedOption ? null : personalAdministratorName(summary);
  const hasSelectedStaff = Boolean(selectedOption) || ownName !== null;
  if (!hasSelectedStaff && summary.level_filter) {
    renderLevelScope(summary.level_filter);
    return;
  }
  const administrator = hasSelectedStaff && usesAdministratorSchedule(summary);
  els.staffPersonalScope.hidden = !hasSelectedStaff;
  // The block gets a jump-nav entry only when it holds cards; for a barber it is a heading over the sections below.
  if (administrator) els.staffPersonalScope.setAttribute('data-jump-target', 'overview-personal');
  else els.staffPersonalScope.removeAttribute('data-jump-target');
  els.staffAdminMetrics.hidden = !administrator;
  els.staffAdminOpz.hidden = !administrator;
  (administrator ? els.staffAdminOpz : opzChartHome).appendChild(els.opzChartPanel);
  if (!hasSelectedStaff) return;
  const name = selectedOption?.dataset.name || ownName || t('dash.worker');
  els.staffPersonalTitle.textContent = t(administrator ? 'dash.administratorMetricsTitle' : 'dash.personalMetricsTitle', {
    name,
  });
  els.staffPersonalDescription.textContent = t(
    administrator ? 'dash.administratorMetricsDescription' : 'dash.personalMetricsDescription',
  );
  if (!administrator) return;
  const { cards, columnCount } = administratorCards(summary);
  els.staffAdminMetrics.style.setProperty('--metric-columns', String(columnCount));
  renderCards(els.staffAdminMetrics, cards);
}

function renderStaffBranchMetrics(summary) {
  const isBranchScope = usesAdministratorSchedule(summary);
  const detailsParent = isBranchScope && !summary.financials_hidden
    ? els.staffBranchDetails
    : els.servicesSection;
  if (els.servicesDetails.parentElement !== detailsParent) {
    detailsParent.appendChild(els.servicesDetails);
  }
  els.staffBranchScope.hidden = !isBranchScope;
  // The branch's extras during his shifts would contradict the ones credited to him in his personal block.
  els.extraServicesTable.closest('.panel').hidden = isBranchScope;
  if (!isBranchScope) {
    renderCards(els.staffBranchMetrics, []);
    return;
  }

  const selectedStaff = filterEls.overview.staff.selectedOptions[0]?.dataset.name
    || personalAdministratorName(summary)
    || t('dash.worker');
  els.staffBranchTitle.textContent = t('dash.branchShiftMetricsTitle', { name: selectedStaff });
  renderCards(els.staffBranchMetrics, staffBranchCards(summary));
}

function renderRevenueMetrics(summary) {
  renderCards(els.revenueMetrics, revenueCards(summary));
}

function renderServicesMetrics(summary) {
  const { cards, columnCount } = servicesCards(summary);
  els.servicesMetrics.style.setProperty('--metric-columns', String(columnCount));
  renderCards(els.servicesMetrics, cards);
}

function renderVisitMetrics(summary) {
  const cards = visitCards(summary);
  els.visitMetrics.style.setProperty('--metric-columns', String(Math.max(4, cards.length)));
  renderCards(els.visitMetrics, cards);
}

function renderClientsMetrics(summary) {
  renderCards(els.clientsMetrics, clientsCards(summary, (reportId) => overviewReportUrl(reportId, summary.level_filter)));
}

function renderAppointmentsMetrics(summary) {
  const { cards, notice } = appointmentsCards(summary);
  renderCards(els.appointmentsMetrics, cards);
  els.appointmentsWarning.textContent = notice;
  els.appointmentsWarning.classList.toggle('visible', Boolean(notice));
}

// How to draw each live chart again from the data it was last drawn with: a theme change rebuilds them
// (colours are resolved when a chart is built), and a chart in a hidden view is rebuilt too, so it is right when shown.
const chartRedraws = new Map();

function dropChartInstance(name) {
  if (charts[name]) {
    charts[name].destroy();
    charts[name] = null;
  }
}

function destroyChart(name) {
  chartRedraws.delete(name);
  dropChartInstance(name);
}

onChartThemeChange(() => [...chartRedraws.values()].forEach((redraw) => redraw()));

// True when there is nothing to draw: the note is shown instead and any previous chart is gone.
function chartIsEmpty(name, canvas, labels, datasets) {
  const state = chartEmptyState(labels, datasets);
  setChartEmptyState(canvas, state);
  if (state) dropChartInstance(name);
  return Boolean(state);
}

function renderRevenueChart(daily) {
  destroyChart('revenue');
  chartRedraws.set('revenue', () => renderRevenueChart(daily));
  if (chartIsEmpty('revenue', els.revenueChart, daily.map((item) => item.date), [{ data: daily.map((item) => item.revenue) }])) return;
  charts.revenue = new Chart(els.revenueChart, {
    type: 'line',
    data: {
      labels: daily.map((item) => item.date),
      datasets: [
        {
          label: t('dash.revenue'),
          data: daily.map((item) => item.revenue),
          borderColor: chartColor('chart-1'),
          backgroundColor: chartColor('chart-fill'),
          fill: true,
          tension: 0.28,
          pointRadius: 2,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        y: {
          beginAtZero: true,
          ticks: { callback: (value) => formatMoney(value).replace(' ₽', '') },
        },
      },
      plugins: {
        tooltip: {
          callbacks: { label: (ctx) => ` ${formatMoney(ctx.parsed.y)}` },
        },
      },
    },
  });
}

function renderAppointmentsChart(daily) {
  destroyChart('appointments');
  chartRedraws.set('appointments', () => renderAppointmentsChart(daily));
  if (chartIsEmpty('appointments', els.appointmentsChart, daily.map((item) => item.date), [{ data: daily.map((item) => item.appointments) }])) return;
  charts.appointments = new Chart(els.appointmentsChart, {
    type: 'bar',
    data: {
      labels: daily.map((item) => item.date),
      datasets: [
        {
          label: t('dash.appointments'),
          data: daily.map((item) => item.appointments),
          backgroundColor: chartColor('chart-2'),
          borderRadius: 4,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { y: { beginAtZero: true } },
    },
  });
}

function renderOpzChart(daily) {
  destroyChart('opz');
  chartRedraws.set('opz', () => renderOpzChart(daily));
  if (chartIsEmpty('opz', els.opzChart, daily.map((item) => item.date), [
    { data: daily.map((item) => item.opz_qty || 0) },
    { data: daily.map((item) => item.opz_pct || 0) },
  ])) return;
  charts.opz = new Chart(els.opzChart, {
    type: 'bar',
    data: {
      labels: daily.map((item) => item.date),
      datasets: [
        {
          label: t('dash.cardOpzQty'),
          data: daily.map((item) => item.opz_qty || 0),
          backgroundColor: chartColor('chart-opz-bar'),
          borderRadius: 4,
          yAxisID: 'y',
        },
        {
          type: 'line',
          label: t('dash.completedVisitShare'),
          data: daily.map((item) => item.opz_pct || 0),
          borderColor: chartColor('chart-opz-line'),
          backgroundColor: chartColor('chart-opz-line'),
          tension: 0.25,
          pointRadius: 2,
          yAxisID: 'y1',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        tooltip: {
          callbacks: {
            // The share is a percent with one decimal ("33,3%"), the count a whole number.
            label: (ctx) => ` ${ctx.dataset.label}: ${formatValue(ctx.parsed.y, ctx.dataset.yAxisID === 'y1' ? 'percent' : 'number')}`,
          },
        },
      },
      scales: {
        y: { beginAtZero: true, title: { display: true, text: t('dash.opzShort') } },
        y1: {
          beginAtZero: true,
          position: 'right',
          grid: { drawOnChartArea: false },
          ticks: { callback: (value) => `${formatNumber(value)}%` },
          title: { display: true, text: '%' },
        },
      },
    },
  });
}

function renderServicesChart(services) {
  destroyChart('services');
  chartRedraws.set('services', () => renderServicesChart(services));
  if (chartIsEmpty(
    'services',
    els.servicesChart,
    services.map((item) => item.title || item.service_id),
    [{ data: services.map((item) => item.revenue) }],
  )) return;
  charts.services = new Chart(els.servicesChart, {
    type: 'bar',
    data: {
      labels: services.map((item) => item.title || t('dash.serviceFallback', { id: item.service_id || '' })),
      datasets: [
        {
          label: t('dash.revenue'),
          data: services.map((item) => item.revenue),
          backgroundColor: chartColor('chart-3'),
          borderRadius: 4,
        },
      ],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: {
          beginAtZero: true,
          ticks: { callback: (value) => formatMoney(value).replace(' ₽', '') },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: { label: (ctx) => ` ${formatMoney(ctx.parsed.x)}` },
        },
      },
    },
  });
}

function renderServicesTable(services) {
  if (!services.length) {
    els.servicesTable.innerHTML = `<div class="empty">${escapeHtml(t('dash.noServicesForPeriod'))}</div>`;
    return;
  }

  els.servicesTable.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>${escapeHtml(t('dash.service'))}</th>
          <th class="number">${escapeHtml(t('dash.sold'))}</th>
          <th class="number">${escapeHtml(t('dash.revenue'))}</th>
        </tr>
      </thead>
      <tbody>
        ${services
          .map(
            (item) => `
              <tr>
                <td>${escapeHtml(item.title || t('dash.serviceFallback', { id: item.service_id || '' }))}</td>
                <td class="number">${formatNumber(item.sold)}</td>
                <td class="number">${formatMoney(item.revenue)}</td>
              </tr>
            `,
          )
          .join('')}
      </tbody>
    </table>
  `;
}

function renderExtraServicesTable(services) {
  if (!services.length) {
    els.extraServicesTable.innerHTML = `<div class="empty">${escapeHtml(t('dash.noExtraServicesForPeriod'))}</div>`;
    return;
  }

  els.extraServicesTable.innerHTML = `
    <div class="table-box-scroll extra-services-scroll">
    <table>
      <thead>
        <tr>
          <th>${escapeHtml(t('dash.extraService'))}</th>
          <th class="number">${escapeHtml(t('dash.doneCount'))}</th>
          <th class="number">${escapeHtml(t('dash.branchesCount'))}</th>
          <th class="number">${escapeHtml(t('dash.revenue'))}</th>
        </tr>
      </thead>
      <tbody>
        ${services
          .map(
            (item) => `
              <tr>
                <td>${escapeHtml(item.title || t('dash.serviceFallback', { id: item.service_id || '' }))}</td>
                <td class="number">${formatNumber(item.sold)}</td>
                <td class="number">${formatNumber(item.branch_count)}</td>
                <td class="number">${formatMoney(item.revenue)}</td>
              </tr>
            `,
          )
          .join('')}
      </tbody>
    </table>
    </div>
  `;
}

function planMetricOptions() {
  return currentPlanFactPayload?.metrics || [];
}

function setPlanColumnPickerOpen(open, { restoreFocus = false } = {}) {
  if (!els.planColumnMenu || !els.planColumnToggle) return;
  const nextOpen = Boolean(open && !els.planColumnToggle.disabled);
  els.planColumnMenu.hidden = !nextOpen;
  els.planColumnToggle.setAttribute('aria-expanded', String(nextOpen));
  if (!nextOpen && restoreFocus) els.planColumnToggle.focus();
}

function updatePlanColumnPickerState() {
  const metrics = planMetricOptions();
  hiddenPlanMetricCodes = normalizeHiddenPlanMetricCodes(metrics, hiddenPlanMetricCodes);
  const hiddenCount = hiddenPlanMetricCodes.size;
  const visibleCount = metrics.length - hiddenCount;

  els.planColumnToggle.disabled = metrics.length === 0;
  // The same hidden set is a set of columns in the table and of rows on the plan board.
  const boardMode = planViewMode === 'board';
  els.planColumnLabel.textContent = t(boardMode ? 'dash.rows' : 'dash.columns');
  els.planColumnToggle.setAttribute(
    'aria-label',
    t(boardMode ? 'dash.rowsButtonAria' : 'dash.columnsButtonAria', { count: hiddenCount }),
  );
  els.planColumnCount.textContent = t('dash.columnsHiddenCount', { count: hiddenCount });
  els.planColumnCount.hidden = hiddenCount === 0;

  els.planColumnList.querySelectorAll('[data-plan-metric-code]').forEach((input) => {
    const hidden = hiddenPlanMetricCodes.has(input.dataset.planMetricCode);
    input.checked = !hidden;
    input.disabled = !hidden && visibleCount <= 1;
  });

  const hideMoneyResult = hideMoneyPlanMetrics(metrics, hiddenPlanMetricCodes);
  els.planColumnsHideMoney.disabled = hideMoneyResult.size === hiddenPlanMetricCodes.size
    && [...hideMoneyResult].every((code) => hiddenPlanMetricCodes.has(code));
  els.planColumnsShowAll.disabled = hiddenCount === 0;
  if (!metrics.length) setPlanColumnPickerOpen(false);
}

function renderPlanColumnPicker() {
  const metrics = planMetricOptions();
  hiddenPlanMetricCodes = normalizeHiddenPlanMetricCodes(metrics, hiddenPlanMetricCodes);
  els.planColumnList.innerHTML = metrics
    .map((metric) => `
      <label class="plan-column-option">
        <input
          type="checkbox"
          data-plan-metric-code="${escapeHtml(metric.code)}"
          ${hiddenPlanMetricCodes.has(metric.code) ? '' : 'checked'}
        />
        <span>${escapeHtml(metric.label)}</span>
      </label>
    `)
    .join('');
  updatePlanColumnPickerState();
}

function renderCurrentPlanFact() {
  renderPlanFact(filterPlanFactForDisplay(currentPlanFactPayload, hiddenPlanMetricCodes));
}

function applyPlanMetricVisibility(nextHiddenCodes) {
  hiddenPlanMetricCodes = nextHiddenCodes;
  renderCurrentPlanFact();
  updatePlanColumnPickerState();
}

const PLAN_ROW_TYPES = [
  ['plan', 'dash.plan'],
  ['fact', 'dash.fact'],
  ['remaining', 'dash.remaining'],
  ['completion_pct', 'dash.completionPct'],
];

// `cells` (code -> cell) lets a staff table leave a column empty for a row that does not
// carry it; without it every column reads the group's own metric of that code.
function renderPlanGroupRows(group, metrics, cells = null, { showBranch = false } = {}) {
  const cellsByCode = cells || new Map((group.metrics || []).map((cell) => [cell.code, cell]));
  return PLAN_ROW_TYPES
    .map(([field, labelKey], index) => `
      <tr data-plan-row="${field}">
        ${
          index === 0
            ? `<th class="branch-cell" rowspan="${PLAN_ROW_TYPES.length}">${escapeHtml(group.title)}${
              showBranch && group.company_title
                ? `<span class="branch-cell-sub">${escapeHtml(group.company_title)}</span>`
                : ''
            }</th>`
            : ''
        }
        <td class="row-label">${t(labelKey)}</td>
        ${metrics
          .map((metric) => {
            const cell = cellsByCode.get(metric.code);
            if (cells && !cell) {
              return `<td class="number plan-cell-empty" data-metric="${escapeHtml(metric.code)}">—</td>`;
            }
            const format = field === 'completion_pct' ? 'percent' : metric.format;
            const statusClass = field === 'completion_pct'
              ? ` metric-status ${escapeHtml(cell?.status || 'no-plan')}`
              : '';
            return `<td class="number${statusClass}" data-metric="${escapeHtml(metric.code)}">${escapeHtml(formatMetricValue(cell?.[field], format))}</td>`;
          })
          .join('')}
      </tr>
    `)
    .join('');
}

function recordsMarkHtml() {
  return `<sup class="plan-mark" title="${escapeHtml(t('dash.scopeAdministratorRecordsHint'))}">*</sup>`;
}

function renderPlanTableShell(metrics, bodyHtml) {
  return `
    <div class="table-scroll">
      <table class="plan-table">
        <thead>
          <tr>
            <th>${t('dash.dimension')}</th>
            <th>${t('dash.metric')}</th>
            ${metrics.map((metric) => `<th class="number" data-metric="${escapeHtml(metric.code)}">${escapeHtml(metric.label)}</th>`).join('')}
          </tr>
        </thead>
        <tbody>${bodyHtml}</tbody>
      </table>
    </div>
  `;
}

function renderPlanTable(groups, metrics) {
  return renderPlanTableShell(metrics, groups.map((group) => renderPlanGroupRows(group, metrics)).join(''));
}

function jumpAttrs(key, labelKey) {
  return `data-jump-target="${key}" data-jump-label="${escapeHtml(t(labelKey))}"`;
}

function planScopeHintHtml(scope) {
  const key = PLAN_SCOPE_HINT_KEYS[scope];
  return key ? `<p class="plan-section-hint">${escapeHtml(t(key))}</p>` : '';
}

function renderPlanSection(title, groups, metrics, jump = null) {
  if (!groups.length || !metrics.length) return '';
  return `
    <section class="plan-section" ${jump ? jumpAttrs(...jump) : ''}>
      <div class="plan-section-title">
        <h3>${escapeHtml(title)}</h3>
      </div>
      ${renderPlanTable(groups, metrics)}
    </section>
  `;
}

const PLAN_SCOPE_ORDER = ['personal', 'administrator_records'];

// What the administrator-only scope counts differs from "personal": say it under the title.
const PLAN_SCOPE_HINT_KEYS = {
  administrator_records: 'dash.scopeAdministratorRecordsHint',
};

function planScopeLabel(scope) {
  const labels = {
    personal: t('dash.scopePersonal'),
    administrator_records: t('dash.scopeAdministratorRecords'),
  };
  return labels[scope] || labels.personal;
}

const STAFF_BLOCK_LABEL_KEYS = {
  barber: 'dash.barbers',
  administrator: 'dash.administrators',
  unknown: 'dash.staffUncategorized',
  network: 'dash.planBoardBranches',
};

const STAFF_BLOCK_JUMPS = {
  barber: ['plan-barbers', 'dash.jumpBarbers'],
  administrator: ['plan-admins', 'dash.jumpAdmins'],
};

// Barbers and administrators share one table (sub-header rows tell them apart). The administrators' records-credited
// cells (visits, OPZ, extra services) sit in the same columns; the starred sub-header and the footnote say they are credited differently.
function renderMergedStaffSection(groups, metricSets, metrics) {
  const { columns, blocks } = mergedStaffTable({ groups, metrics, metricSets });
  if (!blocks.length || !columns.length) return '';
  const showBranch = spansBranches(groups);
  const staffCount = blocks.reduce((total, block) => total + block.groups.length, 0);
  const body = blocks
    .map((block) => {
      const jump = STAFF_BLOCK_JUMPS[block.category];
      const label = t(STAFF_BLOCK_LABEL_KEYS[block.category]);
      const mark = block.hasRecordsCells ? recordsMarkHtml() : '';
      return `
        <tr class="plan-subheader">
          <th colspan="${columns.length + 2}" ${jump ? jumpAttrs(...jump) : ''}>
            <span class="plan-subheader-label">${escapeHtml(label)}${mark} · ${escapeHtml(t('dash.staffCount', { count: block.groups.length }))}</span>
          </th>
        </tr>
        ${block.groups.map((row) => renderPlanGroupRows(row.group, columns, row.cells, { showBranch })).join('')}
      `;
    })
    .join('');
  const footnote = blocks.some((block) => block.hasRecordsCells)
    ? `<p class="plan-footnote">* ${escapeHtml(t('dash.scopeAdministratorRecordsHint'))}</p>`
    : '';
  return `
    <section class="plan-section">
      <div class="plan-section-title">
        <h3>${escapeHtml(t('dash.staffTitle'))}</h3>
        <span class="meta">${escapeHtml(t('dash.staffCount', { count: staffCount }))}</span>
      </div>
      ${renderPlanTableShell(columns, body)}
      ${footnote}
    </section>
  `;
}

function renderSelectedStaffPlanTable(staffPlan) {
  if (!staffPlan?.metrics?.length) return '';
  const title = t('dash.staffPlanTitle', {
    name: staffPlan.title || t('dash.staffFallbackLower'),
  });
  const factTitle = t('dash.staffFactTitle', {
    name: staffPlan.title || t('dash.staffFallbackLower'),
  });
  return PLAN_SCOPE_ORDER.map((scope) => {
    const metrics = staffPlan.metrics.filter(
      (metric) => (metric.calculation_scope || 'personal') === scope,
    );
    if (!metrics.length) return '';
    return `
      <section class="plan-section">
        <div class="plan-section-title">
          <h3 data-fact-title="${escapeHtml(`${factTitle} · ${planScopeLabel(scope)}`)}">${escapeHtml(`${title} · ${planScopeLabel(scope)}`)}</h3>
          <span class="meta">${escapeHtml(staffPlan.category_label || '')}</span>
        </div>
        ${planScopeHintHtml(scope)}
        <div class="table-scroll staff-plan-scroll">
          <table>
            <thead>
              <tr>
                <th>KPI</th>
                <th class="number" data-plan-col="plan">${t('dash.plan')}</th>
                <th class="number" data-plan-col="fact">${t('dash.fact')}</th>
                <th class="number" data-plan-col="completion_pct">${t('dash.completionPct')}</th>
              </tr>
            </thead>
            <tbody>
              ${metrics.map((metric) => `
                <tr>
                  <td>${escapeHtml(metric.label)}</td>
                  <td class="number" data-plan-col="plan">${escapeHtml(formatMetricValue(metric.plan, metric.format))}</td>
                  <td class="number" data-plan-col="fact">${escapeHtml(formatMetricValue(metric.fact, metric.format))}</td>
                  <td class="number metric-status ${escapeHtml(metric.status || 'no-plan')}" data-plan-col="completion_pct">
                    ${escapeHtml(formatMetricValue(metric.completion_pct, 'percent'))}
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      </section>
    `;
  }).join('');
}

function chartValue(value) {
  return Number(value || 0);
}

function buildStaffPlanChart(canvas, metrics, factToken) {
  const format = metrics[0]?.format || 'number';
  const labels = metrics.map((metric) => metric.label);
  const planData = metrics.map((metric) => chartValue(metric.plan));
  const factData = metrics.map((metric) => chartValue(metric.fact));
  const emptyState = chartEmptyState(labels, [{ data: planData }, { data: factData }]);
  setChartEmptyState(canvas, emptyState);
  if (emptyState) return null;
  return new Chart(canvas, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        {
          label: t('dash.plan'),
          data: planData,
          backgroundColor: chartColor('chart-plan'),
          borderRadius: 4,
        },
        {
          label: t('dash.fact'),
          data: factData,
          backgroundColor: chartColor(factToken),
          borderRadius: 4,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { y: { beginAtZero: true, ticks: { callback: (value) => formatMetricValue(value, format) } } },
      plugins: {
        tooltip: {
          callbacks: { label: (ctx) => ` ${ctx.dataset.label}: ${formatMetricValue(ctx.parsed.y, format)}` },
        },
      },
    },
  });
}

function buildGoodsKpiChart(canvas, goodsKpis) {
  const labels = goodsKpis.map((metric) => metric.label);
  const planData = goodsKpis.map((metric) => chartValue(metric.plan));
  const factData = goodsKpis.map((metric) => chartValue(metric.fact));
  const emptyState = chartEmptyState(labels, [{ data: planData }, { data: factData }]);
  setChartEmptyState(canvas, emptyState);
  if (emptyState) return null;
  return new Chart(canvas, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        {
          label: t('dash.plan'),
          data: planData,
          backgroundColor: chartColor('chart-plan'),
          borderRadius: 4,
        },
        {
          label: t('dash.fact'),
          data: factData,
          backgroundColor: chartColor('chart-3'),
          borderRadius: 4,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: { y: { beginAtZero: true } },
      plugins: {
        tooltip: {
          callbacks: {
            label: (ctx) => ` ${ctx.dataset.label}: ${formatMetricValue(ctx.parsed.y, goodsKpis[ctx.dataIndex]?.format)}`,
            afterBody: (items) => {
              const item = goodsKpis[items[0]?.dataIndex];
              return item ? [t('dash.completionTooltip', { value: formatMetricValue(item.completion_pct, 'percent') })] : [];
            },
          },
        },
      },
    },
  });
}

// Draws the plan/fact charts into the canvases renderPlanInsights has already put on the page.
function drawPlanCharts(staffPlanScaleGroups, goodsKpis) {
  charts.staffPlanGroups.forEach((chart) => chart.destroy());
  charts.staffPlanGroups = [];
  dropChartInstance('goodsKpi');

  staffPlanScaleGroups.forEach((group) => {
    const canvas = document.getElementById(group.canvasId);
    if (!canvas) return;
    const chart = buildStaffPlanChart(canvas, group.metrics, group.color);
    if (chart) charts.staffPlanGroups.push(chart);
  });

  const goodsCanvas = document.getElementById('goods-kpi-chart');
  if (goodsCanvas && goodsKpis.length) charts.goodsKpi = buildGoodsKpiChart(goodsCanvas, goodsKpis);
}

function renderPlanInsights(planFact) {
  charts.staffPlanGroups.forEach((chart) => chart.destroy());
  charts.staffPlanGroups = [];
  destroyChart('goodsKpi');
  chartRedraws.delete('planCharts');
  if (!els.planInsights) return;

  // The goods KPI is a branch figure: next to the rows of one level or of chosen people it would describe other people.
  const goodsKpis = planFact?.level_filter || planFact?.staff_filter ? [] : planFact?.goods_kpi_execution || [];
  const selectedStaffPlan = planFact?.selected_staff_plan;
  const panels = [];

  const hasSelectedStaffCharts = Boolean(selectedStaffPlan?.metrics?.length);
  const staffPlanScaleGroups = [];
  if (hasSelectedStaffCharts) {
    const visibleMetrics = selectedStaffPlan.metrics.filter(
      (metric) => (metric.plan !== null && metric.plan !== undefined) || chartValue(metric.fact) !== 0,
    );
    const title = t('dash.planVsFactTitle', { name: selectedStaffPlan.title || t('dash.staffFallbackLower') });
    const meta = escapeHtml(selectedStaffPlan.category_label || '');
    PLAN_SCOPE_ORDER.forEach((scope) => {
      const scopeMetrics = visibleMetrics.filter(
        (metric) => (metric.calculation_scope || 'personal') === scope,
      );
      PLAN_SCALE_GROUPS.forEach((scale) => {
        const groupMetrics = scopeMetrics.filter(
          (metric) => (metric.format || 'number') === scale.format,
        );
        if (!groupMetrics.length) return;
        const heading = escapeHtml(`${title} · ${planScopeLabel(scope)} · ${t(scale.labelKey)}`);
        if (scale.perMetric) {
          const cells = groupMetrics
            .map((metric, index) => {
              const canvasId = `selected-staff-plan-${scope}-${scale.format}-${index}`;
              staffPlanScaleGroups.push({ canvasId, metrics: [metric], color: scale.color });
              return `<div class="chart-box short"><canvas id="${canvasId}"></canvas></div>`;
            })
            .join('');
          panels.push(`
            <div class="panel wide">
              <div class="panel-title"><h2>${heading}</h2><span class="meta">${meta}</span></div>
              <div class="plan-scale-row">${cells}</div>
            </div>
          `);
        } else {
          const canvasId = `selected-staff-plan-${scope}-${scale.format}`;
          staffPlanScaleGroups.push({ canvasId, metrics: groupMetrics, color: scale.color });
          panels.push(`
            <div class="panel wide">
              <div class="panel-title"><h2>${heading}</h2><span class="meta">${meta}</span></div>
              <div class="chart-box short"><canvas id="${canvasId}"></canvas></div>
            </div>
          `);
        }
      });
    });
  }

  // The goods KPI chart repeats the count chart's KPI-group metrics,
  // so only show it in the network/branch view, never for a selected employee.
  if (goodsKpis.length && !selectedStaffPlan) {
    panels.push(`
      <div class="panel wide">
        <div class="panel-title">
          <h2>${t('dash.goodsKpiCompletion')}</h2>
          <span class="meta">${goodsKpis.length} KPI</span>
        </div>
        <div class="chart-box short"><canvas id="goods-kpi-chart"></canvas></div>
      </div>
    `);
  }

  els.planInsights.innerHTML = panels.join('');

  chartRedraws.set('planCharts', () => drawPlanCharts(staffPlanScaleGroups, goodsKpis));
  drawPlanCharts(staffPlanScaleGroups, goodsKpis);
}

function renderPlanDiagnostics(diagnostics) {
  if (!diagnostics?.length) return '';
  return `
    <div class="plan-diagnostics">
      ${diagnostics
        .map((item) => {
          const scheduleCoverage = isScheduleAttributionDiagnostic(item.code);
          const details = scheduleCoverage
            ? [
                t('dash.diagnosticRequiredPeriod', {
                  start: item.required_start,
                  end: item.required_end,
                }),
                item.covered_start && item.covered_end
                  ? t('dash.diagnosticCoveredPeriod', {
                      start: item.covered_start,
                      end: item.covered_end,
                    })
                  : t('dash.diagnosticNoCoverage'),
              ]
            : [
                t('dash.diagnosticBarbers', { count: formatNumber(item.barber_clients_fact) }),
                t('dash.diagnosticAdmins', { count: formatNumber(item.administrator_clients_fact) }),
              ];
          let message = item.message || t('dash.dataCheck');
          if (scheduleCoverage) message = t('dash.scheduleCoverageWarning', { branch: item.company_title || '' });
          else if (item.code === 'admin_barber_clients_mismatch') message = t('dash.adminBarberClientsMismatch');
          return `
            <div class="diagnostic warning">
              <strong>${escapeHtml(message)}</strong>
              <span>${escapeHtml(details.join(' · '))}</span>
            </div>
          `;
        })
        .join('')}
    </div>
  `;
}

// The 1st sticky column's width varies by locale/content (e.g. Italian "Dimensione" won't
// break), so the 2nd column's `left` reads a CSS variable that this keeps in sync with it
// instead of a hardcoded offset. Both the observer and the initial measurement below share
// stickyColumnWidth() — getBoundingClientRect(), the border-box size `left` has to match
// under this page's `box-sizing: border-box` — never a ResizeObserver entry's own
// contentRect, which excludes padding and undershoots by exactly that much.
//
// A ResizeObserver, not a plain window resize listener: renderPlanFact can run while the
// Plan/actual view is still `display: none` (branch cell measures 0 then), and only the
// observer fires again once the view is shown and the cell gets its real layout box.
function stickyColumnWidth(cell) {
  return cell.getBoundingClientRect().width;
}

const planTableStickyObserver = new ResizeObserver((entries) => {
  entries.forEach((entry) => {
    const width = stickyColumnWidth(entry.target);
    if (!width) return;
    entry.target.closest('.plan-table')?.style.setProperty('--plan-col1-width', `${width}px`);
  });
});

// A table that fits is not a scroll container, so its sticky header follows the page; one that does not fit
// scrolls inside a height-limited box instead (see .table-scroll--sticky-head in index.html).
// The width is compared with the box's inner width *including* the room a vertical scrollbar would take: the
// table is as wide as max(min-content, room), so the answer is the same whether or not the box scrolls right now.
// `scroll.scrollWidth <= scroll.clientWidth` would not be: a table between the two widths would stay in whichever
// state it was in (not fitting with a scrollbar, fitting without one) until the next resize.
function syncPlanTableFit(scroll) {
  const table = scroll.querySelector('.plan-table');
  if (!table) return;
  const style = getComputedStyle(scroll);
  const inner = scroll.offsetWidth - (parseFloat(style.borderLeftWidth) || 0) - (parseFloat(style.borderRightWidth) || 0);
  scroll.classList.toggle('table-scroll--fits', table.offsetWidth <= inner + 1);
  // The sticky header's real height: a jump to a sub-header row must land below it (see index.html).
  const head = table.querySelector('thead');
  if (head) scroll.style.setProperty('--plan-head-height', `${head.offsetHeight}px`);
}

function columnKey(cell, index) {
  return cell.dataset.metric || `col${index}`;
}

// The branch table and the staff table below it carry the same metric columns; left to auto layout, each spreads
// its spare room by its own content and the columns drift apart. Measured at min-content (what the cells need),
// then laid out fixed with one width per column key (see planTableColumns.js). The board's tables are people
// columns, not metrics, and stay on auto layout. Re-run on every resize: the spare room depends on the box width.
function alignPlanTableColumns(root) {
  const tables = [...root.querySelectorAll('.plan-table:not(.plan-board)')];
  if (tables.length < 2) return;
  tables.forEach((table) => {
    table.querySelector(':scope > colgroup')?.remove();
    table.style.tableLayout = '';
    table.style.width = 'min-content';
  });
  const minWidths = new Map();
  const keysByTable = tables.map((table) => [...(table.tHead?.rows[0]?.cells || [])].map((cell, index) => {
    const key = columnKey(cell, index);
    minWidths.set(key, Math.max(minWidths.get(key) || 0, Math.ceil(cell.getBoundingClientRect().width)));
    return key;
  }));
  const allKeys = unionColumnKeys(keysByTable);
  tables.forEach((table, index) => {
    const scroll = table.closest('.table-scroll');
    const inner = scroll ? scroll.clientWidth : 0;
    // Hidden view (nothing measured yet): back to auto layout; the fit observer runs this again once it is shown.
    if (!inner || ![...minWidths.values()].some(Boolean)) {
      table.style.width = '';
      return;
    }
    const widths = alignedColumnWidths(keysByTable[index], allKeys, minWidths, inner);
    const colgroup = document.createElement('colgroup');
    widths.forEach((width) => {
      const col = document.createElement('col');
      col.style.width = `${width}px`;
      colgroup.append(col);
    });
    table.prepend(colgroup);
    table.style.tableLayout = 'fixed';
    table.style.width = `${widths.reduce((sum, width) => sum + width, 0)}px`;
  });
}

const planTableFitObserver = new ResizeObserver((entries) => {
  alignPlanTableColumns(els.planFactTable);
  entries.forEach((entry) => syncPlanTableFit(entry.target.closest('.table-scroll') || entry.target));
});

function syncPlanTableStickyOffsets() {
  // Disconnect first: each render replaces the table markup wholesale, so the previous
  // .branch-cell elements are already detached and would otherwise pile up as dead
  // observations for as long as the page stays open.
  planTableStickyObserver.disconnect();
  planTableFitObserver.disconnect();
  alignPlanTableColumns(els.planFactTable);
  document.querySelectorAll('.plan-table').forEach((table) => {
    const scroll = table.closest('.table-scroll');
    if (scroll) {
      scroll.classList.add('table-scroll--sticky-head');
      syncPlanTableFit(scroll);
      planTableFitObserver.observe(scroll);
      planTableFitObserver.observe(table);
    }
    const branchCell = table.querySelector('.branch-cell');
    if (!branchCell) return;
    // box: 'border-box' — the default (content-box) would miss a future CSS edit that
    // changes only padding at the 560px breakpoint without also changing `width`; today's
    // rule changes both, but observing the box we actually measure above is what makes
    // that true by construction instead of by coincidence.
    planTableStickyObserver.observe(branchCell, { box: 'border-box' });
    const width = stickyColumnWidth(branchCell);
    if (width) table.style.setProperty('--plan-col1-width', `${width}px`);
  });
}

function readPlanViewMode() {
  try {
    const stored = localStorage.getItem(PLAN_VIEW_KEY);
    return PLAN_VIEW_MODES.includes(stored) ? stored : 'table';
  } catch {
    return 'table';
  }
}

function syncPlanViewButtons() {
  els.planViewButtons.forEach((button) => {
    button.setAttribute('aria-pressed', String(button.dataset.planView === planViewMode));
  });
  // The board shows plans only: no "План / факт" heading over it (the pressed "Планы" button names the view).
  els.planFactTitle.hidden = planViewMode === 'board';
}

function setPlanViewMode(mode) {
  if (!PLAN_VIEW_MODES.includes(mode) || mode === planViewMode) return;
  planViewMode = mode;
  try {
    localStorage.setItem(PLAN_VIEW_KEY, mode);
  } catch {
    // The choice just is not remembered.
  }
  syncPlanViewButtons();
  updatePlanColumnPickerState();
  if (currentPlanFactPayload) renderCurrentPlanFact();
}

function formatPlanRule(rule) {
  return t('dash.planBoardRuleValue', { pct: formatMetricValue(rule, 'percent') });
}

function renderPlanBoardSection(boardSection, isBranchView) {
  const title = t(STAFF_BLOCK_LABEL_KEYS[boardSection.key]);
  const columnTitle = (column) => (column.isTotal && isBranchView ? t('dash.planBoardTotal') : column.title);
  const columnHeadHtml = (column) => `${escapeHtml(columnTitle(column))}${
    column.branch ? `<span class="branch-cell-sub">${escapeHtml(column.branch)}</span>` : ''
  }`;
  const cellClass = (column, extra = '') => `number${column.isTotal ? ' plan-board-total' : ''}${extra}`;
  const rows = boardSection.rows
    .map((row) => `
      <tr>
        <th class="board-metric" scope="row">${escapeHtml(row.metric.label)}</th>
        ${boardSection.showRule
          ? `<td class="plan-board-rule">${row.rule === null ? '' : escapeHtml(formatPlanRule(row.rule))}</td>`
          : ''}
        ${row.values
          .map((value, index) => {
            const column = boardSection.columns[index];
            if (value === null) return `<td class="${cellClass(column, ' plan-cell-empty')}">—</td>`;
            const mark = row.weighted[index]
              ? `<sup class="plan-mark" title="${escapeHtml(t('dash.planBoardWeightedNote'))}">*</sup>`
              : '';
            return `<td class="${cellClass(column)}">${escapeHtml(formatMetricValue(value, row.metric.format))}${mark}</td>`;
          })
          .join('')}
      </tr>
    `)
    .join('');
  return `
    <section class="plan-section" data-jump-target="plan-board-${boardSection.key}" data-jump-label="${escapeHtml(title)}">
      <div class="plan-section-title">
        <h3>${escapeHtml(title)}</h3>
      </div>
      <div class="table-scroll">
        <table class="plan-table plan-board">
          <thead>
            <tr>
              <th>${t('dash.planBoardMetric')}</th>
              ${boardSection.showRule ? `<th>${t('dash.planBoardRule')}</th>` : ''}
              ${boardSection.columns
                .map((column) => `<th class="${cellClass(column)}">${columnHeadHtml(column)}</th>`)
                .join('')}
            </tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      ${boardSection.hasWeighted ? `<p class="plan-footnote">${escapeHtml(t('dash.planBoardWeightedNote'))}</p>` : ''}
    </section>
  `;
}

function renderPlanBoard(planFact) {
  const { sections } = planBoard(planFact);
  if (!sections.length) return `<div class="empty">${t('dash.noPlanForPeriod')}</div>`;
  const isBranchView = planFact.view_scope === 'staff';
  return sections.map((boardSection) => renderPlanBoardSection(boardSection, isBranchView)).join('');
}

// Nothing to take a picture of until a table is on screen (empty period, nothing rendered yet).
function syncPlanSnapshotButton() {
  els.planSnapshot.hidden = !els.planFactTable.querySelector('table');
}

function openPlanSnapshot() {
  // The heading is hidden over the board (the pressed "Планы" button names the view), but the picture has no buttons.
  const heading = els.planFactTitle.textContent.trim();
  const board = planViewMode === 'board';
  // The table's picture is the fact alone, for the period on screen; the board stays as it is.
  const period = currentPlanFactPayload?.period;
  const factPeriod = period?.start && period?.end
    ? (period.start === period.end ? formatDate(period.start) : `${formatDate(period.start)} – ${formatDate(period.end)}`)
    : '';
  const title = board ? `${heading} · ${t('dash.planViewBoard')}` : t('dash.fact');
  const meta = board ? els.planMeta.textContent.trim() : [planScopeText, factPeriod].filter(Boolean).join(' · ');
  openTableSnapshot({
    nodes: [els.planFactTable],
    title,
    meta,
    fileParts: [title, meta],
    trigger: els.planSnapshot,
    prepare: board ? undefined : keepFactRows,
  });
}

function renderPlanFact(planFact) {
  const groups = planFact?.groups || [];
  const metrics = planFact?.metrics || [];
  // The board is plan-only: the fact-based diagnostics belong to the table.
  const diagnosticsHtml = planViewMode === 'board' ? '' : renderPlanDiagnostics(planFact?.diagnostics || []);
  const withoutRowsHtml = renderStaffWithoutRowsNote(planFact?.staff_without_rows);
  if (!groups.length && !planFact?.parent_group) {
    renderPlanInsights(null);
    els.planFactTable.innerHTML = `${diagnosticsHtml}<div class="empty">${t('dash.noPlanForPeriod')}</div>${withoutRowsHtml}`;
    els.planMeta.textContent = '';
    syncPlanSnapshotButton();
    return;
  }
  // The charts compare plan with fact; the board is plan-only.
  renderPlanInsights(planViewMode === 'board' ? null : planFact);

  const metricSets = planFact?.metric_sets || {};
  if (planViewMode === 'board') {
    els.planFactTable.innerHTML = renderPlanBoard(planFact) + withoutRowsHtml;
  } else if (planFact?.view_scope === 'staff') {
    const sections = [];
    if (planFact.selected_staff_plan) {
      sections.push(renderSelectedStaffPlanTable(planFact.selected_staff_plan));
    } else {
      if (planFact.parent_group) {
        const branchTitle = planFact.branch?.title || planFact.parent_group.title || t('dash.branch');
        sections.push(renderPlanSection(
          branchTitle,
          [planFact.parent_group],
          metricSets.branch || metrics,
          ['plan-branch', 'dash.jumpBranch'],
        ));
      }
      sections.push(renderMergedStaffSection(groups, metricSets, metrics));
    }

    els.planFactTable.innerHTML = diagnosticsHtml + (
      sections.join('') || `<div class="empty">${t('dash.noStaffForBranch')}</div>`
    ) + withoutRowsHtml;
  } else {
    els.planFactTable.innerHTML = diagnosticsHtml + renderPlanTable(groups, metrics);
  }

  const planPeriod = planFact?.plan_period;
  const planPeriodText = planPeriod ? t('dash.planPeriodMeta', { start: planPeriod.start, end: planPeriod.end }) : '';
  const selectedStaff = planFact?.selected_staff;
  const staffGroup = planFact?.staff_filter;
  const staffText = staffGroup
    ? t('dash.staffGroupScope', { count: formatNumber(staffGroup.staff_count) })
    : selectedStaff?.name || t('dash.staffPlural');
  const scopeText = planFact?.view_scope === 'staff'
    ? `${planFact.branch?.title || (planFact.level_filter || staffGroup ? t('dash.allBranches') : t('dash.branch'))} · ${staffText}`
    : t('dash.networkAndBranches');
  planScopeText = scopeText;
  els.planMeta.textContent = t('dash.planMeta', { scope: scopeText, count: groups.length, period: planPeriodText });
  syncPlanTableStickyOffsets();
  syncPlanSnapshotButton();
}

// Chosen people with no plan and no visits in the period have no row; name them instead of dropping them silently.
function renderStaffWithoutRowsNote(people) {
  if (!people?.length) return '';
  const names = people.map((person) => person.name || `#${person.staff_id}`).join(', ');
  return `<p class="plan-footnote">${escapeHtml(t('dash.staffWithoutRows', { names }))}</p>`;
}

function renderPlanSettingInput(scope, row, field, value = row[field]) {
  return `
    <input
      type="text"
      inputmode="decimal"
      data-plan-${scope}
      data-company-id="${escapeHtml(row.company_id)}"
      ${row.staff_id ? `data-staff-id="${escapeHtml(row.staff_id)}"` : ''}
      data-field="${escapeHtml(field)}"
      value="${escapeHtml(formatInputNumber(value))}"
    />
  `;
}

function renderPlanSettingsBranches(rows, groups = []) {
  if (!rows.length) {
    els.planSettingsBranches.innerHTML = `<div class="empty compact">${t('dash.noBranches')}</div>`;
    return;
  }
  const fields = [
    ...groups.map((group) => [planSettingsGroupField(group.id), t('dash.kpiGroupPct', { title: group.title })]),
    ...BRANCH_PLAN_SETTING_FIELDS.map((field) => [field, planSettingFieldLabel(field)]),
  ];
  els.planSettingsBranchMeta.textContent = t('dash.branchesMeta', { count: rows.length });
  els.planSettingsBranches.innerHTML = `
    <div class="table-scroll plan-settings-scroll">
      <table class="plan-settings-table">
        <thead>
          <tr>
            <th>${t('dash.branch')}</th>
            ${fields.map(([, label]) => `<th class="number">${escapeHtml(label)}</th>`).join('')}
          </tr>
        </thead>
        <tbody>
          ${rows
            .map((row) => {
              const rowGroupFields = new Set(planSettingsRowGroups(row, groups).map((group) => planSettingsGroupField(group.id)));
              return `
              <tr>
                <td>${escapeHtml(branchRowTitle(row, t))}</td>
                ${fields.map(([field]) => (
                  rowGroupFields.has(field) || !field.startsWith('group:')
                    ? `<td class="number">${renderPlanSettingInput('branch', row, field, planSettingsBranchValue(row, field))}</td>`
                    : '<td class="number readonly"></td>'
                )).join('')}
              </tr>
            `;
            })
            .join('')}
        </tbody>
      </table>
    </div>
  `;
}

function renderPlanSettingsStaffSection(title, rows, fields) {
  if (!rows.length) return '';
  return `
    <section class="plan-section">
      <div class="plan-section-title">
        <h3>${escapeHtml(title)}</h3>
        <span class="meta">${t('dash.staffCount', { count: rows.length })}</span>
      </div>
      <div class="table-scroll plan-settings-scroll">
        <table class="plan-settings-table">
          <thead>
            <tr>
              <th>${t('dash.branch')}</th>
              <th>${t('dash.name')}</th>
              <th class="number">staff_id</th>
              <th class="number">user_id</th>
              ${fields.map(([, label]) => `<th class="number">${escapeHtml(label)}</th>`).join('')}
            </tr>
          </thead>
          <tbody>
            ${rows
              .map((row) => `
                <tr>
                  <td>${escapeHtml(branchRowTitle(row, t))}</td>
                  <td>${escapeHtml(row.staff_name || t('dash.staffFallback', { id: row.staff_id }))}</td>
                  <td class="number readonly">${escapeHtml(row.staff_id)}</td>
                  <td class="number readonly">${escapeHtml(row.user_id || '')}</td>
                  ${fields.map(([field]) => `<td class="number">${renderPlanSettingInput('staff', row, field)}</td>`).join('')}
                </tr>
              `)
              .join('')}
          </tbody>
        </table>
      </div>
    </section>
  `;
}

function renderPlanSettingsStaff(rows) {
  const barbers = rows.filter((row) => row.staff_category === 'barber');
  const admins = rows.filter((row) => row.staff_category === 'administrator');
  els.planSettingsStaffMeta.textContent = t('dash.planSettingsStaffMeta', { barbers: barbers.length, admins: admins.length });
  els.planSettingsStaff.innerHTML = [
    renderPlanSettingsStaffSection(t('dash.barbers'), barbers, [
      ...STAFF_PLAN_SETTING_FIELDS_BY_CATEGORY.barber.map((field) => [field, planSettingFieldLabel(field)]),
    ]),
    renderPlanSettingsStaffSection(
      t('dash.administrators'),
      admins,
      STAFF_PLAN_SETTING_FIELDS_BY_CATEGORY.administrator.map((field) => [field, planSettingFieldLabel(field)]),
    ),
  ].join('') || `<div class="empty compact">${t('dash.noActiveStaff')}</div>`;
}

function setPlanSettingsDirty(isDirty) {
  planSettingsDirty = isDirty;
  els.planSettingsDirty.classList.toggle('visible', isDirty);
  els.planSettingsSave.disabled = planSettingsSaving || planSettingsLoading || !planSettingsData;
  els.planSettingsReset.disabled = planSettingsSaving || !isDirty || !planSettingsSavedData;
  updateFloatingEditorSave();
}

function planSettingFieldLabel(field) {
  const translationKeys = {
    cosmo_pct: 'dash.cosmoPct',
    opz_pct: 'dash.opzPct',
    cosmo_price: 'dash.cosmoPrice',
    clients: 'dash.clientsCount',
    avg_check_total: 'dash.averageCheckShort',
    reviews_qty: 'dash.reviews',
    cosmo_qty: 'dash.cosmoQty',
    extra_services_qty: 'dash.extraServicesQty',
    extra_services_pct: 'dash.extraServicesPct',
  };
  return t(translationKeys[field]);
}

function collectPlanSettingsPayload() {
  const readValue = planSettingsInputReader(
    document.querySelectorAll('input[data-plan-branch], input[data-plan-staff]'),
  );
  return buildPlanSettingsPayload(planSettingsData, readValue);
}

function updatePlanSettingsDirtyFromForm() {
  if (!planSettingsData) return;
  setPlanSettingsDirty(JSON.stringify(collectPlanSettingsPayload()) !== planSettingsSavedSnapshot);
}

// The plan has no per-row lock (the last save wins), so a draft is put back only over the very data it was typed on:
// a fingerprint of what the tables showed when they were loaded.
const planSettingsDraftInputs = () => document.querySelectorAll('input[data-plan-branch], input[data-plan-staff]');
const planSettingsDraftScope = () => ({ month: planSettingsLoadedMonth });
const planSettingsNoticeAnchor = () => els.planSettingsBranches.parentElement;

function schedulePlanSettingsDraft() {
  // A copy of last month is a one-click action, not typing: it is not worth restoring over a plain load.
  if (!planSettingsData || planSettingsData.copy_from || planSettingsSaving) return;
  editorDrafts.schedule('planSettings', planSettingsDraftScope(), () => {
    const cells = planSettingsTypedCells(planSettingsDraftInputs());
    return Object.keys(cells).length ? { fingerprint: fingerprint(planSettingsSavedSnapshot), cells } : null;
  });
}

function discardPlanSettingsDraft() {
  editorDrafts.clear('planSettings', planSettingsDraftScope());
  editorDrafts.hideNotice(planSettingsNoticeAnchor());
}

function resetPlanSettingsToSaved() {
  discardPlanSettingsDraft();
  if (planSettingsSavedData) renderPlanSettings(structuredClone(planSettingsSavedData));
  else setPlanSettingsDirty(false);
}

function restorePlanSettingsDraft() {
  const scope = planSettingsDraftScope();
  const stored = editorDrafts.read('planSettings', scope);
  if (!stored) return;
  const cells = stored.cells && typeof stored.cells === 'object' ? stored.cells : {};
  if (!Object.keys(cells).length) {
    editorDrafts.clear('planSettings', scope);
    return;
  }
  const anchor = planSettingsNoticeAnchor();
  if (stored.fingerprint !== fingerprint(planSettingsSavedSnapshot)) {
    editorDrafts.clear('planSettings', scope);
    editorDrafts.showNotice(anchor, 'outdated');
    return;
  }
  if (!applyPlanSettingsCells(planSettingsDraftInputs(), cells)) {
    editorDrafts.clear('planSettings', scope);
    return;
  }
  updatePlanSettingsDirtyFromForm();
  schedulePlanSettingsDraft();
  editorDrafts.showNotice(anchor, 'restored', {
    onDiscard: resetPlanSettingsToSaved,
  });
}

function renderPlanSettings(data, { updateSnapshot = true, dirty = false } = {}) {
  // Whatever was waiting to be written belongs to the tables that are about to be redrawn.
  editorDrafts.cancel('planSettings');
  editorDrafts.hideNotice(planSettingsNoticeAnchor());
  planSettingsData = data;
  els.planSettingsMonth.value = data.month;
  planSettingsLoadedMonth = data.month;
  renderPlanSettingsBranches(data.branches || [], data.groups || []);
  renderPlanSettingsStaff(data.staff || []);
  els.planSettingsSaved.textContent = data.last_saved_at
    ? t('dash.lastSaveAt', { value: formatBranchDateTime(data.last_saved_at) ?? data.last_saved_at })
    : t('dash.lastSaveNone');

  if (updateSnapshot) {
    planSettingsSavedData = structuredClone(data);
    planSettingsSavedSnapshot = JSON.stringify(collectPlanSettingsPayload());
    setPlanSettingsDirty(false);
  } else {
    setPlanSettingsDirty(dirty);
  }
}

function setPlanSettingsLoading(isLoading) {
  planSettingsLoading = isLoading;
  els.planSettingsLoad.disabled = isLoading;
  els.planSettingsCopy.disabled = isLoading;
  els.planSettingsSave.disabled = isLoading || !planSettingsData;
  els.planSettingsReset.disabled = isLoading || !planSettingsDirty || !planSettingsSavedData;
  els.planSettingsLoad.textContent = isLoading ? t('common.loadingShort') : t('dash.load');
  els.planSettingsSave.textContent = isLoading ? t('common.saving') : t('dash.save');
  updateFloatingEditorSave();
}

async function loadPlanSettings({ month = els.planSettingsMonth.value, copyFrom = null, dirty = false } = {}) {
  const request = beginViewRequest('planSettings');
  clearError();
  setPlanSettingsLoading(true);
  const syncStatus = loadSyncStatus();
  try {
    const params = { month };
    if (copyFrom) params.copy_from = copyFrom;
    const payload = await fetchJson('/dashboard/plan/settings', params, {
      retry: () => loadPlanSettings({ month, copyFrom, dirty }),
      signal: request.signal,
    });
    if (!request.isCurrent()) return false;
    renderPlanSettings(payload.data, { updateSnapshot: !copyFrom, dirty });
    if (!copyFrom) restorePlanSettingsDraft();
    markViewLoaded('planSettings');
    clearError();
    setLoadedApiState(payload.data, {
      empty: !(payload.data?.branches?.length || payload.data?.staff?.length),
    });
    await syncStatus;
    return true;
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return false;
    showError(error.message, { apiStatus: error.apiStatus, retry: () => loadPlanSettings({ month, copyFrom, dirty }) });
    return false;
  } finally {
    if (request.isCurrent()) {
      setPlanSettingsLoading(false);
      request.finish();
    }
  }
}

function setPlanSettingsInputsLocked(locked) {
  els.planSettingsBranches.inert = locked;
  els.planSettingsStaff.inert = locked;
}

async function savePlanSettings() {
  if (planSettingsSaving || planSettingsLoading || !planSettingsData) return;
  planSettingsSaving = true;
  try {
    // A key typed while the request is out would be lost: the response re-renders the tables and takes a new baseline.
    setPlanSettingsInputsLocked(true);
    updateFloatingEditorSave();
    clearError();
    setPlanSettingsLoading(true);
    setApiState(t('dash.apiSaving'), 'warn');
    const requestPayload = collectPlanSettingsPayload();
    if (planSettingsData.copy_from) requestPayload.copy_from = planSettingsData.copy_from;
    const payload = await postJson('/dashboard/plan/settings', requestPayload);
    renderPlanSettings(payload.data);
    discardPlanSettingsDraft();
    setApiState(t('dash.apiConnected'), 'ok');
  } catch (error) {
    if (error.status === 409) {
      discardPlanSettingsDraft();
      // Someone saved the same month first. Their plan wins; what we typed is not merged in,
      // because the sum of two people's edits is nobody's intent. The server's detail is English.
      const reloaded = await loadPlanSettings({ month: planSettingsData?.month || els.planSettingsMonth.value });
      if (reloaded) showError(t('dash.planSettingsConflict'), { apiStatus: 'ready' });
    } else if (planSettingsGroupGone(error)) {
      // A group was archived in another tab: the rows drawn here are stale, and retrying would be rejected again.
      discardPlanSettingsDraft();
      const reloaded = await loadPlanSettings({ month: planSettingsData?.month || els.planSettingsMonth.value });
      if (reloaded) showError(t('dash.planSettingsGroupGone'), { apiStatus: 'ready' });
    } else {
      showError(error.message, { apiStatus: error.apiStatus, retry: () => savePlanSettings() });
    }
  } finally {
    planSettingsSaving = false;
    setPlanSettingsInputsLocked(false);
    setPlanSettingsLoading(false);
    updateFloatingEditorSave();
  }
}

async function copyPreviousPlanSettings() {
  const month = els.planSettingsMonth.value || currentMonthValue();
  await protectedChangesGuard.run(() => loadPlanSettings({
    month,
    copyFrom: previousMonthValue(month),
    dirty: true,
  }));
}

async function reloadPlanSettingsMonth() {
  const month = els.planSettingsMonth.value || currentMonthValue();
  const loaded = await protectedChangesGuard.run(() => loadPlanSettings({ month }));
  if (!loaded) {
    els.planSettingsMonth.value = planSettingsLoadedMonth || currentMonthValue();
  }
}

function renderServiceBranchOptions() {
  const selected = els.serviceFilterBranch.value;
  // The catalogue is a setting, not a report, so there is no period to cut against and the
  // question is simply whether the branch is ours *now*: one that has left keeps its history
  // in the reports, but its services are no longer the tenant's to edit.
  const today = inputDateValue(branchToday());
  const options = branchesForPeriod(branchOptions, today, today);
  fillBranchSelect(els.serviceFilterBranch, options);
  els.serviceFilterBranch.value = options.some((branch) => String(branch.id) === selected) ? selected : '';
  refreshSelect(els.serviceFilterBranch);
}

function kpiGroupLabels() {
  return {
    all: t('dash.kpiGroupFilterAll'),
    unreviewed: t('dash.kpiGroupFilterUnreviewed'),
    unreviewedRow: t('dash.kpiGroupUnreviewed'),
    none: t('dash.kpiGroupNone'),
    extra: t('dash.kpiGroupFilterExtra'),
    archived: (name) => t('dash.kpiGroupArchivedName', { name }),
  };
}

function optionsHtml(options) {
  return options.map((option) => `
    <option value="${escapeHtml(option.value)}"${option.selected ? ' selected' : ''}${option.disabled ? ' disabled' : ''}>${escapeHtml(option.label)}</option>
  `).join('');
}

function renderServiceFilterOptions(data) {
  const selectedCategory = els.serviceFilterCategory.value;
  els.serviceFilterCategory.innerHTML = `<option value="">${t('dash.allCategories')}</option>`;
  (data.categories || []).forEach((category) => {
    const option = document.createElement('option');
    option.value = category;
    option.textContent = category;
    els.serviceFilterCategory.appendChild(option);
  });
  els.serviceFilterCategory.value = (data.categories || []).includes(selectedCategory) ? selectedCategory : '';
  const selectedGroup = validGroupFilter(els.serviceFilterGroup.value, data.groups);
  els.serviceFilterGroup.innerHTML = optionsHtml(
    groupFilterOptions(data.groups, kpiGroupLabels()).map((option) => ({ ...option, selected: option.value === selectedGroup })),
  );
  refreshSelect(els.serviceFilterCategory);
  refreshSelect(els.serviceFilterGroup);
}

function renderUnreviewedNotice(data) {
  const count = Number(data.unreviewed_count) || 0;
  els.serviceUnreviewedNotice.hidden = count <= 0;
  els.serviceUnreviewedText.textContent = t('dash.unreviewedServicesNotice', { count });
}

function renderServiceCatalog(rows, groups) {
  els.serviceCatalogMeta.textContent = t('dash.servicesCount', { count: rows.length });
  if (!rows.length) {
    els.serviceCatalogTable.innerHTML = `<div class="empty compact">${t('dash.noServicesForFilters')}</div>`;
    return;
  }
  const labels = kpiGroupLabels();
  els.serviceCatalogTable.innerHTML = `
    <div class="table-scroll service-catalog-scroll">
      <table class="service-table">
        <thead>
          <tr>
            <th>${t('dash.branch')}</th>
            <th>${t('dash.category')}</th>
            <th class="number">ID</th>
            <th>${t('dash.name')}</th>
            <th>${t('dash.kpiGroup')}</th>
            <th>${t('dash.kpiGroupExtraCol')}</th>
            <th>${t('dash.updated')}</th>
          </tr>
        </thead>
        <tbody>
          ${rows.map((row) => `
            <tr>
              <td>${escapeHtml(branchRowTitle(row, t))}</td>
              <td>${escapeHtml(row.category_title || '')}</td>
              <td class="number readonly">${escapeHtml(row.service_id)}</td>
              <td>${escapeHtml(row.title)}</td>
              <td>
                <select
                  class="service-group-select"
                  data-company-id="${escapeHtml(row.company_id)}"
                  data-service-id="${escapeHtml(row.service_id)}"
                >${optionsHtml(kpiGroupOptions(groups, row, labels))}</select>
              </td>
              <td class="service-extra-mark">${rowCountsAsExtra(row, groups) ? '✓' : ''}</td>
              <td>${escapeHtml(formatBranchDateTime(latestServiceManagementTimestamp(
                row.updated_at,
                row.mutation_updated_at,
              )) || '')}</td>
            </tr>
          `).join('')}
        </tbody>
      </table>
    </div>
  `;
}

function collectServiceManagementPayload() {
  const rows = [...els.serviceCatalogTable.querySelectorAll('.service-group-select')].map((select) => ({
    company_id: Number(select.dataset.companyId),
    service_id: Number(select.dataset.serviceId),
    ...decodeSelection(select.value),
  }));
  return { rows };
}

// The «Доп.» column follows the select, so the reader sees what the choice will count as before saving.
function refreshServiceExtraMarks() {
  const groups = serviceManagementData.groups || [];
  els.serviceCatalogTable.querySelectorAll('.service-group-select').forEach((select) => {
    const cell = select.closest('tr')?.querySelector('.service-extra-mark');
    if (cell) cell.textContent = rowCountsAsExtra(decodeSelection(select.value), groups) ? '✓' : '';
  });
}

function setServiceManagementDirty(isDirty) {
  serviceManagementDirty = isDirty;
  els.serviceManagementDirty.classList.toggle('visible', isDirty);
  updateServiceManagementControls();
}

function updateServiceManagementDirtyFromForm() {
  refreshServiceExtraMarks();
  setServiceManagementDirty(JSON.stringify(collectServiceManagementPayload()) !== serviceManagementSavedSnapshot);
}

const serviceCatalogNoticeAnchor = () => els.serviceCatalogTable;
const serviceDraftScope = () => serviceManagementLoadedParams || {};

function scheduleServiceManagementDraft() {
  if (!serviceManagementSavedData || !serviceManagementLoadedParams) return;
  editorDrafts.schedule('serviceManagement', serviceDraftScope(), () => {
    const saved = serviceManagementSavedSnapshot ? JSON.parse(serviceManagementSavedSnapshot).rows : [];
    const rows = serviceDraftRows(collectServiceManagementPayload().rows, saved);
    return rows.length ? { rows } : null;
  });
}

function discardServiceManagementDraft() {
  editorDrafts.clear('serviceManagement', serviceDraftScope());
  editorDrafts.hideNotice(serviceCatalogNoticeAnchor());
}

function resetServiceManagementToSaved() {
  discardServiceManagementDraft();
  if (serviceManagementSavedData) renderServiceManagement(structuredClone(serviceManagementSavedData));
  else setServiceManagementDirty(false);
}

// Called only after a load from the server: a row comes back only if the server still holds what it was typed over.
function restoreServiceManagementDraft() {
  if (kpiGroupsDirty) return;
  const scope = serviceDraftScope();
  const stored = editorDrafts.read('serviceManagement', scope);
  if (!stored) return;
  const draftRows = Array.isArray(stored.rows) ? stored.rows : [];
  const saved = JSON.parse(serviceManagementSavedSnapshot).rows;
  const anchor = serviceCatalogNoticeAnchor();
  const { apply } = serviceDraftRestore(draftRows, saved);
  const selects = new Map([...els.serviceCatalogTable.querySelectorAll('.service-group-select')]
    .map((select) => [`${select.dataset.companyId}:${select.dataset.serviceId}`, select]));
  let applied = 0;
  for (const { key, value } of apply) {
    const option = [...(selects.get(key)?.options || [])].find((entry) => entry.value === value);
    if (!option || option.disabled) continue;
    selects.get(key).value = value;
    applied += 1;
  }
  if (!applied) {
    editorDrafts.clear('serviceManagement', scope);
    if (draftRows.length) editorDrafts.showNotice(anchor, 'outdated');
    return;
  }
  updateServiceManagementDirtyFromForm();
  scheduleServiceManagementDraft();
  editorDrafts.showNotice(anchor, 'restored', {
    dropped: draftRows.length - applied,
    onDiscard: resetServiceManagementToSaved,
  });
}

function renderServiceManagement(data) {
  // Whatever was waiting to be written belongs to the table that is about to be redrawn.
  editorDrafts.cancel('serviceManagement');
  editorDrafts.hideNotice(serviceCatalogNoticeAnchor());
  serviceManagementData = { rows: [], categories: [], groups: [], unreviewed_count: 0, ...data };
  renderServiceFilterOptions(serviceManagementData);
  renderUnreviewedNotice(serviceManagementData);
  renderServiceCatalog(serviceManagementData.rows, serviceManagementData.groups);
  serviceManagementSavedData = structuredClone(serviceManagementData);
  serviceManagementSavedSnapshot = JSON.stringify(collectServiceManagementPayload());
  setServiceManagementDirty(false);
}

function serviceManagementParams() {
  return {
    company_id: els.serviceFilterBranch.value,
    category: els.serviceFilterCategory.value,
    q: els.serviceFilterQuery.value.trim(),
    kpi_group: els.serviceFilterGroup.value || undefined,
  };
}

function setServiceManagementLoading(isLoading) {
  serviceManagementLoading = isLoading;
  updateServiceManagementControls();
  els.serviceFilterLoad.textContent = isLoading ? t('common.loadingShort') : t('dash.refresh');
  els.serviceManagementSave.textContent = isLoading ? t('common.saving') : t('dash.save');
}

function setServiceManagementMutationLoading(isLoading) {
  serviceManagementMutationPending = isLoading;
  setServiceManagementLoading(isLoading);
}

function restoreServiceFilters() {
  const params = serviceManagementLoadedParams;
  if (!params) return;
  els.serviceFilterBranch.value = params.company_id;
  els.serviceFilterCategory.value = params.category;
  els.serviceFilterQuery.value = params.q;
  els.serviceFilterGroup.value = params.kpi_group || '';
  serviceFilterDropdowns.forEach((dropdown) => dropdown.refresh());
}

// Every way of asking for another list (a filter, «Обновить», Enter in the search, «Показать») ends up here:
// unsaved edits are asked about first, and on «stay» the controls go back to what the rows were loaded for.
async function reloadServiceManagement() {
  const loaded = await protectedChangesGuard.run(() => loadServiceManagement());
  if (!loaded) restoreServiceFilters();
}

function updateServiceManagementControls() {
  const controls = serviceManagementControls({
    loading: serviceManagementLoading,
    hasData: Boolean(serviceManagementSavedData),
    dirty: serviceManagementDirty,
    groupsDirty: kpiGroupsDirty || kpiGroupsBusy,
  });
  els.serviceFilterLoad.disabled = controls.refreshDisabled;
  [
    els.serviceFilterBranch,
    els.serviceFilterCategory,
    els.serviceFilterGroup,
    els.serviceFilterQuery,
    els.serviceUnreviewedShow,
  ].forEach((filter) => {
    filter.disabled = controls.filtersDisabled;
  });
  els.serviceCatalogTable.querySelectorAll('input, select, button').forEach((editor) => {
    editor.disabled = controls.editorDisabled;
  });
  serviceFilterDropdowns.forEach((dropdown) => syncSelectDisabled(dropdown.select));
  els.serviceManagementSave.disabled = controls.saveDisabled;
  els.serviceManagementReset.disabled = controls.resetDisabled;
  updateKpiGroupControls();
  updateFloatingEditorSave();
}

async function loadServiceManagement() {
  if (!serviceManagementLoadAllowed({
    loading: serviceManagementLoading,
    dirty: serviceManagementDirty,
    groupsDirty: kpiGroupsDirty || kpiGroupsBusy,
  })) return;
  const request = beginViewRequest('serviceManagement');
  clearError();
  setServiceManagementLoading(true);
  void loadKpiGroups();
  const params = serviceManagementParams();
  try {
    const payload = await fetchJson('/dashboard/services', params, {
      retry: () => loadServiceManagement(),
      signal: request.signal,
    });
    if (!request.isCurrent()) return;
    renderServiceManagement(payload.data);
    serviceManagementLoadedParams = params;
    restoreServiceManagementDraft();
    markViewLoaded('serviceManagement');
    clearError();
    setLoadedApiState(payload.data, {
      empty: !payload.data?.rows?.length,
    });
    void loadSyncStatus();
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return;
    showError(error.message, { apiStatus: error.apiStatus, retry: () => loadServiceManagement() });
  } finally {
    settleServiceManagementLoad(request, setServiceManagementLoading);
  }
}

// Someone else changed the groups or the assignments: their state wins, what was typed is not merged in.
async function reloadAfterKpiConflict(messageKey = 'dash.kpiGroupsConflict') {
  discardServiceManagementDraft();
  discardKpiGroupsDraft();
  setServiceManagementDirty(false);
  setKpiGroupsDirty(false);
  await loadServiceManagement();
  showError(t(messageKey), { apiStatus: 'ready' });
}

async function saveServiceManagement() {
  if (serviceManagementLoading || !serviceManagementDirty) return;
  clearError();
  const current = collectServiceManagementPayload();
  const saved = serviceManagementSavedSnapshot ? JSON.parse(serviceManagementSavedSnapshot) : { rows: [] };
  const changes = serviceManagementChanges(current, saved);
  if (!changes.row_changes.length) {
    setServiceManagementDirty(false);
    return;
  }
  setApiState(t('dash.apiSaving'), 'warn');
  const outcome = await runServiceManagementMutation(
    () => patchJson('/dashboard/services', changes),
    {
      setLoading: setServiceManagementMutationLoading,
      onSuccess: (payload) => {
        const currentData = mergeServiceManagementResult(serviceManagementData, current);
        const mergedData = mergeServiceManagementResult(currentData, payload.data);
        renderServiceManagement(filterServiceManagementResult(mergedData, serviceManagementLoadedParams || {}));
        discardServiceManagementDraft();
        setApiState(t('dash.apiConnected'), 'ok');
      },
      onError: (error) => {
        // Handled after the mutation settles: a reload started from here would find the load still locked.
        if (kpiGroupsStateStale(error)) return;
        const key = kpiGroupErrorKey(error);
        showError(key ? t(key) : error.message, {
          apiStatus: error.apiStatus,
          retry: key ? null : () => saveServiceManagement(),
        });
      },
    },
  );
  if (!outcome.ok && kpiGroupsStateStale(outcome.error)) {
    await reloadAfterKpiConflict(kpiGroupErrorKey(outcome.error) || 'dash.kpiGroupServiceRejected');
  }
}

// ---- KPI-group panel ------------------------------------------------------------------------

function kpiGroupsEditable() {
  return canEditKpiGroups({
    role: currentUser?.role,
    hasApiKey: Boolean(apiKey) && !currentUser,
    isDemo: currentUser?.is_demo === true,
  });
}

function showKpiGroupsError(message) {
  els.kpiGroupsError.textContent = message || '';
  els.kpiGroupsError.hidden = !message;
}

function renderKpiGroups() {
  editorDrafts.cancel('kpiGroups');
  editorDrafts.hideNotice(kpiGroupsNoticeAnchor());
  const groups = kpiGroupsData.groups;
  const editable = kpiGroupsEditable();
  els.kpiGroupsMeta.textContent = t('dash.kpiGroupsCount', { count: groups.length })
    + (editable ? '' : ` · ${t('dash.kpiGroupsReadOnly')}`);
  els.kpiGroupAddForm.hidden = !editable;
  els.kpiGroupsReset.hidden = !editable;
  els.kpiGroupsSave.hidden = !editable;
  els.kpiGroupsDirty.hidden = !editable;
  if (!groups.length) {
    els.kpiGroupsTable.innerHTML = '';
  } else {
    els.kpiGroupsTable.innerHTML = `
      <div class="table-scroll">
        <table class="service-table kpi-group-table">
          <thead>
            <tr>
              <th>${t('dash.kpiGroupTitle')}</th>
              <th>${t('dash.kpiGroupCountsAsExtra')}</th>
              <th class="number">${t('dash.kpiGroupOrder')}</th>
              <th class="number">${t('dash.kpiGroupServiceCount')}</th>
              <th>${t('dash.kpiGroupStatus')}</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            ${groups.map((group) => `
              <tr data-group-id="${escapeHtml(group.id)}" data-active="${group.is_active ? '1' : '0'}"
                class="${group.is_active ? '' : 'is-archived'}">
                <td>${editable
                  ? `<input type="text" class="kpi-group-title" maxlength="60" value="${escapeHtml(group.title)}" />`
                  : escapeHtml(group.title)}</td>
                <td>${editable
                  ? `<input type="checkbox" class="kpi-group-extra"${group.counts_as_extra ? ' checked' : ''} />`
                  : (group.counts_as_extra ? '✓' : '')}</td>
                <td class="number">${editable
                  ? `<input type="number" step="1" class="kpi-group-order" value="${escapeHtml(group.sort_order)}" />`
                  : escapeHtml(group.sort_order)}</td>
                <td class="number readonly">${escapeHtml(group.service_count ?? 0)}</td>
                <td class="kpi-group-status">${escapeHtml(group.is_active ? t('dash.kpiGroupActive') : t('dash.kpiGroupArchived'))}</td>
                <td>${editable
                  ? `<button type="button" class="secondary kpi-group-toggle">${escapeHtml(group.is_active ? t('dash.kpiGroupArchive') : t('dash.kpiGroupRestore'))}</button>`
                  : ''}</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      </div>
    `;
  }
  kpiGroupsSavedSnapshot = JSON.stringify(collectKpiGroupsPayload());
  setKpiGroupsDirty(false);
}

function collectKpiGroupsPayload() {
  const groups = [...els.kpiGroupsTable.querySelectorAll('tr[data-group-id]')].map((row) => {
    const titleInput = row.querySelector('.kpi-group-title');
    const orderInput = row.querySelector('.kpi-group-order');
    const source = kpiGroupsData.groups.find((group) => String(group.id) === row.dataset.groupId) || {};
    if (!titleInput) return { ...source };
    const order = orderInput.value.trim();
    return {
      id: Number(row.dataset.groupId),
      title: normalizeGroupTitle(titleInput.value),
      counts_as_extra: row.querySelector('.kpi-group-extra').checked,
      is_active: row.dataset.active === '1',
      sort_order: order === '' ? Number.NaN : Number(order),
    };
  });
  return { groups };
}

// The group panel has no per-row lock, so its draft is put back only over the very list it was typed on.
const kpiGroupsDraftScope = { panel: 'groups' };
const kpiGroupsNoticeAnchor = () => els.kpiGroupsTable;

function kpiGroupsFormRows() {
  return [...els.kpiGroupsTable.querySelectorAll('tr[data-group-id]')]
    .filter((row) => row.querySelector('.kpi-group-title'))
    .map((row) => ({
      id: Number(row.dataset.groupId),
      title: row.querySelector('.kpi-group-title').value,
      counts_as_extra: row.querySelector('.kpi-group-extra').checked,
      is_active: row.dataset.active === '1',
      sort_order: row.querySelector('.kpi-group-order').value,
    }));
}

function scheduleKpiGroupsDraft() {
  if (!kpiGroupsEditable()) return;
  editorDrafts.schedule('kpiGroups', kpiGroupsDraftScope, () => {
    const cells = kpiGroupsDraftCells(kpiGroupsFormRows(), kpiGroupsData.groups);
    return Object.keys(cells).length ? { fingerprint: fingerprint(kpiGroupsSavedSnapshot), cells } : null;
  });
}

function discardKpiGroupsDraft() {
  editorDrafts.clear('kpiGroups', kpiGroupsDraftScope);
  editorDrafts.hideNotice(kpiGroupsNoticeAnchor());
}

function resetKpiGroupsToSaved() {
  discardKpiGroupsDraft();
  showKpiGroupsError('');
  renderKpiGroups();
}

function setKpiGroupRowActive(row, active) {
  row.dataset.active = active ? '1' : '0';
  row.classList.toggle('is-archived', !active);
  row.querySelector('.kpi-group-status').textContent = active ? t('dash.kpiGroupActive') : t('dash.kpiGroupArchived');
  row.querySelector('.kpi-group-toggle').textContent = active ? t('dash.kpiGroupArchive') : t('dash.kpiGroupRestore');
}

// Called only after a load from the server rendered the panel.
function restoreKpiGroupsDraft() {
  if (!kpiGroupsEditable() || serviceManagementDirty) return;
  const stored = editorDrafts.read('kpiGroups', kpiGroupsDraftScope);
  if (!stored) return;
  const cells = stored.cells && typeof stored.cells === 'object' ? stored.cells : {};
  if (!Object.keys(cells).length) {
    editorDrafts.clear('kpiGroups', kpiGroupsDraftScope);
    return;
  }
  const anchor = kpiGroupsNoticeAnchor();
  if (stored.fingerprint !== fingerprint(kpiGroupsSavedSnapshot)) {
    editorDrafts.clear('kpiGroups', kpiGroupsDraftScope);
    editorDrafts.showNotice(anchor, 'outdated');
    return;
  }
  let applied = 0;
  els.kpiGroupsTable.querySelectorAll('tr[data-group-id]').forEach((row) => {
    const cell = cells[row.dataset.groupId];
    const title = row.querySelector('.kpi-group-title');
    if (!cell || !title) return;
    title.value = String(cell.title ?? '');
    row.querySelector('.kpi-group-extra').checked = Boolean(cell.counts_as_extra);
    row.querySelector('.kpi-group-order').value = String(cell.sort_order ?? '');
    setKpiGroupRowActive(row, Boolean(cell.is_active));
    applied += 1;
  });
  if (!applied) {
    editorDrafts.clear('kpiGroups', kpiGroupsDraftScope);
    return;
  }
  updateKpiGroupsDirtyFromForm();
  scheduleKpiGroupsDraft();
  editorDrafts.showNotice(anchor, 'restored', { onDiscard: resetKpiGroupsToSaved });
}

function setKpiGroupsDirty(isDirty) {
  kpiGroupsDirty = isDirty;
  els.kpiGroupsDirty.classList.toggle('visible', isDirty);
  updateServiceManagementControls();
}

function updateKpiGroupControls() {
  const controls = kpiGroupControls({
    canEdit: kpiGroupsEditable(),
    loading: kpiGroupsBusy,
    dirty: kpiGroupsDirty,
    servicesDirty: serviceManagementDirty,
    servicesLoading: serviceManagementLoading,
  });
  els.kpiGroupsTable.querySelectorAll('input, button').forEach((editor) => {
    editor.disabled = controls.inputsDisabled;
  });
  [els.kpiGroupAddTitle, els.kpiGroupAddExtra].forEach((field) => {
    field.disabled = controls.addDisabled;
  });
  els.kpiGroupAddSubmit.disabled = controls.addDisabled;
  els.kpiGroupsSave.disabled = controls.saveDisabled;
  els.kpiGroupsReset.disabled = controls.resetDisabled;
}

function updateKpiGroupsDirtyFromForm() {
  setKpiGroupsDirty(JSON.stringify(collectKpiGroupsPayload()) !== kpiGroupsSavedSnapshot);
}

let kpiGroupsLoadSequence = 0;
async function loadKpiGroups() {
  const sequence = ++kpiGroupsLoadSequence;
  try {
    const payload = await fetchJson('/dashboard/kpi-groups', {});
    if (sequence !== kpiGroupsLoadSequence || kpiGroupsDirty || kpiGroupsBusy) return;
    kpiGroupsData = { groups: sortedGroups(payload.data?.groups || []) };
    showKpiGroupsError('');
  } catch (error) {
    // Same rule as the success path: a failed background re-read must not wipe edits that are still unsaved.
    if (isSupersededRequest(error) || sequence !== kpiGroupsLoadSequence || kpiGroupsDirty || kpiGroupsBusy) return;
    kpiGroupsData = { groups: [] };
    showKpiGroupsError(error.message || t('dash.kpiGroupsLoadFailed'));
    renderKpiGroups();
    return;
  }
  renderKpiGroups();
  restoreKpiGroupsDraft();
}

async function runKpiGroupsMutation(mutate) {
  kpiGroupsBusy = true;
  updateServiceManagementControls();
  clearError();
  showKpiGroupsError('');
  setApiState(t('dash.apiSaving'), 'warn');
  let failure = null;
  try {
    await mutate();
  } catch (error) {
    failure = error;
    setApiState(t('dash.apiConnected'), 'ok');
  } finally {
    kpiGroupsBusy = false;
    updateServiceManagementControls();
  }
  if (failure) {
    if (kpiGroupsStateStale(failure)) {
      await reloadAfterKpiConflict();
    } else {
      const key = kpiGroupErrorKey(failure);
      showKpiGroupsError(key ? t(key) : failure.message);
    }
    return false;
  }
  // Selects, filters and the notice depend on the groups: re-read the catalogue with them.
  discardKpiGroupsDraft();
  setKpiGroupsDirty(false);
  await loadServiceManagement();
  return true;
}

async function saveKpiGroups() {
  if (kpiGroupsBusy || !kpiGroupsDirty) return;
  const current = collectKpiGroupsPayload();
  const problem = kpiGroupsProblem(current);
  if (problem) {
    showKpiGroupsError(t(problem));
    return;
  }
  const changes = kpiGroupChanges(current, JSON.parse(kpiGroupsSavedSnapshot));
  if (!changes.changes.length) {
    setKpiGroupsDirty(false);
    return;
  }
  await runKpiGroupsMutation(() => patchJson('/dashboard/kpi-groups', changes));
}

async function addKpiGroup(event) {
  event.preventDefault();
  if (kpiGroupsBusy || kpiGroupsDirty) return;
  const problem = groupTitleProblem(els.kpiGroupAddTitle.value);
  if (problem) {
    showKpiGroupsError(t(problem));
    return;
  }
  const body = {
    title: normalizeGroupTitle(els.kpiGroupAddTitle.value),
    counts_as_extra: els.kpiGroupAddExtra.checked,
  };
  const ok = await runKpiGroupsMutation(() => postJson('/dashboard/kpi-groups', body));
  if (ok) {
    els.kpiGroupAddTitle.value = '';
    els.kpiGroupAddExtra.checked = true;
  }
}

// Which window the deltas are measured against depends on the preset, and the same dates
// picked two ways can land on two different baselines — so show it rather than let the
// reader guess.
function renderCompareNote(summary) {
  const note = els.compareNote;
  if (!note) return;
  const previous = summary?.previous_period;
  note.hidden = !previous;
  note.textContent = previous
    ? t('dash.overviewCompareNote', {
      start: formatDate(previous.start),
      end: formatDate(previous.end),
    })
    : '';
}

function renderBundle(bundle) {
  const {
    summary,
    revenue_daily: daily = [],
    top_services: services = [],
    extra_services: extraServices = [],
  } = bundle;
  applyFinancialVisibility(summary);
  renderCompareNote(summary);
  renderStaffPersonalScope(summary);
  renderKpi(summary);
  renderStaffBranchMetrics(summary);
  renderVisitMetrics(summary);
  renderClientsMetrics(summary);
  if (summary.financials_hidden) {
    renderRevenueMetrics({});
    renderServicesMetrics(summary);
    destroyChart('revenue');
    destroyChart('services');
    renderServicesTable([]);
    renderExtraServicesTable([]);
  } else {
    renderRevenueMetrics(summary);
    renderServicesMetrics(summary);
    renderRevenueChart(daily);
    renderServicesChart(services.slice(0, 8));
    renderServicesTable(services);
    renderExtraServicesTable(extraServices);
  }
  renderAppointmentsMetrics(summary);
  renderAppointmentsChart(daily);
  renderOpzChart(daily);

  els.periodLabel.textContent = t('dash.subhead');
  els.revenueMeta.textContent = summary.financials_hidden ? '' : t('dash.daysCount', { count: daily.length });
  const appointmentsBreakdown = summary.appointments_breakdown || {};
  els.appointmentsMeta.textContent = appointmentsBreakdown.source_status === 'ready' || appointmentsBreakdown.source_status === 'local'
    ? t('dash.appointmentsCount', { count: formatNumber(appointmentsBreakdown.total) })
    : t('dash.noExactData');
  els.servicesMeta.textContent = t('dash.servicesCount', { count: services.length });
  const revenue = summary.revenue || {};
  els.extraServicesMeta.textContent = summary.financials_hidden
    ? ''
    : t('dash.doneMeta', { count: formatNumber(revenue.extra_service_count) });
  els.tableMeta.textContent = summary.financials_hidden
    ? ''
    : t('dash.totalMoneyMeta', { value: formatMoney(revenue.total) });
}

async function loadBranches() {
  const request = viewRequestScopes.branches.start();
  const branchInputs = [
    ...Object.values(filterEls).map((filter) => filter.branch),
    els.serviceFilterBranch,
  ].filter(Boolean);
  try {
    const payload = await fetchJson('/dashboard/branches', {}, { signal: request.signal, slowState: false });
    if (!request.isCurrent()) return;
    branchOptions = payload.data || [];
    Object.values(filterEls).forEach((filter) => renderBranchOptions(filter));
    renderServiceBranchOptions();
    branchInputs.forEach(clearFilterWarning);
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return;
    branchInputs.forEach((input) => showFilterWarning(input, error.message, () => loadBranches()));
  } finally {
    if (request.isCurrent()) request.finish();
  }
}

function filterPeriod(filter) {
  if (filter.start && filter.end) return { start: filter.start.value, end: filter.end.value };
  if (filter.day) return { start: filter.day.value, end: filter.day.value };
  const range = monthRange(filter.month?.value);
  return range || { start: '', end: '' };
}

// A single select (the services catalogue) lists «all» as its empty option; a multiple one shows it as
// the placeholder when nothing is chosen.
function allOption(select, label) {
  return select.multiple ? '' : `<option value="">${label}</option>`;
}

function fillBranchSelect(select, branches) {
  select.innerHTML = allOption(select, t('dash.allBranches'));
  branches.forEach((branch) => {
    const option = document.createElement('option');
    option.value = branch.id;
    option.textContent = branch.title;
    select.appendChild(option);
  });
}

function renderBranchOptions(filter) {
  const selected = selectedValues(filter.branch);
  const { start, end } = filterPeriod(filter);
  const options = branchesForPeriod(branchOptions, start, end);
  fillBranchSelect(filter.branch, options);
  // A branch the new period cannot reach drops out of the selection (none left: the whole scope), the same way an
  // unknown id always has: keeping it selected would filter by a branch that is not listed.
  const kept = keepListed(selected, options.map((branch) => branch.id));
  setSelectedValues(filter.branch, multiBranchAdministratorRows && singleBranchViewFilters().includes(filter)
    ? personalBranchSelection(currentUser, multiBranchAdministratorRows, options, kept)
    : kept);
  customFilterDropdowns[filter.branch.id]?.refresh();
}

// The level select is built from the staff list the worker select shows, so both follow the same period and branch.
// The chosen levels are kept by their keys: the id set differs between the network and one branch. A level the new list
// no longer has drops out of the selection (none left: all levels); with nothing to choose the select is hidden.
function renderLevelOptions(filter, staffItems) {
  if (!filter.level) return;
  const options = selectableLevelOptions(staffItems, currentUser);
  const selected = levelSelection(options, chosenLevels(filter.level));
  filter.level.innerHTML = options
    .map((option) => `<option value="${escapeHtml(option.value)}" data-key="${escapeHtml(option.key)}">${escapeHtml(option.label)}</option>`)
    .join('');
  setSelectedValues(filter.level, selected);
  customFilterDropdowns[filter.level.id]?.refresh();
  const field = filter.level.closest('label');
  if (field) field.hidden = !options.length;
  filter.level.closest('.toolbar')?.classList.toggle('toolbar--level', options.length > 0);
}

function clearSelection(select) {
  setSelectedValues(select, []);
  customFilterDropdowns[select.id]?.refresh();
}

// People and levels exclude each other: the last choice wins and clears the other select.
function bindStaffLevelExclusion(filter, load) {
  filter.staff.addEventListener('change', () => {
    if (selectedValues(filter.staff).length) clearSelection(filter.level);
    load();
  });
  filter.level.addEventListener('change', () => {
    if (selectedValues(filter.level).length) clearSelection(filter.staff);
    load();
  });
}

async function loadStaff(filter, { force = false } = {}) {
  if (force) loadedStaffFilters.delete(filter);
  if (loadedStaffFilters.has(filter)) return 'ready';
  const request = requestScopeForStaff(filter).start();
  try {
    const { start, end } = filterPeriod(filter);
    const payload = await fetchJson('/dashboard/staff', {
      company_ids: idListParam(selectedValues(filter.branch)),
      start_date: start,
      end_date: end,
    }, {
      retry: () => loadStaff(filter, { force: true }),
      signal: request.signal,
      slowState: false,
    });
    if (!request.isCurrent()) return 'superseded';
    // Read after the response: a choice made while the list was loading has already reloaded the data.
    const selected = selectedValues(filter.staff);
    const staffOptions = ADMINISTRATOR_ONLY_FILTERS().includes(filter)
      ? administratorsOnly(payload.data)
      : payload.data || [];
    filter.staff.innerHTML = '';
    // The branch is named in the label unless exactly one is chosen: the list then spans several.
    const singleBranch = selectedValues(filter.branch).length === 1;
    staffOptions.forEach((staff) => {
      const option = document.createElement('option');
      option.value = staff.id;
      const { name, text } = staffOption(staff, {
        branchTitle: singleBranch ? '' : branchRowTitle(staff, t),
        translate: t,
      });
      option.textContent = text;
      option.dataset.name = name;
      filter.staff.appendChild(option);
    });
    setSelectedValues(filter.staff, keepListed(selected, staffOptions.map((staff) => staff.id)));
    customFilterDropdowns[filter.staff.id]?.refresh();
    renderLevelOptions(filter, staffOptions);
    loadedStaffFilters.add(filter);
    staffItemsByFilter.set(filter, staffOptions);
    clearFilterWarning(filter.staff);
    return 'ready';
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return 'superseded';
    showFilterWarning(filter.staff, error.message, () => loadStaff(filter, { force: true }));
    return 'failed';
  } finally {
    if (request.isCurrent()) request.finish();
  }
}

// The list reloads for the chosen branches and the chosen people absent from it drop out of the selection (loadStaff).
async function refreshStaffForBranch(filter, loadView) {
  const branchKey = () => idListParam(selectedValues(filter.branch));
  const expectedBranch = branchKey();
  const status = await loadStaff(filter, { force: true });
  if (!staffRefreshAllowsDataLoad(status, expectedBranch, branchKey(), filterForView(activeView) === filter)) return;
  await loadView();
}

function filterForView(view) {
  if (view === 'plan') return filterEls.plan;
  if (view === 'reviewFacts') return filterEls.reviewFacts;
  if (view === 'opzFacts') return filterEls.opzFacts;
  if (view === 'yandexPayFacts') return filterEls.yandexPay;
  if (view === 'yandexPayMonthly') return filterEls.yandexPayMonthly;
  return filterEls.overview;
}

// A personal administrator with rows in several branches is on ONE branch of the Overview and Plan/fact (see
// personalScope.js): both views open on the branch he works in now, and their branch and employee selects take a single
// choice, so neither a ticked pair nor «all» can clamp the request to a group of his own rows. Decided once, after the
// branch and staff lists exist and before the first data request: not inside loadBranches(), which runs concurrently
// with the staff list (see startSession). The staff list of a filter that received a branch is stale (it spans both), so
// it is dropped and, for the active view, reloaded here. The reports viewer is not restricted: reports always count
// by the master of a visit, and the group of his own rows is exactly what that reading means.
async function applyPersonalBranchDefault() {
  if (canPickLevel(currentUser)) return;
  await loadStaff(filterEls.overview);
  const ownStaff = staffItemsByFilter.get(filterEls.overview) || [];
  if (!isMultiBranchAdministrator(currentUser, ownStaff)) return;
  multiBranchAdministratorRows = ownStaff;
  singleBranchViewFilters().forEach((filter) => {
    const { start, end } = filterPeriod(filter);
    const selected = selectedValues(filter.branch);
    const next = personalBranchSelection(currentUser, ownStaff, branchesForPeriod(branchOptions, start, end), selected);
    if (idListParam(next) !== idListParam(selected)) {
      setSelectedValues(filter.branch, next);
      customFilterDropdowns[filter.branch.id]?.refresh();
      loadedStaffFilters.delete(filter);
    }
    setSelectExclusive(filter.branch);
    setSelectExclusive(filter.staff);
  });
  const active = filterForView(activeView);
  if (singleBranchViewFilters().includes(active) && !loadedStaffFilters.has(active)) {
    await loadStaff(active);
  }
}

async function ensureStaffForView(view) {
  if (view === 'planSettings' || view === 'serviceManagement' || view === 'reports' || view === 'yandexPayMonthly') return;
  await loadStaff(filterForView(view));
}

function filterParams(filter) {
  return {
    start_date: filter.start.value,
    end_date: filter.end.value,
    ...scopeParams(filter),
  };
}

function setFilterLoading(filter, isLoading) {
  filter.load.disabled = isLoading;
  filter.load.textContent = isLoading ? t('common.loadingShort') : t('dash.refresh');
}

async function loadSyncStatus() {
  const request = viewRequestScopes.syncStatus.start();
  try {
    const payload = await fetchJson('/dashboard/widget/sync_status', undefined, {
      signal: request.signal,
      slowState: false,
    });
    if (!request.isCurrent()) return;
    const sync = payload.data?.sync || {};
    const lastRun = sync.last_run;
    const lastSuccessfulAt = sync.last_successful_sync_at
      || (lastRun?.status === 'success' ? lastRun.finished_at : null);
    const updatedAt = lastSuccessfulAt ? formatBranchDateTime(lastSuccessfulAt) ?? lastSuccessfulAt : null;
    const failed = Boolean(sync.tenant_sync_failed);
    els.syncState.classList.toggle('sync-state--warning', failed);
    if (failed) {
      els.syncState.textContent = updatedAt
        ? t('dash.syncTenantFailed', { value: updatedAt })
        : t('dash.syncTenantFailedNoUpdates');
    } else {
      els.syncState.textContent = updatedAt
        ? t('dash.syncUpdatedAt', { value: updatedAt })
        : t('dash.syncNoSuccessfulUpdates');
    }
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return;
    els.syncState.textContent = t('dash.syncStatusUnavailable');
  } finally {
    if (request.isCurrent()) request.finish();
  }
}

function viewFromLocation() {
  let view = 'overview';
  if (window.location.pathname.replace(/\/+$/, '') === '/reports' || window.location.pathname.startsWith('/reports/')) view = 'reports';
  else if (window.location.hash === '#plan-fact') view = 'plan';
  else if (window.location.hash === '#plan-settings') view = 'planSettings';
  else if (window.location.hash === '#services') view = 'serviceManagement';
  else if (window.location.hash === '#review-facts') view = 'reviewFacts';
  else if (window.location.hash === '#opz-facts') view = 'opzFacts';
  else if (window.location.hash === '#yandex-pay') view = YANDEX_PAY_TAB;
  else if (window.location.hash === '#yandex-pay-daily') view = 'yandexPayFacts';
  else if (window.location.hash === '#yandex-pay-monthly') view = 'yandexPayMonthly';
  return accessibleView(view);
}

// .tabs scrolls horizontally on narrow screens; scrollIntoView would also move the
// page vertically, so nudge scrollLeft directly instead.
function scrollActiveTabIntoView(link) {
  const nav = link.closest('.tabs');
  if (!nav) return;
  const navRect = nav.getBoundingClientRect();
  const linkRect = link.getBoundingClientRect();
  if (linkRect.left < navRect.left) {
    nav.scrollLeft -= navRect.left - linkRect.left;
  } else if (linkRect.right > navRect.right) {
    nav.scrollLeft += linkRect.right - navRect.right;
  }
}

// Views with 14-column tables get a wider work area so they fit without a sideways scroll.
const WIDE_VIEWS = new Set(['plan', 'planSettings', 'reports']);

function setActiveView(view) {
  view = accessibleView(view);
  const previousView = activeView;
  if (view !== previousView) cancelPeriodReloads();
  Object.entries(viewRequestScopes).forEach(([requestView, scope]) => {
    if (requestView === 'branches' || requestView === 'syncStatus' || requestView === view) return;
    scope.abort();
    viewLoaders[requestView]?.stop();
  });
  // An aborted load never reaches its own finally, which would leave Save disabled for good.
  if (view !== 'planSettings' && planSettingsLoading && !planSettingsSaving) setPlanSettingsLoading(false);
  if (previousView === 'reports' && view !== 'reports') reportsController?.clear({ keepCatalog: true });
  activeView = view;
  els.overviewView.classList.toggle('active', view === 'overview');
  els.planView.classList.toggle('active', view === 'plan');
  els.planSettingsView.classList.toggle('active', view === 'planSettings');
  els.serviceManagementView.classList.toggle('active', view === 'serviceManagement');
  els.reviewFactsView.classList.toggle('active', view === 'reviewFacts');
  els.opzFactsView.classList.toggle('active', view === 'opzFacts');
  els.yandexPayView.classList.toggle('active', view === 'yandexPayFacts');
  els.yandexPayMonthlyView.classList.toggle('active', view === 'yandexPayMonthly');
  if (MANUAL_FACT_VIEWS.has(view) || view === 'yandexPayFacts' || view === 'yandexPayMonthly') limitManualFactPeriods();
  els.reportsView.classList.toggle('active', view === 'reports');
  els.shell.classList.toggle('shell--wide', WIDE_VIEWS.has(view));
  // Read per activation: a tab left open across midnight would keep offering the old "today".
  refreshPeriodSteps();
  els.viewLinks.forEach((link) => {
    const isActive = link.dataset.viewLink === view || (link.dataset.viewLink === YANDEX_PAY_TAB && isYandexPayView(view));
    link.classList.toggle('active', isActive);
    if (isActive) scrollActiveTabIntoView(link);
  });
  updateFloatingEditorSave();
  jumpNav.refresh();
  const labels = {
    overview: t('dash.subhead'),
    plan: t('dash.planSubhead'),
    planSettings: t('dash.planSettingsSubhead'),
    serviceManagement: t('dash.serviceManagementSubhead'),
    reviewFacts: t('dash.reviewFactsSubhead'),
    opzFacts: t('dash.opzFactsSubhead'),
    yandexPayFacts: t('dash.yandexPaySubhead'),
    yandexPayMonthly: t('dash.yandexPayMonthlySubhead'),
    reports: t('dash.reportsSubhead'),
  };
  els.periodLabel.textContent = labels[view] || labels.overview;
}

async function loadPlanFact() {
  const filter = filterEls.plan;
  const request = beginViewRequest('plan');
  clearError();
  setFilterLoading(filter, true);

  // Sync status is independent of the view payload, so start it in parallel. It never rejects.
  const syncStatus = loadSyncStatus();
  try {
    // The scope (branches, people, levels) rides along on these two requests only (plan/fact and the Overview bundle).
    const payload = await fetchJson('/dashboard/widget/plan_fact', filterParams(filter), {
      retry: () => loadPlanFact(),
      signal: request.signal,
    });
    if (!request.isCurrent()) return;
    currentPlanFactPayload = payload.data;
    renderPlanColumnPicker();
    renderCurrentPlanFact();
    markViewLoaded('plan');
    clearError();
    setLoadedApiState(payload.data, { empty: !payload.data?.groups?.length });
    await syncStatus;
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return;
    showError(error.message, { apiStatus: error.apiStatus, retry: () => loadPlanFact() });
  } finally {
    if (request.isCurrent()) {
      setFilterLoading(filter, false);
      request.finish();
    }
  }
}

async function loadDashboard() {
  const filter = filterEls.overview;
  const request = beginViewRequest('overview');
  clearError();
  setFilterLoading(filter, true);

  const syncStatus = loadSyncStatus();
  try {
    const payload = await fetchJson('/dashboard/bundle', {
      ...filterParams(filter),
      period_preset: overviewPreset,
    }, {
      retry: () => loadDashboard(),
      signal: request.signal,
    });
    if (!request.isCurrent()) return;
    renderBundle(payload.data);
    markViewLoaded('overview');
    clearError();
    setLoadedApiState(payload.data, { empty: !payload.data?.summary });
    await syncStatus;
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return;
    showError(error.message, { apiStatus: error.apiStatus, retry: () => loadDashboard() });
  } finally {
    if (request.isCurrent()) {
      setFilterLoading(filter, false);
      request.finish();
    }
  }
}

async function loadCurrentView() {
  if (activeView === 'plan') {
    await loadPlanFact();
  } else if (activeView === 'planSettings') {
    await loadPlanSettings();
  } else if (activeView === 'serviceManagement') {
    await loadServiceManagement();
  } else if (manualEditors.byView[activeView]) {
    await manualEditors.byView[activeView].load();
  } else if (activeView === 'reports') {
    await reportsController?.loadFromLocation();
  } else {
    await loadDashboard();
  }
}

function accountDisplayName(user) {
  const fullName = user?.full_name?.trim();
  if (fullName) return fullName;
  return user?.email?.split('@')[0] || '';
}

function tenantOptionLabel(tenant) {
  const branchText = t('dash.branchesMeta', { count: tenant.branch_count || 0 });
  return `${tenant.label || `Tenant ${tenant.id}`} · ${branchText}`;
}

async function setupPlatformTenantSelector() {
  selectedTenant = null;
  if (els.tenantSwitcher) {
    els.tenantSwitcher.hidden = true;
  }

  if (currentUser?.role !== 'platform_admin') {
    setSelectedPortalAccountId('');
    return true;
  }

  const payload = await authFetch('/auth/portal-accounts');
  const tenants = payload.data || [];
  if (!els.tenantSwitcher || !els.tenantSelect) {
    return tenants.length > 0;
  }

  els.tenantSwitcher.hidden = false;
  els.tenantSelect.innerHTML = '';
  tenants.forEach((tenant) => {
    const option = document.createElement('option');
    option.value = tenant.id;
    option.textContent = tenantOptionLabel(tenant);
    els.tenantSelect.appendChild(option);
  });

  if (!tenants.length) {
    setSelectedPortalAccountId('');
    els.tenantSelect.disabled = true;
    if (els.tenantMeta) {
      els.tenantMeta.textContent = t('dash.noBusinessNetworks');
    }
    showError(t('dash.noPlatformTenants'));
    return false;
  }

  const storedTenantId = getSelectedPortalAccountId();
  selectedTenant = tenants.find((tenant) => String(tenant.id) === storedTenantId)
    || tenants.find((tenant) => Number(tenant.branch_count || 0) > 0)
    || tenants[0];
  setSelectedPortalAccountId(selectedTenant.id);
  els.tenantSelect.disabled = false;
  els.tenantSelect.value = String(selectedTenant.id);
  if (els.tenantMeta) {
    els.tenantMeta.textContent = selectedTenant.branch_count
      ? t('dash.selectedNetworkData')
      : t('dash.selectedNetworkNoBranches');
  }

  if (!selectedTenant.branch_count) {
    showError(t('dash.selectedNetworkNoConnectedBranches'));
    return false;
  }
  return true;
}

async function startDemoSession() {
  setSelectedPortalAccountId('');
  await authFetch('/auth/demo-login', { method: 'POST' });
  setSelectedPortalAccountId('');
}

async function loadStartupUser() {
  let me = null;
  try {
    me = await loadCurrentUserQuietly();
  } catch (error) {
    if (!DEMO_AUTOLOGIN) {
      throw error;
    }
    await startDemoSession();
    return loadCurrentUserQuietly();
  }

  if (DEMO_AUTOLOGIN && me?.data?.is_demo !== true) {
    await startDemoSession();
    return loadCurrentUserQuietly();
  }
  return me;
}

async function startSession() {
  clearError();
  if (!apiKey) {
    let me;
    try {
      me = await acquireStartupSession(loadStartupUser);
    } catch (error) {
      if (requiresLogin(error)) {
        redirectToLogin();
        return;
      }
      showError(t('authErrors.temporaryUnavailable'), { apiStatus: 'error', retry: () => startSession() });
      return;
    }

    currentUser = me.data;
    editorDrafts.purgeForeign();
    const onboardingOk = await ensureOnboardingComplete(currentUser);
    if (!onboardingOk) return;
    const isDemo = currentUser?.is_demo === true;
    document.body.classList.toggle('demo-mode', isDemo);
    updateFloatingEditorSave();
    const demoBanner = document.getElementById('demo-banner');
    if (demoBanner) {
      demoBanner.hidden = !isDemo;
    }
    const profileLink = document.getElementById('user-profile-link');
    const profileName = document.getElementById('user-profile-name');
    const profileRole = document.getElementById('user-profile-role');
    if (profileLink) {
      profileLink.hidden = false;
    }
    if (profileName) {
      profileName.textContent = accountDisplayName(me.data);
    }
    if (profileRole) {
      profileRole.textContent = roleLabel(me.data.role);
    }
    applyDashboardPermissions();

    try {
      const canLoadTenantData = await setupPlatformTenantSelector();
      if (!canLoadTenantData) {
        setApiState(t('dash.apiNoTenant'), 'warn');
        return;
      }
    } catch (error) {
      showError(error.message);
      setApiState(t('dash.apiTenantError'), 'error');
      return;
    }
  } else {
    setSelectedPortalAccountId('');
    applyDashboardPermissions();
  }
  setActiveView(viewFromLocation());
  const existingPosition = Number(history.state?.[HISTORY_POSITION_KEY]);
  historyPosition = Number.isFinite(existingPosition) ? existingPosition : 0;
  replaceDashboardHistory({ view: activeView });
  // Safe to run concurrently because loadStaff() reads the branch selection SYNCHRONOUSLY,
  // before its first await, so the value it sends is deterministically empty regardless of
  // which request resolves first. That synchronous read is the load-bearing part, not the
  // emptiness of the select: the later read (after the /dashboard/staff await, where the
  // label is built) IS order-dependent, and is benign today only because renderBranchOptions
  // also resolves to an empty selection on a cold start. Give loadBranches() a preselected branch — a
  // restored selection, a single-branch tenant — and that later read becomes a
  // network-timing race. Re-check it before adding any such preselection: the one that exists
  // (applyPersonalBranchDefault) runs after both lists have arrived, never inside loadBranches().
  // The first paint waits for the branch and staff lists before the view's own request begins.
  viewLoaders[activeView]?.start('first');
  try {
    await Promise.all([loadBranches(), ensureStaffForView(activeView)]);
    await applyPersonalBranchDefault();
    await loadCurrentView();
  } catch (error) {
    viewLoaders[activeView]?.stop();
    throw error;
  }
}

async function init() {
  reportsController = initReports({
    clearError,
    showError,
    setApiState,
    pushHistory: pushDashboardHistory,
    replaceHistory: replaceDashboardHistory,
    currentUser: () => currentUser,
  });
  mountLanguageSwitcher(document.getElementById('lang-switcher'), {
    beforeChange: () => runDashboardNavigation(async () => {}),
    afterChange: () => window.location.reload(),
  });
  [filterEls.overview, filterEls.plan].forEach((filter) => defaultDates(filter));
  refreshPeriodSteps();
  setManualFactDefaults();
  highlightOverviewPreset(overviewPreset);
  els.planSettingsMonth.value = currentMonthValue();
  renderServicesTable([]);
  renderExtraServicesTable([]);
  renderServiceManagement({ rows: [], categories: [] });
  kpiGroupsData = { groups: [] };
  renderKpiGroups();
  await startSession();
}

filterEls.overview.load.addEventListener('click', () => loadDashboard());
els.tenantSelect?.addEventListener('change', async () => {
  const requestedTenantId = els.tenantSelect.value;
  const changed = await runDashboardNavigation(async () => {
    setSelectedPortalAccountId(requestedTenantId);
    window.location.reload();
  });
  if (!changed) els.tenantSelect.value = String(selectedTenant?.id || '');
});
[filterEls.overview.start, filterEls.overview.end].forEach((input) => {
  input.addEventListener('change', () => {
    clearOverviewPeriodChoice();
    refilterForPeriod(filterEls.overview);
  });
});
filterEls.overview.month.addEventListener('change', async () => {
  if (!applyFilterMonth(filterEls.overview)) return;
  overviewPreset = 'month';
  // The quick button says "this month", so it only lights up for the month it means —
  // the baseline stays month-over-month for every other one.
  highlightOverviewPreset(
    filterEls.overview.month.value === monthValue(branchToday()) ? 'month' : '',
  );
  if (await refilterForPeriod(filterEls.overview)) loadDashboard();
});
filterEls.overview.branch.addEventListener('change', async () => {
  await refreshStaffForBranch(filterEls.overview, loadDashboard);
});
bindStaffLevelExclusion(filterEls.overview, () => loadDashboard());
els.overviewPresetButtons.forEach((button) => {
  button.addEventListener('click', async () => {
    setOverviewPreset(button.dataset.overviewPreset || 'month');
    // Assigning the dates fires no change event, so the selectors would keep the old window's lists.
    if (await refilterForPeriod(filterEls.overview)) loadDashboard();
  });
});

filterEls.plan.load.addEventListener('click', () => loadPlanFact());
[filterEls.plan.start, filterEls.plan.end].forEach((input) => {
  input.addEventListener('change', () => {
    filterEls.plan.month.value = '';
    refilterForPeriod(filterEls.plan);
  });
});
filterEls.plan.month.addEventListener('change', async () => {
  if (applyFilterMonth(filterEls.plan) && await refilterForPeriod(filterEls.plan)) loadPlanFact();
});
filterEls.plan.branch.addEventListener('change', async () => {
  await refreshStaffForBranch(filterEls.plan, loadPlanFact);
});

// Period steps ‹ › (and ←/→): the Overview keeps its preset, Plan/fact steps by month while the
// month picker holds one. Each step reuses its view's reload path; stale responses are dropped by
// the view's request supersession, so quick repeated steps never interleave.
const periodSteps = {};

function planPeriodUnit() {
  return stepUnit('', filterEls.plan.month.value);
}

function refreshPeriodSteps() {
  const views = {
    overview: [filterEls.overview, overviewPreset],
    plan: [filterEls.plan, planPeriodUnit()],
  };
  Object.entries(views).forEach(([view, [filter, preset]]) => {
    const buttons = periodSteps[view];
    if (!buttons) return;
    const range = { start: filter.start.value, end: filter.end.value, preset };
    buttons.prev.disabled = !shiftPeriod(range, -1);
    buttons.next.disabled = !shiftPeriod(range, 1);
  });
}

// The window and the controls move at once; the reload waits for the last step, so fast clicks and key taps
// cost one request (an abandoned one keeps running on the server).
const overviewReload = createTrailingTimer(async () => {
  if (await refilterForPeriod(filterEls.overview)) loadDashboard();
});
const planReload = createTrailingTimer(async () => {
  if (await refilterForPeriod(filterEls.plan)) loadPlanFact();
});
const cancelPeriodReloads = () => {
  overviewReload.cancel();
  planReload.cancel();
};
window.addEventListener('portal:session-transition', cancelPeriodReloads);

function stepOverviewPeriod(step) {
  const filter = filterEls.overview;
  const next = shiftPeriod(
    { start: filter.start.value, end: filter.end.value, preset: overviewPreset },
    step,
  );
  if (!next) return;
  filter.start.value = next.start;
  filter.end.value = next.end;
  filter.month.value = overviewPreset === 'month' ? monthOfRange(next.start, next.end) : '';
  const presetWindow = overviewPreset ? overviewPresetRange(overviewPreset) : null;
  highlightOverviewPreset(
    presetWindow
      && inputDateValue(presetWindow.start) === next.start
      && inputDateValue(presetWindow.end) === next.end
      ? overviewPreset
      : '',
  );
  refreshPeriodSteps();
  overviewReload.schedule();
}

function stepPlanPeriod(step) {
  const filter = filterEls.plan;
  const unit = planPeriodUnit();
  const next = shiftPeriod({ start: filter.start.value, end: filter.end.value, preset: unit }, step);
  if (!next) return;
  filter.start.value = next.start;
  filter.end.value = next.end;
  if (unit) filter.month.value = monthOfRange(next.start, next.end);
  refreshPeriodSteps();
  planReload.schedule();
}

[
  ['overview', filterEls.overview, stepOverviewPeriod],
  ['plan', filterEls.plan, stepPlanPeriod],
].forEach(([view, filter, onStep]) => {
  periodSteps[view] = mountPeriodStep(filter.month, {
    prevLabel: t('common.periodPrev'),
    nextLabel: t('common.periodNext'),
    onStep,
  });
  [filter.month, filter.start, filter.end].forEach((input) => {
    // A hand-made change loads on its own; the step's pending reload would only repeat it.
    input.addEventListener('change', () => {
      (view === 'overview' ? overviewReload : planReload).cancel();
      refreshPeriodSteps();
    });
  });
});
els.overviewPresetButtons.forEach((button) => button.addEventListener('click', () => {
  overviewReload.cancel();
  refreshPeriodSteps();
}));
refreshPeriodSteps();

// The last node pressed: the browser scrolls its scroll box on ←/→ even though focus stays on the body.
let lastPointerTarget = null;
document.addEventListener('pointerdown', (event) => { lastPointerTarget = event.target; }, true);

// ←/→ click the matching step button, so the keyboard and the mouse share one path.
document.addEventListener('keydown', (event) => {
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
  if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
  if (event.defaultPrevented || event.isComposing || event.repeat) return;
  if (event.target instanceof Element
    && event.target.closest('input, textarea, select, [contenteditable], .custom-select')) return;
  if (document.querySelector('dialog[open], .idle-modal:not([hidden]), .reauth-modal:not([hidden])')) return;
  if (!els.planColumnMenu.hidden) return;
  if (lastPointerTarget && !lastPointerTarget.isConnected) lastPointerTarget = null;
  if (insideHorizontalScroller(event.target) || insideHorizontalScroller(lastPointerTarget)) return;
  const scope = {
    overview: '#overview-view',
    plan: '#plan-view',
    reports: '#reports-viewer.visible',
  }[activeView];
  if (!scope) return;
  const step = event.key === 'ArrowLeft' ? -1 : 1;
  const button = document.querySelector(`${scope} [data-period-step="${step}"]`);
  if (!button || button.disabled || button.closest('[hidden]')) return;
  event.preventDefault();
  button.click();
});
bindStaffLevelExclusion(filterEls.plan, () => loadPlanFact());
els.planViewButtons.forEach((button) => {
  button.addEventListener('click', () => setPlanViewMode(button.dataset.planView));
});
els.planSnapshot.addEventListener('click', openPlanSnapshot);
syncPlanViewButtons();
updatePlanColumnPickerState();
els.planColumnToggle.addEventListener('click', () => {
  setPlanColumnPickerOpen(els.planColumnMenu.hidden);
});
els.planColumnList.addEventListener('change', (event) => {
  const input = event.target.closest('[data-plan-metric-code]');
  if (!input) return;
  applyPlanMetricVisibility(
    setPlanMetricHidden(
      planMetricOptions(),
      hiddenPlanMetricCodes,
      input.dataset.planMetricCode,
      !input.checked,
    ),
  );
});
els.planColumnsHideMoney.addEventListener('click', () => {
  applyPlanMetricVisibility(hideMoneyPlanMetrics(planMetricOptions(), hiddenPlanMetricCodes));
});
els.planColumnsShowAll.addEventListener('click', () => {
  applyPlanMetricVisibility(new Set());
});
document.addEventListener('click', (event) => {
  if (!els.planColumnPicker.contains(event.target)) setPlanColumnPickerOpen(false);
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !els.planColumnMenu.hidden) {
    setPlanColumnPickerOpen(false, { restoreFocus: true });
  }
});
els.floatingEditorSaveButton.addEventListener('click', () => {
  if (activeView === 'planSettings') savePlanSettings();
  else if (activeView === 'serviceManagement') {
    // The two editors lock each other, so at most one holds edits.
    if (kpiGroupsDirty) saveKpiGroups();
    else saveServiceManagement();
  } else manualEditors.byView[activeView]?.save();
});
els.planSettingsLoad.addEventListener('click', () => reloadPlanSettingsMonth());
els.planSettingsMonth.addEventListener('change', () => reloadPlanSettingsMonth());
els.planSettingsCopy.addEventListener('click', () => copyPreviousPlanSettings());
els.planSettingsReset.addEventListener('click', resetPlanSettingsToSaved);
els.planSettingsSave.addEventListener('click', () => savePlanSettings());
[els.planSettingsBranches, els.planSettingsStaff].forEach((container) => {
  container.addEventListener('input', () => {
    updatePlanSettingsDirtyFromForm();
    schedulePlanSettingsDraft();
  });
});
els.serviceFilterLoad.addEventListener('click', () => reloadServiceManagement());
els.serviceFilterBranch.addEventListener('change', () => reloadServiceManagement());
els.serviceFilterCategory.addEventListener('change', () => reloadServiceManagement());
els.serviceFilterGroup.addEventListener('change', () => reloadServiceManagement());
els.serviceUnreviewedShow.addEventListener('click', () => {
  // The notice counts the whole backlog, so the list it opens must not stay narrowed by an earlier branch or search.
  els.serviceFilterBranch.value = '';
  els.serviceFilterCategory.value = '';
  els.serviceFilterQuery.value = '';
  els.serviceFilterGroup.value = 'unreviewed';
  serviceFilterDropdowns.forEach((dropdown) => dropdown.refresh());
  reloadServiceManagement();
});
els.serviceFilterQuery.addEventListener('keydown', (event) => {
  if (event.key === 'Enter') reloadServiceManagement();
});
['input', 'change'].forEach((type) => els.serviceCatalogTable.addEventListener(type, (event) => {
  if (!editEventChecksDraft(event)) return;
  updateServiceManagementDirtyFromForm();
  scheduleServiceManagementDraft();
}));
els.serviceManagementSave.addEventListener('click', () => saveServiceManagement());
['input', 'change'].forEach((type) => els.kpiGroupsTable.addEventListener(type, (event) => {
  if (!editEventChecksDraft(event)) return;
  updateKpiGroupsDirtyFromForm();
  scheduleKpiGroupsDraft();
}));
els.kpiGroupsTable.addEventListener('click', (event) => {
  const button = event.target.closest('.kpi-group-toggle');
  if (!button || button.disabled) return;
  const row = button.closest('tr');
  setKpiGroupRowActive(row, row.dataset.active !== '1');
  updateKpiGroupsDirtyFromForm();
  scheduleKpiGroupsDraft();
});
els.kpiGroupAddForm.addEventListener('submit', (event) => addKpiGroup(event));
els.kpiGroupsSave.addEventListener('click', () => saveKpiGroups());
els.kpiGroupsReset.addEventListener('click', () => {
  if (!kpiGroupsBusy) resetKpiGroupsToSaved();
});
els.serviceManagementReset.addEventListener('click', resetServiceManagementToSaved);

function closeCardHints(except = null) {
  document.querySelectorAll('[data-card-hint].is-open').forEach((button) => {
    if (button === except) return;
    button.classList.remove('is-open');
  });
}

// Hover and focus are handled in CSS; this only covers touch, where neither fires.
document.addEventListener('click', (event) => {
  const hint = event.target.closest('[data-card-hint]');
  closeCardHints(hint);
  if (!hint) return;
  hint.classList.toggle('is-open');
});

// Escape must dismiss a tooltip opened by hover too, and CSS :hover cannot be cleared
// from script — so suppress the whole layer until the user moves on. Any pointer move,
// keystroke or focus change lifts it: leaving it to the pointer alone would lock a
// keyboard-only user out of every hint for the rest of the session.
function releaseCardHints() {
  document.body.classList.remove('hints-dismissed');
}

document.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') {
    releaseCardHints();
    return;
  }
  closeCardHints();
  if (document.body.classList.contains('hints-dismissed')) return;
  document.body.classList.add('hints-dismissed');
  document.addEventListener('pointermove', releaseCardHints, { once: true });
  document.addEventListener('focusin', releaseCardHints, { once: true });
});

document.addEventListener('click', async (event) => {
  const link = event.target.closest('[data-report-link]');
  if (!link || !shouldHandleSameTabNavigation(event)) return;
  const href = link.getAttribute('href');
  if (!href || !href.startsWith('/reports')) return;
  event.preventDefault();
  await runDashboardNavigation(async () => {
    pushDashboardHistory({ view: 'reports' }, href);
    setActiveView('reports');
    await ensureStaffForView('reports');
    await loadCurrentView();
  });
});

els.viewLinks.forEach((link) => {
  link.addEventListener('click', async (event) => {
    const requested = link.dataset.viewLink;
    if (!requested || !shouldHandleSameTabNavigation(event)) return;
    // The tab opens one of its editors: the URL and history name that editor, not the tab.
    const view = requested === YANDEX_PAY_TAB ? defaultYandexPayView() : requested;
    event.preventDefault();
    if (!canAccessView(view)) {
      await runDashboardNavigation(async () => {
        replaceDashboardHistory({ view: 'overview' }, dashboardPath('overview'));
        setActiveView('overview');
        await ensureStaffForView('overview');
        await loadCurrentView();
      });
      return;
    }
    await runDashboardNavigation(async () => {
      pushDashboardHistory({ view }, dashboardPath(view));
      setActiveView(view);
      await ensureStaffForView(view);
      await loadCurrentView();
    });
  });
});

els.profileSettingsLink?.addEventListener('click', async (event) => {
  if (!shouldHandleSameTabNavigation(event)) return;
  const href = els.profileSettingsLink.getAttribute('href');
  if (!href) return;
  event.preventDefault();
  await runDashboardNavigation(async () => {
    window.location.assign(href);
  });
});

function navigationNeedsGuard() {
  return protectedSavePending()
    || hasProtectedDirtyChanges();
}

window.addEventListener('popstate', async (event) => {
  const targetPosition = Number(event.state?.[HISTORY_POSITION_KEY]);
  const needsGuard = navigationNeedsGuard();
  const decision = historyNavigationDecision({
    targetPosition,
    currentPosition: historyPosition,
    restorationPosition: suppressedHistoryTraversal?.expectedPosition ?? null,
    handlingNavigation: handlingHistoryNavigation,
    needsGuard,
  });

  if (decision.type === 'completeRestoration') {
    historyPosition = decision.position;
    const { resolve } = suppressedHistoryTraversal;
    suppressedHistoryTraversal = null;
    resolve();
    return;
  }

  if (decision.type === 'restore') {
    if (!decision.delta) return;
    if (suppressedHistoryTraversal) {
      history.go(decision.delta);
      return;
    }
    const correction = restoreHistoryPosition(decision.delta);
    historyCorrectionPromise = correction;
    try {
      await correction;
    } finally {
      if (historyCorrectionPromise === correction) historyCorrectionPromise = null;
    }
    return;
  }

  if (decision.type === 'guard') {
    handlingHistoryNavigation = true;
    try {
      await restoreHistoryPosition(decision.delta);
      await runDashboardNavigation(async () => {
        if (historyCorrectionPromise) await historyCorrectionPromise;
        history.go(-decision.delta);
      });
    } finally {
      handlingHistoryNavigation = false;
    }
    return;
  }

  if (decision.type === 'guardUnknown') {
    const targetUrl = window.location.href;
    const nextView = viewFromLocation();
    replaceDashboardHistory({ view: activeView }, currentHistoryUrl);
    handlingHistoryNavigation = true;
    try {
      await runDashboardNavigation(async () => {
        pushDashboardHistory({ view: nextView }, targetUrl);
        setActiveView(nextView);
        await ensureStaffForView(nextView);
        await loadCurrentView();
      });
    } finally {
      handlingHistoryNavigation = false;
    }
    return;
  }

  if (decision.position !== null) historyPosition = decision.position;
  currentHistoryUrl = window.location.href;
  const nextView = viewFromLocation();
  if (nextView === activeView && nextView !== 'reports') return;
  setActiveView(nextView);
  await ensureStaffForView(nextView);
  await loadCurrentView();
});
window.addEventListener('hashchange', async (event) => {
  const taggedPosition = Number(history.state?.[HISTORY_POSITION_KEY]);
  if (Number.isFinite(taggedPosition)) return;

  const nextView = viewFromLocation();
  const targetPosition = historyPosition + 1;
  history.replaceState({
    ...(history.state || {}),
    view: nextView,
    [HISTORY_POSITION_KEY]: targetPosition,
  }, '', event.newURL);

  const needsGuard = navigationNeedsGuard();
  if (!needsGuard) {
    historyPosition = targetPosition;
    currentHistoryUrl = event.newURL;
    setActiveView(nextView);
    await ensureStaffForView(nextView);
    await loadCurrentView();
    return;
  }

  handlingHistoryNavigation = true;
  try {
    await restoreHistoryPosition(-1);
    await runDashboardNavigation(async () => {
      history.go(1);
    });
  } finally {
    handlingHistoryNavigation = false;
  }
});
window.addEventListener('beforeunload', (event) => {
  if (sessionLeaving || !hasUnsavedEditorWork()) return;
  event.preventDefault();
  event.returnValue = '';
});
init();
