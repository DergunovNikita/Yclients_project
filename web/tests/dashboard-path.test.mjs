import assert from 'node:assert/strict';
import test from 'node:test';

import { dashboardPath } from '../src/dashboardHistory.js';
import { viewFromLocation } from '../src/viewAccess.js';

const OWNER = {
  user: {
    role: 'owner',
    permissions: ['plan.settings', 'services.manage', 'clients.lists'],
    manual_fact_scope: 'branch',
    yandex_pay_scope: 'branch',
    branch_payments_access: true,
    yandex_pay_daily_from: '2026-11-01',
  },
  hasApiKey: false,
  today: '2026-12-08',
};

// A fragment that viewFromLocation does not know would reopen the Overview on reload or on Back to that entry.
// opzFacts is left out: its tab is hidden, so its address deliberately opens the Overview.
test('the address pushed for each view opens that same view again', () => {
  for (const view of ['overview', 'plan', 'clients', 'planSettings', 'serviceManagement', 'reviewFacts', 'yandexPayFacts', 'yandexPayMonthly', 'reports']) {
    const { pathname, hash } = new URL(dashboardPath(view), 'http://localhost');
    assert.equal(viewFromLocation({ pathname, hash }, OWNER), view, view);
  }
});

test('a view without an address of its own falls back to the Overview address', () => {
  assert.equal(dashboardPath('nowhere'), dashboardPath('overview'));
});
