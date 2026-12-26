// The report viewer controller over the real index.html: what a report link (F5, bookmark, shared) asks the API for.
// One file = one page (ES modules evaluate once), tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const DATA = 'GET /dashboard/reports/data';
const routes = {
  'GET /dashboard/reports': () => ({
    data: [{ id: 'r1', title: 'R1', description: '', group: 'g', themes: [], roles: [], filters: { date_range: true } }],
  }),
  // Branch 2 left the tenant: the default (current month) period does not list it.
  'GET /dashboard/branches': () => ({
    data: [{ id: 1, title: 'Open' }, { id: 2, title: 'Left', reporting_end_date: '2026-08-31' }],
  }),
  'GET /dashboard/staff': () => ({ data: [] }),
  [DATA]: () => ({ status: 500, body: { detail: 'not scripted' } }),
};

let page;
let controller;
const errors = [];
const retries = []; // the «Retry» action each error came with

before(async () => {
  page = createPage({ routes, url: 'http://localhost/reports/r1?start_date=2026-08-01&end_date=2026-08-31&company_ids=2' });
  const { initReports } = await import('../src/reports/index.js');
  controller = initReports({
    clearError: () => {},
    showError: (message, options) => {
      errors.push(message);
      retries.push(options?.retry);
    },
  });
});

after(async () => {
  controller?.clear();
  await page?.close();
});

test('a link naming a branch that only its own period lists keeps that branch instead of opening the whole network', async () => {
  await controller.loadFromLocation();
  await until(() => page.requestsTo(DATA).length === 1, 'the report data request');
  assert.equal(page.requestsTo(DATA)[0].query.company_ids, '2');
  assert.equal(page.requestsTo('GET /dashboard/staff').length, 1, 'the employee list is read once, for the link scope');
});

test('a link naming a branch its period cannot reach asks for no data rather than for every branch', async () => {
  errors.length = 0;
  page.window.history.replaceState({}, '', '/reports/r1?start_date=2026-10-01&end_date=2026-10-31&company_ids=2');
  await controller.loadFromLocation();
  assert.equal(page.requestsTo(DATA).length, 1);
  assert.equal(errors.length, 1);
});

test('a page opened on a blocked link still reads the employee list, or the filter stays empty on the next report',
  async () => {
    controller.clear();
    const before = page.requestsTo('GET /dashboard/staff').length;
    await controller.loadFromLocation();
    await until(() => page.requestsTo('GET /dashboard/staff').length === before + 1, 'the employee list');
    assert.equal(page.requestsTo(DATA).length, 1);
  });

test('a link blocked because the branches could not be read keeps the warning that says so', async () => {
  controller.clear();
  routes['GET /dashboard/branches'] = () => ({ status: 500, body: { detail: 'branches-down' } });
  const staff = page.requestsTo('GET /dashboard/staff').length;
  await controller.loadFromLocation();
  await new Promise((resolve) => setTimeout(resolve, 50));
  const warning = page.document.getElementById('reports-filter-warning');
  assert.equal(warning.hidden, false);
  assert.equal(page.requestsTo('GET /dashboard/staff').length, staff);
});

const change = (id, value) => {
  const input = page.document.getElementById(id);
  input.value = value;
  input.dispatchEvent(new page.window.Event('change', { bubbles: true }));
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 60));

async function openBranchReport() {
  routes['GET /dashboard/branches'] = () => ({ data: [{ id: 1, title: 'Open' }] });
  routes[DATA] = () => ({ data: { report_id: 'r1', title: 'R1', table: { columns: [], rows: [] } } });
  page.window.history.replaceState({}, '', '/reports/r1?start_date=2026-08-01&end_date=2026-08-31&company_ids=1');
  controller.clear();
  await controller.loadFromLocation();
  await settle();
}

test('a year still being typed into the report period asks the API for nothing', async () => {
  await openBranchReport();
  const sent = [page.requestsTo(DATA).length, page.requestsTo('GET /dashboard/staff').length];
  change('report-start', '0002-08-01');
  change('report-end', '0202-08-31');
  change('report-compare-start', '0002-07-01');
  await settle();
  assert.deepEqual([page.requestsTo(DATA).length, page.requestsTo('GET /dashboard/staff').length], sent);
});

test('the title of a catalog card is a button, so a report opens from the keyboard', async () => {
  await openBranchReport();
  page.window.history.replaceState({}, '', '/reports');
  await controller.loadFromLocation();
  const sent = page.requestsTo(DATA).length;
  const title = page.document.querySelector('.report-card h4 button[type="button"]');
  assert.equal(Boolean(title), true);
  title.click();
  await until(() => page.requestsTo(DATA).length === sent + 1, 'the report data request');
});

test('a report snapshot names the branch its data was asked for with, not what the filter reads since', async () => {
  await openBranchReport();
  const branch = page.document.getElementById('report-branch');
  const table = { id: 't', title: 'T', columns: [{ key: 'name', label: 'Name', format: 'text' }], rows: [{ name: 'x' }] };
  routes[DATA] = () => ({ data: { report_id: 'r1', title: 'R1', tables: [table] } });
  change('report-end', '2026-08-30');
  await settle();
  // Moved without a `change`: an open menu reports only when it closes.
  branch.options[0].selected = false;
  const scroll = page.document.querySelector('.reports-table-scroll');
  Object.defineProperty(scroll, 'clientWidth', { value: 300 });
  page.document.querySelector('[data-report-snapshot]').click();
  const caption = page.document.querySelector('.table-snapshot-sheet__caption p')?.textContent || '';
  assert.equal(caption.includes('Open'), true);
});

test('a snapshot of a searched table says what it was searched for', async () => {
  await openBranchReport();
  const rows = Array.from({ length: 8 }, (_, index) => ({ name: `row-${index}` }));
  const table = { id: 't', title: 'T', columns: [{ key: 'name', label: 'Name', format: 'text' }], rows };
  routes[DATA] = () => ({ data: { report_id: 'r1', title: 'R1', tables: [table] } });
  change('report-end', '2026-08-29');
  await settle();
  const search = page.document.querySelector('[data-report-search]');
  search.value = 'row-3';
  search.dispatchEvent(new page.window.Event('input', { bubbles: true }));
  const scroll = page.document.querySelector('.reports-table-scroll');
  Object.defineProperty(scroll, 'clientWidth', { value: 300 });
  page.document.querySelector('[data-report-snapshot]').click();
  const caption = page.document.querySelector('.table-snapshot-sheet__caption p')?.textContent || '';
  assert.equal(caption.includes('row-3'), true);
});

const person = (id, name, positionId, level) => ({
  id, name, category: 'barber', company_id: 1, company_title: 'Open', position_id: positionId, level: { key: level, title: level },
});
const PEOPLE = [person(11, 'Ann', 101, 'top'), person(12, 'Bob', 102, 'premium')];
const chosen = (selectId) => Array.from(page.document.getElementById(selectId).options)
  .filter((option) => option.selected).map((option) => option.value);
const choose = (selectId, value) => {
  const select = page.document.getElementById(selectId);
  Array.from(select.options).forEach((option) => { option.selected = option.value === value; });
  select.dispatchEvent(new page.window.Event('change', { bubbles: true }));
};
const chosenStaff = () => chosen('report-staff');
const chooseStaff = (id) => choose('report-staff', id);
const lastAsked = (param) => page.requestsTo(DATA).at(-1).query[param];
const lastStaffAsked = () => lastAsked('staff_ids');

async function openStaffReport(search = '&staff_ids=11') {
  routes['GET /dashboard/reports'] = () => ({
    data: [{
      id: 'r1',
      title: 'R1',
      description: '',
      group: 'g',
      themes: [],
      roles: [],
      filters: { date_range: true, staff: true, staff_level: true },
    }],
  });
  routes['GET /dashboard/staff'] = () => ({ data: PEOPLE });
  await openBranchReport();
  page.window.history.replaceState({}, '', `/reports/r1?start_date=2026-08-01&end_date=2026-08-31&company_ids=1${search}`);
  await controller.loadFromLocation();
  await settle();
}

async function chooseWhileTheListLoads(selectId, value) {
  let release;
  routes['GET /dashboard/staff'] = () => new Promise((resolve) => { release = () => resolve({ data: PEOPLE }); });
  change('report-end', '2026-08-30');
  await until(() => release, 'the employee list to be asked for');
  choose(selectId, value);
  release();
  await settle();
}

test('an employee chosen while the list of a new period is loading stays chosen when it arrives', async () => {
  await openStaffReport();
  assert.deepEqual([chosenStaff(), lastStaffAsked()], [['11'], '11']);

  await chooseWhileTheListLoads('report-staff', '12');
  assert.deepEqual([chosenStaff(), lastStaffAsked()], [['12'], '12']);
});

test('a level chosen while the list of a new period is loading stays chosen when it arrives', async () => {
  await openStaffReport('');
  await chooseWhileTheListLoads('report-level', '102');
  assert.deepEqual([chosen('report-level'), lastAsked('staff_position_ids')], [['102'], '102']);
});

test('a link naming nobody clears the employee chosen before, over the same list and over a new one', async () => {
  await openStaffReport();
  for (const end of ['2026-08-31', '2026-08-30']) {
    chooseStaff('12');
    page.window.history.replaceState({}, '', `/reports/r1?start_date=2026-08-01&end_date=${end}&company_ids=1`);
    await controller.loadFromLocation();
    await settle();
    assert.deepEqual([chosenStaff(), lastStaffAsked()], [[], undefined], `period ending ${end}`);
  }
});

test('Retry after a failed employee list keeps the employee chosen since', async () => {
  await openStaffReport();
  routes['GET /dashboard/staff'] = () => ({ status: 500, body: { detail: 'staff-down' } });
  change('report-end', '2026-08-30');
  const retry = () => page.document.querySelector('#reports-filter-warning button');
  await until(retry, 'the warning with Retry');
  await settle();
  chooseStaff('12');
  await settle();

  routes['GET /dashboard/staff'] = () => ({ data: PEOPLE });
  retry().click();
  await until(() => page.document.getElementById('reports-filter-warning').hidden, 'the warning to go');
  assert.deepEqual(chosenStaff(), ['12']);
});

// A link that names nobody, opened over a period whose employee list cannot be read: the filter still shows the
// previous list, and the warning offers Retry.
async function openOverAFailedStaffList(search) {
  await openStaffReport(search);
  routes['GET /dashboard/staff'] = () => ({ status: 500, body: { detail: 'staff-down' } });
  page.window.history.replaceState({}, '', '/reports/r1?start_date=2026-08-01&end_date=2026-08-29&company_ids=1');
  await controller.loadFromLocation();
  await settle();
  routes['GET /dashboard/staff'] = () => ({ data: PEOPLE });
}

async function retryTheStaffList() {
  page.document.querySelector('#reports-filter-warning button').click();
  await until(() => page.document.getElementById('reports-filter-warning').hidden, 'the warning to go');
  await settle();
}

test('Retry of a failed list on a link naming nobody keeps the employee picked since: the numbers on screen are his', async () => {
  await openOverAFailedStaffList('');
  chooseStaff('12');
  await settle();
  assert.equal(lastStaffAsked(), '12');

  await retryTheStaffList();
  assert.deepEqual([chosenStaff(), lastStaffAsked()], [['12'], '12']);
});

test('Retry keeps an employee picked while the list that then failed was still loading', async () => {
  await openStaffReport('');
  let fail;
  routes['GET /dashboard/staff'] = () => new Promise((resolve) => {
    fail = () => resolve({ status: 500, body: { detail: 'staff-down' } });
  });
  page.window.history.replaceState({}, '', '/reports/r1?start_date=2026-08-01&end_date=2026-08-24&company_ids=1');
  const loading = controller.loadFromLocation();
  await until(() => fail, 'the list to be asked for');
  chooseStaff('12');
  fail();
  await loading;
  await settle();
  routes['GET /dashboard/staff'] = () => ({ data: PEOPLE });

  await retryTheStaffList();
  assert.deepEqual([chosenStaff(), lastStaffAsked()], [['12'], '12']);
});

test('an employee picked while the retried list loads does not leave his numbers under a filter that names nobody', async () => {
  await openOverAFailedStaffList('');
  let arrive;
  routes['GET /dashboard/staff'] = () => new Promise((resolve) => { arrive = () => resolve({ data: PEOPLE }); });
  page.document.querySelector('#reports-filter-warning button').click();
  await until(() => arrive, 'the list to be asked for again');
  chooseStaff('12');
  await settle();
  assert.equal(lastStaffAsked(), '12');

  arrive();
  await until(() => page.document.getElementById('reports-filter-warning').hidden, 'the warning to go');
  await settle();
  // The link named nobody and Retry had already asked for that: the filter says so, and so do the numbers.
  assert.deepEqual([chosenStaff(), lastStaffAsked()], [[], undefined]);
});

test('Retry of a failed list keeps the level picked since, as it keeps a person', async () => {
  // A level can be picked without the list only where no report was opened after the failure: on a refused link.
  await openStaffReport('');
  routes['GET /dashboard/staff'] = () => ({ status: 500, body: { detail: 'staff-down' } });
  page.window.history.replaceState({}, '', '/reports/r1?start_date=2026-08-01&end_date=2026-08-23&company_ids=1&staff_ids=11');
  await controller.loadFromLocation();
  await settle();
  assert.equal(page.document.getElementById('report-level-field').hidden, false, 'the level can be picked here');
  choose('report-level', '102');
  await settle();
  assert.equal(lastAsked('staff_position_ids'), '102');
  routes['GET /dashboard/staff'] = () => ({ data: PEOPLE });

  await retryTheStaffList();
  assert.deepEqual([chosen('report-level'), lastAsked('staff_position_ids')], [['102'], '102']);
});

test('Retry of a failed list on a link naming a level brings the level back and loads the report for it', async () => {
  await openStaffReport('');
  routes['GET /dashboard/staff'] = () => ({ status: 500, body: { detail: 'staff-down' } });
  page.window.history.replaceState({}, '', '/reports/r1?start_date=2026-08-01&end_date=2026-08-28&company_ids=1&staff_position_ids=102');
  await controller.loadFromLocation();
  await settle();
  // The levels come with the list, so without it the report is on screen for everyone.
  assert.deepEqual([chosen('report-level'), lastAsked('staff_position_ids')], [[], undefined]);
  routes['GET /dashboard/staff'] = () => ({ data: PEOPLE });

  await retryTheStaffList();
  assert.deepEqual([chosen('report-level'), lastAsked('staff_position_ids'), lastAsked('end_date')], [['102'], '102', '2026-08-28']);
});

test('Retry of a failed list does not open a link the filters refused: it would be opened for everyone', async () => {
  // Bob is on screen from the link before; the next link names Ann, and the list that would confirm her is down.
  await openStaffReport('&staff_ids=12');
  routes['GET /dashboard/staff'] = () => ({ status: 500, body: { detail: 'staff-down' } });
  page.window.history.replaceState({}, '', '/reports/r1?start_date=2026-08-01&end_date=2026-08-27&company_ids=1&staff_ids=11');
  await controller.loadFromLocation();
  await settle();
  const sent = page.requestsTo(DATA).length;
  const reopenTheLink = retries.at(-1);
  routes['GET /dashboard/staff'] = () => ({ data: PEOPLE });

  await retryTheStaffList();
  assert.deepEqual(
    [page.requestsTo(DATA).length, onScreen().blank, page.window.location.search.includes('staff_ids=11')],
    [sent, false, true],
  );

  // The link is opened by the error's own Retry, for the person it names; from then on the report follows the
  // filter again.
  await reopenTheLink();
  await settle();
  assert.deepEqual([chosenStaff(), lastStaffAsked(), lastAsked('end_date')], [['11'], '11', '2026-08-27']);
  routes['GET /dashboard/staff'] = () => ({ status: 500, body: { detail: 'staff-down' } });
  change('report-end', '2026-08-26');
  await settle();
  routes['GET /dashboard/staff'] = () => ({ data: [PEOPLE[1]] });
  await retryTheStaffList();
  assert.deepEqual([chosenStaff(), lastStaffAsked(), lastAsked('end_date')], [[], undefined, '2026-08-26']);
});

test('Retry that changes who is chosen reloads the report, or the numbers would stay for someone the filter no longer names', async () => {
  // The employee of the previous link is still selected in the list that could not be replaced.
  await openOverAFailedStaffList('&staff_ids=11');
  assert.deepEqual([chosenStaff(), lastStaffAsked()], [['11'], '11']);

  await retryTheStaffList();
  assert.deepEqual([chosenStaff(), lastStaffAsked()], [[], undefined]);
});

// --- what the viewer holds: a report or a message --------------------------------------------------------------------

const rowsTable = (mark) => ({
  id: 't', title: 'T', columns: [{ key: 'name', label: 'Name', format: 'text' }], rows: [{ name: mark }],
});
const reportAnswer = (id) => ({
  data: { report_id: id, title: `Title of ${id}`, period: { start: '2026-08-01', end: '2026-08-31' }, tables: [rowsTable(`row-of-${id}`)] },
});
const DATA_DOWN = { status: 500, body: { detail: 'data-down' } };
let dataOf = {}; // by report id: an answer, or a function returning one (a promise holds it)
const refreshButton = () => page.document.getElementById('report-refresh');
const subtitle = () => page.document.getElementById('reports-viewer-subtitle').textContent;
// Charts that are still alive: one left behind by a report that is no longer on screen is a leak.
const liveCharts = async () => Object.keys((await import('chart.js')).Chart.instances).length;
const withChart = (answer) => ({
  data: {
    ...answer.data,
    charts: [{ id: 'bar', type: 'bar', labels: ['a', 'b'], datasets: [{ label: 'L', data: [1, 2], format: 'number' }] }],
  },
});
// What a person reads: whose title is up and whose rows are under it.
const onScreen = () => {
  const content = page.document.getElementById('reports-report-content').textContent;
  return {
    title: page.document.getElementById('reports-viewer-title').textContent,
    rows: ['ra', 'rb'].filter((id) => content.includes(`row-of-${id}`)),
    blank: content.trim() === '',
  };
};

function openTwoReports() {
  const card = (id) => ({ id, title: `Card ${id}`, description: '', group: 'g', themes: [], roles: [], filters: { date_range: true } });
  routes['GET /dashboard/reports'] = () => ({ data: [card('ra'), card('rb')] });
  routes['GET /dashboard/branches'] = () => ({ data: [{ id: 1, title: 'Open' }] });
  routes['GET /dashboard/staff'] = () => ({ data: [] });
  dataOf = { ra: reportAnswer('ra'), rb: reportAnswer('rb') };
  routes[DATA] = (query) => (typeof dataOf[query.report_id] === 'function' ? dataOf[query.report_id]() : dataOf[query.report_id]);
  controller.clear();
}

// `end` tells loads apart: the viewer remembers an answer by everything it was asked with.
async function go(reportId, end = '2026-08-31') {
  page.window.history.replaceState({}, '', `/reports/${reportId}?start_date=2026-08-01&end_date=${end}&company_ids=1`);
  await controller.loadFromLocation();
  await settle();
}

function hold(reportId, answer = reportAnswer(reportId)) {
  const held = {};
  dataOf[reportId] = () => new Promise((resolve) => { held.release = () => resolve(answer); });
  return held;
}

test('a report that never loaded and fails shows a message, not an empty page, and Retry loads it', async () => {
  openTwoReports();
  const failing = hold('ra', DATA_DOWN);
  const told = errors.length;
  go('ra', '2026-08-20');
  await until(() => failing.release, 'the data to be asked for');
  const whileLoading = subtitle();
  failing.release();
  await settle();
  assert.equal(errors.length, told + 1);
  assert.deepEqual([onScreen().rows, onScreen().blank, refreshButton().disabled], [[], false, false]);
  const underTheMessage = subtitle();
  assert.notEqual(underTheMessage, whileLoading, 'a message does not read as still loading');

  const retried = hold('ra');
  retries.at(-1)();
  await until(() => retried.release, 'the data to be asked for again');
  assert.deepEqual([onScreen().blank, subtitle()], [true, whileLoading], 'the message is gone while the report loads');
  retried.release();
  await settle();
  assert.deepEqual([onScreen().title, onScreen().rows], ['Title of ra', ['ra']]);
  assert.equal([whileLoading, underTheMessage].includes(subtitle()), false, 'the report is captioned with its period');
});

test('an answer for a report the person has left does not replace the report opened since', async () => {
  openTwoReports();
  const held = hold('ra');
  go('ra');
  await until(() => held.release, 'the data of the first report to be asked for');
  await go('rb');
  assert.deepEqual([onScreen().title, onScreen().rows], ['Title of rb', ['rb']]);

  held.release();
  await settle();
  assert.deepEqual([onScreen().title, onScreen().rows], ['Title of rb', ['rb']]);
  assert.equal(refreshButton().disabled, false);
});

test('a reload that fails leaves the report that was on screen, says so and leaves Refresh usable', async () => {
  openTwoReports();
  await go('ra');
  dataOf.ra = DATA_DOWN;
  const told = errors.length;
  refreshButton().click();
  await until(() => errors.length > told && !refreshButton().disabled, 'the failed reload to be told');
  assert.deepEqual(onScreen().rows, ['ra']);
});

test('a report held in memory is shown at once on the way back, before the server answers', async () => {
  openTwoReports();
  await go('ra');
  await go('rb');
  const held = hold('ra');
  go('ra');
  await until(() => held.release, 'the data of the report to be asked for again');
  assert.deepEqual(onScreen().rows, ['ra']);

  held.release();
  await settle();
  assert.deepEqual([onScreen().title, onScreen().rows], ['Title of ra', ['ra']]);
});

test('a reload under another period dims the report on screen instead of clearing it', async () => {
  openTwoReports();
  await go('ra');
  const held = hold('ra');
  change('report-end', '2026-08-25');
  await until(() => held.release, 'the data of the new period to be asked for');
  assert.deepEqual(onScreen().rows, ['ra']);
  held.release();
  await settle();
});

test('a period whose start is after its end asks for nothing and takes the previous numbers and charts off the screen', async () => {
  openTwoReports();
  dataOf.ra = withChart(reportAnswer('ra'));
  await go('ra');
  assert.equal(await liveCharts(), 1);
  const sent = page.requestsTo(DATA).length;
  change('report-start', '2026-09-15');
  await settle();
  assert.equal(page.requestsTo(DATA).length, sent);
  assert.deepEqual([onScreen().rows, onScreen().blank, refreshButton().disabled], [[], false, false]);
  assert.equal(await liveCharts(), 0);

  // The message is not a report: the next load starts from a blank viewer, not from the message dimmed.
  const held = hold('ra');
  change('report-start', '2026-08-05');
  await until(() => held.release, 'the data of the corrected period to be asked for');
  assert.equal(onScreen().blank, true);
  held.release();
  await settle();
  assert.deepEqual(onScreen().rows, ['ra']);
});

test('a link the filters cannot reach replaces the report on screen with a message', async () => {
  openTwoReports();
  await go('ra');
  assert.deepEqual(onScreen().rows, ['ra']);
  // Branch 2 is not in the list, so the link is blocked rather than widened to every branch.
  page.window.history.replaceState({}, '', '/reports/ra?start_date=2026-08-01&end_date=2026-08-31&company_ids=2');
  await controller.loadFromLocation();
  await settle();
  assert.deepEqual([onScreen().rows, onScreen().blank, refreshButton().disabled], [[], false, false]);
});
