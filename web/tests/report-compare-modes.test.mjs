// The comparison baseline picker over the real index.html: what each mode asks the API for.
// One file = one page (ES modules evaluate once), tests run in order and share it.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const DATA = 'GET /dashboard/reports/data';
let comparison;
const routes = {
  'GET /dashboard/reports': () => ({
    data: [{ id: 'r1', title: 'R1', description: '', group: 'g', themes: [], roles: [], filters: { date_range: true } }],
  }),
  'GET /dashboard/branches': () => ({ data: [{ id: 1, title: 'Open' }] }),
  'GET /dashboard/staff': () => ({ data: [] }),
  [DATA]: () => ({ data: { report_id: 'r1', title: 'R1', ...(comparison ? { comparison } : {}) } }),
};

let page;
let controller;

before(async () => {
  page = createPage({ routes, url: 'http://localhost/reports/r1' });
  const { initReports } = await import('../src/reports/index.js');
  controller = initReports({ clearError: () => {}, showError: () => {} });
});

after(async () => {
  controller?.clear();
  await page?.close();
});

const byId = (id) => page.document.getElementById(id);
const sent = () => page.requestsTo(DATA).length;
const asked = () => {
  const { compare_start_date: start, compare_end_date: end, compare_previous: previous } = page.requestsTo(DATA).at(-1).query;
  return [start, end, previous];
};
const link = () => new URLSearchParams(page.window.location.search);

async function change(id, value) {
  const count = sent();
  const input = byId(id);
  input.value = value;
  input.dispatchEvent(new page.window.Event('change', { bubbles: true }));
  await until(() => sent() > count, `the report to be asked for after ${id} changed`);
}

async function open(search) {
  const count = sent();
  page.window.history.replaceState({}, '', `/reports/r1?${search}`);
  controller.clear();
  await controller.loadFromLocation();
  await until(() => sent() > count, 'the report data request');
}

const MARCH = 'start_date=2026-03-01&end_date=2026-03-31';

test('picking a year ago ticks the comparison and asks for the same dates a year back', async () => {
  await open(MARCH);
  await change('report-compare-mode', 'year');
  assert.equal(byId('report-compare-enabled').checked, true);
  assert.deepEqual(asked(), ['2025-03-01', '2025-03-31', undefined]);
  assert.equal(link().get('compare_mode'), 'year');
  assert.equal(page.requestsTo(DATA).at(-1).query.compare_mode, undefined, 'the API does not know the modes');
});

test('the year window follows a new period', async () => {
  await change('report-end', '2026-03-15');
  assert.deepEqual(asked(), ['2025-03-01', '2025-03-15', undefined]);
  await change('report-month', '2025-02');
  assert.deepEqual(asked(), ['2024-02-01', '2024-02-29', undefined]);
});

test('a reload of a year link asks for the same window and keeps following the period', async () => {
  await open(page.window.location.search.slice(1));
  assert.equal(byId('report-compare-mode').value, 'year');
  assert.deepEqual(asked(), ['2024-02-01', '2024-02-29', undefined]);
  await change('report-month', '2026-01');
  assert.deepEqual(asked(), ['2025-01-01', '2025-01-31', undefined]);
});

test('a date edited by hand makes the window the person\'s own, and a new period leaves it', async () => {
  await change('report-compare-start', '2025-01-10');
  assert.equal(byId('report-compare-mode').value, 'custom');
  await change('report-end', '2026-01-20');
  assert.deepEqual(asked(), ['2025-01-10', '2025-01-31', undefined]);
  assert.equal(link().has('compare_mode'), false);
});

test('a link whose dates disagree with its year mode keeps the dates as custom', async () => {
  await open(`${MARCH}&compare_mode=year&compare_start_date=2024-05-01&compare_end_date=2024-05-31`);
  assert.equal(byId('report-compare-mode').value, 'custom');
  assert.deepEqual(asked(), ['2024-05-01', '2024-05-31', undefined]);
});

test('going back to the previous period under a preset asks for the preset baseline with no dates', async () => {
  await open(`${MARCH}&period_preset=month`);
  await change('report-compare-mode', 'year_weekday');
  assert.deepEqual(asked(), ['2025-03-02', '2025-04-01', undefined]);
  await change('report-compare-mode', 'previous');
  assert.deepEqual(asked(), [undefined, undefined, 'true']);
  assert.equal(byId('report-compare-start').value, '');
});

test('a period longer than a year asks for no comparison in a year mode and says so', async () => {
  await open('start_date=2025-01-01&end_date=2026-03-31&period_preset=year');
  await change('report-compare-mode', 'year');
  assert.deepEqual(asked(), [undefined, undefined, undefined]);
  await until(() => byId('reports-route-note')?.hidden === false, 'the note about the dropped comparison');
});

test('branches that do not cover both periods are warned about, and only then', async () => {
  const warnings = () => page.document.querySelectorAll('#reports-report-content .reports-note--warning').length;
  comparison = { source_status: 'ready' };
  await open(MARCH);
  await change('report-compare-mode', 'year');
  assert.equal(warnings(), 0);

  comparison = {
    source_status: 'ready',
    uneven_branches: [{ company_id: 1, title: '<img src=x>', data_from: '2025-06-01', data_to: null }],
  };
  await change('report-end', '2026-03-30');
  await until(() => warnings() === 1, 'the warning about the branch');
  assert.equal(Boolean(page.document.querySelector('#reports-report-content img')), false, 'the title is not markup');
});
