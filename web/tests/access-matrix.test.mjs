import assert from 'node:assert/strict';
import test from 'node:test';

import {
  accessCell,
  accessRequestBody,
  buildAccessMatrix,
  changedAccess,
  createAccessState,
  setAccessValue,
} from '../src/accessMatrix.js';

const RESPONSE = {
  money_metrics: [{ code: 'revenue', label: 'Revenue' }, { code: 'avg_check', label: 'Avg' }],
  roles: { branch_admin: ['revenue'], manager: [] },
  capability_sections: [{ code: 'reports', label: 'Reports' }, { code: 'editors', label: 'Editors' }],
  capabilities: [
    { code: 'reports.finance', label: 'Finance', section: 'reports', roles: ['branch_admin', 'manager'], requires: [], requires_money: [] },
    { code: 'plan.settings', label: 'Plan', section: 'editors', roles: ['branch_admin', 'manager'], requires: [], requires_money: ['revenue'] },
    { code: 'services.manage', label: 'Services', section: 'editors', roles: ['branch_admin', 'manager'], requires: [], requires_money: [] },
    { code: 'kpi_groups.manage', label: 'KPI', section: 'editors', roles: ['branch_admin'], requires: ['services.manage'], requires_money: [] },
  ],
  role_capabilities: {
    branch_admin: { 'reports.finance': true, 'plan.settings': true, 'services.manage': true, 'kpi_groups.manage': true },
    manager: { 'reports.finance': false, 'plan.settings': true, 'services.manage': false },
  },
};

function setup(data = RESPONSE) {
  const matrix = buildAccessMatrix(data);
  const row = (code) => matrix.rows.find((item) => item.code === code);
  return { matrix, row, loaded: createAccessState(data, matrix) };
}

test('sections come money first, then the server order, and every capability of the response is a row', () => {
  const { matrix } = setup();
  assert.deepEqual(matrix.sections.map((section) => section.code), ['money', 'reports', 'editors']);
  assert.equal(matrix.rows.length, 6);
});

test('a capability of a section the response did not declare is not dropped', () => {
  const data = { ...RESPONSE, capabilities: [{ ...RESPONSE.capabilities[0], section: 'extra' }] };
  assert.deepEqual(buildAccessMatrix(data).sections.map((section) => section.code), ['money', 'extra']);
});

test('a role outside the capability roles gets a not-available cell, not a checkbox', () => {
  const { matrix, row, loaded } = setup();
  assert.equal(accessCell(matrix, loaded, 'manager', row('kpi_groups.manage')).available, false);
  assert.equal(accessCell(matrix, loaded, 'branch_admin', row('kpi_groups.manage')).available, true);
  assert.equal('kpi_groups.manage' in loaded.manager.caps, false);
});

test('a dependent box is off and disabled while its prerequisite is unticked, and comes back with it', () => {
  const { matrix, row, loaded } = setup();
  let state = setAccessValue(loaded, 'branch_admin', row('services.manage'), false);
  const kpi = accessCell(matrix, state, 'branch_admin', row('kpi_groups.manage'));
  assert.deepEqual([kpi.checked, kpi.disabled, kpi.missing.map((item) => item.code)], [false, true, ['services.manage']]);
  state = setAccessValue(state, 'branch_admin', row('services.manage'), true);
  assert.deepEqual(
    [accessCell(matrix, state, 'branch_admin', row('kpi_groups.manage')).checked,
      accessCell(matrix, state, 'branch_admin', row('kpi_groups.manage')).disabled],
    [true, false],
  );
});

test('a capability that needs a money metric follows that metric, and the chain carries through', () => {
  const { matrix, row, loaded } = setup();
  const off = setAccessValue(loaded, 'branch_admin', row('revenue'), false);
  const plan = accessCell(matrix, off, 'branch_admin', row('plan.settings'));
  assert.deepEqual([plan.checked, plan.disabled, plan.missing.map((item) => item.kind)], [false, true, ['money']]);
  // the manager never had revenue, so plan settings stay shut for them although stored as ticked
  assert.equal(accessCell(matrix, loaded, 'manager', row('plan.settings')).checked, false);
});

test('the remembered value of a shut dependent is what Save sends', () => {
  const { matrix, row, loaded } = setup();
  const state = setAccessValue(loaded, 'branch_admin', row('services.manage'), false);
  const body = accessRequestBody(matrix, loaded, state, 'branch_admin');
  assert.equal(body.capabilities['kpi_groups.manage'], true);
  assert.equal(body.capabilities['services.manage'], false);
  assert.deepEqual(body.visible_codes, ['revenue']);
});

test('nothing changed means no PUT; either money or a capability change reports only that role, in role order', () => {
  const { matrix, row, loaded } = setup();
  assert.deepEqual(changedAccess(matrix, loaded, loaded), []);
  const money = setAccessValue(loaded, 'manager', row('avg_check'), true);
  assert.deepEqual(changedAccess(matrix, loaded, money).map((body) => body.role), ['manager']);
  const cap = setAccessValue(money, 'branch_admin', row('reports.finance'), false);
  assert.deepEqual(changedAccess(matrix, loaded, cap).map((body) => body.role), ['branch_admin', 'manager']);
  // ticking back to the loaded value is not a change
  assert.deepEqual(changedAccess(matrix, loaded, setAccessValue(cap, 'branch_admin', row('reports.finance'), true))
    .map((body) => body.role), ['manager']);
});

test('an older server without capabilities: money only, and the PUT body has no capabilities key', () => {
  const data = { money_metrics: RESPONSE.money_metrics, roles: RESPONSE.roles };
  const { matrix, row, loaded } = setup(data);
  assert.deepEqual(matrix.sections.map((section) => section.code), ['money']);
  const state = setAccessValue(loaded, 'manager', row('revenue'), true);
  assert.deepEqual(changedAccess(matrix, loaded, state), [{ role: 'manager', visible_codes: ['revenue'] }]);
});

test('a money-only edit sends no capabilities, so the stored switches are left alone', () => {
  const { matrix, row, loaded } = setup();
  const state = setAccessValue(loaded, 'branch_admin', row('avg_check'), true);
  const [body] = changedAccess(matrix, loaded, state);
  assert.deepEqual(body, { role: 'branch_admin', visible_codes: ['revenue', 'avg_check'] });
  assert.equal('capabilities' in body, false);
});

test('a capability edit sends the whole configurable map of that role', () => {
  const { matrix, row, loaded } = setup();
  const state = setAccessValue(loaded, 'manager', row('reports.finance'), true);
  const [body] = changedAccess(matrix, loaded, state);
  assert.deepEqual(body.capabilities, { 'reports.finance': true, 'plan.settings': true, 'services.manage': false });
});

test('a role the server sent no switches for has no capability cells and never sends capabilities', () => {
  const data = { ...RESPONSE, roles: { ...RESPONSE.roles, barber: [] } };
  const { matrix, row, loaded } = setup(data);
  assert.equal(accessCell(matrix, loaded, 'barber', row('reports.finance')).available, false);
  assert.equal(accessCell(matrix, loaded, 'barber', row('revenue')).available, true);
  assert.deepEqual(loaded.barber.caps, {});
  const state = setAccessValue(loaded, 'barber', row('revenue'), true);
  assert.deepEqual(changedAccess(matrix, loaded, state), [{ role: 'barber', visible_codes: ['revenue'] }]);
});
