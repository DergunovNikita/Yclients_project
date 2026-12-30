import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';

const { createPage, closePage, elementsById, tick } = await import('./helpers/dom-env.mjs');
const { createAccessMatrixEditor } = await import('../src/accessMatrixEditor.js');

const PATH = '/dashboard/metric-visibility';

const IDS = {
  metricVisibilitySection: 'metric-visibility-section',
  metricVisibilityHead: 'metric-visibility-head',
  metricVisibilityBody: 'metric-visibility-body',
  metricVisibilityError: 'metric-visibility-error',
  metricVisibilitySuccess: 'metric-visibility-success',
  metricVisibilitySaveBtn: 'metric-visibility-save',
  metricVisibilityDiscardBtn: 'metric-visibility-discard',
  floatingSave: 'floating-editor-save',
  floatingSaveButton: 'floating-editor-save-button',
};

// Two roles, two sections; `kpi_groups.manage` needs `services.manage` and is not available to the manager.
function payload() {
  return {
    data: {
      money_metrics: [{ code: 'revenue', label: 'Revenue' }, { code: 'avg_check', label: 'Avg check' }],
      roles: { branch_admin: ['revenue'], manager: [] },
      capability_sections: [{ code: 'reports', label: 'Reports' }, { code: 'editors', label: 'Editors' }],
      capabilities: [
        { code: 'reports.finance', label: 'Finance', section: 'reports', roles: ['branch_admin', 'manager'], requires: [], requires_money: [] },
        { code: 'services.manage', label: 'Services', section: 'editors', roles: ['branch_admin', 'manager'], requires: [], requires_money: [] },
        { code: 'kpi_groups.manage', label: 'KPI', section: 'editors', roles: ['branch_admin'], requires: ['services.manage'], requires_money: [] },
      ],
      role_capabilities: {
        branch_admin: { 'reports.finance': true, 'services.manage': true, 'kpi_groups.manage': true },
        manager: { 'reports.finance': false, 'services.manage': false },
      },
    },
  };
}

let page;
afterEach(async () => {
  if (page) await closePage(page.window);
  page = null;
});

// What admin.js does: builds the editor over the page and binds it. Requests are answered from per-call queues.
function setup({ canManage = true, demo = false } = {}) {
  const window = createPage('admin.html');
  const document = window.document;
  const els = elementsById(document, IDS);
  const state = { tenantOk: true, demo };
  const log = [];
  const queue = [];
  const authFetch = (path, options) => {
    log.push([options?.method || 'GET', path, options?.body ? JSON.parse(options.body) : null]);
    const next = queue.shift();
    if (!next) throw new Error(`no scripted answer for ${options?.method || 'GET'} ${path}`);
    if (next.hold) return new Promise((resolve, reject) => { page.held.push({ resolve, reject }); });
    if (next.error) return Promise.reject(Object.assign(new Error(next.error), { status: 500 }));
    return Promise.resolve(next.ok);
  };
  const editor = createAccessMatrixEditor({
    els,
    host: {
      authFetch,
      withLoader: async (name, load) => load(),
      tenantGuard: () => {
        const was = state.tenantOk;
        return () => was && state.tenantOk;
      },
      canManage: () => canManage,
      accessRowLabel: (row) => row.label || row.code,
      accessSectionLabel: (section) => section.label || section.code,
      isDemo: () => state.demo,
    },
  });
  editor.bind();
  const box = (role, code, kind = 'capability') =>
    document.querySelector(`input[data-mv-role="${role}"][data-mv-kind="${kind}"][data-mv-code="${code}"]`);
  const tick_ = (input, value) => {
    input.checked = value;
    input.dispatchEvent(new window.Event('change', { bubbles: true }));
  };
  const click = (el) => el.dispatchEvent(new window.Event('click', { bubbles: true }));
  const sent = () => log.filter((entry) => entry[0] === 'PUT');
  const allInputs = () => [...document.querySelectorAll('input[data-mv-role]')];
  page = { window, held: [] };
  return {
    els, editor, state, log, queue, box, tick: tick_, click, sent, allInputs,
    script: (...answers) => queue.push(...answers),
    release: (value) => page.held.shift().resolve(value),
    load: async (data = payload()) => {
      queue.push({ ok: data });
      await editor.load();
    },
  };
}

const OK = { ok: { data: { ok: true } } };

test('ticking a box makes the editor dirty and enables save and discard; unticking it back makes it clean', async () => {
  const p = setup();
  await p.load();
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.metricVisibilitySaveBtn.disabled, true);
  p.tick(p.box('manager', 'avg_check', 'money'), true);
  assert.equal(p.editor.dirty, true);
  assert.equal(p.els.metricVisibilitySaveBtn.disabled, false);
  assert.equal(p.els.metricVisibilityDiscardBtn.disabled, false);
  p.tick(p.box('manager', 'avg_check', 'money'), false);
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.metricVisibilitySaveBtn.disabled, true);
  assert.equal(p.els.metricVisibilityDiscardBtn.disabled, true);
});

test('a dependent box is disabled while its prerequisite is off and keeps its own value', async () => {
  const p = setup();
  await p.load();
  const kpi = () => p.box('branch_admin', 'kpi_groups.manage');
  assert.equal(kpi().disabled, false);
  assert.equal(kpi().checked, true);
  p.tick(p.box('branch_admin', 'services.manage'), false);
  assert.equal(kpi().disabled, true);
  assert.equal(kpi().checked, false);
  p.tick(p.box('branch_admin', 'services.manage'), true);
  assert.equal(kpi().disabled, false);
  assert.equal(kpi().checked, true);
  assert.equal(p.editor.dirty, false);
});

test('a role without the capability gets no checkbox', async () => {
  const p = setup();
  await p.load();
  assert.equal(p.box('manager', 'kpi_groups.manage'), null);
  assert.ok(p.box('branch_admin', 'kpi_groups.manage'), 'the capable role keeps its box');
});

// The one switch that opens clients' names and phones, as the server sends it: administrators may be given it (off
// until the owner ticks it), barbers never.
function clientListsPayload() {
  return {
    data: {
      money_metrics: [{ code: 'cosmo_sum', label: 'Cosmo' }],
      roles: { manager: [], admin: ['cosmo_sum'], barber: [] },
      capability_sections: [{ code: 'reports', label: 'Reports' }, { code: 'clients', label: 'Clients' }],
      capabilities: [
        { code: 'reports.team', label: 'Team', section: 'reports', roles: ['manager', 'admin', 'barber'], requires: [], requires_money: [] },
        { code: 'clients.lists', label: 'Lists', section: 'clients', roles: ['manager', 'admin'], requires: [], requires_money: [] },
      ],
      role_capabilities: {
        manager: { 'reports.team': true, 'clients.lists': true },
        admin: { 'reports.team': true, 'clients.lists': false },
        barber: { 'reports.team': true },
      },
    },
  };
}

test('the client lists have a box for administrators and none for barbers; ticking it saves the administrators alone', async () => {
  const p = setup();
  await p.load(clientListsPayload());
  assert.equal(p.box('barber', 'clients.lists') === null, true, 'a barber must have no box to tick');
  const box = p.box('admin', 'clients.lists');
  assert.deepEqual([box.checked, box.disabled], [false, false]);
  p.tick(box, true);
  p.script(OK, { ok: clientListsPayload() });
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  await tick();
  assert.deepEqual(p.sent().map((entry) => entry[2]), [
    { role: 'admin', visible_codes: ['cosmo_sum'], capabilities: { 'reports.team': true, 'clients.lists': true } },
  ]);
});

test('save sends one PUT per changed role in order with the right bodies, then re-reads the table', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.tick(p.box('branch_admin', 'avg_check', 'money'), true);
  p.script(OK, OK, { ok: payload() });
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  await tick();
  assert.deepEqual(p.sent().map((entry) => entry[2]), [
    { role: 'branch_admin', visible_codes: ['revenue', 'avg_check'] },
    { role: 'manager', visible_codes: ['revenue'] },
  ]);
  assert.deepEqual(p.log.map((entry) => entry[0]), ['GET', 'PUT', 'PUT', 'GET']);
});

test('save sends nothing when the table is clean', async () => {
  const p = setup();
  await p.load();
  p.click(p.els.metricVisibilitySaveBtn);
  p.click(p.els.floatingSaveButton);
  await tick();
  assert.equal(p.log.length, 1, 'only the initial read, no PUT and no re-read');
  assert.equal(p.els.metricVisibilityError.hidden, true);
});

test('a second save while saving sends nothing', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.script({ hold: true });
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  p.click(p.els.floatingSaveButton);
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  assert.equal(p.sent().length, 1);
  p.script({ ok: payload() });
  p.release(OK.ok);
  await tick();
  await tick();
});

test('while saving every box is locked and both buttons are disabled; afterwards the table is re-read and unlocked', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.script({ hold: true });
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  assert.equal(p.editor.saving, true);
  assert.equal(p.allInputs().every((input) => input.disabled), true);
  assert.equal(p.els.metricVisibilitySaveBtn.disabled, true);
  assert.equal(p.els.metricVisibilityDiscardBtn.disabled, true);
  assert.equal(p.els.floatingSaveButton.disabled, true);
  const saved = payload();
  saved.data.roles.manager = ['revenue'];
  p.script({ ok: saved });
  p.release(OK.ok);
  await tick();
  await tick();
  assert.equal(p.editor.saving, false);
  assert.equal(p.log.at(-1)[0], 'GET');
  assert.equal(p.box('manager', 'revenue', 'money').checked, true);
  assert.equal(p.box('manager', 'revenue', 'money').disabled, false);
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.metricVisibilitySuccess.hidden, false);
});

test('a failing PUT still re-reads the table, reports the error once and no success; saved roles are not re-sent', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('branch_admin', 'avg_check', 'money'), true);
  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.script(OK, { error: 'boom-failure' }, { ok: payload() });
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  await tick();
  assert.equal(p.sent().length, 2);
  assert.equal(p.log.at(-1)[0], 'GET');
  assert.equal(p.els.metricVisibilityError.hidden, false);
  assert.equal(p.els.metricVisibilityError.textContent.split('boom-failure').length - 1, 1);
  assert.equal(p.els.metricVisibilitySuccess.hidden, true);
  assert.equal(p.editor.saving, false);
});

test('discard returns the boxes to the loaded state and clears dirty', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.tick(p.box('branch_admin', 'services.manage'), false);
  p.click(p.els.metricVisibilityDiscardBtn);
  assert.equal(p.editor.dirty, false);
  assert.equal(p.box('manager', 'revenue', 'money').checked, false);
  assert.equal(p.box('branch_admin', 'services.manage').checked, true);
  assert.equal(p.els.metricVisibilitySaveBtn.disabled, true);
});

test('a load answer that arrives after the tenant was switched is not drawn', async () => {
  const p = setup();
  p.script({ hold: true });
  const loading = p.editor.load();
  await tick();
  p.state.tenantOk = false;
  p.release(payload());
  await loading;
  assert.equal(p.allInputs().length, 0);
  assert.equal(p.editor.dirty, false);
});

test('a user who cannot manage the matrix gets the section hidden and no request', async () => {
  const p = setup({ canManage: false });
  p.els.metricVisibilitySection.hidden = false;
  await p.editor.load();
  assert.equal(p.els.metricVisibilitySection.hidden, true);
  assert.equal(p.log.length, 0);
});

test('the floating save dock shows for a dirty table, but never for the demo user', async () => {
  const real = setup();
  await real.load();
  real.tick(real.box('manager', 'revenue', 'money'), true);
  assert.equal(real.els.floatingSave.hidden, false);
  await closePage(page.window);

  const demo = setup({ demo: true });
  await demo.load();
  demo.tick(demo.box('manager', 'revenue', 'money'), true);
  assert.equal(demo.editor.dirty, true);
  assert.equal(demo.els.floatingSave.hidden, true);
});

test('bind() wires the box change, save, floating save and discard', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('manager', 'revenue', 'money'), true);
  assert.equal(p.editor.dirty, true, 'box change');

  p.click(p.els.metricVisibilityDiscardBtn);
  assert.equal(p.editor.dirty, false, 'discard');

  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.script(OK, { ok: payload() });
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  await tick();
  assert.equal(p.sent().length, 1, 'save button');

  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.script(OK, { ok: payload() });
  p.click(p.els.floatingSaveButton);
  await tick();
  await tick();
  assert.equal(p.sent().length, 2, 'floating save');
});

test('reset() empties the table and the state: the old tenant cannot be ticked or saved while the new one loads', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('manager', 'revenue', 'money'), true);
  assert.equal(p.editor.dirty, true);
  p.editor.reset();
  assert.equal(p.allInputs().length, 0, 'no box of the old tenant stays on the page');
  assert.equal(p.editor.dirty, false);
  assert.equal(p.els.metricVisibilitySaveBtn.disabled, true);
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  assert.equal(p.sent().length, 0);
});

test('discard hides the old error, and a manager sees the section again once the load starts', async () => {
  const p = setup();
  await p.load();
  p.tick(p.box('manager', 'revenue', 'money'), true);
  p.script({ error: 'boom-failure' }, { ok: payload() });
  p.click(p.els.metricVisibilitySaveBtn);
  await tick();
  await tick();
  assert.equal(p.els.metricVisibilityError.hidden, false);
  p.click(p.els.metricVisibilityDiscardBtn);
  assert.equal(p.els.metricVisibilityError.hidden, true);

  p.els.metricVisibilitySection.hidden = true;
  await p.load();
  assert.equal(p.els.metricVisibilitySection.hidden, false);
});
