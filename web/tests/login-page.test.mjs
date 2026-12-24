// The sign-in page (src/login.js over the real login.html): where it leads after a sign-in and what it leaves behind.
// `safeReturnTo` and `loginWithRetry` have their own tests; here it is the page that must call them. Each test opens its
// own page and evaluates the script anew; auth.js underneath stays one module, as in a browser tab.
import assert from 'node:assert/strict';
import test from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');
const { getSelectedPortalAccountId, setSelectedPortalAccountId } = await import('../src/auth.js');

const MANAGER = { id: 3, email: 'ann@example.test', role: 'manager', portal_account_id: 1, company_ids: [7] };
const OWNER = { ...MANAGER, id: 4, role: 'owner' };
const signedIn = (user) => () => ({ data: { user } });
let opened = 0;

async function openPage(t, { returnTo = null, routes = {} } = {}) {
  const search = returnTo === null ? '' : `?return_to=${encodeURIComponent(returnTo)}`;
  const page = createPage({ routes, page: 'login.html', url: `http://localhost/login.html${search}` });
  t.after(() => page.close());
  opened += 1;
  await import(`../src/login.js?open=${opened}`);
  const byId = (id) => page.document.getElementById(id);
  return {
    page,
    byId,
    signIn: () => {
      byId('email').value = ' ann@example.test ';
      byId('password').value = 'secret-1';
      byId('submit').click();
    },
    address: () => page.window.location.href,
    left: () => until(() => page.window.location.pathname !== '/login.html', 'the page to leave'),
  };
}

test('a sign-in sends the credentials and returns to the page that asked for it', async (t) => {
  const login = await openPage(t, { returnTo: '/reports/clients?x=1', routes: { 'POST /auth/login': signedIn(MANAGER) } });
  login.signIn();
  await login.left();
  assert.deepEqual(login.page.requestsTo('POST /auth/login').map((request) => request.body), [
    { email: 'ann@example.test', password: 'secret-1' },
  ]);
  assert.equal(login.address(), 'http://localhost/reports/clients?x=1');
});

for (const foreign of ['https://evil.example/login', '//evil.example']) {
  test(`a return address of another site is not followed: ${foreign}`, async (t) => {
    const login = await openPage(t, { returnTo: foreign, routes: { 'POST /auth/login': signedIn(MANAGER) } });
    login.signIn();
    await login.left();
    assert.equal(login.address(), 'http://localhost/');
  });
}

test('an owner who has not finished the onboarding is led there, not to the dashboard', async (t) => {
  const login = await openPage(t, {
    returnTo: '/reports',
    routes: {
      'POST /auth/login': signedIn(OWNER),
      'GET /onboarding/state': () => ({ data: { step: 'pending_credentials' } }),
    },
  });
  login.signIn();
  await login.left();
  assert.equal(login.address(), 'http://localhost/onboarding.html');
});

test('the demo opens without the tenant a platform admin chose earlier in this tab', async (t) => {
  const login = await openPage(t, { routes: { 'POST /auth/demo-login': signedIn({ ...OWNER, is_demo: true }) } });
  setSelectedPortalAccountId('42');
  login.byId('demo-login').click();
  await login.left();
  assert.equal(getSelectedPortalAccountId(), '');
  assert.equal(login.address(), 'http://localhost/');
});

test('a refused password shows the error, gives the button back and stays on the page', async (t) => {
  const login = await openPage(t, {
    routes: { 'POST /auth/login': () => ({ status: 401, body: { detail: 'Invalid email or password' } }) },
  });
  login.signIn();
  await until(() => !login.byId('error').hidden, 'the refusal');
  assert.equal(login.byId('submit').disabled, false);
  assert.equal(login.page.window.location.pathname, '/login.html');
  assert.equal(login.page.requestsTo('POST /auth/login').length, 1);
});
