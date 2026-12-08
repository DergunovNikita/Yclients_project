import test from 'node:test';
import assert from 'node:assert/strict';

import { stubLocaleStorage } from './stub-canvas.mjs';

stubLocaleStorage();

const { rankingRowsForMetric, tableHasRows, tableShading } = await import('../src/reports/ranking.js');
const { renderReportData } = await import('../src/reports/renderers/generic.js');

const hour = { key: 'hour', label: 'Час', format: 'text' };
const mon = { key: 'mon', label: 'Пн', format: 'number' };
const tue = { key: 'tue', label: 'Вт', format: 'number' };
const total = { key: 'total', label: 'Итого', format: 'number' };
const heatTable = { heatmap_columns: ['mon', 'tue'] };

test('heat level is the value over the largest heat cell; nulls, zeros and negatives get none', () => {
  const rows = [
    { hour: '10', mon: 5, tue: 10, total: 500 },
    { hour: '11', mon: 0, tue: null, total: 1 },
    { hour: '12', mon: -3, tue: '2.5', total: 2 },
  ];
  const shade = tableShading(heatTable, rows, [hour, mon, tue, total]);
  assert.deepEqual(shade(0, 'mon'), { heat: 0.5 });
  assert.deepEqual(shade(0, 'tue'), { heat: 1 });
  assert.deepEqual(shade(1, 'mon'), {});
  assert.deepEqual(shade(1, 'tue'), {});
  assert.deepEqual(shade(2, 'mon'), {});
  assert.deepEqual(shade(2, 'tue'), { heat: 0.25 });
  assert.deepEqual(shade(0, 'total'), {}, 'columns outside heatmap_columns are not shaded');
  assert.deepEqual(shade(0, 'hour'), {});
});

test('a table without any positive heat value is not shaded, and hidden or first columns are ignored', () => {
  const zeros = [{ hour: '10', mon: 0, tue: 0 }];
  assert.deepEqual(tableShading(heatTable, zeros, [hour, mon, tue])(0, 'mon'), {});
  const rows = [{ hour: '10', mon: 4, tue: 8 }];
  // tue is not rendered (money hidden): the maximum is taken over the rendered heat columns only
  const shade = tableShading(heatTable, rows, [hour, mon]);
  assert.deepEqual(shade(0, 'mon'), { heat: 1 });
  assert.deepEqual(shade(0, 'tue'), {});
  // the first column is the sticky one and is never shaded
  assert.deepEqual(tableShading({ heatmap_columns: ['mon'] }, rows, [mon, tue])(0, 'mon'), {});
});

test('data bars follow the selected ranking metric and its largest displayed value', () => {
  const qty = { key: 'qty', label: 'Шт', format: 'number' };
  const sum = { key: 'sum', label: 'Сумма', format: 'money' };
  const staff = { key: 'staff', label: 'Сотрудник', format: 'text' };
  const table = { ranking: { default_metric: 'qty' } };
  const rows = [{ staff: 'A', qty: 4, sum: 100 }, { staff: 'B', qty: 1, sum: 400 }, { staff: 'C', qty: 0, sum: null }];
  const byQty = tableShading(table, rows, [staff, qty, sum], 'qty');
  assert.deepEqual(byQty(0, 'qty'), { bar: 1 });
  assert.deepEqual(byQty(1, 'qty'), { bar: 0.25 });
  assert.deepEqual(byQty(2, 'qty'), {});
  assert.deepEqual(byQty(0, 'sum'), {});
  const bySum = tableShading(table, rows, [staff, qty, sum], 'sum');
  assert.deepEqual(bySum(1, 'sum'), { bar: 1 });
  assert.deepEqual(bySum(0, 'sum'), { bar: 0.25 });
  // a metric that is not a rendered column (hidden money) draws nothing; a plain table never draws bars
  assert.deepEqual(tableShading(table, rows, [staff, qty], 'sum')(1, 'sum'), {});
  assert.deepEqual(tableShading({}, rows, [staff, qty, sum], 'qty')(0, 'qty'), {});
});

test('the renderer puts the level on heat cells and on the bar column, not on others', () => {
  const container = { innerHTML: '', querySelectorAll: () => [], querySelector: () => null };
  renderReportData(container, {
    period: { start: '2026-08-01', end: '2026-08-31' },
    cards: [],
    charts: [],
    tables: [{
      id: 'weekday_hour',
      columns: [hour, mon, total],
      heatmap_columns: ['mon'],
      rows: [{ hour: '10', mon: 3, total: 3 }, { hour: '11', mon: 6, total: 6 }],
    }],
  }, { clear() {}, render() {} });
  assert.match(container.innerHTML, /class="number reports-heat" style="--heat-level:0.5"/);
  assert.match(container.innerHTML, /class="number reports-heat" style="--heat-level:1"/);
  assert.equal((container.innerHTML.match(/reports-heat/g) || []).length, 2);
});

test('ranking variants switch locally through rows_by_metric', () => {
  const table = {
    rows: [{ staff: 'Default' }],
    ranking: {
      default_metric: 'pct',
      rows_by_metric: {
        qty: [{ staff: 'Quantity' }],
        pct: [{ staff: 'Percent' }],
      },
    },
  };

  assert.deepEqual(rankingRowsForMetric(table, 'qty'), [{ staff: 'Quantity' }]);
  assert.deepEqual(rankingRowsForMetric(table, 'pct'), [{ staff: 'Percent' }]);
  assert.deepEqual(rankingRowsForMetric(table, 'missing'), []);
});

test('tableHasRows detects data across plain rows and ranking metrics', () => {
  assert.equal(tableHasRows({ rows: [{ staff: 'A' }] }), true);
  assert.equal(tableHasRows({ rows: [] }), false);
  assert.equal(tableHasRows({ rows: [], ranking: { rows_by_metric: { qty: [], pct: [] } } }), false);
  assert.equal(tableHasRows({ rows: [], ranking: { rows_by_metric: { qty: [], pct: [{ staff: 'A' }] } } }), true);
  assert.equal(tableHasRows({}), false);
});
