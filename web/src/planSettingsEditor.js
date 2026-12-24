// The plan-settings editor of the dashboard: the month's branch and staff plan tables, their unsaved-input draft,
// and the load / save / copy-previous-month round trips. main.js owns the page (navigation, the registry of editors);
// this module owns the editor and reaches the page only through `host`.
import { escapeHtml } from './html.js';
import { t } from './i18n.js';
import { fingerprint } from './editorDrafts.js';
import { planSettingsGroupGone } from './kpiGroups.js';
import { formatInputNumber } from './manualFactInput.js';
import { previousMonthValue } from './period.js';
import {
  BRANCH_PLAN_SETTING_FIELDS,
  planSettingsBranchValue,
  planSettingsRowGroups,
  planSettingsGroupField,
  STAFF_PLAN_SETTING_FIELDS_BY_CATEGORY,
  buildPlanSettingsPayload,
  applyPlanSettingsCells,
  planSettingsInputReader,
  planSettingsTypedCells,
} from './planSettings.js';
import { branchRowTitle } from './staffLabel.js';
import { formatBranchDateTime } from './timestamps.js';

/**
 * @param els   the plan-settings elements of the page
 * @param host  the dashboard services: drafts, guard, fetchJson, postJson, beginViewRequest, clearError, showError,
 *              loadSyncStatus, markViewLoaded, isSupersededRequest, updateFloatingEditorSave, currentMonthValue
 */
export function createPlanSettingsEditor({ els, host }) {
  const {
    drafts: editorDrafts,
    guard: protectedChangesGuard,
    fetchJson,
    postJson,
    beginViewRequest,
    clearError,
    showError,
    loadSyncStatus,
    markViewLoaded,
    isSupersededRequest,
    updateFloatingEditorSave,
    currentMonthValue,
  } = host;
  let planSettingsData = null;
  let planSettingsSavedData = null;
  let planSettingsSavedSnapshot = '';
  let planSettingsDirty = false;
  let planSettingsLoadedMonth = '';
  let planSettingsSaving = false;
  let planSettingsLoading = false;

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
                    <td>${escapeHtml(row.staff_name || t('dash.staffFallback', { id: row.staff_id }))}${
                      row.is_active === false ? ` <span class="meta">· ${escapeHtml(t('dash.staffFired'))}</span>` : ''
                    }</td>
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
    els.planSettingsSave.textContent = planSettingsSaving ? t('common.saving') : t('dash.save');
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
      await syncStatus;
      return true;
    } catch (error) {
      if (isSupersededRequest(error) || !request.isCurrent()) return false;
      showError(error.message, { retry: () => loadPlanSettings({ month, copyFrom, dirty }) });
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
      const requestPayload = collectPlanSettingsPayload();
      if (planSettingsData.copy_from) requestPayload.copy_from = planSettingsData.copy_from;
      const payload = await postJson('/dashboard/plan/settings', requestPayload);
      renderPlanSettings(payload.data);
      discardPlanSettingsDraft();
    } catch (error) {
      if (error.status === 409) {
        discardPlanSettingsDraft();
        // Someone saved the same month first. Their plan wins; what we typed is not merged in,
        // because the sum of two people's edits is nobody's intent. The server's detail is English.
        const reloaded = await loadPlanSettings({ month: planSettingsData?.month || els.planSettingsMonth.value });
        if (reloaded) showError(t('dash.planSettingsConflict'));
      } else if (planSettingsGroupGone(error)) {
        // A group was archived in another tab: the rows drawn here are stale, and retrying would be rejected again.
        discardPlanSettingsDraft();
        const reloaded = await loadPlanSettings({ month: planSettingsData?.month || els.planSettingsMonth.value });
        if (reloaded) showError(t('dash.planSettingsGroupGone'));
      } else {
        showError(error.message, { retry: () => savePlanSettings() });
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
    let loaded = false;
    await protectedChangesGuard.run(async () => { loaded = await loadPlanSettings({ month }); });
    // The picker must name the month of the tables that Save writes. A load that a newer one superseded is
    // still `loading` and leaves the picker to it; a save also counts as `loading`, but refuses the switch.
    if (!loaded && (!planSettingsLoading || planSettingsSaving)) {
      els.planSettingsMonth.value = planSettingsLoadedMonth || month;
    }
  }

  function bind() {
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
  }

  function releaseAbortedLoad() {
    if (planSettingsLoading && !planSettingsSaving) setPlanSettingsLoading(false);
  }

  return {
    get dirty() { return planSettingsDirty; },
    get saving() { return planSettingsSaving; },
    get loading() { return planSettingsLoading; },
    discard: resetPlanSettingsToSaved,
    save: savePlanSettings,
    load: loadPlanSettings,
    bind,
    releaseAbortedLoad,
  };
}
