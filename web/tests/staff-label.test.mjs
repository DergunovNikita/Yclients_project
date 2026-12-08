import assert from 'node:assert/strict';
import test from 'node:test';

import { administratorsOnly, branchRowTitle, staffOption, staffRoleLabel } from '../src/staffLabel.js';

const translate = (key) => ({
  'dash.staffRoleAdministrator': 'администратор',
  'dash.staffRoleBarber': 'барбер',
  'dash.staffRoleMixed': 'барбер/админ',
})[key];

test('a labelled row shows the role and keeps the bare name for titles', () => {
  assert.deepEqual(
    staffOption({ name: 'Admin A', category: 'administrator' }, { translate }),
    { name: 'Admin A', text: 'Admin A — администратор' },
  );
  assert.equal(staffOption({ name: 'Barber B', category: 'mixed' }, { translate }).text, 'Barber B — барбер/админ');
});

test('the branch suffix follows the label and stays in the title name', () => {
  assert.deepEqual(
    staffOption({ name: 'Barber B', category: 'barber' }, { branchTitle: 'Branch A', translate }),
    { name: 'Barber B · Branch A', text: 'Barber B — барбер · Branch A' },
  );
});

test('a barber level replaces the generic role word', () => {
  const level = { key: 'премиумбарбер', title: 'ПРЕМИУМ-барбер' };
  assert.deepEqual(
    staffOption({ name: 'Barber A', category: 'barber', level }, { branchTitle: 'Branch A', translate }),
    { name: 'Barber A · Branch A', text: 'Barber A — ПРЕМИУМ-барбер · Branch A' },
  );
  assert.equal(
    staffOption({ name: 'Barber A', category: 'mixed', level }, { branchTitle: 'Branch A', translate }).text,
    'Barber A — ПРЕМИУМ-барбер / администратор · Branch A',
  );
  assert.equal(
    staffOption({ name: 'Barber A', category: 'barber', level: null }, { translate }).text,
    'Barber A — барбер',
  );
});

test('a row without a category (portal owner) is shown as before', () => {
  assert.deepEqual(staffOption({ name: 'Owner A', category: null }, { branchTitle: 'Branch A', translate }), {
    name: 'Owner A · Branch A',
    text: 'Owner A · Branch A',
  });
  assert.equal(staffRoleLabel(undefined, translate), '');
});

test('a branch without a title is named by its id', () => {
  const tr = (key, params) => `${key}:${params.id}`;
  assert.equal(branchRowTitle({ company_title: 'Branch B', company_id: 7 }, tr), 'Branch B');
  assert.equal(branchRowTitle({ company_title: '', company_id: 7 }, tr), 'dash.branchFallbackWithId:7');
});

test('the entry editors list administrators, including those who also work as barbers', () => {
  const people = [
    { id: 1, category: 'administrator' }, { id: 2, category: 'barber' }, { id: 3, category: 'mixed' },
  ];
  assert.deepEqual(administratorsOnly(people).map((person) => person.id), [1, 3]);
  assert.deepEqual(administratorsOnly(undefined), []);
});
