// The Overview of a personal account (a barber-level role) on an administrator row: the page's own state (who the user is,
// what the staff list held) reaches the renderer. One file = one page, so the owner flows live in overview-page.test.mjs.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { ADMIN_SCHEDULE } = await import('./fixtures/overview-summaries.mjs');

const USER = {
  id: 5,
  email: 'ann@example.test',
  full_name: 'Ann',
  role: 'barber',
  portal_account_id: 1,
  company_ids: [7],
  permissions: [],
};

const routes = {
  'GET /auth/me': () => ({ data: USER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/staff': () => ({
    data: [{ id: 11, name: 'Ownrow', category: 'administrator', company_id: 7, company_title: 'Alpha' }],
  }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  'GET /dashboard/bundle': () => ({
    data: {
      summary: { ...ADMIN_SCHEDULE, level_filter: { titles: ['Top'], staff_count: 2 } },
      revenue_daily: [{ date: '2026-12-01', revenue: 1000, appointments: 3, opz_qty: 1, opz_pct: 33 }],
      top_services: [],
      extra_services: [],
    },
  }),
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };
let page;
let doc;
const byId = (id) => doc.getElementById(id);

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  doc = page.document;
  await import('../src/main.js');
  await until(() => byId('revenue-meta').textContent !== '' || byId('staff-admin-metrics').hidden === false, 'init to draw');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('a personal account on its one administrator row gets the administrator block named after the row of its staff list', () => {
  assert.equal(byId('staff-personal-scope').hidden, false);
  assert.equal(byId('staff-personal-scope').getAttribute('data-jump-target'), 'overview-personal');
  assert.ok(byId('staff-personal-title').textContent.includes('Ownrow'), 'the name comes from the staff list the page received');
  assert.equal(byId('staff-admin-metrics').hidden, false);
  assert.equal(byId('opz-chart-panel').parentElement.id, 'staff-admin-opz');
});

test('a personal account is not offered a level scope even when the summary carries a role filter', () => {
  assert.equal(byId('staff-admin-metrics').hidden, false, 'the administrator block wins over the group scope');
});

test('without the clients reports in its permissions the clients cards carry no report link', () => {
  assert.equal(byId('clients-metrics').querySelectorAll('a[data-report-link]').length, 0);
});

test('nothing failed along the way', () => {
  assert.deepEqual(failures, []);
});
