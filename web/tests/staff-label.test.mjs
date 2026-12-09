import assert from 'node:assert/strict';
import test from 'node:test';

import {
  administratorsOnly, branchRowTitle, staffFilterOptions, staffOption, staffRoleLabel,
} from '../src/staffLabel.js';

const translate_keys = {
  'dash.staffRoleAdministrator': 'администратор',
  'dash.staffRoleBarber': 'барбер',
  'dash.staffRoleMixed': 'барбер/админ',
};
const translate = (key) => translate_keys[key];

test('a labelled row shows the role and keeps the bare name for titles', () => {
  assert.deepEqual(
    staffOption({ name: 'Admin A', category: 'administrator' }, { translate }),
    { name: 'Admin A', text: 'Admin A — администратор' },
  );
  assert.equal(staffOption({ name: 'Barber B', category: 'mixed' }, { translate }).text, 'Barber B — барбер/админ');
});

test('the administrator position reads as the role word, not as a level named after the post', () => {
  const level = { key: 'администратор', title: 'Администратор', kind: 'administrator' };
  assert.equal(staffOption({ name: 'Виктория', category: 'administrator', level }, { translate }).text, 'Виктория — администратор');
  assert.equal(staffOption({ name: 'Ян', category: 'mixed', level }, { translate }).text, 'Ян — барбер/админ');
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

test('the staff selector names the branch only when the list spans several', () => {
  const tr = (key, params) => (params ? `${key}:${params.id}` : translate(key));
  const people = [
    { id: 4, name: 'Barber B', category: 'barber', company_id: 7, company_title: 'Branch A' },
    { id: 5, name: 'Admin A', category: 'administrator', company_id: 8, company_title: '' },
  ];

  const several = staffFilterOptions(people, { singleBranch: false, translate: tr });
  const single = staffFilterOptions(people, { singleBranch: true, translate: tr });

  assert.deepEqual(several.map((option) => option.value), [4, 5]);
  assert.equal(several[0].text, staffOption(people[0], { branchTitle: 'Branch A', translate: tr }).text);
  assert.notEqual(single[0].text, several[0].text);
  assert.equal(single[0].text, staffOption(people[0], { translate: tr }).text);
  // The bare name is what the section titles read: with the branch only when the list spans several.
  assert.equal(single[0].name, 'Barber B');
  assert.equal(several[0].name, 'Barber B · Branch A');
});

test('a branch without a title is named the same way in every staff selector', () => {
  const tr = (key, params) => (params ? `${key}:${params.id}` : translate(key));
  const [option] = staffFilterOptions(
    [{ id: 5, name: 'Admin A', category: 'administrator', company_id: 8, company_title: '' }],
    { singleBranch: false, translate: tr },
  );

  assert.equal(option.text, staffOption(
    { name: 'Admin A', category: 'administrator' },
    { branchTitle: branchRowTitle({ company_title: '', company_id: 8 }, tr), translate: tr },
  ).text);
  assert.ok(!option.text.endsWith(' · 8'));
});

test('an empty staff list gives no options', () => {
  assert.deepEqual(staffFilterOptions(undefined, { singleBranch: false, translate }), []);
});
