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
