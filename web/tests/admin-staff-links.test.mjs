// Linking an account to its YClients row on the real Team page. The link moves the person's manual facts and Yandex Pay
// from one row to another, so what is sent, what is re-read and where a late answer lands are all worth a test.
// One file = one page (ES modules evaluate once).
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const ME = { id: 1, email: 'root@example.test', full_name: 'Root', role: 'platform_admin', portal_account_id: null, company_ids: [] };
const ADMIN_META = { role: 'platform_admin', assignable_roles: ['owner', 'barber'], invites_deliverable: true };
const barber = (id, fullName) => ({
  id, email: `user${id}@example.test`, full_name: fullName, role: 'barber', company_ids: [7],
  is_active: true, is_portal_user: true, manageable: true,
});
const row = (staffId, name) => ({ staff_id: staffId, name, position: 'Barber' });
// What the server offers, by account: rows already linked and rows that can be.
const links = {
  20: { linked: [], candidates: [row(70, 'Ann'), row(71, 'Bob')] },
  21: { linked: [], candidates: [row(80, 'Cy')] },
};
const linksPath = (userId) => `/auth/admin/users/${userId}/staff-links`;
let refusal = null; // set by a test: the next link is refused, and by then somebody else holds row 71
let heldLink = null; // set by a test: the next link waits for `release`
let heldOffer = null; // set by a test: the next read of the rows offered to account 20 waits for `release`

const move = (userId, staffId, from, to) => {
  const state = links[userId];
  const moved = state[from].find((item) => item.staff_id === staffId);
  state[from] = state[from].filter((item) => item !== moved);
  state[to] = [...state[to], moved];
};

const routes = {
  'GET /auth/me': () => ({ data: ME }),
  'GET /auth/admin/meta': () => ({ data: ADMIN_META }),
  'GET /auth/portal-accounts': () => ({ data: [{ id: 1, label: 'Alpha', branch_count: 1 }] }),
  'GET /dashboard/branches': () => ({ data: [{ id: 7, title: 'Alpha' }] }),
  'GET /auth/admin/users': () => ({ data: [barber(20, 'Bea'), barber(21, 'Bo')] }),
  'GET /auth/admin/initial-passwords': () => ({ data: [] }),
  'GET /auth/admin/yclients-credentials': () => ({ data: [] }),
  'GET /dashboard/metric-visibility': () => ({
    data: { money_metrics: [], roles: {}, capability_sections: [], capabilities: [], role_capabilities: {} },
  }),
  [`GET ${linksPath(20)}`]: async () => {
    const hold = heldOffer;
    if (hold) await new Promise((resolve) => { hold.release = resolve; });
    return { data: { branches: [{ company_id: 7, ...links[20] }] } };
  },
  [`GET ${linksPath(21)}`]: () => ({ data: { branches: [{ company_id: 7, ...links[21] }] } }),
  [`POST ${linksPath(20)}`]: async (query, request) => {
    const hold = heldLink;
    if (hold) await new Promise((resolve) => { hold.release = resolve; });
    if (refusal) {
      links[20].candidates = links[20].candidates.filter((item) => item.staff_id !== 71);
      return refusal;
    }
    move(20, request.body.staff_id, 'candidates', 'linked');
    return { data: { moved_fact_values: 3 } };
  },
  [`DELETE ${linksPath(20)}/71`]: () => {
    move(20, 71, 'linked', 'candidates');
    return { data: {} };
  },
};

const failures = [];
const onRejection = (reason) => { failures.push(`unhandledRejection: ${reason?.stack || reason}`); };

let page;
let doc;

const byId = (id) => doc.getElementById(id);
const click = (element) => element.dispatchEvent(new page.window.MouseEvent('click', { bubbles: true, cancelable: true }));
const count = (key) => page.requestsTo(key).length;
const settle = async () => { for (let turn = 0; turn < 5; turn += 1) await new Promise((resolve) => { setImmediate(resolve); }); };
const picker = () => doc.querySelector('#link-staff-list [data-link-select]');
const offered = () => [...picker().options].map((option) => option.value).filter(Boolean);
const unlinkButton = (staffId) => doc.querySelector(`#link-staff-list [data-unlink-staff="${staffId}"]`);
const told = () => ({ success: !byId('link-staff-success').hidden, error: !byId('link-staff-error').hidden });

async function openFor(userId, firstOffer) {
  click(doc.querySelector(`#users-body [data-link-user="${userId}"]`));
  await until(() => picker() && offered()[0] === String(firstOffer), `the rows offered to account ${userId}`);
}

function link(staffId) {
  picker().value = String(staffId);
  click(doc.querySelector('#link-staff-list [data-link-staff]'));
}

before(async () => {
  process.on('unhandledRejection', onRejection);
  page = createPage({ routes, page: 'admin.html' });
  doc = page.document;
  page.window.addEventListener('error', (event) => { failures.push(`window error: ${event.error?.stack || event.message}`); });
  page.window.sessionStorage.setItem('portal_account_id', '1');
  await import('../src/admin.js');
  await until(() => Boolean(doc.querySelector('#users-body [data-link-user="20"]')), 'the people to be listed');
});

after(async () => {
  process.off('unhandledRejection', onRejection);
  await page?.close();
});

test('nothing is sent until a row is chosen', async () => {
  await openFor(20, 70);
  click(doc.querySelector('#link-staff-list [data-link-staff]'));
  await settle();
  assert.equal(count(`POST ${linksPath(20)}`), 0);
});

test('linking sends the chosen row, then re-reads the offer and the people', async () => {
  const people = count('GET /auth/admin/users');
  link(71);
  await until(() => Boolean(unlinkButton(71)), 'the linked row to be shown');

  const [sent] = page.requestsTo(`POST ${linksPath(20)}`);
  assert.deepEqual(sent.body, { staff_id: 71 });
  assert.deepEqual(told(), { success: true, error: false });
  await until(() => count('GET /auth/admin/users') === people + 1, 'the people to be re-read: the «not linked» badge follows');
});

test('unlinking names the row in the address and the offer is re-read', async () => {
  click(unlinkButton(71));
  await until(() => picker() && offered().length === 2, 'the rows to be offered again');
  assert.equal(count(`DELETE ${linksPath(20)}/71`), 1);
  assert.deepEqual(offered(), ['70', '71']);
});

test('a refused link is told and the offer is re-read: the screen shows what the server offers now', async () => {
  refusal = { status: 409, body: { detail: 'Staff row is already linked' } };
  link(71);
  await until(() => told().error && offered().length === 1, 'the refusal and the new offer');
  assert.deepEqual(offered(), ['70']);
  assert.equal(told().success, false);
  refusal = null;
});

test('an answer that arrives after the window was closed is not drawn in the window opened for another person', async () => {
  heldLink = {};
  link(70);
  await until(() => Boolean(heldLink.release), 'the link request');
  click(byId('close-link-staff'));
  await openFor(21, 80);

  heldLink.release();
  heldLink = null;
  await settle();
  assert.deepEqual(told(), { success: false, error: false });
  assert.deepEqual(offered(), ['80']);
  assert.equal(count(`POST ${linksPath(20)}`), 3);
});

test('rows offered to one account that arrive late are not drawn in the window opened for another', async () => {
  click(byId('close-link-staff'));
  heldOffer = {};
  click(doc.querySelector('#users-body [data-link-user="20"]'));
  await until(() => Boolean(heldOffer.release), 'the rows of account 20 to be asked for');
  click(byId('close-link-staff'));
  await openFor(21, 80);

  heldOffer.release();
  heldOffer = null;
  await settle();
  assert.deepEqual(offered(), ['80']);
});

test('every request the page made was one the test knew', () => {
  assert.deepEqual(page.unstubbed, []);
  assert.deepEqual(failures, []);
});
