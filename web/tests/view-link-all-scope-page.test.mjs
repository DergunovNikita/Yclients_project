// A link copied under «all branches» and «all people» by somebody who sees less than its reader: a manager of two
// branches, a master with one row. The owner's own «all» is the whole network and everybody in it, so opened as written
// the link would show other figures than the sender saw. One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { FULL } = await import('./fixtures/overview-summaries.mjs');

const OWNER = {
  id: 1, email: 'owner@example.test', role: 'owner', portal_account_id: 1, company_ids: [7, 8, 9], permissions: [],
};
const BUNDLE = 'GET /dashboard/bundle';
const STAFF = 'GET /dashboard/staff';
const person = (id, name, companyId) => ({ id, name, category: 'barber', company_id: companyId, company_title: `Branch ${companyId}` });

const routes = {
  'GET /auth/me': () => ({ data: OWNER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }, { id: 8, title: 'Beta' }, { id: 9, title: 'Gamma' }] }),
  // The sender's row is the only one these branches hold: to an owner «all people» is still the whole of them, so the
  // row has to be chosen by name.
  [STAFF]: () => ({ data: [person(11, 'Ann', 7)] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  [BUNDLE]: () => ({ data: { summary: FULL, revenue_daily: [], top_services: [], extra_services: [] } }),
};

let page;

before(async () => {
  page = createPage({
    routes,
    url: 'http://localhost/?start_date=2026-08-01&end_date=2026-08-31&all_company_ids=7,8&all_staff_ids=11#overview',
  });
  await import('../src/main.js');
  await until(
    () => page.requestsTo(BUNDLE).length > 0 && !page.document.getElementById('overview-load').disabled,
    'the linked view to be drawn',
  );
});

after(() => page?.close());

test('the figures asked for are of the sender\'s branches and the sender\'s own row, not of the reader\'s whole network', () => {
  const { company_ids, staff_ids } = page.requestsTo(BUNDLE)[0].query;
  assert.deepEqual([company_ids, staff_ids], ['7,8', '11']);
});

test('the staff list is asked for those branches too', () => {
  assert.deepEqual(page.requestsTo(STAFF).map(({ query }) => query.company_ids), ['7,8']);
});
