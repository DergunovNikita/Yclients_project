// Loads the real dashboard script (src/main.js) over the real index.html with the network stubbed. The factories behind
// it have their own tests; this one is about the glue only main.js holds: module evaluation order, init, the
// `editorsByView` registry, the listener blocks and a view switch. One file = one page (ES modules evaluate once).
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { FULL } = await import('./fixtures/overview-summaries.mjs');

const OWNER = {
  id: 1,
  email: 'owner@example.test',
  full_name: 'Owner',
  role: 'owner',
  portal_account_id: 1,
  company_ids: [7],
  permissions: ['plan.settings', 'services.manage', 'kpi_groups.manage', 'clients.lists'],
};

const group = (id, title) => ({
  id, title, counts_as_extra: false, is_active: true, sort_order: id, service_count: 0, portal_account_id: 1,
});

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
      top_services: [{ service_id: 1, title: 'Cut', sold: 3, revenue: 900 }],
      extra_services: [],
    },
  }),
  'GET /dashboard/plan/settings': (query) => ({
    data: {
      month: query.month,
      groups: [],
      last_saved_at: null,
      branches: [{
        company_id: 7, company_title: 'Alpha', cosmo_pct: 10, opz_pct: 20, cosmo_price: 300, group_pcts: {},
      }],
      staff: [{ company_id: 7, staff_id: 11, staff_name: 'Ann', staff_category: 'barber', clients: 40, avg_check_total: 3000 }],
    },
  }),
  'GET /dashboard/services': () => ({
    data: {
      rows: [{ company_id: 7, service_id: 101, title: 'Cut', kpi_group_id: null, reviewed: true }],
      categories: ['Hair'],
      groups: [group(1, 'Cosmo'), group(2, 'Hair')],
      unreviewed_count: 0,
    },
  }),
  'GET /dashboard/kpi-groups': () => ({ data: { groups: [group(1, 'Cosmo'), group(2, 'Hair')] } }),
  'GET /dashboard/clients/statuses': () => ({
    data: {
      today: '2026-12-15', active_clients: 1, rules: {}, statuses: [{ code: 'regular', clients: 1, booked: 0, listed: true }],
      holdout: { enabled: false, started_on: null },
    },
  }),
  'PUT /dashboard/clients/holdout': () => ({ data: { holdout: { enabled: true, started_on: '2026-12-15' } } }),
  'GET /dashboard/clients/list': () => ({
    data: {
      status: 'regular', total: 1, rows: [{ client_id: 1, name: 'Anton Client', phone: '+79160000001', visits: 4 }],
    },
  }),
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;

const byId = (id) => doc.getElementById(id);
const isActive = (id) => byId(id).classList.contains('active');
const activeViews = () => ['overview', 'plan', 'plan-settings', 'service-management']
  .filter((name) => isActive(`${name}-view`));
const errorShown = () => byId('error').classList.contains('visible');
const link = (view) => doc.querySelector(`[data-view-link="${view}"]`);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true, cancelable: true }));
const type = (input, value) => { input.value = value; fire(input, 'input'); };
const dialog = () => byId('unsaved-changes-dialog');
const floatingSaveShown = () => !byId('floating-editor-save').hidden;
const count = (key) => page.requestsTo(key).length;

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  doc = page.document;
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  // Evaluation itself is under test: a TDZ or a broken import name throws right here.
  await import('../src/main.js');
  // Init has run to the end once the overview drew its payload and the sync widget replaced its placeholder.
  const syncPlaceholder = byId('sync-state').textContent;
  await until(
    () => byId('revenue-meta').textContent !== '' && byId('sync-state').textContent !== syncPlaceholder,
    'init to draw the overview',
  );
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('main.js evaluates and initializes without an exception, a rejection or a visible error banner', () => {
  assert.deepEqual(failures, []);
  assert.equal(errorShown(), false);
});

test('init asks who the user is, loads branches and staff, and opens the overview with its bundle', () => {
  const paths = new Set(page.paths());
  [
    'GET /auth/me',
    'GET /dashboard/branches',
    'GET /dashboard/staff',
    'GET /dashboard/widget/sync_status',
    'GET /dashboard/bundle',
  ].forEach((path) => assert.ok(paths.has(path), `init never requested ${path}`));
  assert.deepEqual(activeViews(), ['overview']);
  assert.equal(link('overview').classList.contains('active'), true);
});

test('the overview refresh button and a preset button reload the bundle (their listeners are bound)', async () => {
  const before = count('GET /dashboard/bundle');
  click(byId('overview-load'));
  await until(() => count('GET /dashboard/bundle') === before + 1, 'refresh to request the bundle');

  click(doc.querySelector('[data-overview-preset="week"]'));
  await until(() => count('GET /dashboard/bundle') === before + 2, 'the preset to request the bundle');
  assert.equal(page.requestsTo('GET /dashboard/bundle').at(-1).query.period_preset, 'week');
});

test('the plan settings tab shows its view and loads the plan month it names', async () => {
  click(link('planSettings'));
  await until(() => count('GET /dashboard/plan/settings') === 1, 'plan settings to load');
  await until(() => doc.querySelector('input[data-plan-branch]'), 'plan settings to render');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(page.requestsTo('GET /dashboard/plan/settings')[0].query.month, byId('plan-settings-month').value);
  assert.equal(errorShown(), false);
});

test('typing in a plan cell is seen by the page: the dock offers Save and a tab click asks before leaving', async () => {
  assert.equal(floatingSaveShown(), false);
  type(doc.querySelector('input[data-plan-branch]'), '55');
  assert.equal(floatingSaveShown(), true, 'the registry must hold the live plan settings editor');

  const servicesLoads = count('GET /dashboard/services');
  click(link('serviceManagement'));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(count('GET /dashboard/services'), servicesLoads);

  dialog().close('stay');
  await until(() => !dialog().open, 'the dialog to close');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(floatingSaveShown(), true);
  assert.equal(count('GET /dashboard/services'), servicesLoads);
});

test('a dirty editor also guards the way out of the dashboard through the side menu', async () => {
  click(doc.querySelector('#side-nav [data-page-link="settings"]'));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('stay');
  await until(() => !dialog().open, 'the dialog to close');
  assert.deepEqual(activeViews(), ['plan-settings']);
  assert.equal(floatingSaveShown(), true);
});

test('leaving a dirty plan editor on request opens the services view, loads it and drops the edits', async () => {
  click(link('serviceManagement'));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('leave');
  await until(() => count('GET /dashboard/services') === 1, 'services to load');
  await until(() => doc.querySelector('select.service-group-select'), 'services to render');
  assert.deepEqual(activeViews(), ['service-management']);
  assert.equal(count('GET /dashboard/kpi-groups') >= 1, true);
  assert.equal(floatingSaveShown(), false);
});

test('a changed service group is seen by the page: the registry guards the services editor too', async () => {
  const select = doc.querySelector('select.service-group-select');
  select.value = '2';
  fire(select, 'change');
  assert.equal(floatingSaveShown(), true, 'the registry must hold the live services editor');

  const planLoads = count('GET /dashboard/plan/settings');
  click(link('planSettings'));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  assert.deepEqual(activeViews(), ['service-management']);
  assert.equal(count('GET /dashboard/plan/settings'), planLoads);
  dialog().close('stay');
  await until(() => !dialog().open, 'the dialog to close');
});

// The owner's switch «каждый пятый без звонка» writes through a request main.js hands to the view.
test('the owner turns the client switch from the page, and only «on» or «off» leaves it', async () => {
  click(link('clients'));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('leave');
  await until(() => !byId('clients-holdout').hidden, 'the switch of the clients view');

  click(byId('clients-holdout-switch'));
  await until(() => count('PUT /dashboard/clients/holdout') === 1, 'the switch to be sent');

  assert.deepEqual(page.requestsTo('PUT /dashboard/clients/holdout').map((request) => request.body), [{ enabled: true }]);
});

// Names and phones of an open list must not outlive the session that was allowed to read them.
test('the end of a session takes the open client list out of the page', async () => {
  const status = () => doc.querySelector('#clients-statuses button[data-status="regular"]');
  await until(() => status(), 'the client counters');
  click(status());
  await until(() => byId('clients-view').textContent.includes('Anton Client'), 'the list to be drawn');

  page.window.dispatchEvent(new page.window.Event('portal:session-transition'));

  assert.equal(byId('clients-view').textContent.includes('Anton Client'), false);
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
