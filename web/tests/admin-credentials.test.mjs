// YClients keys on the real Team page: what the form sends, what it must never send, and what a tenant switch leaves
// behind. A mistake here stops the sync of a whole network. One file = one page (ES modules evaluate once), opened for
// a platform admin: the only role that sees the keys.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ME = { id: 1, email: 'root@example.test', full_name: 'Root', role: 'platform_admin', portal_account_id: null, company_ids: [] };
const ADMIN_META = { role: 'platform_admin', assignable_roles: ['owner'], invites_deliverable: true };
const ACCOUNTS = [{ id: 1, label: 'Alpha', branch_count: 1 }, { id: 2, label: 'Beta', branch_count: 1 }];
const key = (id, title, companyIds = [], extra = {}) => ({
  id, title, is_active: true, company_ids: companyIds, has_partner_token: true, has_login: true, has_password: true,
  ...extra,
});
// Key 5 has moved to an application token and still holds its login: the only kind that can go back.
const MOVED = { has_app_token: true, app_token_expires_at: '2027-12-27T21:00:00', app_token_expires_soon: false };
// Key 7 was created on a token alone: it has no login to go back to.
const TOKEN_ONLY = { ...MOVED, has_partner_token: false, has_login: false, has_password: false };
// What the server holds, by tenant; a DELETE the server accepts removes the row.
const keysOf = {
  1: [key(5, 'Alpha keys', [7], MOVED), key(6, 'Alpha spare'), key(7, 'Alpha on a token', [], TOKEN_ONLY)],
  2: [key(9, 'Beta keys')],
};

const KEYS_PATH = '/auth/admin/yclients-credentials';
const tenantOf = (request) => request.headers?.['X-Portal-Account-Id'];
let heldKeys = null; // set by a test: the next read of the keys of the given tenant waits for `release`
let deleteAnswer = null; // set by a test instead of an accepted deletion
let confirmAnswer = true; // what the person answers to «delete?»
let confirmAsked = 0;
let accountsAnswer = null; // set by a test instead of the list of networks
let createAnswer = null; // set by a test instead of a created network
let checkAnswer = null; // set by a test instead of a key that connects
let newKeyAnswer = null; // set by a test instead of an accepted new key

const routes = {
  'GET /auth/me': () => ({ data: ME }),
  'GET /auth/admin/meta': () => ({ data: ADMIN_META }),
  'GET /auth/portal-accounts': () => accountsAnswer || { data: ACCOUNTS },
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }, { id: 8, title: 'Second' }] }),
  'GET /auth/admin/users': () => ({ data: [] }),
  'GET /auth/admin/initial-passwords': () => ({ data: [] }),
  'GET /dashboard/metric-visibility': () => ({
    data: { money_metrics: [], roles: {}, capability_sections: [], capabilities: [], role_capabilities: {} },
  }),
  [`GET ${KEYS_PATH}`]: async (query, request) => {
    const tenant = tenantOf(request);
    const hold = heldKeys;
    if (hold && tenant === hold.tenant) await new Promise((resolve) => { hold.release = resolve; });
    return { data: keysOf[tenant] };
  },
  [`POST ${KEYS_PATH}`]: () => newKeyAnswer || { data: {} },
  'POST /auth/admin/users': (query, request) => createAnswer
    || { data: { id: 60, email: request.body.email, role: 'owner', portal_account_id: 3 } },
  'POST /auth/admin/distribute-credentials': () => ({ data: { sent_count: 1, errors: [] } }),
  [`POST ${KEYS_PATH}/test`]: () => ({ data: {} }),
  [`POST ${KEYS_PATH}/5/test`]: () => checkAnswer || { data: {} },
  [`PATCH ${KEYS_PATH}/5`]: () => ({ data: {} }),
  [`DELETE ${KEYS_PATH}/5`]: () => deleteAnswer,
  [`DELETE ${KEYS_PATH}/6`]: (query, request) => {
    keysOf[tenantOf(request)] = keysOf[tenantOf(request)].filter((item) => item.id !== 6);
    return { data: {} };
  },
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;

const byId = (id) => doc.getElementById(id);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true, cancelable: true }));
const count = (path) => page.requestsTo(path).length;
const settle = async () => { for (let turn = 0; turn < 5; turn += 1) await new Promise((resolve) => { setImmediate(resolve); }); };
const dialog = () => byId('unsaved-changes-dialog');
const listed = () => [...doc.querySelectorAll('#yclients-credentials-body [data-edit-yclients-credential]')]
  .map((button) => Number(button.dataset.editYclientsCredential));
const rowButton = (action, id) => doc.querySelector(`#yclients-credentials-body [data-${action}-yclients-credential="${id}"]`);
const formError = () => byId('yclients-credentials-error');
const submit = () => fire(byId('yclients-credentials-form'), 'submit');
const FIELDS = { title: 'title', appToken: 'app-token', token: 'partner-token', login: 'login', password: 'password' };
const field = (name) => byId(`yclients-credential-${FIELDS[name]}`);
const typed = () => Object.fromEntries(Object.keys(FIELDS).map((name) => [name, field(name).value]));
const type = (values) => Object.entries(values).forEach(([name, value]) => { field(name).value = value; });
const EMPTY = { title: '', appToken: '', token: '', login: '', password: '' };
const dropTokenBox = () => byId('yclients-credential-drop-app-token');
const dropTokenOffered = () => !byId('yclients-credential-drop-app-token-label').hidden;
const form = () => byId('yclients-credentials-form');
const editing = () => !form().hidden && form().dataset.mode === 'edit';
const addingKey = () => !form().hidden && form().dataset.mode === 'new';
// The way a person gets an empty form of a new key: «add» is offered only while no form is open.
const openNewKey = () => {
  if (!form().hidden) click(byId('cancel-yclients-credential-edit'));
  click(byId('open-yclients-credential-form'));
};
// The browser asks before closing the tab exactly when the event is cancelled.
const tabCloseIsPrevented = () => {
  const event = new page.window.Event('beforeunload', { cancelable: true });
  page.window.dispatchEvent(event);
  return event.defaultPrevented;
};

async function switchTenant(tenant) {
  const select = byId('tenant-select');
  select.value = tenant;
  fire(select, 'change');
}

function createNetwork(name, email) {
  click(byId('open-create-network'));
  byId('create-network-name').value = name;
  byId('create-network-email').value = email;
  fire(byId('create-network-form'), 'submit');
}

before(async () => {
  process.on('unhandledRejection', onRejection);
  globalThis.confirm = () => {
    confirmAsked += 1;
    return confirmAnswer;
  };
  page = createPage({ routes, page: 'admin.html' });
  doc = page.document;
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  page.window.sessionStorage.setItem('portal_account_id', '1');
  await import('../src/admin.js');
  await until(() => listed().length === 3, 'the keys of the tenant to be listed');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  delete globalThis.confirm;
  await page?.close();
});

test('the form of a new key offers the branches of the tenant, or the key could not be tied to one', () => {
  assert.equal(form().hidden, true, 'no form until a key is added or opened');
  openNewKey();
  assert.equal(addingKey(), true);
  const offered = [...byId('yclients-credential-branches').options].map((option) => option.value);
  assert.deepEqual(offered, ['7', '8']);
  click(byId('cancel-yclients-credential-edit'));
  assert.equal(form().hidden, true);
});

test('an untouched form is not unsaved work: the tab closes and another key opens without a question', () => {
  assert.equal(tabCloseIsPrevented(), false);
  click(rowButton('edit', 5));
  assert.equal(dialog().open, false);
  assert.equal(editing(), true);
  assert.equal(tabCloseIsPrevented(), false, 'a key opened for editing and not touched is not unsaved work either');
});

test('editing a key without retyping its secrets sends none of them: an empty one would wipe the working key', async () => {
  const reads = count(`GET ${KEYS_PATH}`);
  type({ title: 'Renamed' });
  submit();
  await until(() => count(`GET ${KEYS_PATH}`) === reads + 1, 'the list to be re-read after the save');

  const [patch] = page.requestsTo(`PATCH ${KEYS_PATH}/5`);
  assert.deepEqual(Object.keys(patch.body).sort(), ['company_ids', 'is_active', 'portal_account_id', 'title']);
  assert.equal(patch.body.title, 'Renamed');
  assert.equal(patch.body.is_active, true);
  assert.deepEqual(patch.body.company_ids, [7]);
  assert.equal(patch.body.portal_account_id, 1);
  assert.deepEqual(typed(), EMPTY);
  assert.equal(editing(), false);
});

test('a saved key closes the form: left open and empty, it took the next save as a second key over the same branches', async () => {
  const sentBefore = count(`PATCH ${KEYS_PATH}/5`);
  click(rowButton('edit', 5));
  type({ appToken: 'new-jwt' });
  submit();
  await until(() => count(`PATCH ${KEYS_PATH}/5`) === sentBefore + 1 && !byId('save-yclients-credential').disabled, 'the save');

  assert.equal(form().hidden, true);
  assert.equal(byId('open-yclients-credential-form').hidden, false, 'a new key is one deliberate click away');
});

for (const missing of ['token', 'login', 'password']) {
  test(`a new key without its ${missing} is not sent and the form says why`, async () => {
    openNewKey();
    type({ title: 'Main', token: 'partner', login: 'user', password: 'secret', [missing]: missing === 'password' ? '' : '   ' });
    submit();
    // Busy from the submit until the form has answered: an error left by an earlier test would not do.
    await until(() => !byId('save-yclients-credential').disabled && !formError().hidden, 'the refusal next to the form');
    assert.equal(count(`POST ${KEYS_PATH}`), 0);
    assert.equal(field('title').value, 'Main', 'what was typed stays for a second try');
  });
}

test('the password goes out as typed, the token and the login without the spaces around them', async () => {
  const reads = count(`GET ${KEYS_PATH}`);
  openNewKey();
  type({ title: ' Main ', token: ' partner ', login: ' user ', password: ' pass word ' });
  click(byId('test-yclients-credential-draft'));
  await until(() => count(`POST ${KEYS_PATH}/test`) === 1, 'the check of the typed keys');
  submit();
  await until(() => count(`GET ${KEYS_PATH}`) === reads + 1, 'the list to be re-read after the save');

  const [checked] = page.requestsTo(`POST ${KEYS_PATH}/test`);
  assert.deepEqual(checked.body, { partner_token: 'partner', login: 'user', password: ' pass word ' });
  const [created] = page.requestsTo(`POST ${KEYS_PATH}`);
  assert.deepEqual(created.body, {
    title: 'Main', is_active: true, company_ids: [], portal_account_id: 1,
    partner_token: 'partner', login: 'user', password: ' pass word ',
  });
  assert.equal(formError().hidden, true);
  assert.deepEqual(typed(), EMPTY);
});

test('an application token alone makes a new key: no partner token, login or password is asked for or sent', async () => {
  const sentBefore = count(`POST ${KEYS_PATH}`);
  openNewKey();
  type({ title: 'On a token', appToken: ' app-jwt ' });
  submit();
  await until(() => count(`POST ${KEYS_PATH}`) === sentBefore + 1, 'the key to be sent');

  assert.deepEqual(page.requestsTo(`POST ${KEYS_PATH}`).at(-1).body, {
    title: 'On a token', is_active: true, company_ids: [], portal_account_id: 1, app_token: 'app-jwt',
  });
  await until(() => !byId('save-yclients-credential').disabled, 'the form to settle');
  assert.deepEqual(typed(), EMPTY);
  assert.equal(form().hidden, true);
});

test('a new key the server refuses stays in the form with what was typed, and the form says why', async () => {
  const sentBefore = count(`POST ${KEYS_PATH}`);
  newKeyAnswer = { status: 409, body: { detail: 'Branches already belong to another credential' } };
  openNewKey();
  type({ title: 'Again', appToken: 'app-jwt' });
  submit();
  await until(() => count(`POST ${KEYS_PATH}`) === sentBefore + 1 && !byId('save-yclients-credential').disabled, 'the refusal');

  assert.equal(formError().hidden, false);
  assert.equal(addingKey(), true);
  assert.equal(field('title').value, 'Again');
  newKeyAnswer = null;
  click(byId('cancel-yclients-credential-edit'));
});

test('the way back to the login is offered only to a key that has both a token and a login', () => {
  click(rowButton('edit', 6));
  assert.equal(dropTokenOffered(), false, 'a key without an application token has nothing to remove');
  click(rowButton('edit', 7));
  assert.equal(dropTokenOffered(), false, 'a key on a token alone would be left with nothing');
  click(rowButton('edit', 5));
  assert.equal(dropTokenOffered(), true);
});

test('removing the stored token is asked about first: refused sends nothing, confirmed sends an empty token', async () => {
  const sentBefore = count(`PATCH ${KEYS_PATH}/5`);
  click(rowButton('edit', 5));
  dropTokenBox().checked = true;

  confirmAnswer = false;
  submit();
  await settle();
  assert.equal(confirmAsked, 1);
  assert.equal(count(`PATCH ${KEYS_PATH}/5`), sentBefore);
  assert.equal(editing(), true, 'the edit stays open with the box as it was');

  confirmAnswer = true;
  submit();
  await until(() => count(`PATCH ${KEYS_PATH}/5`) === sentBefore + 1, 'the edit to be sent');
  assert.equal(page.requestsTo(`PATCH ${KEYS_PATH}/5`).at(-1).body.app_token, '');
  await until(() => !editing(), 'the form to close the edit');
  assert.equal(dropTokenOffered(), false);
  confirmAsked = 0;
});

test('a stored key is checked by its id and nothing is deleted on the way; a key that does not connect says so', async () => {
  click(rowButton('test', 5));
  // The button is busy until the answer is handled; a click on it before that would be swallowed.
  await until(() => count(`POST ${KEYS_PATH}/5/test`) === 1 && !rowButton('test', 5).disabled, 'the check to be answered');
  assert.equal(page.requestsTo(`POST ${KEYS_PATH}/5/test`)[0].body, null);
  assert.equal(formError().hidden, true);

  checkAnswer = { status: 400, body: { detail: 'YClients refused the keys' } };
  click(rowButton('test', 5));
  await until(() => !formError().hidden, 'the refusal next to the form');
  assert.equal(confirmAsked, 0, 'a check never asks to delete');
  checkAnswer = null;
});

test('a deletion the person did not confirm sends nothing', async () => {
  confirmAnswer = false;
  click(rowButton('delete', 6));
  await settle();
  assert.equal(confirmAsked, 1);
  assert.equal(count(`DELETE ${KEYS_PATH}/6`), 0);
  confirmAnswer = true;
});

test('a deleted key leaves the list: the list is re-read from the server', async () => {
  click(rowButton('delete', 6));
  await until(() => listed().length === 2, 'the list without the deleted key');
  assert.equal(count(`DELETE ${KEYS_PATH}/6`), 1);
  assert.deepEqual(listed(), [5, 7]);
});

test('a refused deletion keeps the key on screen and says so', async () => {
  deleteAnswer = { status: 409, body: { detail: 'Credential is in use' } };
  click(rowButton('delete', 5));
  await until(() => count(`DELETE ${KEYS_PATH}/5`) === 1 && !rowButton('delete', 5).disabled && !formError().hidden, 'the refusal');
  assert.deepEqual(listed(), [5, 7]);
  deleteAnswer = null;
});

test('opening a key over a started form asks first; staying keeps what was typed, leaving carries no typed secret over', async () => {
  const started = { title: 'Half typed', appToken: 'half-jwt', token: 'half-partner', login: 'half', password: 'half-secret' };
  openNewKey();
  type(started);
  assert.equal(tabCloseIsPrevented(), true);

  click(rowButton('edit', 5));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('stay');
  await until(() => !dialog().open, 'the dialog to close');
  assert.deepEqual(typed(), started);
  assert.equal(editing(), false);

  click(rowButton('edit', 5));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('leave');
  await until(() => editing(), 'the key to open');
  assert.deepEqual(typed(), { ...EMPTY, title: 'Alpha keys' });
  click(byId('cancel-yclients-credential-edit'));
  assert.deepEqual(typed(), EMPTY);
  assert.equal(tabCloseIsPrevented(), false);
});

test('after a tenant switch the form is empty and a late answer of the previous tenant does not fill the table', async () => {
  openNewKey();
  type({ title: 'Typed for Alpha', token: 'alpha-partner' });
  heldKeys = { tenant: '2' };
  await switchTenant('2');
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('leave');
  await until(() => Boolean(heldKeys.release), 'the keys of the new tenant to be asked for');
  assert.deepEqual(typed(), EMPTY);
  assert.equal(form().hidden, true);
  assert.equal(tabCloseIsPrevented(), false);
  assert.deepEqual(listed(), [], 'the previous tenant keys must not stay clickable under the new tenant');

  const hold = heldKeys;
  heldKeys = null;
  await switchTenant('1');
  await until(() => listed().length === 2, 'the keys of the tenant returned to');
  hold.release();
  await settle();
  assert.deepEqual(listed(), [5, 7]);
  assert.equal(page.requestsTo(`GET ${KEYS_PATH}`).at(-1).headers['X-Portal-Account-Id'], '1');
});

test('typing the person agreed to drop is dropped, even when the leave then does not happen', async () => {
  openNewKey();
  type({ title: 'Typed', token: 'typed-partner' });
  createAnswer = { status: 409, body: { detail: 'Email already registered' } };
  createNetwork('Delta', 'taken@example.test');
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('leave');
  await until(() => !byId('create-network-error').hidden, 'the refused creation');

  assert.deepEqual(typed(), EMPTY);
  assert.deepEqual(listed(), [5, 7], 'the network on screen is still the one it was');
  createAnswer = null;
  click(byId('close-create-network'));
});

test('a key left open is closed when a new network takes the page over, even if the page cannot reload', async () => {
  // Saved under the new network's header, the open key would move to that network.
  click(rowButton('edit', 5));
  assert.equal(editing(), true);
  accountsAnswer = { status: 500, body: { detail: 'Internal server error' } };

  createNetwork('Gamma', 'gamma@example.test');
  await until(() => count('POST /auth/admin/distribute-credentials') === 1, 'the new network and its invite');
  await settle();

  assert.equal(editing(), false);
  assert.deepEqual(listed(), []);
  accountsAnswer = null;
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
