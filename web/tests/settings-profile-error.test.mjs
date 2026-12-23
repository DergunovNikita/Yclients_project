// The Settings page when the profile cannot be read. Its own file: the page script evaluates once per process.
import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

const { createPage, until } = await import('./helpers/page-env.mjs');

let page;

before(async () => {
  page = createPage({
    page: 'settings.html',
    routes: {
      'GET /auth/me': () => ({ status: 500, body: { detail: 'profile-down' } }),
      'GET /auth/sessions': () => ({ data: [] }),
    },
  });
  await import('../src/settings.js');
});

after(async () => {
  await page?.close();
});

test('a failed profile load is reported on the profile tab, not only inside the hidden security tab', async () => {
  const visibleError = () => [...page.document.querySelectorAll('.alert.error')]
    .filter((alert) => !alert.hidden && !alert.closest('[data-panel][hidden]'));
  await until(() => visibleError().length === 1, 'an error the user can see');
  assert.ok(visibleError()[0].textContent.includes('profile-down'));
});
