// The YClients keys of the Team page: the list, the form that creates or edits a key, the connection check and the
// deletion. admin.js owns the page; this module owns the editor and reaches the page only through `host`. The owner's
// «Sources» tab in the settings is a second surface on purpose; the two share only what a form may send as secrets
// and how a key's application token is described (`sourceSecrets.js`).
import { fieldsSnapshot } from './adminPage.js';
import { renderAlert } from './errorDetails.js';
import { withBusyButton } from './formHelpers.js';
import { escapeHtml } from './html.js';
import { t } from './i18n.js';
import { appTokenStatus, hasCompleteScheme, sourceSecrets } from './sourceSecrets.js';
import { formatBranchDate } from './timestamps.js';
import { createUnsavedChangesGuard } from './unsavedChanges.js';

const KEYS_PATH = '/auth/admin/yclients-credentials';

/**
 * @param els   the elements of the section: section, body, error, form, formTitle (says what the open form is for),
 *              openFormBtn («add a key»), title, appToken, dropAppToken (checkbox) and its label, partnerToken, login,
 *              password, branchSelect, branchDropdown (the enhanced select), active, testDraftBtn, cancelEditBtn, saveBtn
 * @param host  the page services: authFetch, withLoader, tenantGuard, reread, canManage, branchTitles,
 *              renderBranchOptions, selectedPortalAccountId, isPlatformAdmin, showSuccess, confirmLeave
 */
export function createYclientsCredentialsEditor({ els, host }) {
  const {
    section,
    body,
    error,
    form,
    formTitle,
    openFormBtn,
    title,
    appToken,
    dropAppToken,
    dropAppTokenLabel,
    partnerToken,
    login,
    password,
    branchSelect,
    branchDropdown,
    active,
    testDraftBtn,
    cancelEditBtn,
    saveBtn,
  } = els;
  const {
    authFetch,
    withLoader,
    tenantGuard,
    reread,
    canManage,
    branchTitles,
    renderBranchOptions,
    selectedPortalAccountId,
    isPlatformAdmin,
    showSuccess,
    confirmLeave,
  } = host;

  let credentials = [];
  let editingId = null;

  function hideError() {
    error.hidden = true;
  }

  function showError(source) {
    renderAlert(error, source);
  }

  function render() {
    if (!canManage()) {
      section.hidden = true;
      return;
    }
    section.hidden = false;
    body.innerHTML = credentials.length
      ? credentials
          .map((credential) => {
            const secretStatus = [
              appTokenStatus(credential, formatBranchDate),
              credential.has_partner_token ? 'token' : null,
              credential.has_login ? 'login' : null,
              credential.has_password ? 'password' : null,
            ].filter(Boolean).join(', ');
            return `
      <tr>
        <td>${credential.id}</td>
        <td>${escapeHtml(credential.title)}</td>
        <td><span class="status-dot ${credential.is_active ? 'ok' : ''}">${credential.is_active ? t('admin.activeStatus') : t('admin.disabledStatus')}</span></td>
        <td>${escapeHtml(branchTitles(credential.company_ids))}</td>
        <td>${escapeHtml(secretStatus || '—')}</td>
        <td class="admin-table__cell-actions">
          <button type="button" class="btn btn--ghost btn--sm" data-edit-yclients-credential="${credential.id}">${t('admin.edit')}</button>
          <button type="button" class="btn btn--ghost btn--sm" data-test-yclients-credential="${credential.id}">${t('admin.test')}</button>
          <button type="button" class="btn btn--ghost btn--sm" data-delete-yclients-credential="${credential.id}">${t('admin.delete')}</button>
        </td>
      </tr>`;
          })
          .join('')
      : `<tr><td colspan="6" class="admin-table__empty">${t('admin.noCredentials')}</td></tr>`;
  }

  async function load() {
    if (!canManage()) return;
    await withLoader('yclients-credentials', async () => {
      const isCurrentTenant = tenantGuard();
      const payload = await authFetch(KEYS_PATH);
      if (!isCurrentTenant()) return;
      credentials = payload.data || [];
      render();
    });
  }

  const fields = [title, appToken, dropAppToken, partnerToken, login, password, branchSelect, active];
  let baseline = fieldsSnapshot(fields);

  // Typed but not saved: the open form differs from how it was filled. A closed form holds no work, whatever a
  // password manager put into its hidden fields.
  const isDirty = () => !form.hidden && fieldsSnapshot(fields) !== baseline;

  // Closes the form and empties it. It is open only while a key is being added or edited: left open and empty after
  // a save, it read as the form of the key just saved, and its «save» made a second key over the same branches.
  // The snapshot is taken last, once every field holds its empty value.
  function discard() {
    editingId = null;
    hideError();
    form.hidden = true;
    openFormBtn.hidden = false;
    form.reset();
    active.checked = true;
    dropAppTokenLabel.hidden = true;
    renderBranchOptions(branchSelect, branchDropdown);
    baseline = fieldsSnapshot(fields);
  }

  // Opens the form for a new key (no argument) or for a stored one, and says which. The secrets are never shown:
  // the fields open empty, and an empty one is not sent (see `save`).
  function open(credential = null) {
    editingId = credential ? credential.id : null;
    hideError();
    form.reset();
    title.value = credential?.title || '';
    active.checked = credential ? Boolean(credential.is_active) : true;
    // The way back to the login exists only while both are stored: a token-only key has nothing to return to.
    dropAppTokenLabel.hidden = !(
      credential?.has_app_token && credential.has_partner_token && credential.has_login && credential.has_password
    );
    renderBranchOptions(branchSelect, branchDropdown, credential?.company_ids || []);
    form.dataset.mode = credential ? 'edit' : 'new';
    formTitle.textContent = credential
      ? t('admin.editCredentialTitle', { title: credential.title || '' })
      : t('admin.newCredentialTitle');
    saveBtn.textContent = credential ? t('admin.update') : t('admin.save');
    form.hidden = false;
    openFormBtn.hidden = true;
    baseline = fieldsSnapshot(fields);
    title.focus();
  }

  function edit(credentialId) {
    const credential = credentials.find((item) => item.id === credentialId);
    if (credential) open(credential);
  }

  // The person closed the form (saved or cancelled): the focus goes to the control that opens it again, not to the
  // page body with the hidden button it was on.
  function close() {
    discard();
    openFormBtn.focus();
  }

  const draftSecrets = () => sourceSecrets({
    appToken: appToken.value,
    partnerToken: partnerToken.value,
    login: login.value,
    password: password.value,
  });

  async function testDraft() {
    hideError();
    try {
      await withBusyButton(testDraftBtn, async () => {
        await authFetch(`${KEYS_PATH}/test`, {
          method: 'POST',
          body: JSON.stringify(draftSecrets()),
        });
        showSuccess(t('admin.credentialsValid'));
      });
    } catch (failure) {
      showError(failure);
    }
  }

  async function save(event) {
    event.preventDefault();
    hideError();
    // YClients shows a token once: dropping the stored copy is asked about, like deleting the key itself.
    const dropToken = Boolean(editingId) && dropAppToken.checked && !appToken.value.trim();
    if (dropToken && !confirm(t('admin.dropAppTokenConfirm'))) return;
    // «Cancel» waits with the save: the request is on its way, and closing the form would not stop the key.
    cancelEditBtn.disabled = true;
    try {
      await withBusyButton(saveBtn, async () => {
        const company_ids = Array.from(branchSelect.selectedOptions).map((option) => Number(option.value));
        const payload = {
          title: title.value.trim(),
          is_active: active.checked,
          company_ids,
        };
        if (isPlatformAdmin()) {
          const portalAccountId = selectedPortalAccountId();
          if (!portalAccountId) {
            throw new Error(t('admin.selectTenantForCredentials'));
          }
          payload.portal_account_id = Number(portalAccountId);
        }
        // A secret left empty is left out: sent as an empty string it would wipe the stored one — which is exactly
        // what the «remove the application token» box asks for, and nothing else may.
        Object.assign(payload, draftSecrets());
        if (dropToken) {
          payload.app_token = '';
        }
        if (!editingId && !hasCompleteScheme(payload)) {
          throw new Error(t('admin.newCredentialsRequired'));
        }
        const editedId = editingId;
        await authFetch(editedId ? `${KEYS_PATH}/${editedId}` : KEYS_PATH, {
          method: editedId ? 'PATCH' : 'POST',
          body: JSON.stringify(payload),
        });
        close();
        showSuccess(editedId ? t('admin.credentialsUpdated') : t('admin.credentialsSaved'));
        await reread(load);
      });
    } catch (failure) {
      showError(failure);
    } finally {
      cancelEditBtn.disabled = false;
    }
  }

  // Opening a key overwrites the form, so only the form's own typing is at stake.
  const formGuard = createUnsavedChangesGuard({ isDirty, confirmLeave, onDiscard: () => {} });

  async function onRowClick(event) {
    const editBtn = event.target.closest('[data-edit-yclients-credential]');
    const testBtn = event.target.closest('[data-test-yclients-credential]');
    const deleteBtn = event.target.closest('[data-delete-yclients-credential]');
    if (editBtn) {
      formGuard.run(() => edit(Number(editBtn.dataset.editYclientsCredential)));
      return;
    }
    if (testBtn) {
      hideError();
      try {
        await withBusyButton(testBtn, async () => {
          await authFetch(`${KEYS_PATH}/${testBtn.dataset.testYclientsCredential}/test`, { method: 'POST' });
          showSuccess(t('admin.credentialsValid'));
        });
      } catch (failure) {
        showError(failure);
      }
    }
    if (deleteBtn && confirm(t('settings.credDeleteConfirm'))) {
      hideError();
      try {
        await withBusyButton(deleteBtn, async () => {
          await authFetch(`${KEYS_PATH}/${deleteBtn.dataset.deleteYclientsCredential}`, { method: 'DELETE' });
          showSuccess(t('admin.credentialsDeleted'));
          await reread(load);
        });
      } catch (failure) {
        showError(failure);
      }
    }
  }

  // The page learned who is signed in or which branches the tenant has: the section is for whoever may manage the
  // keys, and the form offers the tenant's branches.
  function refresh() {
    section.hidden = !canManage();
    renderBranchOptions(branchSelect, branchDropdown);
  }

  // The tenant changed: its keys must not stay clickable under the new one, nor a form typed (or a key opened) for it.
  // A blank body, not the empty-state row: «no keys» would claim something the new tenant has not answered yet.
  function reset() {
    credentials = [];
    body.innerHTML = '';
    discard();
  }

  function bind() {
    body.addEventListener('click', onRowClick);
    form.addEventListener('submit', save);
    testDraftBtn.addEventListener('click', testDraft);
    openFormBtn.addEventListener('click', () => open());
    cancelEditBtn.addEventListener('click', close);
  }

  return {
    get dirty() { return isDirty(); },
    load,
    discard,
    refresh,
    reset,
    bind,
  };
}
