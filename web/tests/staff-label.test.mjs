import assert from 'node:assert/strict';
import test from 'node:test';

import { administratorsOnly, branchRowTitle, staffOption, staffRoleLabel } from '../src/staffLabel.js';

const translate_keys = {
  'dash.staffRoleAdministrator': 'администратор',
  'dash.staffRoleBarber': 'барбер',
  'dash.staffRoleMixed': 'барбер/админ',
};
const translate = (key) => translate_keys[key];

test('a labelled row shows the role and keeps the bare name for titles', () => {
  assert.deepEqual(
    staffOption({ name: 'Эльмира', category: 'administrator' }, { translate }),
    { name: 'Эльмира', text: 'Эльмира — администратор' },
  );
  assert.equal(staffOption({ name: 'Ян', category: 'mixed' }, { translate }).text, 'Ян — барбер/админ');
});

test('the administrator position reads as the role word, not as a level named after the post', () => {
  const level = { key: 'администратор', title: 'Администратор', kind: 'administrator' };
  assert.equal(staffOption({ name: 'Виктория', category: 'administrator', level }, { translate }).text, 'Виктория — администратор');
  assert.equal(staffOption({ name: 'Ян', category: 'mixed', level }, { translate }).text, 'Ян — барбер/админ');
});

test('the branch suffix follows the label and stays in the title name', () => {
  assert.deepEqual(
    staffOption({ name: 'Ян', category: 'barber' }, { branchTitle: 'Арбат', translate }),
    { name: 'Ян · Арбат', text: 'Ян — барбер · Арбат' },
  );
});

test('a barber level replaces the generic role word', () => {
  const level = { key: 'премиумбарбер', title: 'ПРЕМИУМ-барбер' };
  assert.deepEqual(
    staffOption({ name: 'Рауф', category: 'barber', level }, { branchTitle: 'Арбат', translate }),
    { name: 'Рауф · Арбат', text: 'Рауф — ПРЕМИУМ-барбер · Арбат' },
  );
  assert.equal(
    staffOption({ name: 'Рауф', category: 'mixed', level }, { branchTitle: 'Арбат', translate }).text,
    'Рауф — ПРЕМИУМ-барбер / администратор · Арбат',
  );
  assert.equal(
    staffOption({ name: 'Рауф', category: 'barber', level: null }, { translate }).text,
    'Рауф — барбер',
  );
});

test('a row without a category (portal owner) is shown as before', () => {
  assert.deepEqual(staffOption({ name: 'Анна', category: null }, { branchTitle: 'Арбат', translate }), {
    name: 'Анна · Арбат',
    text: 'Анна · Арбат',
  });
  assert.equal(staffRoleLabel(undefined, translate), '');
});

test('a dismissed person is marked in the option text and keeps the bare name for titles', () => {
  const tr = (key) => ({ ...translate_keys, 'dash.staffFired': 'уволен(а)' })[key];
  const dismissed = { name: 'Виктория', category: 'administrator', is_active: false };
  assert.deepEqual(staffOption(dismissed, { translate: tr }), {
    name: 'Виктория',
    text: 'Виктория — администратор · уволен(а)',
  });
  assert.deepEqual(staffOption(dismissed, { branchTitle: 'Премиум', translate: tr }), {
    name: 'Виктория · Премиум',
    text: 'Виктория — администратор · Премиум · уволен(а)',
  });
  // No role to show: the mark still follows the whole label.
  assert.equal(
    staffOption({ name: 'Анна', category: null, is_active: false }, { translate: tr }).text,
    'Анна · уволен(а)',
  );
  // Only an explicit `false` marks: a list without the flag, or a working person, reads as before.
  assert.equal(staffOption({ name: 'Эльмира', category: 'administrator' }, { translate: tr }).text, 'Эльмира — администратор');
  assert.equal(
    staffOption({ name: 'Эльмира', category: 'administrator', is_active: true }, { translate: tr }).text,
    'Эльмира — администратор',
  );
});

test('a branch without a title is named by its id', () => {
  const tr = (key, params) => `${key}:${params.id}`;
  assert.equal(branchRowTitle({ company_title: 'Ривьера', company_id: 7 }, tr), 'Ривьера');
  assert.equal(branchRowTitle({ company_title: '', company_id: 7 }, tr), 'dash.branchFallbackWithId:7');
});

test('the entry editors list administrators, including those who also work as barbers', () => {
  const people = [
    { id: 1, category: 'administrator' }, { id: 2, category: 'barber' }, { id: 3, category: 'mixed' },
  ];
  assert.deepEqual(administratorsOnly(people).map((person) => person.id), [1, 3]);
  assert.deepEqual(administratorsOnly(undefined), []);
});
