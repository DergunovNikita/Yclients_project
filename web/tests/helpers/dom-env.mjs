// A real DOM (happy-dom) loaded with the dashboard's own index.html, plus a scripted conversation for the editors
// that main.js hands a `host`: every request is answered by the test ("METHOD /path"), can be held and released,
// and every host call is logged. The guard, the draft controller and the view-request scope are the real ones.
import { readFileSync } from 'node:fs';
import { Window } from 'happy-dom';

import { createDraftController } from '../../src/editorDrafts.js';
import { createLatestRequestScope } from '../../src/dashboardRequestState.js';
import { createUnsavedChangesGuard } from '../../src/unsavedChanges.js';

const INDEX_HTML = readFileSync(new URL('../../index.html', import.meta.url), 'utf8');

// `els` keys of main.js -> the ids of index.html they stand for.
export const PLAN_SETTINGS_IDS = {
  planSettingsView: 'plan-settings-view',
  planSettingsMonth: 'plan-settings-month',
  planSettingsLoad: 'plan-settings-load',
  planSettingsCopy: 'plan-settings-copy',
  planSettingsReset: 'plan-settings-reset',
  planSettingsSave: 'plan-settings-save',
  planSettingsDirty: 'plan-settings-dirty',
  planSettingsSaved: 'plan-settings-saved',
  planSettingsBranchMeta: 'plan-settings-branch-meta',
  planSettingsStaffMeta: 'plan-settings-staff-meta',
  planSettingsBranches: 'plan-settings-branches',
  planSettingsStaff: 'plan-settings-staff',
};

export const SERVICES_IDS = {
  serviceFilterBranch: 'service-filter-branch',
  serviceFilterCategory: 'service-filter-category',
  serviceFilterQuery: 'service-filter-query',
  serviceFilterGroup: 'service-filter-group',
  serviceUnreviewedNotice: 'service-unreviewed-notice',
  serviceUnreviewedText: 'service-unreviewed-text',
  serviceUnreviewedShow: 'service-unreviewed-show',
  kpiGroupsMeta: 'kpi-groups-meta',
  kpiGroupsError: 'kpi-groups-error',
  kpiGroupsTable: 'kpi-groups-table',
  kpiGroupsDirty: 'kpi-groups-dirty',
  kpiGroupsReset: 'kpi-groups-reset',
  kpiGroupsSave: 'kpi-groups-save',
  kpiGroupAddForm: 'kpi-group-add-form',
  kpiGroupAddTitle: 'kpi-group-add-title',
  kpiGroupAddExtra: 'kpi-group-add-extra',
  kpiGroupAddSubmit: 'kpi-group-add-submit',
  serviceFilterLoad: 'service-filter-load',
  serviceCatalogMeta: 'service-catalog-meta',
  serviceCatalogTable: 'service-catalog-table',
  serviceManagementDirty: 'service-management-dirty',
  serviceManagementReset: 'service-management-reset',
  serviceManagementSave: 'service-management-save',
};

const PAGES = { 'index.html': INDEX_HTML };

const GLOBALS = ['window', 'document', 'localStorage', 'sessionStorage'];

/** A fresh page (index.html unless another page of web/ is named); its window, document and storages become the globals the modules read. */
export function createPage(htmlFile = 'index.html') {
  const window = new Window({
    settings: {
      disableJavaScriptEvaluation: true,
      disableJavaScriptFileLoading: true,
      disableCSSFileLoading: true,
      disableComputedStyleRendering: true,
    },
  });
  PAGES[htmlFile] ??= readFileSync(new URL(`../../${htmlFile}`, import.meta.url), 'utf8');
  window.document.write(PAGES[htmlFile]);
  globalThis.window = window;
  globalThis.document = window.document;
  globalThis.localStorage = window.localStorage;
  globalThis.sessionStorage = window.sessionStorage;
  return window;
}

export function closePage(window) {
  GLOBALS.forEach((name) => { delete globalThis[name]; });
  return window.happyDOM.close();
}

export function elementsById(document, ids) {
  return Object.fromEntries(Object.entries(ids).map(([key, id]) => {
    const element = document.getElementById(id);
    if (!element) throw new Error(`index.html has no #${id}`);
    return [key, element];
  }));
}

/** What the user does: types into an input and lets the page hear it. */
export function typeInto(window, input, value) {
  input.value = value;
  input.dispatchEvent(new window.Event('input', { bubbles: true }));
}

export const ok = (value) => ({ ok: structuredClone(value) });
export const fail = (message, status) => ({ error: { message, status } });
export const tick = () => new Promise((resolve) => { setImmediate(resolve); });

/**
 * @param options.identity       what the draft controller keys by
 * @param options.hostOverrides  members replaced before the editor is built (it reads them once, at construction)
 * Wire the editor afterwards with `env.attach(editor)`: the guard asks it, as main.js's registry does.
 */
export function createEnv({ identity = { userId: 1, accountId: 1 }, hostOverrides = {} } = {}) {
  const window = createPage();
  const log = [];
  const scripts = new Map();
  const deferred = new Map();
  const scopes = new Map();
  const timers = [];
  const env = {
    window, log, confirmAnswer: true, editor: null, requestCount: 0, floatingCalls: 0,
  };

  function respond(key) {
    const queue = scripts.get(key);
    if (!queue?.length) throw new Error(`no scripted response for ${key}`);
    const next = queue.shift();
    if (next.hold) return new Promise((resolve, reject) => deferred.set(key, [...(deferred.get(key) || []), { resolve, reject }]));
    if (next.error) throw Object.assign(new Error(next.error.message), { status: next.error.status });
    return Promise.resolve(next.ok);
  }

  env.script = (key, ...responses) => scripts.set(key, [...(scripts.get(key) || []), ...responses]);
  env.hold = { hold: true };
  env.release = (key, response) => {
    const pending = deferred.get(key).shift();
    if (response.error) pending.reject(Object.assign(new Error(response.error.message), { status: response.error.status }));
    else pending.resolve(response.ok);
  };
  env.calls = (name) => log.filter((entry) => entry[0] === name);
  env.posted = (path) => log.filter((entry) => entry[0] === 'postJson' && entry[1] === path).map((entry) => entry[2]);
  env.patched = (path) => log.filter((entry) => entry[0] === 'patchJson' && entry[1] === path).map((entry) => entry[2]);
  env.requests = () => log.filter((entry) => entry[0].endsWith('Json')).map((entry) => `${entry[0]} ${entry[1]}`);

  const plain = (value) => JSON.parse(JSON.stringify(value ?? null));
  const request = (method) => async (path, bodyOrParams) => {
    log.push([`${method === 'GET' ? 'fetchJson' : `${method.toLowerCase()}Json`}`, path, plain(bodyOrParams)]);
    return respond(`${method} ${path}`);
  };

  env.drafts = createDraftController({
    identity: () => identity,
    storage: window.sessionStorage,
    setTimer: (fn) => { timers.push(fn); return timers.length - 1; },
    clearTimer: (id) => { timers[id] = null; },
    doc: window.document,
  });
  env.runDraftTimers = () => timers.splice(0).forEach((fn) => fn?.());

  env.guard = createUnsavedChangesGuard({
    isDirty: () => Boolean(env.editor?.dirty),
    isBlocked: () => Boolean(env.editor?.saving),
    confirmLeave: async () => {
      log.push(['confirmLeave']);
      return env.confirmAnswer;
    },
    onDiscard: () => env.editor.discard(),
  });
  env.attach = (editor) => { env.editor = editor; return editor; };

  env.host = {
    drafts: env.drafts,
    guard: env.guard,
    fetchJson: request('GET'),
    postJson: request('POST'),
    patchJson: request('PATCH'),
    beginViewRequest: (view) => {
      if (!scopes.has(view)) scopes.set(view, createLatestRequestScope());
      const started = scopes.get(view).start();
      env.requestCount += 1;
      log.push(['beginViewRequest', view]);
      return { ...started, finish: () => { log.push(['requestFinish', view]); started.finish(); } };
    },
    clearError: () => log.push(['clearError']),
    showError: (message, options = {}) => log.push(['showError', message, { retry: Boolean(options.retry) }]),
    loadSyncStatus: async () => { log.push(['loadSyncStatus']); },
    markViewLoaded: (view) => log.push(['markViewLoaded', view]),
    isSupersededRequest: (error) => error?.apiStatus === 'superseded',
    updateFloatingEditorSave: () => { env.floatingCalls += 1; },
    currentMonthValue: () => '2026-12',
    fillBranchSelect: () => {},
    currentUser: () => null,
    branchOptions: () => [],
    ...hostOverrides,
  };
  env.close = () => closePage(window);
  return env;
}
