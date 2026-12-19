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

const trFired = (key) => ({ ...translate_keys, 'dash.staffFired': 'уволен(а)' })[key];
const adminLevel = { key: 'администратор', title: 'Администратор', kind: 'administrator' };
const premiumLevel = { key: 'премиумбарбер', title: 'ПРЕМИУМ-барбер' };

const OPTION_CASES = [
  ['role is shown, bare name kept for titles',
    { name: 'Admin A', category: 'administrator' }, {},
    { name: 'Admin A', text: 'Admin A — администратор' }],
  ['mixed role',
    { name: 'Barber B', category: 'mixed' }, {},
    { name: 'Barber B', text: 'Barber B — барбер/админ' }],
  ['administrator position reads as the role word',
    { name: 'Виктория', category: 'administrator', level: adminLevel }, {},
    { name: 'Виктория', text: 'Виктория — администратор' }],
  ['administrator position of a mixed person',
    { name: 'Ян', category: 'mixed', level: adminLevel }, {},
    { name: 'Ян', text: 'Ян — барбер/админ' }],
  ['branch suffix follows the label and stays in the title name',
    { name: 'Barber B', category: 'barber' }, { branchTitle: 'Branch A' },
    { name: 'Barber B · Branch A', text: 'Barber B — барбер · Branch A' }],
  ['barber level replaces the generic role word',
    { name: 'Barber A', category: 'barber', level: premiumLevel }, { branchTitle: 'Branch A' },
    { name: 'Barber A · Branch A', text: 'Barber A — ПРЕМИУМ-барбер · Branch A' }],
  ['mixed person with a barber level',
    { name: 'Barber A', category: 'mixed', level: premiumLevel }, { branchTitle: 'Branch A' },
    { name: 'Barber A · Branch A', text: 'Barber A — ПРЕМИУМ-барбер / администратор · Branch A' }],
  ['no level falls back to the role word',
    { name: 'Barber A', category: 'barber', level: null }, {},
    { name: 'Barber A', text: 'Barber A — барбер' }],
  ['row without a category (portal owner) is shown as before',
    { name: 'Owner A', category: null }, { branchTitle: 'Branch A' },
    { name: 'Owner A · Branch A', text: 'Owner A · Branch A' }],
  ['dismissed person is marked, bare name kept',
    { name: 'Виктория', category: 'administrator', is_active: false }, { translate: trFired },
    { name: 'Виктория', text: 'Виктория — администратор · уволен(а)' }],
  ['dismissed person with a branch: the mark follows the whole label',
    { name: 'Виктория', category: 'administrator', is_active: false }, { branchTitle: 'Премиум', translate: trFired },
    { name: 'Виктория · Премиум', text: 'Виктория — администратор · Премиум · уволен(а)' }],
  ['dismissed person without a role',
    { name: 'Анна', category: null, is_active: false }, { translate: trFired },
    { name: 'Анна', text: 'Анна · уволен(а)' }],
  ['a list without the flag reads as before',
    { name: 'Эльмира', category: 'administrator' }, { translate: trFired },
    { name: 'Эльмира', text: 'Эльмира — администратор' }],
  ['a working person is not marked',
    { name: 'Эльмира', category: 'administrator', is_active: true }, { translate: trFired },
    { name: 'Эльмира', text: 'Эльмира — администратор' }],
];

for (const [label, person, options, expected] of OPTION_CASES) {
  test(`staffOption: ${label}`, () => {
    assert.deepEqual(staffOption(person, { translate, ...options }), expected);
  });
}

test('a missing category has no role label', () => {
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

test('the staff selector names the branch only when the list spans several', () => {
  const tr = (key, params) => (params ? `${key}:${params.id}` : translate(key));
  const people = [
    { id: 4, name: 'Barber B', category: 'barber', company_id: 7, company_title: 'Branch A' },
    { id: 5, name: 'Admin A', category: 'administrator', company_id: 8, company_title: '' },
  ];

  const several = staffFilterOptions(people, { singleBranch: false, translate: tr });
  const single = staffFilterOptions(people, { singleBranch: true, translate: tr });

  assert.deepEqual(several.map((option) => option.value), [4, 5]);
  assert.equal(several[0].text, 'Barber B — барбер · Branch A');
  assert.equal(single[0].text, 'Barber B — барбер');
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

  assert.equal(option.text, 'Admin A — администратор · dash.branchFallbackWithId:8');
  assert.ok(!option.text.endsWith(' · 8'));
});

test('an empty staff list gives no options', () => {
  assert.deepEqual(staffFilterOptions(undefined, { singleBranch: false, translate }), []);
});
