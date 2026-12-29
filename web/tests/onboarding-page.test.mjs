// The wizard of a new network (src/onboarding.js over the real onboarding.html): YClients keys -> branches -> done.
// Each test opens its own page and evaluates the script anew.
import assert from 'node:assert/strict';
import test from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const OWNER = { id: 9, email: 'new@example.test', role: 'owner', portal_account_id: 2, company_ids: [] };
const COMPANIES = [
  { company_id: 501, title: 'Alpha', group_title: 'Net' },
  { company_id: 502, title: 'Beta', group_title: 'Net' },
];
const KEYS = 'POST /onboarding/credentials';
const BRANCHES = 'POST /onboarding/branches';
const STEPS = ['step-loading', 'step-credentials', 'step-branches', 'step-done'];
let opened = 0;

async function openWizard(t, { step = 'pending_credentials', routes = {} } = {}) {
  const page = createPage({
    page: 'onboarding.html',
    url: 'http://localhost/onboarding.html',
    routes: {
      'GET /auth/me': () => ({ data: OWNER }),
      'GET /onboarding/state': () => ({ data: { step } }),
      [KEYS]: () => ({ data: { credential_id: 31, companies: COMPANIES } }),
      [BRANCHES]: () => ({ data: {} }),
      ...routes,
    },
  });
  t.after(() => page.close());
  opened += 1;
  await import(`../src/onboarding.js?open=${opened}`);
  const byId = (id) => page.document.getElementById(id);
  const wizard = {
    page,
    byId,
    shown: () => STEPS.filter((id) => !byId(id).hidden),
    reaches: (id) => until(() => !byId(id).hidden, `${id} to open`),
    boxes: () => [...byId('branches-list').querySelectorAll('input[type="checkbox"]')],
    sendKeys: () => {
      byId('partner_token').value = ' partner ';
      byId('login').value = ' api-user ';
      byId('password').value = ' pass word ';
      byId('creds-submit').click();
    },
  };
  await until(() => byId('step-loading').hidden, 'the wizard to learn its step');
  return wizard;
}

test('accepted keys open the branch step with the branches of the answer', async (t) => {
  const wizard = await openWizard(t);
  assert.deepEqual(wizard.shown(), ['step-credentials']);
  wizard.sendKeys();
  await wizard.reaches('step-branches');

  const [sent] = wizard.page.requestsTo(KEYS);
  assert.equal(sent.body.partner_token, 'partner');
  assert.equal(sent.body.login, 'api-user');
  assert.equal(sent.body.password, ' pass word ', 'a password is sent as typed');
  assert.deepEqual(wizard.shown(), ['step-branches']);
  assert.deepEqual(wizard.boxes().map((box) => box.dataset.companyId), ['501', '502']);
});

test('an application token alone is enough: the wizard sends it and none of the old three', async (t) => {
  const wizard = await openWizard(t);
  wizard.byId('app_token').value = ' app-jwt ';
  wizard.byId('creds-submit').click();
  await wizard.reaches('step-branches');

  assert.deepEqual(wizard.page.requestsTo(KEYS).map((request) => request.body), [
    { title: 'YClients integration', app_token: 'app-jwt' },
  ]);
});

test('half of the old keys is not sent, with a token or without: the step stays and says why', async (t) => {
  const wizard = await openWizard(t);
  wizard.byId('login').value = 'api-user';
  wizard.byId('password').value = 'secret';
  wizard.byId('creds-submit').click();
  await until(() => !wizard.byId('creds-error').hidden, 'the refusal');

  wizard.byId('app_token').value = 'app-jwt';
  wizard.byId('creds-submit').click();
  await until(() => !wizard.byId('creds-submit').disabled && !wizard.byId('creds-error').hidden, 'the second refusal');

  assert.equal(wizard.page.requestsTo(KEYS).length, 0);
  assert.deepEqual(wizard.shown(), ['step-credentials']);
});

test('only the ticked branches are sent, with the id of the saved keys, and the wizard is done', async (t) => {
  const wizard = await openWizard(t);
  wizard.sendKeys();
  await wizard.reaches('step-branches');
  wizard.boxes()[0].checked = false;
  wizard.byId('branches-submit').click();
  await wizard.reaches('step-done');

  assert.deepEqual(wizard.page.requestsTo(BRANCHES).map((request) => request.body), [
    { credential_id: 31, company_ids: [502] },
  ]);
  assert.deepEqual(wizard.shown(), ['step-done']);
});

test('no branch ticked: nothing is sent and the step stays', async (t) => {
  const wizard = await openWizard(t);
  wizard.sendKeys();
  await wizard.reaches('step-branches');
  wizard.boxes().forEach((box) => { box.checked = false; });
  wizard.byId('branches-submit').click();

  assert.equal(wizard.byId('branches-error').hidden, false);
  assert.equal(wizard.page.requestsTo(BRANCHES).length, 0);
  assert.deepEqual(wizard.shown(), ['step-branches']);
});

test('refused keys keep the owner on the first step, with the error and a live button', async (t) => {
  const wizard = await openWizard(t, {
    routes: { [KEYS]: () => ({ status: 400, body: { detail: 'YClients authentication failed' } }) },
  });
  wizard.sendKeys();
  await until(() => !wizard.byId('creds-error').hidden, 'the refusal');
  assert.deepEqual(wizard.shown(), ['step-credentials']);
  assert.equal(wizard.byId('creds-submit').disabled, false);
});

test('refused branches keep the owner on the second step, with the choice, the error and a live button', async (t) => {
  const wizard = await openWizard(t, {
    routes: { [BRANCHES]: () => ({ status: 409, body: { detail: 'Companies already linked to another tenant: [501]' } }) },
  });
  wizard.sendKeys();
  await wizard.reaches('step-branches');
  wizard.boxes()[0].checked = false;
  wizard.byId('branches-submit').click();
  await until(() => !wizard.byId('branches-error').hidden, 'the refusal');
  assert.deepEqual(wizard.shown(), ['step-branches']);
  assert.deepEqual(wizard.boxes().map((box) => box.checked), [false, true]);
  assert.equal(wizard.byId('branches-submit').disabled, false);
});

test('a finished wizard opens on its last step', async (t) => {
  const wizard = await openWizard(t, { step: 'done' });
  assert.deepEqual(wizard.shown(), ['step-done']);
});

test('reloaded on the branch step it asks for the keys again: the branch list only comes with their answer', async (t) => {
  const wizard = await openWizard(t, { step: 'pending_branches' });
  assert.deepEqual(wizard.shown(), ['step-credentials']);
});
