// The access matrix of the Team page (role x money metric / capability): load, draw, dirty state and the one Save
// for the whole table. admin.js owns the page; this module owns the editor and reaches the page only through `host`.
import { accessCell, buildAccessMatrix, changedAccess, createAccessState, setAccessValue } from './accessMatrix.js';
import { renderAlert } from './errorDetails.js';
import { escapeHtml } from './html.js';
import { roleLabel, t } from './i18n.js';
import { editorSaveDockState } from './unsavedChanges.js';

/**
 * @param els   the matrix elements of the page: metricVisibilitySection / Head / Body / Error / Success / SaveBtn /
 *              DiscardBtn, floatingSave, floatingSaveButton
 * @param host  the page services: authFetch, withLoader, tenantGuard, canManage, accessRowLabel, accessSectionLabel,
 *              isDemo (a getter: the page reassigns the flag)
 */
export function createAccessMatrixEditor({ els, host }) {
  const {
    metricVisibilitySection,
    metricVisibilityHead,
    metricVisibilityBody,
    metricVisibilityError,
    metricVisibilitySuccess,
    metricVisibilitySaveBtn,
    metricVisibilityDiscardBtn,
    floatingSave,
    floatingSaveButton,
  } = els;
  const { authFetch, withLoader, tenantGuard, accessRowLabel, accessSectionLabel } = host;
  const canManageMetricVisibility = host.canManage;

  let metricVisibilityData = null;
  let metricVisibilitySaving = false;

  async function loadMetricVisibility() {
    if (!metricVisibilitySection) return;
    if (!canManageMetricVisibility()) {
      metricVisibilitySection.hidden = true;
      return;
    }
    metricVisibilitySection.hidden = false;
    await withLoader('metric-visibility', async () => {
      const isCurrentTenant = tenantGuard();
      const payload = await authFetch('/dashboard/metric-visibility');
      if (!isCurrentTenant()) return;
      metricVisibilityData = payload.data || null;
      renderMetricVisibility();
    });
  }

  // The matrix is the server's answer (`metricVisibilityMatrix`, `metricVisibilityLoaded`) plus whatever is ticked since
  // (`metricVisibilityState`); every cell is drawn from the state, so a dependent box keeps its value while it is off.
  let metricVisibilityMatrix = null;
  let metricVisibilityLoaded = null;
  let metricVisibilityState = null;

  function metricVisibilityChanges() {
    return metricVisibilityMatrix ? changedAccess(metricVisibilityMatrix, metricVisibilityLoaded, metricVisibilityState) : [];
  }

  const isMetricVisibilityDirty = () => metricVisibilityChanges().length > 0;

  // Checked / disabled follow the state and the prerequisites; while saving every box is locked (the table is re-read
  // after the save, and a box ticked meanwhile would be wiped without a trace).
  function syncMetricVisibilityCells() {
    if (!metricVisibilityMatrix) return;
    metricVisibilityBody.querySelectorAll('input[data-mv-role]').forEach((input) => {
      const row = metricVisibilityMatrix.rows.find((item) => item.kind === input.dataset.mvKind && item.code === input.dataset.mvCode);
      const cell = accessCell(metricVisibilityMatrix, metricVisibilityState, input.dataset.mvRole, row);
      input.checked = cell.checked;
      input.disabled = cell.disabled || metricVisibilitySaving;
      const hint = cell.missing.length ? t('admin.accessNeeds', { names: cell.missing.map(accessRowLabel).join(', ') }) : '';
      input.title = hint;
      input.setAttribute('aria-label', hint ? `${accessRowLabel(row)}: ${hint}` : accessRowLabel(row));
    });
  }

  function updateMetricVisibilityEditor() {
    const dirty = isMetricVisibilityDirty();
    metricVisibilitySaveBtn.disabled = !dirty || metricVisibilitySaving;
    metricVisibilityDiscardBtn.disabled = !dirty || metricVisibilitySaving;
    metricVisibilitySaveBtn.textContent = metricVisibilitySaving ? t('common.saving') : t('admin.save');
    syncMetricVisibilityCells();
    const dock = editorSaveDockState({
      activeView: 'metricVisibility',
      editors: { metricVisibility: { dirty, saving: metricVisibilitySaving } },
      isDemo: host.isDemo(),
    });
    floatingSave.hidden = !dock.visible;
    document.body.classList.toggle('floating-editor-save-visible', dock.visible);
    floatingSaveButton.disabled = dock.saving;
    floatingSaveButton.textContent = dock.saving ? t('common.saving') : t('dash.saveChanges');
  }

  function accessCellHtml(role, row) {
    const cell = accessCell(metricVisibilityMatrix, metricVisibilityState, role, row);
    if (!cell.available) {
      return `<td class="admin-access__na" title="${escapeHtml(t('admin.accessNotAvailable'))}">` +
        `<span role="img" aria-label="${escapeHtml(t('admin.accessNotAvailable'))}">—</span></td>`;
    }
    return `<td><label><input type="checkbox" data-mv-role="${escapeHtml(role)}" data-mv-kind="${row.kind}" ` +
      `data-mv-code="${escapeHtml(row.code)}" /></label></td>`;
  }

  function renderMetricVisibility() {
    if (!metricVisibilityData || !metricVisibilityHead || !metricVisibilityBody) return;
    metricVisibilityMatrix = buildAccessMatrix(metricVisibilityData);
    metricVisibilityState = createAccessState(metricVisibilityData, metricVisibilityMatrix);
    metricVisibilityLoaded = metricVisibilityState;
    const { roles, sections } = metricVisibilityMatrix;

    metricVisibilityHead.innerHTML =
      `<th>${escapeHtml(t('admin.colAccess'))}</th>` +
      roles.map((role) => `<th>${escapeHtml(roleLabel(role))}</th>`).join('');

    metricVisibilityBody.innerHTML = sections
      .map((section) =>
        `<tr class="admin-access__section"><th colspan="${roles.length + 1}" scope="colgroup">` +
        `${escapeHtml(accessSectionLabel(section))}</th></tr>` +
        section.rows
          .map((row) =>
            `<tr><th scope="row">${escapeHtml(accessRowLabel(row))}</th>` +
            roles.map((role) => accessCellHtml(role, row)).join('') + '</tr>')
          .join(''))
      .join('');
    updateMetricVisibilityEditor();
  }

  function onMetricVisibilityChange(event) {
    const input = event.target.closest?.('input[data-mv-role]');
    if (input && metricVisibilityMatrix) {
      const row = metricVisibilityMatrix.rows.find((item) => item.kind === input.dataset.mvKind && item.code === input.dataset.mvCode);
      metricVisibilityState = setAccessValue(metricVisibilityState, input.dataset.mvRole, row, input.checked);
    }
    updateMetricVisibilityEditor();
  }

  function discardMetricVisibility() {
    if (metricVisibilityError) metricVisibilityError.hidden = true;
    renderMetricVisibility();
  }

  // One Save for the whole table: only the roles that changed are sent, one after another. Whatever happens, the table
  // is then read back, so the screen shows what the server holds (roles saved before a failure included).
  async function saveMetricVisibility() {
    if (metricVisibilitySaving) return;
    const changes = metricVisibilityChanges();
    if (!changes.length) return;
    if (metricVisibilityError) metricVisibilityError.hidden = true;
    if (metricVisibilitySuccess) metricVisibilitySuccess.hidden = true;
    metricVisibilitySaving = true;
    updateMetricVisibilityEditor();
    let failure = null;
    try {
      for (const body of changes) {
        await authFetch('/dashboard/metric-visibility', { method: 'PUT', body: JSON.stringify(body) });
      }
    } catch (error) {
      failure = error;
    }
    try {
      await loadMetricVisibility();
    } catch (error) {
      failure ||= error;
    }
    metricVisibilitySaving = false;
    if (failure) {
      renderAlert(metricVisibilityError, failure);
    } else if (metricVisibilitySuccess) {
      metricVisibilitySuccess.textContent = t('admin.metricVisibilitySaved');
      metricVisibilitySuccess.hidden = false;
    }
    updateMetricVisibilityEditor();
  }

  // The old tenant's table must not stay clickable (or savable) under the new one while it loads or fails.
  function reset() {
    metricVisibilityData = null;
    metricVisibilityMatrix = null;
    metricVisibilityLoaded = null;
    metricVisibilityState = null;
    metricVisibilityBody.innerHTML = '';
    updateMetricVisibilityEditor();
  }

  function bind() {
    metricVisibilityBody.addEventListener('change', onMetricVisibilityChange);
    metricVisibilitySaveBtn.addEventListener('click', saveMetricVisibility);
    floatingSaveButton.addEventListener('click', saveMetricVisibility);
    metricVisibilityDiscardBtn.addEventListener('click', discardMetricVisibility);
  }

  return {
    get dirty() { return isMetricVisibilityDirty(); },
    get saving() { return metricVisibilitySaving; },
    load: loadMetricVisibility,
    discard: discardMetricVisibility,
    reset,
    bind,
  };
}
