import assert from 'node:assert/strict';
import test from 'node:test';
import { MemoryStorage } from './helpers/memory-storage.mjs';

// i18n.js reads the stored locale on the first `t()`; the stub has to exist before the module is loaded.
globalThis.localStorage = new MemoryStorage();
const format = await import('../src/reports/format.js');

test('a financials_hidden field renders as an em dash, never a misleading zero', () => {
  // dashboard_redaction.py's hide_summary_financials pops the whole `revenue` key out of the
  // summary payload for a role without the `revenue` money code — the documented manager
  // default (docs/roles-and-access.md, "Недоступный блок убирается, а не показывается с ошибкой"). The Overview render
  // then reads e.g. revenue.service_revenue off the resulting `{}`, i.e. undefined. Rendering
  // that as "0 ₽" told that manager the branch made no money, which is false — the number is
  // simply not shown to them. reports/format.js already used "—" for this on the Reports page;
  // the Overview render (overviewRenderer.js) now shares it.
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

test('lower-is-better swaps the delta tones, and a change that rounds to zero stays toneless', () => {
  assert.equal(format.deltaClass(5, 1, true), 'down');
  assert.equal(format.deltaClass(-5, 1, true), 'up');
  assert.equal(format.deltaClass(5, 1, false), 'up');
  assert.equal(format.deltaClass(5, null, true), 'down');
  for (const tiny of [0.04, -0.04, 0, null, undefined]) assert.equal(format.deltaClass(tiny, 1, true), '', String(tiny));
});

test('exact money keeps kopecks where whole roubles would hide them', () => {
  for (const missing of [undefined, null, '']) assert.equal(format.formatMoneyExact(missing), '—');
  assert.equal(format.formatMoneyExact(0), '0 ₽');
  assert.match(format.formatMoneyExact(1250.5), /1.250,5 ₽|1,250\.5 ₽|1\s250,5 ₽/);
  assert.equal(format.formatMoney(1250.5), format.formatMoney(1251));
  assert.notEqual(format.formatMoneyExact(1250.5), format.formatMoneyExact(1251));
});

test('a change that rounds to zero reads as a plain zero, never -0 or +0', () => {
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

test('a change without a base is a dash or a "no baseline" label, never a number', () => {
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
