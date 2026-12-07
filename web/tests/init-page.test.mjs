import assert from 'node:assert/strict';
import test from 'node:test';

// A stored choice from when English was shipped must not pick a locale that is no longer bundled.
globalThis.localStorage = { getItem: () => 'en', setItem() {} };

const container = {
  hidden: false,
  appended: 0,
  querySelector: () => null,
  appendChild() { this.appended += 1; },
};
globalThis.document = {
  documentElement: { lang: '' },
  title: '',
  querySelectorAll: () => [],
  getElementById: (id) => (id === 'lang-switcher' ? container : null),
  createElement: () => { throw new Error('no switcher is built while only Russian ships'); },
};

const { LOCALES, initPage, t } = await import('../src/i18n.js');

test('a public auth page is in Russian with its title, and has no language switcher while only Russian ships', () => {
  assert.deepEqual(LOCALES, ['ru']);
  initPage({ titleKey: 'login.title' });
  assert.equal(document.documentElement.lang, 'ru');
  assert.equal(document.title, `${t('login.title')} — Salon Analytics`);
  assert.equal(t('login.title'), 'Вход');
  assert.equal(container.appended, 0);
  assert.equal(container.hidden, true);
});
