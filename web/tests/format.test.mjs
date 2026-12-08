import assert from 'node:assert/strict';
import test from 'node:test';
import { createServer } from 'vite';

class MemoryStorage {
  constructor() {
    this.store = new Map();
  }

  getItem(key) {
    return this.store.has(key) ? this.store.get(key) : null;
  }

  setItem(key, value) {
    this.store.set(key, String(value));
  }

  removeItem(key) {
    this.store.delete(key);
  }
}

async function loadFormat() {
  // format.js imports i18n.js, which imports the locale JSON files directly (no `type: json`
  // import attribute — Vite applies that transform at bundle time). Plain `node --test` cannot
  // load it as a result, so this loads the real module through Vite's own SSR pipeline instead,
  // the same way dashboard-api.test.mjs does for dashboardApi.js.
  globalThis.localStorage = new MemoryStorage();
  const server = await createServer({
    appType: 'custom',
    logLevel: 'silent',
    root: new URL('..', import.meta.url).pathname,
    server: { middlewareMode: true },
  });
  const format = await server.ssrLoadModule('/src/reports/format.js');
  return { format, server };
}

test('a financials_hidden field renders as an em dash, never a misleading zero', async (t) => {
  const { format, server } = await loadFormat();
  t.after(() => server.close());

  // dashboard_routes.py's _hide_summary_financials pops the whole `revenue` key out of the
  // summary payload for a role without the `revenue` money code — the documented manager
  // default (docs/roles-and-access.md, "Недоступный блок убирается, а не показывается с ошибкой"). main.js
  // then reads e.g. revenue.service_revenue off the resulting `{}`, i.e. undefined. Rendering
  // that as "0 ₽" told that manager the branch made no money, which is false — the number is
  // simply not shown to them. reports/format.js already used "—" for this on the Reports page;
  // main.js now shares it (see the comment at its format.js import).
  for (const missing of [undefined, null, '']) {
    assert.equal(format.formatMoney(missing), '—');
    assert.equal(format.formatNumber(missing), '—');
    assert.equal(format.formatDecimal(missing), '—');
  }

  // A real zero is a fact, not an absence, and must stay visibly distinct from "hidden" —
  // the whole point of the guard above.
  assert.equal(format.formatMoney(0), '0 ₽');
  assert.equal(format.formatNumber(0), '0');
  assert.equal(format.formatDecimal(0), '0');
});

test('lower-is-better swaps the delta tones, and a change that rounds to zero stays toneless', async (t) => {
  const { format, server } = await loadFormat();
  t.after(() => server.close());

  assert.equal(format.deltaClass(5, 1, true), 'down');
  assert.equal(format.deltaClass(-5, 1, true), 'up');
  assert.equal(format.deltaClass(5, 1, false), 'up');
  assert.equal(format.deltaClass(5, null, true), 'down');
  for (const tiny of [0.04, -0.04, 0, null, undefined]) assert.equal(format.deltaClass(tiny, 1, true), '', String(tiny));
});

test('exact money keeps kopecks where whole roubles would hide them', async (t) => {
  const { format, server } = await loadFormat();
  t.after(() => server.close());

  for (const missing of [undefined, null, '']) assert.equal(format.formatMoneyExact(missing), '—');
  assert.equal(format.formatMoneyExact(0), '0 ₽');
  assert.match(format.formatMoneyExact(1250.5), /1.250,5 ₽|1,250\.5 ₽|1\s250,5 ₽/);
  assert.equal(format.formatMoney(1250.5), format.formatMoney(1251));
  assert.notEqual(format.formatMoneyExact(1250.5), format.formatMoneyExact(1251));
});

test('a change that rounds to zero reads as a plain zero, never -0 or +0', async (t) => {
  const { format, server } = await loadFormat();
  t.after(() => server.close());

  for (const tiny of [-0.04, -0, 0.04, 0]) {
    assert.equal(format.formatDeltaPct(tiny), '0%', String(tiny));
    assert.equal(format.deltaClass(tiny, 1), '', String(tiny));
  }
  assert.match(format.formatDeltaPct(-0.06), /^[-−]0[.,]1%$/);
  assert.equal(format.deltaClass(-0.06, 1), 'down');
  assert.match(format.formatDeltaPct(12.34), /^\+12[.,]3%$/);

  // Money, counts and points: the sign follows what is displayed.
  assert.equal(format.formatSignedValue(-0.4, 'money'), '0 ₽');
  assert.equal(format.formatSignedValue(0.4, 'money'), '0 ₽');
  assert.match(format.formatSignedValue(-0.04, 'percent'), /^0 \S+$/);
  assert.equal(format.formatSignedValue(null, 'money'), '—');
  assert.match(format.formatSignedValue(-3, 'number'), /^[-−]3$/);

  // The Overview sentence goes through the same rounding.
  assert.doesNotMatch(format.formatPct(-0), /-0(?!\.)/);
  assert.doesNotMatch(format.formatPct(-0.0001), /-/);
});

test('a change without a base is a dash or a "no baseline" label, never a number', async (t) => {
  const { format, server } = await loadFormat();
  t.after(() => server.close());

  for (const missing of [null, undefined]) {
    assert.equal(format.formatDeltaPct(missing), '—');
    assert.equal(format.deltaClass(missing), '');
    assert.equal(format.deltaClass(missing, 1), '');
    assert.equal(format.formatValue(missing, 'percent'), '—');
    const sentence = format.formatPct(missing);
    assert.doesNotMatch(sentence, /\d|NaN/);
    assert.notEqual(sentence, '');
  }
});
