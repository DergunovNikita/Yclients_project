import test from 'node:test';
import assert from 'node:assert/strict';

import {
  filterServiceManagementResult,
  latestServiceManagementTimestamp,
  mergeServiceManagementResult,
  serviceManagementChanges,
} from '../src/serviceManagement.js';

test('service management sends only the rows whose group changed in one batch', () => {
  const saved = {
    rows: [
      { company_id: 1, service_id: 10, kpi_group_id: null, reviewed: true },
      { company_id: 1, service_id: 20, kpi_group_id: 5, reviewed: true },
      { company_id: 1, service_id: 30, kpi_group_id: null, reviewed: false },
      { company_id: 1, service_id: 40, kpi_group_id: null, reviewed: false },
    ],
  };
  const current = structuredClone(saved);
  current.rows[0].kpi_group_id = 5;
  // unreviewed -> «no group» is a real choice; an untouched unreviewed row is not sent
  current.rows[2] = { company_id: 1, service_id: 30, kpi_group_id: null, reviewed: true };

  assert.deepEqual(serviceManagementChanges(current, saved), {
    row_changes: [
      { company_id: 1, service_id: 10, kpi_group_id: 5 },
      { company_id: 1, service_id: 30, kpi_group_id: null },
    ],
  });
  assert.deepEqual(serviceManagementChanges(saved, saved), { row_changes: [] });
});

test('service management displays the latest catalog mutation timestamp', () => {
  assert.equal(latestServiceManagementTimestamp(
    '2026-07-01T10:00:00',
    '2026-07-10T10:00:00',
    null,
    '2026-07-18T10:00:00',
  ), '2026-07-18T10:00:00');
  assert.equal(latestServiceManagementTimestamp(null, '2026-07-10T10:00:00', null), '2026-07-10T10:00:00');
  assert.equal(latestServiceManagementTimestamp(null, null), null);
});

const FILTER_GROUPS = [
  { id: 5, title: 'Wax', counts_as_extra: true, is_active: true, sort_order: 1 },
  { id: 6, title: 'Care', counts_as_extra: false, is_active: true, sort_order: 2 },
  { id: 7, title: 'Old', counts_as_extra: true, is_active: false, sort_order: 3 },
];
const FILTER_ROWS = [
  { company_id: 1, service_id: 10, kpi_group_id: null, reviewed: true },
  { company_id: 1, service_id: 20, kpi_group_id: 5, reviewed: true },
  { company_id: 1, service_id: 30, kpi_group_id: 6, reviewed: true },
  { company_id: 1, service_id: 40, kpi_group_id: null, reviewed: false },
  { company_id: 1, service_id: 50, kpi_group_id: 7, reviewed: true },
];

test('service management re-applies each group filter kind to saved rows', () => {
  const data = { rows: FILTER_ROWS, groups: FILTER_GROUPS, total: 5 };
  const ids = (kpiGroup) => filterServiceManagementResult(data, { kpi_group: kpiGroup }).rows.map((row) => row.service_id);

  assert.deepEqual(ids(undefined), [10, 20, 30, 40, 50]);
  assert.deepEqual(ids(''), [10, 20, 30, 40, 50]);
  assert.deepEqual(ids('unreviewed'), [40]);
  assert.deepEqual(ids('none'), [10]);
  // an archived group no longer makes its services extra
  assert.deepEqual(ids('extra'), [20]);
  assert.deepEqual(ids('6'), [30]);
  assert.equal(filterServiceManagementResult(data, { kpi_group: 'none' }).total, 1);
});

test('service management merges the normalized batch result into the loaded rows', () => {
  const data = {
    rows: [
      { company_id: 1, service_id: 10, title: 'Mask', kpi_group_id: null, reviewed: false },
      { company_id: 1, service_id: 20, title: 'Wax', kpi_group_id: null, reviewed: false },
    ],
    categories: ['Care'],
    groups: FILTER_GROUPS,
    unreviewed_count: 7,
  };
  const merged = mergeServiceManagementResult(data, {
    rows: [{
      company_id: 1,
      service_id: 10,
      kpi_group_id: 5,
      reviewed: true,
      mutation_updated_at: '2026-07-18T10:00:00',
    }],
  });

  assert.deepEqual(merged.rows[0], {
    company_id: 1,
    service_id: 10,
    title: 'Mask',
    kpi_group_id: 5,
    reviewed: true,
    mutation_updated_at: '2026-07-18T10:00:00',
  });
  assert.equal(merged.rows[1].reviewed, false);
  assert.deepEqual(merged.categories, ['Care']);
  assert.equal(merged.groups, FILTER_GROUPS);
  // one row left the unreviewed pool; the notice counts every branch, so it is decremented, not recounted
  assert.equal(merged.unreviewed_count, 6);
  assert.equal(mergeServiceManagementResult(merged, { rows: merged.rows }).unreviewed_count, 6);
});

test('a batch result row the loaded page does not have yet is appended, not dropped', () => {
  // Catches a saved service vanishing from the table when it was filtered out of the loaded page.
  const data = { rows: [{ company_id: 1, service_id: 10, title: 'Mask', reviewed: true }], unreviewed_count: 3 };
  const merged = mergeServiceManagementResult(data, {
    rows: [{ company_id: 2, service_id: 30, title: 'Wax', reviewed: true }],
  });

  assert.deepEqual(merged.rows.map((row) => `${row.company_id}:${row.service_id}`), ['1:10', '2:30']);
  assert.equal(merged.unreviewed_count, 3);
});
