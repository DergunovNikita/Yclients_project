import assert from 'node:assert/strict';
import test from 'node:test';

// A stored choice from when English was shipped must not pick a locale that is no longer bundled.
globalThis.localStorage = { getItem: () => 'en', setItem() {} };

function languageContainer() {
  return {
    hidden: false,
    querySelector: () => null,
    appendChild() {},
    addEventListener() {},
  };
}

const translatedHeading = { dataset: { i18n: 'login.title' }, textContent: '' };
let container = languageContainer();
globalThis.document = {
  documentElement: { lang: '' },
  title: '',
  querySelectorAll: (selector) => (selector === '[data-i18n]' ? [translatedHeading] : []),
  getElementById: (id) => (id === 'lang-switcher' ? container : null),
  createElement: () => { throw new Error('no switcher is built while only Russian ships'); },
};
globalThis.location = { reloads: 0, reload() { this.reloads += 1; } };

const { initAppPage, initPage, t } = await import('../src/i18n.js');

test.beforeEach(() => {
  container = languageContainer();
  translatedHeading.textContent = '';
  document.documentElement.lang = '';
  document.title = '';
  location.reloads = 0;
});

test('a public auth page is in Russian and titled after its page', () => {
  initPage({ titleKey: 'login.title' });
  assert.equal(document.documentElement.lang, 'ru');
  assert.ok(document.title.includes(t('login.title')));
});

test('a signed-in page starts translated, in Russian, and does not redraw before the language changes', () => {
  let redraws = 0;

  initAppPage({ onLocaleChange: () => { redraws += 1; } });

  assert.equal(document.documentElement.lang, 'ru');
  assert.equal(translatedHeading.textContent, t('login.title'));
  assert.equal(redraws, 0);
  assert.equal(location.reloads, 0);
});
