import './auth.css';
import {
  authFetch,
  ensureOnboardingComplete,
  loginWithRetry,
  safeReturnTo,
  setSelectedPortalAccountId,
} from './auth.js';
import { clearAlert, showError, togglePasswordVisibility, withBusyButton } from './formHelpers.js';
import { initPage } from './i18n.js';

initPage({ titleKey: 'login.title' });

const form = document.getElementById('auth-form');
const errorEl = document.getElementById('error');
const submitBtn = document.getElementById('submit');
const passwordInput = document.getElementById('password');
const togglePasswordBtn = document.getElementById('toggle-password');

function loginDestination() {
  return safeReturnTo(new URLSearchParams(window.location.search).get('return_to'));
}

togglePasswordBtn?.addEventListener('click', () => togglePasswordVisibility(passwordInput, togglePasswordBtn));

// Production runs with public registration off, so the link is a dead end unless the build opts in.
if (import.meta.env?.VITE_PUBLIC_REGISTRATION === 'true') {
  document.getElementById('register-link').hidden = false;
}

const demoBtn = document.getElementById('demo-login');

demoBtn?.addEventListener('click', async () => {
  clearAlert(errorEl);
  try {
    await withBusyButton(demoBtn, async () => {
      setSelectedPortalAccountId('');
      await authFetch('/auth/demo-login', { method: 'POST' });
      setSelectedPortalAccountId('');
      window.location.href = loginDestination();
    });
  } catch (error) {
    showError(errorEl, error.message);
  }
});

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  clearAlert(errorEl);
  try {
    await withBusyButton(submitBtn, async () => {
      const email = document.getElementById('email').value.trim();
      const password = document.getElementById('password').value;
      const payload = await loginWithRetry(email, password);
      const user = payload.data.user;
      if (!(await ensureOnboardingComplete(user))) return;
      window.location.href = loginDestination();
    });
  } catch (error) {
    showError(errorEl, error.message);
  }
});
