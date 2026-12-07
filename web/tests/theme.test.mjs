import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const css = readFileSync(new URL('../src/theme.css', import.meta.url), 'utf8');
const initSource = readFileSync(new URL('../public/theme-init.js', import.meta.url), 'utf8');

function parseBlock(selectorPattern) {
  const match = css.match(new RegExp(`${selectorPattern}\\s*\\{([^}]*)\\}`));
  assert.ok(match, `block ${selectorPattern} not found`);
  const props = {};
  for (const [, name, value] of match[1].matchAll(/(--[\w-]+|color-scheme)\s*:\s*([^;]+);/g)) props[name] = value.trim();
  return props;
}

const light = parseBlock(':root,\\s*\\[data-theme="light"\\]');
const dark = parseBlock(':root\\[data-theme="dark"\\]');

test('light and dark blocks define the same tokens and a colour-scheme', () => {
  const tokens = (block) => Object.keys(block).sort();
  assert.deepEqual(tokens(dark), tokens(light));
  assert.equal(light['color-scheme'], 'light');
  assert.equal(dark['color-scheme'], 'dark');
});

function luminance(hex) {
  const channels = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
}

function contrast(fg, bg) {
  const [a, b] = [luminance(fg), luminance(bg)].sort((x, y) => y - x);
  return (a + 0.05) / (b + 0.05);
}

const PAIRS = [
  ...['--text', '--text-2', '--text-3', '--muted'].flatMap((fg) => ['--surface', '--bg'].map((bg) => [fg, bg])),
  ['--brand-text', '--surface'], ['--brand-text', '--brand-soft'], ['--text-on-brand', '--brand'],
  ['--link', '--surface'],
  ['--success-text', '--success-bg'], ['--success-chip-text', '--success-chip-bg'],
  ['--warn-text', '--warn-bg'], ['--caution-text', '--caution-bg'], ['--caution-text', '--caution-chip-bg'],
  ['--danger-text', '--danger-bg'], ['--danger-text', '--danger-chip-bg'],
  ['--info-text', '--info-bg'], ['--accent-text', '--accent-bg'], ['--tooltip-text', '--tooltip-bg'],
  ['--success-strong', '--surface'], ['--danger-strong', '--surface'], ['--warn-strong', '--surface'],
];

for (const [name, block] of [['light', light], ['dark', dark]]) {
  test(`text colours reach WCAG AA contrast in the ${name} theme`, () => {
    for (const [fg, bg] of PAIRS) {
      for (const token of [fg, bg]) {
        assert.match(block[token] ?? '', /^#[0-9a-f]{6}$/i, `${name}: ${token} must be #rrggbb to be checked`);
      }
      const ratio = contrast(block[fg], block[bg]);
      assert.ok(ratio >= 4.5, `${name}: ${fg} on ${bg} is ${ratio.toFixed(2)}:1`);
    }
  });
}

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
    { stored: 'light', osDark: true, theme: 'light', meta: ['#f5f7fb', '#f5f7fb'] },
    { stored: 'dark', osDark: false, theme: 'dark', meta: ['#0b1220', '#0b1220'] },
    { stored: 'system', osDark: true, theme: 'dark', meta: ['#f5f7fb', '#0b1220'] },
    { stored: 'garbage', osDark: false, theme: 'light', meta: ['#f5f7fb', '#0b1220'] },
    { stored: undefined, osDark: true, theme: 'dark', meta: ['#f5f7fb', '#0b1220'] },
  ];
  for (const { stored, osDark, theme, meta } of cases) {
    const env = fakeBrowser({ stored, osDark });
    vm.runInNewContext(initSource, { document: env.document, window: env.window, localStorage: env.localStorage });
    assert.equal(env.document.documentElement.dataset.theme, theme, `${stored}/${osDark}`);
    assert.deepEqual(env.metas.map((m) => m.content), meta, `${stored}/${osDark}`);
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
  assert.deepEqual(env.metas.map((m) => m.content), ['#0b1220', '#0b1220']);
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
  assert.deepEqual(env.metas.map((m) => m.content), ['#f5f7fb', '#0b1220']);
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

test('mountThemeSwitcher renders three pressed-aware buttons once', async () => {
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
  const group = container.children[0];
  assert.equal(group.attrs.role, 'group');
  assert.equal(group.attrs['aria-label'], 'theme.label');
  const buttons = group.children;
  assert.deepEqual(buttons.map((b) => b.dataset.choice), ['system', 'light', 'dark']);
  assert.deepEqual(buttons.map((b) => b.attrs['aria-pressed']), ['false', 'false', 'true']);
  assert.ok(buttons.every((b) => b.type === 'button' && b.title.startsWith('theme.')));
  buttons[1].listeners.click[0]();
  assert.equal(env.store.get('app_theme'), 'light');
  assert.deepEqual(buttons.map((b) => b.attrs['aria-pressed']), ['false', 'true', 'false']);
});
