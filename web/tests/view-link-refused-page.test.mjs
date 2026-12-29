// A link naming a branch this user's list does not hold, over the real page: it is not opened at all, because dropping
// the unknown branch would show the whole network under a link that asked for one branch. One file = one page.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { until } = await import('./helpers/page-env.mjs');
const { BUNDLE, STAFF, openUnopenedLink } = await import('./helpers/view-link-page.mjs');

let page;
const byId = (id) => page.document.getElementById(id);
const count = (key) => page.requestsTo(key).length;

before(async () => {
  page = await openUnopenedLink('start_date=2026-08-01&end_date=2026-08-31&company_ids=99&period_preset=decade', {
    staff: [{ id: 11, name: 'Ann', category: 'barber', company_id: 7, company_title: 'Alpha' }],
  });
});

after(() => page?.close());

test('no figures are asked for: the whole network is not shown in place of the branch the link named', () => {
  assert.equal(count(BUNDLE), 0);
});

test('the refusal is final: a list that arrived without the branch is not offered to be asked again', () => {
  assert.equal(page.document.querySelector('#error button'), null);
});

test('the filters are still usable: the staff list arrived, for every branch', () => {
  assert.deepEqual(page.requestsTo(STAFF).map(({ query }) => query.company_ids ?? ''), ['']);
  assert.equal(byId('overview-staff').options.length, 1);
});

test('the address keeps the link: another network chosen by a platform admin reloads the page onto it', () => {
  assert.equal(new URLSearchParams(page.window.location.search).get('company_ids'), '99');
});

test('Refresh then loads what the fields read, with no baseline taken from a preset the page does not have, and the link leaves the address', async () => {
  byId('overview-load').dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
  await until(() => count(BUNDLE) === 1 && !byId('overview-load').disabled, 'the figures to be drawn');
  const { start_date, end_date, company_ids, period_preset } = page.requestsTo(BUNDLE)[0].query;
  assert.deepEqual(
    [start_date, end_date, company_ids ?? '', period_preset ?? ''],
    ['2026-08-01', '2026-08-31', '', ''],
    'neither the unknown preset nor the page\'s default one is sent with the link\'s window',
  );
  assert.equal(page.window.location.search, '');
});
