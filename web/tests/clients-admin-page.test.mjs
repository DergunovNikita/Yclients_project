// An administrator the owner gave the client lists to (`clients.lists` in the access panel). The role reads its own
// row in other places, so the page must neither keep the «Клиенты» tab from it nor ask for «my clients»: the list is
// the branch's. One file = one page (ES modules evaluate once), so this user does not fit into the other page files.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ADMINISTRATOR = {
  id: 4,
  email: 'desk@example.test',
  full_name: 'Front Desk',
  role: 'admin',
  portal_account_id: 1,
  company_ids: [7],
  manual_fact_scope: 'self',
  permissions: ['reports.team', 'manual_facts.edit', 'clients.lists'],
};
const STATUSES = 'GET /dashboard/clients/statuses';
const LIST = 'GET /dashboard/clients/list';

const routes = {
  'GET /auth/me': () => ({ data: ADMINISTRATOR }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  [STATUSES]: () => ({
    data: {
      today: '2026-12-15', active_clients: 1, rules: {}, statuses: [{ code: 'cooling', clients: 1, booked: 0, listed: true }],
    },
  }),
  [LIST]: () => ({
    data: {
      status: 'cooling', total: 1, rows: [{ client_id: 1, name: 'Anton Client', phone: '+79160000001', visits: 4 }],
    },
  }),
};

let page;
const byId = (id) => page.document.getElementById(id);
const tab = () => page.document.querySelector('[data-view-link="clients"]');
const status = () => page.document.querySelector('#clients-statuses button[data-status="cooling"]');

before(async () => {
  // The link an administrator is sent, or a reload on the tab: the page starts on «Клиенты».
  page = createPage({ routes, url: 'http://localhost/#clients' });
  await import('../src/main.js');
  await until(() => status(), 'the client counters');
});

after(() => page?.close());

test('the section is in the side menu and its address opens the clients view, not the overview', () => {
  assert.equal(tab().hidden, false);
  assert.equal(byId('clients-view').hidden, false);
  assert.equal(byId('clients-view').classList.contains('active'), true);
  assert.equal(byId('overview-view').classList.contains('active'), false);
});

test('the counters and the list are asked for the branch, never for the administrator\'s own staff row', async () => {
  status().dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  await until(() => byId('clients-view').textContent.includes('Anton Client'), 'the list to be drawn');

  const queries = [...page.requestsTo(STATUSES), ...page.requestsTo(LIST)].map((request) => Object.keys(request.query));
  assert.equal(queries.length, 2);
  assert.equal(queries.flat().some((name) => name.startsWith('staff')), false);
  // The role never needs the staff list for this tab: asking for it would be the start of a personal clamp.
  assert.equal(page.requestsTo('GET /dashboard/staff').length, 0);
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
});
