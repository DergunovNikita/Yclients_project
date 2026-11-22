import assert from 'node:assert/strict';
import test from 'node:test';

import {
  canEnterYandexPay,
  defaultYandexPayMode,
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

test('an api-key build without a portal user keeps full access', () => {
  assert.equal(yandexPayScope(null, { hasApiKey: true }), 'branch');
  assert.equal(entersYandexPayForSelf(null, { hasApiKey: true }), false);
});

test('only a self scope hides the administrator filter', () => {
  assert.equal(entersYandexPayForSelf({ yandex_pay_scope: 'self' }), true);
  assert.equal(entersYandexPayForSelf({ yandex_pay_scope: 'branch' }), false);
});

test('the tab opens the editor that is entered today', () => {
  const both = { daily: true, monthly: true, dailyFrom: '2026-12-01' };
  assert.equal(defaultYandexPayMode({ ...both, today: '2026-11-30' }), 'monthly');
  assert.equal(defaultYandexPayMode({ ...both, today: '2026-12-01' }), 'daily');
  assert.equal(defaultYandexPayMode({ ...both, today: '2026-11-30', dailyFrom: null }), 'daily');
});

test('a person allowed one Yandex Pay editor always gets that one', () => {
  assert.equal(defaultYandexPayMode({ daily: true, monthly: false, today: '2026-11-30', dailyFrom: '2026-12-01' }), 'daily');
  assert.equal(defaultYandexPayMode({ daily: false, monthly: true, today: '2027-01-10', dailyFrom: '2026-12-01' }), 'monthly');
});
