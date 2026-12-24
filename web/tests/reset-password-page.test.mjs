// The page behind every invitation and every password reset: src/reset-password.js over the real reset-password.html.
// The script reads the address when it is evaluated, so each test opens its own page and evaluates the script anew.
import assert from 'node:assert/strict';
import test from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const RESET = 'POST /auth/reset-password';
let opened = 0;

async function openPage(t, { search = '?token=invite-token', answer = () => ({ data: {} }) } = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const page = createPage({
    routes: { [RESET]: answer }, page: 'reset-password.html', url: `http://localhost/reset-password.html${search}`,
  });
  t.after(() => page.close());
  opened += 1;
  await import(`../src/reset-password.js?open=${opened}`);
  const byId = (id) => page.document.getElementById(id);
  return {
    byId,
    submit: () => byId('submit').click(),
    type: (password) => { byId('password').value = password; },
    posts: () => page.requestsTo(RESET),
    path: () => page.window.location.pathname,
  };
}

test('without a token in the address nothing can be sent and the page says why', async (t) => {
  const page = await openPage(t, { search: '' });
  assert.equal(page.byId('submit').disabled, true);
  assert.equal(page.byId('error').hidden, false);

  page.type('correct horse');
  page.submit();
  assert.equal(page.posts().length, 0);
});

test('the token from the address and the typed password are sent, then the sign-in page opens', async (t) => {
  const page = await openPage(t);
  page.type('correct horse');
  page.submit();
  await until(() => !page.byId('success').hidden, 'the success message');

  assert.deepEqual(page.posts().map((request) => request.body), [{ token: 'invite-token', password: 'correct horse' }]);
  t.mock.timers.runAll();
  assert.equal(page.path(), '/login.html');
});

test('a second press while the page waits to leave does not spend the used token again', async (t) => {
  let used = false;
  const page = await openPage(t, {
    answer: () => {
      if (used) return { status: 400, body: { detail: 'Invalid or expired token' } };
      used = true;
      return { data: {} };
    },
  });
  page.type('correct horse');
  page.submit();
  await until(() => !page.byId('success').hidden, 'the success message');
  await new Promise((resolve) => { setImmediate(resolve); });

  page.submit();
  await new Promise((resolve) => { setImmediate(resolve); });
  assert.equal(page.posts().length, 1);
  assert.equal(page.byId('success').hidden, false);
  assert.equal(page.byId('error').hidden, true);
});

test('a refused token shows the error, gives the button back and stays on the page', async (t) => {
  const page = await openPage(t, { answer: () => ({ status: 400, body: { detail: 'Invalid or expired token' } }) });
  page.type('correct horse');
  page.submit();
  await until(() => !page.byId('error').hidden, 'the refusal');

  assert.equal(page.byId('submit').disabled, false);
  assert.equal(page.byId('success').hidden, true);
  t.mock.timers.runAll();
  assert.equal(page.path(), '/reset-password.html');
});
