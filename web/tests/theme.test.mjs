import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const initSource = readFileSync(new URL('../public/theme-init.js', import.meta.url), 'utf8');

// ---- theme-init.js and theme.js run against a fake browser ----

function fakeBrowser({ stored, osDark = false, storageThrows = false } = {}) {
  const store = new Map(stored === undefined ? [] : [['app_theme', stored]]);
  const metas = [{ content: '#f5f7fb', setAttribute(k, v) { this.content = v; } },
    { content: '#0b1220', setAttribute(k, v) { this.content = v; } }];
  const events = [];
  const mq = { matches: osDark, listeners: [], addEventListener(_t, fn) { this.listeners.push(fn); } };
  const windowListeners = {};
  const localStorage = {
    getItem: (key) => { if (storageThrows) throw new Error('blocked'); return store.has(key) ? store.get(key) : null; },
    setItem: (key, value) => { if (storageThrows) throw new Error('blocked'); store.set(key, value); },
    removeItem: (key) => { if (storageThrows) throw new Error('blocked'); store.delete(key); },
  };
  const document = {
    documentElement: { dataset: {} },
    querySelectorAll: (selector) => (selector.includes('theme-color') ? metas : []),
    dispatchEvent: (event) => { events.push(event); return true; },
    addEventListener() {},
  };
  const window = {
    matchMedia: () => mq,
    addEventListener: (type, fn) => { (windowListeners[type] ||= []).push(fn); },
  };
  return { store, metas, events, mq, windowListeners, localStorage, document, window };
}

test('theme-init.js resolves the stored choice and the OS preference', () => {
  const cases = [
    { stored: 'light', osDark: true, theme: 'light' },
    { stored: 'dark', osDark: false, theme: 'dark' },
    { stored: 'system', osDark: true, theme: 'dark' },
    { stored: 'garbage', osDark: false, theme: 'light' },
    { stored: undefined, osDark: true, theme: 'dark' },
  ];
  for (const { stored, osDark, theme } of cases) {
    const env = fakeBrowser({ stored, osDark });
    vm.runInNewContext(initSource, { document: env.document, window: env.window, localStorage: env.localStorage });
    assert.equal(env.document.documentElement.dataset.theme, theme, `${stored}/${osDark}`);
  }
});

test('theme-init.js survives blocked storage and a missing matchMedia', () => {
  const env = fakeBrowser({ osDark: true, storageThrows: true });
  vm.runInNewContext(initSource, { document: env.document, window: env.window, localStorage: env.localStorage });
  assert.equal(env.document.documentElement.dataset.theme, 'dark');
  const bare = fakeBrowser({ storageThrows: true });
  vm.runInNewContext(initSource, { document: bare.document, window: {}, localStorage: bare.localStorage });
  assert.equal(bare.document.documentElement.dataset.theme, 'light');
});

test('theme-init.js opens the side menu in the shape the person chose, else by the window width', () => {
  const shapeFor = ({ stored, wide }) => {
    const env = fakeBrowser({ osDark: wide });
    if (stored) env.store.set('app_side_nav', stored);
    vm.runInNewContext(initSource, { document: env.document, window: env.window, localStorage: env.localStorage });
    return env.document.documentElement.dataset.sideNav;
  };
  // fakeBrowser answers every media query with one flag: here it stands for «the window is wide enough for the full menu».
  assert.equal(shapeFor({ stored: 'collapsed', wide: true }), 'collapsed');
  assert.equal(shapeFor({ stored: 'expanded', wide: false }), 'expanded');
  assert.equal(shapeFor({ stored: 'garbage', wide: false }), 'collapsed');
  assert.equal(shapeFor({ wide: true }), 'expanded');
});

async function loadTheme(env) {
  Object.assign(globalThis, { document: env.document, window: env.window, localStorage: env.localStorage });
  globalThis.CustomEvent = class { constructor(type, init) { this.type = type; this.detail = init?.detail; } };
  return import(`../src/theme.js?${Math.random()}`);
}

test('setThemeChoice persists, applies and fires one event per effective change', async () => {
  const env = fakeBrowser({ osDark: false });
  const theme = await loadTheme(env);
  env.document.documentElement.dataset.theme = 'light';
  assert.equal(theme.themeChoice(), 'system');

  theme.setThemeChoice('dark');
  assert.equal(env.document.documentElement.dataset.theme, 'dark');
  assert.equal(env.store.get('app_theme'), 'dark');
  assert.equal(theme.currentTheme(), 'dark');
  const darkMeta = env.metas[0].content;
  assert.equal(env.events.length, 1);
  assert.equal(env.events[0].type, 'portal:theme-change');
  assert.deepEqual(env.events[0].detail, { theme: 'dark' });

  theme.setThemeChoice('dark');
  assert.equal(env.events.length, 1, 'same effective theme: no event');

  theme.setThemeChoice('nonsense');
  assert.equal(theme.themeChoice(), 'dark', 'an invalid choice is ignored');

  theme.setThemeChoice('system');
  assert.equal(env.store.has('app_theme'), false);
  assert.equal(env.document.documentElement.dataset.theme, 'light');
  assert.notEqual(env.metas[0].content, darkMeta, 'the browser chrome colour follows the theme');
  assert.equal(env.events.length, 2);
});

test('the OS preference matters only while the choice is "system"; other tabs are followed', async () => {
  const env = fakeBrowser({ osDark: false });
  const theme = await loadTheme(env);
  env.document.documentElement.dataset.theme = 'light';

  env.mq.matches = true;
  env.mq.listeners.forEach((fn) => fn());
  assert.equal(env.document.documentElement.dataset.theme, 'dark');
  assert.equal(env.events.length, 1);

  theme.setThemeChoice('light');
  assert.equal(env.events.length, 2);
  env.mq.listeners.forEach((fn) => fn());
  assert.equal(env.document.documentElement.dataset.theme, 'light', 'a manual choice ignores the OS');
  assert.equal(env.events.length, 2);

  env.store.set('app_theme', 'dark');
  env.windowListeners.storage.forEach((fn) => fn({ key: 'app_theme' }));
  assert.equal(env.document.documentElement.dataset.theme, 'dark');
  assert.equal(env.events.length, 3);
});

test('with blocked storage the choice lasts in memory', async () => {
  const env = fakeBrowser({ storageThrows: true });
  const theme = await loadTheme(env);
  env.document.documentElement.dataset.theme = 'light';
  theme.setThemeChoice('dark');
  assert.equal(theme.themeChoice(), 'dark');
  assert.equal(env.document.documentElement.dataset.theme, 'dark');
});

test('the theme switcher offers the three choices once, marks the current one and applies a clicked one', async () => {
  const env = fakeBrowser({ stored: 'dark' });
  class El {
    constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.dataset = {}; this.listeners = {}; }
    setAttribute(k, v) { this.attrs[k] = v; }
    appendChild(c) { this.children.push(c); return c; }
    addEventListener(t, fn) { (this.listeners[t] ||= []).push(fn); }
    querySelector(sel) { return sel === '.theme-switcher__group' ? this.children.find((c) => c.className === 'theme-switcher__group') ?? null : null; }
  }
  env.document.createElement = (tag) => new El(tag);
  env.document.createElementNS = (_ns, tag) => new El(tag);
  const theme = await loadTheme(env);
  const container = new El('div');
  const t = (key) => key;
  theme.mountThemeSwitcher(null, t);
  theme.mountThemeSwitcher(container, t);
  theme.mountThemeSwitcher(container, t);
  assert.equal(container.children.length, 1);
  const buttons = container.children[0].children;
  const choice = (name) => buttons.find((b) => b.dataset.choice === name);
  const pressed = () => buttons.filter((b) => b.attrs['aria-pressed'] === 'true').map((b) => b.dataset.choice);
  assert.deepEqual(buttons.map((b) => b.dataset.choice).sort(), ['dark', 'light', 'system']);
  assert.deepEqual(pressed(), ['dark']);
  choice('light').listeners.click[0]();
  assert.equal(env.store.get('app_theme'), 'light');
  assert.deepEqual(pressed(), ['light']);
});
