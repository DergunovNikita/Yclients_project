// The Overview renderer on its own: a real page (index.html, Chart.js over a canvas stub), a scripted host and the real chart
// kit. What the page owns (user, preset, staff lists) is whatever the test says at the moment of each render.
import assert from 'node:assert/strict';
import test, { after, afterEach, beforeEach } from 'node:test';

const { createPage } = await import('./helpers/page-env.mjs');
// Chart.js picks its frame scheduler when it is first evaluated (synchronous without a `window`, which recurses forever
// on an animation), so a window must exist before it is imported; this one lives as long as the file.
const bootPage = createPage({ routes: {} });
const {
  BarController, BarElement, CategoryScale, Chart, Filler, Legend, LinearScale, LineController, LineElement, PointElement, Tooltip,
} = await import('chart.js');
const { ADMIN_SCHEDULE, FULL } = await import('./fixtures/overview-summaries.mjs');
const { createChartKit } = await import('../src/chartKit.js');
const { createOverviewRenderer } = await import('../src/overviewRenderer.js');

// main.js registers these once at import; the renderer only builds charts out of them.
Chart.register(
  BarController, LineController, BarElement, LineElement, PointElement, CategoryScale, LinearScale, Legend, Tooltip, Filler,
);

const ELS = {
  appointmentsChart: 'appointments-chart',
  appointmentsMeta: 'appointments-meta',
  appointmentsMetrics: 'appointments-metrics',
  appointmentsWarning: 'appointments-warning',
  clientsMetrics: 'clients-metrics',
  compareNote: 'overview-compare-note',
  extraServicesMeta: 'extra-services-meta',
  extraServicesTable: 'extra-services-table',
  kpi: 'kpi',
  opzChart: 'opz-chart',
  opzChartPanel: 'opz-chart-panel',
  periodLabel: 'period-label',
  revenueChart: 'revenue-chart',
  revenueMeta: 'revenue-meta',
  revenueMetrics: 'revenue-metrics',
  servicesChart: 'services-chart',
  servicesDetails: 'services-details',
  servicesMeta: 'services-meta',
  servicesMetrics: 'services-metrics',
  servicesSection: 'services-overview-section',
  servicesTable: 'services-table',
  staffAdminMetrics: 'staff-admin-metrics',
  staffAdminOpz: 'staff-admin-opz',
  staffBranchDetails: 'staff-branch-details',
  staffBranchMetrics: 'staff-branch-metrics',
  staffBranchScope: 'staff-branch-scope',
  staffBranchTitle: 'staff-branch-title',
  staffPersonalDescription: 'staff-personal-description',
  staffPersonalScope: 'staff-personal-scope',
  staffPersonalTitle: 'staff-personal-title',
  tableMeta: 'table-meta',
  visitMetrics: 'visit-metrics',
};
const FILTER_IDS = { start: 'overview-start', end: 'overview-end', branch: 'overview-branch', staff: 'overview-staff' };

const DAILY = [
  { date: '2026-12-01', revenue: 1000, appointments: 3, opz_qty: 1, opz_pct: 33 },
  { date: '2026-12-02', revenue: 2000, appointments: 5, opz_qty: 2, opz_pct: 40 },
];
const SERVICES = [{ service_id: 1, title: 'Cut', sold: 3, revenue: 900 }];
const bundle = (summary = FULL, more = {}) => ({
  summary, revenue_daily: DAILY, top_services: SERVICES, extra_services: [], ...more,
});

const COMPANY = '7';
const OWNER = { role: 'owner', permissions: ['reports.clients'] };
const BARBER = { role: 'barber', permissions: ['reports.clients'] };

let page;
let doc;
let renderer;
let state;
const byId = (id) => doc.getElementById(id);
const reportLink = () => byId('clients-metrics').querySelector('a[data-report-link]');
const opzHomeId = () => byId('opz-chart-panel').parentElement.id;

function choose(...ids) {
  const staff = byId('overview-staff');
  Array.from(staff.options).forEach((option) => {
    // happy-dom caches `selectedOptions` and drops the cache on the attribute, not on `option.selected = …`.
    if (ids.includes(option.value)) option.setAttribute('selected', '');
    else option.removeAttribute('selected');
    option.selected = ids.includes(option.value);
  });
}

function build() {
  const els = Object.fromEntries(Object.entries(ELS)
    .map(([key, id]) => [key, byId(id)]));
  const filterEls = { overview: Object.fromEntries(Object.entries(FILTER_IDS).map(([key, id]) => [key, byId(id)])) };
  renderer = createOverviewRenderer({
    els,
    filterEls,
    host: {
      currentUser: () => state.user,
      overviewPreset: () => state.preset,
      staffItems: () => state.staffItems,
    },
    chartKit: createChartKit(),
  });
  return renderer;
}

beforeEach(() => {
  Object.values(Chart.instances).forEach((chart) => chart.destroy());
  page = createPage({ routes: {} });
  doc = page.document;
  state = { user: OWNER, preset: 'month', staffItems: [] };
  const branch = byId('overview-branch');
  const branchOption = doc.createElement('option');
  branchOption.value = COMPANY;
  branch.appendChild(branchOption);
  branchOption.selected = true;
  ['11', '12'].forEach((id) => {
    const option = doc.createElement('option');
    option.value = id;
    option.dataset.name = `Name${id}`;
    byId('overview-staff').appendChild(option);
  });
  byId('overview-start').value = '2026-12-01';
  byId('overview-end').value = '2026-12-17';
});

afterEach(async () => {
  await page.close();
});

after(async () => {
  await bootPage.close();
});

test('the two tables take an empty list before the first payload: no table, only a note', () => {
  const { renderServicesTable, renderExtraServicesTable } = build();
  renderServicesTable([]);
  renderExtraServicesTable([]);
  [byId('services-table'), byId('extra-services-table')].forEach((box) => {
    assert.equal(box.querySelectorAll('table').length, 0);
    assert.notEqual(box.textContent.trim(), '');
  });
  renderServicesTable([{ service_id: 1, title: 'Cut', sold: 3, revenue: 900 }]);
  assert.equal(byId('services-table').querySelectorAll('tbody tr').length, 1);
});

test('the page preset is read at render time and rides on the client report link with the window and the branch', () => {
  const { renderBundle } = build();
  choose('12');
  renderBundle(bundle());
  const params = new URL(reportLink().getAttribute('href'), 'http://localhost').searchParams;
  assert.equal(params.get('period_preset'), 'month');
  assert.equal(params.get('start_date'), '2026-12-01');
  assert.equal(params.get('end_date'), '2026-12-17');
  assert.equal(params.get('company_ids'), COMPANY);
  assert.equal(params.get('staff_ids'), '12');

  state.preset = 'week';
  renderBundle(bundle());
  assert.equal(new URL(reportLink().getAttribute('href'), 'http://localhost').searchParams.get('period_preset'), 'week');
});

test('a role the owner shut the clients reports for gets the cards without the link, and so does a level scope with no role ids', () => {
  const { renderBundle } = build();
  state.user = { role: 'owner', permissions: [] };
  renderBundle(bundle());
  assert.equal(reportLink(), null);
  assert.ok(byId('clients-metrics').querySelectorAll('.card').length > 0);

  state.user = OWNER;
  renderBundle(bundle({ ...FULL, level_filter: { titles: ['Top'], staff_count: 2 } }));
  assert.equal(reportLink(), null);
  assert.ok(byId('clients-metrics').querySelectorAll('.card').length > 0);
});

test('an owner who selected nobody under a role filter sees the level scope even on an administrator summary', () => {
  build().renderBundle(bundle({ ...ADMIN_SCHEDULE, level_filter: { titles: ['Top'], staff_count: 2 } }));
  assert.equal(byId('staff-personal-scope').hidden, false);
  assert.equal(byId('staff-personal-scope').hasAttribute('data-jump-target'), false);
  assert.equal(byId('staff-admin-metrics').hidden, true);
});

test('a personal account clamped to one administrator row is named from its list and gets the administrator block', () => {
  const { renderBundle } = build();
  state.user = BARBER;
  state.staffItems = [{ id: 11, name: 'Ann' }];
  renderBundle(bundle(ADMIN_SCHEDULE));
  assert.equal(byId('staff-personal-scope').getAttribute('data-jump-target'), 'overview-personal');
  assert.ok(byId('staff-personal-title').textContent.includes('Ann'));
  assert.ok(byId('staff-branch-title').textContent.includes('Ann'));
  assert.equal(opzHomeId(), 'staff-admin-opz');

  state.staffItems = [{ id: 11, name: 'Ann' }, { id: 12, name: 'Bob' }];
  renderBundle(bundle(ADMIN_SCHEDULE));
  assert.equal(byId('staff-personal-scope').hidden, false);
  assert.equal(byId('staff-personal-title').textContent.includes('Ann'), false, 'two rows name nobody');
});

test('a personal account on a non-administrator summary with a role filter is not shown the level scope', () => {
  const { renderBundle } = build();
  state.user = BARBER;
  renderBundle(bundle({ ...FULL, level_filter: { titles: ['Top'], staff_count: 2 } }));
  assert.equal(byId('staff-personal-scope').hidden, false, 'a barber gets the group heading');
  state.user = OWNER;
  renderBundle(bundle(FULL));
  assert.equal(byId('staff-personal-scope').hidden, true);
});

test('the OPZ chart goes to the administrator block and returns to the home it was built in', () => {
  const { renderBundle } = build();
  const home = byId('opz-chart-panel').parentElement;
  choose('11');
  renderBundle(bundle(ADMIN_SCHEDULE));
  assert.equal(opzHomeId(), 'staff-admin-opz');
  choose();
  renderBundle(bundle());
  assert.equal(byId('opz-chart-panel').parentElement === home, true);
  choose('11');
  renderBundle(bundle(ADMIN_SCHEDULE));
  choose('11', '12');
  renderBundle(bundle(ADMIN_SCHEDULE));
  assert.equal(byId('opz-chart-panel').parentElement === home, true, 'a group scope takes the panel back from the administrator block');
  choose('11');
  renderBundle(bundle(ADMIN_SCHEDULE));
  choose();
  renderBundle(bundle());
  renderBundle(bundle({ ...FULL, level_filter: { titles: ['Top'], staff_count: 2 } }));
  assert.equal(byId('opz-chart-panel').parentElement === home, true, 'a role scope takes it back too');
});
