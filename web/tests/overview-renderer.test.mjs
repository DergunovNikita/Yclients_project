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
const { ADMIN_SCHEDULE, FULL, REVENUE_HIDDEN } = await import('./fixtures/overview-summaries.mjs');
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
let kit;
let renderer;
let state;
let hostCalls;
const byId = (id) => doc.getElementById(id);
const section = (name) => doc.querySelector(`[data-overview-section="${name}"]`);
const chartOf = (id) => Chart.getChart(byId(id));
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

function build({ withNote = true } = {}) {
  const els = Object.fromEntries(Object.entries(ELS)
    .filter(([key]) => withNote || key !== 'compareNote')
    .map(([key, id]) => [key, byId(id)]));
  const filterEls = { overview: Object.fromEntries(Object.entries(FILTER_IDS).map(([key, id]) => [key, byId(id)])) };
  kit = createChartKit();
  renderer = createOverviewRenderer({
    els,
    filterEls,
    host: {
      currentUser: () => { hostCalls.push('currentUser'); return state.user; },
      overviewPreset: () => { hostCalls.push('overviewPreset'); return state.preset; },
      staffItems: (filter) => { hostCalls.push(`staffItems:${filter === filterEls.overview}`); return state.staffItems; },
    },
    chartKit: kit,
  });
  return renderer;
}

beforeEach(() => {
  Object.values(Chart.instances).forEach((chart) => chart.destroy());
  page = createPage({ routes: {} });
  doc = page.document;
  state = { user: OWNER, preset: 'month', staffItems: [] };
  hostCalls = [];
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

test('constructing the renderer reads nothing from the host and draws nothing', () => {
  build();
  assert.deepEqual(hostCalls, []);
  assert.equal(Object.keys(Chart.instances).length, 0);
  assert.equal(kit.chartRedraws.size, 0);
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

test('the charts are built into the kit the page gave: its registry holds each live instance and how to redraw it', () => {
  build().renderBundle(bundle());
  assert.equal(kit.charts.revenue, chartOf('revenue-chart'));
  assert.equal(kit.charts.appointments, chartOf('appointments-chart'));
  assert.equal(kit.charts.opz, chartOf('opz-chart'));
  assert.equal(kit.charts.services, chartOf('services-chart'));
  assert.deepEqual([...kit.chartRedraws.keys()].sort(), ['appointments', 'opz', 'revenue', 'services']);
});

test('a second render destroys the previous instances; money hidden destroys the money ones and forgets how to redraw them', () => {
  const { renderBundle } = build();
  renderBundle(bundle());
  const first = { ...kit.charts };
  renderBundle(bundle());
  ['revenue', 'appointments', 'opz', 'services'].forEach((name) => {
    assert.notEqual(kit.charts[name], first[name], name);
    assert.equal(Chart.getChart(first[name].canvas) === first[name], false, `${name} stayed registered`);
  });
  assert.equal(Object.keys(Chart.instances).length, 4);

  renderBundle(bundle(REVENUE_HIDDEN));
  assert.equal(kit.charts.revenue, null);
  assert.equal(kit.charts.services, null);
  assert.equal(Object.keys(Chart.instances).length, 2);
  assert.deepEqual([...kit.chartRedraws.keys()].sort(), ['appointments', 'opz']);
});

test('empty datasets drop the instance and mark the canvas; the redraw entry stays so the chart returns with data', () => {
  const { renderBundle } = build();
  renderBundle(bundle());
  renderBundle(bundle(FULL, { revenue_daily: [], top_services: [] }));
  ['revenue', 'appointments', 'opz', 'services'].forEach((name) => assert.equal(kit.charts[name], null, name));
  assert.equal(Object.keys(Chart.instances).length, 0);
  assert.equal(byId('revenue-chart').style.visibility, 'hidden');
  assert.equal(kit.chartRedraws.size, 4);
  renderBundle(bundle());
  assert.equal(Object.keys(Chart.instances).length, 4);
  assert.equal(byId('revenue-chart').style.visibility, '');
});

test('a chart handed an empty dataset drops the instance it still holds, so no stale chart stays under the note', () => {
  // Every renderer destroys its chart before asking, so only the kit itself can show that the drop is its own duty.
  const empty = createChartKit();
  const destroyed = [];
  empty.charts.revenue = { destroy: () => destroyed.push('revenue') };
  assert.equal(empty.chartIsEmpty('revenue', byId('revenue-chart'), ['2026-12-01'], [{ data: [5] }]), false);
  assert.deepEqual(destroyed, []);
  assert.equal(empty.chartIsEmpty('revenue', byId('revenue-chart'), [], [{ data: [] }]), true);
  assert.deepEqual(destroyed, ['revenue']);
  assert.equal(empty.charts.revenue, null);
});

test('the theme change redraws the registered charts only after bind(), and every entry of the shared registry', () => {
  build().renderBundle(bundle());
  const revenueBefore = kit.charts.revenue;
  let planRedraws = 0;
  kit.chartRedraws.set('planCharts', () => { planRedraws += 1; });
  const themeChange = () => doc.dispatchEvent(new page.window.CustomEvent('portal:theme-change'));
  themeChange();
  assert.equal(kit.charts.revenue, revenueBefore, 'a kit that was not bound listens to nothing');
  assert.equal(planRedraws, 0);

  kit.bind();
  themeChange();
  assert.notEqual(kit.charts.revenue, revenueBefore);
  assert.equal(planRedraws, 1);
  assert.equal(Object.keys(Chart.instances).length, 4);
});

test('the daily series and the top 8 services reach the charts as given', () => {
  const many = Array.from({ length: 10 }, (_, i) => ({ service_id: i + 1, title: `S${i}`, sold: 1, revenue: 100 + i }));
  build().renderBundle(bundle(FULL, { top_services: many }));
  assert.deepEqual(kit.charts.revenue.data.datasets[0].data, DAILY.map((d) => d.revenue));
  assert.deepEqual(kit.charts.appointments.data.datasets[0].data, DAILY.map((d) => d.appointments));
  assert.deepEqual(kit.charts.opz.data.datasets[1].data, DAILY.map((d) => d.opz_pct));
  assert.deepEqual(kit.charts.services.data.datasets[0].data, many.slice(0, 8).map((s) => s.revenue));
  assert.equal(byId('services-table').querySelectorAll('tbody tr').length, 10);
});

test('a page without the compare note element still renders', () => {
  build({ withNote: false }).renderBundle(bundle(ADMIN_SCHEDULE));
  assert.equal(Object.keys(Chart.instances).length, 4);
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
  assert.ok(hostCalls.includes('overviewPreset'));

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
  assert.ok(hostCalls.includes('staffItems:true'), 'the list is the overview filter\'s');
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

test('the money sections hide with financials_hidden and all sections come back on the next payload', () => {
  const { renderBundle } = build();
  renderBundle(bundle(REVENUE_HIDDEN));
  assert.equal(section('revenue').hidden, true);
  assert.equal(byId('services-details').hidden, true);
  assert.equal(byId('services-table').querySelectorAll('table').length, 0);
  assert.equal(byId('revenue-metrics').querySelectorAll('.card').length, 0);
  choose('11');
  renderBundle(bundle(ADMIN_SCHEDULE));
  ['revenue', 'appointments', 'clients'].forEach((name) => assert.equal(section(name).hidden, true, name));
  assert.equal(byId('kpi').hidden, true);
  renderBundle(bundle());
  ['revenue', 'appointments', 'clients', 'services'].forEach((name) => assert.equal(section(name).hidden, false, name));
  assert.equal(byId('services-details').hidden, false);
  assert.equal(byId('kpi').hidden, false);
});

test('leaving the administrator scope empties the branch-shift cards and moves the details back to the services section', () => {
  const { renderBundle } = build();
  choose('11');
  renderBundle(bundle(ADMIN_SCHEDULE));
  assert.ok(byId('staff-branch-metrics').querySelectorAll('.card').length > 0);
  assert.equal(byId('services-details').parentElement.id, 'staff-branch-details');
  renderBundle(bundle());
  assert.equal(byId('staff-branch-metrics').querySelectorAll('.card').length, 0);
  assert.equal(byId('services-details').parentElement.id, 'services-overview-section');
});
