// A personal account on administrator rows in two branches (see overview-multi-branch-admin-page.test.mjs) that opens a
// link to one of them. The staff list the link asks for holds only the row of that branch, and read from it the person
// would pass for somebody of one branch: the other tab would then ask for the group of both rows. One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { ADMIN_SCHEDULE } = await import('./fixtures/overview-summaries.mjs');

const USER = {
  id: 5, email: 'ann@example.test', role: 'barber', portal_account_id: 1, company_ids: [7, 8], permissions: [],
};
const BUNDLE = 'GET /dashboard/bundle';
const PLAN = 'GET /dashboard/widget/plan_fact';
const ownRow = (id, companyId, lastShift) => ({
  id, name: 'Ann', category: 'administrator', is_active: true, company_id: companyId, last_shift_date: lastShift,
});
const ROWS = [ownRow(11, 7, '2026-05-01'), ownRow(12, 8, '2026-11-30')];

const routes = {
  'GET /auth/me': () => ({ data: USER }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }, { id: 8, title: 'Beta' }] }),
  'GET /dashboard/staff': ({ company_ids: ids }) => ({
    data: ids ? ROWS.filter((row) => ids.split(',').includes(String(row.company_id))) : ROWS,
  }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  [BUNDLE]: () => ({ data: { summary: ADMIN_SCHEDULE, revenue_daily: [], top_services: [], extra_services: [] } }),
  [PLAN]: () => ({ data: { view_scope: 'staff', metrics: [], groups: [] } }),
};

let page;
const byId = (id) => page.document.getElementById(id);
const branchesAsked = (key) => page.requestsTo(key).map((request) => request.query.company_ids);

const copied = [];

before(async () => {
  // As the button writes it for this account: one branch, and «all people» of it is the account's own row.
  page = createPage({ routes, url: 'http://localhost/?company_ids=7&all_staff_ids=11#overview' });
  Object.defineProperty(page.window.navigator, 'clipboard', {
    configurable: true,
    value: { writeText: async (text) => { copied.push(text); } },
  });
  await import('../src/main.js');
  await until(() => page.requestsTo(BUNDLE).length > 0 && !byId('overview-load').disabled, 'the linked view');
});

after(() => page?.close());

test('the link opens on its own branch, though the later shift is in the other one', () => {
  assert.deepEqual(branchesAsked(BUNDLE), ['7']);
});

test('a link copied by a personal account names its own row: to an owner, «all people» of the branch is everybody', async () => {
  byId('copy-view-link').dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  await until(() => copied.length === 1, 'the link to reach the clipboard');
  const params = new URL(copied[0]).searchParams;
  assert.deepEqual([params.get('company_ids'), params.get('all_staff_ids')], ['7', '11']);
});

test('the tab the link did not name still opens on one branch, not on the group of both rows', async () => {
  const tab = page.document.querySelector('[data-view-link="plan"]');
  tab.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  await until(() => page.requestsTo(PLAN).length > 0 && !byId('plan-load').disabled, 'the plan/fact of the other tab');
  assert.deepEqual(branchesAsked(PLAN), ['8']);
});
