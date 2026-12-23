import './reauth.css';
import { togglePasswordVisibility } from './formHelpers.js';
import { buildErrorDetails, isInvalidEmailPayload } from './errorDetails.js';
import { t } from './i18n.js';
import { clearAllDrafts } from './editorDrafts.js';
import { startIdleSession } from './idleSession.js';
import { safeLocalStorage, safeSessionStorage } from './storage.js';

// Mirrors the backend's USER_ADMIN_ROLES (auth_hierarchy.py:26) — the only roles
// `/auth/admin/*` accepts. Keep the two lists in sync by hand; nothing enforces that
// automatically across the Python/JS boundary.
export const USER_ADMIN_ROLES = ['platform_admin', 'owner', 'branch_admin'];

const PORTAL_ACCOUNT_KEY = 'portal_account_id';
const USER_EMAIL_KEY = 'portal_user_email';
const CSRF_COOKIE_NAME = 'portal_csrf';
const CSRF_HEADER_NAME = 'X-CSRF-Token';
const AUTH_EVENT_KEY = 'portal_auth_event';
const AUTH_CHANNEL_NAME = 'portal-auth-session';
const REFRESH_LOCK_NAME = 'portal-auth-refresh';
const SESSION_PROBE_INTERVAL_MS = 1000;
const PEER_REFRESH_WAIT_MS = 750;
const REAUTH_REQUIRED = Symbol('reauth-required');
const SESSION_ENDED_REASONS = new Set(['logout', 'idle']);
const apiBase = import.meta.env?.VITE_API_BASE || '';
let refreshInFlight = null;
let reauthInFlight = null;
let activeSessionUser = null;
let activeSessionFingerprint = '';
let authChannel = null;
let coordinationStarted = false;
let sessionProbeInFlight = null;
let lastSessionProbeAt = 0;
let sessionTransitionStarted = false;
let peerRefreshVersion = 0;
const peerRefreshWaiters = new Set();
let dismissReauthFromPeer = null;
let idleSession = null;
const unsavedWorkProviders = new Set();
const IDLE_LOGOUT_REQUEST_TIMEOUT_MS = 5000;

/**
 * Let a page say whether it holds input that a lost session would destroy.
 *
 * @param {() => boolean} provider - true while the page has unsaved or in-flight edits
 * @returns {() => void} unregister function
 */
export function registerUnsavedWork(provider) {
  unsavedWorkProviders.add(provider);
  return () => unsavedWorkProviders.delete(provider);
}

/**
 * Protects a page's unsaved input from both ways of losing it: a dead session (the session layer asks for the
 * password instead of wiping the page, see `registerUnsavedWork`) and the tab closing (the browser asks first).
 * A session that ends or changes hands is not the user leaving, so the browser prompt would only block that redirect.
 *
 * @param {() => boolean} hasUnsaved - true while the page has unsaved or in-flight edits
 * @returns {() => void} removes the provider and both listeners
 */
export function guardUnsavedPage(hasUnsaved) {
  const unregister = registerUnsavedWork(hasUnsaved);
  let sessionLeaving = false;
  const markSessionLeaving = () => {
    sessionLeaving = true;
  };
  const askBeforeClosing = (event) => {
    if (sessionLeaving || !hasUnsaved()) return;
    event.preventDefault();
    event.returnValue = '';
  };
  window.addEventListener('portal:session-transition', markSessionLeaving);
  window.addEventListener('beforeunload', askBeforeClosing);
  return () => {
    unregister();
    window.removeEventListener('portal:session-transition', markSessionLeaving);
    window.removeEventListener('beforeunload', askBeforeClosing);
  };
}

function hasUnsavedWork() {
  return [...unsavedWorkProviders].some((provider) => {
    try {
      return Boolean(provider());
    } catch {
      return false;
    }
  });
}

function normalizedPath(path) {
  try {
    return new URL(String(path), typeof window === 'undefined' ? 'https://app.invalid' : window.location.origin).pathname;
  } catch {
    return String(path).split('?', 1)[0];
  }
}

function sessionUserFromPayload(path, payload) {
  const requestPath = normalizedPath(path);
  if (['/auth/login', '/auth/demo-login', '/auth/refresh'].includes(requestPath)) {
    return payload?.data?.user || null;
  }
  if (requestPath === '/auth/me') {
    return payload?.data?.email ? payload.data : null;
  }
  return null;
}

function sessionFingerprint(user) {
  const companyIds = [...(user?.company_ids || [])].map(Number).sort((left, right) => left - right);
  return JSON.stringify({
    id: Number(user?.id),
    role: String(user?.role || ''),
    portalAccountId: user?.portal_account_id == null ? null : Number(user.portal_account_id),
    companyIds,
    isDemo: Boolean(user?.is_demo),
  });
}

function sessionTransitionError() {
  const error = new Error('Session identity changed');
  error.name = 'SessionTransitionError';
  return error;
}

// `reason` tells listeners why the page is being torn down, because they treat the cases differently:
// 'logout' is the user leaving on purpose, 'idle' the inactivity timeout (unsaved input must survive it),
// 'ended' the session dying or being ended by another tab, 'changed' another identity taking over.
function clearSensitivePage(reason = 'ended') {
  // Drafts live in this tab's sessionStorage and outlast the page that wrote them: an explicit logout (or password
  // change) from any page of the tab, not only the dashboard that owns the editors, must end them too.
  if (reason === 'logout') clearAllDrafts();
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function' && typeof Event === 'function') {
    window.dispatchEvent(
      typeof CustomEvent === 'function'
        ? new CustomEvent('portal:session-transition', { detail: { reason } })
        : new Event('portal:session-transition'),
    );
  }
  if (typeof document !== 'undefined' && typeof document.body?.replaceChildren === 'function') {
    document.body.replaceChildren();
    document.body.setAttribute?.('aria-busy', 'true');
  }
}

function beginSessionTransition(destination = 'reload', loginPath = '/login.html', reason = null) {
  // Public auth pages hold no session data to protect, and wiping them is what broke sign-in: a stale
  // csrf cookie made the focus probe fail, the page blanked itself and reloaded as
  // /login.html?return_to=/login.html, so the next successful login returned to the login page.
  if (sessionTransitionStarted || typeof window === 'undefined' || isPublicAuthPage()) return;
  sessionTransitionStarted = true;
  clearSensitivePage(reason || (destination === 'login' ? 'ended' : 'changed'));
  if (destination === 'login') {
    window.location.href = loginPathWithReturnTo(loginPath);
  } else if (typeof window.location.reload === 'function') {
    window.location.reload();
  } else {
    window.location.href = currentReturnTo();
  }
}

function publishAuthEvent(type, extra = {}) {
  const event = { type, ...extra };
  authChannel?.postMessage(event);
  const storage = safeLocalStorage();
  if (!storage) return;
  try {
    storage.setItem(AUTH_EVENT_KEY, JSON.stringify(event));
    storage.removeItem(AUTH_EVENT_KEY);
  } catch {
    /* BroadcastChannel remains the primary coordination path. */
  }
}

function handleAuthEvent(event) {
  const type = event?.type;
  // The same person signing in again (the password dialog of another tab) changes nothing for this
  // tab: the cookies are shared and already valid, so reloading would only throw its unsaved input away.
  const sameIdentity = type === 'session-changed'
    && Boolean(event.fingerprint)
    && event.fingerprint === activeSessionFingerprint;
  if (type === 'session-changed' && !sameIdentity) {
    beginSessionTransition('reload');
  } else if (type === 'session-ended') {
    // The sender says why: an explicit logout must wipe this tab's drafts too (they live in its own
    // sessionStorage, out of the sender's reach), an idle one keeps them. No reason (an older tab) means `ended`.
    // A public page (the login form) is not torn down by the transition, so its drafts are cleared here.
    if (event.reason === 'logout') clearAllDrafts();
    beginSessionTransition('login', '/login.html', SESSION_ENDED_REASONS.has(event.reason) ? event.reason : 'ended');
  } else if (type === 'session-refreshed' || sameIdentity) {
    peerRefreshVersion += 1;
    peerRefreshWaiters.forEach((resolve) => resolve(true));
    peerRefreshWaiters.clear();
    dismissReauthFromPeer?.();
  }
}

function waitForPeerRefresh(versionBeforeAttempt) {
  if (peerRefreshVersion !== versionBeforeAttempt) return Promise.resolve(true);
  return new Promise((resolve) => {
    let settled = false;
    const finish = (refreshed) => {
      if (settled) return;
      settled = true;
      clearTimeout(timeoutId);
      peerRefreshWaiters.delete(finish);
      resolve(refreshed);
    };
    const timeoutId = setTimeout(() => finish(false), PEER_REFRESH_WAIT_MS);
    peerRefreshWaiters.add(finish);
    if (peerRefreshVersion !== versionBeforeAttempt) finish(true);
  });
}

function ensureSessionCoordination() {
  if (coordinationStarted || typeof window === 'undefined') return;
  coordinationStarted = true;

  if (typeof window.BroadcastChannel === 'function') {
    authChannel = new window.BroadcastChannel(AUTH_CHANNEL_NAME);
    authChannel.addEventListener('message', (event) => handleAuthEvent(event.data));
  }
  window.addEventListener?.('storage', (event) => {
    if (event.key !== AUTH_EVENT_KEY || !event.newValue) return;
    try {
      handleAuthEvent(JSON.parse(event.newValue));
    } catch {
      /* Ignore malformed cross-tab events. */
    }
  });
  window.addEventListener?.('focus', () => {
    void revalidateSessionIdentity();
  });
  window.addEventListener?.('pageshow', (event) => {
    if (event.persisted) void revalidateSessionIdentity({ force: true });
  });
  if (typeof document === 'undefined') return;
  document.addEventListener?.('visibilitychange', () => {
    if (document.visibilityState === 'visible') void revalidateSessionIdentity();
  });
}

// Exact paths: /reports/:path* is rewritten to the dashboard SPA, so a suffix match would let
// /reports/login.html switch the dashboard's session protection off.
const PUBLIC_AUTH_PAGES = ['/register.html', '/forgot-password.html', '/reset-password.html', '/verify-email.html'];

function isPublicAuthPage() {
  return isLoginPage() || (typeof window !== 'undefined' && PUBLIC_AUTH_PAGES.includes(window.location.pathname));
}

function isLoginPage() {
  return typeof window !== 'undefined' && window.location.pathname === '/login.html';
}

function rememberSessionPayload(path, payload, { allowIdentityChange = false } = {}) {
  const user = sessionUserFromPayload(path, payload);
  // A page that is already being torn down must not write the identity it just wiped back into storage.
  if (!user || sessionTransitionStarted) return;

  const nextFingerprint = sessionFingerprint(user);
  if (activeSessionFingerprint && activeSessionFingerprint !== nextFingerprint && !allowIdentityChange) {
    publishAuthEvent('session-changed');
    beginSessionTransition('reload');
    throw sessionTransitionError();
  }

  activeSessionUser = user;
  activeSessionFingerprint = nextFingerprint;
  lastSessionProbeAt = Date.now();
  if (user.role !== 'platform_admin') {
    safeSessionStorage()?.removeItem(PORTAL_ACCOUNT_KEY);
  }
  if (user.email) {
    safeLocalStorage()?.setItem(USER_EMAIL_KEY, String(user.email));
  }

  const requestPath = normalizedPath(path);
  if (requestPath === '/auth/login' || requestPath === '/auth/demo-login') {
    publishAuthEvent('session-changed', { fingerprint: nextFingerprint });
  } else if (requestPath === '/auth/refresh') {
    publishAuthEvent('session-refreshed');
  }
  startIdleMonitoring(user);
}

function currentReturnTo() {
  if (typeof window === 'undefined') return '/';
  return `${window.location.pathname}${window.location.search}${window.location.hash}` || '/';
}

export function safeReturnTo(value) {
  const raw = String(value || '').trim();
  if (!raw || raw.startsWith('//') || /^[a-z][a-z0-9+.-]*:/i.test(raw)) {
    return '/';
  }
  if (!raw.startsWith('/')) return '/';
  // Browsers read "/\evil.example" and "/<tab>/evil.example" as "//evil.example": the startsWith
  // checks above cannot see that, only the parser's own verdict on the host can.
  const origin = typeof window === 'undefined' ? 'https://app.invalid' : window.location.origin;
  let path;
  try {
    const url = new URL(raw, origin);
    if (url.origin !== origin) return '/';
    path = url.pathname;
  } catch {
    return '/';
  }
  try {
    path = decodeURIComponent(path);
  } catch {
    /* an undecodable path cannot name the login page */
  }
  // Returning to the login page after a successful login reads as "the button did nothing".
  return path.toLowerCase().replace(/\/+$/, '').endsWith('/login.html') ? '/' : raw;
}

export function loginPathWithReturnTo(loginPath = '/login.html', returnTo = currentReturnTo()) {
  const url = new URL(loginPath, window.location.origin);
  url.searchParams.set('return_to', safeReturnTo(returnTo));
  return `${url.pathname}${url.search}${url.hash}`;
}

export function redirectToLogin(loginPath = '/login.html') {
  window.location.href = loginPathWithReturnTo(loginPath);
}

function clearLocalAuthState({ clearPortalAccount = true, clearEmail = false } = {}) {
  safeLocalStorage()?.removeItem(PORTAL_ACCOUNT_KEY);
  if (clearPortalAccount) {
    safeSessionStorage()?.removeItem(PORTAL_ACCOUNT_KEY);
  }
  if (clearEmail) safeLocalStorage()?.removeItem(USER_EMAIL_KEY);
}

clearLocalAuthState({ clearPortalAccount: false });
ensureSessionCoordination();

function resolveApiPath(path) {
  if (!apiBase) {
    return path;
  }
  return `${apiBase.replace(/\/$/, '')}${path}`;
}

export function clearLocalSession() {
  stopIdleMonitoring();
  activeSessionUser = null;
  activeSessionFingerprint = '';
  clearLocalAuthState({ clearEmail: true });
  publishAuthEvent('session-ended', { reason: 'logout' });
  clearSensitivePage('logout');
}

function startIdleMonitoring(user) {
  // The shared demo account is read-only and has nothing to protect from an unattended screen.
  if (idleSession || user?.is_demo || isPublicAuthPage()) return;
  if (typeof window === 'undefined' || typeof document === 'undefined' || !document.body) return;
  idleSession = startIdleSession({
    onExpire: () => { void logoutForInactivity(); },
    // The session may have died while nobody was looking; find out now instead of at the next click.
    onContinue: () => { void revalidateSessionIdentity({ force: true }); },
  });
}

function stopIdleMonitoring() {
  idleSession?.stop();
  idleSession = null;
}

async function logoutForInactivity() {
  idleSession = null;
  if (sessionTransitionStarted) return;
  sessionTransitionStarted = true;
  const returnTo = currentReturnTo();
  // Blank the screen first: unsaved input is flushed to drafts by the transition event, and nothing
  // sensitive stays visible while the server is being told to end the session.
  clearSensitivePage('idle');
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  const abortTimer = setTimeout(() => controller?.abort(), IDLE_LOGOUT_REQUEST_TIMEOUT_MS);
  try {
    await fetch(resolveApiPath('/auth/logout'), {
      method: 'POST',
      credentials: 'include',
      headers: normalizeHeaders({ method: 'POST' }),
      signal: controller?.signal,
    });
  } catch {
    /* local cleanup and redirect still happen */
  } finally {
    clearTimeout(abortTimer);
  }
  activeSessionUser = null;
  activeSessionFingerprint = '';
  clearLocalAuthState({ clearEmail: true });
  publishAuthEvent('session-ended', { reason: 'idle' });
  window.location.href = loginPathWithReturnTo('/login.html', returnTo);
}

function cachedUserEmail() {
  return safeLocalStorage()?.getItem(USER_EMAIL_KEY) || '';
}

export function getSelectedPortalAccountId() {
  return safeSessionStorage()?.getItem(PORTAL_ACCOUNT_KEY) || '';
}

export function setSelectedPortalAccountId(portalAccountId) {
  if (portalAccountId) {
    safeSessionStorage()?.setItem(PORTAL_ACCOUNT_KEY, String(portalAccountId));
  } else {
    safeSessionStorage()?.removeItem(PORTAL_ACCOUNT_KEY);
  }
}

export function authHeaders(extra = {}) {
  const headers = { ...extra };
  const portalAccountId = getSelectedPortalAccountId();
  if (portalAccountId && activeSessionUser?.role === 'platform_admin') {
    headers['X-Portal-Account-Id'] = portalAccountId;
  }
  return headers;
}

export function getCsrfToken() {
  if (typeof document === 'undefined') return '';
  const cookie = document.cookie
    .split(';')
    .map((item) => item.trim())
    .find((item) => item.startsWith(`${CSRF_COOKIE_NAME}=`));
  return cookie ? decodeURIComponent(cookie.slice(CSRF_COOKIE_NAME.length + 1)) : '';
}

export function hasSessionHint() {
  return Boolean(getCsrfToken());
}

function isMutatingMethod(method) {
  return !['GET', 'HEAD', 'OPTIONS'].includes(String(method || 'GET').toUpperCase());
}

function isPublicAuthPath(path) {
  return ['/auth/login', '/auth/register', '/auth/forgot-password', '/auth/reset-password', '/auth/verify-email']
    .some((prefix) => path.startsWith(prefix));
}

function normalizeHeaders(options = {}) {
  const headers = authHeaders(options.headers || {});
  if (!(options.body instanceof FormData) && !headers['Content-Type'] && !headers['content-type']) {
    headers['Content-Type'] = 'application/json';
  }
  if (isMutatingMethod(options.method)) {
    const csrf = getCsrfToken();
    if (csrf) headers[CSRF_HEADER_NAME] = csrf;
  }
  return headers;
}

async function parsePayload(response) {
  return response.json().catch(() => ({}));
}

function errorMessage(response, payload) {
  if (response.status === 422 && isInvalidEmailPayload(payload)) return t('authErrors.invalidEmail');
  let message = payload.detail || payload.message || `HTTP ${response.status}`;
  if (Array.isArray(message)) {
    message = message.map((item) => item.msg || JSON.stringify(item)).join('; ');
  } else if (message && typeof message === 'object') {
    message = JSON.stringify(message);
  }
  if (response.status === 401 && String(message).toLowerCase().includes('invalid email')) {
    message = t('authErrors.invalidCredentials');
  } else if (response.status === 403 && String(message).toLowerCase().includes('account disabled')) {
    message = t('authErrors.accountDisabled');
  } else if (response.status === 403 && String(message).toLowerCase().includes('dismissed in yclients')) {
    message = t('authErrors.accountDismissed');
  } else if ([502, 503, 504].includes(response.status)) {
    message = t('authErrors.temporaryUnavailable');
  } else if (
    (response.status === 404 && String(message).toLowerCase() === 'not found')
    || (response.status === 405 && String(message).toLowerCase() === 'method not allowed')
  ) {
    // The bare FastAPI/proxy phrases: a route the deployment does not serve, not a business answer.
    message = t('authErrors.serviceUnavailable');
  }
  return String(message);
}

export function isTransientAuthError(error) {
  return [502, 503, 504].includes(Number(error?.status));
}

export function isAuthFailure(error) {
  return [401, 403].includes(Number(error?.status));
}

export function requiresLogin(error) {
  // A definitive 401/403, or no session hint at all, means we are unauthenticated
  // and must go to login. Any other error (5xx, network, timeout) while a session
  // hint is present is not an auth verdict and must not trigger a logout.
  return isAuthFailure(error) || !hasSessionHint();
}

export function shouldRetryStartup(error, attempt, maxAttempts) {
  // Retry anything that is not a definitive auth failure / lost session, while the
  // budget remains; login-required errors and an exhausted budget stop the loop.
  return !requiresLogin(error) && attempt < maxAttempts;
}

const STARTUP_MAX_ATTEMPTS = 3;
const STARTUP_BACKOFF_MS = 800;

export async function acquireStartupSession(load, {
  maxAttempts = STARTUP_MAX_ATTEMPTS,
  backoffMs = STARTUP_BACKOFF_MS,
  waitFn = wait,
} = {}) {
  for (let attempt = 1; ; attempt += 1) {
    try {
      return await load();
    } catch (error) {
      if (!shouldRetryStartup(error, attempt, maxAttempts)) throw error;
      await waitFn(backoffMs * attempt);
    }
  }
}

export function wait(ms) {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

// One more try after a 502/503/504 only; any other answer, a wrong password included, is final: repeating it
// would only count against the login rate limit.
export async function loginWithRetry(email, password, { fetcher = authFetch, pause = wait } = {}) {
  let lastError;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      return await fetcher('/auth/login', {
        method: 'POST',
        body: JSON.stringify({ email, password }),
      });
    } catch (error) {
      lastError = error;
      if (!isTransientAuthError(error) || attempt === 1) break;
      await pause(450);
    }
  }
  throw lastError;
}

export async function revalidateSessionIdentity({ force = false } = {}) {
  if (sessionTransitionStarted || isPublicAuthPage()) return false;
  if (!hasSessionHint()) {
    if (activeSessionUser) void endDeadSession();
    return false;
  }
  if (!force && Date.now() - lastSessionProbeAt < SESSION_PROBE_INTERVAL_MS) return true;
  if (sessionProbeInFlight) return sessionProbeInFlight;

  sessionProbeInFlight = authFetch('/auth/me', { __skipReauth: true })
    .then(() => true)
    .catch(async (error) => {
      if (error?.name === 'SessionTransitionError') return false;
      if (isAuthFailure(error)) await endDeadSession();
      return false;
    })
    .finally(() => {
      sessionProbeInFlight = null;
    });
  return sessionProbeInFlight;
}

// The session is gone. Wiping the page would also wipe whatever the user has typed and not saved yet,
// so while there is such input the password dialog goes first; the page is left only when there is
// nothing to lose or the user declines to sign in again.
async function endDeadSession() {
  // The page is already leaving (idle logout, another tab's logout): a password dialog over a blank page would
  // only flash before the redirect.
  if (sessionTransitionStarted) return;
  if (!hasUnsavedWork()) {
    beginSessionTransition('login');
    return;
  }
  try {
    await promptReauth({ keepsWork: true });
  } catch (error) {
    if (error?.name === 'SessionTransitionError') return;
    beginSessionTransition('login');
  }
}

async function refreshSession() {
  if (!refreshInFlight) {
    refreshInFlight = fetch(resolveApiPath('/auth/refresh'), {
      method: 'POST',
      credentials: 'include',
      headers: normalizeHeaders({ method: 'POST' }),
    }).finally(() => {
      refreshInFlight = null;
    });
  }
  const response = await refreshInFlight;
  if (!response.ok) {
    const error = new Error(
      [401, 403].includes(response.status)
        ? t('authErrors.authenticationRequired')
        : errorMessage(response, await parsePayload(response)),
    );
    error.status = response.status;
    throw error;
  }
  const payload = await parsePayload(response);
  rememberSessionPayload('/auth/refresh', payload);
  return payload;
}

function ensureReauthModal() {
  let modal = document.getElementById('reauth-modal');
  if (modal) return modal;

  modal = document.createElement('div');
  modal.id = 'reauth-modal';
  modal.className = 'reauth-modal';
  modal.hidden = true;
  modal.innerHTML = `
    <form class="reauth-modal__dialog" id="reauth-form">
      <h2>${t('reauth.title')}</h2>
      <p>${t('reauth.text')}</p>
      <p class="reauth-modal__note" id="reauth-note" hidden>${t('reauth.keepsWork')}</p>
      <div class="reauth-modal__error" id="reauth-error" hidden></div>
      <label>Email<input type="email" id="reauth-email" autocomplete="username" readonly /></label>
      <label>${t('common.password')}
        <span class="reauth-modal__password">
          <input type="password" id="reauth-password" autocomplete="current-password" required />
          <button type="button" id="reauth-toggle-password">${t('common.showPassword')}</button>
        </span>
      </label>
      <div class="reauth-modal__actions">
        <button type="button" id="reauth-cancel">${t('common.cancel')}</button>
        <button type="submit" id="reauth-submit">${t('login.submit')}</button>
      </div>
    </form>
  `;
  document.body.appendChild(modal);
  return modal;
}

export async function promptReauth({ keepsWork = false } = {}) {
  if (typeof document === 'undefined') {
    throw new Error(t('authErrors.authenticationRequired'));
  }
  if (reauthInFlight) return reauthInFlight;

  reauthInFlight = new Promise((resolve, reject) => {
    const modal = ensureReauthModal();
    const form = modal.querySelector('#reauth-form');
    const emailInput = modal.querySelector('#reauth-email');
    const passwordInput = modal.querySelector('#reauth-password');
    const errorEl = modal.querySelector('#reauth-error');
    const submitBtn = modal.querySelector('#reauth-submit');
    const cancelBtn = modal.querySelector('#reauth-cancel');
    const togglePasswordBtn = modal.querySelector('#reauth-toggle-password');
    const noteEl = modal.querySelector('#reauth-note');
    const email = cachedUserEmail();

    noteEl.hidden = !keepsWork;
    emailInput.value = email;
    emailInput.readOnly = Boolean(email);
    passwordInput.value = '';
    passwordInput.type = 'password';
    togglePasswordBtn.textContent = t('common.showPassword');
    cancelBtn.textContent = t('common.cancel');
    submitBtn.textContent = t('login.submit');
    errorEl.hidden = true;
    modal.hidden = false;
    passwordInput.focus();

    // One outcome per dialog: a peer tab can dismiss it while a password submit is still in flight, and the late
    // answer must not tear down (or hide) a dialog opened since.
    let settled = false;
    const settle = (outcome) => {
      if (settled) return;
      settled = true;
      dismissReauthFromPeer = null;
      form.removeEventListener('submit', onSubmit);
      cancelBtn.removeEventListener('click', onCancel);
      togglePasswordBtn.removeEventListener('click', onTogglePassword);
      modal.hidden = true;
      submitBtn.disabled = false;
      reauthInFlight = null;
      outcome();
    };

    const onCancel = () => settle(() => reject(new Error(t('authErrors.authenticationRequired'))));

    const onTogglePassword = () => togglePasswordVisibility(passwordInput, togglePasswordBtn);

    const onSubmit = async (event) => {
      event.preventDefault();
      errorEl.hidden = true;
      submitBtn.disabled = true;
      try {
        const response = await fetch(resolveApiPath('/auth/login'), {
          method: 'POST',
          credentials: 'include',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            email: emailInput.value.trim(),
            password: passwordInput.value,
          }),
        });
        const payload = await parsePayload(response);
        if (!response.ok) {
          const nextError = new Error(errorMessage(response, payload));
          nextError.status = response.status;
          throw nextError;
        }
        if (settled) return;
        rememberSessionPayload('/auth/login', payload);
        settle(() => resolve(payload));
      } catch (error) {
        if (settled) return;
        if (error?.name === 'SessionTransitionError') {
          settle(() => reject(error));
          return;
        }
        errorEl.textContent = error.message;
        errorEl.hidden = false;
        submitBtn.disabled = false;
        passwordInput.focus();
      }
    };

    // Another tab signed the same user in: the shared cookies are valid again, no password is needed here.
    dismissReauthFromPeer = () => settle(() => resolve(null));
    form.addEventListener('submit', onSubmit);
    cancelBtn.addEventListener('click', onCancel);
    togglePasswordBtn.addEventListener('click', onTogglePassword);
  });

  return reauthInFlight;
}

async function doFetch(path, options = {}) {
  const { __retried, __skipReauth, ...fetchOptions } = options;
  return fetch(resolveApiPath(path), {
    ...fetchOptions,
    credentials: 'include',
    headers: normalizeHeaders(options),
  });
}

async function withRefreshLock(callback) {
  const locks = typeof navigator === 'undefined' ? null : navigator.locks;
  if (typeof locks?.request !== 'function') {
    return callback({ coordinated: false, waitedForAnotherPage: false });
  }

  let acquiredImmediately = false;
  let callbackStarted = false;
  let immediateResult;
  try {
    await locks.request(REFRESH_LOCK_NAME, { mode: 'exclusive', ifAvailable: true }, async (lock) => {
      if (!lock) return;
      acquiredImmediately = true;
      callbackStarted = true;
      immediateResult = await callback({ coordinated: true, waitedForAnotherPage: false });
    });
  } catch (error) {
    if (callbackStarted) throw error;
    return callback({ coordinated: false, waitedForAnotherPage: false });
  }
  if (acquiredImmediately) return immediateResult;

  callbackStarted = false;
  try {
    return await locks.request(REFRESH_LOCK_NAME, { mode: 'exclusive' }, () => {
      callbackStarted = true;
      return callback({ coordinated: true, waitedForAnotherPage: true });
    });
  } catch (error) {
    if (callbackStarted) throw error;
    return callback({ coordinated: false, waitedForAnotherPage: false });
  }
}

export async function requestWithReauth(path, options = {}, requestFn = doFetch, reauthFn = promptReauth) {
  let response = await requestFn(path, options);
  if (response.status === 401 && !options.__retried && !path.startsWith('/auth/refresh') && !isPublicAuthPath(path)) {
    const lockResult = await withRefreshLock(async ({ coordinated, waitedForAnotherPage }) => {
      let unauthorizedResponse = response;
      const refreshVersionBeforeAttempt = peerRefreshVersion;
      if (waitedForAnotherPage) {
        const peerRetry = await requestFn(path, { ...options, __retried: true });
        if (peerRetry.status !== 401) return peerRetry;
        unauthorizedResponse = peerRetry;
      }
      try {
        await refreshSession();
      } catch (error) {
        if (error?.name === 'SessionTransitionError') throw error;
        // Only a 401/403 from the refresh itself says the session is dead; a 5xx or a network
        // failure says nothing about it and must not pop the password modal or log the user out.
        if (!isAuthFailure(error)) throw error;
        if (!coordinated) {
          const peerRetry = await requestFn(path, { ...options, __retried: true });
          if (peerRetry.status !== 401) return peerRetry;
          unauthorizedResponse = peerRetry;
          await waitForPeerRefresh(refreshVersionBeforeAttempt);
          const settledPeerRetry = await requestFn(path, { ...options, __retried: true });
          if (settledPeerRetry.status !== 401) return settledPeerRetry;
          unauthorizedResponse = settledPeerRetry;
        }
        if (options.__skipReauth) return unauthorizedResponse;
        return { response: unauthorizedResponse, type: REAUTH_REQUIRED };
      }
      return requestFn(path, { ...options, __retried: true });
    });
    if (lockResult?.type === REAUTH_REQUIRED) {
      await reauthFn();
      response = await requestFn(path, { ...options, __retried: true });
    } else {
      response = lockResult;
    }
  }
  return response;
}

// A rejected fetch (server down, no network, blocked request) says only «Failed to fetch» in the browser's words. The
// caller gets a translated message instead; the browser's own text stays in `details`, which the error banners show.
// Errors that carry a verdict of their own (an aborted request, a session transition) pass through untouched.
function failureWithDetails(error, path, options) {
  if (error?.name === 'AbortError' || error?.name === 'SessionTransitionError') return error;
  const details = buildErrorDetails({
    method: options.method,
    path,
    status: error?.status,
    browserMessage: error instanceof TypeError ? error.message : '',
  });
  if (error instanceof TypeError) {
    const networkError = new Error(t('authErrors.network'), { cause: error });
    networkError.code = 'network';
    networkError.details = details;
    return networkError;
  }
  if (error instanceof Error && !error.details) error.details = details;
  return error;
}

export async function authFetch(path, options = {}) {
  let response;
  try {
    response = await requestWithReauth(path, options, doFetch);
  } catch (error) {
    throw failureWithDetails(error, path, options);
  }
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(errorMessage(response, payload));
    error.status = response.status;
    error.details = buildErrorDetails({ method: options.method, path, status: response.status, payload });
    throw error;
  }
  const requestPath = normalizedPath(path);
  rememberSessionPayload(path, payload, {
    allowIdentityChange: requestPath === '/auth/demo-login' || (requestPath === '/auth/login' && isLoginPage()),
  });
  return payload;
}

export function requireAuthRedirect(loginPath = '/login.html') {
  if (!hasSessionHint()) {
    redirectToLogin(loginPath);
    return false;
  }
  return true;
}

export async function logout(loginPath = '/login.html') {
  try {
    await fetch(resolveApiPath('/auth/logout'), {
      method: 'POST',
      credentials: 'include',
      headers: normalizeHeaders({ method: 'POST' }),
    });
  } catch {
    /* local cleanup and redirect still happen */
  }
  clearLocalSession();
  window.location.href = loginPath;
}

export async function loadCurrentUser() {
  return authFetch('/auth/me');
}

export async function loadCurrentUserQuietly() {
  return authFetch('/auth/me', { __skipReauth: true });
}

export async function ensureOnboardingComplete(user, onboardingPath = '/onboarding.html') {
  if (!user || user.role !== 'owner') return true;
  try {
    const response = await authFetch('/onboarding/state');
    if (response?.data?.step && response.data.step !== 'done') {
      if (!window.location.pathname.endsWith('onboarding.html')) {
        window.location.href = onboardingPath;
        return false;
      }
    }
    return true;
  } catch (error) {
    console.warn('onboarding state check failed', error);
    return true;
  }
}
