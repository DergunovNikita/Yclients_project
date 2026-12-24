// A personal account whose rows are administrator rows in two branches (see personalScope.js). A request for both
// branches, or for none, would clamp to the group of these rows and read them as a master's: the numbers would be almost
// zero and look real. One file = one page, so this user does not fit into the other Overview files.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { ADMIN_SCHEDULE } = await import('./fixtures/overview-summaries.mjs');

const USER = {
  id: 5, email: 'ann@example.test', role: 'barber', portal_account_id: 1, company_ids: [7, 8], permissions: [],
};
const BUNDLE = 'GET /dashboard/bundle';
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
};

let page;
const byId = (id) => page.document.getElementById(id);
const branchesAsked = () => page.requestsTo(BUNDLE).map((request) => request.query.company_ids);
const idle = () => !byId('overview-load').disabled;

before(async () => {
  page = createPage({ routes });
  await import('../src/main.js');
  await until(() => page.requestsTo(BUNDLE).length > 0 && idle(), 'the first figures');
});

after(() => page?.close());

test('the Overview opens on one branch: the one of the latest shift, never on both or on none', () => {
  assert.deepEqual(branchesAsked(), ['8']);
});

test('a new period keeps it on that one branch', async () => {
  byId('overview-month').value = '2026-09';
  byId('overview-month').dispatchEvent(new page.window.Event('change', { bubbles: true }));
  await until(() => page.requestsTo(BUNDLE).length === 2 && idle(), 'the figures of the new period');
  assert.deepEqual(branchesAsked(), ['8', '8']);
});
