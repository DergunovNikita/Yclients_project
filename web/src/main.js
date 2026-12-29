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
import { createChartKit } from './chartKit.js';
import { enhanceSelect, setSelectExclusive } from './customSelect.js';
import { mountJumpNav } from './jumpNav.js';
import {
  acquireStartupSession,
  ensureOnboardingComplete,
  getSelectedPortalAccountId,
  guardUnsavedPage,
  loadCurrentUserQuietly,
  redirectToLogin,
  requiresLogin,
  setSelectedPortalAccountId,
} from './auth.js';
import {
  deleteJson as sharedDeleteJson,
  fetchJson as sharedFetchJson,
  isSupersededRequest,
  patchJson as sharedPatchJson,
  postJson as sharedPostJson,
  putJson as sharedPutJson,
  apiKey,
} from './dashboardApi.js';
import { createLatestRequestScope, scopeParams, staffRefreshAllowsDataLoad } from './dashboardRequestState.js';
import { runViewLoad } from './viewLoad.js';
import { mountSideNav, sideNavLabelKey } from './sideNav.js';

import { escapeHtml } from './html.js';
import { createDashboardHistory, dashboardPath } from './dashboardHistory.js';
import { bindCardHints } from './cardHints.js';
import { createTenantSelector } from './tenantSelector.js';
import { createOverviewRenderer } from './overviewRenderer.js';
import {
  branchToday,
  defaultReportDates,
  filterPeriod,
  inputDateValue,
  monthOfRange,
  monthRange,
  monthValue,
  createTrailingTimer,
  insideHorizontalScroller,
  mountPeriodStep,
  overviewPresetRange,
  PERIOD_STEP_SCOPES,
  periodStepForKey,
  shiftPeriod,
  stepUnit,
} from './period.js';
import './periodStep.css';
import { insideMonthPicker, mountMonthPicker } from './monthPicker.js';
import './monthPicker.css';
import { branchesForPeriod } from './reportingWindow.js';
import { entersManualFactsForSelf } from './manualFactAccess.js';
import { canViewBranchPayments } from './branchPaymentsAccess.js';
import { canEnterYandexPay, entersYandexPayForSelf } from './yandexPayAccess.js';
import {
  accessibleView,
  BRANCH_PAYMENT_VIEWS,
  canAccessView,
  defaultYandexPayView,
  isYandexPayView,
  MANUAL_FACT_VIEWS,
  SETTINGS_VIEWS,
  viewFromLocation,
  YANDEX_PAY_TAB,
  YANDEX_PAY_VIEWS,
} from './viewAccess.js';
import { createManualEditors } from './manualEditors.js';
import { createPlanFactView } from './planFactView.js';
import { CLIENTS_VIEW, createClientsView } from './clientsView.js';
import { createPlanSettingsEditor } from './planSettingsEditor.js';
import { createServicesEditors } from './servicesEditors.js';
import './editorDrafts.css';
import './loader.css';
import './tableSnapshot.css';
import { mountLoader, stopLoaderWithRequest } from './loader.js';
import { bindDraftFlush, createDraftController } from './editorDrafts.js';
import { formatBranchDateTime } from './timestamps.js';
import { administratorsOnly, staffFilterOptions } from './staffLabel.js';
import {
  canPickLevel,
  chosenLevels,
  isPersonalRole,
  levelIdsParam,
  levelSelection,
  selectableLevelOptions,
} from './staffLevels.js';
import { bindMutualExclusion, idListParam, keepListed, selectedValues, setSelectedValues } from './multiSelect.js';
import { isMultiBranchAdministrator, personalBranchSelection } from './personalScope.js';
import { initReports } from './reports/index.js';
import {
  VIEW_LINK_VIEWS,
  viewLinkBranchVerdict,
  viewLinkFromSearch,
  viewLinkPath,
  viewLinkSearch,
  viewLinkSelection,
  viewLinkStaffVerdict,
} from './viewLink.js';
import { applyTranslations, getLocale, mountLanguageSwitcher, t } from './i18n.js';
import {
  anyEditorUnsaved,
  askUnsavedLeave,
  createUnsavedChangesGuard,
  editorIsDirty,
  editorIsSaving,
  editorSaveDockState,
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
// The menu holds the view links, the theme switcher and the language switcher: it is drawn before anything collects them.
const sideNav = mountSideNav({
  onLeave: (href) => runDashboardNavigation(async () => {
    window.location.assign(href);
  }),
});
applyTranslations();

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
  syncState: document.getElementById('sync-state'),
  copyViewLink: document.getElementById('copy-view-link'),
  copyViewLinkStatus: document.getElementById('copy-view-link-status'),
  pageTitle: document.getElementById('page-title'),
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
  clientsView: document.getElementById('clients-view'),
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
  kpiGroupsMeta: document.getElementById('kpi-groups-meta'),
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
  unsavedChangesDialog: document.getElementById('unsaved-changes-dialog'),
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

const chartKit = createChartKit();

let activeView = 'overview';
const jumpNav = mountJumpNav();
let branchOptions = [];
let reportsController = null;
let retryCurrentView = null;
// Reads the remembered Plan/fact mode here, where the page used to read it; the view is drawn and bound further down.
const planFactView = createPlanFactView({
  els,
  filterEls,
  host: { fetchJson, filterParams, setFilterLoading, viewLoadHost: () => viewLoadHost },
  chartKit,
});
const clientsView = createClientsView({
  root: els.clientsView,
  host: {
    fetchJson,
    postJson,
    deleteJson,
    putJson,
    fillBranchSelect,
    setFilterLoading,
    showError,
    clearErrorOf,
    isSupersededRequest,
    viewLoadHost: () => viewLoadHost,
    branchOptions: () => branchOptions,
    today: () => inputDateValue(branchToday()),
    // The demo network is read-only: nothing that writes is drawn there, as with the editors.
    readOnly: () => currentUser?.is_demo === true,
  },
});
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
  [CLIENTS_VIEW]: createLatestRequestScope(),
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
  [CLIENTS_VIEW]: els.clientsView,
  planSettings: els.planSettingsView,
  serviceManagement: els.serviceManagementView,
  reviewFacts: els.reviewFactsView,
  opzFacts: els.opzFactsView,
  yandexPayFacts: els.yandexPayView,
  yandexPayMonthly: els.yandexPayMonthlyView,
}).map(([view, viewEl]) => [view, mountLoader(viewEl.querySelector(':scope > .view-loader'), { t })]));
const showUnsavedChangesDialog = () => askUnsavedLeave(els.unsavedChangesDialog, {
  fallbackMessage: t('dash.unsavedChangesMessage'),
});

function hasProtectedDirtyChanges() { return editorIsDirty(editorsByView, activeView); }
function protectedSavePending() { return editorIsSaving(editorsByView, activeView); }
function discardProtectedChanges() { editorsByView[activeView]?.discard(); }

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

const editorHost = {
  drafts: editorDrafts,
  fetchJson,
  postJson,
  patchJson,
  beginViewRequest,
  clearError,
  showError,
  setFilterLoading,
  loadSyncStatus,
  markViewLoaded,
  isSupersededRequest,
  updateFloatingEditorSave,
  refreshStaffForBranch,
  refilterForPeriod,
  guard: protectedChangesGuard,
  filterDropdowns: customFilterDropdowns,
  currentMonthValue,
  fillBranchSelect,
  currentUser: () => currentUser,
  branchOptions: () => branchOptions,
};

const manualEditors = createManualEditors({ els, filterEls, host: editorHost });
const planSettingsEditor = createPlanSettingsEditor({ els, host: editorHost });
const servicesEditors = createServicesEditors({ els, host: editorHost, filterDropdowns: serviceFilterDropdowns });

// Every editor the page guards, as `{ dirty, saving, discard(), save() }` keyed by view; a new one is one entry here.
// The two Services panels lock each other, so at most one holds edits: save() picks the groups panel when it is dirty.
const editorsByView = {
  planSettings: planSettingsEditor,
  serviceManagement: servicesEditors.editor,
  ...manualEditors.byView,
};

function updateFloatingEditorSave() {
  const state = editorSaveDockState({
    activeView,
    editors: editorsByView,
    isDemo: document.body.classList.contains('demo-mode'),
  });
  els.floatingEditorSave.hidden = !state.visible;
  document.body.classList.toggle('floating-editor-save-visible', state.visible);
  if (!state.visible) return;
  els.floatingEditorSaveStatus.textContent = t('dash.unsavedChanges');
  // Rows of one month with the picker already on another: saving then would write the wrong month.
  els.floatingEditorSaveButton.disabled = state.saving || Boolean(editorsByView[activeView]?.loading);
  els.floatingEditorSaveButton.textContent = state.saving ? t('common.saving') : t('dash.saveChanges');
}

function runDashboardNavigation(action) {
  return protectedChangesGuard.run(action);
}

// Whatever the editors hold that is not on the server yet: the session layer asks before it wipes the page for a dead
// session, and the browser asks before the tab closes.
guardUnsavedPage(() => anyEditorUnsaved(editorsByView));

// The page is being torn down on purpose (logout, session ended, another user): nothing may keep working for it.
window.addEventListener('portal:session-transition', () => {
  Object.values(viewRequestScopes).forEach((scope) => scope.abort());
  servicesEditors.abortRequests();
  Object.values(viewLoaders).forEach((loader) => loader.stop());
  reportsController?.clear();
  planFactView.resetForSession();
  clientsView.resetForSession();
  cancelPeriodReloads();
});

// Read on every call: the branch day moves under an open tab, and `today` picks the Yandex Pay editor.
const accessCtx = () => ({ user: currentUser, hasApiKey: Boolean(apiKey), today: inputDateValue(branchToday()) });
// Until the session starts the heading names the section the address asks for (read as someone who may open anything);
// setActiveView puts the real one there. A platform admin who has not picked a network yet stays on this heading.
els.pageTitle.textContent = t(sideNavLabelKey(
  viewFromLocation(window.location, { user: null, hasApiKey: true, today: inputDateValue(branchToday()) }),
));
const tenantSelector = createTenantSelector({
  els: { tenantSwitcher: els.tenantSwitcher, tenantSelect: els.tenantSelect, tenantMeta: els.tenantMeta },
  host: { currentUser: () => currentUser, runNavigation: runDashboardNavigation, showError },
});
const dashboardHistory = createDashboardHistory({
  host: {
    runNavigation: runDashboardNavigation,
    protectedSavePending,
    hasProtectedDirtyChanges,
    activeView: () => activeView,
    accessCtx,
    setActiveView,
    ensureStaffForView,
    loadCurrentView,
  },
});

function setViewLinksHidden(view, hidden) {
  els.viewLinks
    .filter((link) => link.dataset.viewLink === view)
    .forEach((link) => {
      link.hidden = hidden;
    });
}

function applyDashboardPermissions() {
  const ctx = accessCtx();
  sideNav.setUser(ctx.user, ctx);
  SETTINGS_VIEWS.forEach((view) => setViewLinksHidden(view, !canAccessView(view, ctx)));
  els.planSettingsView.hidden = !canAccessView('planSettings', ctx);
  els.serviceManagementView.hidden = !canAccessView('serviceManagement', ctx);
  const hideClients = !canAccessView(CLIENTS_VIEW, ctx);
  setViewLinksHidden(CLIENTS_VIEW, hideClients);
  els.clientsView.hidden = hideClients;
  MANUAL_FACT_VIEWS.forEach((view) => setViewLinksHidden(view, !canAccessView(view, ctx)));
  els.reviewFactsView.hidden = !canAccessView('reviewFacts', ctx);
  els.opzFactsView.hidden = !canAccessView('opzFacts', ctx);
  const hideBranchPayments = !canViewBranchPayments(ctx.user, ctx);
  BRANCH_PAYMENT_VIEWS.forEach((view) => setViewLinksHidden(view, hideBranchPayments));
  els.yandexPayMonthlyView.hidden = hideBranchPayments;
  const hideYandexPay = !canEnterYandexPay(ctx.user, ctx);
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
  const ctx = accessCtx();
  const selfOnly = entersManualFactsForSelf(ctx.user, ctx);
  [filterEls.reviewFacts, filterEls.opzFacts].forEach((filter) => {
    const label = filter.staff.closest('label');
    if (label) label.hidden = selfOnly;
  });
  els.reviewFactSelfHint.hidden = !selfOnly;
  els.opzFactSelfHint.hidden = !selfOnly;
  const yandexSelfOnly = entersYandexPayForSelf(ctx.user, ctx);
  const yandexStaffLabel = filterEls.yandexPay.staff.closest('label');
  if (yandexStaffLabel) yandexStaffLabel.hidden = yandexSelfOnly;
  els.yandexPaySelfHint.hidden = !yandexSelfOnly;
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

function showError(message, { retry = null } = {}) {
  setErrorMessage(message, retry);
}

function showSlowNotice(retry = null) {
  setErrorMessage(t('dash.apiSlowMessage'), retry);
}

function clearError() {
  els.error.textContent = '';
  els.error.classList.remove('visible');
  retryCurrentView = null;
}

// For an area with requests of its own: takes its message away and leaves anybody else's, told apart by the retry.
function clearErrorOf(retry) {
  if (retryCurrentView === retry) clearError();
}

function requestScopeForStaff(filter) {
  if (!staffRequestScopes.has(filter)) staffRequestScopes.set(filter, createLatestRequestScope());
  return staffRequestScopes.get(filter);
}

function beginViewRequest(view) {
  if (VIEW_LINK_VIEWS.has(view)) {
    requestedViewLinks[view] = viewLinkQuery(view);
    dropViewLinkFromAddress(view);
  }
  const request = viewRequestScopes[view].start();
  const hasData = viewsWithData.has(view);
  viewLoaders[view]?.start(hasData ? 'refresh' : 'first');
  // A successful load lifts the loader at its render point (markViewLoaded), before it waits for sync_status. Every
  // other way a current request ends — error, superseded error, early return — passes through finish().
  return stopLoaderWithRequest(request, () => viewLoaders[view]?.stop());
}

// The view's data is on screen: later loads refresh over it, and its loader stops.
function markViewLoaded(view) {
  if (view in requestedViewLinks) drawnViewLinks[view] = requestedViewLinks[view];
  viewsWithData.add(view);
  viewLoaders[view]?.stop();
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

function deleteJson(path, options = {}) {
  return sharedDeleteJson(path, requestOptions(options));
}

function putJson(path, body, options = {}) {
  return sharedPutJson(path, body, requestOptions(options));
}

function defaultDates(filter) {
  const now = branchToday();
  const { start, end } = defaultReportDates(now);
  filter.end.value = end;
  filter.start.value = start;
  filter.month.value = monthOfRange(start, end, now);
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

// A window that a step or a link brought: its button is lit only while the window is the one the button would pick
// today. The preset itself stays whatever it is — the baseline follows it, not the highlight.
function highlightOverviewWindow() {
  const filter = filterEls.overview;
  const presetWindow = overviewPreset ? overviewPresetRange(overviewPreset) : null;
  highlightOverviewPreset(
    presetWindow
      && inputDateValue(presetWindow.start) === filter.start.value
      && inputDateValue(presetWindow.end) === filter.end.value
      ? overviewPreset
      : '',
  );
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

// The Overview render. Built here, where the OPZ chart panel still sits in its home (the factory reads that parent), and
// before anything renders; renderBundle is loadDashboard's render callback, the two tables are emptied once in init.
const overviewRenderer = createOverviewRenderer({
  els,
  filterEls,
  host: {
    currentUser: () => currentUser,
    overviewPreset: () => overviewPreset,
    staffItems: (filter) => staffItemsByFilter.get(filter),
  },
  chartKit,
});
chartKit.bind();

// Resolves to whether the list arrived (an empty list has arrived too).
async function loadBranches() {
  const request = viewRequestScopes.branches.start();
  const branchInputs = [
    ...Object.values(filterEls).map((filter) => filter.branch),
    els.serviceFilterBranch,
    clientsView.branchSelect,
  ].filter(Boolean);
  try {
    const payload = await fetchJson('/dashboard/branches', {}, { signal: request.signal, slowState: false });
    if (!request.isCurrent()) return false;
    branchOptions = payload.data || [];
    Object.values(filterEls).forEach((filter) => renderBranchOptions(filter));
    servicesEditors.renderBranchOptions();
    clientsView.renderBranchOptions();
    branchInputs.forEach(clearFilterWarning);
    return true;
  } catch (error) {
    if (isSupersededRequest(error) || !request.isCurrent()) return false;
    branchInputs.forEach((input) => showFilterWarning(input, error.message, () => loadBranches()));
    return false;
  } finally {
    if (request.isCurrent()) request.finish();
  }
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

// People and levels exclude each other: the last choice wins and clears the other select.
function bindStaffLevelExclusion(filter, load) {
  bindMutualExclusion(filter.staff, filter.level, {
    refresh: (select) => customFilterDropdowns[select.id]?.refresh(),
    load,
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
    const singleBranch = selectedValues(filter.branch).length === 1;
    staffFilterOptions(staffOptions, { singleBranch, translate: t }).forEach(({ value, text, name }) => {
      const option = document.createElement('option');
      option.value = value;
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
async function applyPersonalBranchDefault(linkedFilter = null) {
  if (canPickLevel(currentUser)) return;
  // Whose rows these are is read from a list no link has narrowed: under a link's branch or an old period a person of
  // two branches has one row, and would be let onto «all branches» for the rest of the session.
  const probe = linkedFilter === filterEls.overview ? filterEls.plan : filterEls.overview;
  await loadStaff(probe);
  const ownStaff = staffItemsByFilter.get(probe) || [];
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
  const withoutStaffFilter = ['planSettings', 'serviceManagement', 'reports', 'yandexPayMonthly', CLIENTS_VIEW];
  if (withoutStaffFilter.includes(view)) return;
  await loadStaff(filterForView(view));
}

function filterParams(filter) {
  return {
    start_date: filter.start.value,
    end_date: filter.end.value,
    ...scopeParams(filter),
  };
}

// What a link to this view carries: the request's own params and the preset the period came from. Plan/fact has no
// baseline, so its preset only says that the month picker chose the window (the picker is never guessed from dates).
function viewLinkQuery(view) {
  const filter = filterForView(view);
  const listed = (select) => idListParam(Array.from(select.options, (option) => option.value));
  return viewLinkSearch({
    ...filterParams(filter),
    period_preset: view === 'overview' ? overviewPreset : (filter.month.value ? 'month' : ''),
    // Who «all» is for this user, written by viewLinkSearch where nothing is chosen. Only a personal role's «all
    // people» is a set of its own (its rows); for everybody else it is simply the branches.
    all_company_ids: listed(filter.branch),
    all_staff_ids: isPersonalRole(currentUser) ? listed(filter.staff) : '',
  });
}

// The query of each view as its last request asked (beginViewRequest) and as it is drawn (markViewLoaded). The copy
// button hands over what is drawn: dates typed and not yet loaded are not on the screen the link is sent to show.
const requestedViewLinks = {};
const drawnViewLinks = {};

// A view that begins to load is past the link the page was opened with: the address becomes the plain tab, so a reload
// or a copied address cannot bring back a view the filters have left. The address never follows the filters at all —
// a reload opens the default period, which is what a tab opened every morning needs. A link that was not opened starts
// no load and stays in the address: for Retry, and for a platform admin whose choice of the right network reloads the page.
function dropViewLinkFromAddress(view) {
  if (view !== activeView || !viewLinkFromSearch(window.location.search)) return;
  dashboardHistory.replaceDashboardHistory({ view }, dashboardPath(view));
}

// The presets the Overview has are its buttons; any other value in a link names no baseline.
const OVERVIEW_PRESETS = new Set(els.overviewPresetButtons.map((button) => button.dataset.overviewPreset));

function applyViewLinkPeriod(filter, link) {
  if (!link.start_date) return;
  filter.start.value = link.start_date;
  filter.end.value = link.end_date;
  filter.month.value = link.preset === 'month' ? monthOfRange(link.start_date, link.end_date) : '';
  if (filter === filterEls.overview) {
    overviewPreset = OVERVIEW_PRESETS.has(link.preset) ? link.preset : '';
    highlightOverviewWindow();
  }
  refreshPeriodSteps();
}

/**
 * Put `view` on the period and the filters its link names, before the first data request.
 *
 * The lists are asked one after another, unlike a plain start: the branch list follows the link's period, and the staff
 * list follows the link's branches. Resolves to the verdict of viewLink.js: `open`, `refused` (the link names a branch,
 * a person or a role this user's lists do not hold) or `unknown` (a list it needs did not arrive). The lists are loaded
 * either way, so the filters are usable under a link that was not opened; people and a role are ticked only for `open`.
 */
async function openViewLink(link, view) {
  const filter = filterForView(view);
  applyViewLinkPeriod(filter, link);
  const branchesReady = await loadBranches();
  const branchIds = Array.from(filter.branch.options, (option) => option.value);
  const branches = viewLinkBranchVerdict(link, { ready: branchesReady, branchIds });
  if (branches === 'open') {
    setSelectedValues(filter.branch, viewLinkSelection(link.companyIds, link.allCompanyIds, branchIds));
    customFilterDropdowns[filter.branch.id]?.refresh();
  }
  const status = await loadStaff(filter, { force: true });
  if (branches !== 'open') return branches;
  const staffItems = staffItemsByFilter.get(filter) || [];
  const staffIds = staffItems.map((staff) => String(staff.id));
  // People win over a role, as in every request.
  const levels = link.staffIds.length || !link.levelIds
    ? []
    : levelSelection(selectableLevelOptions(staffItems, currentUser), [{ value: link.levelIds }]);
  const personal = isPersonalRole(currentUser);
  const verdict = viewLinkStaffVerdict(link, {
    ready: status === 'ready', staffIds, levelIds: levelIdsParam(levels), personal,
  });
  if (verdict === 'open') {
    setSelectedValues(filter.staff, viewLinkSelection(link.staffIds, link.allStaffIds, personal ? staffIds : null));
    customFilterDropdowns[filter.staff.id]?.refresh();
    setSelectedValues(filter.level, levels);
    customFilterDropdowns[filter.level.id]?.refresh();
  }
  return verdict;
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

// Views with 14-column tables get a wider work area so they fit without a sideways scroll.
const WIDE_VIEWS = new Set(['plan', 'planSettings', 'reports']);

function setActiveView(view) {
  view = accessibleView(view, accessCtx());
  const previousView = activeView;
  if (view !== previousView) cancelPeriodReloads();
  Object.entries(viewRequestScopes).forEach(([requestView, scope]) => {
    if (requestView === 'branches' || requestView === 'syncStatus' || requestView === view) return;
    scope.abort();
    viewLoaders[requestView]?.stop();
  });
  // An aborted load never reaches its own finally, which would leave Save disabled for good.
  if (view !== 'planSettings') planSettingsEditor.releaseAbortedLoad();
  // The list of a status has a request scope of its own, outside `viewRequestScopes`.
  if (view !== CLIENTS_VIEW) clientsView.abortRequests();
  if (previousView === 'reports' && view !== 'reports') reportsController?.clear({ keepCatalog: true });
  activeView = view;
  els.overviewView.classList.toggle('active', view === 'overview');
  els.planView.classList.toggle('active', view === 'plan');
  els.clientsView.classList.toggle('active', view === CLIENTS_VIEW);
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
    if (isActive) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  els.pageTitle.textContent = t(sideNavLabelKey(view));
  els.copyViewLink.hidden = !VIEW_LINK_VIEWS.has(view);
  updateFloatingEditorSave();
  jumpNav.refresh();
  const labels = {
    overview: t('dash.subhead'),
    plan: t('dash.planSubhead'),
    [CLIENTS_VIEW]: t('dash.clientsSubhead'),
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

// Overview and Plan/fact each load one payload and draw it; the lifecycle (see viewLoad.js) is shared.
const viewLoadHost = { beginViewRequest, clearError, loadSyncStatus, markViewLoaded, showError, isSupersededRequest };

function loadDashboard() {
  const filter = filterEls.overview;
  const retry = () => loadDashboard();
  return runViewLoad({
    view: 'overview',
    setLoading: (on) => setFilterLoading(filter, on),
    fetch: ({ signal }) => fetchJson('/dashboard/bundle', { ...filterParams(filter), period_preset: overviewPreset }, {
      retry,
      signal,
    }),
    render: overviewRenderer.renderBundle,
    retry,
  }, viewLoadHost);
}

async function loadCurrentView() {
  if (activeView === 'plan') {
    await planFactView.load();
  } else if (activeView === CLIENTS_VIEW) {
    await clientsView.load();
  } else if (activeView === 'planSettings') {
    await planSettingsEditor.load();
  } else if (activeView === 'serviceManagement') {
    await servicesEditors.load();
  } else if (manualEditors.byView[activeView]) {
    await manualEditors.byView[activeView].load();
  } else if (activeView === 'reports') {
    await reportsController?.loadFromLocation();
  } else {
    await loadDashboard();
  }
}

async function startSession() {
  clearError();
  if (!apiKey) {
    let me;
    try {
      me = await acquireStartupSession(loadCurrentUserQuietly);
    } catch (error) {
      if (requiresLogin(error)) {
        redirectToLogin();
        return;
      }
      showError(t('authErrors.temporaryUnavailable'), { retry: () => startSession() });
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
    applyDashboardPermissions();

    try {
      const canLoadTenantData = await tenantSelector.setup();
      if (!canLoadTenantData) return;
    } catch (error) {
      showError(error.message);
      return;
    }
  } else {
    setSelectedPortalAccountId('');
    applyDashboardPermissions();
  }
  setActiveView(viewFromLocation(window.location, accessCtx()));
  dashboardHistory.initPosition();
  // Without a view link the two lists are asked concurrently (a link asks them in turn, see openViewLink).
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
  // The menu is live while the lists are coming, so the view the link belongs to is the one the page started on.
  const linkedView = activeView;
  const link = VIEW_LINK_VIEWS.has(linkedView) ? viewLinkFromSearch(window.location.search) : null;
  try {
    let verdict = 'open';
    if (link) verdict = await openViewLink(link, linkedView);
    else await Promise.all([loadBranches(), ensureStaffForView(activeView)]);
    const opened = link ? viewLinkQuery(linkedView) : '';
    await applyPersonalBranchDefault(link ? filterForView(linkedView) : null);
    // The personal rule keeps an administrator of two branches on one of them. A link it had to narrow is not the
    // sender's view any more, so it is refused like any other link this user's lists cannot show.
    if (link && verdict === 'open' && viewLinkQuery(linkedView) !== opened) verdict = 'refused';
    if (verdict !== 'open') {
      // Another section opened meanwhile has loaded itself; the refusal belongs to the view that was left.
      if (activeView !== linkedView) return;
      viewLoaders[linkedView]?.stop();
      if (verdict === 'refused') showError(t('dash.viewLinkUnavailable'));
      else showError(t('reports.filtersUnavailable'), { retry: () => startSession() });
      // The view's own load would have asked; without it the header would keep saying there is no data.
      loadSyncStatus();
      return;
    }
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
    pushHistory: dashboardHistory.pushDashboardHistory,
    replaceHistory: dashboardHistory.replaceDashboardHistory,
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
  overviewRenderer.renderServicesTable([]);
  overviewRenderer.renderExtraServicesTable([]);
  servicesEditors.renderEmpty();
  await startSession();
}

filterEls.overview.load.addEventListener('click', () => loadDashboard());
tenantSelector.bind();

// Copies a link to the view as it is drawn (before the first figures: as the fields read). Without the clipboard — an
// insecure origin, a refusal — the address is shown to be copied by hand.
let viewLinkCopiedTimer = 0;
els.copyViewLink.addEventListener('click', async () => {
  const query = drawnViewLinks[activeView] ?? viewLinkQuery(activeView);
  const url = new URL(viewLinkPath(dashboardPath(activeView), query), window.location.origin).href;
  try {
    await navigator.clipboard.writeText(url);
  } catch {
    window.prompt(t('dash.viewLinkPrompt'), url);
    return;
  }
  // The status line says it to screen readers: a label changing under the pointer is not announced.
  els.copyViewLink.textContent = t('dash.viewLinkCopied');
  els.copyViewLinkStatus.textContent = t('dash.viewLinkCopied');
  clearTimeout(viewLinkCopiedTimer);
  viewLinkCopiedTimer = setTimeout(() => {
    els.copyViewLink.textContent = t('dash.copyViewLink');
    els.copyViewLinkStatus.textContent = '';
  }, 2000);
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

filterEls.plan.load.addEventListener('click', () => planFactView.load());
[filterEls.plan.start, filterEls.plan.end].forEach((input) => {
  input.addEventListener('change', () => {
    filterEls.plan.month.value = '';
    refilterForPeriod(filterEls.plan);
  });
});
filterEls.plan.month.addEventListener('change', async () => {
  if (applyFilterMonth(filterEls.plan) && await refilterForPeriod(filterEls.plan)) planFactView.load();
});
filterEls.plan.branch.addEventListener('change', async () => {
  await refreshStaffForBranch(filterEls.plan, planFactView.load);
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
  if (await refilterForPeriod(filterEls.plan)) planFactView.load();
});
const cancelPeriodReloads = () => {
  overviewReload.cancel();
  planReload.cancel();
};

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
  highlightOverviewWindow();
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
  mountMonthPicker(filter.month);
});
// The other month fields (the report's is mounted by the reports viewer, next to its own steps).
[els.planSettingsMonth, document.getElementById('yandex-pay-monthly-month')].forEach(mountMonthPicker);
els.overviewPresetButtons.forEach((button) => button.addEventListener('click', () => {
  overviewReload.cancel();
  refreshPeriodSteps();
}));
refreshPeriodSteps();

// The last node pressed: the browser scrolls its scroll box on ←/→ even though focus stays on the body.
let lastPointerTarget = null;
document.addEventListener('pointerdown', (event) => { lastPointerTarget = event.target; }, true);

// ←/→ click the matching step button, so the keyboard and the mouse share one path.
const NO_STEP_BLOCKERS = {
  inEditable: false,
  inMonthPicker: false,
  modalOpen: false,
  columnMenuOpen: false,
  inScroller: false,
};
document.addEventListener('keydown', (event) => {
  // Where the key landed costs DOM reads: measure it only for a key that could step at all.
  if (!periodStepForKey(event, NO_STEP_BLOCKERS)) return;
  if (lastPointerTarget && !lastPointerTarget.isConnected) lastPointerTarget = null;
  const step = periodStepForKey(event, {
    inEditable: event.target instanceof Element
      && Boolean(event.target.closest('input, textarea, select, [contenteditable], .custom-select')),
    inMonthPicker: insideMonthPicker(event.target),
    // The open menu drawer covers the page like a modal: the arrows must not step the period behind it.
    modalOpen: Boolean(document.querySelector(
      'dialog[open], .idle-modal:not([hidden]), .reauth-modal:not([hidden]), :root[data-side-drawer="open"]',
    )),
    columnMenuOpen: !els.planColumnMenu.hidden,
    inScroller: insideHorizontalScroller(event.target) || insideHorizontalScroller(lastPointerTarget),
  });
  const scope = PERIOD_STEP_SCOPES[activeView];
  if (!step || !scope) return;
  const button = document.querySelector(`${scope} [data-period-step="${step}"]`);
  if (!button || button.disabled || button.closest('[hidden]')) return;
  event.preventDefault();
  button.click();
});
bindStaffLevelExclusion(filterEls.plan, () => planFactView.load());
planFactView.bind();
clientsView.bind();
els.floatingEditorSaveButton.addEventListener('click', () => editorsByView[activeView]?.save());
planSettingsEditor.bind();
servicesEditors.bind();

bindCardHints();

document.addEventListener('click', async (event) => {
  const link = event.target.closest('[data-report-link]');
  if (!link || !shouldHandleSameTabNavigation(event)) return;
  const href = link.getAttribute('href');
  if (!href || !href.startsWith('/reports')) return;
  event.preventDefault();
  await runDashboardNavigation(async () => {
    dashboardHistory.pushDashboardHistory({ view: 'reports' }, href);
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
    const view = requested === YANDEX_PAY_TAB ? defaultYandexPayView(accessCtx()) : requested;
    event.preventDefault();
    if (!canAccessView(view, accessCtx())) {
      await runDashboardNavigation(async () => {
        dashboardHistory.replaceDashboardHistory({ view: 'overview' }, dashboardPath('overview'));
        setActiveView('overview');
        await ensureStaffForView('overview');
        await loadCurrentView();
      });
      return;
    }
    await runDashboardNavigation(async () => {
      dashboardHistory.pushDashboardHistory({ view }, dashboardPath(view));
      setActiveView(view);
      // The menu is on screen at any scroll offset: a section opens from its top, not from where the previous one was left.
      window.scrollTo(0, 0);
      await ensureStaffForView(view);
      await loadCurrentView();
    });
  });
});

dashboardHistory.bind();
init();
