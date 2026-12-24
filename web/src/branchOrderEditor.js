// «Порядок филиалов» of the settings page: the owner reorders the tenant's branches, the server stores the position of
// each. settings.js owns the page; this module owns the editor and reaches the page only through `host`.
import { branchOrderChanged, moveBranch } from './branchOrder.js';
import { clearAlert, showError, withBusyButton } from './formHelpers.js';
import { escapeHtml } from './html.js';
import { t } from './i18n.js';

/**
 * @param els   the elements of the tab: branchOrderList / Error / Success / TenantHint / Save / Reset
 * @param host  the page services: authFetch, currentUser (a function: the page fills the user in after construction)
 */
export function createBranchOrderEditor({ els, host }) {
  const { branchOrderList, branchOrderError, branchOrderSuccess, branchOrderTenantHint, branchOrderSave, branchOrderReset } = els;
  const { authFetch } = host;

  let branchOrderSaved = [];
  let branchOrderWorking = [];
  // From the click until the reload has drawn the stored order: a move then would be dropped by the reload, a second
  // Save or a Reset would send another PUT.
  let saving = false;

  const branchOrderUnsaved = () => branchOrderChanged(branchOrderSaved, branchOrderWorking);

  function renderBranchOrder() {
    const last = branchOrderWorking.length - 1;
    branchOrderList.innerHTML = branchOrderWorking
      .map(
        (branch, index) =>
          '<li class="branch-order-item">' +
          `<span class="branch-order-item__title">${escapeHtml(branch.title)}</span>` +
          '<span class="branch-order-item__buttons">' +
          `<button type="button" class="btn btn--ghost btn--sm" data-bo-move="-1" data-bo-index="${index}"` +
          ` aria-label="${escapeHtml(t('settings.branchOrderUp'))}"${saving || index === 0 ? ' disabled' : ''}>↑</button>` +
          `<button type="button" class="btn btn--ghost btn--sm" data-bo-move="1" data-bo-index="${index}"` +
          ` aria-label="${escapeHtml(t('settings.branchOrderDown'))}"${saving || index === last ? ' disabled' : ''}>↓</button>` +
          '</span></li>',
      )
      .join('');
    branchOrderSave.disabled = saving || !branchOrderChanged(branchOrderSaved, branchOrderWorking);
    branchOrderReset.disabled = saving || !branchOrderSaved.some((branch) => branch.sort_order !== null);
  }

  function setBranchOrderTenantMissing(missing) {
    branchOrderTenantHint.hidden = !missing;
    branchOrderList.hidden = missing;
    branchOrderSave.hidden = missing;
    branchOrderReset.hidden = missing;
  }

  // Resolves to whether the list was read: the caller must not announce a success over a failed reload.
  async function loadBranchOrder() {
    clearAlert(branchOrderError);
    try {
      const payload = await authFetch('/dashboard/branch-order');
      branchOrderSaved = payload.data || [];
      branchOrderWorking = [...branchOrderSaved];
      setBranchOrderTenantMissing(false);
      renderBranchOrder();
      return true;
    } catch (error) {
      // 400 on read: a platform admin has no tenant selected; the server's detail is English.
      if (error.status === 400 && host.currentUser()?.role === 'platform_admin') {
        branchOrderSaved = [];
        branchOrderWorking = [];
        setBranchOrderTenantMissing(true);
        return false;
      }
      showError(branchOrderError, error.message);
      return false;
    }
  }

  async function saveBranchOrder(button, companyIds, successKey = 'settings.branchOrderSaved') {
    if (saving) return;
    saving = true;
    renderBranchOrder();
    clearAlert(branchOrderError);
    clearAlert(branchOrderSuccess);
    try {
      await withBusyButton(button, () =>
        authFetch('/dashboard/branch-order', {
          method: 'PUT',
          body: JSON.stringify({ company_ids: companyIds }),
        }),
      );
      if (await loadBranchOrder()) {
        branchOrderSuccess.textContent = t(successKey);
        branchOrderSuccess.hidden = false;
      }
    } catch (error) {
      // 400: the tenant's branches changed since this tab loaded; 403: the read-only demo owner. Both details are English.
      if (error.status === 400) await loadBranchOrder();
      const known = { 400: 'settings.branchOrderStale', 403: 'settings.branchOrderForbidden' }[error.status];
      showError(branchOrderError, known ? t(known) : error.message);
    } finally {
      saving = false;
      renderBranchOrder();
    }
  }

  function bind() {
    branchOrderList.addEventListener('click', (event) => {
      const button = event.target.closest('[data-bo-move]');
      if (!button || saving) return;
      branchOrderWorking = moveBranch(branchOrderWorking, Number(button.dataset.boIndex), Number(button.dataset.boMove));
      renderBranchOrder();
    });

    branchOrderSave.addEventListener('click', () =>
      saveBranchOrder(branchOrderSave, branchOrderWorking.map((branch) => branch.id)),
    );

    branchOrderReset.addEventListener('click', () =>
      saveBranchOrder(branchOrderReset, [], 'settings.branchOrderResetDone'),
    );
  }

  return {
    get dirty() { return branchOrderUnsaved(); },
    load: loadBranchOrder,
    bind,
  };
}
