import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';

globalThis.localStorage = { getItem: () => 'ru' };

const { createManualEditors } = await import('../src/manualEditors.js');
const { selectedValues } = await import('../src/multiSelect.js');
const { createUnsavedChangesGuard, editorIsDirty, editorIsSaving } = await import('../src/unsavedChanges.js');
const {
  DAILY_BEFORE_START, DAILY_ROWS, DAILY_ROWS_NO_MONEY, MONTHLY_FUTURE, MONTHLY_ROWS, OPZ_ROWS, REVIEW_ROWS, makeEnv,
} = await import('./helpers/manual-editor-env.mjs');

// What main.js does around the editors: the guard asks the active view's editor.
function createImpl(env, hostOverrides = {}) {
  let activeView = 'overview';
  let editors;
  const guard = createUnsavedChangesGuard({
    isDirty: () => editorIsDirty(editors.byView, activeView),
    isBlocked: () => editorIsSaving(editors.byView, activeView),
    confirmLeave: env.host.confirmLeave,
    onDiscard: () => editors.byView[activeView]?.discard(),
  });
  editors = createManualEditors({
    els: env.els,
    filterEls: env.filterEls,
    host: { ...env.host, ...hostOverrides, guard, filterDropdowns: env.customFilterDropdowns },
  });
  env.probe = () => ({
    review: { dirty: editors.review.dirty, saving: editors.review.saving },
    opz: { dirty: editors.opz.dirty, saving: editors.opz.saving },
    yandex: { dirty: editors.yandex.dirty, saving: editors.yandex.saving },
    monthly: { dirty: editors.monthly.dirty, saving: editors.monthly.saving },
  });
  return {
    editors,
    setActiveView: (view) => { activeView = view; },
    discard: () => editors.byView[activeView]?.discard(),
  };
}

const ok = (value) => ({ ok: structuredClone(value) });
const fail = (message, status, apiStatus) => ({ error: { message, status, apiStatus } });
const tick = () => new Promise((resolve) => { setImmediate(resolve); });
const withRows = (source, edit) => {
  const copy = structuredClone(source);
  edit(copy.data.rows);
  return copy;
};

const REVIEW = {
  view: 'reviewFacts',
  get: 'GET /dashboard/plan/reviews_fact',
  post: 'POST /dashboard/plan/reviews_fact',
  path: '/dashboard/plan/reviews_fact',
  rows: REVIEW_ROWS,
  filter: (env) => env.filterEls.reviewFacts,
  container: (env) => env.els.reviewFactEditor,
  save: (env) => env.els.reviewFactSave,
  state: (env) => env.probe().review,
};
const OPZ = {
  view: 'opzFacts',
  get: 'GET /dashboard/plan/opz_fact',
  post: 'POST /dashboard/plan/opz_fact',
  path: '/dashboard/plan/opz_fact',
  rows: OPZ_ROWS,
  filter: (env) => env.filterEls.opzFacts,
  container: (env) => env.els.opzFactEditor,
  save: (env) => env.els.opzFactSave,
  state: (env) => env.probe().opz,
};
const MONTHLY_PATH = '/dashboard/payments/yandex_pay';
const MONTHLY_GET = `GET ${MONTHLY_PATH}`;
const MONTHLY_POST = `POST ${MONTHLY_PATH}`;
const DAILY = {
  view: 'yandexPayFacts',
  get: 'GET /dashboard/payments/yandex_pay_daily',
  post: 'POST /dashboard/payments/yandex_pay_daily',
  path: '/dashboard/payments/yandex_pay_daily',
  rows: DAILY_ROWS,
  filter: (env) => env.filterEls.yandexPay,
  container: (env) => env.els.yandexPayEditor,
  save: (env) => env.els.yandexPaySave,
  state: (env) => env.probe().yandex,
};

// What the page did, read off the log of the fake host.
const posts = (env) => env.log.filter((entry) => entry[0] === 'postJson').map(([, path, body]) => ({ path, body }));
const gets = (env) => env.log.filter((entry) => entry[0] === 'fetchJson').map(([, path, params]) => ({ path, params }));
const errors = (env) => env.log.filter((entry) => entry[0] === 'showError')
  .map(([, message, options]) => ({ message, ...options }));
const cells = (container) => container.parsed.inputs.map((input) => input.value);

const envs = [];
afterEach(() => {
  // An unscripted request would be caught by the editor and shown as an error; none of these scenarios may hit one.
  for (const env of envs.splice(0)) {
    assert.deepEqual(errors(env).filter((error) => /no scripted response/.test(error.message)), []);
    assert.equal(env.log.some((entry) => entry[0] === 'SCENARIO THREW'), false);
  }
});

function page(spec, hostOverrides) {
  const env = makeEnv();
  envs.push(env);
  const impl = createImpl(env, hostOverrides);
  return { env, impl, spec };
}

async function type(container, index, value) {
  const input = container.parsed.inputs[index];
  input.value = value;
  await container.dispatch('input', { target: input });
}

// A multiple select takes the list of chosen values, a plain picker its value.
async function change(element, value) {
  if (element.options) element.choose(value);
  else element.value = value;
  await element.dispatch('change');
}

async function open(spec, hostOverrides) {
  const ctx = page(spec, hostOverrides);
  ctx.impl.setActiveView(spec.view);
  ctx.env.script(spec.get, ok(spec.rows));
  await spec.filter(ctx.env).load.dispatch('click');
  return ctx;
}

const REVIEW_LOADED = ['5', '', '7'];

test('review: every row is posted with the value the last response showed, and the saved rows replace the cells', async () => {
  const { env } = await open(REVIEW);
  const editor = REVIEW.container(env);
  assert.deepEqual(cells(editor), REVIEW_LOADED);
  assert.deepEqual(REVIEW.state(env), { dirty: false, saving: false });

  await type(editor, 0, '8');
  await type(editor, 1, '1,5');
  assert.equal(REVIEW.state(env).dirty, true);

  env.script(REVIEW.post, ok(withRows(REVIEW.rows, (rows) => { rows[0].value = 8; rows[1].value = 2; })));
  await REVIEW.save(env).dispatch('click');

  assert.deepEqual(posts(env), [{
    path: REVIEW.path,
    body: {
      day: '2026-09-15',
      company_ids: null,
      staff_ids: null,
      items: [
        { company_id: 1, staff_id: 10, value: 8, previous_value: 5 },
        { company_id: 1, staff_id: 11, value: 1.5, previous_value: null },
        { company_id: 2, staff_id: 12, value: 7, previous_value: 7 },
      ],
    },
  }]);
  assert.deepEqual(cells(editor), ['8', '2', '7'], 'the response is what the table shows now');
  assert.deepEqual(REVIEW.state(env), { dirty: false, saving: false });
  assert.deepEqual(errors(env), []);

  // The next save carries the saved values as the baseline.
  env.script(REVIEW.post, ok(REVIEW.rows));
  await type(editor, 2, '9');
  await REVIEW.save(env).dispatch('click');
  assert.deepEqual(posts(env)[1].body.items.map((item) => item.previous_value), [8, 2, 7]);
});

test('review: after a day change whose reload failed, every save still goes to the day the rows came from', async () => {
  const { env } = await open(REVIEW);
  const editor = REVIEW.container(env);
  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  await change(REVIEW.filter(env).day, '2026-09-16');
  assert.deepEqual(cells(editor), REVIEW_LOADED, 'the rows of the loaded day stay');

  env.script(REVIEW.post, ok(REVIEW.rows));
  await type(editor, 0, '8');
  await REVIEW.save(env).dispatch('click');
  env.script(REVIEW.post, ok(REVIEW.rows));
  await type(editor, 0, '9');
  await REVIEW.save(env).dispatch('click');

  assert.deepEqual(posts(env).map((post) => post.body.day), ['2026-09-15', '2026-09-15']);
});

test('review: a cleared cell is posted as null, never as zero', async () => {
  const { env } = await open(REVIEW);
  await type(REVIEW.container(env), 0, '');
  env.script(REVIEW.post, ok(REVIEW.rows));
  await REVIEW.save(env).dispatch('click');
  assert.deepEqual(posts(env)[0].body.items.map((item) => [item.value, item.previous_value]), [[null, 5], [null, null], [7, 7]]);
});

test('review: a negative or unreadable cell sends nothing, keeps the draft and says so', async () => {
  const { env } = await open(REVIEW);
  const editor = REVIEW.container(env);
  await type(editor, 0, '-1');
  await REVIEW.save(env).dispatch('click');
  assert.deepEqual(posts(env), []);
  assert.equal(errors(env).length, 1);

  await type(editor, 0, '5');
  await type(editor, 2, 'abc');
  await REVIEW.save(env).dispatch('click');
  assert.deepEqual(posts(env), []);
  assert.equal(errors(env).length, 2);
  assert.equal(editor.parsed.inputs[2].value, 'abc');
  assert.equal(REVIEW.state(env).dirty, true);

  // The refusal comes with a retry that works once the cell is fixed.
  await type(editor, 2, '7');
  env.script(REVIEW.post, ok(REVIEW.rows));
  await env.lastRetry();
  assert.equal(posts(env).length, 1);
});

test('review: when someone else saved first (409), their value wins and what was typed is dropped', async () => {
  const { env } = await open(REVIEW);
  const editor = REVIEW.container(env);
  await type(editor, 0, '9');
  env.script(REVIEW.post, fail('stale', 409));
  env.script(REVIEW.get, ok(withRows(REVIEW.rows, (rows) => { rows[0].value = 6; })));
  await REVIEW.save(env).dispatch('click');

  assert.equal(posts(env).length, 1);
  assert.equal(gets(env).length, 2, 'the editor reloads after the conflict');
  assert.deepEqual(cells(editor), ['6', '', '7']);
  assert.deepEqual(REVIEW.state(env), { dirty: false, saving: false });
  assert.equal(errors(env).length, 1);
  assert.equal(errors(env)[0].retry, false, 'the conflict is explained, not offered as a retry');
});

test('review: a 409 whose reload fails keeps the draft and offers a retry that reloads', async () => {
  const { env } = await open(REVIEW);
  const editor = REVIEW.container(env);
  await type(editor, 0, '9');
  env.script(REVIEW.post, fail('stale', 409));
  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  await REVIEW.save(env).dispatch('click');

  assert.deepEqual(errors(env).map(({ message, retry }) => [message, retry]), [['down', true]]);
  assert.equal(editor.parsed.inputs[0].value, '9');
  assert.equal(REVIEW.state(env).dirty, true);

  env.script(REVIEW.get, ok(REVIEW.rows));
  await env.lastRetry();
  assert.deepEqual(cells(editor), REVIEW_LOADED);
  assert.equal(REVIEW.state(env).dirty, false);
});

test('review: a server error keeps the draft, and the retry posts the same body again', async () => {
  const { env } = await open(REVIEW);
  const editor = REVIEW.container(env);
  await type(editor, 0, '9');
  env.script(REVIEW.post, fail('Server error', 500, 'server_error'));
  await REVIEW.save(env).dispatch('click');

  assert.deepEqual(errors(env).map(({ message, retry }) => [message, retry]), [['Server error', true]]);
  assert.equal(editor.parsed.inputs[0].value, '9');
  assert.equal(REVIEW.state(env).dirty, true);
  assert.equal(REVIEW.state(env).saving, false);

  env.script(REVIEW.post, ok(withRows(REVIEW.rows, (rows) => { rows[0].value = 9; })));
  await env.lastRetry();
  assert.equal(posts(env).length, 2);
  assert.deepEqual(posts(env)[1].body, posts(env)[0].body);
  assert.deepEqual(REVIEW.state(env), { dirty: false, saving: false });
});

test('review: a second click while the save is in flight sends nothing, and the editor is locked until it ends', async () => {
  const { env } = await open(REVIEW);
  await type(REVIEW.container(env), 0, '9');
  env.script(REVIEW.post, { hold: true });
  const first = REVIEW.save(env).dispatch('click');
  await tick();
  const second = REVIEW.save(env).dispatch('click');
  await tick();

  assert.equal(REVIEW.state(env).saving, true);
  assert.equal(REVIEW.save(env).disabled, true);
  assert.equal(REVIEW.container(env).inert, true);
  assert.equal(posts(env).length, 1);

  env.release(REVIEW.post, ok(withRows(REVIEW.rows, (rows) => { rows[0].value = 9; })));
  await Promise.all([first, second]);
  assert.equal(posts(env).length, 1);
  assert.deepEqual(REVIEW.state(env), { dirty: false, saving: false });
  assert.equal(REVIEW.container(env).inert, false);
  assert.deepEqual(cells(REVIEW.container(env)), ['9', '', '7']);
});

test('review: while another day loads, the rows on screen are locked and a Save sends nothing into their day', async () => {
  const { env, impl } = await open(REVIEW);
  const editor = REVIEW.container(env);
  env.script(REVIEW.get, { hold: true });
  const switching = change(REVIEW.filter(env).day, '2026-09-16');
  await tick();

  assert.equal(impl.editors.review.loading, true, 'the floating Save reads this flag');
  assert.equal(editor.inert, true);
  assert.equal(REVIEW.save(env).disabled, true);
  await REVIEW.save(env).dispatch('click');
  assert.deepEqual(posts(env), []);

  env.release(REVIEW.get, ok(withRows(REVIEW.rows, (rows) => { rows[0].value = 1; })));
  await switching;
  assert.equal(impl.editors.review.loading, false);
  assert.equal(editor.inert, false);
  assert.deepEqual(cells(editor), ['1', '', '7']);
  env.script(REVIEW.post, ok(REVIEW.rows));
  await type(editor, 0, '2');
  await REVIEW.save(env).dispatch('click');
  assert.deepEqual(posts(env).map((post) => post.body.day), ['2026-09-16']);
});

test('review: a superseded day load that settles first does not unlock the rows while the newer one is out', async () => {
  const { env, impl } = await open(REVIEW);
  const editor = REVIEW.container(env);
  env.script(REVIEW.get, { hold: true }, { hold: true });
  const older = change(REVIEW.filter(env).day, '2026-09-16');
  await tick();
  const newer = change(REVIEW.filter(env).day, '2026-09-17');
  await tick();

  env.release(REVIEW.get, fail('aborted', 0, 'superseded'));
  await older;
  assert.equal(impl.editors.review.loading, true);
  assert.equal(editor.inert, true);
  assert.equal(REVIEW.save(env).disabled, true);

  env.release(REVIEW.get, ok(REVIEW.rows));
  await newer;
  assert.equal(impl.editors.review.loading, false);
  assert.equal(editor.inert, false);
});

test('review: declining the unsaved-changes dialog puts the pickers back and loads nothing; accepting loads the new scope', async () => {
  const { env } = await open(REVIEW);
  const filter = REVIEW.filter(env);
  await type(REVIEW.container(env), 0, '8');

  env.confirmAnswer = false;
  await change(filter.day, '2026-09-14');
  await change(filter.branch, ['2']);
  await change(filter.staff, ['12']);
  await filter.load.dispatch('click');
  assert.equal(env.confirmCalls, 4);
  assert.equal(gets(env).length, 1, 'nothing was loaded');
  assert.deepEqual([filter.day.value, selectedValues(filter.branch), selectedValues(filter.staff)], ['2026-09-15', [], []]);
  assert.equal(REVIEW.container(env).parsed.inputs[0].value, '8', 'the draft is still there');
  assert.equal(REVIEW.state(env).dirty, true);

  env.confirmAnswer = true;
  env.script(REVIEW.get, ok(REVIEW.rows));
  await change(filter.day, '2026-09-14');
  assert.deepEqual(gets(env).at(-1).params, { day: '2026-09-14', company_ids: '', staff_ids: '' });
  assert.equal(filter.day.value, '2026-09-14');
  assert.deepEqual(cells(REVIEW.container(env)), REVIEW_LOADED, 'the draft was given up');
  assert.equal(REVIEW.state(env).dirty, false);
});

test('review: while a save is in flight the pickers cannot be moved, and no dialog is asked', async () => {
  const { env } = await open(REVIEW);
  await type(REVIEW.container(env), 0, '8');
  env.script(REVIEW.post, { hold: true });
  const saving = REVIEW.save(env).dispatch('click');
  await tick();
  await change(REVIEW.filter(env).branch, ['1']);

  assert.deepEqual(selectedValues(REVIEW.filter(env).branch), [], 'back where the rows came from');
  assert.equal(gets(env).length, 1);
  assert.equal(env.confirmCalls, 0);

  env.release(REVIEW.post, ok(REVIEW.rows));
  await saving;
});

test('review: a clean editor follows every picker with the right query', async () => {
  const { env } = await open(REVIEW);
  const filter = REVIEW.filter(env);
  for (const [picker, value] of [[filter.day, '2026-09-13'], [filter.branch, ['1']], [filter.staff, ['10']]]) {
    env.script(REVIEW.get, ok(REVIEW.rows));
    await change(picker, value);
  }
  env.script(REVIEW.get, ok(REVIEW.rows));
  await filter.load.dispatch('click');

  assert.equal(env.confirmCalls, 0);
  assert.deepEqual(gets(env).map((get) => get.params), [
    { day: '2026-09-15', company_ids: '', staff_ids: '' },
    { day: '2026-09-13', company_ids: '', staff_ids: '' },
    { day: '2026-09-13', company_ids: '1', staff_ids: '' },
    { day: '2026-09-13', company_ids: '1', staff_ids: '10' },
    { day: '2026-09-13', company_ids: '1', staff_ids: '10' },
  ]);
});

test('review: a failed load offers a retry; an empty answer leaves nothing to save; stale and superseded answers raise no error', async () => {
  const { env } = page(REVIEW);
  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  const filter = REVIEW.filter(env);
  await filter.load.dispatch('click');
  assert.deepEqual(errors(env).map(({ message, retry }) => [message, retry]), [['down', true]]);

  env.script(REVIEW.get, ok({ data: { rows: [] } }));
  await env.lastRetry();
  assert.deepEqual(cells(REVIEW.container(env)), []);
  assert.equal(REVIEW.save(env).disabled, true);
  const shown = errors(env).length;

  // An answer for a request that is no longer the current one is not reported as loaded and raises no error,
  // and a superseded request (aborted by a newer one) is silent.
  const loadedStates = () => env.log.filter((entry) => entry[0] === 'markViewLoaded').length;
  const loaded = loadedStates();
  assert.notEqual(loaded, 0, 'a drawn view is reported: the next load dims its rows instead of hiding them');
  env.stale.add(env.requestCount + 1);
  env.script(REVIEW.get, ok(REVIEW.rows));
  await filter.load.dispatch('click');
  assert.equal(loadedStates(), loaded);
  assert.equal(errors(env).length, shown);

  env.script(REVIEW.get, fail('gone', 0, 'superseded'));
  await filter.load.dispatch('click');
  assert.equal(errors(env).length, shown);
});

// The refresh button is held by the newest load, which gives it back however it ends; a replaced load leaves it alone.
const loadingStates = (env) => env.log.filter((entry) => entry[0] === 'setFilterLoading').map((entry) => entry[2]);

test('review: a load cancelled by leaving the tab gives the refresh button back and raises no error', async () => {
  // Nothing replaces a cancelled load, so no newer load will ever enable the button it disabled.
  const { env } = page(REVIEW);
  env.stale.add(env.requestCount + 1);
  env.script(REVIEW.get, fail('gone', 0, 'superseded'));
  await REVIEW.filter(env).load.dispatch('click');
  assert.deepEqual(loadingStates(env), [true, false]);
  assert.equal(errors(env).length, 0);
});

test('review: a load cancelled after it drew, while it waits for the sync status, still gives the button back', async () => {
  let openGate;
  const gate = new Promise((resolve) => { openGate = resolve; });
  const { env } = page(REVIEW, { loadSyncStatus: () => gate });
  env.script(REVIEW.get, ok(REVIEW.rows));
  const load = REVIEW.filter(env).load.dispatch('click');
  await tick();
  assert.deepEqual(loadingStates(env), [true]);

  env.stale.add(env.requestCount);
  openGate();
  await load;
  assert.deepEqual(loadingStates(env), [true, false]);
});

test('review: a load replaced by a newer one leaves the button busy until the newer one ends', async () => {
  let openGate;
  const gate = new Promise((resolve) => { openGate = resolve; });
  const { env } = page(REVIEW, { loadSyncStatus: () => gate });
  env.script(REVIEW.get, ok(REVIEW.rows), { hold: true });
  const filter = REVIEW.filter(env);
  const older = filter.load.dispatch('click');
  await tick();
  env.stale.add(env.requestCount);
  const newer = filter.load.dispatch('click');
  await tick();

  openGate();
  await older;
  assert.deepEqual(loadingStates(env), [true, true], 'the older load ended; the newer one still holds the button');
  env.release(REVIEW.get, ok(REVIEW.rows));
  await newer;
  assert.deepEqual(loadingStates(env), [true, true, false]);
});

test('review: discarding restores the loaded values and pickers, and does nothing before the first load', async () => {
  const idle = page(REVIEW);
  idle.impl.setActiveView(REVIEW.view);
  assert.doesNotThrow(() => idle.impl.discard());
  assert.deepEqual(gets(idle.env), []);

  const { env, impl } = await open(REVIEW);
  await type(REVIEW.container(env), 0, '8');
  REVIEW.filter(env).day.value = '2026-09-01';
  impl.discard();
  assert.deepEqual(cells(REVIEW.container(env)), REVIEW_LOADED);
  assert.equal(REVIEW.filter(env).day.value, '2026-09-15');
  assert.equal(REVIEW.state(env).dirty, false);
});

test('opz: the total column previews the typed addition and ignores rows the reports do not count', async () => {
  const { env } = await open(OPZ);
  const editor = OPZ.container(env);
  const totals = () => editor.parsed.inputs.map((input) => input.row.totalCell.textContent);
  assert.deepEqual(totals(), ['29', '15', '0']);

  await type(editor, 0, '10');
  await type(editor, 1, '5');
  // Row 2 (not counted) keeps its current value; row 3 re-previews its stored addition of 2.
  assert.deepEqual(totals(), ['35', '15', '2']);
  assert.equal(OPZ.state(env).dirty, true);
});

test('opz: the save goes to the OPZ endpoint with previous values, and the response replaces the cells', async () => {
  const { env } = await open(OPZ);
  const editor = OPZ.container(env);
  await type(editor, 0, '10');
  env.script(OPZ.post, ok(withRows(OPZ.rows, (rows) => { rows[0].value = 10; })));
  await OPZ.save(env).dispatch('click');

  assert.deepEqual(posts(env), [{
    path: OPZ.path,
    body: {
      day: '2026-09-15',
      company_ids: null,
      staff_ids: null,
      items: [
        { company_id: 1, staff_id: 10, value: 10, previous_value: 4 },
        { company_id: 1, staff_id: 11, value: null, previous_value: null },
        { company_id: 2, staff_id: 12, value: 2, previous_value: 2 },
      ],
    },
  }]);
  assert.deepEqual(cells(editor), ['10', '', '2']);
  assert.deepEqual(OPZ.state(env), { dirty: false, saving: false });
});

test('yandex: every row is posted with the amount the last response showed, and the saved rows replace the cells', async () => {
  const { env } = await open(DAILY);
  const editor = DAILY.container(env);
  assert.deepEqual(cells(editor), ['2000.25', '', '0']);

  await type(editor, 0, '2 100,5');
  await type(editor, 1, '300');
  await type(editor, 2, '');
  env.script(DAILY.post, ok(withRows(DAILY_ROWS, (rows) => {
    rows[0].value = 2100.5;
    rows[1].value = 300;
    rows[2].value = null;
  })));
  await DAILY.save(env).dispatch('click');

  assert.deepEqual(posts(env), [{
    path: DAILY.path,
    body: {
      day: '2026-12-02',
      company_ids: null,
      staff_ids: null,
      items: [
        { company_id: 1, staff_id: 10, value: 2100.5, previous_value: 2000.25 },
        { company_id: 1, staff_id: 11, value: 300, previous_value: null },
        { company_id: 2, staff_id: 12, value: null, previous_value: 0 },
      ],
    },
  }]);
  assert.deepEqual(cells(editor), ['2100.5', '300', '']);
  assert.deepEqual(DAILY.state(env), { dirty: false, saving: false });
});

test('yandex: a typed zero is a zero, an untouched empty cell stays null', async () => {
  const { env } = await open(DAILY);
  await type(DAILY.container(env), 1, '0');
  env.script(DAILY.post, ok(DAILY_ROWS));
  await DAILY.save(env).dispatch('click');
  assert.deepEqual(posts(env)[0].body.items.map((item) => [item.value, item.previous_value]), [
    [2000.25, 2000.25], [0, null], [0, 0],
  ]);
});

test('yandex: an unreadable amount sends nothing, keeps the draft and says so', async () => {
  const { env } = await open(DAILY);
  for (const text of ['12x', '1.234', '-5', '2000000000']) {
    await type(DAILY.container(env), 1, text);
    const before = errors(env).length;
    await DAILY.save(env).dispatch('click');
    assert.equal(errors(env).length, before + 1, text);
    assert.deepEqual(posts(env), [], text);
    assert.equal(DAILY.state(env).dirty, true, text);
  }
});

test('yandex: when someone else saved first (409), their value wins and what was typed is dropped', async () => {
  const { env } = await open(DAILY);
  await type(DAILY.container(env), 0, '2100');
  env.script(DAILY.post, fail('stale', 409));
  env.script(DAILY.get, ok(withRows(DAILY_ROWS, (rows) => { rows[0].value = 7; })));
  await DAILY.save(env).dispatch('click');

  assert.equal(posts(env).length, 1);
  assert.equal(cells(DAILY.container(env))[0], '7');
  assert.deepEqual(DAILY.state(env), { dirty: false, saving: false });
  assert.deepEqual(errors(env).map(({ retry }) => retry), [false]);
});

test('yandex: a role without the money columns edits and saves the same way', async () => {
  const { env } = await open({ ...DAILY, rows: DAILY_ROWS_NO_MONEY });
  await type(DAILY.container(env), 0, '10');
  env.script(DAILY.post, ok(DAILY_ROWS_NO_MONEY));
  await DAILY.save(env).dispatch('click');
  assert.equal(posts(env)[0].body.items[0].value, 10);
});

test('yandex: a day before the daily entry starts has nothing to edit, and the picker cannot go before the start', async () => {
  const { env } = await open({ ...DAILY, rows: DAILY_BEFORE_START });
  assert.equal(cells(DAILY.container(env)).length, 0);
  await DAILY.save(env).dispatch('click');
  assert.deepEqual(posts(env), []);
  assert.equal(DAILY.filter(env).day.min, '2026-12-01');
  assert.equal(env.els.yandexPayFromHint.hidden, false);
});

const monthlyInputs = (env) => env.els.yandexPayMonthlyEditor.parsed.inputs;
const openMonthly = async (response = MONTHLY_ROWS) => {
  const ctx = page({ view: 'yandexPayMonthly' });
  ctx.impl.setActiveView('yandexPayMonthly');
  ctx.env.script(MONTHLY_GET, ok(response));
  await ctx.env.filterEls.yandexPayMonthly.load.dispatch('click');
  return ctx;
};

test('monthly: typing an amount into an empty row proposes the date, and the save posts the amount with its date', async () => {
  const { env } = await openMonthly();
  const editor = env.els.yandexPayMonthlyEditor;
  // inputs: amount, date, amount, date
  assert.deepEqual(cells(editor), ['2000.25', '2026-09-10', '', '']);

  await type(editor, 2, '1 500,5');
  assert.equal(monthlyInputs(env)[3].value, '2026-09-29', 'the date the server would pick');
  await type(editor, 0, '2100');
  assert.equal(monthlyInputs(env)[1].value, '2026-09-10', 'a stored date is left alone');

  env.script(MONTHLY_POST, ok(withRows(MONTHLY_ROWS, (rows) => {
    rows[0].value = 2100;
    rows[1].value = 1500.5;
    rows[1].data_through = '2026-09-29';
  })));
  await env.els.yandexPayMonthlySave.dispatch('click');

  assert.deepEqual(posts(env), [{
    path: MONTHLY_PATH,
    body: {
      month: '2026-09',
      company_ids: null,
      items: [
        {
          company_id: 1, value: 2100, data_through: '2026-09-10',
          previous_value: 2000.25, previous_data_through: '2026-09-10',
        },
        {
          company_id: 2, value: 1500.5, data_through: '2026-09-29',
          previous_value: null, previous_data_through: null,
        },
      ],
    },
  }]);
  assert.deepEqual(cells(editor), ['2100', '2026-09-10', '1500.5', '2026-09-29']);
  assert.deepEqual(env.probe().monthly, { dirty: false, saving: false });
});

test('monthly: emptying an amount empties its date, and every unreadable entry is refused without a request', async () => {
  const { env } = await openMonthly();
  const editor = env.els.yandexPayMonthlyEditor;
  await type(editor, 0, '');
  assert.equal(monthlyInputs(env)[1].value, '', 'no value has no date');

  await type(editor, 2, '10');
  const refuse = async (label) => {
    const before = errors(env).length;
    await env.els.yandexPayMonthlySave.dispatch('click');
    assert.equal(errors(env).length, before + 1, label);
    assert.deepEqual(posts(env), [], label);
  };
  monthlyInputs(env)[3].value = '';
  await editor.dispatch('input', { target: monthlyInputs(env)[3] });
  await refuse('an amount without a date');
  monthlyInputs(env)[3].validity = { badInput: true };
  await refuse('an unreadable date');
  monthlyInputs(env)[3].validity = { badInput: false };
  monthlyInputs(env)[3].value = '2026-08-30';
  await refuse('a date outside the month');
  monthlyInputs(env)[3].value = '2026-09-29';
  for (const [text, label] of [['12x', 'not a number'], ['1.234', 'too many decimals'], ['-5', 'negative']]) {
    await type(editor, 2, text);
    await refuse(label);
  }
  assert.equal(env.probe().monthly.dirty, true, 'the draft survives every refusal');
});

test('monthly: a 409 reloads the editor and the other value wins', async () => {
  const { env } = await openMonthly();
  const editor = env.els.yandexPayMonthlyEditor;
  await type(editor, 0, '2100');
  env.script(MONTHLY_POST, fail('stale', 409));
  env.script(MONTHLY_GET, ok(withRows(MONTHLY_ROWS, (rows) => { rows[0].value = 7; })));
  await env.els.yandexPayMonthlySave.dispatch('click');

  assert.equal(posts(env).length, 1);
  assert.equal(monthlyInputs(env)[0].value, '7');
  assert.deepEqual(env.probe().monthly, { dirty: false, saving: false });
  assert.deepEqual(errors(env).map(({ retry }) => retry), [false]);
});

test('monthly: a month that cannot be edited, or has no branches, cannot be saved', async () => {
  const future = await openMonthly(MONTHLY_FUTURE);
  await future.env.els.yandexPayMonthlySave.dispatch('click');
  assert.deepEqual(posts(future.env), []);
  assert.equal(monthlyInputs(future.env).every((input) => input.disabled), true);

  const empty = await openMonthly({ data: { editable: true, rows: [] } });
  await empty.env.els.yandexPayMonthlySave.dispatch('click');
  assert.deepEqual(posts(empty.env), []);
});

test('monthly: a month the daily entry has taken over points to the daily tab, a not yet begun one does not', async () => {
  const { env } = await openMonthly();
  env.script(MONTHLY_GET, ok(MONTHLY_FUTURE));
  await change(env.filterEls.yandexPayMonthly.month, '2026-12');
  assert.equal(env.els.yandexPayMonthlyDailyHint.hidden, false);
  assert.equal(env.els.yandexPayMonthlyFutureHint.hidden, true);

  env.script(MONTHLY_GET, ok(MONTHLY_FUTURE));
  await change(env.filterEls.yandexPayMonthly.month, '2026-11');
  assert.equal(env.els.yandexPayMonthlyDailyHint.hidden, true);
  assert.equal(env.els.yandexPayMonthlyFutureHint.hidden, false);
});

test('monthly: a half-typed month is put back without a request', async () => {
  const { env } = await openMonthly();
  await change(env.filterEls.yandexPayMonthly.month, '');
  assert.equal(env.filterEls.yandexPayMonthly.month.value, '2026-09');
  assert.equal(gets(env).length, 1);
});

test('a day change rebuilds the pickers only after the unsaved-changes dialog is answered', async () => {
  const env = makeEnv();
  const refilters = [];
  const impl = createImpl(env, {
    refilterForPeriod: async (filter) => {
      env.log.push(['refilterForPeriod', filter.day.id]);
      refilters.push(filter.day.id);
    },
  });
  impl.setActiveView('reviewFacts');
  env.script('GET /dashboard/plan/reviews_fact', { ok: { data: { rows: [{ company_id: 1, staff_id: 10, staff_name: 'Ann', value: 1 }] } } });
  await env.filterEls.reviewFacts.load.dispatch('click');
  env.els.reviewFactEditor.parsed.inputs[0].value = '2';
  await env.els.reviewFactEditor.dispatch('input', { target: env.els.reviewFactEditor.parsed.inputs[0] });

  env.confirmAnswer = false;
  env.filterEls.reviewFacts.day.value = '2026-09-14';
  await env.filterEls.reviewFacts.day.dispatch('change');
  assert.deepEqual(refilters, [], 'declined: nothing was rebuilt for a day the user did not keep');
  assert.equal(env.filterEls.reviewFacts.day.value, '2026-09-15');

  env.confirmAnswer = true;
  env.script('GET /dashboard/plan/reviews_fact', { ok: { data: { rows: [] } } });
  env.filterEls.reviewFacts.day.value = '2026-09-14';
  await env.filterEls.reviewFacts.day.dispatch('change');
  assert.deepEqual(refilters, ['review-day']);
  const order = env.log.map((entry) => entry[0]);
  assert.ok(order.lastIndexOf('refilterForPeriod') < order.lastIndexOf('fetchJson'), 'the lists are rebuilt before the load');
});

test('a day change whose refilter was superseded does not load', async () => {
  const env = makeEnv();
  const impl = createImpl(env, { refilterForPeriod: async () => false });
  impl.setActiveView('opzFacts');
  env.filterEls.opzFacts.day.value = '2026-09-14';
  await env.filterEls.opzFacts.day.dispatch('change');
  assert.equal(env.log.some((entry) => entry[0] === 'fetchJson'), false);
});

test('a row entered as one number for the whole month has no input and is never posted', async () => {
  for (const [spec, month] of [[REVIEW, '2026-09'], [OPZ, '2026-09'], [REVIEW, undefined], [OPZ, undefined]]) {
    const legacyRows = withRows(spec.rows, (rows) => {
      rows[1].editable = false;
      rows[1].legacy_month_value = 34;
      rows[1].value = null;
    });
    legacyRows.data.month = month;
    const { env, impl } = page(spec);
    impl.setActiveView(spec.view);
    env.script(spec.get, ok(legacyRows));
    await spec.filter(env).load.dispatch('click');

    assert.equal(spec.container(env).parsed.inputs.length, 2, `${spec.view}: the legacy row draws no input`);
    env.script(spec.post, ok(legacyRows));
    await type(spec.container(env), 0, '9');
    await spec.save(env).dispatch('click');
    assert.deepEqual(
      posts(env)[0].body.items.map((item) => item.staff_id),
      [10, 12],
      `${spec.view}: only the rows that can be entered go out`,
    );
  }
});

test('a cleared day picker puts the loaded day back without a request', async () => {
  for (const spec of [REVIEW, OPZ]) {
    const { env } = await open(spec);
    await change(spec.filter(env).day, '');
    assert.equal(spec.filter(env).day.value, '2026-09-15');
    assert.equal(gets(env).length, 1);
  }
});

test('several branches and people travel as lists in the query, and a save carries them as arrays', async () => {
  const { env } = await open(REVIEW);
  const filter = REVIEW.filter(env);
  env.script(REVIEW.get, ok(REVIEW.rows));
  await change(filter.branch, ['1', '2']);
  env.script(REVIEW.get, ok(REVIEW.rows));
  await change(filter.staff, ['10', '11']);
  assert.deepEqual(gets(env).at(-1).params, { day: '2026-09-15', company_ids: '1,2', staff_ids: '10,11' });

  await type(REVIEW.container(env), 0, '8');
  env.script(REVIEW.post, ok(REVIEW.rows));
  await REVIEW.save(env).dispatch('click');
  const { body } = posts(env)[0];
  assert.deepEqual([body.company_ids, body.staff_ids], [[1, 2], [10, 11]]);
});

test('declining the dialog restores the whole multiple choice, not only its first entry', async () => {
  const { env } = await open(REVIEW);
  const filter = REVIEW.filter(env);
  env.script(REVIEW.get, ok(REVIEW.rows));
  await change(filter.branch, ['1', '2']);
  await type(REVIEW.container(env), 0, '8');

  env.confirmAnswer = false;
  await change(filter.branch, ['3']);
  assert.deepEqual(selectedValues(filter.branch), ['1', '2']);
});

test('the monthly editor asks for and saves its branch group', async () => {
  const { env } = await openMonthly();
  const filter = env.filterEls.yandexPayMonthly;
  env.script(MONTHLY_GET, ok(MONTHLY_ROWS));
  await change(filter.branch, ['1', '2']);
  assert.deepEqual(gets(env).at(-1).params, { month: '2026-09', company_ids: '1,2' });

  await type(env.els.yandexPayMonthlyEditor, 0, '2100');
  env.script(MONTHLY_POST, ok(MONTHLY_ROWS));
  await env.els.yandexPayMonthlySave.dispatch('click');
  assert.deepEqual(posts(env).at(-1).body.company_ids, [1, 2]);
});

test('review: after a failed day change the picker names the loaded day, and Retry asks for the wanted one', async () => {
  const { env } = await open(REVIEW);
  const filter = REVIEW.filter(env);
  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  await change(filter.day, '2026-09-16');
  assert.equal(filter.day.value, '2026-09-15', 'the rows and Save belong to this day');

  env.script(REVIEW.get, ok(REVIEW.rows));
  await env.lastRetry();
  await tick();
  assert.equal(gets(env).at(-1).params.day, '2026-09-16');
  assert.equal(filter.day.value, '2026-09-16');
});

test('review: Retry of a failed reload does not drop what was typed since without asking', async () => {
  const { env } = await open(REVIEW);
  const filter = REVIEW.filter(env);
  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  await change(filter.branch, ['2']);
  assert.deepEqual(selectedValues(filter.branch), []);
  await type(REVIEW.container(env), 0, '8');

  env.confirmAnswer = false;
  await env.lastRetry();
  await tick();
  assert.equal(env.confirmCalls, 1);
  assert.equal(gets(env).length, 2);
  assert.equal(REVIEW.container(env).parsed.inputs[0].value, '8');
  assert.deepEqual(selectedValues(filter.branch), []);
});

test('review: unreadable text a number input reports as empty is refused, not saved as a deletion or a draft', async () => {
  let draft = null;
  const drafts = {
    schedule: (_id, _scope, collect) => { draft = collect(); },
    read: () => null,
    clear: () => {},
    cancel: () => {},
    showNotice: () => {},
    hideNotice: () => {},
  };
  const { env } = await open(REVIEW, { drafts });
  const editor = REVIEW.container(env);
  editor.parsed.inputs[0].validity = { badInput: true };
  await type(editor, 0, '');
  assert.equal(draft, null, 'the stored value is not remembered as cleared');

  await REVIEW.save(env).dispatch('click');
  assert.deepEqual(posts(env), []);
  assert.equal(errors(env).length, 1);
});

test('review: a year being typed into the day loads nothing and keeps the digits; leaving it unfinished restores', async () => {
  const { env } = await open(REVIEW);
  const filter = REVIEW.filter(env);
  await type(REVIEW.container(env), 0, '8');
  await change(filter.day, '0002-09-16');
  await change(filter.day, '0202-09-16');
  assert.equal(filter.day.value, '0202-09-16', 'the next digit lands in the same field value');
  assert.equal(gets(env).length, 1);
  assert.equal(env.confirmCalls, 0);

  await filter.day.dispatch('blur');
  assert.equal(filter.day.value, '2026-09-15');
  assert.equal(REVIEW.container(env).parsed.inputs[0].value, '8');
});

test('review: a failed switch restores a branch the rebuilt list no longer offers, and Retry brings the new list back', async () => {
  // A real select rebuilds its options from markup; the fake one has to be told how.
  const asMarkup = (select) => Object.defineProperty(select, 'innerHTML', {
    get: () => JSON.stringify(select.options.map((option) => option.value)),
    set: (markup) => { select.options = JSON.parse(markup).map((value) => ({ value, selected: false })); },
  });
  const offered = (select) => select.options.map((option) => option.value);
  const { env } = await open(REVIEW, {
    refilterForPeriod: async (filter) => { filter.branch.innerHTML = '["1"]'; },
  });
  const filter = REVIEW.filter(env);
  asMarkup(filter.branch);
  env.script(REVIEW.get, ok(REVIEW.rows));
  await change(filter.branch, ['2']);

  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  await change(filter.day, '2026-09-16');
  assert.deepEqual(selectedValues(filter.branch), ['2'], 'not «all»: the rows are those of branch 2');

  env.script(REVIEW.get, ok(REVIEW.rows));
  await env.lastRetry();
  await tick();
  assert.deepEqual(offered(filter.branch), ['1']);
  assert.equal(gets(env).at(-1).params.day, '2026-09-16');
});

test('review: after a failed branch switch the worker list is the one of the branches the rows are of', async () => {
  const asMarkup = (select) => Object.defineProperty(select, 'innerHTML', {
    get: () => JSON.stringify(select.options.map((option) => option.value)),
    set: (markup) => { select.options = JSON.parse(markup).map((value) => ({ value, selected: false })); },
  });
  const { env } = await open(REVIEW, {
    refreshStaffForBranch: async (filter, load) => { filter.staff.innerHTML = '["99"]'; await load(); },
  });
  const filter = REVIEW.filter(env);
  asMarkup(filter.staff);
  env.script(REVIEW.get, ok(REVIEW.rows));
  await filter.load.dispatch('click');
  const loaded = filter.staff.innerHTML;

  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  await change(filter.branch, ['2']);
  assert.equal(filter.staff.innerHTML, loaded);
});

test('review: after a failed day change the branch list is the one of the loaded day, also with «all» chosen', async () => {
  const asMarkup = (select) => Object.defineProperty(select, 'innerHTML', {
    get: () => JSON.stringify(select.options.map((option) => option.value)),
    set: (markup) => { select.options = JSON.parse(markup).map((value) => ({ value, selected: false })); },
  });
  const { env } = await open(REVIEW, {
    refilterForPeriod: async (filter) => { filter.branch.innerHTML = '["1"]'; },
  });
  const filter = REVIEW.filter(env);
  asMarkup(filter.branch);
  env.script(REVIEW.get, ok(REVIEW.rows));
  await filter.load.dispatch('click');
  const loaded = filter.branch.innerHTML;

  env.script(REVIEW.get, fail('down', 503, 'server_error'));
  await change(filter.day, '2026-09-16');
  assert.equal(filter.branch.innerHTML, loaded);
});
