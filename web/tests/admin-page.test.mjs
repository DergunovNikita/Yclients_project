import assert from 'node:assert/strict';
import test from 'node:test';

import {
  canLinkStaff,
  canManageMetricVisibility,
  canManageUsers,
  canManageYclientsCredentials,
  createModalManager,
  filterInitialPasswords,
  filterUsers,
  invitesDeliverable,
  isPlatformAdmin,
  rolesForEdit,
  scopedBranches,
  selectedPortalAccountId,
  staffLinkLabel,
  tenantRequestGuard,
} from '../src/adminPage.js';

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

// What /auth/admin/* accepts; a `manager` is deliberately not in it (the page would sit above a wall of 403s).
const ADMIN_ROLES = new Set(['platform_admin', 'owner', 'branch_admin']);

test('only the user-administration roles manage users; a manager and the staff roles do not', () => {
  const roles = ['platform_admin', 'owner', 'branch_admin', 'manager', 'admin', 'barber'];
  const allowed = roles.filter((role) => canManageUsers({}, role, ADMIN_ROLES));
  assert.deepEqual(allowed, ['platform_admin', 'owner', 'branch_admin']);
});

test('the explicit can_manage_users from the server beats the role in both directions', () => {
  assert.equal(canManageUsers({ can_manage_users: true }, 'manager', ADMIN_ROLES), true);
  assert.equal(canManageUsers({ can_manage_users: false }, 'owner', ADMIN_ROLES), false);
  // Anything that is not a real boolean falls back to the role.
  assert.equal(canManageUsers({ can_manage_users: 'false' }, 'owner', ADMIN_ROLES), true);
  assert.equal(canManageUsers({ can_manage_users: null }, 'manager', ADMIN_ROLES), false);
});

test('the role from /auth/me is used first, the one from the admin meta only until it is known', () => {
  assert.equal(canManageUsers({ role: 'owner' }, null, ADMIN_ROLES), true);
  assert.equal(canManageUsers({ role: 'owner' }, 'manager', ADMIN_ROLES), false, 'the page role wins over the meta role');
  assert.equal(canManageUsers(null, null, ADMIN_ROLES), false, 'nothing is known yet: nothing is allowed');
  assert.equal(canManageUsers(null, 'owner', ADMIN_ROLES), true);
});

test('YClients credentials are for the platform admin only, metric visibility also for the owner', () => {
  const roles = ['platform_admin', 'owner', 'branch_admin', 'manager', 'admin', 'barber'];
  assert.deepEqual(roles.filter((role) => canManageYclientsCredentials({}, role)), ['platform_admin']);
  assert.deepEqual(roles.filter((role) => canManageMetricVisibility({}, role)), ['platform_admin', 'owner']);
  assert.equal(canManageYclientsCredentials({ role: 'platform_admin' }, null), true);
  assert.equal(canManageMetricVisibility({ role: 'owner' }, null), true);
  assert.equal(canManageYclientsCredentials(null, null), false);
  assert.equal(canManageMetricVisibility(null, null), false);
});

test('the platform admin is recognised by the page role first, then by the admin meta', () => {
  assert.equal(isPlatformAdmin({}, 'platform_admin'), true);
  assert.equal(isPlatformAdmin({ role: 'platform_admin' }, null), true);
  assert.equal(isPlatformAdmin({ role: 'platform_admin' }, 'owner'), false);
  assert.equal(isPlatformAdmin({}, 'owner'), false);
  assert.equal(isPlatformAdmin(null, null), false);
});

test('invites are assumed deliverable unless the server says false outright', () => {
  assert.equal(invitesDeliverable({ invites_deliverable: false }), false);
  assert.equal(invitesDeliverable({ invites_deliverable: true }), true);
  assert.equal(invitesDeliverable({}), true);
  assert.equal(invitesDeliverable(null), true);
  assert.equal(invitesDeliverable({ invites_deliverable: 0 }), true, 'only an explicit false counts');
});

test('a platform admin works in the tenant they picked, others in their own; none chosen is an empty id', () => {
  assert.equal(selectedPortalAccountId({ portal_account_id: 7 }, 'platform_admin', '42'), '42');
  assert.equal(selectedPortalAccountId({ portal_account_id: 7 }, 'platform_admin', ''), '', 'no tenant picked yet');
  assert.equal(selectedPortalAccountId({ portal_account_id: 7 }, 'owner', '42'), '7', 'a stale pick does not leak to an owner');
  assert.equal(selectedPortalAccountId({ portal_account_id: 7 }, 'owner', ''), '7');
  assert.equal(selectedPortalAccountId({}, 'owner', ''), '');
  assert.equal(selectedPortalAccountId(null, null, ''), '');
});

test('the edit form offers what the actor may assign and always keeps the user\'s current role', () => {
  const meta = { assignable_roles: ['branch_admin', 'manager', 'admin', 'barber'] };
  assert.deepEqual(rolesForEdit(meta, { role: 'manager' }), ['branch_admin', 'manager', 'admin', 'barber']);
  // A role the actor cannot assign still shows for the user who has it, so saving does not change it.
  assert.deepEqual(rolesForEdit(meta, { role: 'owner' }), ['branch_admin', 'manager', 'admin', 'barber', 'owner']);
  assert.deepEqual(rolesForEdit(null, { role: 'owner' }), ['owner']);
  assert.deepEqual(rolesForEdit({}, { role: 'barber' }), ['barber']);
});

test('branches are limited to the scoped company ids when the server sends them, otherwise all are offered', () => {
  const branches = [{ id: 1 }, { id: 2 }, { id: 3 }];
  assert.deepEqual(scopedBranches({ company_ids: [3, 1] }, branches), [{ id: 1 }, { id: 3 }], 'tenant order is kept');
  assert.deepEqual(scopedBranches({ company_ids: [] }, branches), [], 'an empty scope is no branches, not all of them');
  assert.equal(scopedBranches({}, branches), branches);
  assert.equal(scopedBranches(null, branches), branches);
});

test('only a manageable portal account in a staff role can be linked to YClients', () => {
  const staffRoles = ['admin', 'barber'];
  const account = { is_portal_user: true, manageable: true, role: 'admin' };
  assert.equal(canLinkStaff(account, staffRoles), true);
  assert.equal(canLinkStaff({ ...account, role: 'barber' }, staffRoles), true);
  assert.equal(canLinkStaff({ ...account, role: 'manager' }, staffRoles), false);
  assert.equal(canLinkStaff({ ...account, manageable: false }, staffRoles), false);
  assert.equal(canLinkStaff({ ...account, is_portal_user: false }, staffRoles), false, 'a CRM row has no account to link');
  assert.equal(canLinkStaff(null, staffRoles), false);
  assert.equal(canLinkStaff(undefined, staffRoles), false);
});

test('a staff row is named by name and position, a fired one is marked', () => {
  const t = (key) => `[${key}]`;
  const FIRED = '[admin.linkStaffFired]';
  const labelled = staffLinkLabel({ name: 'Рауф', position: 'Барбер' }, t);
  assert.ok(labelled.includes('Рауф') && labelled.includes('Барбер'), 'name and position are both shown');
  assert.ok(!labelled.includes(FIRED), 'an active row is not marked');
  assert.equal(staffLinkLabel({ name: 'Рауф', position: '' }, t), 'Рауф', 'no position, no dangling separator');
  const fired = staffLinkLabel({ name: 'Рауф', position: 'Барбер', fired: true }, t);
  assert.ok(fired.includes('Рауф') && fired.includes(FIRED), 'a fired row keeps its name and is marked');
  assert.ok(!staffLinkLabel({ name: 'Рауф', position: 'Барбер', fired: 0 }, t).includes(FIRED), 'fired is a flag, 0 is not fired');
});

const USER_ROWS = [
  { id: 10, staff_id: 501, email: 'anna@example.test', full_name: 'Анна', role: 'owner', is_portal_user: true, email_verified: true, company_ids: [1, 2] },
  { id: 11, staff_id: null, email: 'boris@example.test', full_name: 'Борис', role: 'barber', is_portal_user: true, email_verified: false, company_ids: [] },
  { id: null, staff_id: 777, email: null, full_name: 'Вера', role: undefined, is_portal_user: false, email_verified: false, company_ids: [2] },
];
const titles = { 1: 'Строгино', 2: 'Тверская' };
const branchTitles = (ids) => (ids?.length ? ids.map((id) => titles[id]).join(', ') : '—');
// Labels are made visibly different so a mix-up between the two states cannot pass by accident.
const t = (key) => ({ 'admin.confirmed': 'ok-mail', 'admin.pending': 'wait-mail' }[key] || key);

function found(query) {
  return filterUsers(USER_ROWS, query, { t, branchTitles }).map((row) => row.full_name);
}

test('users are found by id, staff id, e-mail, name, role and branch title, ignoring case and outer spaces', () => {
  assert.deepEqual(found('  АННА '), ['Анна']);
  assert.deepEqual(found('BORIS@'), ['Борис']);
  assert.deepEqual(found('501'), ['Анна']);
  assert.deepEqual(found('777'), ['Вера']);
  assert.deepEqual(found('11'), ['Борис']);
  assert.deepEqual(found('barber'), ['Борис']);
  assert.deepEqual(found('строгино'), ['Анна']);
  assert.deepEqual(found('тверская'), ['Анна', 'Вера']);
  assert.deepEqual(found('нет такого'), []);
});

test('users are found by confirmation state, but only portal accounts have one', () => {
  assert.deepEqual(found('ok-mail'), ['Анна']);
  assert.deepEqual(found('wait-mail'), ['Борис']);
});

test('an empty query returns the very same rows, and the dash used for "no branches" is not searchable', () => {
  assert.equal(filterUsers(USER_ROWS, '', { t, branchTitles }), USER_ROWS);
  assert.equal(filterUsers(USER_ROWS, '   ', { t, branchTitles }), USER_ROWS);
  assert.deepEqual(found('—'), [], 'a row without branches is not matched by the placeholder');
});

const PASSWORD_ROWS = [
  { staff_id: 1, user_id: 10, email: 'anna@example.test', full_name: 'Анна', role: 'admin', password_reset_sent_at: '2026-12-01T10:00:00', company_ids: [1] },
  { staff_id: 2, user_id: 11, email: 'boris@example.test', full_name: 'Борис', role: 'barber', password_reset_sent_at: null, company_ids: [] },
];

function foundPasswords(query) {
  return filterInitialPasswords(PASSWORD_ROWS, query, { branchTitles }).map((row) => row.full_name);
}

test('initial-password rows are found by ids, e-mail, name, role, send date and branch title', () => {
  assert.deepEqual(foundPasswords(' ANNA@ '), ['Анна']);
  assert.deepEqual(foundPasswords('барис'), []);
  assert.deepEqual(foundPasswords('борис'), ['Борис']);
  assert.deepEqual(foundPasswords('barber'), ['Борис']);
  assert.deepEqual(foundPasswords('2026-12-01'), ['Анна']);
  assert.deepEqual(foundPasswords('строгино'), ['Анна']);
  assert.deepEqual(foundPasswords('11'), ['Борис']);
});

test('an empty query keeps the initial-password rows as they are', () => {
  assert.equal(filterInitialPasswords(PASSWORD_ROWS, '', { branchTitles }), PASSWORD_ROWS);
  assert.deepEqual(foundPasswords('  '), ['Анна', 'Борис']);
});
