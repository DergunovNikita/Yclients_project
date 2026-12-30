// An administrator the owner gave the client lists to (`clients.lists` in the access panel). The role reads its own
// row in other places, so the page must neither keep the «Клиенты» tab from it nor ask for «my clients»: the list is
// the branch's. The same right is the right to mark how a call went: the administrators are the ones who call.
// One file = one page (ES modules evaluate once), so this user does not fit into the other page files.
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
const MARK = 'POST /dashboard/clients/calls';
const CANCEL = 'DELETE /dashboard/clients/calls/31';
const MARKED = {
  mark_id: 31, outcome: 'no_answer', mark_day: '2026-12-15', return_on: '2026-12-17', hidden: true, attempts: 1,
  author: 'Front Desk', can_cancel: true,
};
// What the server holds about the calls of the one client: the list is drawn from it, the writes change it.
let serverCall = null;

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
      today: '2026-12-15',
      status: 'cooling',
      total: 1,
      hidden: serverCall?.hidden ? 1 : 0,
      callback_days: { min: '2026-12-16', max: '2027-03-15' },
      rows: [{ client_id: 1, name: 'Anton Client', phone: '+79160000001', visits: 4, call: serverCall }],
    },
  }),
  [MARK]: () => {
    serverCall = MARKED;
    return { data: { call: serverCall } };
  },
  [CANCEL]: () => {
    serverCall = null;
    return { data: { call: null } };
  },
};

let page;
const byId = (id) => page.document.getElementById(id);
const tab = () => page.document.querySelector('[data-view-link="clients"]');
const status = () => page.document.querySelector('#clients-statuses button[data-status="cooling"]');
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const callRow = () => page.document.querySelector('#clients-list-table tr.client-call-row[data-client-id="1"]');
const listed = () => page.document.querySelector('#clients-list-table tr.client-row');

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

test('the administrator marks how a call went with a button under the client, and only the card and the outcome leave the page', async () => {
  click(callRow().querySelector('button[data-call-outcome="no_answer"]'));
  await until(() => callRow().querySelector('button[data-call-cancel]'), 'the mark to be drawn');

  assert.deepEqual(page.requestsTo(MARK).map((request) => request.body), [{ client_id: 1, outcome: 'no_answer' }]);
  assert.deepEqual(page.requestsTo(MARK).map((request) => request.query), [{}]);
  // Still in view, so that a wrong press can be taken back.
  assert.ok(listed());
});

test('a marked client is gone from the list the next time it is read', async () => {
  const reads = page.requestsTo(LIST).length;
  click(byId('clients-load'));
  await until(() => page.requestsTo(LIST).length > reads && !listed(), 'the list without the marked client');

  assert.equal(byId('clients-view').textContent.includes('Anton Client'), false);
});

test('the switch shows the marked client again, and the cancel takes the mark back', async () => {
  byId('clients-show-marked').checked = true;
  byId('clients-show-marked').dispatchEvent(new page.window.Event('change', { bubbles: true }));
  assert.ok(listed());

  click(callRow().querySelector('button[data-call-cancel]'));
  await until(() => callRow().querySelector('button[data-call-outcome]'), 'the outcome buttons to come back');

  assert.equal(page.requestsTo(CANCEL).length, 1);
  assert.equal(page.requestsTo(CANCEL)[0].body, null);
});

test('the switch «каждый пятый без звонка» is not drawn for an administrator: the counters send its state to the owner only', () => {
  assert.equal(byId('clients-holdout').hidden, true);
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
});
