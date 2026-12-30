import assert from 'node:assert/strict';
import test from 'node:test';

import { canOpenReportGroup } from '../src/permissions.js';
import {
  accessibleView,
  canAccessView,
  defaultYandexPayView,
  isYandexPayView,
  viewFromLocation,
} from '../src/viewAccess.js';

const ALL_SERVER_FLAGS = {
  manual_fact_scope: 'branch',
  yandex_pay_scope: 'branch',
  branch_payments_access: true,
  yandex_pay_daily_from: '2026-11-01',
};

function ctxFor(user, overrides = {}) {
  return { user, hasApiKey: false, today: '2026-12-08', ...overrides };
}

const SETTINGS_VIEWS = ['planSettings', 'serviceManagement'];
const OPEN_VIEWS = ['overview', 'plan', 'reports'];

test('without a list of permissions the settings tabs and the report links are closed, whatever the role', () => {
  for (const permissions of [undefined, null, 'plan.settings services.manage reports.clients']) {
    for (const role of ['platform_admin', 'owner', 'branch_admin', 'manager']) {
      const user = { role, permissions };
      for (const view of SETTINGS_VIEWS) {
        assert.equal(canAccessView(view, ctxFor(user)), false, `${role} ${view}`);
        assert.equal(accessibleView(view, ctxFor(user)), 'overview', `${role} ${view} falls back`);
      }
      assert.equal(canOpenReportGroup(user, false, 'clients'), false, role);
    }
  }
});

test('the open views need no flag at all', () => {
  for (const view of OPEN_VIEWS) {
    assert.equal(canAccessView(view, ctxFor({ role: 'barber' })), true, view);
    assert.equal(canAccessView(view, ctxFor(null)), true, view);
  }
});

test('the reviews tab follows the server scope, never the role', () => {
  for (const scope of ['branch', 'self']) {
    assert.equal(canAccessView('reviewFacts', ctxFor({ role: 'barber', manual_fact_scope: scope })), true, scope);
  }
  for (const user of [
    { role: 'owner', manual_fact_scope: 'none' },
    { role: 'owner' },
    { role: 'owner', manual_fact_scope: 'everything' },
  ]) {
    assert.equal(canAccessView('reviewFacts', ctxFor(user)), false, JSON.stringify(user));
  }
});

test('the extra OPZ tab is hidden for everyone, the api-key build included', () => {
  assert.equal(canAccessView('opzFacts', ctxFor({ role: 'owner', ...ALL_SERVER_FLAGS })), false);
  assert.equal(canAccessView('opzFacts', ctxFor(null, { hasApiKey: true })), false);
  assert.equal(accessibleView('opzFacts', ctxFor({ role: 'owner', ...ALL_SERVER_FLAGS })), 'overview');
});

test('Yandex Pay editors follow their own server flags', () => {
  const dailyOnly = ctxFor({ role: 'admin', yandex_pay_scope: 'self' });
  assert.equal(canAccessView('yandexPayFacts', dailyOnly), true);
  assert.equal(canAccessView('yandexPayMonthly', dailyOnly), false);

  const monthlyOnly = ctxFor({ role: 'manager', branch_payments_access: true });
  assert.equal(canAccessView('yandexPayFacts', monthlyOnly), false);
  assert.equal(canAccessView('yandexPayMonthly', monthlyOnly), true);

  // `branch_payments_access` is a strict boolean: a truthy string is not an answer.
  assert.equal(canAccessView('yandexPayMonthly', ctxFor({ role: 'owner', branch_payments_access: 'true' })), false);
});

test('without a portal user the api-key build opens everything but the hidden tab, a plain build only the open views', () => {
  const withKey = ctxFor(null, { hasApiKey: true });
  for (const view of [...OPEN_VIEWS, ...SETTINGS_VIEWS, 'reviewFacts', 'yandexPayFacts', 'yandexPayMonthly', 'yandexPay']) {
    assert.equal(canAccessView(view, withKey), true, view);
  }
  const plain = ctxFor(null);
  for (const view of [...SETTINGS_VIEWS, 'reviewFacts', 'yandexPayFacts', 'yandexPayMonthly', 'yandexPay']) {
    assert.equal(canAccessView(view, plain), false, view);
  }
});

test('the api key does not lift the limits of a signed-in user', () => {
  for (const view of SETTINGS_VIEWS) {
    assert.equal(canAccessView(view, ctxFor(null, { hasApiKey: true })), true, view);
    assert.equal(canAccessView(view, ctxFor(null)), false, view);
    assert.equal(canAccessView(view, ctxFor({ role: 'manager' }, { hasApiKey: true })), false, view);
    assert.equal(canAccessView(view, ctxFor({ role: 'owner', permissions: [] }, { hasApiKey: true })), false, view);
  }
});

test('with a permissions list each settings tab needs its own permission, whatever the role', () => {
  const manager = ctxFor({ role: 'manager', permissions: ['plan.settings'] });
  assert.equal(canAccessView('planSettings', manager), true);
  assert.equal(canAccessView('serviceManagement', manager), false);
  assert.equal(accessibleView('serviceManagement', manager), 'overview');

  const services = ctxFor({ role: 'barber', permissions: ['services.manage', 'kpi_groups.manage'] });
  assert.equal(canAccessView('serviceManagement', services), true);
  assert.equal(canAccessView('planSettings', services), false);

  // A role that used to open both loses them when the owner took the permissions away.
  const stripped = ctxFor({ role: 'branch_admin', permissions: ['reports.finance'] });
  for (const view of SETTINGS_VIEWS) assert.equal(canAccessView(view, stripped), false, view);
});

test('the clients tab, which shows names and phones, opens only with its own permission', () => {
  // An administrator the owner gave the lists to opens the tab like a manager: the permission decides, not the role.
  for (const role of ['manager', 'admin']) {
    const holder = ctxFor({ role, permissions: ['clients.lists'] });
    assert.equal(canAccessView('clients', holder), true, role);
    assert.equal(viewFromLocation({ pathname: '/', hash: '#clients' }, holder), 'clients', role);
  }

  for (const user of [
    { role: 'owner' },
    { role: 'owner', permissions: [] },
    { role: 'admin', permissions: ['reports.clients', 'services.manage'] },
    null,
  ]) {
    assert.equal(canAccessView('clients', ctxFor(user)), false, JSON.stringify(user));
    assert.equal(viewFromLocation({ pathname: '/', hash: '#clients' }, ctxFor(user)), 'overview');
  }
  // The dev build with an API key and no user sees everything, as the key does on the server.
  assert.equal(canAccessView('clients', ctxFor(null, { hasApiKey: true })), true);
});

test('the Yandex Pay tab opens the editor that is entered today', () => {
  const owner = { role: 'owner', ...ALL_SERVER_FLAGS };
  assert.equal(defaultYandexPayView(ctxFor(owner, { today: '2026-10-31' })), 'yandexPayMonthly');
  assert.equal(defaultYandexPayView(ctxFor(owner, { today: '2026-11-01' })), 'yandexPayFacts');
  assert.equal(defaultYandexPayView(ctxFor(owner, { today: '2027-02-01' })), 'yandexPayFacts');
  // Without the server's cutover day the by-day editor is the default.
  assert.equal(
    defaultYandexPayView(ctxFor({ ...owner, yandex_pay_daily_from: null }, { today: '2026-10-31' })),
    'yandexPayFacts',
  );
});

test('the day is read from the context on every call', () => {
  const owner = { role: 'owner', ...ALL_SERVER_FLAGS };
  assert.equal(accessibleView('yandexPay', ctxFor(owner, { today: '2026-10-31' })), 'yandexPayMonthly');
  assert.equal(accessibleView('yandexPay', ctxFor(owner, { today: '2026-11-02' })), 'yandexPayFacts');
});

test('a person allowed one Yandex Pay editor gets that one, nobody allowed any lands on the overview', () => {
  const dailyOnly = ctxFor({ role: 'admin', yandex_pay_scope: 'self', yandex_pay_daily_from: '2026-11-01' }, { today: '2026-10-01' });
  assert.equal(accessibleView('yandexPay', dailyOnly), 'yandexPayFacts');
  const monthlyOnly = ctxFor({ role: 'manager', branch_payments_access: true, yandex_pay_daily_from: '2026-11-01' }, { today: '2026-12-01' });
  assert.equal(accessibleView('yandexPay', monthlyOnly), 'yandexPayMonthly');
  const nobody = ctxFor({ role: 'barber' });
  assert.equal(accessibleView('yandexPay', nobody), 'overview');
  assert.equal(accessibleView('yandexPayFacts', nobody), 'overview');
  assert.equal(accessibleView('yandexPayMonthly', nobody), 'overview');
});

test('a link to a closed Yandex Pay editor lands on the editor the person may open', () => {
  const dailyOnly = ctxFor({ role: 'admin', yandex_pay_scope: 'self' });
  assert.equal(accessibleView('yandexPayMonthly', dailyOnly), 'yandexPayFacts');
  const monthlyOnly = ctxFor({ role: 'manager', branch_payments_access: true });
  assert.equal(accessibleView('yandexPayFacts', monthlyOnly), 'yandexPayMonthly');
});

test('only the two editors are Yandex Pay views, the tab itself is not one', () => {
  assert.equal(isYandexPayView('yandexPayFacts'), true);
  assert.equal(isYandexPayView('yandexPayMonthly'), true);
  assert.equal(isYandexPayView('yandexPay'), false);
  assert.equal(isYandexPayView('reviewFacts'), false);
});

test('the report paths open reports and nothing that merely starts with the word', () => {
  const ctx = ctxFor({ role: 'barber' });
  for (const pathname of ['/reports', '/reports/', '/reports//', '/reports/payment_methods']) {
    assert.equal(viewFromLocation({ pathname, hash: '' }, ctx), 'reports', pathname);
  }
  assert.equal(viewFromLocation({ pathname: '/reportsx', hash: '' }, ctx), 'overview');
  assert.equal(viewFromLocation({ pathname: '/', hash: '' }, ctx), 'overview');
});

test('every dashboard hash opens its view for someone who may see it', () => {
  const owner = ctxFor(
    { role: 'owner', permissions: ['plan.settings', 'services.manage'], ...ALL_SERVER_FLAGS },
    { today: '2026-12-08' },
  );
  const expected = {
    '#plan-fact': 'plan',
    '#plan-settings': 'planSettings',
    '#services': 'serviceManagement',
    '#review-facts': 'reviewFacts',
    '#yandex-pay': 'yandexPayFacts',
    '#yandex-pay-daily': 'yandexPayFacts',
    '#yandex-pay-monthly': 'yandexPayMonthly',
  };
  for (const [hash, view] of Object.entries(expected)) {
    assert.equal(viewFromLocation({ pathname: '/', hash }, owner), view, hash);
  }
});

test('the hidden tab, an unknown hash and a hash of a closed view all open the overview', () => {
  const barber = ctxFor({ role: 'barber' });
  const owner = ctxFor({ role: 'owner', ...ALL_SERVER_FLAGS });
  assert.equal(viewFromLocation({ pathname: '/', hash: '#opz-facts' }, owner), 'overview');
  assert.equal(viewFromLocation({ pathname: '/', hash: '#nowhere' }, owner), 'overview');
  for (const hash of ['#plan-settings', '#services', '#review-facts', '#yandex-pay', '#yandex-pay-daily', '#yandex-pay-monthly']) {
    assert.equal(viewFromLocation({ pathname: '/', hash }, barber), 'overview', hash);
  }
});

test('the reports path wins over a hash on the same address', () => {
  assert.equal(viewFromLocation({ pathname: '/reports/x', hash: '#plan-fact' }, ctxFor({ role: 'barber' })), 'reports');
});

test('the Overview link to a clients report follows reports.clients; the API key keeps it', () => {
  assert.equal(canOpenReportGroup({ role: 'manager', permissions: ['reports.team'] }, false, 'clients'), false);
  assert.equal(canOpenReportGroup({ role: 'manager', permissions: ['reports.clients'] }, false, 'clients'), true);
  assert.equal(canOpenReportGroup(null, true, 'clients'), true);
});
