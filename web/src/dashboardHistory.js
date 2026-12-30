// The dashboard's own session history: every view switch is a history entry tagged with a position counter, so Back,
// Forward and an edited address-bar fragment can be told apart from the page's own navigation and held back by the
// unsaved-changes guard. main.js owns the page; this module owns the counter and the two window listeners and reaches
// the page only through `host`.
import { historyNavigationDecision } from './unsavedChanges.js';
import { viewFromLocation } from './viewAccess.js';

const HISTORY_POSITION_KEY = 'dashboardPosition';

export function dashboardPath(view) {
  const paths = {
    overview: '/#overview',
    plan: '/#plan-fact',
    clients: '/#clients',
    planSettings: '/#plan-settings',
    serviceManagement: '/#services',
    reviewFacts: '/#review-facts',
    opzFacts: '/#opz-facts',
    yandexPayFacts: '/#yandex-pay-daily',
    yandexPayMonthly: '/#yandex-pay-monthly',
    reports: '/reports',
  };
  return paths[view] || paths.overview;
}

/**
 * @param host  the page services: runNavigation (the guarded navigation), protectedSavePending, hasProtectedDirtyChanges,
 *              activeView (a function: the page reassigns it), accessCtx, setActiveView, ensureStaffForView, loadCurrentView
 */
export function createDashboardHistory({ host }) {
  const {
    runNavigation,
    protectedSavePending,
    hasProtectedDirtyChanges,
    activeView,
    accessCtx,
    setActiveView,
    ensureStaffForView,
    loadCurrentView,
  } = host;

  let historyPosition = 0;
  let currentHistoryUrl = window.location.href;
  let suppressedHistoryTraversal = null;
  let handlingHistoryNavigation = false;
  let historyCorrectionPromise = null;

  function replaceDashboardHistory(state, url = window.location.href) {
    history.replaceState({
      ...(history.state || {}),
      ...state,
      [HISTORY_POSITION_KEY]: historyPosition,
    }, '', url);
    currentHistoryUrl = new URL(url, window.location.href).href;
  }

  function pushDashboardHistory(state, url) {
    historyPosition += 1;
    history.pushState({ ...state, [HISTORY_POSITION_KEY]: historyPosition }, '', url);
    currentHistoryUrl = new URL(url, window.location.href).href;
  }

  function restoreHistoryPosition(delta) {
    if (!delta) return Promise.resolve();
    return new Promise((resolve) => {
      suppressedHistoryTraversal = {
        expectedPosition: historyPosition,
        resolve,
      };
      history.go(delta);
    });
  }

  function navigationNeedsGuard() {
    return protectedSavePending()
      || hasProtectedDirtyChanges();
  }

  // The page was opened on an entry that may already carry a position (a reload keeps `history.state`): continue from it.
  function initPosition() {
    const existingPosition = Number(history.state?.[HISTORY_POSITION_KEY]);
    historyPosition = Number.isFinite(existingPosition) ? existingPosition : 0;
    replaceDashboardHistory({ view: activeView() });
  }

  function bind() {
    window.addEventListener('popstate', async (event) => {
      const targetPosition = Number(event.state?.[HISTORY_POSITION_KEY]);
      const needsGuard = navigationNeedsGuard();
      const decision = historyNavigationDecision({
        targetPosition,
        currentPosition: historyPosition,
        restorationPosition: suppressedHistoryTraversal?.expectedPosition ?? null,
        handlingNavigation: handlingHistoryNavigation,
        needsGuard,
      });

      if (decision.type === 'completeRestoration') {
        historyPosition = decision.position;
        const { resolve } = suppressedHistoryTraversal;
        suppressedHistoryTraversal = null;
        resolve();
        return;
      }

      if (decision.type === 'restore') {
        if (!decision.delta) return;
        if (suppressedHistoryTraversal) {
          history.go(decision.delta);
          return;
        }
        const correction = restoreHistoryPosition(decision.delta);
        historyCorrectionPromise = correction;
        try {
          await correction;
        } finally {
          if (historyCorrectionPromise === correction) historyCorrectionPromise = null;
        }
        return;
      }

      if (decision.type === 'guard') {
        handlingHistoryNavigation = true;
        try {
          await restoreHistoryPosition(decision.delta);
          await runNavigation(async () => {
            if (historyCorrectionPromise) await historyCorrectionPromise;
            history.go(-decision.delta);
          });
        } finally {
          handlingHistoryNavigation = false;
        }
        return;
      }

      if (decision.type === 'guardUnknown') {
        const targetUrl = window.location.href;
        const nextView = viewFromLocation(window.location, accessCtx());
        replaceDashboardHistory({ view: activeView() }, currentHistoryUrl);
        handlingHistoryNavigation = true;
        try {
          await runNavigation(async () => {
            pushDashboardHistory({ view: nextView }, targetUrl);
            setActiveView(nextView);
            await ensureStaffForView(nextView);
            await loadCurrentView();
          });
        } finally {
          handlingHistoryNavigation = false;
        }
        return;
      }

      if (decision.position !== null) historyPosition = decision.position;
      currentHistoryUrl = window.location.href;
      const nextView = viewFromLocation(window.location, accessCtx());
      if (nextView === activeView() && nextView !== 'reports') return;
      setActiveView(nextView);
      await ensureStaffForView(nextView);
      await loadCurrentView();
    });
    window.addEventListener('hashchange', async (event) => {
      const taggedPosition = Number(history.state?.[HISTORY_POSITION_KEY]);
      if (Number.isFinite(taggedPosition)) return;

      const nextView = viewFromLocation(window.location, accessCtx());
      const targetPosition = historyPosition + 1;
      history.replaceState({
        ...(history.state || {}),
        view: nextView,
        [HISTORY_POSITION_KEY]: targetPosition,
      }, '', event.newURL);

      const needsGuard = navigationNeedsGuard();
      if (!needsGuard) {
        historyPosition = targetPosition;
        currentHistoryUrl = event.newURL;
        setActiveView(nextView);
        await ensureStaffForView(nextView);
        await loadCurrentView();
        return;
      }

      handlingHistoryNavigation = true;
      try {
        await restoreHistoryPosition(-1);
        await runNavigation(async () => {
          history.go(1);
        });
      } finally {
        handlingHistoryNavigation = false;
      }
    });
  }

  return { initPosition, pushDashboardHistory, replaceDashboardHistory, bind };
}
