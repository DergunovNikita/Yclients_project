// What the Overview's period controls send: src/main.js over the real index.html, read back from the parameters of the
// bundle request. The date arithmetic has its own tests; this is the wiring between the fields and the request. The
// months are fixed and past, so nothing here depends on today. One file = one page, tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { FULL } = await import('./fixtures/overview-summaries.mjs');

const OWNER = {
  id: 1, email: 'owner@example.test', role: 'owner', portal_account_id: 1, company_ids: [7], permissions: [],
};
const BUNDLE = 'GET /dashboard/bundle';
const STAFF = 'GET /dashboard/staff';
let staffFails = false;

const routes = {
  'GET /auth/me': () => ({ data: OWNER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  [STAFF]: () => (staffFails
    ? { status: 500, body: { detail: 'Internal server error' } }
    : { data: [{ id: 11, name: 'Ann', category: 'barber', company_id: 7, company_title: 'Alpha' }] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  [BUNDLE]: () => ({ data: { summary: FULL, revenue_daily: [], top_services: [], extra_services: [] } }),
};

let page;
let doc;
const byId = (id) => doc.getElementById(id);
const count = (key) => page.requestsTo(key).length;
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const change = (id, value) => {
  byId(id).value = value;
  byId(id).dispatchEvent(new page.window.Event('change', { bubbles: true }));
};
const idle = () => !byId('overview-load').disabled;
const litPresets = () => [...doc.querySelectorAll('[data-overview-preset].active')].map((button) => button.dataset.overviewPreset);
const step = (direction) => click(doc.querySelector(`.overview-toolbar [data-period-step="${direction}"]`));

/** Does `act` and returns the period of the one bundle request it leads to. */
async function periodAfter(act) {
  const already = count(BUNDLE);
  await act();
  await until(() => count(BUNDLE) > already && idle(), 'the bundle to be requested and drawn');
  assert.equal(count(BUNDLE), already + 1);
  const { start_date: start, end_date: end, period_preset: preset } = page.requestsTo(BUNDLE).at(-1).query;
  return { start, end, preset };
}

before(async () => {
  page = createPage({ routes });
  doc = page.document;
  await import('../src/main.js');
  await until(() => byId('revenue-meta').textContent !== '' && idle(), 'init to draw the overview');
});

after(() => page?.close());

test('a past month from the picker is asked for whole and stays a month: the baseline is the month before it', async () => {
  const period = await periodAfter(() => change('overview-month', '2026-09'));
  assert.deepEqual(period, { start: '2026-09-01', end: '2026-09-30', preset: 'month' });
  assert.deepEqual(litPresets(), [], 'the quick button means this month, not any month');
});

test('two quick steps back cost one request and keep the month', async () => {
  const period = await periodAfter(() => { step(-1); step(-1); });
  assert.deepEqual(period, { start: '2026-07-01', end: '2026-07-31', preset: 'month' });
  assert.equal(byId('overview-month').value, '2026-07');
});

test('a step forward keeps the month too', async () => {
  const period = await periodAfter(() => step(1));
  assert.deepEqual(period, { start: '2026-08-01', end: '2026-08-31', preset: 'month' });
});

test('a date edited by hand reloads the lists only; Refresh then asks for these dates without a preset', async () => {
  const bundles = count(BUNDLE);
  const lists = count(STAFF);
  change('overview-end', '2026-08-20');
  await until(() => count(STAFF) === lists + 1, 'the staff list of the new period');
  await new Promise((resolve) => { setImmediate(resolve); });
  assert.equal(count(BUNDLE), bundles);
  assert.equal(byId('overview-month').value, '');

  const period = await periodAfter(() => click(byId('overview-load')));
  assert.equal(period.preset ?? '', '');
  assert.deepEqual([period.start, period.end], ['2026-08-01', '2026-08-20']);
});

test('a failed staff list is said at its filter, the figures load all the same, and Retry clears it', async () => {
  const warning = () => byId('overview-staff').closest('label').querySelector('.filter-load-warning');
  staffFails = true;
  const period = await periodAfter(() => change('overview-month', '2026-06'));
  assert.deepEqual(period, { start: '2026-06-01', end: '2026-06-30', preset: 'month' });
  assert.ok(warning());

  staffFails = false;
  click(warning().querySelector('button'));
  await until(() => !warning(), 'the warning to go');
  assert.equal(byId('overview-staff').options.length, 1);
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
});
