// The selling page (src/landing.js over the real landing.html): what the connection form sends and what the visitor is
// left with. Each test opens its own page and evaluates the script anew.
import assert from 'node:assert/strict';
import test from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

const REQUEST = 'POST /auth/connect-request';
let opened = 0;

async function openPage(t, routes = {}) {
  const page = createPage({ routes, page: 'landing.html', url: 'http://localhost/landing.html' });
  t.after(() => page.close());
  opened += 1;
  await import(`../src/landing.js?open=${opened}`);
  const byId = (id) => page.document.getElementById(id);
  return {
    page,
    byId,
    fill({ consent = true } = {}) {
      byId('lead-name').value = ' Ирина ';
      byId('lead-contact').value = '+7 900 123-45-67';
      byId('lead-network').value = 'Barber Point';
      byId('lead-branches').value = '6-10';
      byId('lead-consent').checked = consent;
    },
    send: () => byId('landing-form-submit').click(),
    shown: (id) => !byId(id).hidden,
  };
}

test('a filled form sends what the visitor typed and then says the request is sent', async (t) => {
  const landing = await openPage(t, { [REQUEST]: () => ({ success: true }) });
  landing.fill();
  landing.send();
  await until(() => landing.shown('landing-form-sent'), 'the sent note');
  assert.deepEqual(landing.page.requestsTo(REQUEST).map((request) => request.body), [
    { name: 'Ирина', contact: '+7 900 123-45-67', network: 'Barber Point', branches: '6-10', consent: true, trap: '' },
  ]);
  assert.equal(landing.shown('landing-form-fields'), false);
  assert.deepEqual(landing.page.unstubbed, []);
});

test('without the consent nothing leaves the page', async (t) => {
  const landing = await openPage(t, { [REQUEST]: () => ({ success: true }) });
  landing.fill({ consent: false });
  landing.send();
  await until(() => landing.shown('landing-form-error'), 'the error note');
  assert.equal(landing.page.requestsTo(REQUEST).length, 0);
  assert.equal(landing.shown('landing-form-sent'), false);
});

test('a number of branches the visitor did not choose is sent as not chosen', async (t) => {
  const landing = await openPage(t, { [REQUEST]: () => ({ success: true }) });
  landing.fill();
  landing.byId('lead-branches').value = '';
  landing.send();
  await until(() => landing.shown('landing-form-sent'), 'the sent note');
  assert.equal(landing.page.requestsTo(REQUEST)[0].body.branches, null);
});

// Which note of the form (its data-* attribute) a refusal shows: "too many" must not read as "try again".
for (const [status, note] of [[502, 'errorFailed'], [429, 'errorBusy']]) {
  test(`a request refused with ${status} leaves the form filled and says why`, async (t) => {
    const landing = await openPage(t, { [REQUEST]: () => ({ status, body: { detail: 'refused' } }) });
    landing.fill();
    landing.send();
    await until(() => landing.shown('landing-form-error'), 'the error note');
    assert.equal(landing.byId('landing-form-error').textContent, landing.byId('landing-form').dataset[note]);
    assert.equal(landing.shown('landing-form-sent'), false);
    assert.equal(landing.shown('landing-form-fields'), true);
    assert.equal(landing.byId('lead-contact').value, '+7 900 123-45-67');
  });
}
