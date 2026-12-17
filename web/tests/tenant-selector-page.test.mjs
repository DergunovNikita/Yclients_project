// The platform admin's network switcher over the real dashboard page: what it lists, which tenant the page opens on,
// that data requests carry the chosen tenant, and what a change does with and without unsaved edits. One file = one
// page (ES modules evaluate once), tests run in order and share it. `location.reload` is counted, not performed.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { FULL } = await import('./fixtures/overview-summaries.mjs');

const ROOT = { id: 1, email: 'root@example.test', full_name: 'Root', role: 'platform_admin', portal_account_id: null, company_ids: [], permissions: ['plan.settings'] };
// Alpha has no branches, so it is never the default; the stored id below belongs to nobody.
const TENANTS = [
  { id: 1, label: 'Alpha', branch_count: 0 },
  { id: 2, label: 'Beta', branch_count: 2 },
  { id: 3, label: 'Gamma', branch_count: 1 },
];
const STALE_STORED_ID = '99';
const TENANT_HEADER = 'X-Portal-Account-Id';

const PLAN = {
  month: '2026-12',
  groups: [],
  last_saved_at: null,
  branches: [{ company_id: 7, company_title: 'Alpha', cosmo_pct: 10, opz_pct: 20, cosmo_price: 300, group_pcts: {} }],
  staff: [{ company_id: 7, staff_id: 11, staff_name: 'Ann', staff_category: 'barber', clients: 40, avg_check_total: 3000 }],
};

const routes = {
  'GET /auth/me': () => ({ data: ROOT }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /auth/portal-accounts': () => ({ data: TENANTS }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/staff': () => ({ data: [] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  'GET /dashboard/bundle': () => ({ data: { summary: FULL, revenue_daily: [], top_services: [], extra_services: [] } }),
  'GET /dashboard/plan/settings': () => ({ data: PLAN }),
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;
let reloads = 0;

const byId = (id) => doc.getElementById(id);
const select = () => byId('tenant-select');
const optionValues = () => [...select().options].map((option) => option.value);
const stored = () => page.window.sessionStorage.getItem('portal_account_id');
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true, cancelable: true }));
const dialog = () => byId('unsaved-changes-dialog');
const floatingSaveShown = () => !byId('floating-editor-save').hidden;
const choose = (id) => {
  select().value = id;
  fire(select(), 'change');
};
const settle = async () => {
  for (let round = 0; round < 3; round += 1) await new Promise((resolve) => { setImmediate(resolve); });
};
const answerDialog = async (answer) => {
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close(answer);
  await until(() => !dialog().open, 'the dialog to close');
  await settle();
};

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  doc = page.document;
  page.window.sessionStorage.setItem('portal_account_id', STALE_STORED_ID);
  page.window.location.reload = () => { reloads += 1; };
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  await import('../src/main.js');
  await until(() => byId('revenue-meta').textContent !== '', 'init to draw the overview');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('a platform admin sees the switcher with every account, on the first account that has branches when the stored one is gone', () => {
  assert.equal(byId('tenant-switcher').hidden, false);
  assert.deepEqual(optionValues(), TENANTS.map((tenant) => String(tenant.id)));
  assert.equal(select().value, '2');
  assert.equal(select().disabled, false);
  assert.equal(stored(), '2', 'the page must remember the tenant it opened on');
  assert.notEqual(byId('tenant-meta').textContent, '');
});

test('the data requests of the opened page name the tenant it opened on', () => {
  const bundle = page.requestsTo('GET /dashboard/bundle')[0];
  assert.equal(bundle.headers[TENANT_HEADER], '2');
  assert.equal(page.requestsTo('GET /dashboard/branches')[0].headers[TENANT_HEADER], '2');
});

test('a switch with unsaved edits asks first; staying keeps the tenant, the edit and puts the select back', async () => {
  click(doc.querySelector('[data-view-link="planSettings"]'));
  await until(() => doc.querySelector('input[data-plan-branch]'), 'plan settings to render');
  const cell = doc.querySelector('input[data-plan-branch]');
  cell.value = '55';
  fire(cell, 'input');
  assert.equal(floatingSaveShown(), true);

  choose('3');
  await answerDialog('stay');
  assert.equal(select().value, '2', 'the select must show the tenant the page is on');
  assert.equal(stored(), '2');
  assert.equal(reloads, 0);
  assert.equal(floatingSaveShown(), true);
});

test('a switch with unsaved edits and "leave" stores the new tenant, drops the edit and reloads the page', async () => {
  choose('3');
  await answerDialog('leave');
  assert.equal(stored(), '3');
  assert.equal(reloads, 1);
  assert.equal(floatingSaveShown(), false);
});

test('a switch without edits stores the tenant and reloads at once, and requests made after it carry that tenant', async () => {
  click(doc.querySelector('[data-view-link="overview"]'));
  await until(() => byId('overview-view').classList.contains('active'), 'the overview to open');
  await settle();
  choose('1');
  await until(() => reloads === 2, 'the page to reload');
  assert.equal(stored(), '1');
  assert.equal(dialog().open, false);

  const before = page.requestsTo('GET /dashboard/bundle').length;
  click(byId('overview-load'));
  await until(() => page.requestsTo('GET /dashboard/bundle').length === before + 1, 'the overview to reload its bundle');
  assert.equal(page.requestsTo('GET /dashboard/bundle').at(-1).headers[TENANT_HEADER], '1');
});

test('no handler threw and every request was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
