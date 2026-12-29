// Loads the real Settings page script (src/settings.js) over the real settings.html with the network stubbed. The branch
// order editor has its own factory tests; this file is about the glue only settings.js holds: tab switching, the
// «keep a dirty order» rule, bind, the tab-close guard and the live `currentUser`. One file = one page (ES modules
// evaluate once), so the page is opened for a platform admin: the role that sees the branches tab and its tenant hint.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ME = { id: 1, email: 'root@example.test', full_name: 'Root', role: 'platform_admin', portal_account_id: null, company_ids: [] };
const PATH = '/dashboard/branch-order';
const KEYS = '/auth/admin/yclients-credentials';

let tenantChosen = false;
let order = [11, 22, 33]; // what the server holds; null sort_order = the default order
let customOrder = false;
const rows = () => order.map((id, index) => ({
  id, title: `Branch ${id}`, sort_order: customOrder ? index : null,
}));

const routes = {
  'GET /auth/me': () => ({ data: ME }),
  'GET /auth/sessions': () => ({ data: [] }),
  [`GET ${KEYS}`]: () => ({ data: [] }),
  [`POST ${KEYS}`]: () => ({ data: {} }),
  [`GET ${PATH}`]: () => (tenantChosen ? { data: rows() } : { status: 400, body: { detail: 'Select a tenant' } }),
  [`PUT ${PATH}`]: (query, request) => {
    const ids = request.body.company_ids;
    customOrder = ids.length > 0;
    if (ids.length) order = ids;
    else order = [11, 22, 33];
    return { data: {} };
  },
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;

const byId = (id) => doc.getElementById(id);
const tab = (name) => doc.querySelector(`.settings-tab[data-tab="${name}"]`);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const count = (key) => page.requestsTo(key).length;
const rowCount = () => doc.querySelectorAll('[data-bo-index][data-bo-move="1"]').length;
const moveDown = (index) => click(doc.querySelector(`[data-bo-index="${index}"][data-bo-move="1"]`));
const saveButton = () => byId('branch-order-save');
const settle = () => new Promise((resolve) => { setImmediate(resolve); });
const tabCloseIsPrevented = () => {
  const event = new page.window.Event('beforeunload', { cancelable: true });
  page.window.dispatchEvent(event);
  return event.defaultPrevented;
};

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes, page: 'settings.html' });
  doc = page.document;
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  // Evaluation itself is under test: a TDZ or a broken import name throws right here.
  await import('../src/settings.js');
  await until(() => !tab('branches').hidden, 'the profile to load and reveal the owner tabs');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('settings.js evaluates and loads the profile without an exception, a rejection or an error banner', () => {
  assert.deepEqual(failures, []);
  assert.equal(count('GET /auth/me'), 1);
  assert.equal(doc.querySelector('[data-side-nav-user]').hidden, false, 'the side menu must be told who signed in');
  assert.equal(byId('password-error').hidden, true);
  assert.equal(count(`GET ${PATH}`), 0, 'the branch order is read when its tab opens, not before');
  assert.equal(tabCloseIsPrevented(), false);
});

test('a platform admin without a tenant gets the hint on a 400 read: the editor reads the live current user', async () => {
  click(tab('branches'));
  await until(() => count(`GET ${PATH}`) === 1 && !byId('branch-order-tenant-hint').hidden, 'the tenant hint');
  assert.equal(byId('branch-order-list').hidden, true);
  assert.equal(saveButton().hidden, true);
  assert.equal(byId('branch-order-error').hidden, true);
  assert.equal(doc.querySelector('[data-panel="branches"]').hidden, false);
});

test('a clean tab entry reloads the branch order and draws it', async () => {
  tenantChosen = true;
  click(tab('security'));
  click(tab('branches'));
  await until(() => rowCount() === 3, 'the branches to be drawn');
  assert.equal(count(`GET ${PATH}`), 2);
  assert.equal(byId('branch-order-tenant-hint').hidden, true);
  assert.equal(saveButton().disabled, true);
});

test('a reorder is seen by the page: Save is offered and closing the tab asks first (bind + guardUnsavedPage)', async () => {
  moveDown(0);
  assert.equal(saveButton().disabled, false, 'the list click listener must be bound');
  assert.equal(tabCloseIsPrevented(), true);
});

test('leaving the tab and coming back keeps the unsaved order and does not reload it', async () => {
  click(tab('security'));
  await until(() => count('GET /auth/sessions') >= 2, 'the security tab to load');
  const reads = count(`GET ${PATH}`);
  click(tab('branches'));
  await settle();
  assert.equal(count(`GET ${PATH}`), reads);
  assert.equal(saveButton().disabled, false);
  assert.equal(tabCloseIsPrevented(), true);
});

test('Save sends the working order, then the page reads it back and is clean', async () => {
  const reads = count(`GET ${PATH}`);
  click(saveButton());
  await until(() => count(`PUT ${PATH}`) === 1 && count(`GET ${PATH}`) === reads + 1, 'the PUT and the re-read');
  assert.deepEqual(page.requestsTo(`PUT ${PATH}`)[0].body, { company_ids: [22, 11, 33] });
  await until(() => saveButton().disabled, 'the editor to settle');
  assert.equal(tabCloseIsPrevented(), false);
});

test('after a save the tab is clean, so coming back reloads it again', async () => {
  const reads = count(`GET ${PATH}`);
  click(tab('security'));
  click(tab('branches'));
  await until(() => count(`GET ${PATH}`) === reads + 1, 'the clean re-entry to reload');
});

test('the reset button is bound: it saves an empty order', async () => {
  await until(() => !byId('branch-order-reset').disabled, 'reset to be offered over a custom order');
  click(byId('branch-order-reset'));
  await until(() => count(`PUT ${PATH}`) === 2, 'the reset PUT');
  assert.deepEqual(page.requestsTo(`PUT ${PATH}`)[1].body, { company_ids: [] });
});

test('the «Sources» form sends an application token alone, and nothing while only half of the old keys is typed', async () => {
  const submitKeys = () => byId('add-cred-form').dispatchEvent(
    new page.window.Event('submit', { bubbles: true, cancelable: true }),
  );
  byId('cred-login').value = 'api-user';
  byId('cred-password').value = 'secret';
  submitKeys();
  await until(() => !byId('add-cred-error').hidden, 'the refusal next to the form');
  assert.equal(count(`POST ${KEYS}`), 0);

  byId('cred-login').value = '';
  byId('cred-password').value = '';
  byId('cred-app-token').value = ' app-jwt ';
  submitKeys();
  await until(() => count(`POST ${KEYS}`) === 1 && count(`GET ${KEYS}`) >= 1, 'the key to be sent and the list re-read');
  assert.deepEqual(page.requestsTo(`POST ${KEYS}`)[0].body, { title: 'YClients integration', app_token: 'app-jwt' });
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
