import assert from 'node:assert/strict';
import test from 'node:test';

import {
  canEnterYandexPay,
  entersYandexPayForSelf,
  yandexPayScope,
} from '../src/yandexPayAccess.js';

test('the server decides who may open the daily Yandex Pay tab', () => {
  assert.equal(yandexPayScope({ role: 'owner', yandex_pay_scope: 'branch' }), 'branch');
  assert.equal(yandexPayScope({ role: 'admin', yandex_pay_scope: 'self' }), 'self');
  assert.equal(canEnterYandexPay({ role: 'manager', yandex_pay_scope: 'none' }), false);
  assert.equal(canEnterYandexPay({ role: 'admin', yandex_pay_scope: 'self' }), true);
});

test('a role, another tab flag or an unknown scope never opens the tab', () => {
  assert.equal(canEnterYandexPay({ role: 'owner' }), false);
  assert.equal(canEnterYandexPay({ role: 'owner', branch_payments_access: true, manual_fact_scope: 'branch' }), false);
  assert.equal(yandexPayScope({ yandex_pay_scope: 'everything' }), 'none');
  assert.equal(yandexPayScope(null), 'none');
});

test('only a self scope hides the administrator filter', () => {
  assert.equal(entersYandexPayForSelf({ yandex_pay_scope: 'self' }), true);
  assert.equal(entersYandexPayForSelf({ yandex_pay_scope: 'branch' }), false);
});
