import { idListParam, selectedValues } from './multiSelect.js';
import { levelRequestParam } from './staffLevels.js';

function payloadErrorMessage(payload, fallback) {
  const detail = payload?.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  if (typeof payload?.message === 'string') return payload.message;
  return fallback;
}

// The bare phrases FastAPI and the site's nginx answer for a route the deployment does not serve:
// English text that says nothing to the user, so the localized fallback is shown instead.
const BARE_ROUTING_MESSAGES = new Set(['not found', 'method not allowed']);

export function responseError(response, payload, fallback) {
  const message = payloadErrorMessage(payload, fallback);
  const isRoutingPhrase = [404, 405].includes(response.status) && BARE_ROUTING_MESSAGES.has(String(message).toLowerCase());
  const error = new Error(isRoutingPhrase ? fallback : message);
  error.status = response.status;
  error.code = payload?.detail?.code || payload?.code || null;
  error.retryable = Boolean(payload?.detail?.retryable ?? payload?.retryable ?? response.status >= 500);
  return error;
}

/** The rebuilt list may start a data load only if nothing newer took over, the branches are unchanged and the view is still shown. */
export function staffRefreshAllowsDataLoad(status, expectedBranch, currentBranch, viewIsActive = true) {
  return status !== 'superseded' && String(expectedBranch) === String(currentBranch) && viewIsActive;
}

/**
 * Scope part of the `/dashboard/bundle` and plan/fact queries: the chosen branches, people and levels of a filter
 * (`{ branch, staff, level }` selects). Empty selections are left out by the request; one id is a list of one.
 */
export function scopeParams(filter) {
  return {
    company_ids: idListParam(selectedValues(filter.branch)),
    staff_ids: idListParam(selectedValues(filter.staff)),
    staff_position_ids: levelRequestParam(filter),
  };
}

export function createLatestRequestScope() {
  let current = null;
  let sequence = 0;
  return {
    start() {
      current?.controller.abort();
      const request = { id: ++sequence, controller: new AbortController() };
      current = request;
      return {
        signal: request.controller.signal,
        isCurrent: () => current?.id === request.id,
        // Aborting leaves no request current, so "not current" alone cannot tell a cancelled request from a replaced one.
        hasSuccessor: () => sequence > request.id,
        finish: () => {
          if (current?.id === request.id) current = null;
        },
      };
    },
    abort() {
      current?.controller.abort();
      current = null;
    },
  };
}

export function createTimedAbortContext(externalSignal, {
  slowState,
  onSlow,
  retry,
  timeoutMs,
  slowMs,
  timeoutError,
  supersededError,
  setTimer = globalThis.setTimeout,
  clearTimer = globalThis.clearTimeout,
}) {
  const controller = new AbortController();
  let timedOut = false;
  let superseded = Boolean(externalSignal?.aborted);
  const abortFromExternal = () => {
    superseded = true;
    controller.abort();
  };
  externalSignal?.addEventListener('abort', abortFromExternal, { once: true });
  if (superseded) controller.abort();
  const slowTimer = slowState ? setTimer(() => onSlow?.({ state: 'slow', retry }), slowMs) : null;
  const startTimeout = () => setTimer(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  let timeoutTimer = startTimeout();
  return {
    signal: controller.signal,
    abortError() {
      return timedOut ? timeoutError() : (superseded ? supersededError() : null);
    },
    // Time spent waiting for the user (the password dialog) is not the server's slowness: the
    // timeout stops there and the retried request starts with a full one.
    pauseTimeout() {
      if (timeoutTimer === null) return;
      clearTimer(timeoutTimer);
      timeoutTimer = null;
    },
    resumeTimeout() {
      if (timeoutTimer !== null || timedOut || controller.signal.aborted) return;
      timeoutTimer = startTimeout();
    },
    cleanup() {
      if (slowTimer !== null) clearTimer(slowTimer);
      if (timeoutTimer !== null) clearTimer(timeoutTimer);
      timeoutTimer = null;
      externalSignal?.removeEventListener('abort', abortFromExternal);
    },
  };
}
