// Creating, editing, deleting and bulk creation on the real Team page: what the person is told when the change itself
// went through. One file = one page (ES modules evaluate once).
import assert from 'node:assert/strict';
import test, { after, before, beforeEach } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ME = { id: 1, email: 'owner@example.test', full_name: 'Owner', role: 'owner', portal_account_id: 1, company_ids: [] };
const ADMIN_META = { role: 'owner', assignable_roles: ['manager'], invites_deliverable: true };
const MAX = {
  id: 11, email: 'max@example.test', full_name: 'Max', role: 'manager', company_ids: [7],
  is_active: true, is_portal_user: true, manageable: true,
};
const ANN = {
  id: null, staff_id: 70, email: 'ann@example.test', full_name: 'Ann', company_ids: [7], is_portal_user: false, manageable: true,
  can_create_account: true,
};
const FAILURE = { status: 500, body: { detail: 'Internal server error' } };
let usersAnswer = null; // set by a test instead of the list
let provisioned = null;

const routes = {
  'GET /auth/me': () => ({ data: ME }),
  'GET /auth/admin/meta': () => ({ data: ADMIN_META }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /auth/admin/users': () => usersAnswer || { data: [MAX, ANN] },
  'GET /auth/admin/initial-passwords': () => ({ data: [] }),
  'GET /dashboard/metric-visibility': () => ({
    data: { money_metrics: [], roles: {}, capability_sections: [], capabilities: [], role_capabilities: {} },
  }),
  'POST /auth/admin/users': (query, request) => ({ data: { id: 12, user_id: 12, email: request.body.email, role: 'manager' } }),
  'PATCH /auth/admin/users/11': () => ({ data: {} }),
  'DELETE /auth/admin/users/11': () => ({ data: {} }),
  'POST /auth/admin/staff/70/create-account': () => ({ data: { user_id: 70, email: ANN.email, role: 'barber' } }),
  'POST /auth/admin/provision-accounts': () => ({ data: provisioned }),
};

let page;
let doc;

const byId = (id) => doc.getElementById(id);
const shown = (id) => !byId(id).hidden;
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const submit = (id) => byId(id).dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));

const CHANGES = {
  create: () => {
    click(byId('open-create-user'));
    byId('create-email').value = 'new@example.test';
    submit('create-user-form');
  },
  edit: () => {
    click(doc.querySelector('[data-edit-user="11"]'));
    submit('edit-user-form');
  },
  delete: () => {
    click(doc.querySelector('[data-delete-user="11"]'));
    click(byId('confirm-delete'));
  },
  'staff account': () => click(doc.querySelector('[data-create-account="70"]')),
  'bulk creation': () => click(byId('provision-accounts')),
};

const usersReads = () => page.requestsTo('GET /auth/admin/users').length;

/** Makes the change and waits until the page is done with it: the lists are asked for again and answered. */
async function change(name) {
  const reads = usersReads();
  CHANGES[name]();
  await until(() => usersReads() === reads + 1, 'the list to be read again');
  await new Promise((resolve) => { setImmediate(resolve); });
}

before(async () => {
  page = createPage({ routes, page: 'admin.html' });
  doc = page.document;
  await import('../src/admin.js');
  await until(() => Boolean(doc.querySelector('[data-edit-user="11"]')), 'the people table');
});

beforeEach(() => {
  usersAnswer = null;
  provisioned = { created: [], created_count: 1, errors: [] };
  // The page keeps its last message until the next one.
  for (const id of ['error', 'success']) byId(id).hidden = true;
});

after(async () => { await page?.close(); });

for (const name of Object.keys(CHANGES)) {
  test(`${name}: the change is saved but the list is not reread — both are said on the page, not in the closed window`, async () => {
    usersAnswer = FAILURE;
    await change(name);
    assert.equal(shown('success'), true, 'without it the person does the same thing again');
    assert.equal(shown('error'), true, 'the table on screen is the old one');
    assert.deepEqual([shown('create-error'), shown('edit-error')], [false, false]);
  });
}

test('a refused change is told in its window and rereads nothing', async () => {
  const answer = routes['PATCH /auth/admin/users/11'];
  routes['PATCH /auth/admin/users/11'] = () => ({ status: 409, body: { detail: 'Email already registered' } });
  const reads = usersReads();
  CHANGES.edit();
  await until(() => shown('edit-error'), 'the refusal');
  assert.equal(shown('edit-user-modal'), true);
  assert.equal(usersReads(), reads);
  routes['PATCH /auth/admin/users/11'] = answer;
  click(byId('cancel-edit-user'));
});

for (const [name, route, cancel] of [
  ['create', 'POST /auth/admin/users', 'cancel-create-user'],
  ['edit', 'PATCH /auth/admin/users/11', 'cancel-edit-user'],
]) {
  test(`${name}: a refusal that comes after the window was closed is told on the page`, async () => {
    const answer = routes[route];
    let refuse;
    routes[route] = () => new Promise((resolve) => { refuse = () => resolve({ status: 409, body: { detail: 'Taken' } }); });
    CHANGES[name]();
    await until(() => refuse, 'the request');
    click(byId(cancel));
    refuse();
    await until(() => shown('error'), 'the refusal on the page');
    routes[route] = answer;
  });
}

test('bulk creation names the refusals that are not a missing e-mail', async () => {
  provisioned.errors = ['Real email is required for staff 5', 'Email already registered: ann@example.test'];
  await change('bulk creation');
  assert.equal(shown('success'), true);
  assert.equal(byId('error').textContent.includes('ann@example.test'), true);
  assert.equal(byId('error').textContent.includes('staff 5'), false, 'people without an e-mail are only counted');
});

test('bulk creation held back only by missing e-mails is not an error', async () => {
  provisioned.errors = ['Real email is required for staff 5', 'Real email is required for staff 6'];
  await change('bulk creation');
  assert.deepEqual([shown('success'), shown('error')], [true, false]);
});

test('the YClients keys are a platform matter: an owner is neither shown the section nor asked for the list', () => {
  assert.equal(shown('yclients-credentials-section'), false);
  assert.equal(page.requestsTo('GET /auth/admin/yclients-credentials').length, 0);
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
});
