// A link whose staff list failed to arrive: nothing is known about the person it names, so the link is neither opened on
// the whole branch nor refused for good — it is offered again and then opens. One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { until } = await import('./helpers/page-env.mjs');
const { BUNDLE, openUnopenedLink } = await import('./helpers/view-link-page.mjs');

let page;
let staffDown = true;

before(async () => {
  page = await openUnopenedLink('company_ids=7&staff_ids=11', {
    staff: () => (staffDown
      ? { status: 500, body: { detail: 'Internal server error' } }
      : { data: [{ id: 11, name: 'Ann', category: 'barber', company_id: 7, company_title: 'Alpha' }] }),
  });
});

after(() => page?.close());

test('the branch is not shown without the person while the staff list is missing', () => {
  assert.equal(page.requestsTo(BUNDLE).length, 0);
});

test('the same link opens on a retry once the list arrives', async () => {
  staffDown = false;
  const retry = page.document.querySelector('#error button');
  assert.ok(retry, 'a failed list is offered again, unlike a link that names somebody else\'s branch');
  retry.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  await until(() => page.requestsTo(BUNDLE).length === 1, 'the linked figures');
  const { company_ids, staff_ids } = page.requestsTo(BUNDLE)[0].query;
  assert.deepEqual([company_ids, staff_ids], ['7', '11']);
});
