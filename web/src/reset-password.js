import './auth.css';
import { authFetch } from './auth.js';
import { clearAlert, showError, withBusyButton } from './formHelpers.js';
import { initPage, t } from './i18n.js';

initPage({ titleKey: 'reset.title' });

const params = new URLSearchParams(window.location.search);
const token = params.get('token');
const form = document.getElementById('auth-form');
const errorEl = document.getElementById('error');
const successEl = document.getElementById('success');
const submitBtn = document.getElementById('submit');

if (!token) {
  showError(errorEl, t('reset.missingToken'));
  submitBtn.disabled = true;
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearAlert(errorEl);
  successEl.hidden = true;
  try {
    await withBusyButton(submitBtn, async () => {
      const password = document.getElementById('password').value;
      await authFetch('/auth/reset-password', {
        method: 'POST',
        body: JSON.stringify({ token, password }),
      });
    });
    // The token is spent: a second press before the page leaves would only answer with an error over the success.
    submitBtn.disabled = true;
    successEl.textContent = `${t('reset.success')} ${t('reset.redirecting')}`;
    successEl.hidden = false;
    setTimeout(() => {
      window.location.href = '/login.html';
    }, 1500);
  } catch (error) {
    showError(errorEl, error.message);
  }
});
