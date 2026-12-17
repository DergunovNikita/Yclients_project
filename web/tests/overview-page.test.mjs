// The Overview render over the real page: what a bundle puts where, what the role and scope switch, and how the four charts
// are built, replaced and redrawn. One file = one page (ES modules evaluate once), tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

import { Chart } from 'chart.js';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { ADMIN_SCHEDULE, FULL, REVENUE_HIDDEN } = await import('./fixtures/overview-summaries.mjs');
const { formatMoney, formatNumber } = await import('../src/reports/format.js');

const OWNER = {
  id: 1,
  email: 'owner@example.test',
  full_name: 'Owner',
  role: 'owner',
  portal_account_id: 1,
  company_ids: [7],
  permissions: ['reports.clients'],
};

const DAILY = [
  { date: '2026-12-01', revenue: 1000, appointments: 3, opz_qty: 1, opz_pct: 33 },
  { date: '2026-12-02', revenue: 2000, appointments: 5, opz_qty: 2, opz_pct: 40 },
];
const SERVICES = [
  { service_id: 1, title: 'Cut', sold: 3, revenue: 900 },
  { service_id: 2, title: 'Beard', sold: 2, revenue: 400 },
];
const EXTRA = [{ service_id: 9, title: 'Wax', sold: 4, branch_count: 2, revenue: 300 }];

const full = () => ({ summary: FULL, revenue_daily: DAILY, top_services: SERVICES, extra_services: EXTRA });
let bundle = full();
// The first bundle is held, so the page can be looked at between init and the first draw.
let releaseFirstBundle;
let firstBundle = new Promise((resolve) => { releaseFirstBundle = resolve; });
let beforeFirstDraw = null;

const routes = {
  'GET /auth/me': () => ({ data: OWNER }),
  'GET /onboarding/state': () => ({ data: { step: 'done' } }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /dashboard/staff': () => ({
    data: [
      { id: 11, name: 'Ann', category: 'barber', company_id: 7, company_title: 'Alpha' },
      { id: 12, name: 'Bob', category: 'barber', company_id: 7, company_title: 'Alpha' },
    ],
  }),
  'GET /dashboard/widget/sync_status': () => ({ data: { sync: { last_successful_sync_at: '2026-12-15T10:00:00' } } }),
  'GET /dashboard/bundle': async () => {
    if (firstBundle) { const gate = firstBundle; firstBundle = null; await gate; }
    return { data: bundle };
  },
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;
const byId = (id) => doc.getElementById(id);
const section = (name) => doc.querySelector(`[data-overview-section="${name}"]`);
const count = () => page.requestsTo('GET /dashboard/bundle').length;
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const CANVASES = { revenue: 'revenue-chart', appointments: 'appointments-chart', opz: 'opz-chart', services: 'services-chart' };
const chartOf = (name) => Chart.getChart(byId(CANVASES[name]));
const chartNames = () => Object.keys(CANVASES).filter((name) => chartOf(name));
const liveChartCount = () => Object.keys(Chart.instances).length;
const opzHomeId = () => byId('opz-chart-panel').parentElement.id;
let opzHome;

async function render(next, { choose = [] } = {}) {
  bundle = next;
  const staff = byId('overview-staff');
  // happy-dom caches `selectedOptions` and does not drop the cache on `option.selected = …`; the attribute does.
  Array.from(staff.options).forEach((option) => {
    if (choose.includes(option.value)) option.setAttribute('selected', '');
    else option.removeAttribute('selected');
    option.selected = choose.includes(option.value);
  });
  const before = count();
  click(byId('overview-load'));
  await until(() => count() === before + 1, 'the bundle request');
  await until(() => !byId('overview-load').disabled, 'the render to finish');
}

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes });
  doc = page.document;
  opzHome = byId('opz-chart-panel').parentElement;
  await import('../src/main.js');
  await until(() => count() === 1 && byId('overview-staff').options.length === 2, 'init to ask for the bundle');
  beforeFirstDraw = {
    servicesTables: byId('services-table').querySelectorAll('table').length,
    servicesNote: byId('services-table').textContent.trim() !== '',
    extraTables: byId('extra-services-table').querySelectorAll('table').length,
    extraNote: byId('extra-services-table').textContent.trim() !== '',
  };
  releaseFirstBundle();
  await until(() => byId('revenue-meta').textContent !== '', 'init to draw');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('before the first payload both tables hold their empty note, not a table', () => {
  assert.deepEqual(beforeFirstDraw, { servicesTables: 0, servicesNote: true, extraTables: 0, extraNote: true });
});

test('the fixture numbers land in the cards of their own sections, and all four charts are drawn', () => {
  assert.ok(byId('revenue-metrics').textContent.includes(formatMoney(FULL.revenue.service_revenue)));
  assert.ok(byId('visit-metrics').textContent.includes(formatNumber(FULL.visit_metrics.first_visits)));
  assert.ok(byId('clients-metrics').textContent.includes(formatNumber(FULL.visit_metrics.new_clients)));
  assert.ok(byId('services-metrics').textContent.includes(formatNumber(FULL.revenue.service_count)));
  assert.ok(byId('appointments-metrics').textContent.includes(formatNumber(FULL.appointments_breakdown.cancelled)));
  assert.ok(byId('services-table').textContent.includes(formatMoney(SERVICES[0].revenue)));
  assert.ok(byId('extra-services-table').textContent.includes(formatMoney(EXTRA[0].revenue)));
  assert.equal(byId('services-table').querySelectorAll('tbody tr').length, SERVICES.length);
  assert.deepEqual(chartNames().sort(), ['appointments', 'opz', 'revenue', 'services']);
  assert.deepEqual(chartOf('revenue').data.datasets[0].data, DAILY.map((d) => d.revenue));
  assert.deepEqual(chartOf('appointments').data.datasets[0].data, DAILY.map((d) => d.appointments));
  assert.deepEqual(chartOf('opz').data.datasets[0].data, DAILY.map((d) => d.opz_qty));
  assert.deepEqual(chartOf('opz').data.datasets[1].data, DAILY.map((d) => d.opz_pct));
  assert.deepEqual(chartOf('services').data.datasets[0].data, SERVICES.map((s) => s.revenue));
  assert.equal(byId('overview-compare-note').hidden, true);
  assert.equal(section('revenue').hidden, false);
  assert.equal(byId('services-details').hidden, false);
  assert.equal(opzHomeId(), opzHome.id);
});

test('the services chart takes at most the top 8 services while the table lists them all', async () => {
  const many = Array.from({ length: 10 }, (_, i) => ({ service_id: i + 1, title: `S${i}`, sold: 1, revenue: 100 + i }));
  await render({ ...full(), top_services: many });
  assert.equal(chartOf('services').data.datasets[0].data.length, 8);
  assert.equal(byId('services-table').querySelectorAll('tbody tr').length, 10);
  await render(full());
});

test('a previous period note is shown when the summary has one and hidden when it has not', async () => {
  await render({ ...full(), summary: { ...FULL, previous_period: { start: '2026-11-01', end: '2026-11-30' } } });
  assert.equal(byId('overview-compare-note').hidden, false);
  await render(full());
  assert.equal(byId('overview-compare-note').hidden, true);
});

test('a second render replaces every chart instance and leaks none', async () => {
  const before = Object.fromEntries(chartNames().map((name) => [name, chartOf(name)]));
  const live = liveChartCount();
  await render(full());
  chartNames().forEach((name) => assert.notEqual(chartOf(name), before[name], `${name} was not rebuilt`));
  assert.equal(chartNames().length, 4);
  assert.equal(liveChartCount(), live);
});

test('financials_hidden hides the money sections, drops the money charts and tables, and the next render brings them back', async () => {
  await render({ ...full(), summary: REVENUE_HIDDEN });
  assert.equal(section('revenue').hidden, true);
  assert.equal(byId('services-details').hidden, true);
  assert.equal(section('services').hidden, false, 'the count cards of the services section stay');
  assert.deepEqual(chartNames().sort(), ['appointments', 'opz']);
  assert.equal(byId('services-table').querySelectorAll('table').length, 0);
  assert.equal(byId('extra-services-table').querySelectorAll('table').length, 0);
  assert.equal(byId('revenue-meta').textContent, '');
  assert.equal(byId('table-meta').textContent, '');
  assert.equal(byId('revenue-metrics').querySelectorAll('.card').length, 0);

  await render(full());
  assert.equal(section('revenue').hidden, false);
  assert.equal(byId('services-details').hidden, false);
  assert.deepEqual(chartNames().sort(), ['appointments', 'opz', 'revenue', 'services']);
  assert.equal(byId('services-table').querySelectorAll('tbody tr').length, SERVICES.length);
  assert.notEqual(byId('table-meta').textContent, '');
});

test('empty datasets draw no chart, mark the canvas empty, and a later dataset brings the chart back', async () => {
  await render({ ...full(), revenue_daily: [], top_services: [] });
  assert.deepEqual(chartNames(), []);
  Object.values(CANVASES).forEach((id) => assert.equal(byId(id).style.visibility, 'hidden', `${id} is not marked empty`));
  assert.equal(liveChartCount(), 0);
  await render(full());
  assert.equal(chartNames().length, 4);
  Object.values(CANVASES).forEach((id) => assert.equal(byId(id).style.visibility, ''));
});

test('all-zero days count as empty too', async () => {
  const zeros = DAILY.map((d) => ({ ...d, revenue: 0, appointments: 0, opz_qty: 0, opz_pct: 0 }));
  await render({ ...full(), revenue_daily: zeros });
  assert.deepEqual(chartNames(), ['services']);
  await render(full());
});

test('a theme change redraws the charts that exist and does not conjure the ones the role never had', async () => {
  const before = Object.fromEntries(chartNames().map((name) => [name, chartOf(name)]));
  doc.dispatchEvent(new page.window.CustomEvent('portal:theme-change'));
  chartNames().forEach((name) => assert.notEqual(chartOf(name), before[name], `${name} was not redrawn`));
  assert.equal(chartNames().length, 4);

  await render({ ...full(), summary: REVENUE_HIDDEN });
  doc.dispatchEvent(new page.window.CustomEvent('portal:theme-change'));
  assert.deepEqual(chartNames().sort(), ['appointments', 'opz']);
  await render(full());
});

test('a role filter or several chosen people show the scope block and no chosen-person cards', async () => {
  await render({ ...full(), summary: { ...FULL, level_filter: { titles: ['Top'], staff_count: 3 } } });
  assert.equal(byId('staff-personal-scope').hidden, false);
  assert.equal(byId('staff-personal-scope').hasAttribute('data-jump-target'), false);
  assert.equal(byId('staff-admin-metrics').hidden, true);
  assert.equal(opzHomeId(), opzHome.id);

  await render({ ...full(), summary: { ...FULL, staff_filter: { staff_count: 2 } } }, { choose: ['11', '12'] });
  assert.equal(byId('staff-personal-scope').hidden, false);
  assert.equal(byId('staff-personal-scope').hasAttribute('data-jump-target'), false);
  assert.equal(byId('staff-admin-metrics').hidden, true);

  await render(full());
  assert.equal(byId('staff-personal-scope').hidden, true);
});

test('one chosen barber gets a personal block that is a heading only, with the OPZ chart staying in its section', async () => {
  await render(full(), { choose: ['11'] });
  assert.equal(byId('staff-personal-scope').hidden, false);
  assert.equal(byId('staff-personal-scope').hasAttribute('data-jump-target'), false);
  assert.equal(byId('staff-admin-metrics').hidden, true);
  assert.equal(opzHomeId(), opzHome.id);
  await render(full());
});

test('a chosen administrator gets the personal cards and the OPZ chart, loses the master sections, and gets them all back', async () => {
  await render({ ...full(), summary: ADMIN_SCHEDULE }, { choose: ['11'] });
  assert.equal(byId('staff-personal-scope').hidden, false);
  assert.equal(byId('staff-personal-scope').getAttribute('data-jump-target'), 'overview-personal');
  assert.equal(byId('staff-admin-metrics').hidden, false);
  assert.ok(byId('staff-admin-metrics').textContent.includes(formatNumber(ADMIN_SCHEDULE.administrator_personal.metrics.clients.value)));
  assert.equal(opzHomeId(), 'staff-admin-opz');
  assert.equal(byId('staff-admin-opz').hidden, false);
  assert.equal(byId('staff-branch-scope').hidden, false);
  assert.equal(byId('kpi').hidden, true);
  ['revenue', 'appointments', 'clients'].forEach((name) => assert.equal(section(name).hidden, true, name));
  assert.ok(byId('staff-branch-metrics').querySelectorAll('.card').length > 0);
  assert.equal(byId('extra-services-table').closest('.panel').hidden, true);
  assert.equal(byId('services-details').parentElement.id, 'staff-branch-details');

  await render(full());
  assert.equal(opzHomeId(), opzHome.id);
  assert.equal(byId('staff-admin-opz').hidden, true);
  assert.equal(byId('staff-branch-scope').hidden, true);
  assert.equal(byId('kpi').hidden, false);
  ['revenue', 'appointments', 'clients'].forEach((name) => assert.equal(section(name).hidden, false, name));
  assert.equal(byId('services-details').parentElement.id, 'services-overview-section');
  assert.equal(byId('extra-services-table').closest('.panel').hidden, false);
});

test('a client report link on the clients cards carries the period, the branch and the preset of the page', async () => {
  const link = byId('clients-metrics').querySelector('a[data-report-link]');
  assert.ok(link, 'an owner gets report links on the clients cards');
  const url = new URL(link.getAttribute('href'), 'http://localhost');
  assert.equal(url.searchParams.get('start_date'), byId('overview-start').value);
  assert.equal(url.searchParams.get('end_date'), byId('overview-end').value);
  assert.equal(url.searchParams.get('period_preset'), 'month');
  click(doc.querySelector('[data-overview-preset="week"]'));
  await until(() => byId('clients-metrics').querySelector('a[data-report-link]')?.getAttribute('href').includes('period_preset=week'), 'the week preset in the links');
});

test('nothing failed along the way', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
