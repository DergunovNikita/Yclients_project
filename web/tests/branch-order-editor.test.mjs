import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';

const { createPage, closePage, elementsById } = await import('./helpers/dom-env.mjs');
const { createBranchOrderEditor } = await import('../src/branchOrderEditor.js');
const { t } = await import('../src/i18n.js');

const PATH = '/dashboard/branch-order';

const IDS = {
  branchOrderList: 'branch-order-list',
  branchOrderError: 'branch-order-error',
  branchOrderSuccess: 'branch-order-success',
  branchOrderTenantHint: 'branch-order-tenant-hint',
  branchOrderSave: 'branch-order-save',
  branchOrderReset: 'branch-order-reset',
};

const branches = (sorted = false) => [
  { id: 11, title: 'Alpha', sort_order: sorted ? 0 : null },
  { id: 22, title: 'Beta', sort_order: sorted ? 1 : null },
  { id: 33, title: 'Gamma', sort_order: sorted ? 2 : null },
];
const ok = (data) => ({ ok: { data } });
const fail = (message, status) => ({ error: { message, status } });

let page;
afterEach(async () => {
  if (page) await closePage(page.window);
  page = null;
});

// What settings.js does: builds the editor over the page and binds it. Requests are answered from one queue.
function setup({ role = 'owner', bind = true } = {}) {
  const window = createPage('settings.html');
  const els = elementsById(window.document, IDS);
  const user = { role };
  const log = [];
  const queue = [];
  const held = [];
  const authFetch = (path, options) => {
    log.push([options?.method || 'GET', path, options?.body ? JSON.parse(options.body) : null]);
    const next = queue.shift();
    if (!next) throw new Error(`no scripted answer for ${options?.method || 'GET'} ${path}`);
    if (next.hold) return new Promise((resolve, reject) => { held.push({ resolve, reject }); });
    if (next.error) return Promise.reject(Object.assign(new Error(next.error.message), { status: next.error.status }));
    return Promise.resolve(next.ok);
  };
  const editor = createBranchOrderEditor({ els, host: { authFetch, currentUser: () => user } });
  if (bind) editor.bind();
  page = { window };
  const click = (el) => el.dispatchEvent(new window.Event('click', { bubbles: true }));
  const move = (index, delta) => click(window.document.querySelector(`[data-bo-index="${index}"][data-bo-move="${delta}"]`));
  return {
    els, editor, user, log, click, move,
    script: (...answers) => queue.push(...answers),
    release: (value) => held.shift().resolve(value),
    puts: () => log.filter((entry) => entry[0] === 'PUT'),
    gets: () => log.filter((entry) => entry[0] === 'GET'),
    titles: () => [...window.document.querySelectorAll('.branch-order-item__title')].map((node) => node.textContent),
    load: async (data = branches()) => {
      queue.push(ok(data));
      return editor.load();
    },
  };
}

const settle = () => new Promise((resolve) => { setImmediate(resolve); });

test('load draws the branches in the server order and leaves the editor clean with nothing to save', async () => {
  const p = setup();
  assert.equal(await p.load(), true);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta', 'Gamma']);
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.branchOrderSave.disabled, true);
});

test('reset is offered only while the server holds a custom order', async () => {
  const p = setup();
  await p.load(branches(false));
  assert.equal(p.els.branchOrderReset.disabled, true);
  await p.load(branches(true));
  assert.equal(p.els.branchOrderReset.disabled, false);
});

test('a load with an empty answer body shows an empty list instead of crashing', async () => {
  const p = setup();
  assert.equal(await p.load(null), true);
  assert.deepEqual(p.titles(), []);
  assert.equal(p.editor.dirty, false);
});

test('moving a branch reorders the list, makes the editor dirty and enables save; moving it back makes it clean again', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  assert.deepEqual(p.titles(), ['Beta', 'Alpha', 'Gamma']);
  assert.equal(p.editor.dirty, true);
  assert.equal(p.els.branchOrderSave.disabled, false);
  p.move(1, -1);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta', 'Gamma']);
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.branchOrderSave.disabled, true);
});

test('a click that is not on a move button changes nothing', async () => {
  const p = setup();
  await p.load();
  p.click(p.els.branchOrderList);
  p.click(p.els.branchOrderList.querySelector('.branch-order-item__title'));
  assert.equal(p.editor.dirty, false);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta', 'Gamma']);
});

test('a move past either end leaves the order as it was', async () => {
  const p = setup();
  await p.load();
  p.move(0, -1);
  p.move(2, 1);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta', 'Gamma']);
  assert.equal(p.editor.dirty, false);
});

test('save sends the working order as company_ids, reloads, shows success and ends clean', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  p.move(2, -1);
  p.script(ok({}), ok(branches(true)));
  p.click(p.els.branchOrderSave);
  await settle();
  assert.deepEqual(p.puts(), [['PUT', PATH, { company_ids: [22, 33, 11] }]]);
  assert.deepEqual(p.log.map((entry) => entry[0]), ['GET', 'PUT', 'GET']);
  assert.equal(p.els.branchOrderSuccess.hidden, false);
  assert.equal(p.els.branchOrderSuccess.textContent, t('settings.branchOrderSaved'));
  assert.equal(p.els.branchOrderError.hidden, true);
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.branchOrderSave.disabled, true);
  assert.equal(p.els.branchOrderReset.disabled, false);
});

test('reset sends an empty list, reloads and announces the reset, not the plain save', async () => {
  const p = setup();
  await p.load(branches(true));
  p.script(ok({}), ok(branches(false)));
  p.click(p.els.branchOrderReset);
  await settle();
  assert.deepEqual(p.puts(), [['PUT', PATH, { company_ids: [] }]]);
  assert.equal(p.els.branchOrderSuccess.hidden, false);
  assert.equal(p.els.branchOrderSuccess.textContent, t('settings.branchOrderResetDone'));
  assert.equal(p.els.branchOrderReset.disabled, true);
});

test('a failed reload after a successful save does not announce success and shows the reload error', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  p.script(ok({}), fail('reload broke', 500));
  p.click(p.els.branchOrderSave);
  await settle();
  assert.equal(p.els.branchOrderSuccess.hidden, true);
  assert.equal(p.els.branchOrderSuccess.textContent, '');
  assert.equal(p.els.branchOrderError.hidden, false);
  assert.equal(p.els.branchOrderError.textContent, 'reload broke');
});

test('400 on save reloads the list and says the branches changed, not the server text', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  p.script(fail('english detail', 400), ok(branches().slice(0, 2)));
  p.click(p.els.branchOrderSave);
  await settle();
  assert.deepEqual(p.log.map((entry) => entry[0]), ['GET', 'PUT', 'GET']);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta']);
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.branchOrderError.hidden, false);
  assert.equal(p.els.branchOrderError.textContent, t('settings.branchOrderStale'));
  assert.equal(p.els.branchOrderSuccess.hidden, true);
});

test('400 on save followed by a failing reload shows the stale message, not the reload error', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  p.script(fail('english detail', 400), fail('reload broke', 500));
  p.click(p.els.branchOrderSave);
  await settle();
  assert.equal(p.els.branchOrderError.textContent, t('settings.branchOrderStale'));
});

test('403 on save (read-only demo) shows the forbidden message and does not reload or touch the order', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  p.script(fail('english detail', 403));
  p.click(p.els.branchOrderSave);
  await settle();
  assert.deepEqual(p.log.map((entry) => entry[0]), ['GET', 'PUT']);
  assert.equal(p.els.branchOrderError.textContent, t('settings.branchOrderForbidden'));
  assert.equal(p.els.branchOrderSuccess.hidden, true);
  assert.equal(p.editor.dirty, true);
  assert.deepEqual(p.titles(), ['Beta', 'Alpha', 'Gamma']);
});

test('any other save error shows the server message verbatim, does not reload and keeps the unsaved order and gives the button back', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  p.script(fail('boom', 500));
  p.click(p.els.branchOrderSave);
  await settle();
  assert.deepEqual(p.log.map((entry) => entry[0]), ['GET', 'PUT']);
  assert.equal(p.els.branchOrderError.hidden, false);
  assert.equal(p.els.branchOrderError.textContent, 'boom');
  assert.equal(p.els.branchOrderSuccess.hidden, true);
  assert.equal(p.editor.dirty, true);
  assert.equal(p.els.branchOrderSave.disabled, false);
});

test('a save clears the previous error and the previous success before it starts', async () => {
  const p = setup();
  await p.load();
  p.els.branchOrderError.textContent = 'old error';
  p.els.branchOrderError.hidden = false;
  p.els.branchOrderSuccess.textContent = 'old success';
  p.els.branchOrderSuccess.hidden = false;
  p.move(0, 1);
  p.script({ hold: true });
  p.click(p.els.branchOrderSave);
  await settle();
  assert.equal(p.els.branchOrderError.hidden, true);
  assert.equal(p.els.branchOrderError.textContent, '');
  assert.equal(p.els.branchOrderSuccess.hidden, true);
  assert.equal(p.els.branchOrderSuccess.textContent, '');
  p.script(ok(branches()));
  p.release(ok({}));
  await settle();
});

test('the clicked button is locked while the request is in flight and the reload decides its state afterwards', async () => {
  const p = setup();
  await p.load(branches(true));
  p.script({ hold: true });
  p.click(p.els.branchOrderReset);
  await settle();
  assert.equal(p.els.branchOrderReset.disabled, true);
  p.script(ok(branches(false)));
  p.release({});
  await settle();
  assert.equal(p.els.branchOrderReset.disabled, true);

  const q = setup();
  await q.load(branches(true));
  q.move(0, 1);
  q.script({ hold: true });
  q.click(q.els.branchOrderSave);
  await settle();
  assert.equal(q.els.branchOrderSave.disabled, true);
  q.script(ok(branches(true)));
  q.release({});
  await settle();
  assert.equal(q.els.branchOrderSave.disabled, true);
  assert.equal(q.els.branchOrderReset.disabled, false);
});

test('while a save is in flight a move changes nothing and neither Save nor Reset sends a second PUT', async () => {
  const p = setup();
  await p.load(branches(true));
  p.move(0, 1);
  p.script({ hold: true });
  p.click(p.els.branchOrderSave);
  await settle();

  p.move(0, 1);
  p.click(p.els.branchOrderSave);
  p.click(p.els.branchOrderReset);
  await settle();
  assert.equal(p.puts().length, 1);
  assert.deepEqual(p.titles(), ['Beta', 'Alpha', 'Gamma']);
  assert.equal(p.els.branchOrderSave.disabled, true);
  assert.equal(p.els.branchOrderReset.disabled, true);

  p.script(ok([branches(true)[1], branches(true)[0], branches(true)[2]]));
  p.release({});
  await settle();
  assert.equal(p.puts().length, 1);
  p.move(0, 1);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta', 'Gamma'], 'moves work again once the stored order is drawn');
});

test('a platform admin without a tenant gets the pick-a-tenant hint instead of an error, and the editor is empty and clean', async () => {
  const p = setup({ role: 'platform_admin' });
  p.script(fail('Tenant required', 400));
  assert.equal(await p.editor.load(), false);
  assert.equal(p.els.branchOrderTenantHint.hidden, false);
  assert.equal(p.els.branchOrderList.hidden, true);
  assert.equal(p.els.branchOrderSave.hidden, true);
  assert.equal(p.els.branchOrderReset.hidden, true);
  assert.equal(p.els.branchOrderError.hidden, true);
  assert.equal(p.editor.dirty, false);
});

test('the tenant-missing state drops a previously loaded list and a pending reorder', async () => {
  const p = setup({ role: 'platform_admin' });
  await p.load();
  p.move(0, 1);
  p.script(fail('Tenant required', 400));
  await p.editor.load();
  assert.equal(p.editor.dirty, false);
  p.script(ok({}));
  p.click(p.els.branchOrderSave);
  await settle();
  // Save is sent with the emptied working list, not the old one.
  assert.deepEqual(p.puts().map((entry) => entry[2]), [{ company_ids: [] }]);
});

test('a later successful load brings the list back after the tenant-missing state', async () => {
  const p = setup({ role: 'platform_admin' });
  p.script(fail('Tenant required', 400));
  await p.editor.load();
  await p.load();
  assert.equal(p.els.branchOrderTenantHint.hidden, true);
  assert.equal(p.els.branchOrderList.hidden, false);
  assert.equal(p.els.branchOrderSave.hidden, false);
  assert.equal(p.els.branchOrderReset.hidden, false);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta', 'Gamma']);
});

test('a 400 on load for a role other than platform admin is an ordinary error, not the tenant hint', async () => {
  const p = setup({ role: 'owner' });
  p.script(fail('bad request', 400));
  assert.equal(await p.editor.load(), false);
  assert.equal(p.els.branchOrderTenantHint.hidden, true);
  assert.equal(p.els.branchOrderError.hidden, false);
  assert.equal(p.els.branchOrderError.textContent, 'bad request');
});

test('a non-400 load error for a platform admin is an ordinary error, not the tenant hint', async () => {
  const p = setup({ role: 'platform_admin' });
  p.script(fail('server down', 500));
  assert.equal(await p.editor.load(), false);
  assert.equal(p.els.branchOrderTenantHint.hidden, true);
  assert.equal(p.els.branchOrderError.textContent, 'server down');
});

test('the role is read when the load fails, not when the editor is built', async () => {
  const p = setup({ role: 'owner' });
  p.user.role = 'platform_admin';
  p.script(fail('Tenant required', 400));
  await p.editor.load();
  assert.equal(p.els.branchOrderTenantHint.hidden, false);
});

test('a load clears the error left by an earlier failure', async () => {
  const p = setup();
  p.script(fail('boom', 500));
  await p.editor.load();
  assert.equal(p.els.branchOrderError.hidden, false);
  await p.load();
  assert.equal(p.els.branchOrderError.hidden, true);
  assert.equal(p.els.branchOrderError.textContent, '');
});

test('a reload drops an unsaved reorder in favour of the server order', async () => {
  const p = setup();
  await p.load();
  p.move(0, 1);
  await p.load();
  assert.equal(p.editor.dirty, false);
  assert.deepEqual(p.titles(), ['Alpha', 'Beta', 'Gamma']);
});

test('before bind the page is inert and building the editor makes no request', async () => {
  const p = setup({ bind: false });
  assert.equal(p.log.length, 0);
  await p.load();
  p.move(0, 1);
  p.click(p.els.branchOrderSave);
  await settle();
  assert.equal(p.puts().length, 0);
  assert.equal(p.editor.dirty, false);
});

test('save and reset are wired by bind: each sends its own request', async () => {
  const p = setup();
  await p.load(branches(true));
  p.script(ok({}), ok(branches(true)), ok({}), ok(branches(false)));
  p.move(0, 1);
  p.click(p.els.branchOrderSave);
  await settle();
  p.click(p.els.branchOrderReset);
  await settle();
  assert.deepEqual(p.puts().map((entry) => entry[2]), [{ company_ids: [22, 11, 33] }, { company_ids: [] }]);
});
