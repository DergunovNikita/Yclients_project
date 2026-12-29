// An administrator of two branches (see overview-multi-branch-admin-page.test.mjs) opens a link a manager copied with
// both of the administrator's rows chosen. The page keeps such a person on one branch, so it could only show a half of
// what the link names. One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { BUNDLE, openUnopenedLink } = await import('./helpers/view-link-page.mjs');

const USER = {
  id: 5, email: 'ann@example.test', role: 'barber', portal_account_id: 1, company_ids: [7, 8], permissions: [],
};
const ownRow = (id, companyId, lastShift) => ({
  id, name: 'Ann', category: 'administrator', is_active: true, company_id: companyId, last_shift_date: lastShift,
});
const ROWS = [ownRow(11, 7, '2026-05-01'), ownRow(12, 8, '2026-11-30')];

let page;

before(async () => {
  page = await openUnopenedLink('company_ids=7,8&staff_ids=11,12', {
    user: USER,
    branches: [{ id: 7, title: 'Alpha' }, { id: 8, title: 'Beta' }],
    staff: ({ company_ids: ids }) => ({
      data: ids ? ROWS.filter((row) => ids.split(',').includes(String(row.company_id))) : ROWS,
    }),
  });
});

after(() => page?.close());

test('a link the page can show only a half of is not opened on that half', () => {
  assert.equal(page.requestsTo(BUNDLE).length, 0);
});
