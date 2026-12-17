// Browser history on the dashboard over the real page: Back/Forward (popstate) and the address-bar fragment
// (hashchange), with and without unsaved edits. happy-dom's own history is not a browser's, so the page runs over the
// session-history model in helpers/history-model.mjs (what it does and does not simulate is written there).
// One file = one page (ES modules evaluate once), tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { installHistoryModel } = await import('./helpers/history-model.mjs');
const { FULL } = await import('./fixtures/overview-summaries.mjs');

const OWNER = {
  id: 1,
  email: 'owner@example.test',
  full_name: 'Owner',
  role: 'owner',
  portal_account_id: 1,
  company_ids: [7],
  permissions: ['plan.settings', 'services.manage', 'kpi_groups.manage'],
};
const START_POSITION = 5;

const group = (id, title) => ({
  id, title, counts_as_extra: false, is_active: true, sort_order: id, service_count: 0, portal_account_id: 1,
});
const PLAN = {
  month: '2026-12',
  groups: [],
  last_saved_at: null,
  branches: [{
    company_id: 7, company_title: 'Alpha', cosmo_pct: 10, opz_pct: 20, cosmo_price: 300, group_pcts: {},
  }],
  staff: [{ company_id: 7, staff_id: 11, staff_name: 'Ann', staff_category: 'barber', clients: 40, avg_check_total: 3000 }],
};

const REPORT = { id: 'r1', group: 'finance', title: 'Report one', description: 'Something', roles: [], themes: [] };

let saveGate = null;
const routes = {
  'GET /auth/me': () => ({ data: OWNER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/staff': () => ({
    data: [{ id: 11, name: 'Ann', category: 'barber', company_id: 7, company_title: 'Alpha' }],
  }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  'GET /dashboard/bundle': () => ({
    data: {
      summary: FULL,
      revenue_daily: [{ date: '2026-12-01', revenue: 1000, appointments: 3, opz_qty: 1, opz_pct: 33 }],
      top_services: [],
      extra_services: [],
    },
  }),
  'GET /dashboard/plan/settings': () => ({ data: PLAN }),
  'POST /dashboard/plan/settings': async () => {
    await saveGate;
    return { data: PLAN };
  },
  'GET /dashboard/services': () => ({
    data: {
      rows: [{ company_id: 7, service_id: 101, title: 'Cut', kpi_group_id: null, reviewed: true }],
      categories: ['Hair'],
      groups: [group(1, 'Cosmo')],
      unreviewed_count: 0,
    },
  }),
  'GET /dashboard/kpi-groups': () => ({ data: { groups: [group(1, 'Cosmo')] } }),
  'GET /dashboard/reports': () => ({ data: [REPORT] }),
  'GET /dashboard/reports/data': () => ({ data: { columns: [], rows: [] } }),
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;
let model;

const byId = (id) => doc.getElementById(id);
const isActive = (id) => byId(id).classList.contains('active');
const activeViews = () => ['overview', 'plan', 'plan-settings', 'service-management']
  .filter((name) => isActive(`${name}-view`));
const link = (view) => doc.querySelector(`[data-view-link="${view}"]`);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true, cancelable: true }));
const dialog = () => byId('unsaved-changes-dialog');
const floatingSaveShown = () => !byId('floating-editor-save').hidden;
const count = (key) => page.requestsTo(key).length;
const position = (entry) => entry.state?.dashboardPosition;
const hashOf = (entry) => new URL(entry.url).hash;
const planCell = () => doc.querySelector('input[data-plan-branch]');
const makeDirty = () => {
  planCell().value = String(Number(planCell().value || 0) + 1);
  fire(planCell(), 'input');
};
// Everything the page asked of the browser has been delivered, and the handlers' own microtasks have run.
const settled = async () => {
  for (let round = 0; round < 3; round += 1) {
    await until(() => model.idle, 'the pending history traversals to be delivered');
    await new Promise((resolve) => { setImmediate(resolve); });
  }
};
const openPlanTab = async () => {
  const before = count('GET /dashboard/plan/settings');
  click(link('planSettings'));
  await until(() => count('GET /dashboard/plan/settings') === before + 1 && planCell(), 'plan settings to load');
  await settled();
};
const answerDialog = async (answer) => {
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close(answer);
  await until(() => !dialog().open, 'the dialog to close');
  await settled();
};

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  doc = page.document;
  model = installHistoryModel(page, { state: { dashboardPosition: START_POSITION } });
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  await import('../src/main.js');
  const syncPlaceholder = byId('sync-state').textContent;
  await until(
    () => byId('revenue-meta').textContent !== '' && byId('sync-state').textContent !== syncPlaceholder,
    'init to draw the overview',
  );
  await settled();
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('the position counter of the entry the page was opened on survives init, and the entry is tagged with the view', () => {
  assert.equal(model.entries.length, 1);
  assert.equal(position(model.current), START_POSITION);
  assert.equal(model.current.state.view, 'overview');
});

test('each tab click pushes one entry that carries the next position, the view and its fragment URL', async () => {
  await openPlanTab();
  assert.equal(model.entries.length, 2);
  assert.equal(position(model.current), START_POSITION + 1);
  assert.equal(model.current.state.view, 'planSettings');
  assert.equal(hashOf(model.current), '#plan-settings');

  const before = count('GET /dashboard/services');
  click(link('serviceManagement'));
  await until(() => count('GET /dashboard/services') === before + 1, 'services to load');
  await settled();
  assert.equal(model.entries.length, 3);
  assert.equal(position(model.current), START_POSITION + 2);
  assert.equal(hashOf(model.current), '#services');
});

test('Back and Forward without edits open the view of the entry and load it', async () => {
  const plan = count('GET /dashboard/plan/settings');
  model.history.go(-1);
  await until(() => count('GET /dashboard/plan/settings') === plan + 1, 'plan settings to load after Back');
  await settled();
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(hashOf(model.current), '#plan-settings');

  const services = count('GET /dashboard/services');
  model.history.go(1);
  await until(() => count('GET /dashboard/services') === services + 1, 'services to load after Forward');
  await settled();
  assert.deepEqual(activeViews(), ['service-management']);
});

test('Back to the first entry reopens the overview and the counter follows: the next tab continues from that entry', async () => {
  const bundle = count('GET /dashboard/bundle');
  model.history.go(-2);
  await until(() => count('GET /dashboard/bundle') === bundle + 1, 'the overview to reload');
  await settled();
  assert.deepEqual(activeViews(), ['overview']);
  assert.equal(model.index, 0);

  await openPlanTab();
  assert.equal(model.entries.length, 2, 'the forward entries must be dropped by the new push');
  assert.equal(position(model.current), START_POSITION + 1, 'the counter must have followed the traversal');
});

test('Back with unsaved edits asks first; staying puts the URL, the view and the edit back', async () => {
  makeDirty();
  assert.equal(floatingSaveShown(), true);
  const bundle = count('GET /dashboard/bundle');
  model.history.go(-1);
  await until(() => dialog().open, 'the dialog to open on Back');
  assert.equal(model.index, 1, 'the page must have returned to its own entry before asking');
  assert.deepEqual(activeViews(), ['plan-settings']);
  await answerDialog('stay');
  assert.equal(model.index, 1);
  assert.equal(hashOf(model.current), '#plan-settings');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(floatingSaveShown(), true, 'the edit must be kept');
  assert.equal(count('GET /dashboard/bundle'), bundle);
});

test('Back with unsaved edits and "leave" drops the edits and opens the overview', async () => {
  const bundle = count('GET /dashboard/bundle');
  model.history.go(-1);
  await answerDialog('leave');
  await until(() => count('GET /dashboard/bundle') === bundle + 1, 'the overview to load');
  await settled();
  assert.deepEqual(activeViews(), ['overview']);
  assert.equal(model.index, 0);
  assert.equal(floatingSaveShown(), false);

  model.history.go(1);
  await until(() => planCell() !== null && activeViews()[0] === 'plan-settings', 'the plan tab to come back with Forward');
  await settled();
  assert.equal(floatingSaveShown(), false, 'the discarded edit must not come back');
});

test('Back while a save is in flight neither asks nor leaves: the page stays on its entry', async () => {
  makeDirty();
  let release;
  saveGate = new Promise((resolve) => { release = resolve; });
  click(byId('plan-settings-save'));
  await until(() => count('POST /dashboard/plan/settings') === 1, 'the save to be requested');
  const bundle = count('GET /dashboard/bundle');

  model.history.go(-1);
  await settled();
  assert.equal(dialog().open, false);
  assert.equal(model.index, 1);
  assert.equal(hashOf(model.current), '#plan-settings');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(count('GET /dashboard/bundle'), bundle);

  release();
  await until(() => !floatingSaveShown(), 'the save to finish');
  saveGate = null;
});

test('an address-bar change to another view without edits opens it, loads it and tags the new entry', async () => {
  const services = count('GET /dashboard/services');
  model.navigateHash('#services');
  await until(() => count('GET /dashboard/services') === services + 1, 'services to load');
  await settled();
  assert.deepEqual(activeViews(), ['service-management']);
  assert.equal(model.current.state.view, 'serviceManagement');
  assert.equal(position(model.current), position(model.entries[model.index - 1]) + 1);
});

test('a traversal between tagged fragment entries loads the view once, not once per popstate and hashchange', async () => {
  const plan = count('GET /dashboard/plan/settings');
  model.history.go(-1);
  await until(() => count('GET /dashboard/plan/settings') >= plan + 1, 'plan settings to load');
  await settled();
  assert.equal(count('GET /dashboard/plan/settings'), plan + 1);
  assert.deepEqual(activeViews(), ['plan-settings']);
});

test('an address-bar change with unsaved edits asks first; staying restores the URL, leaving opens the view', async () => {
  makeDirty();
  const services = count('GET /dashboard/services');
  model.navigateHash('#services');
  await until(() => dialog().open, 'the dialog to open on the fragment change');
  assert.equal(hashOf(model.current), '#plan-settings', 'the URL must be put back before asking');
  await answerDialog('stay');
  assert.equal(hashOf(model.current), '#plan-settings');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(floatingSaveShown(), true);
  assert.equal(count('GET /dashboard/services'), services);

  model.navigateHash('#services');
  await answerDialog('leave');
  await until(() => count('GET /dashboard/services') === services + 1, 'services to load');
  await settled();
  assert.deepEqual(activeViews(), ['service-management']);
  assert.equal(hashOf(model.current), '#services');
  assert.equal(floatingSaveShown(), false);
});

test('a link to a fragment that arrives as popstate without state asks first and puts the previous URL back on "stay"', async () => {
  await openPlanTab();
  makeDirty();
  const services = count('GET /dashboard/services');
  model.navigateHash('#services', { popstate: true });
  await until(() => dialog().open, 'the dialog to open for a popstate without state');
  await answerDialog('stay');
  assert.equal(hashOf(model.current), '#plan-settings');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(floatingSaveShown(), true);
  assert.equal(count('GET /dashboard/services'), services);

  model.navigateHash('#services', { popstate: true });
  await answerDialog('leave');
  await until(() => count('GET /dashboard/services') === services + 1, 'services to load');
  await settled();
  assert.deepEqual(activeViews(), ['service-management']);
  assert.equal(floatingSaveShown(), false);
});

test('a link to a fragment as popstate without state and without edits opens the view named by the URL', async () => {
  const bundle = count('GET /dashboard/bundle');
  model.navigateHash('#overview', { popstate: true });
  await until(() => count('GET /dashboard/bundle') > bundle, 'the overview to load');
  await settled();
  assert.deepEqual(activeViews(), ['overview']);
});

test('Back to an entry of the view already open does not reload it', async () => {
  await openPlanTab();
  await openPlanTab();
  const plan = count('GET /dashboard/plan/settings');
  model.history.go(-1);
  await settled();
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(count('GET /dashboard/plan/settings'), plan);
});

test('a report link and a report opened from the catalog each push an entry, so Back returns to the page the link was clicked on', async () => {
  await openPlanTab();
  const from = model.index;
  const reportLink = doc.createElement('a');
  reportLink.setAttribute('data-report-link', '');
  reportLink.setAttribute('href', '/reports');
  doc.body.appendChild(reportLink);
  click(reportLink);
  await until(() => model.current.state?.view === 'reports', 'the reports view to open');
  await settled();
  assert.equal(model.index, from + 1, 'a replace would have kept the entry the page was on');
  assert.equal(position(model.current), position(model.entries[from]) + 1);
  assert.equal(new URL(model.current.url).pathname, '/reports');
  assert.equal(hashOf(model.entries[from]), '#plan-settings');

  // Inside the reports view the controller owns the entries: opening a report from the catalog is one more push.
  click(doc.querySelector('[data-report-id="r1"]'));
  await until(() => model.current.state?.report === 'r1', 'the report to open');
  await settled();
  assert.equal(model.index, from + 2);
  assert.equal(position(model.current), position(model.entries[from]) + 2);

  model.history.go(-2);
  await until(() => activeViews()[0] === 'plan-settings', 'Back to the plan tab');
  await settled();
  assert.equal(model.index, from);
  reportLink.remove();
});

test('after Back, a refused address-bar change puts back the URL of the entry the page is on, not the one it left', async () => {
  await openPlanTab();
  const services = count('GET /dashboard/services');
  click(link('serviceManagement'));
  await until(() => count('GET /dashboard/services') === services + 1, 'services to load');
  await settled();
  const plan = count('GET /dashboard/plan/settings');
  model.history.go(-1);
  await until(() => count('GET /dashboard/plan/settings') === plan + 1 && planCell(), 'plan settings to load after Back');
  await settled();
  makeDirty();
  model.navigateHash('#overview', { popstate: true });
  await answerDialog('stay');
  await settled();
  assert.equal(hashOf(model.current), '#plan-settings');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(floatingSaveShown(), true);

  const bundle = count('GET /dashboard/bundle');
  model.navigateHash('#overview', { popstate: true });
  await answerDialog('leave');
  await until(() => count('GET /dashboard/bundle') === bundle + 1, 'the overview to load');
  await settled();
});

test('Back from a report to the catalog reloads the reports view: both entries are the reports view', async () => {
  const reportLink = doc.createElement('a');
  reportLink.setAttribute('data-report-link', '');
  reportLink.setAttribute('href', '/reports');
  doc.body.appendChild(reportLink);
  click(reportLink);
  await until(() => model.current.state?.view === 'reports', 'the reports view to open');
  await settled();
  const from = model.index;
  click(doc.querySelector('[data-report-id="r1"]'));
  await until(() => model.current.state?.report === 'r1', 'the report to open');
  await settled();
  const viewer = byId('reports-viewer');
  assert.equal(viewer.classList.contains('visible'), true);
  model.history.go(-1);
  await until(() => model.index === from, 'Back to the catalog entry');
  await settled();
  assert.equal(viewer.classList.contains('visible'), false, 'the catalog must replace the report on Back');

  model.history.go(-1);
  await until(() => activeViews()[0] !== undefined && model.current.state?.view !== 'reports', 'Back out of the reports');
  await settled();
  reportLink.remove();
});

test('a link to a view the person may not open replaces the entry with the overview instead of adding one', async () => {
  await openPlanTab();
  const entries = model.entries.length;
  const index = model.index;
  const bundle = count('GET /dashboard/bundle');
  click(link('opzFacts'));
  await until(() => count('GET /dashboard/bundle') === bundle + 1, 'the overview to load');
  await settled();
  assert.deepEqual(activeViews(), ['overview']);
  assert.equal(model.entries.length, entries, 'a push would have added an entry');
  assert.equal(model.index, index);
  assert.equal(model.current.state.view, 'overview');
  assert.equal(hashOf(model.current), '#overview');
});

test('after a fragment change was accepted, a refused one puts back that fragment, not an older one', async () => {
  model.navigateHash('#plan-settings');
  await until(() => planCell() && activeViews()[0] === 'plan-settings', 'plan settings to open from the address bar');
  await settled();
  makeDirty();
  model.navigateHash('#overview', { popstate: true });
  await answerDialog('stay');
  await settled();
  assert.equal(hashOf(model.current), '#plan-settings');
  assert.deepEqual(activeViews(), ['plan-settings']);

  const bundle = count('GET /dashboard/bundle');
  model.navigateHash('#overview', { popstate: true });
  await answerDialog('leave');
  await until(() => count('GET /dashboard/bundle') === bundle + 1, 'the overview to load');
  await settled();
});

test('no handler threw and every request was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
