import assert from 'node:assert/strict';
import test from 'node:test';

import { formatPhone, phoneDigits, phoneHref } from '../src/phone.js';

test('a Russian number reads the same with and without the plus it was stored with', () => {
  assert.equal(formatPhone('+79161234567'), formatPhone('79161234567'));
  assert.equal(phoneDigits(formatPhone('+79161234567')), '79161234567');
});

test('a number of another shape is shown as it is stored, not forced into the Russian pattern', () => {
  for (const stored of ['+380501234567', '+7916', '12345', '+12025550123']) {
    assert.equal(formatPhone(stored), stored);
  }
  assert.equal(formatPhone(null), '');
});

test('only a number that names its country can be dialled from the list', () => {
  assert.equal(phoneHref('+79161234567'), 'tel:+79161234567');
  assert.equal(phoneHref('79161234567'), 'tel:+79161234567');
  assert.equal(phoneHref('+380501234567'), 'tel:+380501234567');
  for (const placeholder of ['', null, '12345', '+7916', '9161234567', '89161234567']) {
    assert.equal(phoneHref(placeholder), '', String(placeholder));
  }
});
