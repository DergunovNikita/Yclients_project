// Loads the real Team page script (src/admin.js) over the real admin.html with the network stubbed. The access matrix
// has its own factory tests; this file is about the glue only admin.js holds: the factory is loaded, bound, and wired
// into the leave guard, the tab-close guard and the tenant switch. One file = one page (ES modules evaluate once),
// so the page is opened for a platform admin: the one role that reaches every one of those paths.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ME = { id: 1, email: 'root@example.test', full_name: 'Root', role: 'platform_admin', portal_account_id: null, company_ids: [] };
const ADMIN_META = { role: 'platform_admin', assignable_roles: ['owner'], can_manage_users: true, invites_deliverable: true };
const ACCOUNTS = [{ id: 1, label: 'Alpha', branch_count: 1 }, { id: 2, label: 'Beta', branch_count: 1 }];

const MATRIX = {
  data: {
    money_metrics: [{ code: 'revenue', label: 'Revenue' }],
    roles: { branch_admin: ['revenue'], manager: [] },
    capability_sections: [{ code: 'reports', label: 'Reports' }],
    capabilities: [
      { code: 'reports.finance', label: 'Finance', section: 'reports', roles: ['branch_admin', 'manager'], requires: [], requires_money: [] },
    ],
    role_capabilities: { branch_admin: { 'reports.finance': true }, manager: { 'reports.finance': false } },
  },
};

const MATRIX_PATH = '/dashboard/metric-visibility';
let heldMatrix = null; // set by a test: the next matrix read of the given tenant waits for `release`

const routes = {
  'GET /auth/me': () => ({ data: ME }),
  'GET /auth/admin/meta': () => ({ data: ADMIN_META }),
  'GET /auth/portal-accounts': () => ({ data: ACCOUNTS }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /auth/admin/users': () => ({ data: [] }),
  'GET /auth/admin/initial-passwords': () => ({ data: [] }),
  'GET /auth/admin/yclients-credentials': () => ({ data: [] }),
  [`GET ${MATRIX_PATH}`]: async (query, request) => {
    const hold = heldMatrix;
    if (hold && request.headers?.['X-Portal-Account-Id'] === hold.tenant) {
      await new Promise((resolve) => { hold.release = resolve; });
      if (hold.answer) return hold.answer;
    }
    return MATRIX;
  },
  [`PUT ${MATRIX_PATH}`]: async () => {
    if (heldMatrix?.put) await new Promise((resolve) => { heldMatrix.releasePut = resolve; });
    return { data: {} };
  },
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;

const byId = (id) => doc.getElementById(id);
const boxes = () => [...doc.querySelectorAll('input[data-mv-role]')];
const firstBox = () => boxes()[0];
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true, cancelable: true }));
const tick = () => { const box = firstBox(); box.checked = !box.checked; fire(box, 'change'); };
const dialog = () => byId('unsaved-changes-dialog');
const floatingSaveShown = () => !byId('floating-editor-save').hidden;
const count = (key) => page.requestsTo(key).length;
const pathname = () => page.window.location.pathname;
// The browser asks before closing the tab exactly when the event is cancelled.
const tabCloseIsPrevented = () => {
  const event = new page.window.Event('beforeunload', { cancelable: true });
  page.window.dispatchEvent(event);
  return event.defaultPrevented;
};

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes, page: 'admin.html' });
  doc = page.document;
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  // Evaluation itself is under test: a TDZ or a broken import name throws right here.
  await import('../src/admin.js');
  await until(() => boxes().length > 0, 'init to draw the access matrix');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('admin.js evaluates and initializes without an exception, a rejection or an error banner', () => {
  assert.deepEqual(failures, []);
  assert.equal(byId('error').hidden, true);
  assert.equal(pathname(), '/');
});

test('init loads the access matrix through the factory and draws it clean', () => {
  assert.equal(count(`GET ${MATRIX_PATH}`), 1);
  assert.equal(byId('metric-visibility-section').hidden, false);
  assert.equal(byId('metric-visibility-save').disabled, true);
  assert.equal(floatingSaveShown(), false);
  assert.equal(tabCloseIsPrevented(), false);
});

test('a ticked box is seen by the page: the dock offers Save and closing the tab asks first (bind + hasUnsavedEdits)', () => {
  tick();
  assert.equal(byId('metric-visibility-save').disabled, false, 'the table change listener must be bound');
  assert.equal(floatingSaveShown(), true);
  assert.equal(tabCloseIsPrevented(), true, 'guardUnsavedPage must see the matrix as unsaved');
});

test('Save sends the PUT; while it is in flight leaving is blocked and the tab-close prompt stays; afterwards the page is clean', async () => {
  heldMatrix = { put: true };
  click(byId('metric-visibility-save'));
  await until(() => count(`PUT ${MATRIX_PATH}`) === 1 && heldMatrix.releasePut, 'the PUT to be sent');
  const [put] = page.requestsTo(`PUT ${MATRIX_PATH}`);
  assert.equal(typeof put.body, 'object');

  click(byId('back-settings'));
  await new Promise((resolve) => { setImmediate(resolve); });
  assert.equal(dialog().open, false, 'isBlocked must stop the leave while saving');
  assert.equal(pathname(), '/');
  assert.equal(tabCloseIsPrevented(), true, 'a save in flight is still unsaved work');

  const reads = count(`GET ${MATRIX_PATH}`);
  heldMatrix.releasePut();
  heldMatrix = null;
  await until(() => count(`GET ${MATRIX_PATH}`) === reads + 1 && !floatingSaveShown(), 'the table to be re-read after the save');
  assert.equal(tabCloseIsPrevented(), false);
});

test('leaving with a ticked box asks first; staying keeps the box and the page (isDirty -> confirm)', async () => {
  tick();
  click(byId('back-settings'));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('stay');
  await until(() => !dialog().open, 'the dialog to close');
  assert.equal(pathname(), '/');
  assert.equal(byId('metric-visibility-save').disabled, false);
  assert.equal(floatingSaveShown(), true);
});

test('switching the tenant with a ticked box asks first; staying keeps the tenant, the box and sends no request', async () => {
  const reads = count(`GET ${MATRIX_PATH}`);
  const select = byId('tenant-select');
  const was = select.value;
  select.value = was === '1' ? '2' : '1';
  fire(select, 'change');
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('stay');
  await until(() => select.value === was, 'the select to return to the tenant on screen');
  assert.equal(count(`GET ${MATRIX_PATH}`), reads);
  assert.equal(floatingSaveShown(), true);
});

test('after the tenant switch the old tenant table is gone and cannot be saved while the new one loads (reset)', async () => {
  const select = byId('tenant-select');
  const target = select.value === '1' ? '2' : '1';
  heldMatrix = { tenant: target };
  select.value = target;
  fire(select, 'change');
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('leave');
  await until(() => heldMatrix.release, 'the new tenant matrix read to start');

  assert.equal(page.requestsTo(`GET ${MATRIX_PATH}`).at(-1).headers['X-Portal-Account-Id'], target);
  assert.equal(boxes().length, 0, 'the previous tenant boxes must not stay under the new tenant');
  assert.equal(byId('metric-visibility-save').disabled, true);
  assert.equal(floatingSaveShown(), false);
  assert.equal(tabCloseIsPrevented(), false);
  const puts = count(`PUT ${MATRIX_PATH}`);
  click(byId('metric-visibility-save'));
  click(byId('floating-editor-save-button'));

  heldMatrix.release();
  heldMatrix = null;
  await until(() => boxes().length > 0, 'the new tenant matrix to be drawn');
  assert.equal(count(`PUT ${MATRIX_PATH}`), puts);
  assert.equal(floatingSaveShown(), false);
});

test('leaving on request discards the ticked box before navigating (onDiscard -> discard)', async () => {
  tick();
  assert.equal(floatingSaveShown(), true);
  click(byId('back-settings'));
  await until(() => dialog().open, 'the unsaved-changes dialog');
  dialog().close('leave');
  await until(() => !floatingSaveShown(), 'the matrix to be discarded');
  assert.equal(tabCloseIsPrevented(), false);
});

test('a matrix answer that arrives after the tenant was switched away is dropped (tenantGuard is the page\'s)', async () => {
  const select = byId('tenant-select');
  const here = select.value;
  const other = here === '1' ? '2' : '1';
  const staleAnswer = structuredClone(MATRIX);
  staleAnswer.data.capabilities[0].code = 'stale.code';
  staleAnswer.data.role_capabilities = {};

  select.value = other;
  fire(select, 'change');
  await until(() => boxes().length > 0, 'the other tenant matrix');

  heldMatrix = { tenant: here, answer: staleAnswer };
  select.value = here;
  fire(select, 'change');
  await until(() => heldMatrix.release, 'the slow read of the first tenant to start');
  const release = heldMatrix.release;
  heldMatrix = null;
  select.value = other;
  fire(select, 'change');
  await until(() => boxes().length > 0, 'the current tenant matrix');

  release();
  await new Promise((resolve) => { setImmediate(resolve); });
  await new Promise((resolve) => { setImmediate(resolve); });
  assert.equal(boxes().some((box) => box.dataset.mvCode === 'stale.code'), false);
  assert.equal(boxes().some((box) => box.dataset.mvCode === 'reports.finance'), true);
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
