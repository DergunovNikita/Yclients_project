import assert from 'node:assert/strict';
import test from 'node:test';

// A stored choice from when English was shipped must not pick a locale that is no longer bundled.
globalThis.localStorage = { getItem: () => 'en', setItem() {} };

// The switcher's <select> is never built while one locale ships; its `change` bubbles to this container, which is
// where the pages listen, so dispatching on the container is the same event.
function languageContainer() {
  const listeners = [];
  return {
    hidden: false,
    appended: 0,
    querySelector: () => null,
    appendChild() { this.appended += 1; },
    addEventListener(type, listener) { if (type === 'change') listeners.push(listener); },
    switchLanguage() { listeners.forEach((listener) => listener({ type: 'change' })); },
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

const { LOCALES, initAppPage, initPage, t } = await import('../src/i18n.js');

test.beforeEach(() => {
  container = languageContainer();
  translatedHeading.textContent = '';
  document.documentElement.lang = '';
  document.title = '';
  location.reloads = 0;
});

test('a public auth page is in Russian with its title, and has no language switcher while only Russian ships', () => {
  assert.deepEqual(LOCALES, ['ru']);
  initPage({ titleKey: 'login.title' });
  assert.equal(document.documentElement.lang, 'ru');
  assert.equal(document.title, `${t('login.title')} — Salon Analytics`);
  assert.equal(container.appended, 0);
  assert.equal(container.hidden, true);
});

test('a public auth page keeps its title in step with the language instead of reloading', () => {
  initPage({ titleKey: 'login.title' });
  document.title = 'stale';

  container.switchLanguage();

  assert.equal(document.title, `${t('login.title')} — Salon Analytics`);
  assert.equal(location.reloads, 0);
});

test('a signed-in page starts translated, in Russian, and does not redraw before the language changes', () => {
  let redraws = 0;

  initAppPage({ onLocaleChange: () => { redraws += 1; } });

  assert.equal(document.documentElement.lang, 'ru');
  assert.equal(translatedHeading.textContent, t('login.title'));
  assert.equal(redraws, 0);
  assert.equal(location.reloads, 0);
});

test('a language change on a signed-in page runs that page\'s own redraw instead of reloading', () => {
  let redraws = 0;
  initAppPage({ onLocaleChange: () => { redraws += 1; } });

  container.switchLanguage();

  assert.equal(redraws, 1);
  assert.equal(location.reloads, 0);
});

test('a signed-in page without its own redraw reloads on a language change, and only then', () => {
  initAppPage();
  assert.equal(location.reloads, 0);

  container.switchLanguage();

  assert.equal(location.reloads, 1);
});
