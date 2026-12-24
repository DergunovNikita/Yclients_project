// «Отправить повторно» on the real Team page. One file = one page (ES modules evaluate once).
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ME = { id: 1, email: 'owner@example.test', full_name: 'Owner', role: 'owner', portal_account_id: 1, company_ids: [] };
const ADMIN_META = { role: 'owner', assignable_roles: ['admin'], invites_deliverable: true };
const INVITED = { user_id: 7, staff_id: 70, email: 'ann@example.test', full_name: 'Ann', role: 'admin', company_ids: [] };
const held = {}; // the invite request waits for `held.release`
let pendingAnswer = null; // set by a test instead of the list of pending invites

const routes = {
  'GET /auth/me': () => ({ data: ME }),
  'GET /auth/admin/meta': () => ({ data: ADMIN_META }),
  'GET /dashboard/branches': () => ({ data: [] }),
  'GET /auth/admin/users': () => ({ data: [] }),
  'GET /auth/admin/initial-passwords': () => pendingAnswer || { data: [INVITED] },
  'GET /auth/admin/yclients-credentials': () => ({ data: [] }),
  'GET /dashboard/metric-visibility': () => ({
    data: { money_metrics: [], roles: {}, capability_sections: [], capabilities: [], role_capabilities: {} },
  }),
  'POST /auth/admin/distribute-credentials': async () => {
    await new Promise((resolve) => { held.release = resolve; });
    return { data: { sent_count: 1, errors: [] } };
  },
};

let page;
let doc;

const resendButton = () => doc.querySelector('[data-resend-invite="7"]');
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const count = (key) => page.requestsTo(key).length;

before(async () => {
  page = createPage({ routes, page: 'admin.html' });
  doc = page.document;
  await import('../src/admin.js');
  await until(() => Boolean(resendButton()), 'the invites table');
});

after(async () => { await page?.close(); });

test('a search typed while an invite is being sent does not free its button for a second e-mail', async () => {
  click(resendButton());
  await until(() => Boolean(held.release), 'the invite request');

  const search = doc.getElementById('initial-passwords-search');
  search.value = 'ann';
  search.dispatchEvent(new page.window.Event('input', { bubbles: true }));
  assert.equal(resendButton().disabled, true, 'the redrawn row keeps the busy button');
  click(resendButton());

  held.release();
  await until(() => !doc.getElementById('success').hidden, 'the outcome');
  assert.equal(count('POST /auth/admin/distribute-credentials'), 1);
  assert.equal(resendButton().disabled, false, 'the button is free again once the e-mail went out');
});

test('the letter went out but the list was not reread: the person still learns that it was sent', async () => {
  delete held.release;
  pendingAnswer = { status: 500, body: { detail: 'Internal server error' } };
  click(resendButton());
  await until(() => Boolean(held.release), 'the invite request');
  held.release();
  await until(() => !doc.getElementById('error').hidden, 'the failed reread');
  assert.equal(doc.getElementById('success').hidden, false, 'without it the letter would be sent once more');
});
