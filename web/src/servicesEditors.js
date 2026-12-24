// The Services view of the dashboard: the service catalogue (a KPI group per service) and the KPI-group panel beside it.
// The two panels lock each other and re-read each other's data, so one factory owns both. main.js owns the page
// (navigation, the registry of editors); this module reaches it only through `host`.
import { apiKey } from './dashboardApi.js';
import { createLatestRequestScope } from './dashboardRequestState.js';
import { refreshSelect, syncSelectDisabled } from './customSelect.js';
import { fingerprint } from './editorDrafts.js';
import { escapeHtml } from './html.js';
import { t } from './i18n.js';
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
  rowCountsAsExtra,
  serviceDraftRestore,
  serviceDraftRows,
  sortedGroups,
  validGroupFilter,
} from './kpiGroups.js';
import { branchToday, inputDateValue } from './period.js';
import { branchesForPeriod } from './reportingWindow.js';
import {
  filterServiceManagementResult,
  latestServiceManagementTimestamp,
  mergeServiceManagementResult,
  runServiceManagementMutation,
  serviceManagementChanges,
  serviceManagementControls,
  serviceManagementLoadAllowed,
  settleServiceManagementLoad,
} from './serviceManagement.js';
import { branchRowTitle } from './staffLabel.js';
import { formatBranchDateTime } from './timestamps.js';
import { editEventChecksDraft } from './unsavedChanges.js';

/**
 * @param els              the services and KPI-group elements of the page
 * @param host             the dashboard services: drafts, guard, fetchJson, postJson, patchJson, beginViewRequest,
 *                         clearError, showError, loadSyncStatus, markViewLoaded, isSupersededRequest,
 *                         updateFloatingEditorSave, fillBranchSelect, and the getters currentUser, branchOptions
 * @param filterDropdowns  the enhanced selects of the catalogue filters (branch, category, group)
 */
export function createServicesEditors({ els, host, filterDropdowns: serviceFilterDropdowns }) {
  const {
    drafts: editorDrafts,
    guard: protectedChangesGuard,
    fetchJson,
    postJson,
    patchJson,
    beginViewRequest,
    clearError,
    showError,
    loadSyncStatus,
    markViewLoaded,
    isSupersededRequest,
    updateFloatingEditorSave,
    fillBranchSelect,
  } = host;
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

  function renderServiceBranchOptions() {
    const selected = els.serviceFilterBranch.value;
    // The catalogue is a setting, not a report, so there is no period to cut against and the
    // question is simply whether the branch is ours *now*: one that has left keeps its history
    // in the reports, but its services are no longer the tenant's to edit.
    const today = inputDateValue(branchToday());
    const options = branchesForPeriod(host.branchOptions(), today, today);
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
    els.serviceManagementSave.textContent = serviceManagementMutationPending ? t('common.saving') : t('dash.save');
  }

  function setServiceManagementMutationLoading(isLoading) {
    serviceManagementMutationPending = isLoading;
    setServiceManagementLoading(isLoading);
  }

  function setServiceFilters(params) {
    els.serviceFilterBranch.value = params.company_id;
    els.serviceFilterCategory.value = params.category;
    els.serviceFilterQuery.value = params.q;
    els.serviceFilterGroup.value = params.kpi_group || '';
    serviceFilterDropdowns.forEach((dropdown) => dropdown.refresh());
  }

  // The controls name what the rows on screen were loaded for: an edit goes to these rows.
  function restoreServiceFilters() {
    if (serviceManagementLoadedParams) setServiceFilters(serviceManagementLoadedParams);
  }

  // Every way of asking for another list (a filter, «Обновить», Enter in the search, «Показать») ends up here:
  // unsaved edits are asked about first, and without a new list the controls go back. While a load is still out they
  // belong to it.
  async function reloadServiceManagement() {
    let loaded = false;
    await protectedChangesGuard.run(async () => { loaded = await loadServiceManagement(); });
    if (!loaded && !serviceManagementLoading) restoreServiceFilters();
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

  /** Resolves true only when the rows on screen are now those the filters ask for. */
  async function loadServiceManagement() {
    if (!serviceManagementLoadAllowed({
      loading: serviceManagementLoading,
      dirty: serviceManagementDirty,
      groupsDirty: kpiGroupsDirty || kpiGroupsBusy,
    })) return false;
    const request = beginViewRequest('serviceManagement');
    clearError();
    setServiceManagementLoading(true);
    void loadKpiGroups();
    const params = serviceManagementParams();
    const retry = () => {
      setServiceFilters(params);
      return reloadServiceManagement();
    };
    try {
      const payload = await fetchJson('/dashboard/services', params, { retry, signal: request.signal });
      if (!request.isCurrent()) return false;
      renderServiceManagement(payload.data);
      serviceManagementLoadedParams = params;
      restoreServiceManagementDraft();
      markViewLoaded('serviceManagement');
      clearError();
      void loadSyncStatus();
      return true;
    } catch (error) {
      if (isSupersededRequest(error) || !request.isCurrent()) return false;
      restoreServiceFilters();
      showError(error.message, { retry });
      return false;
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
    showError(t(messageKey));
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
    const outcome = await runServiceManagementMutation(
      () => patchJson('/dashboard/services', changes),
      {
        setLoading: setServiceManagementMutationLoading,
        onSuccess: (payload) => {
          const currentData = mergeServiceManagementResult(serviceManagementData, current);
          const mergedData = mergeServiceManagementResult(currentData, payload.data);
          renderServiceManagement(filterServiceManagementResult(mergedData, serviceManagementLoadedParams || {}));
          discardServiceManagementDraft();
          // The panel's service counts moved with the regrouping.
          void loadKpiGroups();
        },
        onError: (error) => {
          // Handled after the mutation settles: a reload started from here would find the load still locked.
          if (kpiGroupsStateStale(error)) return;
          const key = kpiGroupErrorKey(error);
          showError(key ? t(key) : error.message, {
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
      role: host.currentUser()?.role,
      permissions: host.currentUser()?.permissions,
      hasApiKey: Boolean(apiKey) && !host.currentUser(),
      isDemo: host.currentUser()?.is_demo === true,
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

  // Its own scope, not one of `viewRequestScopes`: the group panel reloads on its own, apart from the view's data.
  const kpiGroupsRequests = createLatestRequestScope();
  async function loadKpiGroups() {
    const request = kpiGroupsRequests.start();
    try {
      const payload = await fetchJson('/dashboard/kpi-groups', {}, { signal: request.signal });
      if (!request.isCurrent() || kpiGroupsDirty || kpiGroupsBusy) return;
      kpiGroupsData = { groups: sortedGroups(payload.data?.groups || []) };
      showKpiGroupsError('');
    } catch (error) {
      // Same rule as the success path: a failed background re-read must not wipe edits that are still unsaved.
      if (isSupersededRequest(error) || !request.isCurrent() || kpiGroupsDirty || kpiGroupsBusy) return;
      kpiGroupsData = { groups: [] };
      showKpiGroupsError(error.message || t('dash.kpiGroupsLoadFailed'));
      renderKpiGroups();
      return;
    } finally {
      request.finish();
    }
    renderKpiGroups();
    restoreKpiGroupsDraft();
  }

  async function runKpiGroupsMutation(mutate) {
    kpiGroupsBusy = true;
    updateServiceManagementControls();
    clearError();
    showKpiGroupsError('');
    let failure = null;
    try {
      await mutate();
    } catch (error) {
      failure = error;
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

  function renderEmpty() {
    renderServiceManagement({ rows: [], categories: [] });
    kpiGroupsData = { groups: [] };
    renderKpiGroups();
  }

  function abortRequests() {
    kpiGroupsRequests.abort();
  }

  function bind() {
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
  }

  return {
    editor: {
      get dirty() { return serviceManagementDirty || kpiGroupsDirty; },
      get saving() { return serviceManagementMutationPending || kpiGroupsBusy; },
      get loading() { return serviceManagementLoading; },
      discard() {
        resetServiceManagementToSaved();
        resetKpiGroupsToSaved();
      },
      save() { return kpiGroupsDirty ? saveKpiGroups() : saveServiceManagement(); },
    },
    load: loadServiceManagement,
    bind,
    renderBranchOptions: renderServiceBranchOptions,
    renderEmpty,
    abortRequests,
  };
}
