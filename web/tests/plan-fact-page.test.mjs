// The Plan/fact view over the real page: what the tab requests, how a payload turns into table or board, the column
// picker and the session reset. One file = one page (ES modules evaluate once), tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { Chart } = await import('chart.js');
const { createPage, until } = await import('./helpers/page-env.mjs');

const OWNER = {
  id: 1,
  email: 'owner@example.test',
  full_name: 'Owner',
  role: 'owner',
  portal_account_id: 1,
  company_ids: [7],
  permissions: [],
};

const VIEW_KEY = 'portal-plan-fact-view/v1';
const METRICS = [
  { code: 'revenue', label: 'Rev-label', format: 'money' },
  { code: 'clients', label: 'Cli-label', format: 'number' },
  { code: 'opz_pct', label: 'Opz-label', format: 'percent' },
];
const cell = (code, plan, fact) => ({ code, plan, fact, remaining: plan - fact, completion_pct: 50, status: 'warn' });
const groupOf = (title, scope, plan) => ({
  title,
  scope,
  metrics: [cell('revenue', plan, 10), cell('clients', plan / 100, 1), cell('opz_pct', 20, 10)],
});
const payload = (title, plan, metrics = METRICS) => ({
  view_scope: 'network',
  metrics,
  groups: [groupOf(title, 'branch', plan), groupOf('Network', 'network', plan * 2)],
  goods_kpi_execution: [{ label: 'Goods-kpi', plan: 10, fact: 5, format: 'number', completion_pct: 50 }],
  period: { start: '2026-12-01', end: '2026-12-31' },
  plan_period: { start: '2026-12-01', end: '2026-12-31' },
});
const EMPTY = { view_scope: 'network', metrics: METRICS, groups: [] };

let bundleGate = null;
let answer = () => payload('First-branch', 40000);
const routes = {
  'GET /auth/me': () => ({ data: OWNER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/staff': () => ({ data: [] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  'GET /dashboard/bundle': async () => {
    await bundleGate;
    return { data: { summary: {}, revenue_daily: [], top_services: [], extra_services: [] } };
  },
  'GET /dashboard/widget/plan_fact': async () => ({ data: await answer() }),
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;
const byId = (id) => doc.getElementById(id);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const fire = (element, type) => element.dispatchEvent(new page.window.Event(type, { bubbles: true, cancelable: true }));
const count = () => page.requestsTo('GET /dashboard/widget/plan_fact').length;
const tableText = () => byId('plan-fact-table').textContent;
const headCodes = () => [...byId('plan-fact-table').querySelectorAll('thead th[data-metric]')].map((th) => th.dataset.metric);
const boardRowLabels = () => [...byId('plan-fact-table').querySelectorAll('.plan-board tbody th')].map((th) => th.textContent);
const isBoard = () => byId('plan-fact-table').querySelector('.plan-board') !== null;
const checkbox = (code) => doc.querySelector(`[data-plan-metric-code="${code}"]`);
const pressed = (mode) => doc.querySelector(`[data-plan-view="${mode}"]`).getAttribute('aria-pressed') === 'true';
const menuOpen = () => !byId('plan-column-menu').hidden;
const reload = async () => {
  const before = count();
  click(byId('plan-load'));
  await until(() => count() === before + 1 && !byId('plan-load').disabled, 'a plan/fact reload to finish');
};
const toggleCheckbox = (code, checked) => {
  checkbox(code).checked = checked;
  fire(checkbox(code), 'change');
};

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  doc = page.document;
  // The remembered mode is read when the page script evaluates.
  page.window.localStorage.setItem(VIEW_KEY, 'board');
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  await import('../src/main.js');
  await until(() => byId('revenue-meta').textContent !== '', 'init to draw the overview');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('nothing is requested for the plan before its tab opens, and the column picker and snapshot start idle', () => {
  assert.equal(count(), 0);
  assert.equal(byId('plan-column-toggle').disabled, true);
  assert.equal(byId('plan-snapshot').hidden, true);
});

test('the Plan/fact tab requests the payload with the filter dates, and the remembered board mode draws it', async () => {
  click(doc.querySelector('[data-view-link="plan"]'));
  await until(() => count() === 1 && !byId('plan-load').disabled, 'the plan/fact load to finish');
  const { query } = page.requestsTo('GET /dashboard/widget/plan_fact')[0];
  assert.equal(query.start_date, byId('plan-start').value);
  assert.equal(query.end_date, byId('plan-end').value);
  assert.ok(query.start_date && query.end_date);
  assert.equal(isBoard(), true, 'the mode saved before the page loaded must be the one drawn');
  assert.equal(pressed('board'), true);
  assert.equal(pressed('table'), false);
  assert.equal(byId('plan-fact-title').hidden, true);
  assert.ok(tableText().includes('First-branch'));
  assert.equal(byId('plan-snapshot').hidden, false);
  assert.equal(byId('plan-column-toggle').disabled, false);
  assert.equal(doc.querySelectorAll('[data-plan-metric-code]').length, METRICS.length);
});

test('switching board to table redraws the same payload without a request and remembers the choice', () => {
  const before = count();
  click(doc.querySelector('[data-plan-view="table"]'));
  assert.equal(count(), before);
  assert.equal(isBoard(), false);
  assert.deepEqual(headCodes(), METRICS.map((metric) => metric.code));
  assert.ok(tableText().includes('First-branch'));
  assert.equal(pressed('table'), true);
  assert.equal(byId('plan-fact-title').hidden, false);
  assert.equal(page.window.localStorage.getItem(VIEW_KEY), 'table');
  click(doc.querySelector('[data-plan-view="board"]'));
  assert.equal(isBoard(), true);
  assert.equal(page.window.localStorage.getItem(VIEW_KEY), 'board');
  click(doc.querySelector('[data-plan-view="table"]'));
  assert.equal(count(), before);
});

test('the column menu opens on its button, stays open on a click inside, closes on a click outside and on Escape', () => {
  assert.equal(menuOpen(), false);
  click(byId('plan-column-toggle'));
  assert.equal(menuOpen(), true);
  assert.equal(byId('plan-column-toggle').getAttribute('aria-expanded'), 'true');
  click(byId('plan-column-list'));
  assert.equal(menuOpen(), true);
  click(doc.body);
  assert.equal(menuOpen(), false);
  assert.equal(byId('plan-column-toggle').getAttribute('aria-expanded'), 'false');

  click(byId('plan-column-toggle'));
  assert.equal(menuOpen(), true);
  doc.dispatchEvent(new page.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  assert.equal(menuOpen(), true, 'only Escape closes the menu');
  doc.dispatchEvent(new page.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(menuOpen(), false);
  assert.equal(doc.activeElement?.id, 'plan-column-toggle', 'Escape hands the focus back to the button that opened the menu');
  click(byId('plan-column-toggle'));
  click(byId('plan-column-toggle'));
  assert.equal(menuOpen(), false, 'the button toggles');
});

test('hiding a metric drops its column from the table and its row from the board, and the last visible one cannot go', () => {
  toggleCheckbox('revenue', false);
  assert.deepEqual(headCodes(), ['clients', 'opz_pct']);
  assert.equal(byId('plan-columns-show-all').disabled, false);
  click(doc.querySelector('[data-plan-view="board"]'));
  assert.equal(boardRowLabels().includes('Rev-label'), false);
  assert.equal(boardRowLabels().includes('Cli-label'), true);
  click(doc.querySelector('[data-plan-view="table"]'));
  assert.deepEqual(headCodes(), ['clients', 'opz_pct']);

  toggleCheckbox('clients', false);
  assert.deepEqual(headCodes(), ['opz_pct']);
  assert.equal(checkbox('opz_pct').disabled, true, 'one metric must stay on screen');
  assert.equal(checkbox('clients').disabled, false);
});

test('a reload keeps the hidden metrics, and "show all" brings every column back', async () => {
  await reload();
  assert.deepEqual(headCodes(), ['opz_pct']);
  assert.equal(checkbox('revenue').checked, false);
  click(byId('plan-columns-show-all'));
  assert.deepEqual(headCodes(), METRICS.map((metric) => metric.code));
  assert.equal(checkbox('revenue').checked, true);
  assert.equal(byId('plan-columns-show-all').disabled, true);
});

test('"hide money" hides the money metrics only and stores nothing', () => {
  const stored = () => JSON.stringify(Object.entries(page.window.localStorage));
  const storedBefore = stored();
  click(byId('plan-columns-hide-money'));
  assert.deepEqual(headCodes(), ['clients', 'opz_pct']);
  assert.equal(byId('plan-columns-hide-money').disabled, true);
  assert.equal(stored(), storedBefore, 'the column choice is per tab session, not stored');
  click(byId('plan-columns-show-all'));
});

test('the newest request wins: an older answer that arrives late does not replace the newer payload', async () => {
  let releaseOld;
  const gate = new Promise((resolve) => { releaseOld = resolve; });
  let calls = 0;
  answer = async () => {
    calls += 1;
    if (calls === 1) { await gate; return payload('Old-branch', 1000); }
    return payload('New-branch', 2000);
  };
  const before = count();
  click(byId('plan-load'));
  await until(() => count() === before + 1, 'the first request');
  // The button is disabled while loading; the period input is the other path a user takes to ask again.
  byId('plan-load').disabled = false;
  click(byId('plan-load'));
  await until(() => count() === before + 2 && tableText().includes('New-branch'), 'the newer payload to draw');
  releaseOld();
  await new Promise((resolve) => { setImmediate(resolve); });
  await new Promise((resolve) => { setImmediate(resolve); });
  assert.ok(tableText().includes('New-branch'));
  assert.equal(tableText().includes('Old-branch'), false);
  assert.equal(byId('plan-load').disabled, false);
});

test('a failed load shows the error banner and keeps the payload already on screen', async () => {
  const errorShown = () => byId('error').classList.contains('visible');
  assert.equal(errorShown(), false);
  routes['GET /dashboard/widget/plan_fact'] = async () => ({ status: 500, body: { detail: 'boom' } });
  await reload();
  assert.equal(errorShown(), true);
  assert.ok(tableText().includes('New-branch'));
  assert.equal(byId('plan-load').disabled, false);
  routes['GET /dashboard/widget/plan_fact'] = async () => ({ data: await answer() });
  answer = () => payload('Recovered', 3000);
  await reload();
  assert.equal(errorShown(), false);
  assert.ok(tableText().includes('Recovered'));
});

test('an empty period leaves no table to photograph: the snapshot button hides until a payload has rows again', async () => {
  answer = () => EMPTY;
  await reload();
  assert.equal(byId('plan-fact-table').querySelector('table'), null);
  assert.equal(byId('plan-snapshot').hidden, true);
  answer = () => payload('Again', 4000);
  await reload();
  assert.equal(byId('plan-snapshot').hidden, false);
});

test('a branch change refreshes the staff list and then loads the plan again', async () => {
  const staffBefore = page.requestsTo('GET /dashboard/staff').length;
  const before = count();
  answer = () => payload('After-branch-change', 5000);
  fire(byId('plan-branch'), 'change');
  await until(() => count() === before + 1 && tableText().includes('After-branch-change'), 'the plan to reload');
  assert.equal(page.requestsTo('GET /dashboard/staff').length, staffBefore + 1);
});

test('choosing a person or a role on the Plan/fact loads the plan again and sends the choice', async () => {
  const before = count();
  answer = () => payload('After-person', 5200);
  const person = doc.createElement('option');
  person.value = '11';
  byId('plan-staff').appendChild(person);
  person.selected = true;
  fire(byId('plan-staff'), 'change');
  await until(() => count() === before + 1 && tableText().includes('After-person'), 'the plan to reload for the person');
  assert.equal(page.requestsTo('GET /dashboard/widget/plan_fact')[before].query.staff_ids, '11');
  person.selected = false;
  person.remove();
  answer = () => payload('After-role', 5300);
  fire(byId('plan-level'), 'change');
  await until(() => count() === before + 2 && tableText().includes('After-role'), 'the plan to reload for the role');
});

test('picking a month by hand moves the dates to that month and loads the plan for it', async () => {
  const before = count();
  answer = () => payload('After-month-pick', 5500);
  byId('plan-month').value = '2026-10';
  fire(byId('plan-month'), 'change');
  await until(() => count() === before + 1 && tableText().includes('After-month-pick'), 'the plan to reload for the month');
  const { query } = page.requestsTo('GET /dashboard/widget/plan_fact')[before];
  assert.equal(query.start_date, '2026-10-01');
  assert.equal(query.end_date, '2026-10-31');
});

test('the previous-month step moves the window and loads the plan once for the last step', async () => {
  const before = count();
  answer = () => payload('After-step', 5600);
  click(doc.querySelector('#plan-view [data-period-step="-1"]'));
  await until(() => count() === before + 1 && tableText().includes('After-step'), 'the plan to reload after the step');
  const { query } = page.requestsTo('GET /dashboard/widget/plan_fact')[before];
  assert.equal(query.start_date, '2026-09-01');
  assert.equal(query.end_date, '2026-09-30');
  assert.equal(byId('plan-month').value, '2026-09');
});

test('the plan charts are drawn in the table mode only: the board is plan-only', () => {
  const goodsChart = () => {
    const canvas = byId('goods-kpi-chart');
    return canvas ? Chart.getChart(canvas) : null;
  };
  assert.equal(isBoard(), false);
  assert.ok(goodsChart(), 'the table mode draws the goods KPI chart from the payload');
  assert.deepEqual(goodsChart().data.datasets[0].data, [10]);
  click(doc.querySelector('[data-plan-view="board"]'));
  assert.equal(byId('goods-kpi-chart'), null);
  assert.equal(byId('plan-insights').children.length, 0);
  click(doc.querySelector('[data-plan-view="table"]'));
  assert.ok(goodsChart());
});

test('the snapshot button reaches the snapshot dialog (a headless page has no layout, so it answers with its message)', () => {
  const message = byId('table-snapshot-message');
  assert.equal(message.hidden, true);
  click(byId('plan-snapshot'));
  assert.equal(message.hidden, false, 'the click must reach the snapshot opener');
  assert.equal(byId('plan-snapshot').disabled, false);
});

test('a plan load does not take over the Overview request: the Overview button comes back after both end', async () => {
  let releaseBundle;
  bundleGate = new Promise((resolve) => { releaseBundle = resolve; });
  click(byId('overview-load'));
  await until(() => byId('overview-load').disabled, 'the overview request to start');
  await reload();
  releaseBundle();
  bundleGate = null;
  await until(() => !byId('overview-load').disabled, 'the overview request to end');
});

test('the session transition empties the picker and closes its menu; the next load starts with every metric shown', async () => {
  toggleCheckbox('revenue', false);
  click(byId('plan-column-toggle'));
  assert.equal(menuOpen(), true);
  page.window.dispatchEvent(new page.window.CustomEvent('portal:session-transition', { detail: { reason: 'ended' } }));
  assert.equal(menuOpen(), false);
  assert.equal(doc.querySelectorAll('[data-plan-metric-code]').length, 0);
  assert.equal(byId('plan-column-toggle').disabled, true);
  await reload();
  assert.equal(doc.querySelectorAll('[data-plan-metric-code]').length, METRICS.length);
  assert.deepEqual(headCodes(), METRICS.map((metric) => metric.code), 'the metrics hidden before the transition must be shown again');
});

test('no rejection or page error came out of the Plan/fact view', () => {
  assert.deepEqual(failures, []);
});
