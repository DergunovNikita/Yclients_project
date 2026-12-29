// A link to a Plan/fact view, over the real page: the tab, the month and the role it names reach the plan/fact request,
// and the Overview behind it is not loaded. One file = one page, tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { installHistoryModel } = await import('./helpers/history-model.mjs');

const OWNER = {
  id: 1, email: 'owner@example.test', full_name: 'Owner', role: 'owner', portal_account_id: 1, company_ids: [7], permissions: [],
};
const PLAN = 'GET /dashboard/widget/plan_fact';
const person = (id, name, positionId, level) => ({
  id, name, category: 'barber', company_id: 7, company_title: 'Alpha', position_id: positionId, level: { key: level, title: level },
});

const routes = {
  'GET /auth/me': () => ({ data: OWNER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/staff': () => ({ data: [person(11, 'Ann', 101, 'top'), person(12, 'Bob', 102, 'premium')] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  'GET /dashboard/bundle': () => ({ data: { summary: {}, revenue_daily: [], top_services: [], extra_services: [] } }),
  [PLAN]: () => ({ data: { view_scope: 'network', metrics: [], groups: [] } }),
};

let page;
let doc;
const byId = (id) => doc.getElementById(id);
const copied = [];

before(async () => {
  page = createPage({
    routes,
    // Written under «all branches» by somebody whose list is this user's own.
    url: 'http://localhost/?start_date=2026-08-01&end_date=2026-08-31&all_company_ids=7&staff_position_ids=102&period_preset=month#plan-fact',
  });
  installHistoryModel(page);
  doc = page.document;
  Object.defineProperty(page.window.navigator, 'clipboard', {
    configurable: true,
    value: { writeText: async (text) => { copied.push(text); } },
  });
  await import('../src/main.js');
  await until(() => page.requestsTo(PLAN).length > 0 && !byId('plan-load').disabled, 'the linked plan/fact to be drawn');
});

after(() => page?.close());

test('the plan/fact request carries the link\'s month and role, and no branch: the sender\'s «all» is this user\'s own', () => {
  assert.equal(page.requestsTo(PLAN).length, 1);
  const { start_date, end_date, company_ids, staff_position_ids } = page.requestsTo(PLAN)[0].query;
  assert.deepEqual(
    { start_date, end_date, company_ids: company_ids ?? '', staff_position_ids },
    { start_date: '2026-08-01', end_date: '2026-08-31', company_ids: '', staff_position_ids: '102' },
  );
});

test('the month the link was picked by is back in the picker, so the steps keep moving by months', () => {
  assert.equal(byId('plan-month').value, '2026-08');
});

test('the Overview behind the tab is not loaded for a link to Plan/fact', () => {
  assert.equal(page.requestsTo('GET /dashboard/bundle').length, 0);
});

test('the link copied from Plan/fact names the tab and the same view', async () => {
  byId('copy-view-link').dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  await until(() => copied.length === 1, 'the link to reach the clipboard');
  const url = new URL(copied[0]);
  assert.equal(url.hash, '#plan-fact');
  assert.deepEqual(Object.fromEntries(url.searchParams), {
    start_date: '2026-08-01', end_date: '2026-08-31', all_company_ids: '7', staff_position_ids: '102', period_preset: 'month',
  });
});
