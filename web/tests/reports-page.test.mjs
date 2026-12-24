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

before(async () => {
  page = createPage({ routes, url: 'http://localhost/reports/r1?start_date=2026-08-01&end_date=2026-08-31&company_ids=2' });
  const { initReports } = await import('../src/reports/index.js');
  controller = initReports({ clearError: () => {}, showError: (message) => errors.push(message) });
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
