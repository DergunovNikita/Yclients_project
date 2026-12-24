import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';

const { PLAN_SETTINGS_IDS, createEnv, elementsById, fail, ok, tick, typeInto } = await import('./helpers/dom-env.mjs');
const { createPlanSettingsEditor } = await import('../src/planSettingsEditor.js');

const PATH = '/dashboard/plan/settings';
const GET = `GET ${PATH}`;
const POST = `POST ${PATH}`;

function monthData(month = '2026-12', edit = () => {}) {
  const data = {
    month,
    groups: [],
    last_saved_at: null,
    branches: [{
      company_id: 7, company_title: 'Alpha', cosmo_pct: 10, opz_pct: 20, cosmo_price: 300, group_pcts: {},
    }],
    staff: [
      { company_id: 7, staff_id: 11, staff_name: 'Ann', staff_category: 'barber', clients: 40, avg_check_total: 3000 },
      {
        company_id: 7, staff_id: 12, staff_name: 'Di', staff_category: 'administrator',
        clients: 30, reviews_qty: 8, cosmo_qty: 4, extra_services_qty: 12, extra_services_pct: 40,
      },
    ],
  };
  edit(data);
  return { data };
}

let env;
afterEach(async () => {
  await env?.close();
  env = null;
});

// What main.js does: builds the editor over the page and binds its listeners once.
function setup(options) {
  env = createEnv(options);
  const els = elementsById(env.window.document, PLAN_SETTINGS_IDS);
  const editor = env.attach(createPlanSettingsEditor({ els, host: env.host }));
  editor.bind();
  const input = (selector) => env.window.document.querySelector(selector);
  const branchCell = (field) => input(`input[data-plan-branch][data-company-id="7"][data-field="${field}"]`);
  const staffCell = (staffId, field) => input(`input[data-plan-staff][data-staff-id="${staffId}"][data-field="${field}"]`);
  const type = (cell, value) => typeInto(env.window, cell, value);
  const click = (element) => element.dispatchEvent(new env.window.Event('click', { bubbles: true }));
  const change = (element) => element.dispatchEvent(new env.window.Event('change', { bubbles: true }));
  const load = async (month = '2026-12', response = monthData(month)) => {
    env.script(GET, ok(response));
    await editor.load({ month });
  };
  return { els, editor, branchCell, staffCell, type, click, change, load };
}

test('typing into a plan cell marks the editor dirty, and discard puts the saved values back and clears it', async () => {
  const page = setup();
  await page.load();
  assert.equal(page.editor.dirty, false);

  page.type(page.branchCell('cosmo_pct'), '55');
  page.type(page.staffCell(11, 'clients'), '99');
  assert.equal(page.editor.dirty, true);

  page.editor.discard();
  assert.equal(page.editor.dirty, false);
  assert.equal(page.branchCell('cosmo_pct').value, '10');
  assert.equal(page.staffCell(11, 'clients').value, '40');
});

test('save posts exactly what is in the form: branch cells and the staff cells of each category', async () => {
  const page = setup();
  await page.load();
  page.type(page.branchCell('opz_pct'), '25');
  page.type(page.staffCell(11, 'avg_check_total'), '3500');
  page.type(page.staffCell(12, 'reviews_qty'), '9');
  env.script(POST, ok(monthData()));

  await page.editor.save();

  assert.deepEqual(env.posted(PATH), [{
    month: '2026-12',
    branches: [{ company_id: 7, group_pcts: {}, cosmo_pct: '10', opz_pct: '25', cosmo_price: '300' }],
    staff: [
      {
        company_id: 7, staff_id: 11, staff_category: 'barber', clients: '40', avg_check_total: '3500',
        reviews_qty: null, cosmo_qty: null, extra_services_qty: null, extra_services_pct: null,
      },
      {
        company_id: 7, staff_id: 12, staff_category: 'administrator', clients: '30', avg_check_total: null,
        reviews_qty: '9', cosmo_qty: '4', extra_services_qty: '12', extra_services_pct: '40',
      },
    ],
  }]);
});

test('a save refused with 409 re-reads the month, drops the draft, leaves the editor clean and shows the conflict',
  async () => {
    const page = setup();
    await page.load();
    page.type(page.branchCell('cosmo_pct'), '77');
    env.runDraftTimers();
    assert.ok(env.window.sessionStorage.length > 0, 'the typed value was drafted');
    env.script(POST, fail('conflict', 409));
    // The other person's save left these cells as they were, so a surviving draft would fit and be put back.
    env.script(GET, ok(monthData()));

    await page.editor.save();

    assert.equal(env.window.sessionStorage.length, 0);
    assert.equal(page.editor.dirty, false);
    assert.equal(page.branchCell('cosmo_pct').value, '10');
    const names = env.log.map((entry) => entry[0]);
    assert.ok(names.indexOf('postJson') < names.lastIndexOf('fetchJson'), 'the month is re-read after the refusal');
    const errors = env.calls('showError');
    assert.equal(errors.length, 1);
    assert.equal(errors[0][2].retry, false, 'the conflict is a message, not a retry');
  });

test('a response for a month the user already switched away from is not rendered', async () => {
  const page = setup();
  await page.load('2026-12');
  env.script(GET, env.hold);
  const stale = page.editor.load({ month: '2026-11' });
  await tick();
  env.script(GET, ok(monthData('2026-10')));
  await page.editor.load({ month: '2026-10' });
  assert.equal(page.els.planSettingsMonth.value, '2026-10');

  env.release(GET, ok(monthData('2026-11', (data) => { data.branches[0].cosmo_pct = 99; })));

  assert.equal(await stale, false);
  assert.equal(page.els.planSettingsMonth.value, '2026-10');
  assert.equal(page.branchCell('cosmo_pct').value, '10');
});

test('the form is locked while a save is out and unlocked again after a failed save', async () => {
  const page = setup();
  await page.load();
  page.type(page.branchCell('cosmo_pct'), '60');
  env.script(POST, env.hold);

  const saving = page.editor.save();
  await tick();
  assert.equal(page.editor.saving, true);
  assert.equal(page.els.planSettingsBranches.inert, true);
  assert.equal(page.els.planSettingsStaff.inert, true);

  env.release(POST, fail('boom', 500));
  await saving;

  assert.equal(page.editor.saving, false);
  assert.equal(page.editor.loading, false);
  assert.equal(page.els.planSettingsBranches.inert, false);
  assert.equal(page.els.planSettingsStaff.inert, false);
  assert.equal(page.els.planSettingsSave.disabled, false);
  assert.equal(page.editor.dirty, true, 'the typed value is still there to retry');
  assert.equal(env.calls('showError')[0][2].retry, true, 'an ordinary failure offers the retry');
});

test('Save is named as saving while a save is out, not while a month loads', async () => {
  const page = setup();
  const idle = page.els.planSettingsSave.textContent;
  env.script(GET, env.hold);
  const loading = page.editor.load({ month: '2026-12' });
  await tick();
  assert.equal(page.els.planSettingsSave.textContent, idle);
  env.release(GET, ok(monthData('2026-12')));
  await loading;

  page.type(page.branchCell('cosmo_pct'), '60');
  env.script(POST, env.hold);
  const saving = page.editor.save();
  await tick();
  assert.notEqual(page.els.planSettingsSave.textContent, idle);
  env.release(POST, fail('boom', 500));
  await saving;
  assert.equal(page.els.planSettingsSave.textContent, idle);
});

test('a draft typed before a reload comes back dirty over the same server state, and is dropped over changed state',
  async () => {
    const first = setup();
    await first.load();
    first.type(first.branchCell('cosmo_pct'), '61');
    env.runDraftTimers();
    assert.equal(env.window.sessionStorage.length, 1);
    const key = env.window.sessionStorage.key(0);
    const value = env.window.sessionStorage.getItem(key);
    await env.close();

    // The page is reloaded: same tab storage, same server state.
    const same = setup();
    env.window.sessionStorage.setItem(key, value);
    await same.load();
    assert.equal(same.branchCell('cosmo_pct').value, '61');
    assert.equal(same.editor.dirty, true);
    await env.close();

    // The server moved on in the meantime.
    const changed = setup();
    env.window.sessionStorage.setItem(key, value);
    await changed.load('2026-12', monthData('2026-12', (data) => { data.branches[0].cosmo_pct = 11; }));
    assert.equal(changed.branchCell('cosmo_pct').value, '11');
    assert.equal(changed.editor.dirty, false);
    assert.equal(env.window.sessionStorage.length, 0, 'the outdated draft is removed');
  });

test('data copied from the previous month is not written as a draft and a stored draft is not restored over it',
  async () => {
    const page = setup();
    await page.load();
    page.type(page.branchCell('cosmo_pct'), '62');
    env.runDraftTimers();
    assert.equal(env.window.sessionStorage.length, 1);

    env.script(GET, ok(monthData('2026-12', (data) => {
      data.copy_from = '2026-11';
      data.branches[0].cosmo_pct = 15;
    })));
    await page.editor.load({ month: '2026-12', copyFrom: '2026-11', dirty: true });
    assert.equal(page.branchCell('cosmo_pct').value, '15', 'the stored draft was not put over the copy');

    env.window.sessionStorage.clear();
    page.type(page.branchCell('cosmo_pct'), '16');
    env.runDraftTimers();
    assert.equal(env.window.sessionStorage.length, 0, 'typing over a copy is not drafted');
  });

test('switching the month with unsaved edits asks the guard, and staying keeps the edits and the month field',
  async () => {
    const page = setup();
    await page.load('2026-12');
    page.type(page.branchCell('cosmo_pct'), '70');
    page.els.planSettingsMonth.value = '2026-11';
    env.confirmAnswer = false;

    page.change(page.els.planSettingsMonth);
    await tick();

    assert.equal(env.calls('confirmLeave').length, 1);
    assert.equal(env.calls('fetchJson').length, 1, 'no second month was requested');
    assert.equal(page.els.planSettingsMonth.value, '2026-12');
    assert.equal(page.branchCell('cosmo_pct').value, '70');
    assert.equal(page.editor.dirty, true);
  });

test('releaseAbortedLoad lifts a loading flag left by an aborted load, but not while a save is running', async () => {
  const page = setup();
  await page.load();
  env.script(GET, env.hold);
  page.editor.load({ month: '2026-12' });
  await tick();
  assert.equal(page.editor.loading, true);
  page.editor.releaseAbortedLoad();
  assert.equal(page.editor.loading, false);
  assert.equal(page.els.planSettingsSave.disabled, false);

  page.type(page.branchCell('cosmo_pct'), '80');
  env.script(POST, env.hold);
  const saving = page.editor.save();
  await tick();
  assert.equal(page.editor.loading, true);
  page.editor.releaseAbortedLoad();
  assert.equal(page.editor.loading, true, 'the save still owns the flag');
  env.release(POST, ok(monthData()));
  await saving;
});

test('the view is marked loaded before the sync status is awaited, so the loader is not held by it', async () => {
  let releaseSync;
  const page = setup({
    hostOverrides: {
      loadSyncStatus: () => new Promise((resolve) => { releaseSync = resolve; }),
    },
  });
  env.script(GET, ok(monthData()));

  const loading = page.editor.load({ month: '2026-12' });
  await tick();

  assert.deepEqual(env.calls('markViewLoaded'), [['markViewLoaded', 'planSettings']]);
  assert.equal(page.branchCell('cosmo_pct').value, '10');
  releaseSync();
  assert.equal(await loading, true);
});

test('a superseded load does not release the loading flag the newer load still owns', async () => {
  const page = setup();
  await page.load('2026-12');
  env.script(GET, env.hold, env.hold);
  const older = page.editor.load({ month: '2026-11' });
  await tick();
  const newer = page.editor.load({ month: '2026-10' });
  await tick();
  assert.equal(page.editor.loading, true);

  env.release(GET, ok(monthData('2026-11')));
  assert.equal(await older, false);
  assert.equal(page.editor.loading, true, 'the newer load is still out');
  assert.equal(page.els.planSettingsSave.disabled, true);

  env.release(GET, ok(monthData('2026-10')));
  assert.equal(await newer, true);
  assert.equal(page.editor.loading, false);
});

test('a save asked for while a month is loading posts nothing', async () => {
  const page = setup();
  await page.load();
  page.type(page.branchCell('cosmo_pct'), '90');
  env.script(GET, env.hold);
  const loading = page.editor.load({ month: '2026-12' });
  await tick();

  await page.editor.save();

  assert.deepEqual(env.posted(PATH), []);
  env.release(GET, ok(monthData()));
  await loading;
});

test('a save naming a group archived meanwhile re-reads the month, drops the draft and shows one error', async () => {
  const page = setup();
  await page.load();
  page.type(page.branchCell('cosmo_pct'), '77');
  env.runDraftTimers();
  assert.ok(env.window.sessionStorage.length > 0, 'the typed value was drafted');
  env.script(POST, fail('unknown KPI group 5 for company 7', 400));
  env.script(GET, ok(monthData()));

  await page.editor.save();

  const names = env.log.map((entry) => entry[0]);
  assert.ok(names.indexOf('postJson') < names.lastIndexOf('fetchJson'), 'the month is re-read, not retried');
  assert.equal(env.posted(PATH).length, 1);
  assert.equal(env.window.sessionStorage.length, 0);
  assert.equal(page.editor.dirty, false);
  assert.equal(page.branchCell('cosmo_pct').value, '10');
  const errors = env.calls('showError');
  assert.equal(errors.length, 1);
  assert.equal(errors[0][2].retry, false);
});

test('the view is marked loaded only after the stored draft is put back, so the loader never lifts on bare cells',
  async () => {
    const first = setup();
    await first.load();
    first.type(first.branchCell('cosmo_pct'), '61');
    env.runDraftTimers();
    const key = env.window.sessionStorage.key(0);
    const value = env.window.sessionStorage.getItem(key);
    await env.close();

    const seen = [];
    let page;
    page = setup({ hostOverrides: { markViewLoaded: () => seen.push(page.branchCell('cosmo_pct').value) } });
    env.window.sessionStorage.setItem(key, value);
    await page.load();

    assert.deepEqual(seen, ['61']);
  });

test('the four buttons reach their handlers: load, copy previous month, reset, save', async () => {
  const page = setup();
  await page.load('2026-12');
  const click = (element) => page.click(element);
  const reads = () => env.calls('fetchJson');

  env.script(GET, ok(monthData()));
  click(page.els.planSettingsLoad);
  await tick();
  assert.equal(reads().length, 2, 'load');

  env.script(GET, ok(monthData('2026-12', (data) => { data.copy_from = '2026-11'; })));
  click(page.els.planSettingsCopy);
  await tick();
  assert.equal(reads().at(-1)[2].copy_from, '2026-11', 'copy');

  await page.load('2026-12');
  page.type(page.branchCell('cosmo_pct'), '55');
  click(page.els.planSettingsReset);
  assert.equal(page.editor.dirty, false, 'reset');
  assert.equal(page.branchCell('cosmo_pct').value, '10');

  page.type(page.branchCell('cosmo_pct'), '56');
  env.script(POST, ok(monthData()));
  click(page.els.planSettingsSave);
  await tick();
  assert.equal(env.posted(PATH).length, 1, 'save');
});

test('a failed month load puts the picker back on the month whose tables Save writes, and retry still loads the asked one',
  async () => {
    let retry = null;
    const page = setup({ hostOverrides: { showError: (message, options) => { retry = options?.retry; } } });
    await page.load('2026-12');
    env.script(GET, fail('boom', 500));
    page.els.planSettingsMonth.value = '2026-11';

    page.change(page.els.planSettingsMonth);
    await tick();

    assert.equal(page.els.planSettingsMonth.value, '2026-12');

    env.script(GET, ok(monthData('2026-11')));
    await retry();
    assert.equal(env.calls('fetchJson').at(-1)[2].month, '2026-11');
    assert.equal(page.els.planSettingsMonth.value, '2026-11');
  });

test('a month load superseded by a newer one does not put the picker back over the newer choice', async () => {
  const page = setup();
  await page.load('2026-12');
  env.script(GET, env.hold, env.hold);
  page.els.planSettingsMonth.value = '2026-11';
  page.change(page.els.planSettingsMonth);
  await tick();
  page.els.planSettingsMonth.value = '2026-10';
  page.change(page.els.planSettingsMonth);
  await tick();

  env.release(GET, ok(monthData('2026-11')));
  await tick();

  assert.equal(page.els.planSettingsMonth.value, '2026-10');
  env.release(GET, ok(monthData('2026-10')));
  await tick();
});

test('a month picked while a save is out and refused does not stay on the picker over the unsaved tables', async () => {
  const page = setup();
  await page.load('2026-12');
  page.type(page.branchCell('cosmo_pct'), '60');
  env.script(POST, env.hold);
  const saving = page.editor.save();
  await tick();

  page.els.planSettingsMonth.value = '2026-11';
  page.change(page.els.planSettingsMonth);
  await tick();

  assert.equal(page.els.planSettingsMonth.value, '2026-12');
  env.release(POST, fail('boom', 500));
  await saving;
});
