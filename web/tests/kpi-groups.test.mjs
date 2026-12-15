import assert from 'node:assert/strict';
import test from 'node:test';

import {
  canEditKpiGroups,
  decodeSelection,
  groupFilterOptions,
  groupTitleProblem,
  kpiGroupChanges,
  kpiGroupControls,
  kpiGroupErrorKey,
  kpiGroupOptions,
  kpiGroupsDraftCells,
  kpiGroupsProblem,
  kpiGroupsStateStale,
  normalizeGroupTitle,
  planSettingsGroupGone,
  rowCountsAsExtra,
  selectionValue,
  serviceDraftRestore,
  serviceDraftRows,
  validGroupFilter,
} from '../src/kpiGroups.js';

const GROUPS = [
  { id: 8, title: 'Care', counts_as_extra: false, is_active: true, sort_order: 2 },
  { id: 5, title: 'Wax', counts_as_extra: true, is_active: true, sort_order: 1 },
  { id: 9, title: 'Old', counts_as_extra: true, is_active: false, sort_order: 3 },
];
const LABELS = {
  all: 'All', unreviewed: 'Unrev', none: 'No group', extra: 'Extra', archived: (name) => `${name} (archive)`,
};

test('with a permissions list only kpi_groups.manage edits groups, whatever the role; demo never', () => {
  assert.equal(canEditKpiGroups({ role: 'branch_admin', permissions: ['kpi_groups.manage'] }), true);
  assert.equal(canEditKpiGroups({ role: 'owner', permissions: ['services.manage'] }), false);
  assert.equal(canEditKpiGroups({ role: 'branch_admin', permissions: ['kpi_groups.manage'], isDemo: true }), false);
  assert.equal(canEditKpiGroups({ hasApiKey: true, permissions: undefined }), true);
});

test('without a permissions list (an older server) only the owner, the platform admin and the API key edit groups', () => {
  assert.equal(canEditKpiGroups({ role: 'owner' }), true);
  assert.equal(canEditKpiGroups({ role: 'platform_admin' }), true);
  assert.equal(canEditKpiGroups({ role: 'branch_admin' }), false);
  assert.equal(canEditKpiGroups({ role: 'manager' }), false);
  assert.equal(canEditKpiGroups({ hasApiKey: true }), true);
  assert.equal(canEditKpiGroups({}), false);
  assert.equal(canEditKpiGroups({ role: 'owner', isDemo: true }), false);
});

test('select options: active groups by order, archived assigned group disabled, placeholder for unreviewed', () => {
  const values = (options) => options.map((option) => [option.value, option.selected, option.disabled]);

  assert.deepEqual(values(kpiGroupOptions(GROUPS, { kpi_group_id: 5, reviewed: true }, LABELS)), [
    ['none', false, false], ['5', true, false], ['8', false, false],
  ]);
  const archived = kpiGroupOptions(GROUPS, { kpi_group_id: 9, reviewed: true }, LABELS);
  assert.deepEqual(values(archived).at(-1), ['9', true, true]);
  assert.equal(archived.at(-1).label, 'Old (archive)');
  // an archived group nobody uses is not offered
  assert.equal(kpiGroupOptions(GROUPS, { kpi_group_id: null, reviewed: true }, LABELS).some((o) => o.value === '9'), false);

  const unreviewed = kpiGroupOptions(GROUPS, { kpi_group_id: null, reviewed: false }, LABELS);
  assert.deepEqual(values(unreviewed)[0], ['unreviewed', true, true]);
  assert.equal(unreviewed.filter((option) => option.selected).length, 1);
});

test('title validation matches the backend: collapsed whitespace, code points, non-printables', () => {
  assert.equal(normalizeGroupTitle(' Воск\u00a0 \n камуфляж\u001f '), 'Воск камуфляж');
  assert.equal(groupTitleProblem('\u00a0\u2003'), 'dash.kpiGroupTitleRequired');
  assert.equal(groupTitleProblem('Wax\u200b'), 'dash.kpiGroupTitleInvalid');
  assert.equal(groupTitleProblem('Wax\u0007'), 'dash.kpiGroupTitleInvalid');
  assert.equal(groupTitleProblem('\ud83d\udc88'.repeat(60)), null);
  assert.equal(groupTitleProblem('\ud83d\udc88'.repeat(61)), 'dash.kpiGroupTitleTooLong');
  assert.equal(kpiGroupsProblem({ groups: [{ title: 'A', sort_order: 2 ** 31 }] }), 'dash.kpiGroupOrderInvalid');
});

test('selection round-trips between a row and its select value', () => {
  assert.equal(selectionValue({ kpi_group_id: null, reviewed: false }), 'unreviewed');
  assert.equal(selectionValue({ kpi_group_id: null, reviewed: true }), 'none');
  assert.equal(selectionValue({ kpi_group_id: 5, reviewed: true }), '5');
  assert.deepEqual(decodeSelection('unreviewed'), { kpi_group_id: null, reviewed: false });
  assert.deepEqual(decodeSelection('none'), { kpi_group_id: null, reviewed: true });
  assert.deepEqual(decodeSelection('5'), { kpi_group_id: 5, reviewed: true });
});

test('the extra mark needs an active group with the flag', () => {
  assert.equal(rowCountsAsExtra({ kpi_group_id: 5, reviewed: true }, GROUPS), true);
  assert.equal(rowCountsAsExtra({ kpi_group_id: 8, reviewed: true }, GROUPS), false);
  assert.equal(rowCountsAsExtra({ kpi_group_id: 9, reviewed: true }, GROUPS), false);
  assert.equal(rowCountsAsExtra({ kpi_group_id: null, reviewed: false }, GROUPS), false);
});

test('group filter lists the fixed kinds and every group, and drops a vanished group', () => {
  assert.deepEqual(groupFilterOptions(GROUPS, LABELS).map((o) => o.value), ['', 'unreviewed', 'none', 'extra', '5', '8', '9']);
  assert.equal(groupFilterOptions(GROUPS, LABELS).at(-1).label, 'Old (archive)');
  assert.equal(validGroupFilter('8', GROUPS), '8');
  assert.equal(validGroupFilter('99', GROUPS), '');
  assert.equal(validGroupFilter('extra', GROUPS), 'extra');
});

test('group titles are required, trimmed and at most 60 characters', () => {
  assert.equal(groupTitleProblem('  '), 'dash.kpiGroupTitleRequired');
  assert.equal(groupTitleProblem(' Wax '), null);
  assert.equal(groupTitleProblem('x'.repeat(60)), null);
  assert.equal(groupTitleProblem('x'.repeat(61)), 'dash.kpiGroupTitleTooLong');
  assert.equal(kpiGroupsProblem({ groups: [{ title: 'A', sort_order: 1 }, { title: '', sort_order: 2 }] }), 'dash.kpiGroupTitleRequired');
  assert.equal(kpiGroupsProblem({ groups: [{ title: 'A', sort_order: Number.NaN }] }), 'dash.kpiGroupOrderInvalid');
  assert.equal(kpiGroupsProblem({ groups: [{ title: 'A', sort_order: 0 }] }), null);
});

test('the group panel sends only the changed fields of the changed groups', () => {
  const saved = { groups: GROUPS.map((group) => ({ ...group })) };
  const current = structuredClone(saved);
  current.groups[0].title = 'Care+';
  current.groups[2].is_active = true;
  current.groups[2].sort_order = 4;

  assert.deepEqual(kpiGroupChanges(current, saved), {
    changes: [
      { id: 8, title: 'Care+' },
      { id: 9, is_active: true, sort_order: 4 },
    ],
  });
  assert.deepEqual(kpiGroupChanges(saved, saved), { changes: [] });
});

test('the group panel is read-only for roles that cannot edit, and locked while the catalogue is busy', () => {
  const base = { canEdit: true, loading: false, dirty: true };
  assert.deepEqual(kpiGroupControls(base), {
    inputsDisabled: false, addDisabled: true, saveDisabled: false, resetDisabled: false,
  });
  assert.equal(kpiGroupControls({ ...base, dirty: false }).addDisabled, false);
  assert.equal(kpiGroupControls({ ...base, canEdit: false }).inputsDisabled, true);
  assert.equal(kpiGroupControls({ ...base, canEdit: false }).saveDisabled, true);
  assert.equal(kpiGroupControls({ ...base, servicesDirty: true }).saveDisabled, true);
  assert.equal(kpiGroupControls({ ...base, loading: true }).inputsDisabled, true);
});

test('a row is offered only the groups of its own tenant, and all of them when the row has no tenant', () => {
  const groups = [
    { id: 1, title: 'Wax', is_active: true, sort_order: 1, portal_account_id: 10 },
    { id: 2, title: 'Wax', is_active: true, sort_order: 1, portal_account_id: 20 },
  ];
  const offered = (row) => kpiGroupOptions(groups, row, LABELS).map((option) => option.value);

  assert.deepEqual(offered({ portal_account_id: 20, kpi_group_id: null, reviewed: true }), ['none', '2']);
  assert.deepEqual(offered({ portal_account_id: 10, kpi_group_id: null, reviewed: true }), ['none', '1']);
  assert.deepEqual(offered({ kpi_group_id: null, reviewed: true }), ['none', '1', '2']);
  const filter = groupFilterOptions(groups, LABELS).map((option) => option.label);
  assert.deepEqual(filter.slice(-2), ['Wax · #10', 'Wax · #20']);
});

test('errors a person can trigger map to localized keys; others show the server text', () => {
  assert.equal(kpiGroupErrorKey({ status: 409, message: 'x' }), 'dash.kpiGroupsConflict');
  assert.equal(
    kpiGroupErrorKey({ status: 400, message: 'an active group with this title already exists' }),
    'dash.kpiGroupTitleDuplicate',
  );
  assert.equal(kpiGroupErrorKey({ status: 400, message: 'something else' }), null);
});

test('answers that mean the page shows groups the server no longer has ask for a reload, not a retry', () => {
  assert.equal(kpiGroupsStateStale({ status: 409, message: 'x' }), true);
  assert.equal(kpiGroupsStateStale({ status: 404, message: 'KPI group not found' }), true);
  assert.equal(kpiGroupsStateStale({ status: 400, message: 'unknown or inactive KPI group for this branch' }), true);
  assert.equal(kpiGroupsStateStale({ status: 400, message: 'title must be a string' }), false);
  assert.equal(kpiGroupsStateStale({ status: 404, message: 'Not Found' }), false);
  assert.equal(kpiGroupErrorKey({ status: 404, message: 'KPI group not found' }), 'dash.kpiGroupsConflict');
});

test('a plan save that hits a group archived in another tab is recognised', () => {
  assert.equal(planSettingsGroupGone({ status: 400, message: 'unknown KPI group 12 for company 3' }), true);
  assert.equal(planSettingsGroupGone({ status: 400, message: 'company is not allowed: 3' }), false);
  assert.equal(planSettingsGroupGone({ status: 500, message: 'unknown KPI group 12 for company 3' }), false);
});

const SAVED_ROWS = [
  { company_id: 1, service_id: 10, kpi_group_id: null, reviewed: true },
  { company_id: 1, service_id: 20, kpi_group_id: 5, reviewed: true },
  { company_id: 1, service_id: 30, kpi_group_id: null, reviewed: false },
];

test('a service draft keeps only the rows whose choice changed, with what the server held', () => {
  const current = [
    { company_id: 1, service_id: 10, kpi_group_id: null, reviewed: true },
    { company_id: 1, service_id: 20, kpi_group_id: 8, reviewed: true },
    { company_id: 1, service_id: 30, kpi_group_id: 5, reviewed: true },
    { company_id: 9, service_id: 99, kpi_group_id: 5, reviewed: true },
  ];
  assert.deepEqual(serviceDraftRows(current, SAVED_ROWS), [
    { key: '1:20', cells: { kpi_group_id: 8, reviewed: true }, previous: { kpi_group_id: 5, reviewed: true } },
    { key: '1:30', cells: { kpi_group_id: 5, reviewed: true }, previous: { kpi_group_id: null, reviewed: false } },
  ]);
  assert.deepEqual(serviceDraftRows(SAVED_ROWS, SAVED_ROWS), []);
});

test('a service draft row comes back only over the value it was typed on', () => {
  const draft = [
    { key: '1:20', cells: { kpi_group_id: 8, reviewed: true }, previous: { kpi_group_id: 5, reviewed: true } },
    { key: '1:10', cells: { kpi_group_id: 5, reviewed: true }, previous: { kpi_group_id: null, reviewed: true } },
    { key: '1:30', cells: { kpi_group_id: null, reviewed: true }, previous: { kpi_group_id: null, reviewed: false } },
    { key: '1:77', cells: { kpi_group_id: 5, reviewed: true }, previous: { kpi_group_id: null, reviewed: true } },
  ];
  // Someone moved row 10 to group 8 meanwhile; row 77 is gone from the list.
  const saved = [{ ...SAVED_ROWS[0], kpi_group_id: 8 }, SAVED_ROWS[1], SAVED_ROWS[2]];
  assert.deepEqual(serviceDraftRestore(draft, saved), {
    apply: [{ key: '1:20', value: '8' }, { key: '1:30', value: 'none' }],
    dropped: 2,
  });
});

test('a group draft keeps the raw values of the rows that differ from the loaded list', () => {
  const form = [
    { id: 5, title: 'Wax', counts_as_extra: true, is_active: true, sort_order: '1' },
    { id: 8, title: 'Care+', counts_as_extra: false, is_active: true, sort_order: '2' },
    { id: 9, title: 'Old', counts_as_extra: true, is_active: true, sort_order: '' },
    { id: 404, title: 'Ghost', counts_as_extra: true, is_active: true, sort_order: '1' },
  ];
  assert.deepEqual(kpiGroupsDraftCells(form, GROUPS), {
    8: { title: 'Care+', counts_as_extra: false, is_active: true, sort_order: '2' },
    9: { title: 'Old', counts_as_extra: true, is_active: true, sort_order: '' },
  });
  assert.deepEqual(kpiGroupsDraftCells(form.slice(0, 1), GROUPS), {});
});

test('a group draft ignores spacing the dirty check also ignores', () => {
  const form = [{ id: 5, title: '  Wax ', counts_as_extra: true, is_active: true, sort_order: '1' }];
  assert.deepEqual(kpiGroupsDraftCells(form, GROUPS), {});
});
