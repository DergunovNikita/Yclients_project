// The platform admin's network switcher in the dashboard header: lists the accounts, remembers the choice for this
// tab and reloads the page on a change. main.js owns the page; this module owns the selection and reaches the page
// only through `host`.
import { authFetch, getSelectedPortalAccountId, setSelectedPortalAccountId } from './auth.js';
import { t } from './i18n.js';

function tenantOptionLabel(tenant) {
  const branchText = t('dash.branchesMeta', { count: tenant.branch_count || 0 });
  return `${tenant.label || `Tenant ${tenant.id}`} · ${branchText}`;
}

/**
 * @param els   the header elements: tenantSwitcher / tenantSelect / tenantMeta
 * @param host  the page services: currentUser (a function: the page fills the user in after construction),
 *              runNavigation (the unsaved-changes-guarded navigation), showError
 */
export function createTenantSelector({ els, host }) {
  const { currentUser, runNavigation, showError } = host;

  let selectedTenant = null;

  // Resolves to whether the page may go on to load tenant data.
  async function setup() {
    selectedTenant = null;
    if (els.tenantSwitcher) {
      els.tenantSwitcher.hidden = true;
    }

    if (currentUser()?.role !== 'platform_admin') {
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

  function bind() {
    els.tenantSelect?.addEventListener('change', async () => {
      const requestedTenantId = els.tenantSelect.value;
      const changed = await runNavigation(async () => {
        setSelectedPortalAccountId(requestedTenantId);
        window.location.reload();
      });
      if (!changed) els.tenantSelect.value = String(selectedTenant?.id || '');
    });
  }

  return { setup, bind };
}
