// A link naming a role (a set of position ids) that none of the listed people holds: refused, like an unknown person.
// One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { BUNDLE, openUnopenedLink } = await import('./helpers/view-link-page.mjs');

const person = (id, name, positionId, level) => ({
  id, name, category: 'barber', company_id: 7, company_title: 'Alpha', position_id: positionId, level: { key: level, title: level },
});

let page;

before(async () => {
  page = await openUnopenedLink('company_ids=7&staff_position_ids=999', {
    staff: [person(11, 'Ann', 101, 'top'), person(12, 'Bob', 102, 'premium')],
  });
});

after(() => page?.close());

test('with the role unknown, everybody of the branch is not shown in its place', () => {
  assert.equal(page.requestsTo(BUNDLE).length, 0);
});
