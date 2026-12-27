// Sorting and search of report tables over a real DOM: what the reader sees after clicks and typing.
import assert from 'node:assert/strict';
import test, { after, before, beforeEach } from 'node:test';

import { closePage, createPage, typeInto } from './helpers/dom-env.mjs';

let window;
let renderReportData;
let openTableSnapshot;

before(async () => {
  window = createPage();
  ({ renderReportData } = await import('../src/reports/renderers/generic.js'));
  ({ openTableSnapshot } = await import('../src/tableSnapshot.js'));
});

beforeEach(() => window.localStorage.clear());
after(() => closePage(window));

const text = (key) => ({ key, label: key, format: 'text' });
const number = (key) => ({ key, label: key, format: 'number' });

function render(table, comparisonTable) {
  const container = window.document.createElement('div');
  const comparison = comparisonTable ? { tables: [comparisonTable] } : undefined;
  renderReportData(container, { report_id: 'r', tables: [table], comparison }, { clear() {}, render() {} });
  return container;
}

const click = (container, key) => container.querySelector(`th[data-sort="${key}"] button`).click();
const column = (container, index) => Array.from(container.querySelectorAll('tbody tr'),
  (tr) => tr.children[index].textContent.trim().split(/\s+/)[0]);
const deltas = (container) => Array.from(container.querySelectorAll('tbody tr'), (tr) => [
  tr.children[0].textContent.trim(), tr.querySelector('.reports-cell-delta')?.textContent.trim(),
]);

const named = {
  id: 't', row_key: 'name', columns: [text('name'), number('qty')],
  rows: [{ name: 'b', qty: 20 }, { name: 'd', qty: null }, { name: 'a', qty: 300 }, { name: 'c', qty: 100 }],
};

test('after sorting, a delta is still the delta of its own row, in a table matched by key', () => {
  const previous = { id: 't', rows: [{ name: 'a', qty: 100 }, { name: 'b', qty: 40 }, { name: 'c', qty: 100 }] };
  const page = render(named, previous);
  const expected = new Map(deltas(page));
  click(page, 'qty');
  assert.deepEqual(column(page, 0), ['a', 'c', 'b', 'd']);
  assert.deepEqual(new Map(deltas(page)), expected);
});

const months = {
  id: 'm', row_key: 'month', x_kind: 'time', columns: [text('month'), number('qty')],
  rows: [{ month: 'Июнь', qty: 10 }, { month: 'Июль', qty: 30 }, { month: 'Август', qty: 20 }],
};

test('a period table keeps pairs made by position after sorting, and its period column sorts chronologically', () => {
  const previous = { id: 'm', rows: [{ month: 'x', qty: 5 }, { month: 'y', qty: 60 }, { month: 'z', qty: 20 }] };
  const page = render(months, previous);
  const expected = new Map(deltas(page));
  click(page, 'qty');
  assert.deepEqual(column(page, 0), ['Июль', 'Август', 'Июнь']);
  assert.deepEqual(new Map(deltas(page)), expected);
  click(page, 'month');
  assert.deepEqual(column(page, 0), ['Июнь', 'Июль', 'Август']);
  click(page, 'month');
  assert.deepEqual(column(page, 0), ['Август', 'Июль', 'Июнь']);
});

test('empty values stay last both ways, and the third click restores the server order and forgets the choice', () => {
  const page = render(named);
  const stored = () => window.localStorage.getItem('portal-table-sort/v1/reports/r/t');
  click(page, 'qty');
  assert.deepEqual(column(page, 0), ['a', 'c', 'b', 'd']);
  // A remembered choice applies to the next load of the report.
  assert.deepEqual(column(render(named), 0), ['a', 'c', 'b', 'd']);
  click(page, 'qty');
  assert.deepEqual(column(page, 0), ['b', 'c', 'a', 'd']);
  click(page, 'qty');
  assert.deepEqual(column(page, 0), ['b', 'd', 'a', 'c']);
  assert.equal(stored(), null);
  click(page, 'name');
  assert.deepEqual(column(page, 0), ['a', 'b', 'c', 'd']);
});

const PEOPLE = ['Пётр', 'Анна', 'Семён', 'Олег', 'Инна', 'Юлия', 'Марк', 'Яна']
  .map((name, index) => ({ name, qty: index + 1 }));
const count = (page) => page.querySelector('[data-ranking-count]').textContent;
const hidden = (page, selector) => page.querySelector(selector).hidden;
const search = (page, value) => typeInto(window, page.querySelector('[data-report-search]'), value);

test('search narrows the rows and the counter, hides an empty table with its snapshot, and works with the sort', () => {
  const page = render({ id: 's', columns: [text('name'), number('qty')], rows: PEOPLE });
  const total = count(page);
  search(page, '  ПЕТР ');
  assert.deepEqual(column(page, 0), ['Пётр']);
  assert.equal(count(page) === total, false);
  search(page, 'н');
  click(page, 'qty');
  assert.deepEqual(column(page, 0), ['Яна', 'Инна', 'Семён', 'Анна']);
  search(page, 'zzz');
  assert.deepEqual(
    [hidden(page, '.reports-table-scroll'), hidden(page, '[data-report-snapshot]'), hidden(page, '[data-search-empty]')],
    [true, true, false],
  );
  search(page, '');
  assert.equal(count(page), total);
  assert.equal(column(page, 0).length, PEOPLE.length);
  assert.equal(hidden(page, '[data-search-empty]'), true);
});

test('a redraw of the same report keeps the typed search and the focus; another report starts with an empty field', () => {
  const table = { id: 's', columns: [text('name'), number('qty')], rows: PEOPLE };
  const draw = (page, reportId) => renderReportData(
    page, { report_id: reportId, tables: [table] }, { clear() {}, render() {} },
  );
  const page = render(table);
  window.document.body.append(page);
  const field = () => page.querySelector('[data-report-search]');
  field().focus();
  search(page, 'петр');

  // A fresh answer replaces the cached copy while the reader is typing. Focusing the new field must not scroll the
  // page back to it from the rows the reader is looking at.
  const proto = window.HTMLElement.prototype;
  const { focus } = proto;
  const focusOptions = [];
  proto.focus = function spy(options) {
    focusOptions.push(options?.preventScroll === true);
    focus.call(this, options);
  };
  draw(page, 'r');
  proto.focus = focus;
  assert.deepEqual(focusOptions, [true]);
  assert.equal(field().value, 'петр');
  assert.deepEqual(column(page, 0), ['Пётр']);
  assert.equal(field() === window.document.activeElement, true);

  draw(page, 'another');
  assert.equal(field().value, '');
  assert.equal(column(page, 0).length, PEOPLE.length);
  page.remove();
});

test('switching the ranking metric keeps the search applied', () => {
  const page = render({
    id: 'k', columns: [text('name'), number('qty')], rows: PEOPLE,
    ranking: {
      default_metric: 'qty',
      options: [{ key: 'qty', label: 'qty' }, { key: 'sum', label: 'sum' }],
      rows_by_metric: { qty: PEOPLE, sum: [...PEOPLE].reverse() },
    },
  });
  search(page, 'нн');
  const select = page.querySelector('[data-ranking-table]');
  select.value = 'sum';
  select.dispatchEvent(new window.Event('change', { bubbles: true }));
  assert.deepEqual(column(page, 0), ['Инна', 'Анна']);
});

test('a snapshot of a sortable table keeps the header texts and the rows as shown', async () => {
  const page = render(named);
  click(page, 'qty');
  const scroll = page.querySelector('.reports-table-scroll');
  Object.defineProperty(scroll, 'clientWidth', { value: 300 });
  let headers;
  let names;
  await openTableSnapshot({
    nodes: [scroll],
    title: 'x',
    prepare: (clone) => {
      headers = Array.from(clone.querySelectorAll('th'), (th) => th.textContent.trim());
      names = column(clone, 0);
    },
  });
  assert.deepEqual(headers, ['name', 'qty']);
  assert.deepEqual(names, ['a', 'c', 'b', 'd']);
});

test('a caption the server sends with a chart is printed as text under its title; a chart without one gets none', () => {
  const container = window.document.createElement('div');
  const chart = (id, note) => ({ id, title: id, type: 'bar', labels: ['a'], datasets: [], note });
  const caption = 'Неполный год: <b>2026</b> — по 24.12';
  renderReportData(container, { report_id: 'r', charts: [chart('with', caption), chart('without')] }, { clear() {}, render() {} });
  const captions = Array.from(container.querySelectorAll('.reports-chart-grid section'),
    (panel) => Array.from(panel.querySelectorAll('.reports-chart-note'), (note) => note.textContent));
  assert.deepEqual(captions, [[caption], []]);
});

test('a time table and a time chart name their buckets by the page bucket size, and a chart gets the dates it is compared with', () => {
  const container = window.document.createElement('div');
  const drawn = [];
  const manager = { clear() {}, render: (canvas, spec, comparisonChart, comparisonName) => drawn.push({ spec, comparisonName }) };
  const keys = ['2026-08-01', '2026-09-01'];
  const rows = keys.map((month, index) => ({ month, qty: index }));
  const timeChart = { id: 'by_month', type: 'line', x_kind: 'time', labels: keys, datasets: [] };
  const namedChart = { id: 'by_name', type: 'bar', labels: ['2026-08-01'], datasets: [] };
  const report = (granularity, comparison) => ({
    report_id: 'r',
    period: { start: '2026-08-01', end: '2026-09-30', granularity },
    comparison,
    charts: [timeChart, namedChart],
    tables: [{ ...months, rows }, { ...named, id: 'names', rows: [{ name: '2026-08-01', qty: 1 }] }],
  });
  const firstColumn = (id) => Array.from(container.querySelectorAll(`[data-report-table="${id}"] tbody tr`),
    (tr) => tr.children[0].textContent.trim());

  renderReportData(container, report('day'), manager);
  const asDays = firstColumn('m');
  const dayAxis = drawn[0].spec.labels;
  assert.deepEqual(drawn.map((call) => call.comparisonName), ['', '']);

  drawn.length = 0;
  const comparison = { period: { start: '2026-06-01', end: '2026-07-31' } };
  renderReportData(container, report('month', comparison), manager);
  const asMonths = firstColumn('m');
  assert.equal(asMonths.length, 2);
  asMonths.forEach((label, index) => assert.notEqual(label, asDays[index]));
  drawn[0].spec.labels.forEach((label, index) => assert.notEqual(label, dayAxis[index]));
  // A text that only looks like a bucket key is somebody's name: a table and a chart that are not about time keep it.
  assert.deepEqual(firstColumn('names'), ['2026-08-01']);
  assert.deepEqual(drawn[1].spec.labels, ['2026-08-01']);
  const [name, other] = drawn.map((call) => call.comparisonName);
  assert.equal(name, other);
  assert.match(name, /2026/);
});

test('a time chart whose window reaches today is captioned and told which buckets are open; a finished window gets neither', () => {
  const container = window.document.createElement('div');
  const drawn = [];
  const manager = { clear() {}, render: (canvas, spec) => drawn.push(spec) };
  const keys = ['2026-12-24', '2026-12-25', '2026-12-26', '2026-12-27'];
  const serverNote = 'Подпись сервера.';
  const report = (today) => ({
    report_id: 'r',
    period: { start: keys[0], end: keys.at(-1), granularity: 'day', today },
    charts: [
      { id: 'by_day', type: 'line', x_kind: 'time', labels: keys, datasets: [], note: serverNote },
      { id: 'by_name', type: 'bar', labels: keys, datasets: [] },
    ],
  });
  const captions = () => Array.from(container.querySelectorAll('.reports-chart-grid section'),
    (panel) => panel.querySelector('.reports-chart-note')?.textContent || '');

  renderReportData(container, report('2026-12-26'), manager);
  const [running, named] = captions();
  assert.deepEqual(drawn.map((spec) => spec.open), [{ running: 2, futureFrom: 3 }, undefined]);
  // The server's own caption stays, the page adds to it; a chart that is not about time gets nothing.
  assert.equal(running.startsWith(serverNote), true);
  assert.notEqual(running, serverNote);
  assert.equal(named, '');

  drawn.length = 0;
  renderReportData(container, report('2026-12-30'), manager);
  assert.deepEqual(drawn.map((spec) => spec.open), [null, undefined]);
  assert.deepEqual(captions(), [serverNote, '']);
});
