// A master opens a link an owner copied from the view of a whole branch. The server would cut the request to the
// master's own row, and he would read his own figures under a link to everybody's. One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { BUNDLE, openUnopenedLink } = await import('./helpers/view-link-page.mjs');

const MASTER = {
  id: 5, email: 'ann@example.test', role: 'barber', portal_account_id: 1, company_ids: [7], permissions: [],
};

let page;

before(async () => {
  page = await openUnopenedLink('company_ids=7', {
    user: MASTER,
    staff: [{ id: 11, name: 'Ann', category: 'barber', is_active: true, company_id: 7 }],
  });
});

after(() => page?.close());

test('a link to the whole branch is not opened on the reader\'s own row', () => {
  assert.equal(page.requestsTo(BUNDLE).length, 0);
});
