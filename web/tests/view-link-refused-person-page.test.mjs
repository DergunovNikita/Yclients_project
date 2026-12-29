// A link naming a person the staff list of its branch does not hold: refused the same way as an unknown branch, though
// the branch itself is the user's own. One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { BUNDLE, openUnopenedLink } = await import('./helpers/view-link-page.mjs');

let page;

before(async () => {
  page = await openUnopenedLink('company_ids=7&staff_ids=404', {
    staff: [{ id: 11, name: 'Ann', category: 'barber', company_id: 7, company_title: 'Alpha' }],
  });
});

after(() => page?.close());

test('with the person unknown, the branch is not opened in their place', () => {
  assert.equal(page.requestsTo(BUNDLE).length, 0);
});
