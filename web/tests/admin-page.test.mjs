import assert from 'node:assert/strict';
import test from 'node:test';

import { createModalManager, tenantRequestGuard } from '../src/adminPage.js';

function page(names) {
  const classes = new Set();
  const body = { classList: { add: (name) => classes.add(name), remove: (name) => classes.delete(name) } };
  const closed = [];
  const modals = Object.fromEntries(names.map((name) => [name, { name, hidden: true }]));
  let manager;
  const entries = names.map((name) => ({ modal: modals[name], close: () => { closed.push(name); manager.close(modals[name]); } }));
  manager = createModalManager(entries, body);
  return { manager, modals, classes, closed };
}

test('the body class stays while any modal is open', () => {
  const { manager, modals, classes } = page(['a', 'b']);
  manager.open(modals.a);
  manager.open(modals.b);
  assert.equal(classes.has('admin-modal-open'), true);
  manager.close(modals.a);
  assert.equal(classes.has('admin-modal-open'), true, 'b is still open');
  manager.close(modals.b);
  assert.equal(classes.has('admin-modal-open'), false);
  assert.equal(manager.anyOpen(), false);
});

test('Escape closes the top-most open modal, in the order the entries were given', () => {
  const { manager, modals, closed, classes } = page(['credentials', 'delete', 'create']);
  manager.open(modals.create);
  manager.open(modals.delete);
  assert.equal(manager.closeTopmost(), true);
  assert.deepEqual(closed, ['delete']);
  assert.equal(modals.create.hidden, false);
  assert.equal(manager.closeTopmost(), true);
  assert.deepEqual(closed, ['delete', 'create']);
  assert.equal(manager.closeTopmost(), false);
  assert.equal(classes.has('admin-modal-open'), false);
});

test('an answer for a tenant that is no longer selected is recognised as stale', () => {
  let selected = '1';
  const guard = tenantRequestGuard(() => selected);
  assert.equal(guard(), true);
  selected = '2';
  assert.equal(guard(), false);
  selected = '1';
  assert.equal(guard(), true, 'back on the same tenant, its own answer is still valid');
  assert.equal(tenantRequestGuard(() => selected)(), true);
});

test('roles sort by rank, admin and barber together, a staff row without an account last', async () => {
  const { roleRank } = await import('../src/adminPage.js');
  const order = ['platform_admin', 'owner', 'branch_admin', 'manager', 'admin'].map(roleRank);
  assert.deepEqual(order, [0, 1, 2, 3, 4]);
  assert.equal(roleRank('barber'), roleRank('admin'));
  assert.ok(roleRank('staff') > roleRank('barber'));
});

test('the first branch is the earliest in the tenant order, not in the stored id order', async () => {
  const { firstBranchPosition } = await import('../src/adminPage.js');
  const branches = [{ id: 30 }, { id: 10 }, { id: 20 }];
  assert.equal(firstBranchPosition([20, 10], branches), 1);
  assert.equal(firstBranchPosition([99], branches), 3);
  assert.equal(firstBranchPosition([], branches), null);
  assert.equal(firstBranchPosition(null, branches), null);
});

test('only roles whose set of visible metrics differs are reported, in loaded order', async () => {
  const { changedVisibility } = await import('../src/adminPage.js');
  const loaded = { owner: ['revenue'], manager: ['avg_check'], admin: [] };
  assert.deepEqual(changedVisibility(loaded, { owner: ['revenue'], manager: ['avg_check'], admin: [] }), []);
  assert.deepEqual(
    changedVisibility(loaded, { owner: ['revenue'], manager: ['avg_check', 'revenue'], admin: ['cosmo_sum'] }),
    [['manager', ['avg_check', 'revenue']], ['admin', ['cosmo_sum']]],
  );
  assert.deepEqual(changedVisibility(loaded, { owner: [], manager: ['avg_check'], admin: [] }), [['owner', []]]);
  assert.deepEqual(changedVisibility({ owner: ['a', 'b'] }, { owner: ['b', 'a'] }), []);
});

test('a form snapshot changes with any field and is stable otherwise', async () => {
  const { fieldsSnapshot } = await import('../src/adminPage.js');
  const text = { type: 'text', value: 'a' };
  const box = { type: 'checkbox', checked: true };
  const multi = { type: 'select-multiple', multiple: true, selectedOptions: [{ value: '1' }] };
  const before = fieldsSnapshot([text, box, multi]);
  assert.equal(fieldsSnapshot([text, box, multi]), before);
  text.value = 'ab';
  assert.notEqual(fieldsSnapshot([text, box, multi]), before);
  text.value = 'a';
  multi.selectedOptions = [{ value: '1' }, { value: '2' }];
  assert.notEqual(fieldsSnapshot([text, box, multi]), before);
});

test('focus returns to the control that opened a modal once it closes', () => {
  const opener = { isConnected: true, hidden: false, focused: 0, focus() { this.focused += 1; } };
  const body = { classList: { add() {}, remove() {} }, ownerDocument: { activeElement: opener } };
  const modal = { hidden: true };
  const manager = createModalManager([{ modal, close: () => manager.close(modal) }], body);
  manager.open(modal);
  manager.close(modal);
  assert.equal(opener.focused, 1);
  manager.close(modal);
  assert.equal(opener.focused, 1, 'a second close does not steal focus again');
});
