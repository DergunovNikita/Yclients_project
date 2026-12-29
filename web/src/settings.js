import './auth.css';
import './settings.css';
import {
  authFetch,
  loadCurrentUser,
  logout,
  requireAuthRedirect,
  clearLocalSession,
  guardUnsavedPage,
} from './auth.js';
import { createBranchOrderEditor } from './branchOrderEditor.js';
import { clearAlert, showError, withBusyButton } from './formHelpers.js';
import { escapeHtml } from './html.js';
import { initAppPage, roleLabel, t } from './i18n.js';
import { mountSideNav } from './sideNav.js';
import { formatBranchDate, formatBranchDateTime } from './timestamps.js';
import { appTokenStatus, hasCompleteScheme, sourceSecrets } from './sourceSecrets.js';

// Before initAppPage: the menu holds the theme and language switchers it mounts.
const sideNav = mountSideNav({ current: 'settings' });
initAppPage();

const els = {
  tabs: [...document.querySelectorAll('.settings-tab[data-tab]')],
  panels: [...document.querySelectorAll('.settings-panel')],
  logout: document.getElementById('logout'),
  profileName: document.getElementById('profile-name'),
  profileEmail: document.getElementById('profile-email'),
  profileRole: document.getElementById('profile-role'),
  profileTenant: document.getElementById('profile-tenant'),
  profileBranches: document.getElementById('profile-branches'),
  changePasswordForm: document.getElementById('change-password-form'),
  changePasswordSubmit: document.querySelector('#change-password-form [type="submit"]'),
  profileError: document.getElementById('profile-error'),
  passwordError: document.getElementById('password-error'),
  passwordSuccess: document.getElementById('password-success'),
  sessionsList: document.getElementById('sessions-list'),
  sessionsError: document.getElementById('sessions-error'),
  refreshSessions: document.getElementById('refresh-sessions'),
  logoutAll: document.getElementById('logout-all'),
  credentialsList: document.getElementById('credentials-list'),
  credentialsError: document.getElementById('credentials-error'),
  refreshCredentials: document.getElementById('refresh-credentials'),
  addCredForm: document.getElementById('add-cred-form'),
  addCredError: document.getElementById('add-cred-error'),
  addCredSuccess: document.getElementById('add-cred-success'),
  branchOrderList: document.getElementById('branch-order-list'),
  branchOrderError: document.getElementById('branch-order-error'),
  branchOrderSuccess: document.getElementById('branch-order-success'),
  branchOrderTenantHint: document.getElementById('branch-order-tenant-hint'),
  branchOrderSave: document.getElementById('branch-order-save'),
  branchOrderReset: document.getElementById('branch-order-reset'),
};


let currentUser = null;

function selectTab(name) {
  els.tabs.forEach((tab) => tab.classList.toggle('is-active', tab.dataset.tab === name));
  els.panels.forEach((panel) => {
    panel.hidden = panel.dataset.panel !== name;
  });
  if (name === 'security') loadSessions();
  if (name === 'sources') loadCredentials();
  // Coming back to the tab keeps a reorder that is not saved yet.
  if (name === 'branches' && !branchOrderEditor.dirty) branchOrderEditor.load();
}

els.tabs.forEach((tab) => {
  tab.addEventListener('click', (event) => {
    event.preventDefault();
    selectTab(tab.dataset.tab);
  });
});

els.logout.addEventListener('click', () => logout());

async function loadProfile() {
  try {
    const me = await loadCurrentUser();
    currentUser = me.data;
    sideNav.setUser(currentUser);
    els.profileName.textContent = currentUser.full_name || '—';
    els.profileEmail.textContent = currentUser.email || '—';
    els.profileRole.textContent = roleLabel(currentUser.role);
    els.profileTenant.textContent = currentUser.portal_account_id ? `#${currentUser.portal_account_id}` : '—';
    const branches = (currentUser.company_ids || []).join(', ');
    els.profileBranches.textContent = branches || '—';

    const ownerOrAdmin = currentUser.role === 'owner' || currentUser.role === 'platform_admin';
    document.querySelector('[data-tab="sources"]').hidden = !ownerOrAdmin;
    document.querySelector('[data-tab="branches"]').hidden = !ownerOrAdmin;
  } catch (error) {
    showError(els.profileError, `${t('settings.profileLoadError')}: ${error.message}`);
  }
}

els.changePasswordForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearAlert(els.passwordError);
  clearAlert(els.passwordSuccess);
  const current = document.getElementById('current-password').value;
  const next = document.getElementById('new-password').value;
  const confirm = document.getElementById('confirm-password').value;
  if (next !== confirm) {
    showError(els.passwordError, t('settings.passwordsMismatch'));
    return;
  }
  try {
    await withBusyButton(els.changePasswordSubmit, () =>
      authFetch('/auth/change-password', {
        method: 'POST',
        body: JSON.stringify({ current_password: current, new_password: next }),
      }),
    );
    els.passwordSuccess.textContent = t('settings.passwordUpdated');
    els.passwordSuccess.hidden = false;
    // The old password no longer works: a click before the redirect would only answer «current password is incorrect».
    els.changePasswordSubmit.disabled = true;
    setTimeout(() => {
      clearLocalSession();
      window.location.href = '/login.html';
    }, 1500);
  } catch (error) {
    const known = {
      'Current password is incorrect': 'settings.currentPasswordWrong',
      'New password must differ from the current password': 'settings.newPasswordSame',
    }[error.message];
    showError(els.passwordError, known ? t(known) : error.message);
  }
});

async function loadSessions() {
  clearAlert(els.sessionsError);
  els.sessionsList.innerHTML = `<div class="settings-empty">${t('common.loading')}</div>`;
  try {
    const response = await authFetch('/auth/sessions');
    const sessions = response.data || [];
    if (!sessions.length) {
      els.sessionsList.innerHTML = `<div class="settings-empty">${t('settings.noSessions')}</div>`;
      return;
    }
    els.sessionsList.innerHTML = sessions
      .map(
        (item) => `
          <div class="settings-session">
            <div class="settings-session__main">
              <span class="settings-session__title">${escapeHtml(item.device_label || t('settings.unknownDevice'))}</span>
              <span class="settings-session__meta">${t('settings.sessionCreated')} ${formatDate(item.created_at)} · ${t('settings.sessionLastUsed')} ${formatDate(item.last_used_at)} · ${t('settings.sessionExpires')} ${formatDate(item.expires_at)}</span>
            </div>
            <button type="button" class="btn btn--ghost btn--sm" data-revoke="${item.id}">${t('settings.sessionRevoke')}</button>
          </div>
        `,
      )
      .join('');
    els.sessionsList.querySelectorAll('[data-revoke]').forEach((btn) => {
      btn.addEventListener('click', () => revokeSession(Number(btn.dataset.revoke), btn));
    });
  } catch (error) {
    showError(els.sessionsError, error.message);
    els.sessionsList.innerHTML = '';
  }
}

const formatDate = (value) => formatBranchDateTime(value) ?? '—';

function credentialStatus(item) {
  if (item.needs_reauth) return t('settings.credNeedsReauth');
  if (!item.is_active) return t('settings.credDisabled');
  return t('settings.credActive');
}

// « · токен приложения до 27.12.2027» for a credential of the new scheme, nothing for one that still logs in.
function appTokenMeta(item) {
  const status = appTokenStatus(item, formatBranchDate);
  return status ? ` · ${escapeHtml(status)}` : '';
}

async function revokeSession(id, button) {
  try {
    await withBusyButton(button, async () => {
      await authFetch(`/auth/sessions/${id}`, { method: 'DELETE' });
      await loadSessions();
    });
  } catch (error) {
    showError(els.sessionsError, error.message);
  }
}

els.refreshSessions.addEventListener('click', loadSessions);

els.logoutAll.addEventListener('click', async () => {
  if (!confirm(t('settings.logoutAllConfirm'))) return;
  try {
    await withBusyButton(els.logoutAll, () => authFetch('/auth/logout-all', { method: 'POST' }));
    clearLocalSession();
    window.location.href = '/login.html';
  } catch (error) {
    showError(els.sessionsError, error.message);
  }
});

async function loadCredentials() {
  clearAlert(els.credentialsError);
  els.credentialsList.innerHTML = `<div class="settings-empty">${t('common.loading')}</div>`;
  try {
    const response = await authFetch('/auth/admin/yclients-credentials');
    const items = response.data || [];
    if (!items.length) {
      els.credentialsList.innerHTML = `<div class="settings-empty">${t('settings.noCredentials')}</div>`;
      return;
    }
    els.credentialsList.innerHTML = items
      .map(
        (item) => `
          <div class="settings-credential">
            <div class="settings-credential__main">
              <span class="settings-credential__title">${escapeHtml(item.title)}</span>
              <span class="settings-credential__meta">${credentialStatus(item)} · ${t('settings.credBranches')}: ${(item.company_ids || []).join(', ') || '—'} · ${t('settings.credCreated')} ${formatDate(item.created_at)} · ${t('settings.credUsed')} ${formatDate(item.last_used_at)}${appTokenMeta(item)}</span>
              ${
                item.last_error
                  ? `<span class="settings-credential__meta">${t('settings.credLastError')} ${formatDate(item.last_error_at)}: ${escapeHtml(item.last_error)}</span>`
                  : ''
              }
            </div>
            <button type="button" class="btn btn--ghost btn--sm" data-toggle="${item.id}" data-active="${item.is_active ? '1' : '0'}">${item.is_active ? t('settings.credDisable') : t('settings.credEnable')}</button>
            <button type="button" class="btn btn--danger btn--sm" data-delete="${item.id}">${t('settings.credDelete')}</button>
          </div>
        `,
      )
      .join('');
    els.credentialsList.querySelectorAll('[data-toggle]').forEach((btn) => {
      btn.addEventListener('click', () => toggleCredential(Number(btn.dataset.toggle), btn.dataset.active !== '1', btn));
    });
    els.credentialsList.querySelectorAll('[data-delete]').forEach((btn) => {
      btn.addEventListener('click', () => deleteCredential(Number(btn.dataset.delete), btn));
    });
  } catch (error) {
    showError(els.credentialsError, error.message);
    els.credentialsList.innerHTML = '';
  }
}

async function toggleCredential(id, isActive, button) {
  try {
    await withBusyButton(button, async () => {
      await authFetch(`/auth/admin/yclients-credentials/${id}`, {
        method: 'PATCH',
        body: JSON.stringify({ is_active: isActive }),
      });
      await loadCredentials();
    });
  } catch (error) {
    showError(els.credentialsError, error.message);
  }
}

async function deleteCredential(id, button) {
  if (!confirm(t('settings.credDeleteConfirm'))) return;
  try {
    await withBusyButton(button, async () => {
      await authFetch(`/auth/admin/yclients-credentials/${id}`, { method: 'DELETE' });
      await loadCredentials();
    });
  } catch (error) {
    showError(els.credentialsError, error.message);
  }
}

els.refreshCredentials.addEventListener('click', loadCredentials);

els.addCredForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearAlert(els.addCredError);
  clearAlert(els.addCredSuccess);
  try {
    // A second submit while the first is in flight would create a duplicate credential.
    await withBusyButton(event.submitter ?? els.addCredForm.querySelector('[type="submit"]'), async () => {
      const secrets = sourceSecrets({
        appToken: document.getElementById('cred-app-token').value,
        partnerToken: document.getElementById('cred-token').value,
        login: document.getElementById('cred-login').value,
        password: document.getElementById('cred-password').value,
      });
      if (!hasCompleteScheme(secrets)) throw new Error(t('onboarding.secretsRequired'));
      await authFetch('/auth/admin/yclients-credentials', {
        method: 'POST',
        body: JSON.stringify({ title: document.getElementById('cred-title').value.trim(), ...secrets }),
      });
      els.addCredSuccess.textContent = t('settings.credCreated2');
      els.addCredSuccess.hidden = false;
      els.addCredForm.reset();
      document.getElementById('cred-title').value = 'YClients integration';
      await loadCredentials();
    });
  } catch (error) {
    showError(els.addCredError, error.message);
  }
});

// «Порядок филиалов»: the owner reorders the tenant's branches; the server stores the position of each.
const branchOrderEditor = createBranchOrderEditor({
  els: {
    branchOrderList: els.branchOrderList,
    branchOrderError: els.branchOrderError,
    branchOrderSuccess: els.branchOrderSuccess,
    branchOrderTenantHint: els.branchOrderTenantHint,
    branchOrderSave: els.branchOrderSave,
    branchOrderReset: els.branchOrderReset,
  },
  host: { authFetch, currentUser: () => currentUser },
});
guardUnsavedPage(() => branchOrderEditor.dirty);
branchOrderEditor.bind();

if (requireAuthRedirect()) loadProfile();
