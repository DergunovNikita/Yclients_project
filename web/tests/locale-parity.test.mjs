import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

// All three files on disk, not only what i18n.js ships (Russian only for now): en/it stay ready to switch back on.
const LOCALES = ['ru', 'en', 'it'];

function leaves(node, prefix = '') {
  return Object.entries(node).flatMap(([key, value]) => {
    const path = prefix ? `${prefix}.${key}` : key;
    return value && typeof value === 'object' && !Array.isArray(value)
      ? leaves(value, path)
      : [[path, value]];
  });
}

async function localeLeaves(locale) {
  const raw = await readFile(new URL(`../locales/${locale}.json`, import.meta.url), 'utf8');
  return new Map(leaves(JSON.parse(raw)));
}

async function allLocaleLeaves() {
  return Object.fromEntries(
    await Promise.all(LOCALES.map(async (locale) => [locale, await localeLeaves(locale)])),
  );
}

test('the three locale files translate exactly the same set of keys', async () => {
  const leavesByLocale = await allLocaleLeaves();
  const allKeys = new Set(LOCALES.flatMap((locale) => [...leavesByLocale[locale].keys()]));

  // Checking each locale against the union of all three (rather than pairwise) still catches
  // any mismatch between any two files, and names exactly which keys and which file is short —
  // the three files are kept identical by hand and nothing else catches a key added to one
  // and not the others.
  for (const locale of LOCALES) {
    const missing = [...allKeys].filter((key) => !leavesByLocale[locale].has(key)).sort();
    assert.deepEqual(missing, [], `${locale}.json is missing: ${missing.join(', ')}`);
  }
});

// The same `{name}` tokens `t()` substitutes: a translation that renames or drops one prints the raw token or loses the value.
const placeholders = (text) => [...new Set(String(text).match(/\{\w+\}/g) ?? [])].sort();

test('every key takes the same {placeholders} in all three locale files', async () => {
  const leavesByLocale = await allLocaleLeaves();
  const mismatched = [];
  for (const [key, ru] of leavesByLocale.ru) {
    const expected = placeholders(ru);
    for (const locale of LOCALES.slice(1)) {
      const actual = placeholders(leavesByLocale[locale].get(key));
      if (actual.join() !== expected.join()) {
        mismatched.push(`${locale}.json ${key}: ${actual.join(' ') || 'none'} (ru: ${expected.join(' ') || 'none'})`);
      }
    }
  }
  assert.deepEqual(mismatched, []);
});
