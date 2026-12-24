// The «fact only» picture of Plan/fact is made from the markup planFactHtml.js really writes: keepFactRows picks rows and
// cells by attributes set in the other file. A rename in one of them would send the plan out as the fact.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

import { closePage, createPage } from './helpers/dom-env.mjs';

let window;
let html;
let keepFactRows;

before(async () => {
  window = createPage();
  html = await import('../src/planFactHtml.js');
  ({ keepFactRows } = await import('../src/planSnapshot.js'));
});

after(() => closePage(window));

const METRICS = [
  { code: 'clients', label: 'Clients', format: 'number' },
  { code: 'opz_qty', label: 'OPZ', format: 'number' },
];
// Every number is unique, so any of them found in the picture names the cell it came from.
const cell = (code, plan, fact, remaining, completion, scope) => ({
  code, plan, fact, remaining, completion_pct: completion, status: 'ok', calculation_scope: scope,
});

function picture(markup) {
  const root = window.document.createElement('div');
  root.innerHTML = markup;
  const all = numbersOf(root);
  keepFactRows(root);
  return { root, all, kept: numbersOf(root) };
}

const numbersOf = (root) => [...root.querySelectorAll('td.number')].map((td) => Number.parseInt(td.textContent.trim(), 10));

test('the table of the network keeps the facts, each on the row of its own branch, and nothing of the plan', () => {
  const groups = [
    { title: 'Alpha', metrics: [cell('clients', 111, 112, 113, 14), cell('opz_qty', 121, 122, 123, 24)] },
    { title: 'Beta', metrics: [cell('clients', 211, 212, 213, 34), cell('opz_qty', 221, 222, 223, 44)] },
  ];
  const { root, all, kept } = picture(html.renderPlanTable(groups, METRICS));

  assert.equal(all.length, 16, 'the full table carries plan, fact, remaining and completion');
  assert.deepEqual(kept, [112, 122, 212, 222]);
  const rows = [...root.querySelectorAll('tbody tr')].map((row) => ({
    name: row.querySelector('th')?.textContent.trim(),
    values: numbersOf(row),
  }));
  assert.deepEqual(rows, [{ name: 'Alpha', values: [112, 122] }, { name: 'Beta', values: [212, 222] }]);
});

test('the table of one employee keeps the fact column only, in both kinds of records, and drops the plan heading', () => {
  const staffPlan = {
    title: 'Ann',
    metrics: [
      { label: 'Clients', format: 'number', ...cell('clients', 311, 312, 313, 54, 'personal') },
      { label: 'OPZ', format: 'number', ...cell('opz_qty', 321, 322, 323, 64, 'administrator_records') },
    ],
  };
  const markup = html.renderSelectedStaffPlanTable(staffPlan);
  const full = window.document.createElement('div');
  full.innerHTML = markup;
  const headings = (root) => [...root.querySelectorAll('h3')].map((heading) => heading.textContent);
  const { root, all, kept } = picture(markup);

  assert.deepEqual(all, [311, 312, 54, 321, 322, 64]);
  assert.deepEqual(kept, [312, 322]);
  assert.deepEqual([...root.querySelectorAll('tbody tr')].map((row) => row.cells.length), [2, 2]);
  assert.deepEqual([...root.querySelectorAll('thead tr')].map((row) => row.cells.length), [2, 2]);
  headings(root).forEach((heading, index) => {
    assert.ok(heading.includes('Ann'));
    assert.notEqual(heading, headings(full)[index], 'the heading must not promise the plan');
  });
});
