// The start-up branches of the platform admin's tenant switcher, with a scripted host and one scripted accounts
// answer each; the page-level behaviour (listing, change with and without edits) is in tenant-selector-page.test.mjs.
import assert from 'node:assert/strict';
import test, { afterEach } from 'node:test';

const { createPage, closePage, elementsById } = await import('./helpers/dom-env.mjs');
const { createTenantSelector } = await import('../src/tenantSelector.js');

const IDS = { tenantSwitcher: 'tenant-switcher', tenantSelect: 'tenant-select', tenantMeta: 'tenant-meta' };
const ALPHA = { id: 1, label: 'Alpha', branch_count: 0 };
const BETA = { id: 2, label: 'Beta', branch_count: 2 };
const GAMMA = { id: 3, label: 'Gamma', branch_count: 1 };

let page;
let realFetch;
afterEach(async () => {
  if (realFetch) globalThis.fetch = realFetch;
  realFetch = null;
  if (page) await closePage(page);
  page = null;
});

function setup({ role = 'platform_admin', accounts = [ALPHA, BETA, GAMMA], accountsStatus = 200, stored = '', withEls = true } = {}) {
  page = createPage();
  if (stored) page.sessionStorage.setItem('portal_account_id', stored);
  const els = withEls ? elementsById(page.document, IDS) : {};
  const requests = [];
  const errors = [];
  realFetch = globalThis.fetch;
  globalThis.fetch = async (input) => {
    requests.push(String(input));
    return {
      ok: accountsStatus === 200,
      status: accountsStatus,
      json: async () => (accountsStatus === 200 ? { data: accounts } : { detail: 'accounts are down' }),
    };
  };
  const selector = createTenantSelector({
    els,
    host: { currentUser: () => ({ role }), runNavigation: async (action) => { await action(); return true; }, showError: (message) => errors.push(message) },
  });
  return {
    els, selector, requests, errors,
    stored: () => page.sessionStorage.getItem('portal_account_id'),
  };
}

test('a role other than platform admin hides the switcher, forgets a stored tenant and asks for no accounts', async () => {
  const env = setup({ role: 'owner', stored: '2' });
  env.els.tenantSwitcher.hidden = false;
  assert.equal(await env.selector.setup(), true);
  assert.equal(env.els.tenantSwitcher.hidden, true);
  assert.equal(env.stored(), null, 'a tenant left in the tab must not leak into a non-platform session');
  assert.deepEqual(env.requests, []);
});

test('a stored tenant that is still in the list wins over the first one with branches', async () => {
  const env = setup({ stored: '3' });
  assert.equal(await env.selector.setup(), true);
  assert.equal(env.els.tenantSelect.value, '3');
  assert.equal(env.stored(), '3');
});

test('with nothing stored the first account that has branches is chosen', async () => {
  const env = setup({ accounts: [ALPHA, GAMMA, BETA] });
  assert.equal(await env.selector.setup(), true);
  assert.equal(env.els.tenantSelect.value, '3');
  assert.equal(env.stored(), '3');
});

test('when no account has branches the first one is chosen, an error is shown and data stays unloaded', async () => {
  const env = setup({ accounts: [ALPHA, { id: 4, label: 'Delta', branch_count: 0 }] });
  assert.equal(await env.selector.setup(), false);
  assert.equal(env.els.tenantSelect.value, '1');
  assert.equal(env.errors.length, 1);
  assert.equal(env.els.tenantSelect.disabled, false);
});

test('no accounts at all: the select is empty and disabled, the stored tenant is dropped, an error is shown', async () => {
  const env = setup({ accounts: [], stored: '7' });
  assert.equal(await env.selector.setup(), false);
  assert.equal(env.els.tenantSelect.options.length, 0);
  assert.equal(env.els.tenantSelect.disabled, true);
  assert.equal(env.els.tenantSwitcher.hidden, false);
  assert.equal(env.stored(), null);
  assert.equal(env.errors.length, 1);
});

test('a failed accounts request rejects for the page to report, and the switcher stays hidden', async () => {
  const env = setup({ accountsStatus: 500 });
  await assert.rejects(env.selector.setup(), /accounts are down/);
  assert.equal(env.els.tenantSwitcher.hidden, true);
  assert.deepEqual(env.errors, [], 'reporting is the page\'s job: the selector must not show it twice');
});

test('a page without the switcher elements loads data exactly when there is an account', async () => {
  assert.equal(await setup({ withEls: false }).selector.setup(), true);
  await closePage(page);
  assert.equal(await setup({ withEls: false, accounts: [] }).selector.setup(), false);
});

test('construction asks for nothing and binding without the select element does not throw', () => {
  const env = setup({ withEls: false });
  env.selector.bind();
  assert.deepEqual(env.requests, []);
});
