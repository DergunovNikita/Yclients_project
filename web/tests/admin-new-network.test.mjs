// «New network» on the real Team page: the platform admin creates a network with its owner, lands on it and sends the
// invite. One file = one page (ES modules evaluate once).
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ME = { id: 1, email: 'root@example.test', full_name: 'Root', role: 'platform_admin', portal_account_id: null, company_ids: [] };
const ADMIN_META = { role: 'platform_admin', assignable_roles: ['owner'], can_manage_users: true, invites_deliverable: true };
const accounts = [{ id: 1, label: 'Alpha', branch_count: 1 }];
let createAnswer = null; // set by a test instead of a created owner
let inviteAnswer = { data: { sent_count: 1, errors: [] } };
let held = null; // set by a test: the create request waits for `release`

const routes = {
  'GET /auth/me': () => ({ data: ME }),
  'GET /auth/admin/meta': () => ({ data: ADMIN_META }),
  'GET /auth/portal-accounts': () => ({ data: accounts }),
  'GET /dashboard/branches': () => ({ data: [] }),
  'GET /auth/admin/users': () => ({ data: [] }),
  'GET /auth/admin/initial-passwords': () => ({ data: [] }),
  'GET /auth/admin/yclients-credentials': () => ({ data: [] }),
  'GET /dashboard/metric-visibility': () => ({
    data: { money_metrics: [], roles: {}, capability_sections: [], capabilities: [], role_capabilities: {} },
  }),
  'POST /auth/admin/users': async (query, request) => {
    if (held) await new Promise((resolve) => { held.release = resolve; });
    if (createAnswer) return createAnswer;
    const id = accounts.length + 1;
    accounts.push({ id, label: request.body.portal_account_label, branch_count: 0 });
    return { data: { id: 50 + id, email: request.body.email, role: 'owner', portal_account_id: id } };
  },
  'POST /auth/admin/distribute-credentials': () => inviteAnswer,
};

let page;
let doc;

const byId = (id) => doc.getElementById(id);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const submit = () => byId('create-network-form').dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
const count = (key) => page.requestsTo(key).length;

function fill(name, email) {
  click(byId('open-create-network'));
  byId('create-network-name').value = name;
  byId('create-network-email').value = email;
}

before(async () => {
  page = createPage({ routes, page: 'admin.html' });
  doc = page.document;
  await import('../src/admin.js');
  await until(() => count('GET /auth/admin/users') === 1, 'the page to load');
});

after(async () => { await page?.close(); });

test('a second submit while the first is under way does not create a second network', async () => {
  held = {};
  fill('Beta', 'beta@example.test');
  submit();
  submit();
  await until(() => Boolean(held.release), 'the create request');
  submit();
  held.release();
  held = null;
  await until(() => !byId('success').hidden, 'the outcome');
  assert.equal(count('POST /auth/admin/users'), 1);
});

test('the new network becomes the selected one and the invite is sent under its header', () => {
  const [created] = page.requestsTo('POST /auth/admin/users');
  assert.equal(created.body.role, 'owner');
  assert.equal(created.body.portal_account_id, null);
  assert.equal(created.body.portal_account_label, 'Beta');
  const [invite] = page.requestsTo('POST /auth/admin/distribute-credentials');
  assert.equal(invite.headers['X-Portal-Account-Id'], '2');
  assert.deepEqual(invite.body, { user_ids: [52] });
  assert.equal(byId('tenant-select').value, '2');
  assert.equal(page.requestsTo('GET /auth/admin/users').at(-1).headers['X-Portal-Account-Id'], '2');
  assert.equal(byId('create-network-modal').hidden, true);
});

test('a letter that failed is reported as an error, and the network is still shown', async () => {
  inviteAnswer = { data: { sent_count: 0, errors: [{ reason: 'Email delivery failed' }] } };
  fill('Gamma', 'gamma@example.test');
  submit();
  await until(() => !byId('error').hidden, 'the failed letter to be reported');
  assert.equal(byId('success').hidden, true);
  assert.equal(byId('tenant-select').value, '3');
});

test('a refused creation stays in the modal: nothing is switched and no letter is sent', async () => {
  createAnswer = { status: 409, body: { detail: 'Email already registered' } };
  const invites = count('POST /auth/admin/distribute-credentials');
  fill('Delta', 'taken@example.test');
  submit();
  await until(() => !byId('create-network-error').hidden, 'the refusal');
  assert.equal(byId('create-network-modal').hidden, false);
  assert.equal(byId('tenant-select').value, '3');
  assert.equal(count('POST /auth/admin/distribute-credentials'), invites);
  createAnswer = null;
});
