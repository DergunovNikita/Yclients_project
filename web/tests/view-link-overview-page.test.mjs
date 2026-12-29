// A link to an Overview view, over the real page (src/main.js + index.html): what opening it asks the server for, what
// is left in the address, and what the copy button hands over. One file = one page, tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { installHistoryModel } = await import('./helpers/history-model.mjs');
const { FULL } = await import('./fixtures/overview-summaries.mjs');

const OWNER = {
  id: 1, email: 'owner@example.test', role: 'owner', portal_account_id: 1, company_ids: [7, 8], permissions: ['plan.settings'],
};
const BUNDLE = 'GET /dashboard/bundle';
const STAFF = 'GET /dashboard/staff';
const LINK = '/?start_date=2026-08-01&end_date=2026-08-31&company_ids=7&staff_ids=11&period_preset=month#overview';

const routes = {
  'GET /auth/me': () => ({ data: OWNER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }, { id: 8, title: 'Beta' }] }),
  [STAFF]: () => ({ data: [
    { id: 11, name: 'Ann', category: 'barber', company_id: 7, company_title: 'Alpha' },
    { id: 12, name: 'Bob', category: 'barber', company_id: 7, company_title: 'Alpha' },
  ] }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  [BUNDLE]: () => ({ data: { summary: FULL, revenue_daily: [], top_services: [], extra_services: [] } }),
  'GET /dashboard/plan/settings': (query) => ({
    data: { month: query.month, groups: [], last_saved_at: null, branches: [], staff: [] },
  }),
};

let page;
let doc;
const byId = (id) => doc.getElementById(id);
const count = (key) => page.requestsTo(key).length;
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const chosen = (id) => [...byId(id).options].filter((option) => option.selected).map((option) => option.value);
const idle = () => !byId('overview-load').disabled;
const copied = [];
const prompted = [];
let clipboardWorks = true;

before(async () => {
  page = createPage({ routes, url: `http://localhost${LINK}` });
  installHistoryModel(page);
  doc = page.document;
  Object.defineProperty(page.window.navigator, 'clipboard', {
    configurable: true,
    value: { writeText: async (text) => {
      if (!clipboardWorks) throw new Error('refused');
      copied.push(text);
    } },
  });
  page.window.prompt = (label, value) => { prompted.push(value); return null; };
  await import('../src/main.js');
  await until(() => count(BUNDLE) > 0 && byId('revenue-meta').textContent !== '' && idle(), 'the linked view to be drawn');
});

after(() => page?.close());

test('the first figures asked for are the link\'s own: its period, branch, person and baseline', () => {
  assert.equal(count(BUNDLE), 1, 'the default view is not loaded first');
  const { start_date, end_date, company_ids, staff_ids, period_preset } = page.requestsTo(BUNDLE)[0].query;
  assert.deepEqual(
    { start_date, end_date, company_ids, staff_ids, period_preset },
    { start_date: '2026-08-01', end_date: '2026-08-31', company_ids: '7', staff_ids: '11', period_preset: 'month' },
  );
});

test('the staff list is asked for the link\'s branch and period, never for the whole network first', () => {
  const asked = page.requestsTo(STAFF).map(({ query }) => [query.company_ids, query.start_date, query.end_date]);
  assert.deepEqual(asked, [['7', '2026-08-01', '2026-08-31']]);
});

test('the filters read what the link named, and no quick button claims a month that is not this one', () => {
  assert.deepEqual(
    [byId('overview-month').value, chosen('overview-branch'), chosen('overview-staff')],
    ['2026-08', ['7'], ['11']],
  );
  assert.equal(doc.querySelectorAll('[data-overview-preset].active').length, 0);
});

test('an opened link leaves the address: a reload opens the tab as it opens every morning, not a view of last week', () => {
  assert.deepEqual([page.window.location.search, page.window.location.hash], ['', '#overview']);
});

const lastAsked = () => {
  const { start_date, end_date, company_ids, staff_ids, period_preset } = page.requestsTo(BUNDLE).at(-1).query;
  return { start_date, end_date, company_ids, staff_ids, period_preset };
};

test('the button copies the view that is drawn: a day typed and not loaded yet is not on the sender\'s screen', async () => {
  byId('overview-start').value = '2026-08-05';
  click(byId('copy-view-link'));
  await until(() => copied.length === 1, 'the link to reach the clipboard');
  const url = new URL(copied[0]);
  assert.deepEqual([url.origin, url.pathname, url.hash], ['http://localhost', '/', '#overview']);
  assert.deepEqual(Object.fromEntries(url.searchParams), lastAsked());
  assert.equal(url.searchParams.get('start_date'), '2026-08-01');
});

test('after the next load the button copies that view, and its link asks for the same figures', async () => {
  const before = count(BUNDLE);
  byId('overview-month').value = '2026-09';
  byId('overview-month').dispatchEvent(new page.window.Event('change', { bubbles: true }));
  await until(() => count(BUNDLE) > before && idle(), 'the next month to be drawn');
  click(byId('copy-view-link'));
  await until(() => copied.length === 2, 'the link to reach the clipboard');
  const url = new URL(copied[1]);
  assert.deepEqual(Object.fromEntries(url.searchParams), lastAsked());
  assert.equal(url.searchParams.get('start_date'), '2026-09-01');
});

test('without a clipboard the same link is handed over to be copied by hand', async () => {
  clipboardWorks = false;
  click(byId('copy-view-link'));
  await until(() => prompted.length === 1, 'the link to be shown');
  assert.equal(prompted[0], copied[1]);
});

test('the button belongs to the views a link can restore', () => {
  assert.equal(byId('copy-view-link').hidden, false);
  click(doc.querySelector('[data-view-link="planSettings"]'));
  return until(() => byId('copy-view-link').hidden, 'the button to leave with the view');
});
